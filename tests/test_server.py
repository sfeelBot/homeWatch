import asyncio
import logging
import threading
import time

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from homewatch.events import EventStore
from homewatch.server import ConnectionLimit, Hub, make_admin_app, make_api_app, mjpeg_frames

TOKEN = "t0k" * 10
AUTH = {"Authorization": f"Bearer {TOKEN}"}


class FakeMonitor:
    armed = True

    def __init__(self):
        self.encodes = 0

    def status(self):
        return {"camera": None, "mic": None, "armed": self.armed, "fps": 0.0}

    def live_jpeg(self):
        self.encodes += 1
        return b"\xff\xd8jpeg"


@pytest.fixture
def env(tmp_path):
    store, mon, hub = EventStore(tmp_path), FakeMonitor(), Hub()
    with TestClient(make_api_app(TOKEN, mon, store, hub)) as c:
        yield c, store, mon, hub


@pytest.mark.parametrize("path", ["/api/status", "/api/events", "/api/events/1/snapshot",
                                  "/api/live.mjpg"])
def test_401_without_or_wrong_token(env, path):
    c = env[0]
    assert c.get(path).status_code == 401
    assert c.get(path, headers={"Authorization": "Bearer nope"}).status_code == 401
    assert c.get(path, headers={"Authorization": "Basic " + TOKEN}).status_code == 401


def test_failed_auth_logs_only_client_ip(env, caplog):
    with caplog.at_level(logging.WARNING, logger="homewatch.server"):
        env[0].get("/api/status", headers={"Authorization": "Bearer TOPSECRET"})
    assert "TOPSECRET" not in caplog.text
    assert "testclient" in caplog.text


def test_arm_requires_token_and_toggles(env):
    c, _, mon, _ = env
    assert c.post("/api/arm", json={"armed": False}).status_code == 401
    r = c.post("/api/arm", json={"armed": False}, headers=AUTH)
    assert r.json()["armed"] is False and mon.armed is False
    assert c.post("/api/arm", json={"armed": "maybe"}, headers=AUTH).status_code == 422


def test_status_events_snapshot(env):
    c, store, _, _ = env
    assert c.get("/api/status", headers=AUTH).json() == {
        "camera": None, "mic": None, "armed": True, "fps": 0.0}
    a = store.add("person", "depth", jpeg=b"\xff\xd8x")
    b = store.add("voice", "audio")
    got = c.get("/api/events", headers=AUTH).json()
    assert [e["id"] for e in got] == [b["id"], a["id"]]
    assert [e["id"] for e in c.get(f"/api/events?before={b['id']}&limit=1", headers=AUTH).json()] == [a["id"]]
    assert c.get("/api/events?limit=0", headers=AUTH).status_code == 422
    assert c.get("/api/events?before=0", headers=AUTH).status_code == 422
    r = c.get(f"/api/events/{a['id']}/snapshot", headers=AUTH)
    assert r.content == b"\xff\xd8x" and r.headers["content-type"] == "image/jpeg"
    assert r.headers["cache-control"] == "no-store"
    assert c.get(f"/api/events/{b['id']}/snapshot", headers=AUTH).status_code == 404
    assert c.get("/api/events/999/snapshot", headers=AUTH).status_code == 404
    assert c.get("/api/events/0/snapshot", headers=AUTH).status_code == 422
    assert c.get("/api/events/..%2Fevents.db/snapshot", headers=AUTH).status_code in (404, 422)


def test_no_cors_headers(env):
    r = env[0].get("/api/status", headers={**AUTH, "Origin": "http://evil.example"})
    assert "access-control-allow-origin" not in r.headers


def test_ws_rejects_bad_token(env):
    c = env[0]
    for url in ("/api/ws", "/api/ws?token=wrong"):
        with pytest.raises(WebSocketDisconnect) as e:
            with c.websocket_connect(url):
                pass
        assert e.value.code == 1008


def test_ws_receives_broadcast_from_other_thread(env):
    c, _, _, hub = env
    with c.websocket_connect(f"/api/ws?token={TOKEN}") as ws:
        thread = threading.Thread(target=hub.publish, args=({"id": 7, "kind": "person"},))
        thread.start()
        thread.join()
        assert ws.receive_json() == {"id": 7, "kind": "person"}


def test_ws_accepts_bearer_header_and_drops_disconnected_client(env):
    c, _, _, hub = env
    with c.websocket_connect("/api/ws", headers=AUTH):
        assert len(hub._queues) == 1
    deadline = time.monotonic() + 1
    while hub._queues and time.monotonic() < deadline:
        time.sleep(0.01)
    assert hub._queues == set()


def test_hub_limits_subscribers_to_eight_and_frees_slots():
    # Unit-level on purpose: opening nine TestClient websockets hangs intermittently on Windows
    # (anyio portal teardown). The real-server cap was checked with a live client instead.
    hub = Hub()
    queues = [hub.subscribe() for _ in range(8)]
    assert all(q is not None for q in queues)
    assert hub.subscribe() is None
    hub.unsubscribe(queues[0])
    assert hub.subscribe() is not None


def test_hub_drops_oldest_when_full_and_noop_without_loop():
    Hub().publish({"x": 1})  # no loop yet: ignored
    hub = Hub()
    q = hub.subscribe()
    for i in range(101):
        hub._put(i)
    assert q.qsize() == 100 and q.get_nowait() == 1


def test_hub_publish_is_noop_after_loop_closed():
    hub = Hub()
    loop = asyncio.new_event_loop()
    hub.loop = loop
    loop.close()
    hub.publish({"x": 1})


def test_hub_lifespan_clears_loop(tmp_path):
    hub = Hub()
    app = make_api_app(TOKEN, FakeMonitor(), EventStore(tmp_path), hub)
    with TestClient(app):
        assert hub.loop is not None
    assert hub.loop is None


def test_connection_limit_caps_three_streams():
    limit = ConnectionLimit(3)
    assert [limit.acquire() for _ in range(4)] == [True, True, True, False]
    limit.release()
    assert limit.acquire() is True


def test_mjpeg_frames_stop_on_disconnect_and_only_encode_while_connected():
    mon, polls = FakeMonitor(), iter([False, False, True])

    async def disconnected():
        return next(polls)

    async def collect():
        return [p async for p in mjpeg_frames(mon, 1000, disconnected)]

    parts = asyncio.run(collect())
    assert len(parts) == 2 and mon.encodes == 2
    assert parts[0].startswith(b"--hwframe\r\nContent-Type: image/jpeg\r\nContent-Length: 6")
    assert b"\xff\xd8jpeg" in parts[0]


def test_mjpeg_skips_when_no_frame():
    class Empty(FakeMonitor):
        def live_jpeg(self):
            return None
    polls = iter([False, True])

    async def disconnected():
        return next(polls)

    async def collect():
        return [p async for p in mjpeg_frames(Empty(), 1000, disconnected)]
    assert asyncio.run(collect()) == []


def test_live_endpoint_content_type(env):
    c = env[0]
    # Don't consume the infinite body: patch the generator to end after one part.
    from homewatch import server
    orig = server.mjpeg_frames

    async def one(monitor, fps, disc):
        yield b"--hwframe\r\n\r\n"
    server.mjpeg_frames = one
    try:
        r = c.get("/api/live.mjpg", headers=AUTH)
    finally:
        server.mjpeg_frames = orig
    assert r.headers["content-type"].startswith("multipart/x-mixed-replace; boundary=hwframe")
    assert r.headers["cache-control"] == "no-store"


def test_s3_api_stream_aborted_before_start_frees_slot(tmp_path):
    store = EventStore(tmp_path)
    app = make_api_app(TOKEN, FakeMonitor(), store, Hub())
    scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"}, "http_version": "1.1",
             "method": "GET", "path": "/api/live.mjpg", "raw_path": b"/api/live.mjpg",
             "query_string": b"", "headers": [(b"authorization", f"Bearer {TOKEN}".encode())],
             "client": ("127.0.0.1", 1), "server": ("x", 1), "scheme": "http"}

    async def receive():
        return {"type": "http.disconnect"}

    async def send(message):
        raise OSError("client gone")
    for _ in range(6):  # cap is 3: a leak would turn later calls into 429
        try:
            asyncio.run(app(scope, receive, send))
        except Exception:
            pass
    assert app.state.streams.count == 0
    store.close()


@pytest.fixture
def admin():
    return TestClient(make_admin_app(8791), base_url="http://localhost:8791")


def test_admin_health_localhost_ok(admin):
    assert admin.get("/admin/health").json() == {"ok": True}
    assert admin.get("/admin/health", headers={"Host": "127.0.0.1:8791"}).status_code == 200
    assert admin.get("/admin/health", headers={"Origin": "http://localhost:8791"}).status_code == 200
    assert admin.get("/admin/health", headers={"Origin": "http://127.0.0.1:8791"}).status_code == 200


@pytest.mark.parametrize("host", ["evil.example", "localhost.evil.example", "192.168.1.5:8791",
                                  "127.0.0.1.evil.com", "localhost:abc", "localhost", ""])
def test_admin_rejects_foreign_host(admin, host):
    assert admin.get("/admin/health", headers={"Host": host}).status_code == 403


@pytest.mark.parametrize("origin", ["http://evil.example", "https://localhost", "null",
                                    "http://localhost.evil.example", "http://localhost:8791@evil.com",
                                    "http://localhost"])
def test_admin_rejects_foreign_origin(admin, origin):
    assert admin.get("/admin/health", headers={"Origin": origin}).status_code == 403


def test_admin_unsafe_method_requires_matching_origin_and_csrf_token(admin):
    csrf = admin.app.state.csrf
    assert admin.post("/admin/health").status_code == 403
    assert admin.post("/admin/health", headers={"Origin": "http://localhost:8791"}).status_code == 403
    assert admin.post("/admin/health", headers={"X-Admin-Token": csrf}).status_code == 403
    ok = {"Origin": "http://localhost:8791", "X-Admin-Token": csrf}
    assert admin.post("/admin/health", headers=ok).status_code == 405


@pytest.mark.parametrize("site", ["cross-site", "same-site"])
def test_admin_rejects_unsafe_fetch_site(admin, site):
    assert admin.get("/admin/health", headers={"Sec-Fetch-Site": site}).status_code == 403
