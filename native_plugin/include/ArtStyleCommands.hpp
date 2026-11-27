#pragma once

#include "BridgeProtocol.hpp"

#include "AIArt.h"
#include "AIArtStyle.h"
#include "AIArtStyleParser.h"
#include "AICommandManager.h"
#include "AIDocument.h"
#include "AIMatchingArt.h"
#include "AIMdMemory.h"
#include "AIMenu.h"

#include <chrono>

namespace ila {

struct StyleSuites {
    const AIDocumentSuite* document{};
    const AIArtSuite* art{};
    const AIMatchingArtSuite* matching{};
    const AIMdMemorySuite* memory{};
    const AIArtStyleSuite* style{};
    const AIArtStyleParserSuite* parser{};
    const AICommandManagerSuite* commands{};
    const AIMenuSuite* menu{};
};

class ArtStyleCommands {
public:
    explicit ArtStyleCommands(StyleSuites suites) noexcept : suites_(suites) {}
    Response execute(const Request& request, bool& mutation_started);

private:
    struct Selection {
        AIDocumentHandle document{};
        AIArtHandle art{};
        AIArtStyleHandle style{};
        std::size_t stamp{};
    };

    Selection selection() const;
    Response inspect(Command command, const Selection& selected);
    Response edit(const Request& request, const Selection& selected, bool& mutation_started);
    Response preserve(const Request& request, const Selection& selected) const;
    Response action(const Request& request, const Selection& selected, bool& mutation_started) const;

    StyleSuites suites_;
    Selection observed_{};
    std::uint64_t nonce_{};
    std::chrono::steady_clock::time_point valid_until_{};
};

}  // namespace ila
