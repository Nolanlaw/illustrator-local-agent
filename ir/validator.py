"""Dry-run a VectorOpPlan and track identities, colors and lock scope between steps."""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from pydantic import ValidationError

from backends.recipes import dieline_style
from core.dieline import spot_key
from core.prepress_model import CMYK, Gray, Paint, SceneSnapshot, Spot, is_process_white, parse_scene, selector_key
from core.wal import request_digest
from ir.schema import (
    ApplyDatasetRow, ApplyOffsetPath, ApplyVariableStrokeProfile, BooleanPathfinder,
    CreateRepeat, CreateText, CreatesItem, EditTextStyleATE, ExportPdfxPreset, GroupItems,
    ImageTraceExpand, ManageBlendOrEnvelope, RecolorSwatches, RelinkOrEmbedImage, SetClipMask,
    SetDielineLock, SetOverprint, Shape, StepRef, Target, Targeted, TransformItem, VectorOpPlan,
)
from profiles.loader import PrepressProfile, load_profile


@dataclass
class PlanValidation:
    profile: PrepressProfile
    plan: VectorOpPlan | None = None
    scene: SceneSnapshot | None = None
    plan_sha256: str | None = None
    issues: list[dict] = field(default_factory=list)
    created_agent_ids: dict[str, str] = field(default_factory=dict)
    authorized_steps: frozenset[str] = frozenset()

    @property
    def passed(self) -> bool:
        return self.plan is not None and not self.issues

    def issue(self, check_id, message, *, step_id=None, location=()):
        self.issues.append({"check_id": check_id, "severity": "error", "step_id": step_id,
                            "location": list(location), "message": message})

    def report(self) -> dict:
        return {"passed": self.passed, "plan_sha256": self.plan_sha256, "profile": self.profile.profile_id,
                "issues": self.issues, "created_agent_ids": self.created_agent_ids if self.passed else {}}


@dataclass(eq=False)
class _Item:
    kind: str
    label: str
    parent: _Item | None = None
    fill: Paint | None = None
    stroke: Paint | None = None
    stroke_width_pt: float | None = None
    fill_overprint: bool = False
    stroke_overprint: bool = False
    dieline_locked: bool = False
    explicitly_locked: bool = False


class _Inventory:
    def __init__(self, scene: SceneSnapshot | None):
        self.items: dict[tuple[str, str], _Item] = {}
        self.results: dict[str, _Item] = {}
        self.spots = {spot_key(name) for name in scene.protected_spots} if scene else set()
        if scene:
            for item in scene.items:
                node = _Item(item.kind, item.keys[0][1], fill=item.fill, stroke=item.stroke,
                             stroke_width_pt=item.stroke_width_pt, fill_overprint=item.fill_overprint,
                             stroke_overprint=item.stroke_overprint, dieline_locked=item.dieline_locked)
                for key in item.keys:
                    self.items[key] = node
            for item in scene.items:
                if item.parent is not None:
                    self.items[item.keys[0]].parent = self.items[selector_key(item.parent)]
            for protected in scene.protected_items:
                self.items[selector_key(protected)].explicitly_locked = True

    def resolve(self, target: Target) -> _Item | None:
        if isinstance(target, StepRef):
            return self.results.get(target.step_id)
        return self.items.get(selector_key(target))

    def protected(self, item: _Item) -> bool:
        return item.dieline_locked or item.explicitly_locked or any(
            isinstance(ink, Spot) and spot_key(ink.name) in self.spots for ink in (item.fill, item.stroke)
        )

    @staticmethod
    def within(item, ancestor):
        while item is not None:
            if item is ancestor:
                return True
            item = item.parent
        return False

    def blocks(self, item: _Item) -> bool:
        return any(self.protected(other) and (self.within(item, other) or self.within(other, item))
                   for other in self.items.values())

    def consume(self, items):
        def survives(node):
            return not any(self.within(node, operand) for operand in items)

        self.items = {key: item for key, item in self.items.items() if survives(item)}
        self.results = {key: item for key, item in self.results.items() if survives(item)}


def _print_style(item: _Item, patch: dict, profile: PrepressProfile, issue):
    if item.kind not in ("path", "mask", "text") and patch.keys() - {"opacity_percent"}:
        issue("target_kind", "Paint and overprint changes require a path or text frame.")
        return
    for key, value in patch.items():
        if key != "opacity_percent":
            setattr(item, key, value)
    for role in ("fill", "stroke"):
        ink = getattr(item, role)
        overprint = getattr(item, f"{role}_overprint")
        if ink is None:
            if patch.get(f"{role}_overprint") is True:
                issue("overprint_no_paint", f"The {role} has no recorded paint to overprint.")
            if role in patch:
                setattr(item, f"{role}_overprint", False)
            continue
        if ink.space not in profile.color_spaces:
            issue("color_space", f"{ink.space} {role} is outside the work-order color spaces.")
        if isinstance(ink, CMYK) and profile.max_tac_percent is not None:
            tac = sum(ink.channels)
            if tac > profile.max_tac_percent + 1e-9:
                issue("tac", f"{role} TAC {tac:g}% exceeds {profile.max_tac_percent:g}%.")
        if overprint and is_process_white(ink) and profile.forbid_white_overprint:
            issue("white_overprint", f"Process-white {role} must knock out.")
        if isinstance(ink, Spot) and (rule := profile.spot_rule(ink.name)):
            if (rule.stroke_only and role == "fill") or rule.overprint != overprint:
                issue("spot_overprint", f"{ink.name} {role} does not follow the work-order overprint rule.")
    if item.stroke is not None and (item.stroke_width_pt is None or item.stroke_width_pt < profile.min_stroke_pt):
        issue("stroke_width", f"A painted stroke requires at least {profile.min_stroke_pt:g} pt.")


def _validate_recolor(step, inventory, profile, authorized, issue):
    protected_inks = inventory.spots | {
        spot_key(name) for name in (profile.specialty_spots["dieline"].names
                                    if "dieline" in profile.specialty_spots else ())
    }
    for change in step.changes:
        color = change.color
        space = "SPOT" if change.mode == "global_spot" else color.space
        if space not in profile.color_spaces:
            issue("color_space", f"{space} swatch is outside the work-order color spaces.")
        if isinstance(color, CMYK) and change.mode == "swatch" and profile.max_tac_percent is not None:
            if sum(color.channels) > profile.max_tac_percent + 1e-9:
                issue("tac", f"{change.name} exceeds the work-order TAC.")
        if not authorized and (spot_key(change.name) in protected_inks or
                               isinstance(color, Spot) and spot_key(color.name) in protected_inks):
            issue("dieline_lock", f"{change.name} uses a protected spot ink.")
        if change.mode == "global_spot":
            for member in dict.fromkeys(inventory.items.values()):
                patch = {}
                for role in ("fill", "stroke"):
                    ink = getattr(member, role)
                    if isinstance(ink, Spot) and spot_key(ink.name) == spot_key(change.name):
                        patch[role] = ink.model_copy(update={
                            "name": color.name if isinstance(color, Spot) else ink.name,
                            "alternate_cmyk": color.alternate_cmyk if isinstance(color, Spot) else color.channels,
                        })
                if patch:
                    if not authorized and inventory.blocks(member):
                        issue("dieline_lock", f"{change.name} is used by protected artwork.")
                    _print_style(member, patch, profile, issue)


def validate_plan(raw_plan: VectorOpPlan | dict, *, profile="offset_packaging_v1",
                  scene: SceneSnapshot | dict | None = None, authorized_steps: list[str] | None = None
                  ) -> PlanValidation:
    """Validate JSON and dry-run its state changes without starting Illustrator or writing files."""
    work_order = profile if isinstance(profile, PrepressProfile) else load_profile(profile)
    result = PlanValidation(work_order, authorized_steps=frozenset(authorized_steps or []))
    try:
        plan = (raw_plan if isinstance(raw_plan, VectorOpPlan) else
                VectorOpPlan.model_validate_json(json.dumps(raw_plan, ensure_ascii=True, allow_nan=False)))
    except ValidationError as error:
        for entry in error.errors(include_input=False, include_context=False, include_url=False):
            result.issue("schema", entry["msg"], location=entry["loc"])
        return result
    except (ValueError, TypeError) as error:
        result.issue("schema", str(error))
        return result
    result.plan = plan
    result.plan_sha256 = request_digest(plan.canonical_data())
    if scene is not None:
        try:
            result.scene = parse_scene(scene)
        except (ValueError, TypeError) as error:
            result.issue("scene_schema", str(error))
            return result
        snapshot = result.scene
        if snapshot.document_id not in (None, plan.document_id) or snapshot.revision not in (None, plan.expected_revision):
            result.issue("revision_conflict", "The scene belongs to a different document or saved revision.")
        if snapshot.artboards and all(board.index != plan.artboard_index for board in snapshot.artboards):
            result.issue("artboard_index", "The requested artboard is absent from the scene.")

    ids = [step.step_id for step in plan.ops]
    if len(ids) != len(set(ids)):
        result.issue("duplicate_step_id", "Step IDs must be unique within a plan.")
        return result
    for step_id in sorted(result.authorized_steps - set(ids)):
        result.issue("unknown_authorization", "An authorization must name a step in this plan.", step_id=step_id)
    inventory = _Inventory(result.scene)

    for step in plan.ops:
        def issue(check_id, message):
            result.issue(check_id, message, step_id=step.step_id)

        selectors = (step.items if isinstance(step, (GroupItems, BooleanPathfinder, ManageBlendOrEnvelope)) else [step.group, step.mask]
                     if isinstance(step, SetClipMask) else [step.target] if isinstance(step, Targeted) else [])
        targets = []
        for selector in selectors:
            item = inventory.resolve(selector)
            if item is None:
                if isinstance(selector, StepRef):
                    issue("unresolved_ref", f"Step {selector.step_id} must already have produced an item.")
                else:
                    issue("unknown_target", f"Include {selector_key(selector)[1]} in the scene inventory.")
                continue
            targets.append(item)
            if step.step_id not in result.authorized_steps and inventory.blocks(item):
                issue("dieline_lock", f"{item.label} is a confirmed tooling item or related to one.")
        if len(selectors) != len(targets):
            continue
        if len(targets) != len(set(targets)):
            issue("duplicate_target", "An operation cannot use the same item twice, including under an alias.")
            continue

        item = targets[0] if targets else None
        if isinstance(step, CreatesItem):
            agent_id = step.agent_id or "vop-" + request_digest([plan.document_id, plan.operation_key, step.step_id])[:32]
            key = "agent_id", agent_id
            if key in inventory.items:
                issue("duplicate_agent_id", f"An item already uses {agent_id}.")
                continue
            kind = "text" if isinstance(step, CreateText) else "path" if isinstance(step, Shape) else "group"
            item = _Item(kind, agent_id)
            inventory.items[key] = item
            result.created_agent_ids[step.step_id] = agent_id

        style = getattr(step, "style", None)
        if isinstance(step, CreateText):
            item.fill = Gray(space="GRAY", black_percent=100)
            if work_order.min_font_pt is not None and step.font_size_pt < work_order.min_font_pt:
                issue("font_size", f"Text must be at least {work_order.min_font_pt:g} pt.")
        if style is not None:
            _print_style(item, {name: getattr(style, name) for name in style.model_fields_set}, work_order, issue)
        if isinstance(step, SetOverprint):
            flags = {f"{role}_overprint": value for role in ("fill", "stroke")
                     if (value := getattr(step, role)) is not None}
            _print_style(item, flags, work_order, issue)
        elif isinstance(step, SetDielineLock):
            if step.recipe is not None:
                try:
                    style = dieline_style(step.recipe, work_order)
                    if item.kind != "path":
                        issue("target_kind", "The dieline stroke recipe requires a path.")
                    else:
                        _print_style(item, style, work_order, issue)
                except ValueError as error:
                    issue("dieline_recipe", str(error))
            item.dieline_locked = step.locked
            if step.locked and inventory.items.get(("agent_id", item.label)) is not item:
                agent_id = "vop-" + request_digest([plan.document_id, plan.operation_key, step.step_id])[:32]
                key = "agent_id", agent_id
                if key in inventory.items:
                    issue("duplicate_agent_id", f"An item already uses {agent_id}.")
                else:
                    inventory.items[key] = item
                    item.label = agent_id
                    result.created_agent_ids[step.step_id] = agent_id
        elif isinstance(step, TransformItem) and step.stroke_scale_percent != 100:
            for member in dict.fromkeys(inventory.items.values()):
                if inventory.within(member, item) and member.stroke is not None:
                    _print_style(member, {"stroke_width_pt": member.stroke_width_pt * step.stroke_scale_percent / 100},
                                 work_order, issue)
        elif isinstance(step, GroupItems):
            if len({member.parent for member in targets}) != 1:
                issue("group_parent", "All group members must be direct siblings.")
            else:
                item.parent = targets[0].parent
                for member in targets:
                    member.parent = item
        elif isinstance(step, SetClipMask):
            group, mask = targets
            if group.kind != "group" or mask.kind not in ("path", "mask") or mask.parent is not group:
                issue("clip_target", "The mask must be a path directly inside the clipping group.")
        elif isinstance(step, ApplyDatasetRow):
            if step.step_id not in result.authorized_steps and any(
                inventory.protected(node) for node in inventory.items.values()
            ):
                issue("dieline_lock", "A native data set can change any bound artwork, including confirmed tooling.")
        elif isinstance(step, ExportPdfxPreset):
            if step.step_id != ids[-1]:
                issue("export_order", "PDF/X-4 export must be the final step.")
            if step.output_intent is None and work_order.output_intent is None:
                issue("output_intent", "Provide a registered PDF/X-4 preset and output intent for this work order.")
            if step.bleed_mm is not None and step.bleed_mm < work_order.min_bleed_mm:
                issue("bleed", f"Export must use at least {work_order.min_bleed_mm:g} mm bleed.")
        elif isinstance(step, (BooleanPathfinder, ManageBlendOrEnvelope)):
            if len({member.parent for member in targets}) != 1:
                issue("action_parent", "Native action operands must be direct siblings.")
            elif isinstance(step, BooleanPathfinder) and any(member.kind != "path" for member in targets):
                issue("target_kind", "Pathfinder requires closed path operands.")
            elif isinstance(step, ManageBlendOrEnvelope) and len(targets) == 1 and targets[0].kind not in ("group", "other"):
                issue("target_kind", "Expand/release requires live blend or envelope artwork.")
            else:
                item.parent = targets[0].parent
                if not isinstance(step, BooleanPathfinder) or not step.keep_originals:
                    inventory.consume(targets)
        elif isinstance(step, CreateRepeat):
            item.parent = targets[0].parent
            targets[0].parent = item
        elif isinstance(step, ApplyOffsetPath):
            if item.kind not in ("path", "text", "group"):
                issue("target_kind", "Offset Path needs a path, text or group.")
        elif isinstance(step, ApplyVariableStrokeProfile):
            if item.kind != "path" or item.stroke is None:
                issue("target_kind", "A variable-width graphic style requires a painted path stroke.")
        elif isinstance(step, EditTextStyleATE):
            if item.kind != "text":
                issue("target_kind", "ATE style edits require a text frame.")
            if step.character and step.character.size_pt is not None and work_order.min_font_pt is not None:
                if step.character.size_pt < work_order.min_font_pt:
                    issue("font_size", f"Text must be at least {work_order.min_font_pt:g} pt.")
            if step.outline:
                item.kind = "group"
        elif isinstance(step, RecolorSwatches):
            _validate_recolor(step, inventory, work_order, step.step_id in result.authorized_steps, issue)
        elif isinstance(step, (ImageTraceExpand, RelinkOrEmbedImage)):
            if item.kind not in ("image", "linked_image"):
                issue("target_kind", "The operation requires placed or raster image artwork.")
            if isinstance(step, ImageTraceExpand) or step.mode != "relink":
                item.kind = "group"

        if item is not None:
            inventory.results[step.step_id] = item

    return result
