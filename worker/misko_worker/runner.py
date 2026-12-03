"""The job loop: claim, keep the lease alive, analyze, upload and submit."""

from __future__ import annotations

import logging
import tempfile
import threading
from pathlib import Path
from typing import Any

from . import ALGORITHM_VERSION, TIME_MAPPING_VERSION
from .api import ApiError, WorkerApi
from .autocalibrate import calibrate_from_video, propose_from_frame, sample_frames
from .pipeline import NonRetryable, analyze, check_supported, trajectory_document
from .storage import StorageError, crc32c_base64, download, upload
from .tracking import TrackerSettings
from .video import CorruptVideo
from .viewmatch import View, view_of

log = logging.getLogger("misko_worker")


class LostLease(Exception):
    """Another attempt owns the run now; this attempt stops without reporting."""


class _Heartbeat(threading.Thread):
    def __init__(self, api: WorkerApi, run_id: str, attempt: int, interval: float) -> None:
        super().__init__(daemon=True)
        self._api, self._run, self._attempt, self._interval = api, run_id, attempt, interval
        self._stop = threading.Event()
        self.lost = False

    def run(self) -> None:
        while not self._stop.wait(self._interval):
            try:
                self._api.heartbeat(self._run, self._attempt)
            except ApiError as error:
                if error.code == "analysis.staleAttempt":
                    self.lost = True
                    return
                log.warning("heartbeat failed", extra={"run": self._run, "code": error.code})
            except OSError:
                log.warning("heartbeat failed", extra={"run": self._run})

    def stop(self) -> None:
        self._stop.set()


def run_once(api: WorkerApi, work_dir: Path, heartbeat_s: float = 60.0, settings: TrackerSettings = TrackerSettings()) -> bool:
    """Processes one job, or one calibration proposal when no job is queued.
    Returns False when there was nothing to claim."""
    job = api.claim()
    if job is None:
        return propose_once(api, work_dir)
    run = job["run"]
    run_id, attempt = run["id"], run["attempt"]
    subject = (job.get("testSubject") or {}).get("id")
    try:
        check_supported(job)
    except NonRetryable as error:
        # Nothing is downloaded or leased further for a paradigm this worker cannot measure.
        _report(api, run_id, attempt, str(error), retryable=False)
        return True
    log.info("run claimed", extra={"run": run_id, "attempt": attempt, "testSubject": subject})
    beat = _Heartbeat(api, run_id, attempt, heartbeat_s)
    beat.start()
    try:
        with tempfile.TemporaryDirectory(dir=work_dir) as scratch:
            result = _process(api, job, Path(scratch), beat, settings)
        log.info("run finished", extra={"run": run_id, "attempt": attempt, "status": result.get("status")})
    except LostLease:
        log.warning("lease lost; stopping this attempt", extra={"run": run_id, "attempt": attempt})
    except (NonRetryable, CorruptVideo) as error:
        _report(api, run_id, attempt, str(error), retryable=False)
    except ApiError as error:
        if error.code == "analysis.staleAttempt":
            log.warning("attempt is no longer current", extra={"run": run_id, "attempt": attempt})
        else:
            _report(api, run_id, attempt, f"API_ERROR: {error}", retryable=error.status >= 500 or error.status == 409)
    except StorageError as error:
        _report(api, run_id, attempt, str(error), retryable=True)
    except Exception as error:  # noqa: BLE001 - any other fault is reported without its message
        log.exception("run crashed", extra={"run": run_id, "attempt": attempt})
        _report(api, run_id, attempt, f"WORKER_ERROR: {type(error).__name__}", retryable=True)
    finally:
        beat.stop()
    return True


def propose_once(api: WorkerApi, work_dir: Path) -> bool:
    """Detects the apparatus for one calibration proposal: on the reference
    frame it carries, or on its stored video for an automatic calibration,
    first against the calibrated videos of the same arena it references. A
    proposal whose answer is refused (a lost lease) or whose video could not
    be fetched is left to its next attempt."""
    proposal = api.claim_proposal()
    if proposal is None:
        return False
    proposal_id, attempt = proposal["id"], proposal["attempt"]
    try:
        if proposal.get("video"):
            with tempfile.TemporaryDirectory(dir=work_dir) as scratch:
                known = _known_views(api, proposal.get("references") or (), Path(scratch))
                source = Path(scratch) / "source"
                download(api.absolute(proposal["video"]["url"]), source)
                result = calibrate_from_video(proposal, source, known=known)
        else:
            result = propose_from_frame(proposal)
    except StorageError as error:
        log.warning("proposal video not fetched", extra={"run": proposal_id, "attempt": attempt, "reason": str(error)})
        return True
    except Exception as error:  # noqa: BLE001 - a crash is an answer the researcher can act on
        log.exception("proposal crashed", extra={"run": proposal_id, "attempt": attempt})
        result = {"detected": False, "reason": f"WORKER_ERROR: {type(error).__name__}"}
    try:
        api.complete_proposal(proposal_id, attempt, result)
        log.info("proposal finished", extra={"run": proposal_id, "attempt": attempt, "status": result.get("reason", "DETECTED")})
    except ApiError as error:
        log.warning("proposal answer refused", extra={"run": proposal_id, "attempt": attempt, "code": error.code})
    return True


# The views of calibrated videos by calibration id. Hundreds of videos are
# compared with the same few, so each is fetched once per worker process.
_views: dict[str, View] = {}
_MAX_VIEWS = 256


def _known_views(api: WorkerApi, references: Any, scratch: Path) -> list[tuple[dict, View]]:
    """The calibrations a video may be matched with, each with the view of
    the video it was made on. A video that cannot be read is no reference."""
    known = []
    for reference in references:
        key = reference["calibrationId"]
        if key not in _views:
            source = scratch / "reference"
            try:
                download(api.absolute(reference["video"]["url"]), source)
                images = sample_frames(source, 9)
            except (StorageError, CorruptVideo):
                continue
            # A video may open and still decode to no frame.
            if not images:
                continue
            view = view_of(images)
            if len(_views) >= _MAX_VIEWS:
                _views.pop(next(iter(_views)))
            _views[key] = view
        known.append((reference, _views[key]))
    return known


def _process(api: WorkerApi, job: dict[str, Any], scratch: Path, beat: _Heartbeat, settings: TrackerSettings) -> dict[str, Any]:
    run = job["run"]
    run_id, attempt = run["id"], run["attempt"]

    def current() -> None:
        if beat.lost:
            raise LostLease()

    source = scratch / "source"
    download(api.source_url(run_id, attempt), source)
    current()
    overlay = scratch / "overlay.mp4"
    analysis = analyze(source, job, overlay, settings)
    current()
    trajectory = scratch / "trajectory.json"
    trajectory.write_bytes(trajectory_document(job, analysis, settings))

    artifacts = []
    for kind, path, content_type in (("ANALYZED_VIDEO", overlay, "video/mp4"), ("TRAJECTORY", trajectory, "application/json")):
        declared = api.request_output(run_id, attempt, kind, path.name, content_type, path.stat().st_size, crc32c_base64(path))
        upload(declared["upload"], path)
        artifacts.append({"kind": kind, "objectName": declared["objectName"]})
        current()
    body = {
        "attempt": attempt,
        "modelVersion": ALGORITHM_VERSION,
        "artifacts": artifacts,
        "pair": {
            "analyzedObjectName": artifacts[0]["objectName"],
            "sourceOffsetUs": run["clipStartUs"],
            "outputOffsetUs": 0,
            "timeMappingVersion": TIME_MAPPING_VERSION,
        },
    }
    if run["clipEndUs"] is None:
        body["recordingDurationUs"] = analysis.duration_us
    return api.submit(run_id, body)


def _report(api: WorkerApi, run_id: str, attempt: int, reason: str, retryable: bool) -> None:
    log.warning("reporting failure", extra={"run": run_id, "attempt": attempt, "reason": reason, "retryable": retryable})
    try:
        api.fail(run_id, attempt, reason, retryable)
    except (ApiError, OSError) as error:
        log.warning("failure report was not accepted", extra={"run": run_id, "error": type(error).__name__})
