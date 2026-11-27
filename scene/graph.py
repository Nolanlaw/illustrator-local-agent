"""Query a retained snapshot in Illustrator stacking order using revision-bound cursors."""

from __future__ import annotations

import base64
import binascii
import json
import re
from collections import OrderedDict, defaultdict
from threading import RLock
from typing import Annotated, Literal

from pydantic import BeforeValidator, Field, field_validator, model_validator
from pydantic_core import SchemaError, SchemaValidator, core_schema

from core.dieline import spot_key
from core.prepress_model import SceneArtboard, SceneItem, SceneSnapshot, Spot, selector_key
from core.session import RevisionConflictError
from core.wal import request_digest
from profiles.loader import StrictModel

Coordinate = Annotated[float, Field(allow_inf_nan=False)]
Kind = Literal["path", "text", "group", "mask", "image", "linked_image", "other"]


def _ordered_rectangle(value):
    if isinstance(value, (list, tuple)) and len(value) == 4 and all(type(x) in (int, float) for x in value):
        left, top, right, bottom = value
        if left > right or top > bottom:
            raise ValueError("Expected [left, top, right, bottom] in final-size points with y increasing downwards")
    # A before-validator sees JSON arrays as lists, including at the MCP
    # argument boundary. Convert the container while keeping coordinates strict.
    return tuple(value) if isinstance(value, list) else value


Bounds = Annotated[tuple[Coordinate, Coordinate, Coordinate, Coordinate], BeforeValidator(_ordered_rectangle)]


def _overlaps(a: Bounds, b: Bounds) -> bool:
    return a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]


class GraphArtboard(SceneArtboard):
    name: str = ""
    bounds: Bounds | None = None


class GraphItem(SceneItem):
    kind: Kind = "path"
    human_name: str = Field(default="", max_length=1024)
    layer_path: tuple[str, ...] = Field(default=(), max_length=64)
    bounds: Bounds | None = None
    artboard_index: int | None = Field(default=None, ge=0)
    artboard_indices: tuple[int, ...] = ()
    opacity_percent: float | None = Field(default=None, ge=0, le=100)


class GraphSnapshot(SceneSnapshot):
    artboards: list[GraphArtboard] = Field(default_factory=list)
    items: list[GraphItem]

    @model_validator(mode="after")
    def verify_graph_metadata(self):
        if not self.document_id or not self.revision:
            raise ValueError("A retained snapshot requires document_id and revision")
        boards = {board.index for board in self.artboards}
        if len(boards) != len(self.artboards):
            raise ValueError("Artboard indices must be unique")
        for item in self.items:
            indices = set(item.artboard_indices)
            if item.artboard_index is not None:
                indices.add(item.artboard_index)
            if any(index < 0 for index in indices) or (boards and not indices <= boards):
                raise ValueError("Artwork references an absent artboard")
        return self


class SceneSelector(StrictModel):
    layer: str | None = Field(default=None, min_length=1, max_length=1024)
    kind: Kind | None = None
    name_regex: str | None = Field(default=None, min_length=1, max_length=256)
    spot_ink: str | None = Field(default=None, min_length=1, max_length=512)
    artboard_index: int | None = Field(default=None, ge=0)
    bbox: Bounds | None = None
    dieline_locked: bool | None = None

    @field_validator("name_regex")
    @classmethod
    def compile_name_regex(cls, value):
        if value is not None:
            try:
                SchemaValidator(core_schema.str_schema(pattern=value))
            except SchemaError as error:
                raise ValueError(f"Invalid name_regex: {error}") from error
        return value


class SceneGraph:
    """An artboard/layer view of a single immutable snapshot. Bounds use document points."""

    def __init__(self, snapshot: GraphSnapshot | SceneSnapshot | dict):
        if isinstance(snapshot, SceneSnapshot):
            snapshot = snapshot.model_dump(mode="json")
        self._snapshot = GraphSnapshot.model_validate_json(json.dumps(snapshot, allow_nan=False))
        self.document_id = self._snapshot.document_id
        self.revision = self._snapshot.revision
        self.revision_etag = request_digest(self._snapshot.model_dump(mode="json"))
        self._by_identity = {key: item for item in self._snapshot.items for key in item.keys}
        self._locked_keys = {selector_key(ref) for ref in self._snapshot.protected_items}
        self._protected_inks = {spot_key(name) for name in self._snapshot.protected_spots}
        self._locations: dict[tuple[str, str], tuple[tuple[str, ...], tuple[int, ...]]] = {}
        self._nodes_by_board = defaultdict(list)
        self._boards = {board.index: board for board in self._snapshot.artboards}
        self._locked = {}
        for item in self._snapshot.items:
            _, boards = self._location(item)
            for index in boards:
                self._nodes_by_board[index].append(item)

    @staticmethod
    def _inks(item):
        return tuple(ink.name for ink in (item.fill, item.stroke) if isinstance(ink, Spot))

    def _location(self, item):
        chain = []
        node = item
        while node is not None and node.keys[0] not in self._locations:
            chain.append(node)
            node = self._by_identity[selector_key(node.parent)] if node.parent else None
        layer, boards = self._locations[node.keys[0]] if node is not None else ((), ())
        locked = self._locked[node.keys[0]] if node is not None else False
        for node in reversed(chain):
            own_layer = node.layer_path or ((node.layer,) if node.layer else ())
            layer = own_layer or layer
            indices = set(node.artboard_indices)
            if node.artboard_index is not None:
                indices.add(node.artboard_index)
            if not indices and node.bounds is not None:
                indices.update(board.index for board in self._snapshot.artboards
                               if board.bounds is not None and _overlaps(board.bounds, node.bounds))
                if not indices and any(board.bounds is not None for board in self._snapshot.artboards):
                    boards = ()  # Pasteboard artwork has an observable box outside all artboards.
            if indices:
                boards = tuple(sorted(indices))
            elif not boards and len(self._snapshot.artboards) == 1 and self._snapshot.artboards[0].bounds is None:
                boards = (self._snapshot.artboards[0].index,)
            locked = (locked or node.dieline_locked or any(key in self._locked_keys for key in node.keys)
                      or any(spot_key(ink) in self._protected_inks for ink in self._inks(node)))
            self._locations[node.keys[0]] = layer, boards
            self._locked[node.keys[0]] = locked
        return self._locations[item.keys[0]]

    def _matches(self, item, selector, name_pattern):
        layer, _ = self._location(item)
        return (
            (selector.layer is None or selector.layer.removeprefix("/") in
             (item.layer, "/".join(layer), layer[-1] if layer else ""))
            and (selector.kind is None or item.kind == selector.kind
                 or (selector.kind == "image" and item.kind == "linked_image")
                 or (selector.kind == "linked_image" and item.kind == "image" and item.image
                     and item.image.source))
            and (name_pattern is None or name_pattern.isinstance_python(item.human_name))
            and (selector.spot_ink is None or spot_key(selector.spot_ink) in map(spot_key, self._inks(item)))
            and (selector.bbox is None or (item.bounds is not None and _overlaps(item.bounds, selector.bbox)))
            and (selector.dieline_locked is None or self._locked[item.keys[0]] == selector.dieline_locked)
        )

    def _entry(self, item):
        layer, boards = self._location(item)
        return {
            "document_id": self.document_id, "revision": self.revision,
            "item_uuid": item.item_uuid, "agent_id": item.agent_id, "human_name": item.human_name,
            "kind": item.kind, "bounds": item.bounds, "artboard_indices": boards, "layer_path": layer,
            "parent": item.parent.model_dump(by_alias=True) if item.parent else None,
            "dieline_locked": self._locked[item.keys[0]],
            "style_summary": {
                "fill": item.fill.model_dump(mode="json") if item.fill else None,
                "stroke": item.stroke.model_dump(mode="json") if item.stroke else None,
                "stroke_width_pt": item.stroke_width_pt, "fill_overprint": item.fill_overprint,
                "stroke_overprint": item.stroke_overprint, "opacity_percent": item.opacity_percent,
                "spot_inks": self._inks(item),
            },
        }

    def query(self, selector: SceneSelector | dict | None = None, *, cursor: str | None = None,
              limit: int = 50, revision_etag: str | None = None) -> dict:
        if type(limit) is not int or not 1 <= limit <= 250:
            raise ValueError("Choose a page limit of 1–250")
        if revision_etag is not None and revision_etag != self.revision_etag:
            raise RevisionConflictError("the retained snapshot changed")
        if not isinstance(selector, SceneSelector):
            selector = SceneSelector.model_validate_json(json.dumps(selector or {}, allow_nan=False))
        scope = request_digest(selector.model_dump(mode="json"))
        nodes = (self._snapshot.items if selector.artboard_index is None
                 else self._nodes_by_board.get(selector.artboard_index, ()))
        start = self._decode(cursor, scope, len(nodes)) if cursor is not None else 0
        name_pattern = (SchemaValidator(core_schema.str_schema(pattern=selector.name_regex))
                        if selector.name_regex is not None else None)
        matches = []
        next_cursor = None
        for index in range(start, len(nodes)):
            item = nodes[index]
            if not self._matches(item, selector, name_pattern):
                continue
            if len(matches) == limit:
                raw = json.dumps([1, self.revision_etag, scope, index], separators=(",", ":")).encode("ascii")
                next_cursor = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
                break
            matches.append(self._entry(item))
        # Return the board/layer context for this page only. Parent identities in
        # each row connect groups and masks even if a parent is on another page.
        page_boards = defaultdict(set)
        for row in matches:
            for board in row["artboard_indices"] or (None,):
                page_boards[board].add(row["layer_path"])
        hierarchy = [{"artboard_index": index,
                      "name": self._boards[index].name if index in self._boards else "",
                      "bounds": self._boards[index].bounds if index in self._boards else None,
                      "layer_paths": sorted(page_boards[index])} for index in page_boards]
        return {"document_id": self.document_id, "revision": self.revision, "revision_etag": self.revision_etag,
                "coordinate_space": "document_pt_y_down", "items": matches, "hierarchy": hierarchy,
                "has_more": next_cursor is not None, "next_cursor": next_cursor}

    def _decode(self, cursor: str, scope: str, size: int) -> int:
        if not isinstance(cursor, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,220}", cursor):
            raise ValueError("Malformed scene cursor")
        try:
            version, etag, cursor_scope, index = json.loads(
                base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True))
        except (binascii.Error, TypeError, ValueError, UnicodeError) as error:
            raise ValueError("Malformed scene cursor") from error
        if type(version) is not int or version != 1 or type(index) is not int or index < 0:
            raise ValueError("Malformed scene cursor")
        if etag != self.revision_etag:
            raise RevisionConflictError("the scene cursor belongs to another snapshot")
        if cursor_scope != scope:
            raise ValueError("The scene cursor belongs to another selector")
        if index >= size:
            raise ValueError("The scene cursor points outside the retained snapshot")
        return index


class RetainedScenes:
    """Keep a bounded number of snapshots so subsequent pages send only an ETag and cursor."""

    def __init__(self, capacity: int = 4):
        self._capacity = capacity
        self._graphs = OrderedDict()
        self._lock = RLock()

    def retain(self, snapshot) -> SceneGraph:
        graph = SceneGraph(snapshot)
        with self._lock:
            self._graphs[graph.revision_etag] = graph
            self._graphs.move_to_end(graph.revision_etag)
            if len(self._graphs) > self._capacity:
                self._graphs.popitem(last=False)
        return graph

    def get(self, etag: str) -> SceneGraph:
        with self._lock:
            try:
                graph = self._graphs[etag]
            except KeyError as error:
                raise RevisionConflictError("the snapshot is unavailable; provide the snapshot again") from error
            self._graphs.move_to_end(etag)
            return graph
