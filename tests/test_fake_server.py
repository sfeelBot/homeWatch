import importlib.util
from pathlib import Path


def _load_fake_server():
    path = Path(__file__).parents[1] / "tools" / "fake_server.py"
    spec = importlib.util.spec_from_file_location("fake_server", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_fake_monitor_generates_jpeg_and_reports_mutable_arm_state():
    fake_server = _load_fake_server()
    monitor = fake_server.FakeMonitor()

    first = monitor.next_frame()
    monitor.armed = False

    assert first.startswith(b"\xff\xd8")
    assert first.endswith(b"\xff\xd9")
    assert monitor.live_jpeg() == first
    assert monitor.status() == {
        "camera": "rgb",
        "mic": None,
        "armed": False,
        "fps": 5.0,
        "api": "up",
    }
