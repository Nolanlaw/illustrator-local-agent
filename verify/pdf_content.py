"""Collect measurable PDF paint, image placements and font uses in print space."""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace

from pypdf.generic import ArrayObject, ContentStream, StreamObject

from core.coords import Affine
from verify.pdfx_checker import _dictionary, _embedded, _resolve

DEVICE_SPACES = {
    "/DeviceCMYK": "CMYK", "/CMYK": "CMYK",
    "/DeviceRGB": "RGB", "/RGB": "RGB",
    "/DeviceGray": "GRAY", "/G": "GRAY",
}
DEFAULT_SPACES = {"CMYK": "/DefaultCMYK", "RGB": "/DefaultRGB", "GRAY": "/DefaultGray"}
PROCESS_INKS = ("/Cyan", "/Magenta", "/Yellow", "/Black")


@dataclass(frozen=True)
class Ink:
    space: str
    components: tuple[float, ...] = ()
    inks: tuple[str, ...] = ()

    @property
    def spots(self) -> tuple[str, ...]:
        return tuple(name[1:] for name in self.inks if name not in (*PROCESS_INKS, "/All", "/None"))

    @property
    def tac(self) -> float | None:
        if self.space == "CMYK" and len(self.components) == 4:
            return sum(self.components) * 100
        if len(self.inks) == len(self.components) and any(name in PROCESS_INKS for name in self.inks):
            return sum(value for name, value in zip(self.inks, self.components) if name in PROCESS_INKS) * 100
        return None

    @property
    def white(self) -> bool:
        if self.space == "GRAY":
            return self.components == (1.0,)
        if self.space == "RGB":
            return self.components == (1.0, 1.0, 1.0)
        return self.space == "CMYK" and self.components == (0.0, 0.0, 0.0, 0.0)


def _ink(spec, resources, seen=frozenset()) -> Ink:
    spec = _resolve(spec)
    if isinstance(spec, str):
        spaces = _dictionary(resources.get("/ColorSpace"))
        kind = DEVICE_SPACES.get(spec)
        name = DEFAULT_SPACES.get(kind, spec)
        if name in spaces and name not in seen:
            return _ink(spaces[name], resources, seen | {name})
        return Ink(kind or spec.lstrip("/"))
    if isinstance(spec, ArrayObject) and spec:
        kind = str(spec[0])
        if kind in ("/Separation", "/DeviceN") and len(spec) >= 2:
            inks = (str(spec[1]),) if kind == "/Separation" else tuple(map(str, _resolve(spec[1])))
            return Ink("SPOT", inks=inks)
        if kind == "/Indexed" and len(spec) >= 2:
            return _ink(spec[1], resources, seen)
        if kind == "/ICCBased" and len(spec) >= 2:
            count = _dictionary(spec[1]).get("/N")
            return Ink({1: "GRAY", 3: "RGB", 4: "CMYK"}.get(count, "ICCBased"))
        return Ink({"/CalGray": "GRAY", "/CalRGB": "RGB"}.get(kind, kind.lstrip("/")))
    return Ink("unobserved")


@dataclass(frozen=True)
class _State:
    matrix: Affine
    width: float = 1.0
    fill: Ink = Ink("GRAY", (0.0,))
    stroke: Ink = Ink("GRAY", (0.0,))
    fill_overprint: bool = False
    stroke_overprint: bool = False
    overprint_mode: int = 0
    font: object = None
    font_name: str | None = None
    font_size: float | None = None
    text_mode: int = 0


@dataclass
class PdfObservations:
    paints: list = field(default_factory=list)
    widths: list = field(default_factory=list)
    images: list = field(default_factory=list)
    fonts: list = field(default_factory=list)
    partial: set = field(default_factory=set)
    structure: dict = field(default_factory=lambda: dict.fromkeys((
        "form_placements", "max_form_depth", "graphics_groups", "clip_operators",
        "marked_content_blocks", "optional_content_blocks", "path_paint_operators",
        "text_show_operators", "image_placements",
    ), 0))


COLOR_SETTERS = {
    b"g": ("/DeviceGray", "fill"), b"G": ("/DeviceGray", "stroke"),
    b"rg": ("/DeviceRGB", "fill"), b"RG": ("/DeviceRGB", "stroke"),
    b"k": ("/DeviceCMYK", "fill"), b"K": ("/DeviceCMYK", "stroke"),
    b"cs": (None, "fill"), b"CS": (None, "stroke"),
    b"sc": (None, "fill"), b"scn": (None, "fill"),
    b"SC": (None, "stroke"), b"SCN": (None, "stroke"),
}
PAINT = {
    b"S": ("stroke",), b"s": ("stroke",), b"f": ("fill",), b"F": ("fill",), b"f*": ("fill",),
    b"B": ("fill", "stroke"), b"B*": ("fill", "stroke"), b"b": ("fill", "stroke"),
    b"b*": ("fill", "stroke"),
}
TEXT_PAINT = (b"Tj", b"TJ", b"'", b'"')


def _selected_color(state, operands, operator, resources):
    spec, role = COLOR_SETTERS[operator]
    if operator in (b"cs", b"CS"):
        ink = _ink(operands[0], resources)
        components = {"GRAY": (0.0,), "RGB": (0.0, 0.0, 0.0), "CMYK": (0.0, 0.0, 0.0, 1.0),
                      "SPOT": (1.0,) * len(ink.inks)}.get(ink.space, ())
    else:
        ink = _ink(spec, resources) if spec else getattr(state, role)
        components = tuple(float(value) for value in operands if not isinstance(value, str))
    return replace(state, **{role: replace(ink, components=components)})


def _extgstate(state, raw, resources):
    item = _dictionary(raw)
    changes = {}
    for key, attr, convert in (
        ("/OP", "stroke_overprint", bool), ("/op", "fill_overprint", bool),
        ("/OPM", "overprint_mode", int), ("/LW", "width", float),
    ):
        if key in item:
            value = _resolve(item[key])
            changes[attr] = convert(getattr(value, "value", value))
    if "/OP" in item and "/op" not in item:
        changes["fill_overprint"] = changes["stroke_overprint"]
    if font := _resolve(item.get("/Font")):
        raw_font, size = font
        key = raw_font if isinstance(raw_font, str) else None
        changes.update(font=_dictionary(_dictionary(resources.get("/Font")).get(key) if key else raw_font),
                       font_name=key, font_size=float(size))
    return replace(state, **changes)


def _image_tac(image):
    # Only use exact CMYK samples. The decoder can return RGB for conversions.
    with image.decode_as_image() as bitmap:
        if bitmap.mode == "CMYK":
            return max((sum(pixel) for pixel in bitmap.get_flattened_data()), default=0) * 100 / 255
    return None


def _inspect_image(result, label, image, resources, matrix, *, inline=False, sample=True):
    raw_space = image.get("/CS", image.get("/ColorSpace"))
    space = _ink(raw_space, resources)
    width, height = image.get("/W", image.get("/Width")), image.get("/H", image.get("/Height"))
    tac = None
    if sample and space.space == "CMYK":
        if not inline and isinstance(image, StreamObject) and str(raw_space) == "/DeviceCMYK" and "/Decode" not in image:
            try:
                tac = _image_tac(image)
            except (OSError, ValueError, TypeError, NotImplementedError):
                pass
        if tac is None:
            result.partial.add(f"{label}: CMYK image samples unavailable for TAC")
    result.images.append((label, width, height, matrix, space, tac))
    result.structure["image_placements"] += 1


def scan_page(page, reader, number: int, *, sample_images=True) -> PdfObservations:
    """Walk executed drawing operators, including Form XObject placements."""
    result = PdfObservations()
    user_unit = float(page.user_unit)
    if not math.isfinite(user_unit) or user_unit <= 0:
        raise ValueError("Invalid PDF UserUnit")
    active_forms = set()

    def visit(content, resources, state, source):
        stack = []
        text_matrix = Affine()
        for index, (operands, operator) in enumerate(content.operations):
            label = f"{source}@{index}"
            roles = ()
            if operator == b"q":
                result.structure["graphics_groups"] += 1
                stack.append(state)
            elif operator == b"Q":
                state = stack.pop()
            elif operator == b"cm":
                state = replace(state, matrix=state.matrix.compose(Affine(*map(float, operands))))
            elif operator == b"w":
                state = replace(state, width=float(operands[0]))
            elif operator == b"gs":
                state = _extgstate(state, _dictionary(resources.get("/ExtGState")).get(operands[0]), resources)
            elif operator in COLOR_SETTERS:
                state = _selected_color(state, operands, operator, resources)
            elif operator in PAINT:
                result.structure["path_paint_operators"] += 1
                roles = PAINT[operator]
            elif operator in (b"W", b"W*"):
                result.structure["clip_operators"] += 1
            elif operator in (b"BMC", b"BDC"):
                result.structure["marked_content_blocks"] += 1
                if operands and operands[0] == "/OC":
                    result.structure["optional_content_blocks"] += 1
            elif operator == b"Tf":
                key, size = operands
                state = replace(state, font=_dictionary(_dictionary(resources.get("/Font")).get(key)),
                                font_name=str(key), font_size=float(size))
            elif operator == b"Tr":
                state = replace(state, text_mode=int(operands[0]))
            elif operator == b"BT":
                text_matrix = Affine()
            elif operator == b"Tm":
                text_matrix = Affine(*map(float, operands))
            elif operator in TEXT_PAINT:
                result.structure["text_show_operators"] += 1
                transform = state.matrix.compose(text_matrix)
                scale = math.hypot(transform.c, transform.d)
                font = state.font or {}
                embedded = _embedded(font) if font else False
                size = abs(state.font_size * scale) if state.font_size is not None else None
                result.fonts.append((label, state.font_name, str(font.get("/BaseFont", "")), bool(font), embedded, size))
                roles = {0: ("fill",), 1: ("stroke",), 2: ("fill", "stroke")}.get(state.text_mode % 4, ())
            elif operator == b"Do":
                item = _dictionary(_dictionary(resources.get("/XObject")).get(operands[0]))
                location = f"{label}/{str(operands[0]).lstrip('/')}"
                subtype = item.get("/Subtype")
                if subtype == "/Image":
                    _inspect_image(result, location, item, resources, state.matrix, sample=sample_images)
                elif subtype == "/Form" and isinstance(item, StreamObject):
                    ref = getattr(item, "indirect_reference", None)
                    identity = (ref.idnum, ref.generation) if ref else id(item)
                    if identity in active_forms:
                        raise ValueError(f"Cyclic Form XObject: {location}")
                    active_forms.add(identity)
                    result.structure["form_placements"] += 1
                    result.structure["max_form_depth"] = max(result.structure["max_form_depth"], len(active_forms))
                    matrix = Affine(*map(float, _resolve(item.get("/Matrix", [1, 0, 0, 1, 0, 0]))))
                    form_resources = _dictionary(item.get("/Resources")) if "/Resources" in item else resources
                    visit(ContentStream(item, reader), form_resources,
                          replace(state, matrix=state.matrix.compose(matrix)), location)
                    active_forms.remove(identity)
                else:
                    result.partial.add(f"{location}: unsupported or missing XObject")
            elif operator == b"INLINE IMAGE":
                _inspect_image(result, label, operands["settings"], resources, state.matrix,
                               inline=True, sample=sample_images)
            elif operator == b"sh":
                shading = _dictionary(_dictionary(resources.get("/Shading")).get(operands[0]))
                result.paints.append((label, "fill", _ink(shading.get("/ColorSpace"), resources), False, 0))
                result.partial.add(f"{label}: shading samples unavailable for TAC and white overprint")
            for role in roles:
                ink = getattr(state, role)
                result.paints.append((label, role, ink, getattr(state, f"{role}_overprint"), state.overprint_mode))
                if ink.space in ("Pattern", "unobserved"):
                    result.partial.add(f"{label}: {ink.space} paint requires a separate color audit")
                if role == "stroke":
                    result.widths.append((label, abs(state.width) * state.matrix.minimum_scale()))
        if stack:
            raise ValueError(f"Unbalanced graphics state at {source}")

    if (contents := page.get_contents()) is not None:
        visit(contents, _dictionary(page.get("/Resources")),
              _State(Affine(user_unit, 0, 0, user_unit)), f"page {number}")
    return result
