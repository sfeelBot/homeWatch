import asyncio
import threading
import time
from collections import deque
from contextlib import closing, contextmanager
from types import SimpleNamespace

import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient

from homewatch import camera
from homewatch.admin import AdminState
from homewatch.config import AudioConfig, Config
from homewatch.detect_audio import FRAME_BYTES, VoiceDetector
from homewatch.detect_depth import DepthResult
from homewatch.detect_rgb import RgbResult
from homewatch.events import EventStore
from homewatch.monitor import CameraTransition, Monitor
from homewatch.server import Hub, make_admin_app, make_api_app, mjpeg_frames


class Camera:
    def __init__(self, mode, *, close_delay=0):
        self.frame = (np.full((24, 32), 2000, np.uint16) if mode == "realsense" else None,
                      np.zeros((24, 32, 3), np.uint8))
        self.closed = threading.Event()
        self.close_delay = close_delay

    def read(self):
        return self.frame

    def close(self):
        if self.close_delay:
            time.sleep(self.close_delay)
        self.closed.set()


def wait_for(check):
    until = time.monotonic() + 3
    while time.monotonic() < until:
        result = check()
        if result:
            return result
        time.sleep(.005)
    pytest.fail("camera transition did not reach the expected state")


@pytest.fixture
def rig(tmp_path):
    cameras = []

    def open_camera(settings):
        camera = Camera(settings.mode)
        cameras.append((settings, camera))
        return camera

    with running_monitor(tmp_path, open_camera) as (monitor, admin, client):
        yield monitor, admin, client, cameras


@contextmanager
def running_monitor(tmp_path, opener, cfg=None, **kwargs):
    cfg = cfg or Config()
    store = EventStore(tmp_path)
    monitor = Monitor(cfg, store, camera_opener=opener, **kwargs)
    admin = AdminState(tmp_path / "config.json", cfg, monitor, store, "test-credential")
    monitor.start(open_configured=True)
    try:
        with TestClient(make_api_app("test-credential", monitor, store, Hub(), camera_admin=admin)) as client:
            client.headers.update({"Authorization": "Bearer test-credential"})
            yield monitor, admin, client
    finally:
        monitor.close()
        store.close()


def post(client, choice, request_id):
    return client.post("/api/camera", json={"choice": choice, "request_id": request_id})


def test_switch_merges_selector_and_preserves_staged_settings(rig):
    monitor, admin, client, cameras = rig
    arm_rev = monitor.status()["arm_rev"]
    admin.update({"camera": {"width": 640, "fps": 6}})
    response = post(client, "webcam:64", "request_0001")
    assert response.status_code == 202
    assert response.json()["camera_switch"]["state"] == "switching"
    wait_for(lambda: monitor.status()["camera_switch"]["state"] == "done")
    wait_for(lambda: monitor.status()["camera"] == "rgb")
    status = monitor.status()
    assert status["camera_choice"] == "webcam:64"
    assert status["arm_rev"] == arm_rev
    assert cameras[0][1].closed.is_set()
    assert cameras[-1][0].width == 848 and cameras[-1][0].fps == 30
    assert set(admin.restart_required()) == {"camera.width", "camera.fps"}
    assert post(client, "webcam:64", "request_0001").status_code == 200
    assert post(client, "auto", "request_0001").json() == {"error": "request_mismatch"}
    assert post(client, "webcam:64", "request_0002").status_code == 200
    cooled = post(client, "auto", "request_0003")
    assert cooled.status_code == 429
    assert int(cooled.headers["Retry-After"]) == cooled.json()["retry_after_s"]


@pytest.mark.parametrize("choice", ["webcam:６", "webcam:65", "webcam:-1", "../x", 0, "", None])
def test_camera_validation_has_fixed_body(rig, choice):
    _, _, client, cameras = rig
    response = post(client, choice, "request_0001")
    assert response.status_code == 422
    assert response.json() == {"error": "invalid_request"}
    assert len(cameras) == 1


def terminal(monitor, state="done"):
    return wait_for(lambda: monitor.status() if monitor.status()["camera_switch"]["state"] == state
                    and monitor._transition is None else None)


def test_camera_route_auth_before_enumeration_and_fixed_malformed_responses(rig, monkeypatch):
    monitor, _, client, cameras = rig
    queries = []
    monkeypatch.setattr(monitor, "realsense_available", lambda: queries.append(True) or True)
    for headers in ({"Authorization": ""}, {"Authorization": "Bearer invalid"}):
        assert client.get("/api/camera", headers=headers).status_code == 401
        assert client.post("/api/camera", content=b"{broken", headers=headers).status_code == 401
    assert queries == [] and len(cameras) == 1
    for bad in (b"{broken", b"[]", b'{"choice":"auto","request_id":"short"}', b' ' * 1025):
        response = client.post("/api/camera", content=bad)
        assert response.status_code == 422 and response.json() == {"error": "invalid_request"}
    body = client.get("/api/camera").json()
    assert body["choice"] == "auto"
    assert body["instance_id"] == monitor.status()["instance_id"]
    assert body["options"] == [
        {"choice": "auto", "available": None}, {"choice": "realsense", "available": True},
        *[{"choice": f"webcam:{i}", "available": None} for i in range(4)],
    ]
    assert queries == [True] and len(cameras) == 1


def test_startup_probe_falls_through_and_rollback_uses_resolved_index(tmp_path, monkeypatch):
    monkeypatch.setattr(camera, "RETRY_DELAY", 0)
    monkeypatch.setattr(camera, "FIRST_FRAME_TIMEOUT", .15)
    calls = []
    cfg = Config()
    cfg.camera.webcam_index = 23

    def opener(settings):
        source = Camera(settings.mode)
        if settings.mode == "realsense":
            source.frame = None
        calls.append((camera.resolved_camera(settings), source))
        return source

    with running_monitor(tmp_path, opener, cfg) as (monitor, admin, client):
        assert monitor.status()["camera_choice"] == "auto"
        wait_for(lambda: monitor.status()["camera"] == "rgb")
        assert calls[0][1].closed.is_set()
        assert post(client, "realsense", "request_0001").status_code == 202
        result = terminal(monitor, "failed")
        assert result["camera_switch"]["error"] == "no_frame"
        assert result["camera_choice"] == "auto" and result["camera"] == "rgb"
        assert [resolved for resolved, _ in calls] == [
            ("realsense",), ("webcam", 23), ("realsense",), ("realsense",), ("webcam", 23),
        ]
        assert all(source.closed.is_set() for _, source in calls[:-1])
        assert not admin.path.exists()


def test_switch_keeps_probing_same_handle_after_empty_reads(tmp_path, monkeypatch):
    monkeypatch.setattr(camera, "RETRY_DELAY", 0)
    opened = []

    class WarmingCamera(Camera):
        reads = 0

        def read(self):
            self.reads += 1
            return None if self.reads <= 2 else self.frame

    def opener(settings):
        source = WarmingCamera("webcam") if settings.mode == "webcam" else Camera(settings.mode)
        opened.append(source)
        return source

    with running_monitor(tmp_path, opener) as (monitor, _, client):
        assert post(client, "webcam:0", "request_0001").status_code == 202
        result = wait_for(lambda: monitor.status() if monitor._transition is None else None)
        assert result["camera_switch"]["state"] == "done"
        assert result["camera"] == "rgb"
        assert len(opened) == 2 and opened[-1].reads >= 3


def test_switch_waits_for_close_past_probe_deadline(tmp_path, monkeypatch):
    monkeypatch.setattr(camera, "DEADLINE", .2)
    monkeypatch.setattr(camera, "RETIRE_DEADLINE", 2, raising=False)

    old = Camera("realsense", close_delay=.5)

    def opener(settings):
        if settings.mode == "realsense":
            return old
        assert old.closed.is_set()
        return Camera(settings.mode)

    with running_monitor(tmp_path, opener) as (monitor, _, client):
        old_owner = monitor._owner
        try:
            assert post(client, "webcam:0", "request_0001").status_code == 202
            result = wait_for(lambda: monitor.status() if monitor._transition is None else None)
            assert result["camera_switch"]["error"] is None
            assert result["camera_switch"]["state"] == "done"
            assert result["camera"] == "rgb"
        finally:
            old_owner.thread.join(2)


@pytest.mark.parametrize("error", ["open_failed", "no_frame"])
def test_target_failure_rolls_back_after_slow_close(tmp_path, monkeypatch, error):
    monkeypatch.setattr(camera, "DEADLINE", .2)
    monkeypatch.setattr(camera, "RETIRE_DEADLINE", 2, raising=False)
    monkeypatch.setattr(camera, "FIRST_FRAME_TIMEOUT", .05)
    monkeypatch.setattr(camera, "RETRY_DELAY", 0)

    old = Camera("realsense", close_delay=.3)
    attempts = []

    def opener(settings):
        attempts.append(settings.mode)
        if len(attempts) == 1:
            return old
        assert old.closed.is_set()
        if settings.mode == "realsense":
            return Camera(settings.mode)
        if error == "no_frame":
            source = Camera(settings.mode)
            source.frame = None
            return source
        return None

    with running_monitor(tmp_path, opener) as (monitor, admin, client):
        old_owner = monitor._owner
        try:
            assert post(client, "webcam:0", "request_0001").status_code == 202
            result = terminal(monitor, "failed")
            assert result["camera_switch"]["error"] == error
            assert result["camera_choice"] == "auto" and result["camera"] == "depth"
            assert attempts == ["realsense", "webcam", "webcam", "realsense"]
            assert not admin.path.exists()
        finally:
            old_owner.thread.join(2)


def test_save_failure_rolls_back_without_touching_saved_file_or_learned_background(rig, monkeypatch):
    monitor, admin, client, cameras = rig
    admin.update({"alerts": {"cooldown_s": 0}, "depth": {"warmup_frames": 1}})
    wait_for(lambda: monitor.status()["camera"] == "depth" and not monitor.status()["learning"])
    old_bytes, background = admin.path.read_bytes(), monitor._depth._bg

    def fail_save(*args):
        raise OSError("untrusted driver or filesystem details")

    monkeypatch.setattr(Config, "save", fail_save)
    assert post(client, "webcam:2", "request_0001").status_code == 202
    result = terminal(monitor, "failed")
    assert result["camera_switch"]["error"] == "save_failed"
    assert result["camera_choice"] == "auto" and result["camera"] == "depth"
    assert monitor._depth._bg is background
    assert admin.path.read_bytes() == old_bytes
    assert cameras[1][1].closed.is_set()


def test_both_open_failures_leave_camera_absent_and_same_choice_recovers(tmp_path, monkeypatch):
    monkeypatch.setattr(camera, "RETRY_DELAY", 0)
    fail = False
    offset = 0
    attempts = []

    def opener(settings):
        attempts.append(settings.mode)
        if fail:
            raise OSError("private device details")
        return Camera(settings.mode)

    with running_monitor(tmp_path, opener, clock=lambda: time.monotonic() + offset) as (monitor, _, client):
        fail = True
        assert post(client, "webcam:0", "request_0001").status_code == 202
        result = terminal(monitor, "failed")
        assert result["camera"] is None and result["camera_switch"]["error"] == "open_failed"
        assert attempts == ["realsense", "webcam", "webcam", "realsense", "realsense"]
        offset += 6
        fail = False
        assert post(client, "auto", "request_0002").status_code == 202
        assert terminal(monitor)["camera"] == "depth"


@pytest.mark.parametrize("block_release", [False, True])
def test_blocked_owner_is_abandoned_and_late_cleanup_stays_on_owner_thread(tmp_path, monkeypatch,
                                                                        block_release):
    monkeypatch.setattr(camera, "RETIRE_DEADLINE", .15)
    started, release = threading.Event(), threading.Event()
    offset = 0

    class Blocked(Camera):
        def __init__(self, mode):
            super().__init__(mode)
            self.thread_id = threading.get_ident()
            self.close_id = None
            self.reads = 0

        def read(self):
            self.reads += 1
            if not block_release and self.reads > 1:
                started.set()
                release.wait(3)
            return super().read()

        def close(self):
            self.close_id = threading.get_ident()
            if block_release:
                started.set()
                release.wait(3)
            super().close()

    def opener(settings):
        return Blocked(settings.mode) if settings.mode == "realsense" else Camera("webcam")

    with running_monitor(tmp_path, opener, clock=lambda: time.monotonic() + offset) as (monitor, _, client):
        old = monitor._owner
        try:
            if not block_release:
                assert started.wait(1)
            assert post(client, "webcam:0", "request_0001").status_code == 202
            assert started.wait(1)
            outcome = terminal(monitor, "failed")
            assert outcome["camera_switch"]["error"] == "timeout" and outcome["camera"] is None
            assert not old.source.closed.is_set()
            old_frames = list(old.frames)
            offset += 6
            assert post(client, "webcam:0", "request_0002").status_code == 202
            assert terminal(monitor)["camera"] == "rgb"
            current = monitor._owner
            wait_for(lambda: current.frames or monitor.live_jpeg())
            release.set()
            assert old.source.closed.wait(1)
            old.thread.join(1)
            assert old.source.thread_id == old.source.close_id
            assert list(old.frames) == old_frames
            assert monitor._owner is current
        finally:
            release.set()
            old.thread.join(1)


@pytest.mark.parametrize("rollback", [False, True])
def test_shutdown_during_blocked_probe_never_installs_late_owner(tmp_path, monkeypatch, rollback):
    monkeypatch.setattr(camera, "DEADLINE", .1)
    monkeypatch.setattr(camera, "RETRY_DELAY", 0)
    probing, release = threading.Event(), threading.Event()
    late = Camera("realsense" if rollback else "webcam")
    initial = Camera("realsense")

    def read():
        probing.set()
        release.wait(3)
        return late.frame

    late.read = read

    def opener(cfg):
        if rollback:
            return (late if initial.closed.is_set() else initial) if cfg.mode == "realsense" else None
        return late if cfg.mode == "webcam" else initial

    with running_monitor(tmp_path, opener) as (monitor, admin, client):
        assert post(client, "webcam:0", "request_0001").status_code == 202
        assert probing.wait(1)
        owner = monitor._candidate
        try:
            monitor.close()
            assert not admin.path.exists() and monitor._owner is None
            assert not late.closed.is_set()
        finally:
            release.set()
            owner.thread.join(1)
        assert late.closed.is_set() and not owner.frames
        assert not admin.path.exists() and monitor._owner is None


def test_shutdown_invalidates_swap_waiting_for_admin_lock_before_save(rig, monkeypatch):
    monitor, admin, client, cameras = rig
    monkeypatch.setattr(camera, "DEADLINE", .15)
    with admin.lock:
        assert post(client, "webcam:0", "request_0001").status_code == 202
        wait_for(lambda: monitor._candidate is not None and monitor._candidate.error is None)
        swap = monitor._swap_thread
        monitor.close()
        assert swap.is_alive()
        assert monitor._owner is None and not admin.path.exists()
    swap.join(1)
    assert not swap.is_alive()
    assert cameras[-1][1].closed.wait(1)
    assert monitor._owner is None and not admin.path.exists()


def test_shutdown_before_ack_leaves_existing_source_on_its_owner(tmp_path, monkeypatch):
    monkeypatch.setattr(camera, "DEADLINE", .15)
    entered, release = threading.Event(), threading.Event()
    opens = []

    class Detector:
        def update(self, _):
            entered.set()
            release.wait(3)
            return DepthResult(person=True)

    def opener(cfg):
        opens.append(cfg.mode)
        return Camera(cfg.mode)

    with running_monitor(tmp_path, opener, depth_det=Detector()) as (monitor, admin, client):
        assert entered.wait(1)
        old = monitor._owner
        try:
            assert post(client, "webcam:0", "request_0001").status_code == 202
            monitor.close()
            assert old.source.closed.wait(1)
        finally:
            release.set()
            monitor._thread.join(1)
        assert opens == ["realsense"] and not admin.path.exists()
        assert monitor.store.list() == []


def test_shutdown_during_retirement_does_not_open_a_replacement(tmp_path, monkeypatch):
    monkeypatch.setattr(camera, "DEADLINE", .15)
    reads = 0
    blocked, release = threading.Event(), threading.Event()
    initial = Camera("realsense")
    opens = []

    def read():
        nonlocal reads
        reads += 1
        if reads > 1:
            blocked.set()
            release.wait(3)
        return initial.frame

    def opener(cfg):
        opens.append(cfg.mode)
        return initial

    initial.read = read
    with running_monitor(tmp_path, opener) as (monitor, admin, client):
        old = monitor._owner
        try:
            assert blocked.wait(1)
            assert post(client, "webcam:0", "request_0001").status_code == 202
            assert old.stop.wait(1)
            monitor.close()
            assert not initial.closed.is_set()
        finally:
            release.set()
            old.thread.join(1)
        assert initial.closed.is_set()
        assert opens == ["realsense"] and not admin.path.exists()


def test_target_retry_succeeds_once_and_legacy_shortcut_is_echoed(tmp_path, monkeypatch):
    monkeypatch.setattr(camera, "RETRY_DELAY", 0)
    webcam_attempts = 0

    def opener(cfg):
        nonlocal webcam_attempts
        if cfg.mode == "webcam":
            webcam_attempts += 1
            if webcam_attempts == 1:
                return None
        return Camera(cfg.mode)

    with running_monitor(tmp_path, opener) as (monitor, _, client):
        monitor.realsense_available = lambda: False
        assert post(client, "webcam:64", "request_0001").status_code == 202
        assert terminal(monitor)["camera"] == "rgb"
        assert webcam_attempts == 2
        assert {"choice": "webcam:64", "available": None} in client.get("/api/camera").json()["options"]


def test_same_choice_with_stale_frames_starts_a_switch(tmp_path):
    reading, release = threading.Event(), threading.Event()
    offset = 0
    opens = 0

    class Stale(Camera):
        def read(self):
            if reading.is_set():
                release.wait(2)
            reading.set()
            return self.frame

    def opener(cfg):
        nonlocal opens
        opens += 1
        return Stale(cfg.mode) if opens == 1 else Camera(cfg.mode)

    with running_monitor(tmp_path, opener, clock=lambda: time.monotonic() + offset) as (monitor, _, client):
        try:
            assert reading.wait(1)
            wait_for(lambda: monitor.status()["camera"] == "depth")
            offset += 5.1
            assert post(client, "auto", "request_0001").status_code == 202
        finally:
            release.set()
        assert terminal(monitor)["camera"] == "depth"
        assert opens == 2


def test_lease_expires_while_gated_without_status_traffic(tmp_path):
    opening, release = threading.Event(), threading.Event()

    def opener(cfg):
        if cfg.mode == "webcam":
            opening.set()
            release.wait(2)
        return Camera(cfg.mode)

    with running_monitor(tmp_path, opener) as (monitor, _, client):
        baseline = monitor.status()
        monitor.lease(baseline["instance_id"], baseline["arm_rev"], .15, None, "lease_test")
        try:
            assert post(client, "webcam:0", "request_0001").status_code == 202
            assert opening.wait(1)
            wait_for(lambda: monitor._armed)
            assert monitor._transition is not None
        finally:
            release.set()
        assert terminal(monitor)["arm_rev"] == baseline["arm_rev"] + 2


def test_monitor_ack_drains_blocked_store_before_old_camera_retires(tmp_path):
    writing, release = threading.Event(), threading.Event()

    class Detector:
        def update(self, _frame):
            return DepthResult(person=True)

    # Arm only after replacing the write method, so the first admitted write blocks.
    cfg = Config()
    cfg.alerts.armed = False
    with running_monitor(tmp_path, lambda cfg: Camera(cfg.mode), cfg, depth_det=Detector()) as (
        monitor, _, client
    ):
        add = monitor.store.add

        def blocked(*args, **kwargs):
            writing.set()
            release.wait(3)
            return add(*args, **kwargs)

        monitor.store.add = blocked
        monitor._depth.reset = lambda: None
        monitor.armed = True
        try:
            assert writing.wait(1)
            old = monitor._owner
            assert post(client, "webcam:0", "request_0001").status_code == 202
            assert not monitor._transition.ack.wait(.05)
            assert not old.source.closed.is_set()
            assert post(client, "webcam:2", "request_0002").json() == {"error": "busy"}
        finally:
            release.set()
        terminal(monitor)
        assert old.source.closed.is_set()
        assert len(monitor.store.list()) == 1


@pytest.mark.parametrize("failure_point", ["read_available", "read"])
def test_mic_failure_after_camera_is_ready_finishes_switch(tmp_path, monkeypatch, caplog, failure_point):
    failure_enabled = threading.Event()
    failures = []

    class Mic:
        def fail(self, method):
            if failure_enabled.is_set() and method == failure_point:
                failures.append(method)
                raise RuntimeError("private test driver details")

        @property
        def read_available(self):
            self.fail("read_available")
            return 1 if failure_enabled.is_set() else 0

        def read(self, _):
            self.fail("read")
            return bytes(FRAME_BYTES), False

        def stop(self):
            pass

        close = stop

    voice = VoiceDetector(AudioConfig(), vad=SimpleNamespace(is_speech=lambda *_: False))
    with running_monitor(tmp_path, lambda cfg: Camera(cfg.mode), mic=Mic(), voice=voice) as (
        monitor, admin, client
    ):
        save_camera = admin.save_camera

        def save_and_fail_mic(config):
            save_camera(config)
            failure_enabled.set()

        monkeypatch.setattr(admin, "save_camera", save_and_fail_mic)
        monkeypatch.setattr(monitor._rgb, "update", lambda _: RgbResult(person=True))
        assert post(client, "webcam:0", "request_0001").status_code == 202
        terminal(monitor)
        wait_for(lambda: monitor.status()["mic"] is None)
        assert wait_for(monitor.store.list)[0]["kind"] == "person"
        assert failures == [failure_point]
        wait_for(lambda: "audio off (microphone read failed)" in caplog.messages)
        assert caplog.messages.count("audio off (microphone read failed)") == 1
        assert "private test driver details" not in caplog.text


def test_ack_timeout_discards_buffered_audio_and_resets_voice_before_reopen(tmp_path, monkeypatch):
    monkeypatch.setattr(camera, "DEADLINE", .15)
    entered, release, silence_seen = threading.Event(), threading.Event(), threading.Event()
    loud = np.full(FRAME_BYTES // 2, 1200, np.int16).tobytes()
    silence = bytes(FRAME_BYTES)
    audio = deque()

    class Mic:
        @property
        def read_available(self):
            return len(audio)

        def read(self, _):
            data = audio.popleft()
            if data == silence:
                silence_seen.set()
            return data, False

        def stop(self):
            pass

        close = stop

    class Voice(VoiceDetector):
        def reset(self):
            super().reset()
            audio.append(loud * 3)

    class Detector:
        def update(self, _):
            if not entered.is_set():
                entered.set()
                release.wait(3)
            return DepthResult(person=True)

    voice = Voice(AudioConfig(window_frames=3), vad=SimpleNamespace(is_speech=lambda *_: True))
    assert not voice.feed(loud * 2)
    with running_monitor(tmp_path, lambda cfg: Camera(cfg.mode), mic=Mic(), voice=voice,
                         depth_det=Detector()) as (monitor, _, client):
        try:
            assert entered.wait(1)
            old = monitor._owner
            assert post(client, "webcam:0", "request_0001").status_code == 202
            audio.append(loud)
            wait_for(lambda: monitor.status()["camera_switch"]["error"] == "timeout")
            assert monitor._transition is not None
            assert monitor.store.list() == []
            # Hold off new person detections after the blocked detector returns.
            monitor._depth.update = lambda _: DepthResult()
        finally:
            release.set()
        assert terminal(monitor, "failed")["camera"] == "depth"
        assert monitor._owner is old and not old.source.closed.is_set()
        audio.append(silence)
        monitor._wake.set()
        assert silence_seen.wait(1)
        assert monitor.store.list() == []


def test_stalled_mic_read_does_not_block_committed_camera_or_video(tmp_path, monkeypatch):
    monkeypatch.setattr(camera, "DEADLINE", .5)
    committed, reading, release = (threading.Event() for _ in range(3))

    class Mic:
        @property
        def read_available(self):
            return int(committed.is_set())

        def read(self, _):
            reading.set()
            release.wait(5)
            return bytes(FRAME_BYTES), False

        def stop(self):
            pass

        close = stop

    voice = SimpleNamespace(reset=lambda: None, feed=lambda _: True)
    with running_monitor(tmp_path, lambda cfg: Camera(cfg.mode), mic=Mic(), voice=voice) as (
        monitor, admin, client
    ):
        save_camera = admin.save_camera

        def save_and_stall_mic(config):
            save_camera(config)
            committed.set()

        monkeypatch.setattr(admin, "save_camera", save_and_stall_mic)
        monkeypatch.setattr(monitor._rgb, "update", lambda _: RgbResult(person=True))
        try:
            assert post(client, "webcam:0", "request_0001").status_code == 202
            assert reading.wait(1)
            assert terminal(monitor)["camera"] == "rgb"
            assert wait_for(monitor.store.list)[0]["kind"] == "person"
        finally:
            release.set()


def test_audio_captured_during_suppression_is_discarded_after_late_poll(tmp_path):
    audio = []
    seen = []
    now = 10.0

    class Mic:
        @property
        def read_available(self):
            return len(audio)

        def read(self, _):
            data = b"".join(audio)
            audio.clear()
            return data, False

    voice = SimpleNamespace(reset=lambda: None, feed=lambda data: seen.append(data) or True)
    with closing(EventStore(tmp_path)) as store:
        monitor = Monitor(Config(), store, mic=Mic(), voice=voice, clock=lambda: now)
        transition = CameraTransition("request_0001", "webcam:0")
        with monitor._armed_lock:
            monitor._transition = transition
            monitor._finish_locked(transition, None, None)
        monitor.step()

        now = 11.9
        audio.append(b"during suppression")
        now = 12.1
        monitor.step()
        assert not audio
        assert seen == [] and store.list() == []

        now = 12.2
        audio.append(b"fresh audio")
        monitor.step()
        assert seen == [b"fresh audio"]
        assert [event["kind"] for event in store.list()] == ["voice"]


def test_audio_queued_after_empty_snapshot_is_suppressed_after_reopen(tmp_path):
    audio = deque()
    seen = []
    now = 10.0
    reset = False

    class Mic:
        @property
        def read_available(self):
            count = len(audio)
            if count == 0 and not audio_queued.is_set():
                audio_queued.set()
                audio.append(b"pre-reopen voice")
            return count

        def read(self, count):
            return b"".join(audio.popleft() for _ in range(count)), False

    audio_queued = threading.Event()

    def reset_voice():
        nonlocal reset
        reset = True

    def feed(data):
        seen.append(data)
        return True

    voice = SimpleNamespace(reset=reset_voice, feed=feed)
    with closing(EventStore(tmp_path)) as store:
        monitor = Monitor(Config(), store, mic=Mic(), voice=voice, clock=lambda: now)
        transition = CameraTransition("request_0001", "webcam:0")
        with monitor._armed_lock:
            monitor._transition = transition
            monitor._finish_locked(transition, None, None)

        monitor.step()
        assert monitor.status()["camera_switch"]["state"] == "done"
        assert reset
        monitor.step()
        assert audio_queued.is_set()
        monitor.step()
        monitor._edge("voice", "audio", True, {})
        assert not audio
        assert seen == [] and "voice" not in monitor._prev
        assert store.list() == []

        now += 2.0
        monitor.step()  # Drain the cutoff snapshot before accepting fresh audio.
        audio.append(b"post-reopen audio")
        monitor.step()

        assert seen == [b"post-reopen audio"]
        assert [event["kind"] for event in store.list()] == ["voice"]


def test_stalled_mic_availability_does_not_block_status_or_close(tmp_path, monkeypatch):
    monkeypatch.setattr(camera, "DEADLINE", .15)
    reset, entered, release, mic_closed = [threading.Event() for _ in range(4)]
    status_done, close_done = threading.Event(), threading.Event()

    class Mic:
        @property
        def read_available(self):
            if reset.is_set():
                entered.set()
                release.wait(3)
            return 0

        def stop(self):
            release.wait(3)

        def close(self):
            mic_closed.set()

    with closing(EventStore(tmp_path)) as store:
        voice = SimpleNamespace(reset=reset.set)
        monitor = Monitor(Config(), store, voice=voice, mic=Mic())
        transition = CameraTransition("request_0001", "webcam:0")
        with monitor._armed_lock:
            monitor._transition = transition
            monitor._finish_locked(transition, None, None)
        monitor.start()

        def check_status():
            monitor.status()
            status_done.set()

        def close_monitor():
            monitor.close()
            close_done.set()

        threads = [threading.Thread(target=action) for action in (check_status, close_monitor)]
        try:
            assert entered.wait(1)
            for thread in threads:
                thread.start()
            assert status_done.wait(.5)
            assert close_done.wait(.5)
            assert not mic_closed.is_set()
        finally:
            release.set()
            for thread in threads:
                if thread.ident is not None:
                    thread.join(1)
            monitor.close()
            monitor._mic_thread.join(1)
        assert mic_closed.is_set()


def test_mjpeg_rechecks_generation_after_encode(rig, monkeypatch):
    monitor, _, client, _ = rig
    wait_for(monitor.live_jpeg)
    finish_encode, encoded = threading.Event(), threading.Event()
    live_frame = monitor.live_frame

    def held_encode(**kwargs):
        result = live_frame(**kwargs)
        if kwargs.get("admitted_event"):
            return result
        encoded.set()
        finish_encode.wait(3)
        return result

    monkeypatch.setattr(monitor, "live_frame", held_encode)

    async def exercise():
        checks = iter([False, True])

        async def disconnected():
            return next(checks)

        stream = mjpeg_frames(monitor, 100, disconnected)
        pending = asyncio.create_task(anext(stream))
        try:
            assert await asyncio.to_thread(encoded.wait, 1)
            assert post(client, "webcam:0", "request_0001").status_code == 202
            terminal(monitor)
        finally:
            finish_encode.set()
        with pytest.raises(StopAsyncIteration):
            await pending

    asyncio.run(exercise())


def test_admin_reservation_and_non_camera_save_interleave_without_blocking_api(tmp_path, monkeypatch):
    saving, release_save, opening, release_open = [threading.Event() for _ in range(4)]
    original_save = Config.save
    block_next = True

    def save(config, path):
        nonlocal block_next
        if block_next:
            block_next = False
            saving.set()
            release_save.wait(3)
        original_save(config, path)

    def opener(cfg):
        if cfg.mode == "webcam":
            opening.set()
            release_open.wait(3)
        return Camera(cfg.mode)

    monkeypatch.setattr(Config, "save", save)
    with running_monitor(tmp_path, opener) as (monitor, state, _):
        admin = make_admin_app(state=state)
        api = make_api_app("test-credential", monitor, monitor.store, Hub(), camera_admin=state)

        async def exercise():
            base = "http://localhost:8791"
            async with (
                httpx.AsyncClient(transport=httpx.ASGITransport(app=admin), base_url=base,
                                  headers={"Origin": base, "X-Admin-Token": admin.state.csrf}) as settings,
                httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://test",
                                  headers={"Authorization": "Bearer test-credential"}) as phone,
            ):
                staged = asyncio.create_task(settings.put("/admin/config", json={"camera": {"mode": "realsense"}}))
                try:
                    assert await asyncio.to_thread(saving.wait, 1)
                    assert (await phone.post("/api/camera", json={
                        "choice": "webcam:0", "request_id": "request_0001",
                    })).json() == {"error": "busy"}
                    assert (await phone.get("/api/status")).status_code == 200
                    assert (await phone.post("/api/arm", json={"armed": False})).status_code == 200
                finally:
                    release_save.set()
                assert (await staged).status_code == 200
                assert (await phone.post("/api/camera", json={
                    "choice": "webcam:0", "request_id": "request_0001",
                })).status_code == 202
                try:
                    assert await asyncio.to_thread(opening.wait, 1)
                    rejected = await settings.put("/admin/config", json={"camera": {"mode": "auto"}})
                    assert rejected.status_code == 409
                    assert (await settings.put("/admin/config", json={"alerts": {"cooldown_s": 12}})).status_code == 200
                finally:
                    release_open.set()
                terminal(monitor)
                assert state.saved.alerts.cooldown_s == 12 and state.saved.camera.mode == "webcam"

        asyncio.run(exercise())
