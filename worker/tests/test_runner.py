"""The job loop against an in-process fake of the worker API and of Cloud
Storage signed URLs. This proves the protocol, not real GCS behavior."""

from __future__ import annotations

import base64
import io
import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import av
import google_crc32c
import numpy as np
import pytest

from misko_worker import ALGORITHM_VERSION, storage
from misko_worker.api import WorkerApi
from misko_worker.runner import run_once
from tests import scenes, synthetic

TOKEN = "mw_secret-token-value"


class FakeCloud:
    def __init__(self, source: bytes, jobs: list[dict]) -> None:
        self.source, self.jobs = source, jobs
        self.declared: dict[str, dict] = {}
        self.objects: dict[str, bytearray] = {}
        self.results: list[dict] = []
        self.failures: list[dict] = []
        self.proposals: list[dict] = []
        self.proposal_results: list[tuple[str, dict]] = []
        self.heartbeats = 0
        self.stale = False
        self.source_status = 0
        self.downloads = 0
        self.source_urls = 0
        # relative answers like an API with local storage: signed URLs and
        # upload sessions are paths on the API's own origin.
        self.relative = False
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:
                pass

            def reply(self, status: int, body: dict | None = None, headers: dict | None = None) -> None:
                data = b"" if body is None else json.dumps(body).encode()
                self.send_response(status)
                for key, value in (headers or {}).items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def body(self) -> bytes:
                return self.rfile.read(int(self.headers.get("Content-Length") or 0))

            def do_GET(self) -> None:
                server.downloads += 1
                if server.source_status:
                    self.reply(server.source_status)
                elif self.path == "/gcs/source?generation=42":
                    self.reply_bytes(server.source)
                else:
                    self.reply(404)

            def reply_bytes(self, data: bytes) -> None:
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_PUT(self) -> None:
                name = self.path.removeprefix("/gcs/session/")
                data = self.body()
                first, rest = self.headers["Content-Range"].removeprefix("bytes ").split("-")
                last, total = (int(v) for v in rest.split("/"))
                assert int(first) == len(server.objects[name])
                server.objects[name] += data
                if last + 1 < total:
                    self.reply(308, headers={"Range": f"bytes=0-{last}"})
                else:
                    self.reply(200, {})

            def do_POST(self) -> None:
                raw = self.body()
                if self.path.startswith("/gcs/start/"):
                    name = self.path.removeprefix("/gcs/start/")
                    assert self.headers["x-goog-resumable"] == "start"
                    server.objects[name] = bytearray()
                    origin = "" if server.relative else f"http://127.0.0.1:{server.port}"
                    self.reply(201, headers={"Location": f"{origin}/gcs/session/{name}"})
                    return
                if self.headers.get("Authorization") != "Worker " + TOKEN:
                    self.reply(401, {"code": "worker.unauthenticated", "error": "worker authentication required"})
                    return
                body = json.loads(raw)
                parts = self.path.strip("/").split("/")
                if self.path == "/api/worker/proposals/claim":
                    if server.proposals:
                        self.reply(200, server.proposals.pop(0))
                    else:
                        self.reply(204)
                elif self.path.startswith("/api/worker/proposals/"):
                    server.proposal_results.append((parts[3], body))
                    self.reply(200, {"status": "SUCCEEDED"})
                elif self.path == "/api/worker/claim":
                    if server.jobs:
                        self.reply(200, server.jobs.pop(0))
                    else:
                        self.reply(204)
                elif parts[-1] == "heartbeat":
                    server.heartbeats += 1
                    if server.stale:
                        self.reply(409, {"code": "analysis.staleAttempt", "error": "stale"})
                    else:
                        self.reply(200, {})
                elif parts[-1] == "source-url":
                    server.source_urls += 1
                    origin = "" if server.relative else f"http://127.0.0.1:{server.port}"
                    self.reply(200, {"url": f"{origin}/gcs/source?generation=42", "expiresAt": "2026-09-12T00:00:00Z"})
                elif parts[-1] == "outputs":
                    name = f"runs/{parts[3]}/attempts/{body['attempt']}/{body['fileName']}"
                    server.declared[name] = body
                    key = name.replace("/", "_")
                    origin = "" if server.relative else f"http://127.0.0.1:{server.port}"
                    self.reply(201, {"objectName": name, "upload": {"method": "POST", "url": f"{origin}/gcs/start/{key}",
                                                                     "headers": {"Content-Type": body["contentType"], "x-goog-resumable": "start"}}})
                elif parts[-1] == "result":
                    server.results.append(body)
                    self.reply(200, {"status": "SUCCEEDED"})
                elif parts[-1] == "failure":
                    server.failures.append(body)
                    self.reply(200, {"status": "FAILED"})
                else:
                    self.reply(404)

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.http.server_address[1]
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def uploaded(self, name: str) -> bytes:
        return bytes(self.objects[name.replace("/", "_")])


@pytest.fixture
def walk(tmp_path_factory) -> bytes:
    path = tmp_path_factory.mktemp("fixture") / "walk.mp4"
    synthetic.render(path, synthetic.regular(3.0))
    return path.read_bytes()


def crc(data: bytes) -> str:
    return base64.b64encode(google_crc32c.Checksum(data).digest()).decode()


def test_a_job_uploads_verified_outputs_and_submits_no_metrics(tmp_path: Path, walk: bytes, caplog) -> None:
    job = synthetic.job(clip_start_us=500_000, clip_end_us=2_500_000)
    cloud = FakeCloud(walk, [job])
    api = WorkerApi(f"http://127.0.0.1:{cloud.port}", TOKEN)
    caplog.set_level(logging.DEBUG)
    assert run_once(api, tmp_path, heartbeat_s=0.05) is True
    assert run_once(api, tmp_path) is False

    assert not cloud.failures and len(cloud.results) == 1
    result = cloud.results[0]
    prefix = job["outputPrefix"]
    assert result == {
        "attempt": 1,
        "modelVersion": ALGORITHM_VERSION,
        "artifacts": [{"kind": "ANALYZED_VIDEO", "objectName": prefix + "overlay.mp4"}, {"kind": "TRAJECTORY", "objectName": prefix + "trajectory.json"}],
        "pair": {"analyzedObjectName": prefix + "overlay.mp4", "sourceOffsetUs": 500_000, "outputOffsetUs": 0, "timeMappingVersion": "identity-v1"},
    }
    for name, declared in cloud.declared.items():
        data = cloud.uploaded(name)
        assert declared["sizeBytes"] == len(data) and declared["crc32c"] == crc(data)
    trajectory = json.loads(cloud.uploaded(prefix + "trajectory.json"))
    assert trajectory["runId"] == job["run"]["id"] and trajectory["durationUs"] == 2_000_000
    # 25 fps frames: the first frame at or after the 0.5 s clip start is at 0.52 s.
    assert trajectory["samples"]["tUs"][0] == 20_000 and trajectory["samples"]["tUs"][-1] < 2_000_000
    assert cloud.declared[prefix + "trajectory.json"]["contentType"] == "application/json"
    # Neither the token nor signed URLs reach the logs.
    assert TOKEN not in caplog.text and "gcs/" not in caplog.text


def test_relative_signed_urls_resolve_against_the_api(tmp_path: Path, walk: bytes) -> None:
    # An API with LOCAL_STORAGE_DIR signs paths on itself and answers upload
    # sessions with a path; the worker prefixes its API base URL.
    job = synthetic.job(clip_start_us=500_000, clip_end_us=2_500_000)
    cloud = FakeCloud(walk, [job])
    cloud.relative = True
    api = WorkerApi(f"http://127.0.0.1:{cloud.port}/", TOKEN)
    assert run_once(api, tmp_path, heartbeat_s=0.05) is True
    assert not cloud.failures and len(cloud.results) == 1 and cloud.downloads == 1
    for name, declared in cloud.declared.items():
        data = cloud.uploaded(name)
        assert declared["sizeBytes"] == len(data) and declared["crc32c"] == crc(data)
    assert api.absolute("https://storage.example/o?sig=1") == "https://storage.example/o?sig=1"


def test_open_clips_report_their_measured_duration(tmp_path: Path, walk: bytes) -> None:
    job = synthetic.job(clip_start_us=1_000_000, clip_end_us=None)
    cloud = FakeCloud(walk, [job])
    run_once(WorkerApi(f"http://127.0.0.1:{cloud.port}", TOKEN), tmp_path)
    trajectory = json.loads(cloud.uploaded(job["outputPrefix"] + "trajectory.json"))
    assert cloud.results[0]["recordingDurationUs"] == trajectory["durationUs"] > 1_900_000


def test_reanalysis_writes_a_separate_output_pair(tmp_path: Path, walk: bytes) -> None:
    first, second = synthetic.job(run_id="run-one"), synthetic.job(run_id="run-two", attempt=2)
    cloud = FakeCloud(walk, [first, second])
    api = WorkerApi(f"http://127.0.0.1:{cloud.port}", TOKEN)
    run_once(api, tmp_path)
    run_once(api, tmp_path)
    pairs = [r["pair"]["analyzedObjectName"] for r in cloud.results]
    assert pairs == ["runs/run-one/attempts/1/overlay.mp4", "runs/run-two/attempts/2/overlay.mp4"]


def test_failures_are_reported_with_their_retry_policy(tmp_path: Path, walk: bytes) -> None:
    corrupt = FakeCloud(walk[: len(walk) // 4], [synthetic.job()])
    run_once(WorkerApi(f"http://127.0.0.1:{corrupt.port}", TOKEN), tmp_path)
    assert corrupt.failures == [{"attempt": 1, "reason": "UNREADABLE_VIDEO", "retryable": False}] and not corrupt.results

    job = synthetic.job()
    job["calibration"]["frameWidth"] = 1920
    mismatch = FakeCloud(walk, [job])
    run_once(WorkerApi(f"http://127.0.0.1:{mismatch.port}", TOKEN), tmp_path)
    assert mismatch.failures[0]["retryable"] is False and mismatch.failures[0]["reason"].startswith("FRAME_SIZE_MISMATCH")

    # An expired signature is a transient storage fault; the reason names the status, never the URL.
    expired = FakeCloud(walk, [synthetic.job()])
    expired.source_status = 403
    run_once(WorkerApi(f"http://127.0.0.1:{expired.port}", TOKEN), tmp_path)
    assert expired.failures == [{"attempt": 1, "reason": "SOURCE_DOWNLOAD_FAILED: HTTP 403", "retryable": True}]


@pytest.mark.parametrize(("key", "version"), [("ROTAROD", 1), ("NOVEL_OBJECT", 2), ("POLE", 2), ("TREADMILL", 2), ("MWM", 2), (None, None)])
def test_unsupported_paradigms_fail_without_downloading(tmp_path: Path, walk: bytes, key, version) -> None:
    job = synthetic.job()
    job["run"]["paradigmKey"], job["run"]["paradigmVersion"] = key, version
    cloud = FakeCloud(walk, [job])
    assert run_once(WorkerApi(f"http://127.0.0.1:{cloud.port}", TOKEN), tmp_path, heartbeat_s=0.01) is True
    assert len(cloud.failures) == 1 and not cloud.results and not cloud.declared
    failure = cloud.failures[0]
    assert failure["retryable"] is False and failure["reason"].startswith(f"UNSUPPORTED_PARADIGM: {key} v{version}")
    assert cloud.downloads == 0 and cloud.source_urls == 0 and cloud.heartbeats == 0


def test_the_trajectory_names_the_analysed_animal(tmp_path: Path, walk: bytes) -> None:
    job = synthetic.job()
    cloud = FakeCloud(walk, [job])
    run_once(WorkerApi(f"http://127.0.0.1:{cloud.port}", TOKEN), tmp_path)
    trajectory = json.loads(cloud.uploaded(job["outputPrefix"] + "trajectory.json"))
    assert trajectory["worker"]["testSubjectId"] == job["testSubject"]["id"]


def test_a_lost_lease_stops_without_a_report(tmp_path: Path, walk: bytes) -> None:
    long = tmp_path / "long.mp4"
    synthetic.render(long, synthetic.regular(8.0))
    cloud = FakeCloud(long.read_bytes(), [synthetic.job(clip_end_us=8_000_000)])
    cloud.stale = True
    run_once(WorkerApi(f"http://127.0.0.1:{cloud.port}", TOKEN), tmp_path, heartbeat_s=0.01)
    assert cloud.heartbeats >= 1 and not cloud.results and not cloud.failures


def test_uploads_resume_in_chunks(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(storage, "CHUNK", 256 * 1024)
    data = bytes(range(256)) * 3000
    path = tmp_path / "blob.bin"
    path.write_bytes(data)
    cloud = FakeCloud(b"", [])
    signed = {"method": "POST", "url": f"http://127.0.0.1:{cloud.port}/gcs/start/blob", "headers": {"x-goog-resumable": "start"}}
    storage.upload(signed, path)
    assert bytes(cloud.objects["blob"]) == data
    assert storage.crc32c_base64(path) == crc(data)


def test_without_jobs_a_calibration_proposal_is_answered(tmp_path: Path) -> None:
    cloud = FakeCloud(b"", [])
    frame = arena_jpeg()
    cloud.proposals = [
        {"id": "p-1", "attempt": 2, "paradigmKey": "NOVEL_OBJECT", "paradigmVersion": 1,
         "parameters": {"arena_width_cm": 40, "arena_height_cm": 40}, "frameType": "image/jpeg", "frame": base64.b64encode(frame).decode()},
        {"id": "p-2", "attempt": 1, "paradigmKey": "POLE", "paradigmVersion": 1, "parameters": {}, "frameType": "image/jpeg",
         "frame": base64.b64encode(frame).decode()},
        {"id": "p-3", "attempt": 1, "paradigmKey": "NOVEL_OBJECT", "paradigmVersion": 1, "parameters": {"arena_width_cm": 40, "arena_height_cm": 40},
         "frameType": "image/png", "frame": base64.b64encode(b"not an image").decode()},
    ]
    api = WorkerApi(f"http://127.0.0.1:{cloud.port}", TOKEN)
    assert [run_once(api, tmp_path) for _ in range(4)] == [True, True, True, False]
    (first, detected), (_, pole), (_, broken) = cloud.proposal_results
    assert first == "p-1" and detected["attempt"] == 2
    result = detected["result"]
    assert result["detected"] and (result["frameWidth"], result["frameHeight"]) == (synthetic.WIDTH, synthetic.HEIGHT)
    assert [p["worldX"] for p in result["proposal"]["fitPoints"]] == [0, 40, 40, 0]
    assert pole["result"] == {"detected": False, "reason": "UNSUPPORTED_APPARATUS"}
    assert broken["result"] == {"detected": False, "reason": "UNREADABLE_FRAME"}


def test_a_proposal_with_a_video_is_calibrated_from_the_stored_video(tmp_path: Path) -> None:
    scene, _ = scenes.mwm()
    source = tmp_path / "mwm.mp4"
    synthetic.render(source, synthetic.regular(2.0), scenes.swim, scene=scene)
    cloud = FakeCloud(source.read_bytes(), [])
    video = {"id": "p-1", "attempt": 1, "paradigmKey": "MWM", "paradigmVersion": 1, "parameters": {"tank_diameter_cm": 100},
             "video": {"url": "/gcs/source?generation=42"}}
    cloud.proposals = [video]
    api = WorkerApi(f"http://127.0.0.1:{cloud.port}", TOKEN)
    assert run_once(api, tmp_path) is True
    ((proposal, answer),) = cloud.proposal_results
    assert proposal == "p-1" and answer["result"]["detected"] and len(answer["result"]["calibration"]["checkPoints"]) >= 8
    assert list(tmp_path.glob("tmp*")) == []

    # A video that cannot be fetched is not answered; the lease returns it.
    cloud.proposals, cloud.source_status = [video], 503
    assert run_once(api, tmp_path) is True
    assert len(cloud.proposal_results) == 1


# A video of an arena that already has a calibrated video is compared with
# it before anything is detected: here NOVEL_OBJECT, which no detector can
# calibrate alone. The calibrated video is read once per worker.
def test_a_proposal_names_the_calibration_of_the_view_it_recognises(tmp_path: Path, monkeypatch) -> None:
    from misko_worker import runner

    scene, _ = scenes.novel_object()
    source = tmp_path / "nor.mp4"
    synthetic.render(source, synthetic.regular(2.0), scenes.nor_walk, scene=scene)
    cloud = FakeCloud(source.read_bytes(), [])
    proposal = {"id": "p-1", "attempt": 1, "paradigmKey": "NOVEL_OBJECT", "paradigmVersion": 1, "parameters": {},
                "video": {"url": "/gcs/source?generation=42"},
                "references": [{"calibrationId": "c-gone", "video": {"url": "/gcs/missing"}, "zones": []},
                               {"calibrationId": "c-9", "video": {"url": "/gcs/source?generation=42"}, "zones": []}]}
    cloud.proposals = [proposal]
    api = WorkerApi(f"http://127.0.0.1:{cloud.port}", TOKEN)
    runner._views.clear()
    assert run_once(api, tmp_path) is True
    ((_, answer),) = cloud.proposal_results
    assert answer["result"]["detected"] and answer["result"]["match"]["calibrationId"] == "c-9"
    assert "calibration" not in answer["result"] and list(runner._views) == ["c-9"]

    # Without a reference nothing can calibrate this apparatus.
    cloud.proposals = [{**proposal, "id": "p-2", "references": []}]
    assert run_once(api, tmp_path) is True
    assert cloud.proposal_results[1][1]["result"] == {"detected": False, "reason": "UNSUPPORTED_APPARATUS"}

    # A reference that decodes to no frame is no reference, and no crash.
    runner._views.clear()
    monkeypatch.setattr(runner, "sample_frames", lambda *_: [])
    cloud.proposals = [{**proposal, "id": "p-3"}]
    assert run_once(api, tmp_path) is True
    assert cloud.proposal_results[2][1]["result"]["reason"] == "UNSUPPORTED_APPARATUS" and not runner._views


def arena_jpeg() -> bytes:
    """The tilted bright arena of the autocalibrate tests as one JPEG frame."""
    from tests.test_autocalibrate import ARENA_CORNERS, arena_frames

    image = arena_frames(ARENA_CORNERS, count=1)[0]
    buffer = io.BytesIO()
    with av.open(buffer, "w", format="image2pipe") as container:
        stream = container.add_stream("mjpeg")
        stream.width, stream.height, stream.pix_fmt = image.shape[1], image.shape[0], "yuvj420p"
        for packet in stream.encode(av.VideoFrame.from_ndarray(np.dstack([image] * 3), format="rgb24")):
            container.mux(packet)
        for packet in stream.encode():
            container.mux(packet)
    return buffer.getvalue()


# A read timeout while the body streams is not a URLError; as a storage fault
# it leaves a proposal to its next attempt instead of answering "no tank".
def test_a_download_cut_midway_is_a_storage_error(tmp_path, monkeypatch) -> None:
    class Body:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, _size):
            raise TimeoutError

    monkeypatch.setattr("urllib.request.urlopen", lambda *args, **kwargs: Body())
    with pytest.raises(storage.StorageError, match="SOURCE_DOWNLOAD_FAILED: TimeoutError"):
        storage.download("http://storage.invalid/video", tmp_path / "source")
