"""Strict, JSON-only operations for editable Illustrator artwork."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field, model_validator

from backends.recipes import BlendEnvelopeMode, DielineStroke, LiveEffect, Offset, PathfinderMode
from core.coords import Affine, Unit
from core.prepress_model import AgentId, ByAgentId, ByUUID, Paint, Percent, Positive, Sha256
from profiles.loader import Name, OutputIntentRecipe, StrictModel

Measure = Annotated[float, Field(ge=-1e7, le=1e7)]
Dimension = Annotated[float, Field(gt=0, le=1e7)]


class StepRef(StrictModel):
    step_id: AgentId = Field(alias="$ref")


Target = ByAgentId | ByUUID | StepRef


class Style(StrictModel):
    fill: Paint | None = None
    stroke: Paint | None = None
    stroke_width_pt: Positive | None = None
    fill_overprint: bool | None = None
    stroke_overprint: bool | None = None
    opacity_percent: Percent | None = None

    @model_validator(mode="after")
    def validate_patch(self):
        if not self.model_fields_set or any(
            name not in ("fill", "stroke") and getattr(self, name) is None for name in self.model_fields_set
        ):
            raise ValueError("Provide a nonempty style patch. Null removes a fill or stroke.")
        return self


class Step(StrictModel):
    step_id: AgentId


class CreatesItem(Step):
    agent_id: AgentId | None = None
    name: Name | None = None


class Shape(CreatesItem):
    x: Measure
    y: Measure
    width: Dimension
    height: Dimension
    style: Style | None = None


class CreateRect(Shape):
    op: Literal["create_rect"]


class CreateEllipse(Shape):
    op: Literal["create_ellipse"]


class CreateText(CreatesItem):
    op: Literal["create_text"]
    x: Measure
    y: Measure
    contents: str = Field(min_length=1, max_length=65535)
    font_name: Name | None = None
    font_size_pt: Positive = 12
    width: Dimension | None = None
    height: Dimension | None = None
    style: Style | None = None

    @model_validator(mode="after")
    def validate_dimensions(self):
        if (self.width is None) != (self.height is None):
            raise ValueError("Area text requires both width and height")
        if "\x00" in self.contents:
            raise ValueError("Text cannot contain a null character")
        return self


class Targeted(Step):
    target: Target


class SetStyle(Targeted):
    op: Literal["set_style"]
    style: Style


class SetOverprint(Targeted):
    op: Literal["set_overprint"]
    fill: bool | None = None
    stroke: bool | None = None

    @model_validator(mode="after")
    def validate_roles(self):
        if self.fill is None and self.stroke is None:
            raise ValueError("Choose fill, stroke or both")
        return self


class SetDielineLock(Targeted):
    op: Literal["set_dieline_lock"]
    locked: bool
    recipe: DielineStroke | None = None

    @model_validator(mode="after")
    def validate_recipe(self):
        if self.recipe is not None and not self.locked:
            raise ValueError("Apply a dieline stroke recipe when locking the dieline")
        return self


class ApplyLiveEffect(Targeted):
    op: Literal["apply_live_effect"]
    effect: LiveEffect


class TransformItem(Targeted):
    op: Literal["transform_item"]
    matrix: tuple[Measure, Measure, Measure, Measure, Measure, Measure]
    stroke_scale_percent: float = Field(default=100, gt=0, le=10000)

    @model_validator(mode="after")
    def validate_matrix(self):
        Affine(*self.matrix).inverse()
        return self


class GroupItems(CreatesItem):
    op: Literal["group_items"]
    items: list[Target] = Field(min_length=1, max_length=512)


class SetClipMask(Step):
    op: Literal["set_clip_mask"]
    group: Target
    mask: Target
    enabled: bool = True


class ApplyDatasetRow(Step):
    op: Literal["apply_dataset_row"]
    dataset_name: Name


class ExportPdfxPreset(Step):
    op: Literal["export_pdfx_preset"]
    bleed_mm: float | None = Field(default=None, ge=0, le=100)
    output_intent: OutputIntentRecipe | None = None


class BooleanPathfinder(CreatesItem):
    op: Literal["boolean_pathfinder"]
    mode: PathfinderMode
    items: list[Target] = Field(min_length=2, max_length=64)
    keep_originals: bool = False


class ApplyOffsetPath(Targeted):
    op: Literal["offset_path"]
    offset_pt: Offset
    join: Literal["miter", "round", "bevel"] = "miter"
    miter_limit: float = Field(default=4, ge=1, le=500)


class GridRepeat(StrictModel):
    mode: Literal["grid"]
    rows: int = Field(ge=1, le=32)
    columns: int = Field(ge=1, le=32)
    step_x: Measure
    step_y: Measure

    @model_validator(mode="after")
    def validate_density(self):
        if not 2 <= self.rows * self.columns <= 256:
            raise ValueError("Grid repeat needs 2–256 cells")
        if (self.rows > 1 and self.step_y == 0) or (self.columns > 1 and self.step_x == 0):
            raise ValueError("Repeated rows and columns need nonzero spacing")
        return self


class RadialRepeat(StrictModel):
    mode: Literal["radial"]
    copies: int = Field(ge=2, le=256)
    center_x: Measure
    center_y: Measure
    sweep_degrees: float = Field(default=360, gt=0, le=360)
    rotate_items: bool = True


class MirrorRepeat(StrictModel):
    mode: Literal["mirror"]
    axis: Literal["vertical", "horizontal"]
    position: Measure


class CreateRepeat(CreatesItem, Targeted):
    op: Literal["create_repeat"]
    repeat: Annotated[GridRepeat | RadialRepeat | MirrorRepeat, Field(discriminator="mode")]


class CharacterEdit(StrictModel):
    style_name: Name | None = None
    font_name: Name | None = None
    size_pt: Positive | None = None
    tracking: int | None = Field(default=None, ge=-1000, le=10000)
    leading_pt: Positive | None = None


class ParagraphEdit(StrictModel):
    style_name: Name | None = None
    justification: Literal["left", "center", "right", "full"] | None = None
    kinsoku: Name | None = None
    mojikumi: Name | None = None
    no_hyphenation: bool | None = None


class EditTextStyleATE(Targeted):
    op: Literal["edit_text_style_ate"]
    character: CharacterEdit | None = None
    paragraph: ParagraphEdit | None = None
    outline: bool = False
    backup_layer: Name = "Agent Editable Text Backup"

    @model_validator(mode="after")
    def nonempty_text_edit(self):
        if not self.outline and not any(
            item and item.model_dump(exclude_none=True) for item in (self.character, self.paragraph)
        ):
            raise ValueError("Provide a text style change or request outlines with an editable backup")
        return self


class ApplyVariableStrokeProfile(Targeted):
    op: Literal["apply_variable_stroke_profile"]
    graphic_style: Name


class SwatchChange(StrictModel):
    name: Name
    mode: Literal["swatch", "global_spot"] = "swatch"
    color: Paint

    @model_validator(mode="after")
    def spot_requires_alternate(self):
        if self.mode == "global_spot" and (self.color.space not in ("CMYK", "SPOT") or (
            self.color.space == "SPOT" and (self.color.alternate_cmyk is None or self.color.tint_percent != 100)
        )):
            raise ValueError("A global spot needs a CMYK alternate and optionally a full-tint replacement spot name")
        return self


class RecolorSwatches(Step):
    op: Literal["recolor_swatches"]
    changes: list[SwatchChange] = Field(min_length=1, max_length=256)

    @model_validator(mode="after")
    def unique_changes(self):
        if len({change.name.casefold() for change in self.changes}) != len(self.changes):
            raise ValueError("Each swatch can be recolored once per step")
        return self


class RelinkOrEmbedImage(Targeted):
    op: Literal["relink_or_embed_image"]
    mode: Literal["relink", "embed", "relink_and_embed"]
    path: str | None = Field(default=None, min_length=1, max_length=4096)

    @model_validator(mode="after")
    def validate_link(self):
        from pathlib import Path

        if (self.mode == "embed") != (self.path is None):
            raise ValueError("A relink needs a path. An embed-only step uses the existing link.")
        if self.path is not None and (not Path(self.path).is_absolute() or "\x00" in self.path):
            raise ValueError("Use an absolute local image path")
        return self


class ImageTraceExpand(Targeted):
    op: Literal["image_trace_expand"]
    preset: Name
    keep_source: bool = False


class ManageBlendOrEnvelope(CreatesItem):
    op: Literal["manage_blend_or_envelope"]
    mode: BlendEnvelopeMode
    items: list[Target] = Field(min_length=1, max_length=64)

    @model_validator(mode="after")
    def valid_operands(self):
        making = self.mode.endswith(("_make", "_top_object"))
        if (making and len(self.items) < 2) or (not making and len(self.items) != 1):
            raise ValueError("Making a blend/envelope requires siblings. Expand/release needs one operand.")
        return self


Operation = Annotated[
    CreateRect | CreateEllipse | CreateText | SetStyle | SetOverprint | SetDielineLock | ApplyLiveEffect |
    TransformItem | GroupItems | SetClipMask | ApplyDatasetRow | ExportPdfxPreset |
    BooleanPathfinder | ApplyOffsetPath | CreateRepeat | ApplyVariableStrokeProfile | EditTextStyleATE |
    RecolorSwatches | RelinkOrEmbedImage | ImageTraceExpand | ManageBlendOrEnvelope,
    Field(discriminator="op"),
]


class VectorOpPlan(StrictModel):
    """User coordinates start at the selected artboard's top-left and run downwards."""

    schema_version: Literal["1.0"]
    document_id: Name
    expected_revision: Sha256
    operation_key: AgentId
    unit: Unit
    artboard_index: int = Field(ge=0)
    ops: list[Operation] = Field(min_length=1, max_length=512)

    def canonical_data(self) -> dict:
        data = self.model_dump(mode="json", by_alias=True)
        for raw, op in zip(data["ops"], self.ops):
            style = getattr(op, "style", None)
            if style is not None:
                raw["style"] = style.model_dump(mode="json", exclude_unset=True)
        return data
