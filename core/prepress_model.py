"""Print-space observations recorded by a scene snapshot and reused by the IR."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field, StringConstraints, model_validator

from profiles.loader import Name, StrictModel

Percent = Annotated[float, Field(ge=0, le=100)]
Byte = Annotated[float, Field(ge=0, le=255)]
Positive = Annotated[float, Field(gt=0)]
Sha256 = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
AgentId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")]
CmykChannels = tuple[Percent, Percent, Percent, Percent]


class CMYK(StrictModel):
    space: Literal["CMYK"]
    channels: CmykChannels


class RGB(StrictModel):
    space: Literal["RGB"]
    channels: tuple[Byte, Byte, Byte]


class Gray(StrictModel):
    space: Literal["GRAY"]
    black_percent: Percent


class Spot(StrictModel):
    space: Literal["SPOT"]
    name: Name
    tint_percent: Percent = 100
    alternate_cmyk: CmykChannels | None = None


Paint = Annotated[CMYK | RGB | Gray | Spot, Field(discriminator="space")]


def is_process_white(paint: Paint) -> bool:
    if isinstance(paint, CMYK):
        return not any(paint.channels)
    if isinstance(paint, RGB):
        return paint.channels == (255, 255, 255)
    return isinstance(paint, Gray) and paint.black_percent == 0


class ByAgentId(StrictModel):
    agent_id: AgentId


class ByUUID(StrictModel):
    item_uuid: Name


ItemSelector = ByAgentId | ByUUID


def selector_key(selector: ItemSelector) -> tuple[str, str]:
    if isinstance(selector, ByAgentId):
        return "agent_id", selector.agent_id
    return "item_uuid", selector.item_uuid.casefold()


class ImagePlacement(StrictModel):
    """Matrix (a,b,c,d,tx,ty) maps a unit image square into final-size points."""

    width_px: int = Field(gt=0)
    height_px: int = Field(gt=0)
    matrix: tuple[float, float, float, float, float, float]
    color_space: Literal["CMYK", "RGB", "GRAY", "SPOT"] | None = None
    source: Name | None = None
    link_available: bool = True


class FontObservation(StrictModel):
    requested: Name
    resolved: Name | None
    size_pt: Positive
    embedded: bool | None = None


class SceneItem(StrictModel):
    agent_id: AgentId | None = None
    item_uuid: Name | None = None
    parent: ItemSelector | None = None
    layer: str = ""
    kind: Literal["path", "text", "group", "image", "other"] = "path"
    fill: Paint | None = None
    stroke: Paint | None = None
    stroke_width_pt: float | None = Field(default=None, ge=0)
    fill_overprint: bool = False
    stroke_overprint: bool = False
    dieline_locked: bool = False
    image: ImagePlacement | None = None
    fonts: list[FontObservation] = Field(default_factory=list)
    overset: bool | None = None

    @model_validator(mode="after")
    def validate_identity(self):
        if self.agent_id is None and self.item_uuid is None:
            raise ValueError("Scene items need an agent_id or item_uuid")
        if self.stroke is not None and self.stroke_width_pt is None:
            raise ValueError("A painted stroke needs stroke_width_pt")
        return self

    @property
    def keys(self) -> tuple[tuple[str, str], ...]:
        keys = []
        if self.agent_id:
            keys.append(("agent_id", self.agent_id))
        if self.item_uuid:
            keys.append(("item_uuid", self.item_uuid.casefold()))
        return tuple(keys)


class SceneArtboard(StrictModel):
    index: int = Field(ge=0)
    bleed_mm: tuple[float, float, float, float] | None = None

    @model_validator(mode="after")
    def validate_bleed(self):
        if self.bleed_mm is not None and min(self.bleed_mm) < 0:
            raise ValueError("Bleed offsets must be nonnegative")
        return self


class SceneSnapshot(StrictModel):
    """Bleed sides are left, top, right, bottom. Item measurements are final-size."""

    document_id: str | None = None
    revision: Sha256 | None = None
    artboards: list[SceneArtboard] = Field(default_factory=list)
    items: list[SceneItem]
    protected_items: list[ItemSelector] = Field(default_factory=list)
    protected_spots: list[Name] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_inventory(self):
        if len({board.index for board in self.artboards}) != len(self.artboards):
            raise ValueError("Artboard indices must be unique")
        count = sum(len(item.keys) for item in self.items)
        items = {key: index for index, item in enumerate(self.items) for key in item.keys}
        if count != len(items):
            raise ValueError("Scene item identities must be unique")
        parents = {index: items[selector_key(item.parent)] for index, item in enumerate(self.items)
                   if item.parent is not None and selector_key(item.parent) in items}
        if any(item.parent is not None and selector_key(item.parent) not in items for item in self.items):
            raise ValueError("A scene item parent identity is missing")
        if any(selector_key(selector) not in items for selector in self.protected_items):
            raise ValueError("A protected item identity is missing from the snapshot")
        checked = set()
        for index in parents:
            ancestors = set()
            while index in parents and index not in checked:
                if index in ancestors:
                    raise ValueError("Scene item ancestry must be acyclic")
                ancestors.add(index)
                index = parents[index]
            checked.update(ancestors)
        return self


def parse_scene(value: SceneSnapshot | dict | str | bytes) -> SceneSnapshot:
    """Apply the JSON schema consistently to in-process dict and MCP input."""
    import json

    if isinstance(value, SceneSnapshot):
        return value
    if isinstance(value, (str, bytes)):
        value = json.loads(value)
    encoded = json.dumps(value, allow_nan=False)
    # Preserve the Phase 1 canonical representation for legacy inventories.
    if isinstance(value, dict):
        boards = value.get("artboards")
        items = value.get("items")
        if (isinstance(boards, list) and any(isinstance(board, dict) and {"name", "bounds"} & board.keys()
                                             for board in boards)
                or isinstance(items, list) and any(isinstance(item, dict) and (
                    {"human_name", "layer_path", "bounds", "artboard_index", "artboard_indices", "opacity_percent"} & item.keys()
                    or item.get("kind") in ("linked_image", "mask")
                ) for item in items)):
            from scene.graph import GraphSnapshot

            return GraphSnapshot.model_validate_json(encoded)
    return SceneSnapshot.model_validate_json(encoded)
