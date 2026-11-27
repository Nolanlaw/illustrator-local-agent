#include "ArtStyleCommands.hpp"

#include <windows.h>
#include <bcrypt.h>

#include <algorithm>
#include <limits>
#include <stdexcept>

namespace ila {
namespace {

void require(AIErr error) {
    if (error != 0) throw std::runtime_error("Illustrator suite request failed");
}

class Parser {
public:
    Parser(const AIArtStyleParserSuite& suite, AIArtStyleHandle style) : suite_(suite) {
        require(suite_.NewParser(&value_));
        try {
            require(suite_.ParseStyle(value_, style));
            if (!suite_.IsStyleParseable(value_)) throw std::runtime_error("The native style is not parseable");
        } catch (...) {
            suite_.DisposeParser(value_);
            throw;
        }
    }
    ~Parser() { suite_.DisposeParser(value_); }
    Parser(const Parser&) = delete;
    Parser& operator=(const Parser&) = delete;
    AIStyleParser get() const { return value_; }
    AIArtStyleHandle compose() const {
        AIArtStyleHandle style{};
        require(suite_.CreateNewStyle(value_, &style));
        if (!style) throw std::runtime_error("The native parser did not compose a style");
        return style;
    }
private:
    const AIArtStyleParserSuite& suite_;
    AIStyleParser value_{};
};

std::uint16_t count_field(ai::int32 value) {
    if (value < 0 || value > std::numeric_limits<std::uint16_t>::max()) throw std::runtime_error("Style inventory exceeds wire limits");
    return static_cast<std::uint16_t>(value);
}

AIParserPaintField paint_field(const AIArtStyleParserSuite& suite, AIStyleParser parser, ai::int32 index) {
    AIParserPaintField field{};
    require(suite.GetNthPaintField(parser, index, &field));
    return field;
}

std::uint16_t field_count(const AIArtStyleParserSuite& suite, AIStyleParser parser) {
    const auto count = suite.CountPaintFields(parser);
    if (count < 0 || count > 256) throw std::runtime_error("Paint stack exceeds wire limits");
    return static_cast<std::uint16_t>(count);
}

std::uint16_t effect_count(const AIArtStyleParserSuite& suite, AIStyleParser parser) {
    ai::int32 total = suite.CountPreEffects(parser) + suite.CountPostEffects(parser);
    for (std::uint16_t index = 0; index < field_count(suite, parser); ++index) {
        const auto field = paint_field(suite, parser, index);
        total += count_field(suite.CountEffectsOfPaintField(field));
        AILiveEffectHandle effect{};
        AILiveEffectParameters opaque_params{};
        require(suite.GetPaintLiveEffectInfo(field, &effect, &opaque_params));
        if (effect || opaque_params) ++total;
    }
    return count_field(total);
}

AIReal change_width(const AIArtStyleParserSuite& suite, AIStyleParser parser, std::uint16_t index, AIReal width) {
    const auto field = paint_field(suite, parser, index);
    AIStrokeStyle stroke{};
    AIArtStylePaintData paint{};
    require(suite.GetStroke(field, &stroke, &paint));
    const auto previous = stroke.width;
    stroke.width = width;
    // Retain every other stroke attribute and all opaque effect data in the parser.
    require(suite.SetStroke(field, &stroke, &paint));
    return previous;
}

void move_field(const AIArtStyleParserSuite& suite, AIStyleParser parser, std::uint16_t source, std::uint16_t destination) {
    if (source == destination) return;
    const auto field = paint_field(suite, parser, source);
    require(suite.RemovePaintField(parser, field, false));
    const auto error = suite.InsertNthPaintField(parser, destination, field);
    if (error) {
        suite.DisposePaintField(field);
        require(error);
    }
}

std::uint64_t nonce() {
    std::uint64_t result{};
    do {
        if (BCryptGenRandom(nullptr, reinterpret_cast<PUCHAR>(&result), sizeof(result), BCRYPT_USE_SYSTEM_PREFERRED_RNG) != 0) {
            throw std::runtime_error("Cannot allocate an inspection nonce");
        }
    } while (!result);
    return result;
}

}  // namespace

ArtStyleCommands::Selection ArtStyleCommands::selection() const {
    Selection result;
    if (suites_.document->GetDocument(&result.document) || !result.document) return {};
    AIArtHandle** matches = nullptr;
    ai::int32 count = 0;
    const auto error = suites_.matching->GetSelectedArt(&matches, &count);
    if (!error && matches && *matches && count == 1) result.art = (*matches)[0];
    if (matches) suites_.memory->MdMemoryDisposeHandle(reinterpret_cast<AIMdMemoryHandle>(matches));
    if (!result.art) return {};
    require(suites_.style->GetArtStyle(result.art, &result.style));
    require(suites_.art->GetArtTimeStamp(result.art, kAITimeStampMaxFromArtAndChildren, &result.stamp));
    return result;
}

Response ArtStyleCommands::execute(const Request& request, bool& mutation_started) {
    const auto selected = selection();
    if (!selected.art || !selected.style) return Response(request.command, Status::stale);
    if (request.command == Command::inspect_art_style) return inspect(request.command, selected);
    if (!nonce_ || nonce_ != request.inspection_id || std::chrono::steady_clock::now() >= valid_until_
            || observed_.document != selected.document || observed_.art != selected.art
            || observed_.style != selected.style || observed_.stamp != selected.stamp) {
        return Response(request.command, Status::stale);
    }
    if (request.command == Command::preserve_unknown_effects) return preserve(request, selected);
    nonce_ = 0; // A mutation ticket is single-use even if the SDK rejects the edit.
    AIArtHandle ancestor = selected.art;
    for (int depth = 0; ancestor && depth < 256; ++depth) {
        ai::int32 attributes{};
        require(suites_.art->GetArtUserAttr(ancestor, kArtLocked | kArtHidden, &attributes));
        if (attributes) return Response(request.command, Status::invalid);
        AIArtHandle parent{};
        require(suites_.art->GetArtParent(ancestor, &parent));
        ancestor = parent;
    }
    if (ancestor) return Response(request.command, Status::invalid);
    switch (request.command) {
    case Command::edit_art_style_layers:
    case Command::reorder_art_style:
        return edit(request, selected, mutation_started);
    case Command::dispatch_action_id:
        return action(request, selected, mutation_started);
    default:
        return Response(request.command, Status::invalid);
    }
}

Response ArtStyleCommands::inspect(Command command, const Selection& selected) {
    const auto& suite = *suites_.parser;
    Parser inspected(suite, selected.style);
    const auto parser = inspected.get();
    const auto fields = field_count(suite, parser);
    const auto ticket = nonce();
    Response response(command);
    response.append(ticket);
    response.append(count_field(suite.CountPreEffects(parser)));
    response.append(count_field(suite.CountPostEffects(parser)));
    response.append(fields);
    for (std::uint16_t index = 0; index < fields; ++index) {
        const auto field = paint_field(suite, parser, index);
        PaintKind kind = PaintKind::other;
        AIBoolean visible{};
        require(suite.GetPaintFieldVisible(field, &visible));
        double width = 0;
        if (suite.IsFill(field)) kind = PaintKind::fill;
        if (suite.IsStroke(field)) {
            kind = PaintKind::stroke;
            AIStrokeStyle stroke{};
            require(suite.GetStroke(field, &stroke, nullptr));
            width = stroke.width;
            if (!std::isfinite(width) || width < 0) throw std::runtime_error("Invalid native stroke width");
        }
        response.append(static_cast<std::uint8_t>(kind));
        response.append(static_cast<std::uint8_t>(visible ? 1 : 0));
        response.append(count_field(suite.CountEffectsOfPaintField(field)));
        response.append_width(width);
    }
    observed_ = selected;
    nonce_ = ticket;
    valid_until_ = std::chrono::steady_clock::now() + std::chrono::seconds(30);
    return response;
}

Response ArtStyleCommands::edit(const Request& request, const Selection& selected, bool& mutation_started) {
    const auto& suite = *suites_.parser;
    Parser original(suite, selected.style);
    Parser edited(suite, selected.style);
    const auto fields = field_count(suite, edited.get());
    if (request.index >= fields || request.destination >= fields) return Response(request.command, Status::invalid);
    const bool width_edit = request.command == Command::edit_art_style_layers;
    AIReal original_width{};
    if (width_edit) {
        if (!suite.IsStroke(paint_field(suite, edited.get(), request.index))) return Response(request.command, Status::invalid);
        original_width = change_width(suite, edited.get(), request.index, static_cast<AIReal>(request.stroke_width_pt));
    } else {
        move_field(suite, edited.get(), request.index, request.destination);
    }
    const auto composed_style = edited.compose();
    Parser composed(suite, composed_style);
    if (!suite.CompareStyles(edited.get(), composed.get())) return Response(request.command, Status::host_error);

    // Invert only the requested change on a detached parser. The Illustrator
    // comparison includes the original opaque Live Effect parameter dictionaries.
    if (width_edit) {
        const auto observed = change_width(suite, composed.get(), request.index, original_width);
        if (std::abs(static_cast<double>(observed) - request.stroke_width_pt) > 0.0001) {
            return Response(request.command, Status::host_error);
        }
    } else {
        move_field(suite, composed.get(), request.destination, request.index);
    }
    if (!suite.CompareStyles(original.get(), composed.get())) return Response(request.command, Status::host_error);
    mutation_started = true;
    require(suites_.style->SetArtStyle(selected.art, composed_style));
    const auto actual = selection();
    if (actual.document != selected.document || actual.art != selected.art || !actual.style) {
        throw std::runtime_error("Artwork identity changed during native write");
    }
    Parser check(suite, actual.style);
    if (!suite.CompareStyles(edited.get(), check.get())) throw std::runtime_error("Native style readback differs");
    return inspect(request.command, actual);
}

Response ArtStyleCommands::preserve(const Request& request, const Selection& selected) const {
    const auto& suite = *suites_.parser;
    Parser original(suite, selected.style);
    // Parse and compose with SDK-owned references. There is no name lookup
    // against registered effects and no decoding of a third-party dictionary.
    Parser reconstructed(suite, original.compose());
    const auto before = effect_count(suite, original.get());
    const auto after = effect_count(suite, reconstructed.get());
    Response result(request.command);
    result.append<std::uint8_t>(before == after && suite.CompareStyles(original.get(), reconstructed.get()) ? 1 : 0);
    result.append(before);
    result.append(after);
    return result;
}

Response ArtStyleCommands::action(const Request& request, const Selection& selected, bool& mutation_started) const {
    if (request.action != ActionId::outline_stroke || !suites_.commands || !suites_.menu) {
        return Response(request.command, Status::unsupported);
    }
    short kind{};
    require(suites_.art->GetArtType(selected.art, &kind));
    if (kind != kPathArt && kind != kCompoundPathArt) return Response(request.command, Status::invalid);
    AICommandID command{};
    if (suites_.commands->GetCommandIDFromName("OffsetPath v22", &command) || !command) {
        return Response(request.command, Status::unsupported);
    }
    mutation_started = true;
    require(suites_.menu->InvokeMenuAction(command));
    const auto actual = selection();
    if (actual.document != selected.document || !actual.art ||
            (actual.art == selected.art && actual.stamp == selected.stamp)) {
        throw std::runtime_error("No observed Outline Stroke result");
    }
    return Response(request.command);
}

}  // namespace ila
