"""Apply a versioned print work order to a scene snapshot or an exported PDF."""

from __future__ import annotations

import math
import re
from pathlib import Path

from pypdf import PdfReader

from core.coords import Affine, POINTS_PER_UNIT
from core.dieline import DielineProtections
from core.prepress_model import CMYK, ItemSelector, SceneSnapshot, Spot, is_process_white, parse_scene, selector_key
from profiles.loader import Name, PrepressProfile, StrictModel, load_profile
from verify.pdf_content import Ink, scan_page
from verify.pdfx_checker import _box, _contains

CHECKS = {
    "bleed": ("error", "Extend the bleed on every side to the work-order minimum and export again."),
    "stroke_width": ("error", "Increase the printed stroke width."),
    "tac": ("error", "Reduce CMYK ink coverage using the agreed print condition."),
    "white_overprint": ("error", "Set process-white artwork to knock out. Use a dedicated spot for white ink."),
    "effective_dpi": ("error", "Use a higher-resolution image or reduce its placed size."),
    "missing_link": ("error", "Relink the placed image and recapture the scene."),
    "missing_or_fallback_font": ("error", "Restore the requested typeface before exporting."),
    "font_embedding": ("error", "Embed the typeface in the PDF or use an embeddable typeface."),
    "font_size": ("error", "Increase the printed text size."),
    "overset_text": ("error", "Expand the text frame or revise the copy so that all text fits."),
    "color_space": ("error", "Convert the artwork to a work-order color space."),
    "spot_overprint": ("error", "Apply the work-order stroke and overprint rule to this specialty spot."),
    "dieline_lock": ("error", "Leave confirmed tooling intact or explicitly authorize this step."),
    "dieline_layer_hint": ("warning", "Confirm the tooling objects by agent_id, item_uuid or spot name."),
    "source_observations": ("warning", "Check this evidence in the editable source scene."),
    "pdf_content_coverage": ("warning", "Inspect this artwork with the printer's separations and ink coverage tools."),
    "separations": ("warning", "Confirm the named spot plates with the print shop."),
}


class ProposedChange(StrictModel):
    step_id: Name
    operation: Name
    target: ItemSelector


class _Report:
    def __init__(self, profile: PrepressProfile):
        self.profile = profile
        self.issues = {name: [] for name in CHECKS}
        self.spots = set()

    def issue(self, name, where, **data):
        self.issues[name].append({"where": where, **data})

    def result(self, source):
        checks = []
        for name, (severity, action) in CHECKS.items():
            issues = self.issues[name]
            evidence = {"findings": issues}
            if name == "separations":
                evidence["spot_names"] = sorted(self.spots, key=str.casefold)
            checks.append({"check_id": name, "severity": severity, "passed": not issues,
                           "evidence": evidence, "recovery_action": action if issues else None})
        return {"passed": all(check["passed"] for check in checks if check["severity"] == "error"),
                "profile": self.profile.profile_id, "source": source, "checks": checks,
                "separations": sorted(self.spots, key=str.casefold)}

    def bleed(self, label, margins):
        if self.profile.min_bleed_mm and (
            margins is None or min(margins) + 0.005 < self.profile.min_bleed_mm
        ):
            self.issue("bleed", label, sides_mm=margins, required_mm=self.profile.min_bleed_mm)

    def color_space(self, label, space):
        if space not in self.profile.color_spaces:
            self.issue("color_space", label, space=space, allowed=self.profile.color_spaces)

    def print_ink(self, label, role, space, spots=(), tac=None, white=False, overprint=False, **details):
        self.color_space(label, space)
        self.tac(label, tac)
        if white and overprint and self.profile.forbid_white_overprint:
            self.issue("white_overprint", label, role=role, space=space, **details)
        for name in spots:
            self.spots.add(name)
            rule = self.profile.spot_rule(name)
            if rule is not None and (rule.overprint != overprint or (rule.stroke_only and role != "stroke")):
                self.issue("spot_overprint", label, spot=name, role=role, overprint=overprint,
                           required_overprint=rule.overprint, stroke_only=rule.stroke_only)

    def tac(self, label, percent):
        limit = self.profile.max_tac_percent
        if limit is not None and percent is not None and percent > limit + 1e-9:
            self.issue("tac", label, tac_percent=percent, maximum=limit)

    def stroke(self, label, width):
        if width < self.profile.min_stroke_pt:
            self.issue("stroke_width", label, width_pt=width, minimum=self.profile.min_stroke_pt)

    def image_dpi(self, label, width_px, height_px, matrix):
        sides = math.hypot(matrix.a, matrix.b), math.hypot(matrix.c, matrix.d)
        if not width_px or not height_px or min(sides) <= 0 or matrix.a * matrix.d == matrix.b * matrix.c:
            self.issue("effective_dpi", label, reason="Image size or placement is degenerate")
            return
        dpi = (72 * width_px / sides[0], 72 * height_px / sides[1])
        if min(dpi) + 1e-9 < self.profile.min_effective_dpi:
            self.issue("effective_dpi", label, dpi=dpi, minimum=self.profile.min_effective_dpi)

    def font_size(self, label, size):
        if self.profile.min_font_pt is not None and size is not None and size < self.profile.min_font_pt:
            self.issue("font_size", label, size_pt=size, minimum=self.profile.min_font_pt)


def _profile(value: PrepressProfile | str) -> PrepressProfile:
    return value if isinstance(value, PrepressProfile) else load_profile(value)


def check_scene(snapshot: SceneSnapshot | dict | str | bytes, profile: PrepressProfile | str = "offset_packaging_v1",
                *, proposed_changes: list[dict] | None = None, authorized_steps: list[str] | None = None) -> dict:
    scene = parse_scene(snapshot)
    report = _Report(_profile(profile))
    locks = DielineProtections(scene)
    for board in scene.artboards:
        report.bleed(f"artboard {board.index}", board.bleed_mm)
    if not scene.artboards:
        report.bleed("scene", None)
    for item in scene.items:
        label = item.agent_id or item.item_uuid
        for role in ("fill", "stroke"):
            color = getattr(item, role)
            if color is not None:
                report.print_ink(label, role, color.space,
                                 spots=(color.name,) if isinstance(color, Spot) else (),
                                 tac=sum(color.channels) if isinstance(color, CMYK) else None,
                                 white=is_process_white(color), overprint=getattr(item, f"{role}_overprint"))
        if item.stroke is not None:
            report.stroke(label, item.stroke_width_pt)
        if item.image is not None:
            image = item.image
            if image.color_space is not None:
                report.color_space(label, image.color_space)
            if not image.link_available:
                report.issue("missing_link", label, source_path=image.source)
            report.image_dpi(label, image.width_px, image.height_px, Affine(*image.matrix))
        if item.kind == "text":
            if item.overset is True:
                report.issue("overset_text", label, overset=True)
            if item.overset is None or not item.fonts:
                report.issue("source_observations", label, overset_seen=item.overset is not None,
                             fonts_seen=bool(item.fonts))
        for font in item.fonts:
            if font.resolved is None or font.requested.casefold() != font.resolved.casefold():
                report.issue("missing_or_fallback_font", label, requested=font.requested, resolved=font.resolved)
            if report.profile.require_embedded_fonts and font.embedded is False:
                report.issue("font_embedding", label, font=font.resolved)
            report.font_size(label, font.size_pt)
        if not locks.blocks(item.keys[0]):
            hints = [name for name in report.profile.dieline_layer_hints
                     if re.search(r"(?<!\w)" + re.escape(name) + r"(?!\w)", item.layer, re.I)
                     or (not name.isascii() and name in item.layer)]
            if hints:
                report.issue("dieline_layer_hint", label, layer=item.layer, matches=hints)
    permitted = set(authorized_steps or [])
    for raw in proposed_changes or []:
        change = ProposedChange.model_validate(raw)
        key = selector_key(change.target)
        if key not in locks.items:
            raise ValueError(f"Proposed change references an unknown scene item: {key}")
        if locks.blocks(key) and change.step_id not in permitted:
            report.issue("dieline_lock", key[1], step_id=change.step_id, operation=change.operation)
    return report.result("scene")


def check_pdf(path: str | Path, profile: PrepressProfile | str = "offset_packaging_v1") -> dict:
    """Check print-space observations from the exported page description.

    PDF does not retain Illustrator's requested fonts, external link status,
    overset text, or edit permissions. These require the source scene.
    """
    report = _Report(_profile(profile))
    with PdfReader(path) as reader:
        if reader.is_encrypted or not reader.pages:
            raise ValueError("DRC requires an unencrypted PDF with at least one page")
        for number, page in enumerate(reader.pages, 1):
            media, trim, bleed = (_box(page, key) for key in ("/MediaBox", "/TrimBox", "/BleedBox"))
            margins = None
            if _contains(media, bleed) and _contains(bleed, trim):
                factor = float(page.user_unit) / POINTS_PER_UNIT["mm"]
                margins = [(trim[0] - bleed[0]) * factor, (bleed[3] - trim[3]) * factor,
                           (bleed[2] - trim[2]) * factor, (trim[1] - bleed[1]) * factor]
            report.bleed(f"page {number}", margins)
            observations = scan_page(page, reader, number)
            for label, role, ink, overprint, mode in observations.paints:
                report.print_ink(label, role, ink.space, ink.spots, ink.tac, ink.white, overprint, opm=mode)
            for label, width in observations.widths:
                report.stroke(label, width)
            for label, width, height, matrix, ink, tac in observations.images:
                if ink.space != "unobserved":
                    report.color_space(label, ink.space)
                report.spots.update(ink.spots)
                report.tac(label, tac)
                report.image_dpi(label, width, height, matrix)
            for label, resource, name, defined, embedded, size in observations.fonts:
                if not defined:
                    report.issue("missing_or_fallback_font", label, font_resource=resource)
                if report.profile.require_embedded_fonts and not embedded:
                    report.issue("font_embedding", label, font=name or resource)
                report.font_size(label, size)
            for note in sorted(observations.partial):
                report.issue("pdf_content_coverage", f"page {number}", reason=note)
    report.issue("source_observations", "PDF", unobservable=[
        "dieline_lock", "missing_link", "original_font_substitution", "overset_text",
    ])
    return report.result("pdf")
