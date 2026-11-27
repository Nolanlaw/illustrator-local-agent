#pragma once

#include "AppContextDispatcher.hpp"

#include <thread>

namespace ila {

class PipeServer {
public:
    explicit PipeServer(AppContextDispatcher& dispatcher);
    ~PipeServer();
    PipeServer(const PipeServer&) = delete;
    PipeServer& operator=(const PipeServer&) = delete;

private:
    void run() noexcept;
    void exchange();

    AppContextDispatcher& dispatcher_;
    HANDLE stop_ = nullptr;
    HANDLE pipe_ = INVALID_HANDLE_VALUE;
    std::thread worker_;
};

}  // namespace ila
