import threading

import pytest
from fastapi.testclient import TestClient

from homewatch.config import Config
from homewatch.monitor import Monitor
from homewatch.server import Hub, make_admin_app, make_api_app


@pytest.fixture
def lease_env():
    now = [0]
    monitor = Monitor(Config(), None, clock=lambda: now[0])
    client = TestClient(make_api_app("test-credential", monitor, None, Hub()),
                        headers={"Authorization": "Bearer test-credential"})
    return client, monitor, now


def baseline(monitor):
    status = monitor.status()
    return {"instance_id": status["instance_id"], "expected_rev": status["arm_rev"]}


def test_lease_lifecycle(lease_env):
    client, monitor, now = lease_env
    def lease(lease_id=None, ttl_s=60):
        return client.post("/api/lease", json={**baseline(monitor), "ttl_s": ttl_s,
                                              "lease_id": lease_id,
                                              "operation_id": "renew" if lease_id else None})

    assert monitor.status()["lease"] is None
    assert lease(ttl_s=59).status_code == lease(ttl_s=7201).status_code == 422
    started = lease().json()
    assert started["arm_rev"] == 1 and not monitor.armed
    now[0] = 50
    assert lease(started["lease_id"]).json() == {**started, "operation_id": "renew"}
    now[0] = 60
    assert not monitor.armed
    now[0] = 110
    assert lease(started["lease_id"]).status_code == 409
    assert monitor.armed and monitor.status()["arm_rev"] == 2
    next_lease = lease().json()
    assert client.post("/api/arm", json={"armed": False}).json()["lease"] is None
    assert lease(next_lease["lease_id"]).status_code == 409
    assert lease().json()["detail"] == "already_disarmed"


def test_exit_invalidates_delayed_start_even_when_already_armed(lease_env):
    client, monitor, _ = lease_env
    old = baseline(monitor)
    assert client.post("/api/auto-arm", json=old).json()["arm_rev"] == 1
    assert client.post("/api/lease", json={**old, "ttl_s": 60, "lease_id": None}).status_code == 409
    assert client.post("/api/auto-arm", json={**baseline(monitor),
                                           "instance_id": "retired"}).status_code == 409
    assert monitor.armed


@pytest.mark.parametrize(("delayed_operation", "predecessor"), [
    ("current", "previous"),
    ("previous", "initial"),
    ("previous", "current"),
    ("superseded", "previous"),
])
def test_delayed_renewal_does_not_extend_lease(lease_env, delayed_operation, predecessor):
    client, monitor, now = lease_env
    started = client.post("/api/lease", json={**baseline(monitor), "ttl_s": 60,
                          "operation_id": "initial"}).json()
    payload = {**baseline(monitor), "ttl_s": 60, "lease_id": started["lease_id"]}
    now[0] = 5
    assert client.post("/api/lease", json={**payload, "operation_id": "previous",
                       "expected_operation_id": "initial"}).status_code == 200
    now[0] = 10
    assert client.post("/api/lease", json={**payload, "operation_id": "current",
                       "expected_operation_id": "previous"}).status_code == 200
    now[0] = 30
    assert client.post("/api/lease", json={**payload, "operation_id": delayed_operation,
                       "expected_operation_id": predecessor}).status_code == 409
    assert monitor.status()["lease"]["expires_in_s"] == 40
    assert monitor.status()["lease"]["operation_id"] == "current"
    now[0] = 70
    assert monitor.armed


def test_failed_lease_id_generation_keeps_monitor_armed(lease_env, monkeypatch):
    _, monitor, _ = lease_env
    before = baseline(monitor)

    def fail():
        raise RuntimeError("ID generation failed")

    monkeypatch.setattr("homewatch.monitor.uuid.uuid4", fail)
    with pytest.raises(RuntimeError, match="ID generation failed"):
        monitor.lease(**before, ttl_s=60, lease_id=None)
    assert monitor.armed
    assert baseline(monitor) == before
    assert monitor.status()["lease"] is None


def test_lease_operation_identity_survives_only_its_expiry(lease_env):
    client, monitor, now = lease_env

    def write(op, lease_id=None):
        return client.post("/api/lease", json={**baseline(monitor), "ttl_s": 60,
                           "lease_id": lease_id, "operation_id": op,
                           "expected_operation_id": "start" if lease_id else None}).json()

    started = write("start")
    assert monitor.status()["lease_start_operation_id"] == "start"
    assert monitor.status()["lease"]["operation_id"] == "start"
    assert write("renew", started["lease_id"])["operation_id"] == "renew"
    assert monitor.status()["lease"]["operation_id"] == "renew"
    assert monitor.status()["lease_start_operation_id"] == "start"
    now[0] = 60
    assert monitor.status()["lease"] is None
    assert monitor.status()["lease_start_operation_id"] == "start"
    monitor.armed = False
    assert monitor.status()["lease_start_operation_id"] is None


def test_admin_write_invalidates_queued_exit(lease_env, tmp_path):
    client, monitor, _ = lease_env
    old = baseline(monitor)
    app = make_admin_app(config_path=tmp_path / "config.json", monitor=monitor)
    admin = TestClient(app, base_url="http://localhost:8791")
    response = admin.post("/admin/arm", json={"armed": False},
                          headers={"Origin": "http://localhost:8791",
                                   "X-Admin-Token": app.state.csrf})
    assert response.json()["arm_rev"] == 1
    assert client.post("/api/auto-arm", json=old).status_code == 409
    assert not monitor.armed


def test_ongoing_detection_fires_at_expiry(lease_env):
    client, monitor, now = lease_env
    events = []
    monitor.store = type("Store", (), {"add": lambda *a, **kw: {"id": 1}})()
    monitor._on_event = events.append
    assert client.post("/api/lease", json={**baseline(monitor), "ttl_s": 60,
                                           "lease_id": None}).status_code == 200
    monitor._edge("voice", "audio", True, {})
    assert not events
    now[0] = 60
    monitor._edge("voice", "audio", True, {})
    assert len(events) == 1


def test_rearm_cannot_interleave_edge_read_and_update(lease_env):
    _, monitor, _ = lease_env
    monitor.armed = False
    reading, armed = threading.Event(), threading.Event()

    class Edges(dict):
        def get(self, key, default):
            reading.set()
            assert monitor._armed_lock.locked()
            assert not armed.is_set()
            return super().get(key, default)

    def arm():
        if reading.wait(2):
            monitor.armed = True
            armed.set()

    monitor._prev = Edges()
    writer = threading.Thread(target=arm)
    writer.start()
    try:
        monitor._edge("voice", "audio", True, {})
    finally:
        writer.join(3)
    assert armed.is_set()
    assert not monitor._prev
