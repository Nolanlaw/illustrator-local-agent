"""Versioned work-order settings shared by DRC and the plan validator."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
ProfileId = Literal["offset_packaging_v1", "journal_figure_v1"]
ColorSpace = Literal["CMYK", "RGB", "GRAY", "SPOT"]
SpotRole = Literal["dieline", "white_ink", "varnish", "foil"]
PROFILE_IDS = ("offset_packaging_v1", "journal_figure_v1")


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class SpotRule(StrictModel):
    names: list[Name] = Field(min_length=1)
    overprint: bool
    stroke_only: bool


class OutputIntentRecipe(StrictModel):
    icc_profile: Name
    condition: Name
    condition_id: Name
    preset: Name


class PrepressProfile(StrictModel):
    schema_version: Literal["1.0"]
    profile_id: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]*_v1$")]
    purpose: Name
    min_bleed_mm: float = Field(ge=0)
    min_stroke_pt: float = Field(gt=0)
    max_tac_percent: float | None = Field(gt=0, le=400)
    min_effective_dpi: float = Field(gt=0)
    min_font_pt: float | None = Field(gt=0)
    require_embedded_fonts: bool
    color_spaces: list[ColorSpace] = Field(min_length=1)
    forbid_white_overprint: bool
    dieline_layer_hints: list[Name]
    specialty_spots: dict[SpotRole, SpotRule]
    output_intent: OutputIntentRecipe | None

    @model_validator(mode="after")
    def validate_names(self):
        names = [name.casefold() for rule in self.specialty_spots.values() for name in rule.names]
        if len(names) != len(set(names)) or len(set(self.color_spaces)) != len(self.color_spaces):
            raise ValueError("Spot aliases and color spaces must have unique assignments")
        if names and "SPOT" not in self.color_spaces:
            raise ValueError("Specialty spot rules require SPOT in color_spaces")
        return self

    def spot_rule(self, name: str) -> SpotRule | None:
        return next((rule for rule in self.specialty_spots.values()
                     if name.casefold() in (alias.casefold() for alias in rule.names)), None)


def load_profile(name_or_path: str | Path) -> PrepressProfile:
    """Load a built-in ID or an explicitly supplied JSON work order."""
    builtin = name_or_path in PROFILE_IDS
    path = Path(__file__).with_name(f"{name_or_path}.json") if builtin else Path(name_or_path)
    if path.suffix.casefold() != ".json":
        raise ValueError("Supply a built-in profile ID or a .json work-order path")
    profile = PrepressProfile.model_validate_json(path.read_bytes())
    if builtin and profile.profile_id != name_or_path:
        raise ValueError(f"Work-order ID mismatch: {path.name}")
    return profile
