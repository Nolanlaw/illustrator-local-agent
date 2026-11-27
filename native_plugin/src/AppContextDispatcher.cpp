#include "AppContextDispatcher.hpp"

#include <winver.h>

#include <chrono>
#include <stdexcept>
#include <utility>
#include <vector>

namespace ila {
namespace {

std::string executable_version() {
    std::vector<wchar_t> path(32768);
    const auto length = GetModuleFileNameW(nullptr, path.data(), static_cast<DWORD>(path.size()));
    if (!length || length == path.size()) throw std::runtime_error("GetModuleFileNameW");
    DWORD unused{};
    const auto size = GetFileVersionInfoSizeW(path.data(), &unused);
    if (!size) throw std::runtime_error("GetFileVersionInfoSizeW");
    std::vector<std::uint8_t> data(size);
    if (!GetFileVersionInfoW(path.data(), 0, size, data.data())) throw std::runtime_error("GetFileVersionInfoW");
    void* value = nullptr;
    UINT count{};
    if (!VerQueryValueW(data.data(), L"\\", &value, &count) || count < sizeof(VS_FIXEDFILEINFO)) {
        throw std::runtime_error("No fixed version information");
    }
    const auto* version = static_cast<const VS_FIXEDFILEINFO*>(value);
    if (!version || version->dwSignature != 0xFEEF04BD) throw std::runtime_error("Invalid fixed version information");
    return std::to_string(HIWORD(version->dwFileVersionMS)) + "." +
           std::to_string(LOWORD(version->dwFileVersionMS)) + "." +
           std::to_string(HIWORD(version->dwFileVersionLS)) + "." +
           std::to_string(LOWORD(version->dwFileVersionLS));
}

int native_fault(DWORD code) noexcept {
    switch (code) {
    case EXCEPTION_ACCESS_VIOLATION:
    case EXCEPTION_IN_PAGE_ERROR:
    case EXCEPTION_ILLEGAL_INSTRUCTION:
    case EXCEPTION_DATATYPE_MISALIGNMENT:
    case EXCEPTION_INT_DIVIDE_BY_ZERO:
    case EXCEPTION_FLT_DIVIDE_BY_ZERO:
        return EXCEPTION_EXECUTE_HANDLER;
    default:
        return EXCEPTION_CONTINUE_SEARCH;
    }
}

}  // namespace

AppContextDispatcher::AppContextDispatcher(SPPluginRef self, const AIAppContextSuite* context, StyleSuites suites)
    : self_(self), context_(context), ui_thread_(GetCurrentThreadId()), commands_(suites),
      host_version_(executable_version()), enabled_(bit(Command::ping_capabilities)) {
    if (!host_version_.starts_with("30.")) return;
    enabled_ |= bit(Command::inspect_art_style);
    if (host_version_ == ILA_VERIFIED_HOST) enabled_ |= ILA_VERIFIED_MASK;
    if (!suites.commands || !suites.menu) enabled_ &= ~bit(Command::dispatch_action_id);
}

Response AppContextDispatcher::capabilities() const {
    Response result(Command::ping_capabilities);
    result.append<std::uint16_t>(30);
    result.append<std::uint16_t>(sizeof(void*) * 8);
    result.append<std::uint32_t>(kAIAppContextVersion);
    result.append<std::uint32_t>(kAIArtStyleVersion);
    result.append<std::uint32_t>(kAIArtStyleParserVersion);
    result.append(enabled_);
    result.append(static_cast<std::uint32_t>(GetCurrentProcessId()));
    result.append_text(host_version_);
    result.append_text(ILA_EVIDENCE_ID);
    return result;
}

Response AppContextDispatcher::submit(const Request& request) {
    if (suspect_) return Response(request.command, Status::host_state_suspect);
    if (request.command == Command::ping_capabilities) return capabilities();
    if (!(enabled_ & bit(request.command))) return Response(request.command, Status::unsupported);
    auto work = std::make_shared<Work>(request);
    std::unique_lock lock(mutex_);
    if (stopping_ || pending_) return Response(request.command, Status::busy);
    pending_ = work;
    const auto deadline = std::chrono::steady_clock::now() + std::chrono::milliseconds(2200);
    if (!ready_.wait_until(lock, deadline, [&] { return stopping_ || work->phase == Phase::completed; })) {
        if (work->phase == Phase::executing) {
            suspect_ = true;
            return Response(request.command, Status::host_state_suspect);
        }
        pending_.reset(); // The UI callback never took this command.
        return Response(request.command, Status::busy);
    }
    if (work->phase == Phase::completed) return work->result;
    return Response(request.command, Status::busy);
}

void AppContextDispatcher::stop() {
    std::scoped_lock lock(mutex_);
    stopping_ = true;
    if (pending_ && pending_->phase == Phase::queued) pending_.reset();
    ready_.notify_all();
}

void AppContextDispatcher::tick() {
    if (GetCurrentThreadId() != ui_thread_) return;
    std::shared_ptr<Work> work;
    {
        std::scoped_lock lock(mutex_);
        if (stopping_ || !pending_ || pending_->phase != Phase::queued) return;
        work = pending_;
        work->phase = Phase::executing;
    }
    Response result(work->request.command, Status::host_state_suspect);
    if (!suspect_) seh_dispatch(this, &work->request, &result);
    {
        std::scoped_lock lock(mutex_);
        work->result = std::move(result);
        work->phase = Phase::completed;
        pending_.reset();
    }
    ready_.notify_all();
}

// Keep stack objects that require C++ unwinding out of this MSVC SEH frame.
__declspec(noinline) void AppContextDispatcher::seh_dispatch(
        AppContextDispatcher* self, const Request* input, Response* output) noexcept {
    __try {
        self->dispatch_in_context(*input, *output);
    } __except (native_fault(GetExceptionCode())) {
        self->suspect_ = true;
        // Once the host faults, leave its context alone until a controlled restart.
        *output = Response(input->command, Status::host_state_suspect);
    }
}

void AppContextDispatcher::dispatch_in_context(const Request& request, Response& output) {
    AIAppContextHandle context{};
    if (context_->PushAppContext(self_, &context)) {
        output = Response(request.command, Status::busy);
        return;
    }
    bool mutation_started = false;
    try {
        output = commands_.execute(request, mutation_started);
    } catch (...) {
        if (mutation_started) suspect_ = true;
        output = Response(request.command, suspect_ ? Status::host_state_suspect : Status::host_error);
    }
    if (context_->PopAppContext(context)) {
        suspect_ = true;
        output = Response(request.command, Status::host_state_suspect);
    }
    if (suspect_) output = Response(request.command, Status::host_state_suspect);
}

}  // namespace ila
