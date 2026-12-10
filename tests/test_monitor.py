import logging
import threading

import numpy as np

from homewatch import monitor as mon
from homewatch.config import Config
from homewatch.detect_depth import DepthResult
from homewatch.detect_rgb import RgbResult
from homewatch.events import EventStore
from homewatch.monitor import Monitor, to_jpeg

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
                clock=clock or Clock(), **kw)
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
    m.step(); clock.t = 30; m.step()  # second rising edge inside cooldown
    assert len(got) == 1
    m.step(); clock.t = 61; m.step()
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
    assert m.status() == {"camera": None, "mic": None, "armed": True, "fps": 0.0, "api": "up"}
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
    assert m.cfg is new and m._depth.cfg is new.depth and m._rgb.cfg is new.rgb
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


def test_close_closes_source_before_join_to_unblock_read(tmp_path):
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
    m.start()
    assert source.reading.wait(1)
    m.close()
    assert source.closed and not m._thread.is_alive()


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


def test_close_closes_source_before_join_to_unblock_read(tmp_path):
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
    m.start()
    assert source.reading.wait(1)
    m.close()
    assert source.closed and not m._thread.is_alive()


def test_armed_property_is_safe_during_concurrent_access(tmp_path):
    m = Monitor(Config(), EventStore(tmp_path))
    threads = [threading.Thread(target=lambda: [setattr(m, "armed", i % 2 == 0) for i in range(100)])
               for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert isinstance(m.armed, bool)
