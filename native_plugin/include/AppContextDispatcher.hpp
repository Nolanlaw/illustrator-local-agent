#pragma once

#include "ArtStyleCommands.hpp"
#include "AIAppContext.h"

#include <windows.h>

#include <atomic>
#include <condition_variable>
#include <memory>
#include <mutex>
#include <string>

namespace ila {

class AppContextDispatcher {
public:
    AppContextDispatcher(SPPluginRef self, const AIAppContextSuite* context, StyleSuites suites);
    Response submit(const Request& request);
    void tick();
    void stop();

private:
    enum class Phase { queued, executing, completed };
    struct Work {
        explicit Work(Request input) : request(input), result(input.command, Status::busy) {}
        Request request;
        Response result;
        Phase phase = Phase::queued;
    };

    Response capabilities() const;
    static void seh_dispatch(AppContextDispatcher* self, const Request* input, Response* output) noexcept;
    void dispatch_in_context(const Request& request, Response& output);

    SPPluginRef self_;
    const AIAppContextSuite* context_;
    DWORD ui_thread_;
    ArtStyleCommands commands_;
    std::string host_version_;
    std::uint32_t enabled_;
    std::atomic<bool> suspect_{false};
    std::mutex mutex_;
    std::condition_variable ready_;
    std::shared_ptr<Work> pending_;
    bool stopping_ = false;
};

}  // namespace ila
