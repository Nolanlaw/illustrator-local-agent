"""Typed parameters for Illustrator's native LiveEffect dictionaries."""

from __future__ import annotations

import math
from decimal import Decimal
from typing import Annotated, Literal
from xml.etree.ElementTree import Element, SubElement, tostring

from pydantic import Field, TypeAdapter

from core.prepress_model import CmykChannels, Percent, Spot
from profiles.loader import Name, PrepressProfile, StrictModel

Length = Annotated[float, Field(gt=0, le=10000)]
Offset = Annotated[float, Field(ge=-10000, le=10000)]


class RoundCorners(StrictModel):
    name: Literal["Adobe Round Corners"]
    radius_pt: Length


class DropShadow(StrictModel):
    name: Literal["Adobe Drop Shadow"]
    x_pt: Offset = 7
    y_pt: Offset = 7
    blur_pt: Annotated[float, Field(ge=0, le=1000)] = 5
    opacity_percent: Percent = 75
    darkness_percent: Percent = 100
    mode: Literal["normal", "multiply"] = "multiply"


class OffsetPath(StrictModel):
    name: Literal["Adobe Offset Path"]
    offset_pt: Offset
    join: Literal["miter", "round", "bevel"] = "miter"
    miter_limit: float = Field(default=4, ge=1, le=500)


class GaussianBlur(StrictModel):
    name: Literal["Adobe Gaussian Blur"]
    radius_pt: Annotated[float, Field(gt=0, le=250)]


class Feather(StrictModel):
    name: Literal["Adobe Feather"]
    radius_pt: Length


class Transform(StrictModel):
    name: Literal["Adobe Transform"]
    x_pt: Offset = 0
    y_pt: Offset = 0
    scale_x_percent: float = Field(default=100, gt=0, le=10000)
    scale_y_percent: float = Field(default=100, gt=0, le=10000)
    rotate_deg: float = Field(default=0, ge=-360, le=360)
    copies: int = Field(default=0, ge=0, le=100)
    reflect_x: bool = False
    reflect_y: bool = False
    scale_strokes: bool = False


class Roughen(StrictModel):
    name: Literal["Adobe Roughen"]
    size: Length
    size_mode: Literal["absolute_pt", "relative_percent"] = "relative_percent"
    detail_per_inch: float = Field(default=10, ge=0, le=100)
    smooth: bool = False

class ZigZag(StrictModel):
    name: Literal["Adobe Zig Zag"]
    size: Length
    size_mode: Literal["absolute_pt", "relative_percent"] = "absolute_pt"
    ridges: int = Field(default=4, ge=0, le=100)
    smooth: bool = False


LiveEffect = Annotated[
    RoundCorners | DropShadow | OffsetPath | GaussianBlur | Feather | Transform | Roughen | ZigZag,
    Field(discriminator="name"),
]
LIVE_EFFECT = TypeAdapter(LiveEffect)

PathfinderMode = Literal["unite", "minus_front", "intersect", "exclude", "divide"]
BlendEnvelopeMode = Literal["blend_make", "blend_expand", "blend_release",
                            "envelope_make_top_object", "envelope_expand", "envelope_release"]

# Menu identifiers come from the Illustrator command table. Only these
# server-owned recipes can reach executeMenuCommand in a compiled plan.
PATHFINDER_ACTIONS = {
    "unite": "Live Pathfinder Add",
    "minus_front": "Live Pathfinder Subtract",
    "intersect": "Live Pathfinder Intersect",
    "exclude": "Live Pathfinder Exclude",
    "divide": "Live Pathfinder Divide",
}
BLEND_ENVELOPE_ACTIONS = {
    "blend_make": "Path Blend Make",
    "blend_expand": "Path Blend Expand",
    "blend_release": "Path Blend Release",
    "envelope_make_top_object": "Make Envelope",
    "envelope_expand": "Expand Envelope",
    "envelope_release": "Release Envelope",
}


# These are plug-in identifiers, including the legacy names of three UI effects.
# Dict keys follow Illustrator's serialized effect data. See the primary examples
# at github.com/mark1bean/live-effect-functions-for-illustrator and Adobe Community's
# PageItem.applyEffect and Drop Shadow threads.
def live_effect_xml(effect: LiveEffect | dict, *, points_to_host: float = 1.0) -> str:
    """Translate typed input into a native XML element. Dimensions are final-size points."""
    effect = LIVE_EFFECT.validate_python(effect)
    factor = points_to_host
    name = effect.name
    if isinstance(effect, RoundCorners):
        values = [("R", "radius", effect.radius_pt * factor)]
    elif isinstance(effect, DropShadow):
        values = [
            ("I", "blnd", int(effect.mode == "multiply")), ("R", "opac", effect.opacity_percent / 100),
            ("R", "horz", effect.x_pt * factor), ("R", "vert", effect.y_pt * factor),
            ("R", "blur", effect.blur_pt * factor), ("R", "dark", effect.darkness_percent),
            ("I", "csrc", 1), ("B", "pair", True), ("B", "usePSLBlur", True),
        ]
    elif isinstance(effect, OffsetPath):
        values = [("R", "mlim", effect.miter_limit), ("R", "ofst", effect.offset_pt * factor),
                  ("I", "jntp", {"bevel": 0, "round": 1, "miter": 2}[effect.join])]
    elif isinstance(effect, GaussianBlur):
        name = "Adobe PSL Gaussian Blur"
        values = [("R", "blur", effect.radius_pt * factor)]
    elif isinstance(effect, Feather):
        name = "Adobe Fuzzy Mask"
        values = [("R", "Radius", effect.radius_pt * factor)]
    elif isinstance(effect, Transform):
        values = [
            ("B", "transformPatterns", False), ("B", "transformObjects", True),
            ("R", "scaleV_Percent", effect.scale_y_percent), ("R", "scaleH_Percent", effect.scale_x_percent),
            ("R", "scaleH_Factor", effect.scale_x_percent / 100),
            ("R", "scaleV_Factor", effect.scale_y_percent / 100),
            ("R", "rotate_Degrees", -effect.rotate_deg), ("R", "rotate_Radians", -math.radians(effect.rotate_deg)),
            ("R", "moveV_Pts", -effect.y_pt * factor), ("R", "moveH_Pts", effect.x_pt * factor),
            ("I", "numCopies", effect.copies), ("I", "pinPoint", 4), ("B", "randomize", False),
            ("B", "reflectX", effect.reflect_x), ("B", "reflectY", effect.reflect_y),
            ("B", "scaleLines", effect.scale_strokes),
        ]
    else:
        absolute = effect.size_mode == "absolute_pt"
        pt, percent = (effect.size * factor, 0) if absolute else (0, effect.size)
        if isinstance(effect, Roughen):
            values = [("R", "asiz", pt), ("R", "size", percent), ("R", "dtal", effect.detail_per_inch)]
        else:
            name = "Adobe Zigzag"
            values = [("R", "amount", pt), ("R", "relAmount", percent), ("R", "ridges", effect.ridges)]
        values.extend([("R", "absoluteness", int(absolute)), ("R", "roundness", int(effect.smooth))])
    node = Element("LiveEffect", {"name": name})
    SubElement(node, "Dict", {"data": " ".join(f"{kind} {key} {_number(kind, value)}"
                                              for kind, key, value in values) + " "})
    return tostring(node, encoding="unicode", short_empty_elements=True)


def _number(kind: str, value: bool | int | float) -> str:
    if kind == "B" and type(value) is bool:
        return str(int(value))
    if kind == "I" and type(value) is int:
        return str(value)
    if kind == "R" and type(value) in (int, float):
        decimal = Decimal(str(value))
        if decimal.is_finite():
            return format(decimal.normalize() if decimal else Decimal(0), "f")
    raise ValueError(f"Invalid Illustrator effect value for {kind}: {value!r}")


class DielineStroke(StrictModel):
    spot_name: Name
    alternate_cmyk: CmykChannels | None = None
    width_pt: float = Field(default=0.25, gt=0)


def dieline_style(recipe: DielineStroke, profile: PrepressProfile) -> dict:
    """Build the stroke-only, overprinting artwork recipe for a confirmed die line."""
    if not profile.specialty_spots.get("dieline"):
        raise ValueError("The print work order does not define a dieline plate")
    rule = profile.spot_rule(recipe.spot_name)
    if rule is not None and rule != profile.specialty_spots["dieline"]:
        raise ValueError("Use a distinct spot name for the dieline plate")
    if "SPOT" not in profile.color_spaces or recipe.width_pt < profile.min_stroke_pt:
        raise ValueError("The dieline stroke must meet the work-order spot and width requirements")
    return {"fill": None, "stroke": Spot(space="SPOT", name=recipe.spot_name, alternate_cmyk=recipe.alternate_cmyk),
            "stroke_width_pt": recipe.width_pt, "fill_overprint": False, "stroke_overprint": True}
