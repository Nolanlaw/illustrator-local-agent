"""Compile a validated VectorOpPlan into one self-contained ExtendScript call."""

from __future__ import annotations

import json
from pathlib import Path

from backends.recipes import BLEND_ENVELOPE_ACTIONS, PATHFINDER_ACTIONS, OffsetPath, dieline_style, live_effect_xml
from core.coords import ArtboardCoordinates, POINTS_PER_UNIT
from core.dieline import spot_key
from core.prepress_model import ByUUID, parse_scene, selector_key
from ir.schema import (
    ApplyLiveEffect, ApplyOffsetPath, BooleanPathfinder, CreateText, ExportPdfxPreset, GroupItems,
    ManageBlendOrEnvelope, RelinkOrEmbedImage, SetClipMask, SetDielineLock, Shape, Targeted,
)
from ir.validator import PlanValidation
from profiles.loader import PrepressProfile

SCRIPT = Path(__file__).resolve().parents[1] / "backends" / "illustrator_es3.jsx"
EXTENSIONS = SCRIPT.with_name("illustrator_phase23_es3.jsx")
LEGACY = frozenset({"create_rect", "create_ellipse", "create_text", "set_style", "set_overprint",
                    "set_dieline_lock", "apply_live_effect", "transform_item", "group_items", "set_clip_mask",
                    "apply_dataset_row", "export_pdfx_preset"})


def _target(selector, items):
    if isinstance(selector, ByUUID) and (item := items.get(selector_key(selector))) and item.agent_id:
        return {"agent_id": item.agent_id}
    return selector.model_dump(mode="json", by_alias=True)


def _print_policy(profile, scene, observed):
    return {
        "protected_items": [_target(ref, observed) for ref in scene.protected_items] if scene else [],
        "protected_spots": sorted({spot_key(name) for name in scene.protected_spots}) if scene else [],
        "color_spaces": profile.color_spaces,
        "forbid_white_overprint": profile.forbid_white_overprint,
        "max_tac_percent": profile.max_tac_percent,
        "min_stroke_pt": profile.min_stroke_pt,
        "min_font_pt": profile.min_font_pt,
        "spot_rules": {"$" + spot_key(name): {"overprint": rule.overprint, "stroke_only": rule.stroke_only}
                       for rule in profile.specialty_spots.values() for name in rule.names},
    }


def _render(config, extended):
    script = SCRIPT.read_text(encoding="utf-8")
    if extended:
        script = script.replace("/* PHASE23_FUNCTIONS */", EXTENSIONS.read_text(encoding="utf-8"), 1)
    payload = json.dumps(config, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return script.replace("__VECTOR_OP_PLAN_CONFIG__", payload, 1)


def compile_plan(validated: PlanValidation, *, source_path: str | Path, draft_path: str | Path,
                 output_path: str | Path) -> str:
    """Generate deterministic ES3 for absolute, distinct source, draft and staging paths."""
    if not validated.passed:
        raise ValueError("Compile only a plan that passed static validation")
    paths = [Path(path) for path in (source_path, draft_path, output_path)]
    if not all(path.is_absolute() for path in paths) or len(set(paths)) != 3:
        raise ValueError("Supply distinct absolute source, draft and staging paths")

    plan, scene, profile = validated.plan, validated.scene, validated.profile
    assert plan is not None
    frame = ArtboardCoordinates((0, 0, 1, -1), unit=plan.unit)
    points = POINTS_PER_UNIT[plan.unit]
    observed = {key: item for item in scene.items for key in item.keys} if scene else {}
    steps = plan.canonical_data()["ops"]
    for op, step in zip(plan.ops, steps):
        if isinstance(op, (Shape, CreateText)):
            step["position_pt"] = frame.to_native((op.x, op.y))
            step["size_pt"] = (op.width * points, op.height * points) if op.width is not None else None
        if isinstance(op, Targeted):
            step["target"] = _target(op.target, observed)
        if isinstance(op, (GroupItems, BooleanPathfinder, ManageBlendOrEnvelope)):
            step["items"] = [_target(ref, observed) for ref in op.items]
        if isinstance(op, SetClipMask):
            step["group"], step["mask"] = (_target(ref, observed) for ref in (op.group, op.mask))
        if isinstance(op, SetDielineLock) and op.recipe is not None:
            patch = dieline_style(op.recipe, profile)
            patch["stroke"] = patch["stroke"].model_dump(mode="json")
            step["dieline_style"] = patch
        if isinstance(op, ApplyLiveEffect):
            step["effect_xml"] = {str(scale): live_effect_xml(op.effect, points_to_host=1 / scale)
                                  for scale in (1, 10)}
        if isinstance(op, ApplyOffsetPath):
            effect = OffsetPath(name="Adobe Offset Path", offset_pt=op.offset_pt, join=op.join, miter_limit=op.miter_limit)
            step["effect_xml"] = {str(scale): live_effect_xml(effect, points_to_host=1 / scale) for scale in (1, 10)}
        if isinstance(op, BooleanPathfinder):
            step["action"] = PATHFINDER_ACTIONS[op.mode]
        if isinstance(op, ManageBlendOrEnvelope):
            step["action"] = BLEND_ENVELOPE_ACTIONS[op.mode]
        if isinstance(op, RelinkOrEmbedImage) and op.path:
            step["path"] = Path(op.path).as_posix()
        if isinstance(op, ExportPdfxPreset):
            recipe = op.output_intent or profile.output_intent
            assert recipe is not None
            step["pdf"] = recipe.model_dump(mode="json")
            bleed = profile.min_bleed_mm if op.bleed_mm is None else op.bleed_mm
            step["pdf"]["bleed_pt"] = bleed * POINTS_PER_UNIT["mm"]

    source, draft, output = paths
    config = {
        "source": source.as_posix(), "draft": draft.as_posix(), "output": output.as_posix(),
        "artboard_index": plan.artboard_index, "points_per_unit": points,
        "steps": steps, "agent_ids": validated.created_agent_ids,
        "authorized_steps": sorted(validated.authorized_steps),
        **_print_policy(profile, scene, observed),
    }
    return _render(config, any(step["op"] not in LEGACY for step in steps))


def compile_batch_variant(request, *, source: Path, draft: Path, editable: Path, pdf: Path,
                          dataset_name, bindings):
    files = (source, draft, editable, pdf)
    if not all(path.is_absolute() for path in files) or len(set(files)) != len(files):
        raise ValueError("A batch variant needs four distinct absolute file paths")
    profile = PrepressProfile.model_validate_json(json.dumps(request["work_order"]))
    scene = parse_scene(request["scene"]) if request["scene"] else None
    observed = {key: item for item in scene.items for key in item.keys} if scene else {}
    bindings = [
        {**entry, "target": _target(ByUUID(item_uuid=entry["target"]["item_uuid"]), observed)}
        if "item_uuid" in entry["target"] else entry for entry in bindings
    ]
    step = {"op": "batch_variant", "step_id": "batch_variant", "dataset": dataset_name, "bindings": bindings}
    config = {
        "source": source.as_posix(), "draft": draft.as_posix(), "output": editable.as_posix(),
        "artboard_index": request["artboard_index"], "points_per_unit": 1,
        "steps": [step], "agent_ids": {},
        "authorized_steps": ["batch_variant"] if request["allow_dieline_changes"] else [],
        "batch_pdf": {**request["output_intent"], "path": pdf.as_posix(),
                      "bleed_pt": request["bleed_mm"] * POINTS_PER_UNIT["mm"]},
        **_print_policy(profile, scene, observed),
    }
    return _render(config, True)
