import importlib.util
import threading
import time
from pathlib import Path

import pytest

from homewatch.admin import AdminState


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
    status = monitor.status()
    assert status.pop("arm_rev") == 1
    assert status.pop("instance_id")
    assert status.pop("lease") is None
    assert status.pop("lease_start_operation_id") is None
    assert status.pop("camera_choice") == "auto"
    assert status.pop("camera_switch")["state"] == "idle"
    assert not status.pop("learning")
    assert status == {
        "camera": "rgb",
        "mic": None,
        "armed": False,
        "fps": 5.0,
        "api": "up",
    }


def test_fake_server_traces_synthetic_arm_requests_in_order():
    from fastapi.testclient import TestClient

    fake = _load_fake_server()
    records = []
    monitor = fake.FakeMonitor()
    app = fake.make_api_app("test-credential", monitor, None, fake.Hub())
    fake.trace_arm_requests(app, monitor, records.append)
    client = TestClient(app, headers={"Authorization": "Bearer test-credential"})
    status = client.get("/api/status").json()
    assert client.post("/api/lease", json={
        "instance_id": status["instance_id"], "expected_rev": status["arm_rev"],
        "ttl_s": 60, "lease_id": None,
    }).status_code == 200
    client.get("/api/status")
    assert client.post("/api/arm", json={"armed": True}).status_code == 200

    assert [record["path"] for record in records] == [
        "/api/status", "/api/lease", "/api/status", "/api/arm"]
    assert records[1]["lease_active"] and not records[2]["armed"]
    assert records[3]["body"] == {"armed": True}


@pytest.mark.parametrize("outcome", ["success", "failure", "busy"])
def test_fake_camera_outcomes_and_publisher_gate(tmp_path, outcome):
    from fastapi.testclient import TestClient

    fake = _load_fake_server()
    monitor = fake.FakeMonitor(camera_outcome=outcome, camera_delay=.3)
    store, hub = fake.EventStore(tmp_path), fake.Hub()
    publisher = fake.EventPublisher(monitor, store, hub, .02)
    state = AdminState(tmp_path / "config.json", monitor.cfg, monitor, store, "fixture")
    app = fake.make_api_app("fixture", monitor, store, hub, camera_admin=state)
    ticked_while_gated = threading.Event()
    check_boundary = monitor._camera_boundary
    gated_boundaries = 0
    gated_writes = []
    add = store.add

    def boundary():
        nonlocal gated_boundaries
        gated = check_boundary()
        if gated and monitor._transition is not None and monitor._transition.ack.is_set():
            gated_boundaries += 1
            if gated_boundaries >= 3:
                ticked_while_gated.set()
        return gated

    def record_write(*args, **kwargs):
        if monitor._transition is not None:
            gated_writes.append(True)
        return add(*args, **kwargs)

    monitor._camera_boundary = boundary
    store.add = record_write
    monitor.armed = False
    publisher.start()
    try:
        with TestClient(app, headers={"Authorization": "Bearer fixture"}) as client:
            response = client.post("/api/camera", json={"choice": "realsense", "request_id": "fake_request"})
            if outcome == "busy":
                assert response.status_code == 409 and response.json() == {"error": "busy"}
                return
            assert response.status_code == 202
            monitor.armed = True
            assert ticked_while_gated.wait(1)
            response = client.post("/api/camera", json={"choice": "webcam:2", "request_id": "other_request"})
            assert response.status_code == 409
            assert monitor._transition is not None and store.list() == []
            end = time.monotonic() + 2
            terminal = "done" if outcome == "success" else "failed"
            while time.monotonic() < end:
                if monitor.status()["camera_switch"]["state"] == terminal and store.list():
                    break
                time.sleep(.01)
            else:
                pytest.fail("fake publisher did not resume after the switch")
            stamp = monitor.status()
            assert stamp["camera"] == ("depth" if outcome == "success" else "rgb")
            assert stamp["camera_switch"]["error"] == (None if outcome == "success" else "open_failed")
            assert not gated_writes
    finally:
        publisher.close()
        monitor.close()
        store.close()
