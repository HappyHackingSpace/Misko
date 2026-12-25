"""Automatic calibration proposal for a rectangular arena of known size.

The apparatus of NOVEL_OBJECT is a box of arena_width_cm x arena_height_cm seen
from above, so the arena floor is the largest high-contrast quadrilateral of
the frame. Detection takes a few frames spread over the video, removes the
moving subject with a pixelwise median, and finds that quadrilateral on a
reduced copy: smooth, threshold (Otsu with two and three tones, and texture),
each large connected region on its own, convex hull, and the four hull
vertices spanning the largest quadrilateral; the best-scoring region wins. The corners are
ordered top-left, top-right, bottom-right, bottom-left in image coordinates,
matching the paradigm's arena frame (origin at a corner, x to the right and
y down the image), and scored with a confidence in [0, 1].

A detection is only ever a PROPOSAL: it pairs the pixel corners with the
paradigm's physical corners as FIT points for the existing calibration flow,
where a researcher confirms or adjusts every point before anything is saved.
The derived CHECK points come from the same four corners, so they cannot
validate the fit; the researcher must re-measure them (see propose).

The MWM tank is a circle of tank_diameter_cm, an ellipse in the image: the
largest region of either polarity, its ellipse from the region's second
moments, scored by how closely the boundary follows that ellipse (a rectangle
scores low). The proposal pairs the ellipse's right, top, left and bottom
points with the wall at east, north, west and south of the tank-centred frame.

An automatic calibration (calibrate_from_video) has no researcher behind it,
so it carries CHECK points the fit did not produce: the tank wall as measured
on the image, between the compass points the fit uses. Their error against
the fit is what the API accepts or rejects the calibration on.

Detection uses only the dependencies the worker already has (numpy, scipy, av);
there is no OpenCV here.
"""

from __future__ import annotations

import argparse
import base64
import io
import itertools
import json
import math
import sys
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path

import av
import numpy as np
from scipy import ndimage

from .geometry import Point, convex_hull
from .video import CorruptVideo, frames, probe
from .viewmatch import View, match, view_of

# A candidate region must cover at least this fraction of the frame: the arena
# dominates an overhead recording, while noise specks and props do not.
MIN_AREA_FRACTION = 0.05
# Detections scoring below this are discarded: the frame holds no convincing
# rectangle (round arenas, heavy occlusion, featureless frames).
MIN_CONFIDENCE = 0.6
# The panel sends frames of at most 1920 px; this leaves room for a 4K frame.
MAX_FRAME_PIXELS = 3840 * 2160
# Wall directions measured for an automatic calibration: every 30 degrees,
# between the compass points of the fit.
_WALL_ANGLES = tuple(math.radians(15 + 30 * k) for k in range(12))
# Boundary pixels within this angle of a direction are averaged into its wall point.
_WALL_HALF_WIDTH = math.radians(3)
# With fewer measured wall points the wall is mostly hidden or out of frame.
_MIN_WALL_POINTS = 8
# The image of a circle alone cannot tell perspective from an affine squeeze:
# under a tilted camera the ellipse's centre is not the tank's centre, and
# wall points cannot show it. A near-circular image bounds the tilt to about
# 8 degrees, which keeps that shift to a few percent of the radius.
_MIN_AXIS_RATIO = 0.99
# The arena is searched on a frame reduced to about this short side.
_DETECTION_SIDE = 540
# Regions of a mask tried as the arena, largest first.
_MAX_REGIONS = 4
# Hull vertices kept before the exhaustive corner search.
_MAX_HULL_VERTICES = 12
# Hull points this close to the frame edge count as cut off by the camera.
_BORDER_PX = 2.0


@dataclass(frozen=True)
class ArenaDetection:
    """The detected arena: corners in full-frame pixels, ordered top-left,
    top-right, bottom-right, bottom-left, and the scores behind the confidence.

    rectangularity is the corner quadrilateral's share of the region's convex
    hull (1 when the region is a quadrilateral), solidity the region's share of
    the quadrilateral (occlusions lower it), border_clearance the share of hull
    points away from the frame edge (a cropped arena lowers it). confidence is
    their product.
    """

    corners: tuple[Point, Point, Point, Point]
    confidence: float
    rectangularity: float
    solidity: float
    border_clearance: float


def detect_arena(images: Sequence[np.ndarray]) -> ArenaDetection | None:
    """The arena in a set of frames of one video, or None when no candidate is
    convincing. Frames are RGB or grayscale arrays of one size; several frames
    let the median remove the moving subject."""
    if not images:
        return None
    background, scale = _reduced(_static_background(images))
    smooth = ndimage.gaussian_filter(background, 2.0)
    threshold = _otsu(smooth)
    low, high = _otsu3(smooth)
    texture = _local_deviation(background, max(5, round(min(background.shape) / 100)))
    # Bedding on a real floor is as bright as the walls but far more textured,
    # so the textured region is a candidate next to the bright and dark ones.
    # A dark floor in a pale box in a grey room needs three tones: with two,
    # the floor joins the room.
    masks = (smooth > threshold, smooth <= threshold, texture > _otsu(texture), smooth <= low, smooth > high)
    best = max((c for mask in masks for c in _detect_in_mask(mask)), key=lambda c: c.confidence, default=None)
    if best is None or best.confidence < MIN_CONFIDENCE:
        return None
    return replace(best, corners=tuple((x * scale, y * scale) for x, y in best.corners))


@dataclass(frozen=True)
class TankDetection:
    """The detected MWM tank: the ellipse the circular tank projects to, as its
    centre and its extreme points along the image axes (right, top, left,
    bottom), in full-frame pixels.

    roundness falls with the boundary's mean deviation from the fitted ellipse
    (a rectangle scores low), border_clearance is the share of boundary pixels
    away from the frame edge. confidence is their product.

    compass holds the ellipse's points at east, north, west and south of the
    tank when the image axes are the tank's axes, and wall the boundary as
    measured on the image: (angle, pixel) for each of _WALL_ANGLES that has
    boundary pixels, the angle counted from east towards north. axis_ratio is
    the ellipse's minor axis over its major axis, 1 for a camera straight above.
    """

    center: Point
    extremes: tuple[Point, Point, Point, Point]
    confidence: float
    roundness: float
    border_clearance: float
    compass: tuple[Point, Point, Point, Point]
    wall: tuple[tuple[float, Point], ...]
    axis_ratio: float


def detect_tank(images: Sequence[np.ndarray]) -> TankDetection | None:
    """The circular tank in a set of frames of one video, or None when no
    candidate is convincing; the frames are read as in detect_arena."""
    if not images:
        return None
    smooth = ndimage.gaussian_filter(_static_background(images), 2.0)
    threshold = _otsu(smooth)
    candidates = [_tank_in_mask(mask) for mask in (smooth > threshold, smooth <= threshold)]
    best = max((c for c in candidates if c is not None), key=lambda c: c.confidence, default=None)
    if best is None or best.confidence < MIN_CONFIDENCE:
        return None
    return best


def propose_tank(detection: TankDetection, diameter_cm: float) -> dict:
    """The calibration proposal for a tank of the given diameter in the MWM
    frame: origin at the tank centre, east (r, 0) at the right of the image and
    north (0, r) at its top. Under perspective the ellipse's extremes are only
    close to the wall's compass points, so the researcher confirms or moves
    every point, and enters the platform in the same frame.

    derivedCheckPoints are the wall at 45 degrees projected through the
    homography of the four fit points, so they cannot validate it.
    """
    if not math.isfinite(diameter_cm) or diameter_cm <= 0:
        raise ValueError("diameter_cm must be positive")
    r = diameter_cm / 2
    world = ((r, 0.0), (0.0, r), (-r, 0.0), (0.0, -r))
    cm_to_px = _homography(world, detection.extremes)
    diagonal = r / math.sqrt(2)
    checks = ((diagonal, diagonal), (-diagonal, diagonal), (-diagonal, -diagonal), (diagonal, -diagonal))
    return {
        "measurementPlane": "WATER_SURFACE",
        "confidence": detection.confidence,
        "fitPoints": [_point(px, w) for px, w in zip(detection.extremes, world)],
        "derivedCheckPoints": [_point(_project(cm_to_px, x, y), (x, y)) for x, y in checks],
        "warning": "derivedCheckPoints share the proposed wall points and cannot validate them; confirm or re-measure every point before saving",
    }


def calibrate_tank(detection: TankDetection, diameter_cm: float) -> dict | None:
    """The points of an automatic calibration of a tank of the given diameter,
    in the MWM frame of propose_tank, or None when the detection is unfit for
    one (see _unfit). fitPoints are the ellipse at the compass points; checkPoints are
    the wall where the image shows it, so their error against the fit tells
    how far the real wall is from the fitted ellipse."""
    if not math.isfinite(diameter_cm) or diameter_cm <= 0:
        raise ValueError("diameter_cm must be positive")
    if _unfit(detection):
        return None
    r = diameter_cm / 2
    world = ((r, 0.0), (0.0, r), (-r, 0.0), (0.0, -r))
    return {
        "measurementPlane": "WATER_SURFACE",
        "fitPoints": [_point(px, w) for px, w in zip(detection.compass, world)],
        "checkPoints": [_point(px, (r * math.cos(angle), r * math.sin(angle))) for angle, px in detection.wall],
    }


def _unfit(detection: TankDetection) -> str | None:
    """Why a detected tank cannot be calibrated without a researcher, if so."""
    if len(detection.wall) < _MIN_WALL_POINTS:
        return "NO_TANK_DETECTED"
    if detection.axis_ratio < _MIN_AXIS_RATIO:
        return "TANK_NOT_OVERHEAD"
    return None


def calibrate_from_video(proposal: dict, video: Path, samples: int = 9, known: Sequence[tuple[dict, View]] = ()) -> dict:
    """The answer to an automatic calibration the API queued for a stored
    video, or {"detected": false, "reason": ...}.

    known are calibrations of the same arena with the view of the video each
    was made on. When the video shows one of those views, the answer names
    that calibration ("match", with the camera's shift in pixels) and the API
    copies it: any apparatus, whatever was drawn by hand on it. Otherwise the
    apparatus is measured: a complete calibration (FIT and measured CHECK
    points, full-frame pixels) for the API to validate and store, which only
    the MWM tank allows, since nothing in its calibration is drawn by hand."""
    measurable = proposal.get("paradigmKey") == "MWM"
    if not known and not measurable:
        return {"detected": False, "reason": "UNSUPPORTED_APPARATUS"}
    try:
        info = probe(video)
        if info.width * info.height > MAX_FRAME_PIXELS:
            return {"detected": False, "reason": "FRAME_TOO_LARGE"}
        images = sample_frames(video, samples)
    except CorruptVideo as error:
        return {"detected": False, "reason": str(error)}
    view = view_of(images) if known and images else None
    matches = [(found, reference) for reference, calibrated in known if view is not None and (found := match(view, calibrated, reference.get("zones") or ())) is not None]
    if matches:
        found, reference = max(matches, key=lambda pair: pair[0].score)
        return {
            "detected": True,
            "frameWidth": info.width,
            "frameHeight": info.height,
            "confidence": found.score,
            "match": {"calibrationId": reference["calibrationId"], "score": found.score, "shiftX": found.shift_x, "shiftY": found.shift_y},
        }
    if not measurable:
        return {"detected": False, "reason": "NO_KNOWN_VIEW"}
    diameter = (proposal.get("parameters") or {}).get("tank_diameter_cm")
    tank = detect_tank(images) if diameter else None
    if tank is None:
        return {"detected": False, "reason": "NO_TANK_DETECTED"}
    calibration = calibrate_tank(tank, diameter)
    if calibration is None:
        return {"detected": False, "reason": _unfit(tank)}
    return {"detected": True, "frameWidth": info.width, "frameHeight": info.height, "confidence": tank.confidence, "calibration": calibration}


def propose(detection: ArenaDetection, width_cm: float, height_cm: float) -> dict:
    """The calibration proposal for the detected corners of an arena floor of
    the given physical size: the paradigm's frame has its origin at the
    top-left corner, x to the right and y down the image, so width maps to the
    horizontal axis of the camera image (as NOVEL_OBJECT defines its
    parameters) whatever the aspect ratio.

    fitPoints are the four corners. derivedCheckPoints are the edge midpoints
    projected through the homography those same corners define: a starting
    point for the researcher, never a validation, since their error against
    that homography is zero by construction. The researcher confirms or moves
    every point in the calibration UI; nothing here is saved on its own.
    """
    if not (math.isfinite(width_cm) and math.isfinite(height_cm)) or width_cm <= 0 or height_cm <= 0:
        raise ValueError("width_cm and height_cm must be positive")
    world = ((0.0, 0.0), (width_cm, 0.0), (width_cm, height_cm), (0.0, height_cm))
    cm_to_px = _homography(world, detection.corners)
    mids = tuple(((ax + bx) / 2, (ay + by) / 2) for (ax, ay), (bx, by) in zip(world, world[1:] + world[:1]))
    return {
        "measurementPlane": "ARENA_FLOOR",
        "confidence": detection.confidence,
        "fitPoints": [_point(px, w) for px, w in zip(detection.corners, world)],
        "derivedCheckPoints": [_point(_project(cm_to_px, x, y), (x, y)) for x, y in mids],
        "warning": "derivedCheckPoints share the proposed corners and cannot validate them; confirm or re-measure every point before saving",
    }


def run(video: Path, width_cm: float, height_cm: float, samples: int = 9) -> dict | None:
    """Detects the arena on frames sampled from the video and returns the
    detection with its proposal, or None."""
    info = probe(video)
    detection = detect_arena(sample_frames(video, samples))
    if detection is None:
        return None
    return _arena_result(info.width, info.height, detection, width_cm, height_cm)


def propose_from_frame(proposal: dict) -> dict:
    """The answer to a calibration proposal the API queued: detection on the
    one reference frame the panel uploaded, in that frame's pixels (the panel
    scales them to the video). {"detected": false, "reason": ...} when the
    apparatus is not found or has no detector."""
    try:
        with av.open(io.BytesIO(base64.b64decode(proposal["frame"]))) as container:
            frame = next(container.decode(video=0))
            # A small file can declare huge dimensions; checked before the pixels are allocated.
            if frame.width * frame.height > MAX_FRAME_PIXELS:
                return {"detected": False, "reason": "FRAME_TOO_LARGE"}
            image = frame.to_ndarray(format="rgb24")
    except (av.error.FFmpegError, StopIteration, KeyError, ValueError):
        return {"detected": False, "reason": "UNREADABLE_FRAME"}
    height, width = image.shape[:2]
    parameters = proposal.get("parameters") or {}
    if proposal.get("paradigmKey") == "NOVEL_OBJECT":
        box = parameters.get("arena_width_cm"), parameters.get("arena_height_cm")
        detection = detect_arena([image]) if all(box) else None
        if detection is None:
            return {"detected": False, "reason": "NO_ARENA_DETECTED"}
        return {"detected": True, **_arena_result(width, height, detection, *box)}
    if proposal.get("paradigmKey") == "MWM":
        diameter = parameters.get("tank_diameter_cm")
        tank = detect_tank([image]) if diameter else None
        if tank is None:
            return {"detected": False, "reason": "NO_TANK_DETECTED"}
        return {"detected": True, **_tank_result(width, height, tank, diameter)}
    return {"detected": False, "reason": "UNSUPPORTED_APPARATUS"}


def _arena_result(frame_width: int, frame_height: int, detection: ArenaDetection, width_cm: float, height_cm: float) -> dict:
    return {
        "frameWidth": frame_width,
        "frameHeight": frame_height,
        "corners": [{"x": x, "y": y} for x, y in detection.corners],
        "confidence": detection.confidence,
        "rectangularity": detection.rectangularity,
        "solidity": detection.solidity,
        "borderClearance": detection.border_clearance,
        "proposal": propose(detection, width_cm, height_cm),
    }


def run_tank(video: Path, diameter_cm: float, samples: int = 9) -> dict | None:
    """Detects the MWM tank on frames sampled from the video and returns the
    detection with its proposal, or None."""
    info = probe(video)
    detection = detect_tank(sample_frames(video, samples))
    if detection is None:
        return None
    return _tank_result(info.width, info.height, detection, diameter_cm)


def _tank_result(frame_width: int, frame_height: int, detection: TankDetection, diameter_cm: float) -> dict:
    return {
        "frameWidth": frame_width,
        "frameHeight": frame_height,
        "center": {"x": detection.center[0], "y": detection.center[1]},
        "confidence": detection.confidence,
        "roundness": detection.roundness,
        "borderClearance": detection.border_clearance,
        "proposal": propose_tank(detection, diameter_cm),
    }


def sample_frames(video: Path, count: int) -> list[np.ndarray]:
    """Frames spread over the video: one seek per sample when the duration is
    known, otherwise the first count frames."""
    duration = probe(video).duration_us
    out: list[np.ndarray] = []
    if duration:
        for i in range(count):
            start = int(duration * (i + 0.5) / count)
            image = next((image for _, image in frames(video, start, None)), None)
            if image is not None:
                out.append(image)
    if not out:
        out = [image for _, image in itertools.islice(frames(video, 0, None), count)]
    return out


def _static_background(images: Sequence[np.ndarray]) -> np.ndarray:
    grays = [image.mean(axis=2) if image.ndim == 3 else image.astype(np.float64) for image in images]
    return np.median(np.stack(grays), axis=0)


def _reduced(image: np.ndarray) -> tuple[np.ndarray, int]:
    """The image averaged over blocks so its short side is about
    _DETECTION_SIDE, and the block size: the corners of a proposal are
    adjusted by hand, and a 4K frame costs many seconds at full size."""
    scale = max(1, min(image.shape) // _DETECTION_SIDE)
    height, width = image.shape[0] // scale * scale, image.shape[1] // scale * scale
    blocks = image[:height, :width].reshape(height // scale, scale, width // scale, scale)
    return blocks.mean(axis=(1, 3)), scale


def _local_deviation(image: np.ndarray, window: int) -> np.ndarray:
    mean = ndimage.uniform_filter(image, window)
    return np.sqrt(np.clip(ndimage.uniform_filter(image * image, window) - mean * mean, 0, None))


def _otsu(image: np.ndarray) -> float:
    """The threshold maximizing the between-class variance of a 256-bin histogram."""
    low, high = float(image.min()), float(image.max())
    if high <= low:
        return low
    counts, edges = np.histogram(image, bins=256, range=(low, high))
    weights = counts / counts.sum()
    centers = (edges[:-1] + edges[1:]) / 2
    w0 = np.cumsum(weights)
    w1 = 1 - w0
    m0 = np.cumsum(weights * centers)
    total = m0[-1]
    with np.errstate(divide="ignore", invalid="ignore"):
        variance = w0 * w1 * (m0 / w0 - (total - m0) / w1) ** 2
    return float(centers[np.nanargmax(variance)])


def _otsu3(image: np.ndarray) -> tuple[float, float]:
    """The two thresholds maximizing the between-class variance of three
    classes of a 128-bin histogram."""
    low, high = float(image.min()), float(image.max())
    if high <= low:
        return low, low
    bins = 128
    counts, edges = np.histogram(image, bins=bins, range=(low, high))
    weights = counts / counts.sum()
    mass = np.concatenate([[0.0], np.cumsum(weights)])
    moment = np.concatenate([[0.0], np.cumsum(weights * (edges[:-1] + edges[1:]) / 2)])
    first, second = np.triu_indices(bins + 1, 1)

    def between(start: np.ndarray | int, end: np.ndarray | int) -> np.ndarray:
        w, m = mass[end] - mass[start], moment[end] - moment[start]
        return np.divide(m * m, w, out=np.zeros_like(m), where=w > 0)

    best = int(np.argmax(between(0, first) + between(first, second) + between(second, bins)))
    return float(edges[first[best]]), float(edges[second[best]])


def _detect_in_mask(mask: np.ndarray) -> list[ArenaDetection]:
    """The arena candidates of a mask: each of its largest regions on its own.
    The floor is often not the largest one (a room of the same tone is), and
    an opening cuts the thin bridges that join it to its surroundings."""
    opened = ndimage.binary_opening(mask, iterations=max(1, round(min(mask.shape) / 270)))
    labels, count = ndimage.label(opened)
    if count == 0:
        return []
    sizes = ndimage.sum_labels(np.ones_like(labels), labels, index=np.arange(1, count + 1))
    largest = [i for i in np.argsort(sizes)[::-1][:_MAX_REGIONS] if sizes[i] >= MIN_AREA_FRACTION * mask.size]
    candidates = (_detect_in_region(ndimage.binary_fill_holes(labels == i + 1)) for i in largest)
    return [c for c in candidates if c is not None]


def _detect_in_region(region: np.ndarray) -> ArenaDetection | None:
    area = float(np.count_nonzero(region))
    boundary = region & ~ndimage.binary_erosion(region)
    rows, cols = np.nonzero(boundary)
    hull = convex_hull([(float(x) + 0.5, float(y) + 0.5) for y, x in zip(rows, cols)])
    if len(hull) < 4:
        return None
    corners = _largest_quad(_pruned(hull))
    quad_area = _polygon_area(corners)
    hull_area = _polygon_area(hull)
    if quad_area <= 0 or hull_area <= 0:
        return None
    height, width = region.shape
    edge = sum(
        1 for x, y in hull if x < _BORDER_PX or y < _BORDER_PX or x > width - _BORDER_PX or y > height - _BORDER_PX
    )
    rectangularity = min(quad_area / hull_area, 1.0)
    solidity = min(area / quad_area, 1.0)
    clearance = 1.0 - edge / len(hull)
    return ArenaDetection(
        corners=_ordered(corners),
        confidence=rectangularity * solidity * clearance,
        rectangularity=rectangularity,
        solidity=solidity,
        border_clearance=clearance,
    )


def _tank_in_mask(mask: np.ndarray) -> TankDetection | None:
    """The ellipse of the largest region from its second moments: a filled
    ellipse has covariance M / 4, where M is the shape matrix of its boundary
    (p - c)^T M^-1 (p - c) = 1."""
    filled = ndimage.binary_fill_holes(mask)
    labels, count = ndimage.label(filled)
    if count == 0:
        return None
    sizes = ndimage.sum_labels(np.ones_like(labels), labels, index=np.arange(1, count + 1))
    region = labels == (int(np.argmax(sizes)) + 1)
    if sizes.max() < MIN_AREA_FRACTION * mask.size:
        return None
    rows, cols = np.nonzero(region)
    xs, ys = cols + 0.5, rows + 0.5
    cx, cy = float(xs.mean()), float(ys.mean())
    shape = 4 * np.cov(np.vstack([xs, ys]))
    try:
        inverse = np.linalg.inv(shape)
    except np.linalg.LinAlgError:
        return None
    boundary = region & ~ndimage.binary_erosion(region)
    by, bx = np.nonzero(boundary)
    d = np.vstack([bx + 0.5 - cx, by + 0.5 - cy])
    radius = np.sqrt(np.einsum("ij,ik,kj->j", d, inverse, d))
    roundness = max(0.0, 1.0 - 8.0 * float(np.mean(np.abs(radius - 1.0))))
    height, width = mask.shape
    edge = np.count_nonzero((bx < _BORDER_PX) | (by < _BORDER_PX) | (bx >= width - _BORDER_PX) | (by >= height - _BORDER_PX))
    clearance = 1.0 - edge / len(bx)

    def extreme(axis: np.ndarray) -> Point:
        step = shape @ axis / math.sqrt(float(axis @ shape @ axis))
        return cx + float(step[0]), cy + float(step[1])

    right, top = extreme(np.array([1.0, 0.0])), extreme(np.array([0.0, -1.0]))
    left, bottom = extreme(np.array([-1.0, 0.0])), extreme(np.array([0.0, 1.0]))

    # The symmetric root of the shape matrix maps the unit circle onto the
    # ellipse without rotating it, so the tank's axes stay the image axes.
    values, vectors = np.linalg.eigh(shape)
    root = vectors @ np.diag(np.sqrt(values)) @ vectors.T
    axis_ratio = math.sqrt(float(values[0] / values[1]))
    unit = np.linalg.solve(root, d)
    # Image y points down; angles are counted from east towards north.
    angles = np.arctan2(-unit[1], unit[0])

    def on_ellipse(angle: float) -> Point:
        step = root @ np.array([math.cos(angle), -math.sin(angle)])
        return cx + float(step[0]), cy + float(step[1])

    wall = []
    for angle in _WALL_ANGLES:
        near = np.abs(np.angle(np.exp(1j * (angles - angle)))) < _WALL_HALF_WIDTH
        if near.any():
            wall.append((angle, (float(bx[near].mean()) + 0.5, float(by[near].mean()) + 0.5)))
    compass = tuple(on_ellipse(math.radians(a)) for a in (0, 90, 180, 270))
    return TankDetection((cx, cy), (right, top, left, bottom), roundness * clearance, roundness, clearance, compass, tuple(wall), axis_ratio)


def _pruned(hull: Sequence[Point]) -> list[Point]:
    """At most _MAX_HULL_VERTICES hull vertices: the vertex whose removal loses
    the least area goes first, repeatedly, so the spanning corners survive."""
    points = list(hull)
    while len(points) > _MAX_HULL_VERTICES:
        n = len(points)
        losses = [_triangle_area(points[i - 1], points[i], points[(i + 1) % n]) for i in range(n)]
        points.pop(losses.index(min(losses)))
    return points


def _largest_quad(hull: Sequence[Point]) -> tuple[Point, Point, Point, Point]:
    """The four hull vertices spanning the largest quadrilateral; hull order is
    kept, so the quadrilateral is convex."""
    best, best_area = None, -1.0
    for combo in itertools.combinations(hull, 4):
        area = _polygon_area(combo)
        if area > best_area:
            best, best_area = combo, area
    assert best is not None
    return best


def _ordered(corners: Sequence[Point]) -> tuple[Point, Point, Point, Point]:
    """Top-left, top-right, bottom-right, bottom-left in image coordinates
    (y down): sorted by angle around the centroid, started at the corner
    nearest the frame origin."""
    cx = sum(x for x, _ in corners) / 4
    cy = sum(y for _, y in corners) / 4
    ring = sorted(corners, key=lambda p: math.atan2(p[1] - cy, p[0] - cx))
    start = min(range(4), key=lambda i: ring[i][0] + ring[i][1])
    a, b, c, d = ring[start:] + ring[:start]
    return a, b, c, d


def _polygon_area(points: Sequence[Point]) -> float:
    n = len(points)
    total = 0.0
    for i in range(n):
        (x1, y1), (x2, y2) = points[i], points[(i + 1) % n]
        total += x1 * y2 - x2 * y1
    return abs(total) / 2


def _triangle_area(a: Point, b: Point, c: Point) -> float:
    return abs((b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])) / 2


def _homography(src: Sequence[Point], dst: Sequence[Point]) -> np.ndarray:
    """The 3x3 map taking the four src points exactly to the four dst points."""
    rows, rhs = [], []
    for (x, y), (u, v) in zip(src, dst):
        rows.append([x, y, 1, 0, 0, 0, -u * x, -u * y])
        rows.append([0, 0, 0, x, y, 1, -v * x, -v * y])
        rhs += [u, v]
    h = np.linalg.solve(np.array(rows, dtype=np.float64), np.array(rhs, dtype=np.float64))
    return np.append(h, 1.0).reshape(3, 3)


def _project(h: np.ndarray, x: float, y: float) -> Point:
    u, v, w = h @ np.array([x, y, 1.0])
    return float(u / w), float(v / w)


def _point(pixel: Point, world: Point) -> dict:
    return {"pixelX": pixel[0], "pixelY": pixel[1], "worldX": world[0], "worldY": world[1]}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m misko_worker.autocalibrate",
        description="Detect the rectangular arena in a video and print a calibration proposal as JSON.",
    )
    parser.add_argument("video", type=Path, help="path of the video file")
    parser.add_argument("--width-cm", type=float, help="NOVEL_OBJECT: internal arena width, along the horizontal image axis")
    parser.add_argument("--height-cm", type=float, help="NOVEL_OBJECT: internal arena depth, along the vertical image axis")
    parser.add_argument("--tank-diameter-cm", type=float, help="MWM: internal tank diameter, instead of the arena size")
    parser.add_argument("--samples", type=int, default=9, help="frames sampled over the video (default: 9)")
    args = parser.parse_args(argv)
    sizes = (args.width_cm, args.height_cm)
    box = all(v is not None for v in sizes)
    partial = any(v is not None for v in sizes) and not box
    if partial or box == (args.tank_diameter_cm is not None):
        parser.error("give either --width-cm and --height-cm, or --tank-diameter-cm")
    samples = max(args.samples, 1)
    try:
        if box:
            result = run(args.video, args.width_cm, args.height_cm, samples)
        else:
            result = run_tank(args.video, args.tank_diameter_cm, samples)
    except (CorruptVideo, ValueError, OSError) as error:
        json.dump({"error": str(error)}, sys.stdout)
        print()
        return 2
    if result is None:
        json.dump({"error": "NO_ARENA_DETECTED"}, sys.stdout)
        print()
        return 1
    json.dump(result, sys.stdout, indent=2)
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
