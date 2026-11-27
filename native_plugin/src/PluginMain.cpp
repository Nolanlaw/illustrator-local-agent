#include "PipeServer.hpp"

#include "AITimer.h"
#include "SPBasic.h"
#include "SPInterf.h"

#include <array>
#include <cstring>
#include <memory>
#include <stdexcept>

namespace {

class Plugin {
public:
    explicit Plugin(const SPMessageData& data) : basic_(data.basic), self_(data.self) {}
    Plugin(const Plugin&) = delete;
    Plugin& operator=(const Plugin&) = delete;

    void start() {
        timer_suite_ = acquire<AITimerSuite>(kAITimerSuite, kAITimerVersion);
        const auto* context = acquire<AIAppContextSuite>(kAIAppContextSuite, kAIAppContextVersion);
        const ila::StyleSuites suites{
            acquire<AIDocumentSuite>(kAIDocumentSuite, kAIDocumentVersion),
            acquire<AIArtSuite>(kAIArtSuite, kAIArtVersion),
            acquire<AIMatchingArtSuite>(kAIMatchingArtSuite, kAIMatchingArtVersion),
            acquire<AIMdMemorySuite>(kAIMdMemorySuite, kAIMdMemoryVersion),
            acquire<AIArtStyleSuite>(kAIArtStyleSuite, kAIArtStyleVersion),
            acquire<AIArtStyleParserSuite>(kAIArtStyleParserSuite, kAIArtStyleParserVersion),
            acquire<AICommandManagerSuite>(kAICommandManagerSuite, kAICommandManagerVersion, false),
            acquire<AIMenuSuite>(kAIMenuSuite, kAIMenuVersion, false),
        };
        dispatcher_ = std::make_unique<ila::AppContextDispatcher>(self_, context, suites);
        if (timer_suite_->AddTimer(self_, "IllustratorLocalAgentBridge", kTicksPerSecond / 10, &timer_)
                || timer_suite_->SetTimerActive(timer_, true)) {
            throw std::runtime_error("Could not activate the Illustrator timer");
        }
        pipe_ = std::make_unique<ila::PipeServer>(*dispatcher_);
    }

    void pulse(const AITimerMessage& message) {
        if (message.timer == timer_ && dispatcher_) dispatcher_->tick();
    }

    ~Plugin() {
        if (timer_ && timer_suite_) timer_suite_->SetTimerActive(timer_, false);
        pipe_.reset();
        dispatcher_.reset();
        while (lease_count_ != 0) {
            const auto lease = leases_[--lease_count_];
            basic_->ReleaseSuite(lease.name, lease.version);
        }
    }

private:
    template<class Suite>
    const Suite* acquire(const char* name, ai::int32 version, bool required = true) {
        const void* table{};
        const auto error = basic_->AcquireSuite(name, version, &table);
        if (error || !table) {
            if (required) throw std::runtime_error("Illustrator suite version unavailable");
            return nullptr;
        }
        leases_[lease_count_++] = {name, version};
        return static_cast<const Suite*>(table);
    }

    struct Lease { const char* name; ai::int32 version; };
    const SPBasicSuite* basic_;
    SPPluginRef self_;
    std::array<Lease, 10> leases_{};
    std::size_t lease_count_{};
    const AITimerSuite* timer_suite_{};
    AITimerHandle timer_{};
    std::unique_ptr<ila::AppContextDispatcher> dispatcher_;
    std::unique_ptr<ila::PipeServer> pipe_;
};

// Startup and shutdown own this instance on the SDK callback thread.
Plugin* plugin = nullptr;

}  // namespace

extern "C" __declspec(dllexport) ASAPI ASErr PluginMain(char* caller, char* selector, void* message) {
    if (!caller || !selector || !message) return 0;
    try {
        if (std::strcmp(caller, kSPInterfaceCaller) == 0) {
            if (std::strcmp(selector, kSPInterfaceStartupSelector) == 0 && !plugin) {
                const auto& data = static_cast<SPInterfaceMessage*>(message)->d;
                if (!data.basic || !data.self) return static_cast<ASErr>(-1);
                auto ready = std::make_unique<Plugin>(data);
                ready->start();
                plugin = ready.release();
            } else if (std::strcmp(selector, kSPInterfaceShutdownSelector) == 0) {
                delete plugin;
                plugin = nullptr;
            }
        } else if (plugin && std::strcmp(caller, kCallerAITimer) == 0 && std::strcmp(selector, kSelectorAIGoTimer) == 0) {
            plugin->pulse(*static_cast<AITimerMessage*>(message));
        }
        return 0;
    } catch (...) {
        return static_cast<ASErr>(-1);
    }
}
