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
    status = monitor.status()
    assert status.pop("arm_rev") == 1
    assert status.pop("instance_id")
    assert status.pop("lease") is None
    assert status.pop("lease_start_operation_id") is None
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
