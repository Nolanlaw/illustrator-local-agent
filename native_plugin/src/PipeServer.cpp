#include "PipeServer.hpp"

#include <sddl.h>

#include <array>
#include <chrono>
#include <memory>
#include <stdexcept>
#include <string>
#include <vector>

namespace ila {
namespace {

using Clock = std::chrono::steady_clock;

struct LocalDelete {
    void operator()(void* object) const noexcept { if (object) LocalFree(object); }
};
struct Close {
    void operator()(void* handle) const noexcept { if (handle && handle != INVALID_HANDLE_VALUE) CloseHandle(handle); }
};
using OwnedLocal = std::unique_ptr<void, LocalDelete>;
using OwnedHandle = std::unique_ptr<void, Close>;

OwnedLocal logon_security_descriptor() {
    HANDLE opened{};
    if (!OpenProcessToken(GetCurrentProcess(), TOKEN_QUERY, &opened)) throw std::runtime_error("OpenProcessToken");
    OwnedHandle token(opened);
    DWORD bytes = 0;
    GetTokenInformation(token.get(), TokenLogonSid, nullptr, 0, &bytes);
    if (GetLastError() != ERROR_INSUFFICIENT_BUFFER || bytes < sizeof(TOKEN_GROUPS)) {
        throw std::runtime_error("No logon SID");
    }
    std::vector<std::uint8_t> buffer(bytes);
    if (!GetTokenInformation(token.get(), TokenLogonSid, buffer.data(), bytes, &bytes)) {
        throw std::runtime_error("GetTokenInformation");
    }
    const auto* groups = reinterpret_cast<const TOKEN_GROUPS*>(buffer.data());
    if (groups->GroupCount != 1 || !IsValidSid(groups->Groups[0].Sid)
            || (groups->Groups[0].Attributes & SE_GROUP_LOGON_ID) != SE_GROUP_LOGON_ID) {
        throw std::runtime_error("Invalid logon SID");
    }
    LPWSTR encoded = nullptr;
    if (!ConvertSidToStringSidW(groups->Groups[0].Sid, &encoded)) throw std::runtime_error("ConvertSidToStringSid");
    OwnedLocal sid(encoded);
    // A protected DACL for the current logon SID only. Grants standard pipe
    // client I/O and attribute query rights (0x0012019B = FILE_GENERIC_READ |
    // FILE_GENERIC_WRITE without FILE_CREATE_PIPE_INSTANCE 0x00000004).
    std::wstring acl = L"D:P(A;;0x0012019B;;;";
    acl += encoded;
    acl += L")";
    PSECURITY_DESCRIPTOR descriptor{};
    if (!ConvertStringSecurityDescriptorToSecurityDescriptorW(acl.c_str(), SDDL_REVISION_1, &descriptor, nullptr)) {
        throw std::runtime_error("Invalid pipe DACL");
    }
    return OwnedLocal(descriptor);
}

DWORD remaining(Clock::time_point deadline) {
    const auto wait = std::chrono::duration_cast<std::chrono::milliseconds>(deadline - Clock::now()).count();
    return wait > 0 ? static_cast<DWORD>(wait) : 0;
}

bool wait_io(HANDLE pipe, HANDLE stop, OVERLAPPED& op, DWORD delay, DWORD& bytes) {
    const HANDLE handles[]{stop, op.hEvent};
    if (WaitForMultipleObjects(2, handles, FALSE, delay) == WAIT_OBJECT_0 + 1) {
        return GetOverlappedResult(pipe, &op, &bytes, FALSE);
    }
    CancelIoEx(pipe, &op);
    // Drain the cancellation before the stack OVERLAPPED and its event go away.
    GetOverlappedResult(pipe, &op, &bytes, TRUE);
    return false;
}

bool accept_client(HANDLE pipe, HANDLE stop) {
    OwnedHandle event(CreateEventW(nullptr, TRUE, FALSE, nullptr));
    if (!event) return false;
    OVERLAPPED op{};
    op.hEvent = event.get();
    if (ConnectNamedPipe(pipe, &op)) return true;
    const DWORD error = GetLastError();
    if (error == ERROR_PIPE_CONNECTED) return true;
    DWORD bytes{};
    return error == ERROR_IO_PENDING && wait_io(pipe, stop, op, INFINITE, bytes);
}

template<class Byte>
bool transfer(HANDLE pipe, HANDLE stop, std::span<Byte> data, Clock::time_point deadline) {
    OwnedHandle event(CreateEventW(nullptr, TRUE, FALSE, nullptr));
    if (!event) return false;
    while (!data.empty() && WaitForSingleObject(stop, 0) == WAIT_TIMEOUT) {
        OVERLAPPED op{};
        op.hEvent = event.get();
        ResetEvent(event.get());
        DWORD bytes{};
        BOOL finished;
        if constexpr (std::is_const_v<Byte>) {
            finished = WriteFile(pipe, data.data(), static_cast<DWORD>(data.size()), &bytes, &op);
        } else {
            finished = ReadFile(pipe, data.data(), static_cast<DWORD>(data.size()), &bytes, &op);
        }
        if (!finished && (GetLastError() != ERROR_IO_PENDING || !wait_io(pipe, stop, op, remaining(deadline), bytes))) {
            return false;
        }
        if (!bytes || bytes > data.size()) return false;
        data = data.subspan(bytes);
    }
    return data.empty();
}

}  // namespace

PipeServer::PipeServer(AppContextDispatcher& dispatcher) : dispatcher_(dispatcher) {
    OwnedHandle stop(CreateEventW(nullptr, TRUE, FALSE, nullptr));
    if (!stop) throw std::runtime_error("CreateEventW");
    DWORD session{};
    if (!ProcessIdToSessionId(GetCurrentProcessId(), &session)) throw std::runtime_error("No Windows session");
    const std::wstring name = L"\\\\.\\pipe\\IllustratorLocalAgent.v1." + std::to_wstring(session);
    OwnedLocal descriptor = logon_security_descriptor();
    SECURITY_ATTRIBUTES security{sizeof(SECURITY_ATTRIBUTES), descriptor.get(), FALSE};
    OwnedHandle pipe(CreateNamedPipeW(name.c_str(), PIPE_ACCESS_DUPLEX | FILE_FLAG_OVERLAPPED | FILE_FLAG_FIRST_PIPE_INSTANCE,
        PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS, 1,
        static_cast<DWORD>(max_frame + 4), static_cast<DWORD>(max_frame + 4), 0, &security));
    if (pipe.get() == INVALID_HANDLE_VALUE) throw std::runtime_error("CreateNamedPipeW");
    stop_ = stop.get();
    pipe_ = pipe.get();
    worker_ = std::thread([this] { run(); });
    static_cast<void>(stop.release());
    static_cast<void>(pipe.release());
}

PipeServer::~PipeServer() {
    SetEvent(stop_);
    dispatcher_.stop();
    if (worker_.joinable()) worker_.join();
    CloseHandle(pipe_);
    CloseHandle(stop_);
}

void PipeServer::run() noexcept {
    while (WaitForSingleObject(stop_, 0) == WAIT_TIMEOUT) {
        if (accept_client(pipe_, stop_)) {
            try { exchange(); } catch (...) { /* A transport error closes this connection. */ }
        } else if (WaitForSingleObject(stop_, 30) != WAIT_TIMEOUT) {
            break;
        }
        DisconnectNamedPipe(pipe_);
    }
}

void PipeServer::exchange() {
    ULONG peer{}, local{};
    if (!GetNamedPipeClientSessionId(pipe_, &peer) || !ProcessIdToSessionId(GetCurrentProcessId(), &local)
            || peer != local) return;
    auto deadline = Clock::now() + std::chrono::seconds(3);
    std::array<std::uint8_t, 4> length{};
    if (!transfer(pipe_, stop_, std::span<std::uint8_t>(length), deadline)) return;
    const auto size = read_little<std::uint32_t>(length);
    if (size < header_size || size > max_frame) return;
    std::array<std::uint8_t, max_frame> message{};
    if (!transfer(pipe_, stop_, std::span<std::uint8_t>(message).first(size), deadline)) return;
    const auto request = decode_request(Bytes(message).first(size));
    const auto result = request ? dispatcher_.submit(*request)
                                : Response(static_cast<Command>(message[5]), Status::invalid);
    for (std::size_t i = 0; i < length.size(); ++i) length[i] = static_cast<std::uint8_t>(result.size >> (8 * i));
    deadline = Clock::now() + std::chrono::seconds(2);
    if (!transfer(pipe_, stop_, Bytes(length), deadline) || !transfer(pipe_, stop_, result.bytes(), deadline)) return;
    // Wait for the client to drain the response before DisconnectNamedPipe.
    // A bounded acknowledgement avoids an unbounded FlushFileBuffers on a pipe.
    std::uint8_t acknowledged{};
    transfer(pipe_, stop_, std::span<std::uint8_t>(&acknowledged, 1), deadline);
}

}  // namespace ila
