"""Resolve explicit swatch-to-token mappings into typed plan data."""

from __future__ import annotations

import json
import re

from pydantic import TypeAdapter

from core.prepress_model import Paint
from ir.schema import SwatchChange

PAINT = TypeAdapter(Paint)
CSS_PROPERTY = re.compile(r"(?<![\w-])(--[\w-]+)\s*:\s*([^;{}]+)(?=\s*[;}])")
CSS_REFERENCE = re.compile(r"var\(\s*(--[\w-]+)\s*\)\Z")
JSON_REFERENCE = re.compile(r"\{([^{}]+)\}\Z")
HEX = re.compile(r"#([a-fA-F0-9]{3}|[a-fA-F0-9]{6})\Z")


def _unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate design token name")
    return obj


def _token_value(tokens, path):
    if path in tokens:
        return tokens[path]
    value = tokens
    for key in path.split("."):
        if not isinstance(value, dict) or key not in value:
            raise ValueError(f"Unknown color token {path!r}")
        value = value[key]
    return value


def _resolve(tokens, path):
    visited = set()
    while path not in visited and len(visited) < 64:
        visited.add(path)
        value = _token_value(tokens, path)
        if isinstance(value, dict) and "$value" in value:
            if value.get("$type", "color") != "color":
                raise ValueError(f"{path!r} is outside the color token type")
            value = value["$value"]
        if isinstance(value, str):
            value = value.strip()
            if match := CSS_REFERENCE.fullmatch(value) or JSON_REFERENCE.fullmatch(value):
                path = match[1]
                continue
        return value
    raise ValueError("Cyclic or overlong color token reference")


def _paint(value):
    if isinstance(value, str):
        match = HEX.fullmatch(value)
        if not match:
            raise ValueError("Use an opaque hex color or a structured RGB/CMYK/GRAY/SPOT value")
        color = match[1]
        if len(color) == 3:
            color = "".join(digit * 2 for digit in color)
        value = {"space": "RGB", "channels": [int(color[index:index + 2], 16) for index in (0, 2, 4)]}
    elif isinstance(value, dict) and "colorSpace" in value:
        space = value.get("colorSpace")
        components = value.get("components")
        if (space not in ("srgb", "cmyk") or not isinstance(components, list)
                or len(components) != (3 if space == "srgb" else 4)
                or any(type(item) not in (int, float) or not 0 <= item <= 1 for item in components)
                or value.get("alpha", 1) != 1):
            raise ValueError("DTCG colors require opaque sRGB or CMYK components in [0, 1]")
        scale = 255 if space == "srgb" else 100
        value = {"space": "RGB" if space == "srgb" else "CMYK",
                 "channels": [component * scale for component in components]}
    return PAINT.validate_json(json.dumps(value, allow_nan=False))


def recolor_changes(tokens: str | dict, mapping: dict[str, str], global_spots=()) -> list[dict]:
    """Map exact swatch names to JSON token paths or CSS custom properties."""
    if isinstance(tokens, str):
        if len(tokens) > 1024 * 1024:
            raise ValueError("Design token text exceeds 1 MiB")
        if tokens.lstrip().startswith("{"):
            tokens = json.loads(tokens, object_pairs_hook=_unique_object)
        else:
            declarations = CSS_PROPERTY.findall(re.sub(r"/\*.*?\*/", "", tokens, flags=re.S) + ";")
            tokens = _unique_object(declarations)
    if not isinstance(tokens, dict) or not 1 <= len(mapping) <= 256:
        raise ValueError("Map 1–256 swatch names to color tokens")
    spot_names = set(global_spots)
    if not spot_names <= mapping.keys():
        raise ValueError("Each global spot needs a swatch-to-token mapping")
    return [
        SwatchChange(name=name, color=_paint(_resolve(tokens, path)),
                     mode="global_spot" if name in spot_names else "swatch").model_dump(mode="json")
        for name, path in mapping.items()
    ]
