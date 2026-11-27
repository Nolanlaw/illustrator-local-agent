"""Point and bounds conversion for Illustrator document and artboard spaces."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Literal

Point = tuple[float, float]
Rect = tuple[float, float, float, float]
Unit = Literal["pt", "mm", "in", "px"]
POINTS_PER_UNIT = {"pt": 1.0, "mm": 72 / 25.4, "in": 72.0, "px": 72 / 96}


@dataclass(frozen=True)
class Affine:
    """Matrix (a, b, c, d, tx, ty) maps (x, y) to (a*x+c*y+tx, b*x+d*y+ty)."""

    a: float = 1.0
    b: float = 0.0
    c: float = 0.0
    d: float = 1.0
    tx: float = 0.0
    ty: float = 0.0

    def __post_init__(self):
        if not all(math.isfinite(v) for v in (self.a, self.b, self.c, self.d, self.tx, self.ty)):
            raise ValueError("Affine coefficients must be finite")

    @classmethod
    def rotation(cls, degrees: float, center: Point = (0.0, 0.0)) -> Affine:
        """A positive angle rotates clockwise in the user's downward-y space."""
        angle = math.radians(degrees)
        cosine, sine = math.cos(angle), math.sin(angle)
        x, y = center
        return cls(cosine, sine, -sine, cosine, x - cosine * x + sine * y, y - sine * x - cosine * y)

    def apply(self, point: Point) -> Point:
        x, y = point
        return self.a * x + self.c * y + self.tx, self.b * x + self.d * y + self.ty

    def compose(self, inner: Affine) -> Affine:
        """Apply inner first, then this matrix."""
        a, b = self.apply((inner.a, inner.b))
        c, d = self.apply((inner.c, inner.d))
        tx, ty = self.apply((inner.tx, inner.ty))
        return Affine(a - self.tx, b - self.ty, c - self.tx, d - self.ty, tx, ty)

    def minimum_scale(self) -> float:
        """Return the smallest stretch of a unit vector under the linear map."""
        largest = (math.hypot(self.a + self.d, self.b - self.c)
                   + math.hypot(self.a - self.d, self.b + self.c)) / 2
        return abs(self.a * self.d - self.b * self.c) / largest if largest else 0.0

    def inverse(self) -> Affine:
        determinant = self.a * self.d - self.b * self.c
        if not math.isfinite(determinant) or determinant == 0.0:
            raise ValueError("The affine matrix must be invertible")
        return Affine(
            self.d / determinant, -self.b / determinant, -self.c / determinant, self.a / determinant,
            (self.c * self.ty - self.d * self.tx) / determinant,
            (self.b * self.tx - self.a * self.ty) / determinant,
        )


@dataclass(frozen=True)
class ArtboardCoordinates:
    """Transform artboard-local downward-y coordinates into native upward-y points.

    artboard_rect is (left, top, right, bottom) in document-local host points.
    document_origin locates that document frame in native host points. The
    ruler_origin offset is measured right and down from the artboard top left,
    in host points. Affine coefficients operate on full-size user points, which
    are divided by scale_factor for the Large Canvas host frame.
    """

    artboard_rect: Rect
    document_origin: Point = (0.0, 0.0)
    ruler_origin: Point = (0.0, 0.0)
    affine: Affine = Affine()
    scale_factor: float = 1.0
    unit: Unit = "pt"

    def __post_init__(self):
        left, top, right, bottom = self.artboard_rect
        if not all(math.isfinite(value) for value in (*self.artboard_rect, *self.document_origin,
                                                       *self.ruler_origin, self.scale_factor)):
            raise ValueError("Artboard coordinates and scale must be finite")
        if right <= left or top <= bottom or self.scale_factor <= 0:
            raise ValueError("Use an upward-y artboard rectangle and a positive scale factor")
        if self.unit not in POINTS_PER_UNIT:
            raise ValueError(f"Unknown coordinate unit: {self.unit}")
        self.affine.inverse()

    @property
    def native_origin(self) -> Point:
        left, top, _, _ = self.artboard_rect
        return (self.document_origin[0] + left + self.ruler_origin[0],
                self.document_origin[1] + top - self.ruler_origin[1])

    def to_native(self, point: Point) -> Point:
        origin_x, origin_y = self.native_origin
        factor = POINTS_PER_UNIT[self.unit]
        x, y = self.affine.apply((point[0] * factor, point[1] * factor))
        return origin_x + x / self.scale_factor, origin_y - y / self.scale_factor

    def to_user(self, point: Point) -> Point:
        origin_x, origin_y = self.native_origin
        x, y = self.affine.inverse().apply(((point[0] - origin_x) * self.scale_factor,
                                            (origin_y - point[1]) * self.scale_factor))
        factor = POINTS_PER_UNIT[self.unit]
        return x / factor, y / factor

    def bounds_to_native(self, bounds: Rect) -> Rect:
        """Return the native axis-aligned envelope of four transformed corners."""
        x, y = zip(*(self.to_native(point) for point in _corners(bounds)))
        return min(x), max(y), max(x), min(y)

    def bounds_to_user(self, bounds: Rect) -> Rect:
        """Return a downward-y envelope for the given native rectangle."""
        x, y = zip(*(self.to_user(point) for point in _corners(bounds)))
        return min(x), min(y), max(x), max(y)


def _corners(bounds: Rect) -> tuple[Point, Point, Point, Point]:
    left, top, right, bottom = bounds
    return (left, top), (right, top), (right, bottom), (left, bottom)
