import logging
import threading
from itertools import count
from queue import Queue
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from homewatch import monitor as mon
from homewatch.config import Config
from homewatch.detect_depth import DepthResult
from homewatch.detect_rgb import RgbResult
from homewatch.events import EventStore
from homewatch.monitor import Monitor, to_jpeg
from homewatch.sources import RealSenseCamera, Webcam

BGR = np.full((48, 64, 3), 90, np.uint8)
DEPTH = np.full((48, 64), 2000, np.uint16)


class Src:
    def __init__(self, frames):
        self.frames, self.closed = list(frames), False

    def read(self):
        return self.frames.pop(0) if self.frames else None

    def close(self):
        self.closed = True


class Det:
    def __init__(self, seq, res):
        self.seq, self.res = list(seq), res

    def update(self, _):
        return self.res(person=self.seq.pop(0))


class Clock:
    t = 0.0

    def __call__(self):
        return self.t


@pytest.mark.parametrize("depth", [None, DEPTH], ids=["rgb", "depth"])
def test_detection_caps_fast_sources_and_keeps_full_frame_jpeg(tmp_path, depth):
    clock = Clock()
    bgr = np.zeros((720, 1280, 3), np.uint8)
    source = Src([(depth, bgr)] * 30)
    cfg = Config()
    detector = Det([True] * 30, DepthResult if depth is not None else RgbResult)
    store, events = EventStore(tmp_path), []
    m = Monitor(cfg, store, source, depth_det=detector, rgb_det=detector, clock=clock,
                on_event=events.append)
    for i in range(30):
        clock.t = i / 30
        m.step()
    assert len(detector.seq) == 24
    for image in (m.live_jpeg(), store.snapshot_path(events[0]["id"]).read_bytes()):
        jpeg = cv2.imdecode(np.frombuffer(image, np.uint8), cv2.IMREAD_COLOR)
        assert jpeg.shape == bgr.shape


def test_monitor_uses_webcam_read_on_every_capture(tmp_path):
    reads, clock = [], Clock()
    cap = SimpleNamespace(read=lambda: reads.append(clock.t) or (True, BGR))
    cfg = Config()
    cfg.camera.detection_fps = 5
    m = Monitor(cfg, EventStore(tmp_path), Webcam(cap), clock=clock)
    for i in range(30):
        clock.t = i / 30
        m.step()
    assert len(reads) == 30


@pytest.mark.parametrize("operation,capture_time", [
    ("read", 0), ("grab", 0), ("read", 1 / 30),
])
def test_capture_worker_bounds_call_rate_without_delaying_blocking_reads(
        tmp_path, monkeypatch, operation, capture_time):
    starts, clock = [], Clock()
    frame = (None, BGR)
    result = frame if operation == "read" else True
    source = SimpleNamespace(retrieve=lambda: frame, close=lambda: None)
    m = Monitor(Config(), EventStore(tmp_path), source, clock=clock)

    def capture():
        starts.append(clock.t)
        clock.t += capture_time
        if len(starts) == 11:
            m._stop.set()
        return result

    def wait(timeout):
        clock.t += timeout

    setattr(source, operation, capture)
    monkeypatch.setattr(m._owner.stop, "wait", wait)
    m._owner.run()

    elapsed = starts[-1] - starts[0]
    assert elapsed == pytest.approx(10 * max(capture_time, 1 / 240))


@pytest.mark.parametrize("native_fps", [6, 30])
def test_realsense_only_aligns_sampled_frames(tmp_path, native_fps):
    aligned, clock = [], Clock()
    depth = np.full((480, 848), 2000, np.uint16)
    color = np.zeros((480, 848, 3), np.uint8)
    frameset = SimpleNamespace(
        get_depth_frame=lambda: SimpleNamespace(get_data=lambda: depth),
        get_color_frame=lambda: SimpleNamespace(get_data=lambda: color),
    )
    pipeline = SimpleNamespace(wait_for_frames=lambda _: frameset)
    align = SimpleNamespace(process=lambda fs: aligned.append(fs) or fs)
    camera = RealSenseCamera(pipeline, align)
    cfg = Config()
    cfg.camera.fps = native_fps
    m = Monitor(cfg, EventStore(tmp_path), camera, clock=clock)
    for i in range(native_fps):
        clock.t = i / native_fps - (0.003 if i % 2 else 0)
        m.step()
    assert len(aligned) == 6
    assert m.status()["camera"] == "depth" and m._latest[0].shape == (480, 848)


def test_audio_is_serviced_while_camera_read_blocks(tmp_path):
    reading, release, fed = (threading.Event() for _ in range(3))

    class BlockingSource:
        def read(self):
            reading.set()
            release.wait(3)
            return None

        def close(self):
            release.set()

    class Audio:
        def feed(self, _):
            if reading.is_set():
                fed.set()
            return False

    m = Monitor(Config(), EventStore(tmp_path), BlockingSource(), voice=Audio(), mic=Mic())
    m.start()
    try:
        assert reading.wait(1)
        assert fed.wait(1)
    finally:
        m.close()


@pytest.mark.parametrize("last, retained, with_audio", [
    (3, [1, 2, 3], False),
    (14, list(range(3, 15)), True),
])
def test_slow_detector_drains_retained_frames_in_order(tmp_path, last, retained, with_audio):
    started, unblock, captured, idle = (threading.Event() for _ in range(4))
    mic_read = threading.Event()
    incoming = Queue()
    seen, audio, events, clock = [], [], [], Clock()

    class Source:
        def read(self):
            if clock.t == last:
                captured.set()
            i = incoming.get(timeout=3)
            if i is None:
                return None
            clock.t = i
            return None, np.full_like(BGR, i)

        def close(self):
            incoming.put(None)

    class Detector:
        def update(self, frame):
            seen.append(int(frame[0, 0, 0]))
            if len(seen) == 1:
                started.set()
                unblock.wait(3)
            return RgbResult(person=seen[-1] == retained[0])

    class BufferedMic(Mic):
        @property
        def read_available(self):
            return int(started.is_set() and not mic_read.is_set())

        def read(self, n):
            mic_read.set()
            return super().read(n)

    def feed(data):
        audio.append(data)
        return False

    cfg = Config()
    cfg.camera.detection_fps = 2
    store = EventStore(tmp_path)
    m = Monitor(cfg, store, Source(), rgb_det=Detector(), clock=clock, on_event=events.append,
                voice=SimpleNamespace(feed=feed) if with_audio else None,
                    mic=BufferedMic() if with_audio else None)
    owner = m._owner
    waits = []
    wake_wait = m._wake.wait

    def wait(timeout):
        if started.is_set():
            waits.append(len(owner.frames))
            idle.set()
        return wake_wait(timeout)

    m._wake.wait = wait
    incoming.put(0)
    m.start()
    try:
        assert started.wait(1)
        for i in range(1, last + 1):
            incoming.put(i)
        assert captured.wait(1)
        if with_audio:
            assert mic_read.wait(1)
        unblock.set()
        assert idle.wait(1)
    finally:
        unblock.set()
        incoming.put(None)
        m.close()
    assert seen == [0, *retained]
    assert all(queued == 0 for queued in waits)
    if with_audio:
        assert audio == [b"\0\0"]
    snapshot = store.snapshot_path(events[0]["id"]).read_bytes()
    assert snapshot == to_jpeg(None, np.full_like(BGR, retained[0]))


def test_close_during_wake_clear_stops_idle_monitor(tmp_path, monkeypatch):
    clearing, cleared = threading.Event(), threading.Event()
    monitor = Monitor(Config(), EventStore(tmp_path))
    clear = monitor._wake.clear

    def clear_after_close_signals():
        clearing.set()
        monitor._wake.wait(3)
        clear()
        cleared.set()

    monkeypatch.setattr(mon, "camera", SimpleNamespace(DEADLINE=0.2))
    monkeypatch.setattr(monitor._wake, "clear", clear_after_close_signals)
    monitor.start()
    try:
        assert clearing.wait(1)
        monitor.close()
        assert cleared.is_set()
        assert not monitor._thread.is_alive()
    finally:
        monitor._wake.set()
        monitor.close()
        monitor._thread.join(1)
        monitor.store.close()


def test_close_with_full_queue_skips_backlog(tmp_path):
    started, release = threading.Event(), threading.Event()
    seen = []

    def on_frame(_depth, frame, *, generation):
        seen.append(frame)
        started.set()
        release.wait(3)

    m = Monitor(Config(), EventStore(tmp_path), Src([(None, BGR)]))
    frames = m._owner.frames
    m._on_frame = on_frame
    m.start()
    closer = None
    try:
        assert started.wait(1)
        for i in range(13):
            frames.append((None, i))
        assert len(frames) == 12
        closer = threading.Thread(target=m.close)
        closer.start()
        assert m._stop.wait(1)
        release.set()
        closer.join(1)
        assert not closer.is_alive()
        assert len(seen) == 1 and seen[0] is BGR
        assert not frames
    finally:
        release.set()
        if closer is None:
            m.close()
        else:
            closer.join()


def test_detector_timing_preserves_30fps_config_at_lower_rate(tmp_path):
    cfg = Config()
    m = Monitor(cfg, EventStore(tmp_path))
    assert m._rgb.cfg.warmup_frames == m._depth.cfg.warmup_frames == 6
    assert m._rgb.cfg.consecutive_frames == m._depth.cfg.consecutive_frames == 2
    assert m._rgb.cfg.hold_frames == m._depth.cfg.hold_frames == 2
    assert m._depth.cfg.adopt_frames == 12
    assert m._depth.cfg.learn_rate == pytest.approx(1 - (1 - cfg.depth.learn_rate) ** 5)
    assert cfg.depth.warmup_frames == 30


class Notifier:
    def __init__(self):
        self.calls = []

    def notify(self, title, msg):
        self.calls.append((title, msg))


def make(tmp_path, seq, frame=(DEPTH, BGR), res=DepthResult, cooldown=60, armed=True, clock=None):
    cfg = Config()
    cfg.alerts.cooldown_s, cfg.alerts.armed = cooldown, armed
    store, n, got = EventStore(tmp_path), Notifier(), []
    det = Det(seq, res)
    kw = {"depth_det": det} if res is DepthResult else {"rgb_det": det}
    m = Monitor(cfg, store, Src([frame] * len(seq)), notifier=n, on_event=got.append,
                clock=clock or count(step=0.2).__next__, **kw)
    return m, store, n, got


def run(m, n):
    for _ in range(n):
        m.step()


def test_rising_edge_only_once_with_snapshot_and_push(tmp_path):
    m, store, n, got = make(tmp_path, [False, True, True, True, False])
    run(m, 5)
    assert len(got) == 1 and got[0]["kind"] == "person" and got[0]["source"] == "depth"
    assert store.snapshot_path(got[0]["id"]).read_bytes()[:2] == b"\xff\xd8"
    assert n.calls == [("homeWatch: person", "person detected (depth)")]
    assert m.status()["camera"] == "depth"


def test_cooldown_then_allows_again(tmp_path):
    clock = Clock()
    m, store, n, got = make(tmp_path, [True, False, True, False, True], clock=clock)
    run(m, 1)
    clock.t = 1; m.step()
    clock.t = 30; m.step()  # second rising edge inside cooldown
    assert len(got) == 1
    clock.t = 31; m.step()
    clock.t = 61; m.step()
    assert len(got) == 2


def test_storage_failure_rate_limits_retries_and_still_delivers(tmp_path, monkeypatch, caplog):
    clock = Clock()
    m, store, notifier, got = make(tmp_path, [True] * 6, clock=clock)
    real_add = store.add
    attempts = []

    def fail_twice(*args, **kwargs):
        attempts.append(1)
        if len(attempts) <= 2:
            raise RuntimeError("temporary storage failure")
        return real_add(*args, **kwargs)

    monkeypatch.setattr(store, "add", fail_twice)
    m.step()
    clock.t = 1
    m.step()
    assert len(attempts) == 1 and got == [] and notifier.calls == []
    clock.t = 5
    m.step()
    clock.t = 6
    m.step()
    assert len(attempts) == 2 and got == []
    clock.t = 10
    run(m, 2)

    assert len(attempts) == 3
    assert len(got) == len(notifier.calls) == 1
    assert caplog.text.count("event storage failed") == 2


def test_failed_event_write_retries_after_noop_arm(tmp_path, monkeypatch):
    clock = Clock()
    m, store, _, events = make(tmp_path, [True, True], clock=clock)
    real_add = store.add
    revisions = []

    def arm_then_fail(*args, **kwargs):
        status = m.status()
        revisions.append(m.auto_arm(status["instance_id"], status["arm_rev"])["arm_rev"])
        raise OSError("temporary storage failure")

    before = m.status()["arm_rev"]
    monkeypatch.setattr(store, "add", arm_then_fail)
    m.step()
    assert not events
    assert revisions == [before + 1]
    monkeypatch.setattr(store, "add", real_add)
    clock.t = 5
    m.step()
    assert len(events) == 1


def test_disarmed_no_event_and_arm_toggle(tmp_path):
    m, store, n, got = make(tmp_path, [True, False, True], armed=False)
    run(m, 2)
    assert got == [] and store.list() == [] and n.calls == []
    m.armed = True
    m.step()
    assert len(got) == 1


def test_rgb_used_when_color_only(tmp_path):
    m, store, n, got = make(tmp_path, [True], frame=(None, BGR), res=RgbResult)
    m.step()
    assert got[0]["source"] == "rgb" and m.status()["camera"] == "rgb"


def test_no_camera_status_and_loop_survives(tmp_path):
    m = Monitor(Config(), EventStore(tmp_path))
    status = m.status()
    assert status.pop("instance_id")
    assert status.pop("camera_choice") == "auto"
    assert status.pop("camera_switch") == dict(request_id=None, target=None, state="idle", error=None)
    assert not status.pop("learning")
    assert status == {"camera": None, "mic": None, "armed": True, "fps": 0.0, "api": "up",
                      "arm_rev": 0, "lease": None, "lease_start_operation_id": None}
    assert m.step() is False and m.live_jpeg() is None
    m.start()
    m.close()


def test_depth_only_snapshot_is_colorized_jpeg():
    assert to_jpeg(DEPTH, None)[:2] == b"\xff\xd8"
    assert to_jpeg(None, None) is None


def test_live_jpeg_and_fps(tmp_path):
    clock = Clock()
    m, *_ = make(tmp_path, [False] * 3, clock=clock)
    m.step(); clock.t = 1.0; m.step()
    assert m.live_jpeg()[:2] == b"\xff\xd8"
    assert m.status()["fps"] == 2.0


def test_live_jpeg_is_encoded_once_per_new_frame(tmp_path, monkeypatch):
    m, *_ = make(tmp_path, [False])
    calls = []
    original = mon.to_jpeg
    monkeypatch.setattr(mon, "to_jpeg", lambda *args: calls.append(1) or original(*args))
    m.step()
    assert m.live_jpeg() == m.live_jpeg()
    assert len(calls) == 1


def test_live_jpeg_reencodes_when_a_new_frame_arrives(tmp_path, monkeypatch):
    m, *_ = make(tmp_path, [False, False])
    calls = []
    original = mon.to_jpeg
    monkeypatch.setattr(mon, "to_jpeg", lambda *args: calls.append(1) or original(*args))
    m.step()
    m.live_jpeg(); m.live_jpeg()
    assert len(calls) == 1  # same frame: one encode
    m.step()
    m.live_jpeg(); m.live_jpeg()
    assert len(calls) == 2  # new frame: re-encoded once


def test_relearn_resets_detectors_on_next_frame_only(tmp_path):
    m, *_ = make(tmp_path, [False, False])
    resets = []
    m._depth.reset = lambda: resets.append("d")
    m._rgb.reset = lambda: resets.append("r")
    m.relearn()
    assert resets == []  # request thread never touches detectors
    m.step()
    assert resets == ["d", "r"]
    m.step()
    assert resets == ["d", "r"]


def test_apply_swaps_sections_without_reset_and_rebuilds_notifier(tmp_path):
    m, *_ = make(tmp_path, [False])
    m._depth.reset = lambda: (_ for _ in ()).throw(AssertionError("reset"))
    new = Config()
    new.depth.delta_mm = 123
    new.ntfy.topic = "t" * 20
    m.apply(new)
    assert m.cfg is new and m._depth.cfg.delta_mm == 123
    assert m._depth.cfg.warmup_frames == m._rgb.cfg.warmup_frames == 6
    assert m._notifier._topic == "t" * 20


class Voice:
    def __init__(self, seq):
        self.seq = list(seq)

    def feed(self, b):
        return self.seq.pop(0)


class Mic:
    read_available = 160

    def __init__(self):
        self.stopped = self.closed = False

    def read(self, n):
        return b"\0" * 2 * n, False

    def stop(self):
        self.stopped = True

    def close(self):
        self.closed = True


def test_voice_event_and_close(tmp_path):
    store, got, mic = EventStore(tmp_path), [], Mic()
    m = Monitor(Config(), store, voice=Voice([False, True, True]), mic=mic, on_event=got.append)
    assert m.status()["mic"] == "on"
    for _ in range(3):
        assert m.step() is True
    assert [e["kind"] for e in got] == ["voice"] and got[0]["source"] == "audio"
    m.close()
    assert mic.stopped and mic.closed


def test_step_exception_does_not_kill_thread(tmp_path, monkeypatch):
    m = Monitor(Config(), EventStore(tmp_path))
    calls = []
    def boom():
        calls.append(1)
        m._stop.set()
        raise RuntimeError("x")
    monkeypatch.setattr(m, "step", boom)
    m._run()
    assert calls == [1]


def test_open_audio_off_logged_once(monkeypatch, caplog):
    monkeypatch.setattr(mon, "make_voice_detector", lambda c: object())
    monkeypatch.setattr(mon, "open_mic", lambda d: None)
    with caplog.at_level(logging.INFO, logger="homewatch.monitor"):
        assert mon.open_audio(Config().audio) == (None, None)
    assert caplog.text.count("audio off") == 1
    monkeypatch.setattr(mon, "make_voice_detector", lambda c: None)
    assert mon.open_audio(Config().audio) == (None, None)


def test_open_audio_ok(monkeypatch):
    monkeypatch.setattr(mon, "make_voice_detector", lambda c: "v")
    monkeypatch.setattr(mon, "open_mic", lambda d: "m")
    assert mon.open_audio(Config().audio) == ("v", "m")


def test_open_audio_honors_disabled_without_opening_mic(monkeypatch):
    cfg = Config().audio
    cfg.enabled = False
    monkeypatch.setattr(mon, "make_voice_detector", lambda c: (_ for _ in ()).throw(AssertionError()))
    monkeypatch.setattr(mon, "open_mic", lambda d: (_ for _ in ()).throw(AssertionError()))
    assert mon.open_audio(cfg) == (None, None)


def test_close_discards_frame_returned_by_in_flight_read(tmp_path):
    class BlockingSource:
        def __init__(self):
            self.reading = threading.Event()
            self.released = threading.Event()

        def read(self):
            self.reading.set()
            self.released.wait(2)
            return DEPTH, BGR

        def close(self):
            self.released.set()

    source = BlockingSource()
    store, got = EventStore(tmp_path), []
    m = Monitor(Config(), store, source=source,
                depth_det=Det([True], DepthResult), on_event=got.append)
    m.start()
    assert source.reading.wait(1)
    m.close()

    assert got == []
    assert store.list() == []


def test_armed_property_is_safe_during_concurrent_access(tmp_path):
    m = Monitor(Config(), EventStore(tmp_path))
    threads = [threading.Thread(
        target=lambda: [setattr(m, "armed", i % 2 == 0) for i in range(100)])
        for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert isinstance(m.armed, bool)


def test_open_audio_honors_disabled_without_opening_mic(monkeypatch):
    cfg = Config().audio
    cfg.enabled = False
    monkeypatch.setattr(mon, "make_voice_detector", lambda c: (_ for _ in ()).throw(AssertionError()))
    monkeypatch.setattr(mon, "open_mic", lambda d: (_ for _ in ()).throw(AssertionError()))
    assert mon.open_audio(cfg) == (None, None)


def test_close_leaves_blocked_source_to_its_owner(tmp_path, monkeypatch):
    monkeypatch.setattr(mon.camera, "DEADLINE", .05)
    class BlockingSource:
        def __init__(self):
            self.reading = threading.Event()
            self.released = threading.Event()
            self.closed = False

        def read(self):
            self.reading.set()
            self.released.wait(2)
            return None

        def close(self):
            self.closed = True
            self.released.set()

    source = BlockingSource()
    m = Monitor(Config(), EventStore(tmp_path), source=source)
    owner = m._owner
    m.start()
    try:
        assert source.reading.wait(1)
        m.close()
        assert not source.closed and not m._thread.is_alive()
    finally:
        source.released.set()
        owner.thread.join(1)
    assert source.closed and not owner.thread.is_alive()


def test_armed_property_is_safe_during_concurrent_access(tmp_path):
    m = Monitor(Config(), EventStore(tmp_path))
    threads = [threading.Thread(target=lambda: [setattr(m, "armed", i % 2 == 0) for i in range(100)])
               for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert isinstance(m.armed, bool)
