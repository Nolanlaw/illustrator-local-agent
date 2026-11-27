"""Render aligned PDF regions at native resolution and measure pixel differences."""

from __future__ import annotations

import math
from contextlib import closing
from importlib.metadata import version
from pathlib import Path

import pypdfium2 as pdfium
from PIL import Image, ImageChops

from verify.pdfium_runtime import PDFIUM_LOCK


def _render(path: str | Path, page_index: int, rect, dpi: float):
    scale = dpi / 72.0
    with PDFIUM_LOCK, pdfium.PdfDocument(path) as document:
        if page_index >= len(document):
            raise IndexError(f"Page index {page_index} outside a {len(document)}-page document")
        with closing(document[page_index]) as page:
            width, height = page.get_size()
            x0, y0, x1, y1 = rect if rect is not None else (0, 0, width, height)
            if not (0 <= x0 < x1 <= width and 0 <= y0 < y1 <= height):
                raise ValueError("The crop must fit on the rendered page (top-left origin, PDF canvas units)")
            # PDFium rounds crop amounts up. An integer pixel window preserves
            # alignment with the same rectangle taken from the entire page.
            full_w, full_h = math.ceil(width * scale), math.ceil(height * scale)
            window = (math.floor(x0 * scale), math.floor(y0 * scale),
                      math.ceil(x1 * scale), math.ceil(y1 * scale))
            left, top, right, bottom = window
            if Image.MAX_IMAGE_PIXELS is not None and (right - left) * (bottom - top) > Image.MAX_IMAGE_PIXELS:
                raise ValueError("Select a smaller region or a lower render DPI")
            cuts = (left, full_h - bottom, full_w - right, top)
            crop = tuple((pixels - 0.25) / scale if pixels else 0 for pixels in cuts)
            with closing(page.render(scale=scale, crop=crop, rev_byteorder=True, draw_annots=False)) as bitmap:
                return bitmap.to_pil().convert("RGB"), window, (width, height)


def compare_pdf_pages(reference_pdf: str | Path, candidate_pdf: str | Path, *, page_index: int = 0,
                      rect=None, dpi: float = 72.0, tolerance: int = 0) -> dict:
    """Compare one zero-based page. Rectangles use top-left (x0,y0,x1,y1).

    The threshold is the maximum RGB-channel delta allowed per pixel. Similarity
    is one minus mean absolute RGB error divided by 255, including small deltas.
    """
    if type(page_index) is not int or page_index < 0 or not math.isfinite(dpi) or not 0 < dpi <= 2400:
        raise ValueError("Provide a nonnegative page index and a render DPI in (0, 2400]")
    if type(tolerance) is not int or not 0 <= tolerance <= 255:
        raise ValueError("Pixel tolerance must be an integer from 0 through 255")
    if rect is not None and (len(rect) != 4 or not all(math.isfinite(value) for value in rect)):
        raise ValueError("The crop requires four finite PDF canvas coordinates")

    reference, window, ref_size = _render(reference_pdf, page_index, rect, dpi)
    candidate, _, cand_size = _render(candidate_pdf, page_index, rect, dpi)
    comparable = reference.size == candidate.size and ref_size == cand_size
    result = {
        "passed": False, "comparable": comparable, "page_index": page_index,
        "dpi": dpi, "tolerance": tolerance, "window_px": window,
        "reference_page_size": ref_size, "candidate_page_size": cand_size,
        "similarity": None, "changed_pixels": None, "changed_fraction": None,
        "changed_bbox_px": None, "changed_bbox_page_px": None,
        "engines": {"pypdfium2": version("pypdfium2"), "pdfium": str(pdfium.PDFIUM_INFO), "pillow": version("Pillow")},
    }
    if not comparable:
        return result
    delta = ImageChops.difference(reference, candidate)
    red, green, blue = delta.split()
    maximum = ImageChops.lighter(ImageChops.lighter(red, green), blue)
    mask = maximum.point([255 if value > tolerance else 0 for value in range(256)])
    bbox = mask.getbbox()
    changed = mask.histogram()[255]
    pixels = reference.width * reference.height
    error = sum((channel_value % 256) * count for channel_value, count in enumerate(delta.histogram()))
    result.update(passed=changed == 0, similarity=1 - error / (pixels * 3 * 255),
                  changed_pixels=changed, changed_fraction=changed / pixels, changed_bbox_px=bbox)
    if bbox:
        result["changed_bbox_page_px"] = tuple(edge + window[index % 2] for index, edge in enumerate(bbox))
    return result
