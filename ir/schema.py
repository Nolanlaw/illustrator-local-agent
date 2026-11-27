"""Strict, JSON-only operations for editable Illustrator artwork."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field, model_validator

from backends.recipes import DielineStroke, LiveEffect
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


Operation = Annotated[
    CreateRect | CreateEllipse | CreateText | SetStyle | SetOverprint | SetDielineLock | ApplyLiveEffect |
    TransformItem | GroupItems | SetClipMask | ApplyDatasetRow | ExportPdfxPreset,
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
