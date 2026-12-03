"""Recognising the camera view of a calibrated video on synthetic frames."""

from __future__ import annotations

import numpy as np

from misko_worker import autocalibrate, viewmatch
from tests import scenes, synthetic
from tests.synthetic import HEIGHT, WIDTH

# A zone of the room below: the object a researcher drew a circle around.
OBJECT = {"key": "novel", "pixels": {"circle": {"x": 200.0, "y": 150.0, "radius": 14.0}}}


def room(*, object_at=(200, 150), subject_at=(90, 60), level=1.0, seed=1):
    """One frame of a room with a box, a shelf and an object, and an animal
    that the median over frames removes. level scales the lighting."""
    rng = np.random.default_rng(seed)
    rows, cols = np.mgrid[0:HEIGHT, 0:WIDTH]
    image = np.full((HEIGHT, WIDTH), 90.0)
    image[40:210, 60:270] = 180
    image[70:190, 90:240] = 60
    image[10:30, 200:310] = 140
    image[np.hypot(cols - object_at[0], rows - object_at[1]) <= 12] = 220
    image[np.hypot(cols - subject_at[0], rows - subject_at[1]) <= 6] = 20
    return np.clip(image * level + rng.normal(0, 2, image.shape), 0, 255).astype(np.uint8)


def frames(**kwargs):
    return [room(subject_at=(100 + 20 * i, 90 + 10 * i), seed=i, **kwargs) for i in range(5)]


def test_another_recording_of_the_same_view_matches():
    calibrated = viewmatch.view_of(frames())
    found = viewmatch.match(viewmatch.view_of(frames(level=0.7)), calibrated, [OBJECT])
    assert found is not None and found.score > 0.9
    assert (found.shift_x, found.shift_y) == (0.0, 0.0)


def test_a_nudged_camera_is_followed_by_its_shift():
    nudged = [np.roll(frame, (2, -3), axis=(0, 1)) for frame in frames()]
    found = viewmatch.match(viewmatch.view_of(nudged), viewmatch.view_of(frames()), [OBJECT])
    assert found is not None
    assert abs(found.shift_x + 3) < 0.3 and abs(found.shift_y - 2) < 0.3


def test_another_view_a_moved_camera_and_another_frame_size_do_not_match():
    calibrated = viewmatch.view_of(frames())
    assert viewmatch.match(viewmatch.view_of([frame[::-1].copy() for frame in frames()]), calibrated) is None
    assert viewmatch.match(viewmatch.view_of([np.roll(frame, 40, axis=1) for frame in frames()]), calibrated) is None
    assert viewmatch.match(viewmatch.view_of([frame[:, :-8] for frame in frames()]), calibrated) is None
    assert viewmatch.match(viewmatch.view_of([np.full((HEIGHT, WIDTH), 120, np.uint8)] * 3), calibrated) is None


# The room is the same, but the object a zone was drawn on stands elsewhere:
# the calibration's centimetres still hold, its zone does not.
def test_a_moved_object_refuses_the_zones_drawn_on_it():
    calibrated = viewmatch.view_of(frames())
    moved = viewmatch.view_of(frames(object_at=(130, 110)))
    assert viewmatch.match(moved, calibrated) is not None
    assert viewmatch.match(moved, calibrated, [OBJECT]) is None
    polygon = {"key": "novel", "pixels": {"polygon": [{"x": 186, "y": 136}, {"x": 214, "y": 136}, {"x": 214, "y": 164}, {"x": 186, "y": 164}]}}
    assert viewmatch.match(moved, calibrated, [polygon]) is None
    assert viewmatch.match(calibrated, calibrated, [polygon]) is not None


def test_a_video_of_a_known_view_is_answered_with_its_calibration(tmp_path):
    scene, job = scenes.novel_object()
    first, second = tmp_path / "first.mp4", tmp_path / "second.mp4"
    synthetic.render(first, synthetic.regular(2.0), scenes.nor_walk, scene=scene)
    synthetic.render(second, synthetic.regular(2.0), scenes.nor_walk, scene=scene, seed=11)
    reference = {"calibrationId": "c-1", "zones": job["calibration"]["zones"]}
    known = [(reference, viewmatch.view_of(autocalibrate.sample_frames(first, 5)))]
    proposal = {"paradigmKey": "NOVEL_OBJECT", "parameters": {}}

    result = autocalibrate.calibrate_from_video(proposal, second, samples=5, known=known)
    assert result["detected"] and (result["frameWidth"], result["frameHeight"]) == (WIDTH, HEIGHT)
    assert result["match"]["calibrationId"] == "c-1" and result["match"]["score"] > 0.9
    assert abs(result["match"]["shiftX"]) < 0.5 and abs(result["match"]["shiftY"]) < 0.5

    tank, _ = scenes.mwm()
    pool = tmp_path / "pool.mp4"
    synthetic.render(pool, synthetic.regular(2.0), scenes.swim, scene=tank)
    assert autocalibrate.calibrate_from_video(proposal, pool, samples=5, known=known) == {"detected": False, "reason": "NO_KNOWN_VIEW"}
    # A tank in an unknown view is still measured.
    measured = autocalibrate.calibrate_from_video({"paradigmKey": "MWM", "parameters": {"tank_diameter_cm": 2 * scenes.MWM_RADIUS}}, pool, samples=5, known=known)
    assert measured["detected"] and "match" not in measured and len(measured["calibration"]["checkPoints"]) >= 8
