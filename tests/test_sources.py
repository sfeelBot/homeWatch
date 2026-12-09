import sys
import types

import numpy as np

from homewatch import sources
from homewatch.config import CameraConfig


class BadCap:
    def __init__(self):
        self.released = False

    def read(self):
        raise RuntimeError("usb unplugged")

    def release(self):
        self.released = True


def test_webcam_read_exception_returns_none_and_logs_once(caplog):
    cam = sources.Webcam(BadCap())
    assert cam.read() is None
    assert cam.read() is None
    assert len(caplog.records) == 1


def test_webcam_read_ok_and_not_ok():
    class Cap:
        def __init__(self, ok):
            self.ok = ok

        def read(self):
            return self.ok, "frame"

    assert sources.Webcam(Cap(True)).read() == (None, "frame")
    assert sources.Webcam(Cap(False)).read() is None


def fake_cv2(cap):
    m = types.SimpleNamespace(CAP_PROP_FRAME_WIDTH=3, CAP_PROP_FRAME_HEIGHT=4, CAP_PROP_FPS=5)
    m.VideoCapture = lambda idx: cap
    return m


def test_webcam_applies_size_and_fps(monkeypatch):
    sets = {}

    class Cap:
        def isOpened(self):
            return True

        def set(self, prop, val):
            sets[prop] = val

    monkeypatch.setitem(sys.modules, "cv2", fake_cv2(Cap()))
    cam = sources._open_webcam(CameraConfig(width=640, height=360, fps=15))
    assert isinstance(cam, sources.Webcam)
    assert sets == {3: 640, 4: 360, 5: 15}


def test_webcam_released_when_set_fails(monkeypatch):
    class Cap(BadCap):
        def isOpened(self):
            return True

        def set(self, prop, val):
            raise RuntimeError("unsupported")

    cap = Cap()
    monkeypatch.setitem(sys.modules, "cv2", fake_cv2(cap))
    assert sources._open_webcam(CameraConfig()) is None
    assert cap.released


def test_webcam_not_opened_released(monkeypatch):
    class Cap(BadCap):
        def isOpened(self):
            return False

    cap = Cap()
    monkeypatch.setitem(sys.modules, "cv2", fake_cv2(cap))
    assert sources._open_webcam(CameraConfig()) is None
    assert cap.released


def fake_rs(pipe, devices=1, align_fails=False):
    rs = types.SimpleNamespace()
    rs.context = lambda: types.SimpleNamespace(
        query_devices=lambda: types.SimpleNamespace(size=lambda: devices))
    rs.pipeline = lambda: pipe
    rs.config = lambda: types.SimpleNamespace(enable_stream=lambda *a: None)
    rs.stream = types.SimpleNamespace(depth=1, color=2)
    rs.format = types.SimpleNamespace(z16=1, bgr8=2)

    def align(s):
        if align_fails:
            raise RuntimeError("align")
        return "align"
    rs.align = align
    return rs


class Pipe:
    def __init__(self, start_fails=False):
        self.stopped = 0
        self.start_fails = start_fails

    def start(self, rc):
        if self.start_fails:
            raise RuntimeError("no power")

    def stop(self):
        self.stopped += 1


def test_realsense_stopped_when_init_fails_after_start(monkeypatch):
    pipe = Pipe()
    monkeypatch.setitem(sys.modules, "pyrealsense2", fake_rs(pipe, align_fails=True))
    assert sources._open_realsense(CameraConfig()) is None
    assert pipe.stopped == 1


def test_realsense_start_failure_returns_none(monkeypatch):
    pipe = Pipe(start_fails=True)
    monkeypatch.setitem(sys.modules, "pyrealsense2", fake_rs(pipe))
    assert sources._open_realsense(CameraConfig()) is None


def test_realsense_no_device_returns_none(monkeypatch):
    monkeypatch.setitem(sys.modules, "pyrealsense2", fake_rs(Pipe(), devices=0))
    assert sources._open_realsense(CameraConfig()) is None


def test_realsense_opens_and_close_survives_stop_error(monkeypatch):
    pipe = Pipe()
    monkeypatch.setitem(sys.modules, "pyrealsense2", fake_rs(pipe))
    cam = sources._open_realsense(CameraConfig())
    assert isinstance(cam, sources.RealSenseCamera)
    pipe.stop = lambda: 1 / 0
    cam.close()  # logged, no raise


class Frame:
    def __init__(self, arr):
        self.arr = arr

    def get_data(self):
        return self.arr

    def __bool__(self):
        return True


def test_realsense_read_copies_arrays():
    depth, color = np.zeros((2, 2), np.uint16), np.zeros((2, 2, 3), np.uint8)
    fs = types.SimpleNamespace(get_depth_frame=lambda: Frame(depth), get_color_frame=lambda: Frame(color))
    pipe = types.SimpleNamespace(wait_for_frames=lambda t: fs)
    cam = sources.RealSenseCamera(pipe, types.SimpleNamespace(process=lambda f: f))
    d, c = cam.read()
    depth[:] = 7  # SDK reuses its buffer
    color[:] = 7
    assert d.max() == 0 and c.max() == 0


def test_realsense_read_missing_frame_or_error():
    fs = types.SimpleNamespace(get_depth_frame=lambda: None, get_color_frame=lambda: None)
    pipe = types.SimpleNamespace(wait_for_frames=lambda t: fs)
    cam = sources.RealSenseCamera(pipe, types.SimpleNamespace(process=lambda f: f))
    assert cam.read() is None
    pipe.wait_for_frames = lambda t: 1 / 0
    assert cam.read() is None
