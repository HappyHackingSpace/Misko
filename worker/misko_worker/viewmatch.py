"""Recognising a camera view that is already calibrated.

A lab records many videos from a few camera positions. Once one video of a
position is calibrated, every other video of it needs no detection at all: the
same pixels are the same centimetres. Detection of the apparatus fails on odd
angles and cluttered rooms; comparing two views of the same room does not,
because everything static in the frame is evidence.

The view of a video is the edge map of its static background (the pixelwise
median of frames spread over it, so the animal is gone), reduced to a small
grid and normalized. Two views are compared by the peak of their normalized
cross-correlation, which also gives the shift between them when the camera
was nudged. Edges ignore the brightness of the lighting, and the peak is 1 for
the same view and near 0 for another room.

A calibration also carries zones drawn on the apparatus (the objects of
NOVEL_OBJECT, the pole). The room may match while an object was moved, so
every zone is compared again on its own surroundings.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np
from scipy import ndimage

# Views are compared on a grid about this wide.
_GRID_WIDTH = 320
# Recordings of one view score above 0.8 on real lab footage and other rooms
# below 0.3, so the threshold sits well clear of both.
MIN_SCORE = 0.7
# A nudged camera is followed by shifting the calibration; a larger move
# changes the perspective and needs a calibration of its own.
_MAX_SHIFT_FRACTION = 0.03
# A shift is believed only when it scores this much above no shift at all.
_STILL_MARGIN = 0.02
# The surroundings of a zone compared around it, in grid cells.
_ZONE_MARGIN = 4


@dataclass(frozen=True)
class View:
    """The edge map of a video's static background on the comparison grid,
    with the frame size it was taken from."""

    edges: np.ndarray
    frame_width: int
    frame_height: int

    @property
    def scale(self) -> float:
        return self.frame_width / self.edges.shape[1]


@dataclass(frozen=True)
class Match:
    """How well a view agrees with a calibrated one, and how far the camera
    moved between them in frame pixels (to add to the calibrated pixels)."""

    score: float
    shift_x: float
    shift_y: float


def view_of(images: Sequence[np.ndarray]) -> View:
    """The view of a video from frames spread over it (RGB or grayscale)."""
    grays = [image.mean(axis=2) if image.ndim == 3 else image.astype(np.float64) for image in images]
    background = np.median(np.stack(grays), axis=0)
    height, width = background.shape
    block = max(1, width // _GRID_WIDTH)
    rows, cols = height // block, width // block
    grid = background[: rows * block, : cols * block].reshape(rows, block, cols, block).mean(axis=(1, 3))
    smooth = ndimage.gaussian_filter(grid, 1.0)
    return View(np.hypot(ndimage.sobel(smooth, 0), ndimage.sobel(smooth, 1)), width, height)


def match(view: View, calibrated: View, zones: Sequence[dict] = ()) -> Match | None:
    """The match of a view with a calibrated one, or None when they are not
    the same camera position: another frame size, a low score, a camera moved
    too far, or a zone of the calibration whose surroundings changed. zones
    are the calibration's shapes in frame pixels, as an analysis job carries
    them ({"pixels": {"circle": ...}} or {"pixels": {"polygon": [...]}})."""
    if (view.frame_width, view.frame_height) != (calibrated.frame_width, calibrated.frame_height):
        return None
    score, dx, dy = _correlate(view.edges, calibrated.edges)
    rows, cols = view.edges.shape
    if score < MIN_SCORE or abs(dx) > _MAX_SHIFT_FRACTION * cols or abs(dy) > _MAX_SHIFT_FRACTION * rows:
        return None
    moved = ndimage.shift(calibrated.edges, (dy, dx), order=1, mode="nearest")
    for zone in zones:
        top, bottom, left, right = _around(zone, calibrated.scale, dx, dy, rows, cols)
        if bottom - top < 3 or right - left < 3:
            return None
        if _similarity(view.edges[top:bottom, left:right], moved[top:bottom, left:right]) < MIN_SCORE:
            return None
    return Match(score, dx * view.scale, dy * view.scale)


def _normalized(edges: np.ndarray) -> np.ndarray:
    spread = float(edges.std())
    return (edges - edges.mean()) / spread if spread > 0 else np.zeros_like(edges)


def _similarity(a: np.ndarray, b: np.ndarray) -> float:
    return float((_normalized(a) * _normalized(b)).mean())


def _correlate(a: np.ndarray, b: np.ndarray) -> tuple[float, float, float]:
    """The peak of the normalized cross-correlation of two grids and the shift
    (dx, dy) of a against b at it, to a fraction of a cell."""
    na, nb = _normalized(a), _normalized(b)
    surface = np.fft.irfft2(np.fft.rfft2(na) * np.conj(np.fft.rfft2(nb)), s=na.shape) / na.size
    row, col = np.unravel_index(int(np.argmax(surface)), surface.shape)
    rows, cols = surface.shape

    def refine(before: float, peak: float, after: float) -> float:
        curve = before - 2 * peak + after
        return 0.0 if curve >= 0 else 0.5 * (before - after) / curve

    peak = float(surface[row, col])
    # Someone at the apparatus in a few frames tilts the peak by a fraction of
    # a cell; a camera that did not move is not shifted for that.
    if peak - float(surface[0, 0]) < _STILL_MARGIN:
        return float(surface[0, 0]), 0.0, 0.0
    dy = row + refine(float(surface[row - 1, col]), peak, float(surface[(row + 1) % rows, col]))
    dx = col + refine(float(surface[row, col - 1]), peak, float(surface[row, (col + 1) % cols]))
    # The correlation wraps around: a peak past the middle is a negative shift.
    return peak, dx - cols if dx > cols / 2 else dx, dy - rows if dy > rows / 2 else dy


def _around(zone: dict, scale: float, dx: float, dy: float, rows: int, cols: int) -> tuple[int, int, int, int]:
    """The grid cells around a zone after the camera's shift: top, bottom,
    left, right."""
    pixels = zone["pixels"]
    if circle := pixels.get("circle"):
        xs = [circle["x"] - circle["radius"], circle["x"] + circle["radius"]]
        ys = [circle["y"] - circle["radius"], circle["y"] + circle["radius"]]
    else:
        xs, ys = [p["x"] for p in pixels["polygon"]], [p["y"] for p in pixels["polygon"]]
    left = max(0, int(min(xs) / scale + dx) - _ZONE_MARGIN)
    right = min(cols, int(max(xs) / scale + dx) + _ZONE_MARGIN + 1)
    top = max(0, int(min(ys) / scale + dy) - _ZONE_MARGIN)
    bottom = min(rows, int(max(ys) / scale + dy) + _ZONE_MARGIN + 1)
    return top, bottom, left, right
