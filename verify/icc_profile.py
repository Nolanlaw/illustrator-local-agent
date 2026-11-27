"""Read the ICC header and tag directory without changing the profile bytes."""

from __future__ import annotations

import hashlib

CHANNELS = {b"GRAY": 1, b"RGB ": 3, b"CMYK": 4}


def _u32(data: bytes, offset: int) -> int:
    return int.from_bytes(data[offset:offset + 4], "big")


def inspect_icc(data: bytes) -> dict:
    count = _u32(data, 128)
    table_end = 132 + 12 * count
    channels = CHANNELS.get(data[16:20])
    valid = (0 < count and table_end <= len(data) and data[36:40] == b"acsp"
             and _u32(data, 0) == len(data) and channels is not None
             and data[20:24] in (b"XYZ ", b"Lab "))
    if valid:
        tags = set()
        for entry in range(132, table_end, 12):
            signature = data[entry:entry + 4]
            offset, size = _u32(data, entry + 4), _u32(data, entry + 8)
            if signature in tags or offset % 4 or offset < table_end or size < 8 or offset + size > len(data):
                valid = False
                break
            tags.add(signature)
    return {
        "bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "color_space": data[16:20].decode("ascii", "replace").strip(),
        "channels": channels,
        "profile_class": data[12:16].decode("ascii", "replace"),
        "header_and_tag_table_valid": valid,
    }
