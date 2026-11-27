#include "BridgeProtocol.hpp"

#include <bit>
#include <cstdint>
#include <limits>

int main() {
    using namespace ila;
    auto make = [](Command command) { return Response(command); };
    if (!decode_request(make(Command::ping_capabilities).bytes())) return 1;
    if (decode_request(make(static_cast<Command>(255)).bytes())) return 2;
    auto edit = make(Command::edit_art_style_layers);
    edit.append<std::uint64_t>(77);
    edit.append<std::uint16_t>(9);
    edit.append_width(2.5);
    auto request = decode_request(edit.bytes());
    if (!request || request->inspection_id != 77 || request->index != 9 || request->stroke_width_pt != 2.5) return 3;
    if (decode_request(edit.bytes().first(edit.size - 1))) return 4;
    auto nan = make(Command::edit_art_style_layers);
    nan.append<std::uint64_t>(77);
    nan.append<std::uint16_t>(9);
    nan.append_width(std::numeric_limits<double>::quiet_NaN());
    if (decode_request(nan.bytes())) return 5;
    auto bad_action = make(Command::dispatch_action_id);
    bad_action.append<std::uint64_t>(77);
    bad_action.append<std::uint8_t>(255);
    if (decode_request(bad_action.bytes())) return 6;
    auto wrong_version = make(Command::inspect_art_style);
    wrong_version.data[4] = 8;
    if (decode_request(wrong_version.bytes())) return 7;
    return 0;
}
