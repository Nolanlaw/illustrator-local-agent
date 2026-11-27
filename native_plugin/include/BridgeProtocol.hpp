#pragma once

#include <array>
#include <bit>
#include <cmath>
#include <cstddef>
#include <cstdint>
#include <optional>
#include <span>
#include <string_view>
#include <type_traits>

namespace ila {

inline constexpr std::size_t max_frame = 16 * 1024;
inline constexpr std::size_t header_size = 8;
inline constexpr std::uint8_t protocol_version = 1;
inline constexpr std::array<std::uint8_t, 4> magic{'A', 'I', 'L', 'B'};

enum class Command : std::uint8_t {
    ping_capabilities = 1, inspect_art_style, edit_art_style_layers,
    reorder_art_style, preserve_unknown_effects, dispatch_action_id
};
enum class Status : std::uint16_t {
    ok = 0, invalid, unsupported, stale, busy, host_state_suspect, host_error
};
enum class ActionId : std::uint8_t { outline_stroke = 1 };
enum class PaintKind : std::uint8_t { other = 0, fill, stroke };

constexpr std::uint32_t bit(Command command) {
    return std::uint32_t{1} << (static_cast<unsigned>(command) - 1);
}

struct Request {
    Command command{};
    std::uint64_t inspection_id{};
    std::uint16_t index{};
    std::uint16_t destination{};
    double stroke_width_pt{};
    ActionId action{};
};

using Bytes = std::span<const std::uint8_t>;

template<class T>
constexpr T read_little(Bytes data, std::size_t offset = 0) {
    static_assert(std::is_unsigned_v<T> && sizeof(T) <= sizeof(std::uint64_t));
    std::uint64_t value = 0;
    for (std::size_t i = 0; i < sizeof(T); ++i) value |= std::uint64_t{data[offset + i]} << (8 * i);
    return static_cast<T>(value);
}

inline std::optional<Request> decode_request(Bytes data) {
    if (data.size() < header_size || data.size() > max_frame) return std::nullopt;
    for (std::size_t i = 0; i < magic.size(); ++i) if (data[i] != magic[i]) return std::nullopt;
    if (data[4] != protocol_version || read_little<std::uint16_t>(data, 6) != 0) return std::nullopt;
    Request request{static_cast<Command>(data[5])};
    const auto payload = data.subspan(header_size);
    switch (request.command) {
    case Command::ping_capabilities:
    case Command::inspect_art_style:
        return payload.empty() ? std::optional{request} : std::nullopt;
    case Command::preserve_unknown_effects:
        if (payload.size() != 8) return std::nullopt;
        break;
    case Command::edit_art_style_layers:
        if (payload.size() != 18) return std::nullopt;
        request.index = read_little<std::uint16_t>(payload, 8);
        request.stroke_width_pt = std::bit_cast<double>(read_little<std::uint64_t>(payload, 10));
        if (request.index >= 256 || !std::isfinite(request.stroke_width_pt)
                || request.stroke_width_pt < 0.001 || request.stroke_width_pt > 1000) return std::nullopt;
        break;
    case Command::reorder_art_style:
        if (payload.size() != 12) return std::nullopt;
        request.index = read_little<std::uint16_t>(payload, 8);
        request.destination = read_little<std::uint16_t>(payload, 10);
        if (request.index >= 256 || request.destination >= 256) return std::nullopt;
        break;
    case Command::dispatch_action_id:
        if (payload.size() != 9 || payload[8] != static_cast<std::uint8_t>(ActionId::outline_stroke)) return std::nullopt;
        request.action = static_cast<ActionId>(payload[8]);
        break;
    default:
        return std::nullopt;
    }
    request.inspection_id = read_little<std::uint64_t>(payload);
    return request.inspection_id ? std::optional{request} : std::nullopt;
}

struct Response {
    std::array<std::uint8_t, max_frame> data{};
    std::size_t size = 0;

    explicit Response(Command command = {}, Status status = Status::ok) noexcept {
        for (auto byte : magic) append(byte);
        append(protocol_version);
        append(static_cast<std::uint8_t>(command));
        append(static_cast<std::uint16_t>(status));
    }

    template<class T>
    void append(T value) noexcept {
        static_assert(std::is_unsigned_v<T>);
        // Registered responses have at most 256 fields or two 63-byte strings.
        for (std::size_t i = 0; i < sizeof(T); ++i) data[size++] = static_cast<std::uint8_t>(value >> (8 * i));
    }
    void append_width(double width) noexcept {
        append(std::bit_cast<std::uint64_t>(width));
    }
    void append_text(std::string_view text) noexcept {
        append(static_cast<std::uint8_t>(text.size()));
        for (auto byte : text) append(static_cast<std::uint8_t>(byte));
    }
    [[nodiscard]] Bytes bytes() const noexcept { return {data.data(), size}; }
};

}  // namespace ila
