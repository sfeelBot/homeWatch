import asyncio
import json
import logging

import numpy as np
import pytest
from starlette.testclient import TestClient

from homewatch import config as cfgmod
from homewatch.config import Config
from homewatch.events import EventStore
from homewatch.monitor import Monitor
from homewatch.server import make_admin_app

API_TOKEN = "apitoken" * 5
TOPIC = "secrettopic0123456789"
BASE = "http://localhost:8791"


class FakeMon:
    armed = True
    api = "up"

    def __init__(self):
        self.applied, self.relearned = [], 0

    def status(self):
        return {"camera": None, "mic": None, "armed": self.armed, "fps": 0.0, "api": self.api}

    def apply(self, cfg):
        self.applied.append(cfg)

    def relearn(self):
        self.relearned += 1

    def live_jpeg(self):
        return b"\xff\xd8jpeg"


@pytest.fixture
def env(tmp_path):
    cfg = Config()
    cfg.ntfy.topic = TOPIC
    path = tmp_path / "config.json"
    mon, store = FakeMon(), EventStore(tmp_path)
    app = make_admin_app(8791, path, mon, store, API_TOKEN, cfg)
    c = TestClient(app, base_url=BASE)
    c.headers.update({"Origin": BASE, "X-Admin-Token": app.state.csrf})
    yield c, path, mon, store, app
    store.close()


def bare(app):
    return TestClient(app, base_url=BASE)


GETS = ["/", "/static/app.js", "/admin/config", "/admin/status", "/admin/events", "/admin/pairing",
        "/admin/live.mjpg"]
POSTS = ["/admin/arm", "/admin/relearn", "/admin/ntfy/topic"]


@pytest.mark.parametrize("path", GETS)
def test_get_routes_reject_foreign_host_origin_fetch_site(env, path):
    c = env[0]
    for h in ({"Host": "evil.example"}, {"Origin": "http://evil.example"},
              {"Sec-Fetch-Site": "cross-site"}):
        assert c.get(path, headers=h).status_code == 403


@pytest.mark.parametrize("path", POSTS + ["/admin/config"])
def test_unsafe_routes_reject_foreign_host_origin_fetch_site(env, path):
    c = env[0]
    method = c.put if path == "/admin/config" else c.post
    body = {"json": {}} if path != "/admin/ntfy/topic" else {}
    for h in ({"Host": "evil.example"}, {"Origin": "http://evil.example"},
              {"Sec-Fetch-Site": "cross-site"}):
        assert method(path, headers=h, **body).status_code == 403
    assert env[2].relearned == 0 and env[2].applied == []


@pytest.mark.parametrize("path", POSTS + ["/admin/config"])
def test_unsafe_routes_need_csrf_token(env, path):
    c, _, _, _, app = env
    method = bare(app).put if path == "/admin/config" else bare(app).post
    h = {"Origin": BASE}
    assert method(path, headers=h).status_code == 403
    assert method(path, headers={**h, "X-Admin-Token": "wrong"}).status_code == 403
    assert env[2].relearned == 0 and env[2].applied == []


def test_pairing_needs_csrf_header_and_is_only_secret_source(env):
    c, _, _, _, app = env
    assert bare(app).get("/admin/pairing").status_code == 403
    p = c.get("/admin/pairing").json()
    assert p["token"] == API_TOKEN and p["url"] == "http://127.0.0.1:8790"
    assert p["ntfy_topic"] == TOPIC
    for path in ("/admin/config", "/admin/status", "/admin/events"):
        assert API_TOKEN not in c.get(path).text


def test_security_headers_on_every_response_including_403(env):
    c = env[0]
    for r in (c.get("/"), c.get("/admin/config"), c.get("/static/app.css"),
              c.get("/admin/config", headers={"Host": "evil.example"}), c.get("/nope")):
        h = r.headers
        assert "default-src 'self'" in h["content-security-policy"]
        assert "frame-ancestors 'none'" in h["content-security-policy"]
        csp = h["content-security-policy"]
        assert "script-src 'self'" in csp and "object-src 'none'" in csp
        assert "blob:" not in csp and "unsafe-inline" not in csp  # no inline JS, no blob images
        assert h["x-content-type-options"] == "nosniff"
        assert h["referrer-policy"] == "no-referrer"
        assert h["cache-control"] == "no-store"
        assert h["cross-origin-resource-policy"] == "same-origin"


def test_index_embeds_csrf_token_and_has_no_inline_script(env):
    c, _, _, _, app = env
    html = c.get("/").text
    assert app.state.csrf in html and "{{ADMIN_TOKEN}}" not in html
    assert "innerHTML" not in c.get("/static/app.js").text
    import re
    assert not re.search(r"<script(?![^>]*\bsrc=)", html)
    assert not re.search(r"\son\w+=", html)


def test_static_allowlist_and_no_escape(env):
    c = env[0]
    assert c.get("/static/app.js").headers["content-type"].startswith("text/javascript")
    assert c.get("/static/app.css").status_code == 200
    for p in ("/static/index.html", "/static/..%2Fserver.py", "/static/%2e%2e/server.py",
              "/static/../server.py", "/static/__init__.py", "/static/..%5Cserver.py"):
        assert c.get(p).status_code == 404


def test_get_config_masks_topic_and_never_has_api_token(env):
    c = env[0]
    r = c.get("/admin/config")
    assert r.json()["config"]["ntfy"]["topic"] == "********"
    assert TOPIC not in r.text and API_TOKEN not in r.text
    assert r.json()["restart_required"] == []


def test_put_saves_applies_and_keeps_topic(env):
    c, path, mon, _, _ = env
    body = c.get("/admin/config").json()["config"]
    body["depth"]["delta_mm"] = 250
    body["alerts"]["cooldown_s"] = 5
    r = c.put("/admin/config", json=body)
    assert r.status_code == 200
    assert set(r.json()["applied"]) == {"depth.delta_mm", "alerts.cooldown_s"}
    assert r.json()["restart_required"] == []
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["depth"]["delta_mm"] == 250 and saved["ntfy"]["topic"] == TOPIC
    assert mon.applied[-1].depth.delta_mm == 250
    assert c.get("/admin/config").json()["config"]["depth"]["delta_mm"] == 250


def test_put_partial_and_restart_required(env):
    c, path, *_ = env
    r = c.put("/admin/config", json={"camera": {"fps": 15}, "depth": {"roi": [0.1, 0.1, 0.9, 0.9]}})
    assert r.json()["restart_required"] == ["camera.fps"]
    assert "depth.roi" in r.json()["applied"] and "camera.fps" not in r.json()["applied"]
    assert c.get("/admin/status").json()["restart_required"] == ["camera.fps"]
    # changing it back clears the pending restart
    assert c.put("/admin/config", json={"camera": {"fps": 30}}).json()["restart_required"] == []


@pytest.mark.parametrize("body,field", [
    ({"depth": {"delta_mm": 0}}, "depth.delta_mm"),
    ({"depth": {"delta_mm": "x"}}, "depth.delta_mm"),
    ({"depth": {"delta_mm": True}}, "depth.delta_mm"),
    ({"depth": {"roi": [0.9, 0, 0.1, 1]}}, "depth.roi"),
    ({"depth": {"roi": [0, 0, 1]}}, "depth.roi"),
    ({"ntfy": {"url": "http://evil.example"}}, "ntfy.url"),
    ({"ntfy": {"topic": "short"}}, "ntfy.topic"),
    ({"server": {"api_host": "8.8.8.8"}}, "server.api_host"),
    ({"bogus": 1}, "bogus"),
    ({"depth": {"bogus": 1}}, "depth.bogus"),
    ({"depth": 5}, "depth"),
])
def test_put_invalid_is_400_with_field_and_changes_nothing(env, body, field):
    c, path, mon, _, _ = env
    r = c.put("/admin/config", json=body)
    assert r.status_code == 400 and r.json()["field"].startswith(field.split(".")[0])
    assert field in r.json()["detail"] or r.json()["field"] == field
    assert not path.exists() and mon.applied == []


def test_put_non_object_and_bad_json_are_400(env):
    c = env[0]
    assert c.put("/admin/config", json=[1]).status_code == 400
    r = c.put("/admin/config", content=b"{nope", headers={"Content-Type": "application/json"})
    assert r.status_code == 400 and r.json()["field"] is None


def test_put_body_size_limit(env):
    c = env[0]
    assert c.put("/admin/config", content=b"x" * 20000).status_code == 413
    assert c.put("/admin/config", content=b"1", headers={"Content-Length": "abc"}).status_code in (400, 413)

    def chunks():  # no Content-Length: streamed
        for _ in range(3):
            yield b" " * 8000
    assert c.put("/admin/config", content=chunks()).status_code == 413


def test_error_messages_and_logs_never_contain_secrets(env, caplog):
    c = env[0]
    with caplog.at_level(logging.DEBUG):
        r = c.put("/admin/config", json={"ntfy": {"topic": "bad topic with " + TOPIC}})
        c.get("/admin/pairing")
        c.post("/admin/ntfy/topic")
    assert TOPIC not in r.text and "bad topic" not in r.text
    assert TOPIC not in caplog.text and API_TOKEN not in caplog.text


def test_api_host_bind_tested_on_change_only(env, monkeypatch):
    c, path, *_ = env
    monkeypatch.setattr(cfgmod, "bind_ok", lambda h: False)
    r = c.put("/admin/config", json={"server": {"api_host": "100.64.0.9"}})
    assert r.status_code == 400 and r.json()["field"] == "server.api_host"
    # unchanged host: no bind test at all
    assert c.put("/admin/config", json={"server": {"api_host": "127.0.0.1"}}).status_code == 200
    monkeypatch.setattr(cfgmod, "bind_ok", lambda h: True)
    r = c.put("/admin/config", json={"server": {"api_host": "100.64.0.9"}})
    assert r.status_code == 200 and "server.api_host" in r.json()["restart_required"]


def test_bind_ok_real_sockets():
    assert cfgmod.bind_ok("127.0.0.1") is True
    assert cfgmod.bind_ok("203.0.113.77") is False
    assert cfgmod.bind_ok("not a host") is False


def test_save_failure_is_500_and_state_unchanged(env, monkeypatch):
    c, _, mon, _, _ = env

    def boom(self, path=None):
        raise OSError("disk full: " + TOPIC)
    monkeypatch.setattr(Config, "save", boom)
    r = c.put("/admin/config", json={"depth": {"delta_mm": 200}})
    assert r.status_code == 500 and TOPIC not in r.text and mon.applied == []
    assert c.get("/admin/config").json()["config"]["depth"]["delta_mm"] == 300


def test_arm_relearn_status_events(env):
    c, _, mon, store, _ = env
    assert c.post("/admin/arm", json={"armed": False}).json()["armed"] is False
    assert mon.armed is False
    assert c.post("/admin/arm", json={"armed": "maybe"}).status_code == 422
    assert c.post("/admin/relearn").json() == {"ok": True} and mon.relearned == 1
    s = c.get("/admin/status").json()
    assert s["api"] == "up" and s["api_addr"] == "127.0.0.1:8790"
    store.add("person", "depth", {"distance_mm": 2000})
    assert c.get("/admin/events").json()[0]["kind"] == "person"
    assert c.get("/admin/events?limit=0").status_code == 422


def test_new_topic_generated_masked_and_saved(env):
    c, path, mon, _, _ = env
    r = c.post("/admin/ntfy/topic")
    assert r.json() == {"topic": "********"}
    new = json.loads(path.read_text(encoding="utf-8"))["ntfy"]["topic"]
    assert len(new) >= 16 and new != TOPIC and new not in r.text
    assert mon.applied[-1].ntfy.topic == new
    assert c.get("/admin/pairing").json()["ntfy_topic"] == new


def test_live_stream_cap_and_headers(env, monkeypatch):
    c, *_ = env
    from homewatch import server

    async def one(monitor, fps, disc):
        yield b"--hwframe\r\n\r\n"
    monkeypatch.setattr(server, "mjpeg_frames", one)
    r = c.get("/admin/live.mjpg", headers=SAME)
    assert r.headers["content-type"].startswith("multipart/x-mixed-replace")
    assert r.headers["cache-control"] == "no-store"
    assert c.app.state.streams.count == 0  # slot freed after the stream ended


def test_live_stream_429_when_full(env):
    c, _, _, _, app = env
    app.state.streams.count = 2
    assert c.get("/admin/live.mjpg", headers=SAME).status_code == 429


# ---- fix round 1: security ----

SAME = {"Sec-Fetch-Site": "same-origin"}


def test_s2_ntfy_host_change_clears_topic(env):
    c, path, mon, _, _ = env
    r = c.put("/admin/config", json={"ntfy": {"url": "https://other.example"}})
    assert r.status_code == 200 and r.json()["topic_cleared"] is True
    assert json.loads(path.read_text(encoding="utf-8"))["ntfy"]["topic"] == ""
    assert mon.applied[-1].ntfy.topic == ""
    assert c.get("/admin/config").json()["config"]["ntfy"]["topic"] == ""


def test_s2_same_host_keeps_topic(env):
    c, path, *_ = env
    r = c.put("/admin/config", json={"ntfy": {"url": "https://NTFY.sh/"}})
    assert r.status_code == 200 and r.json()["topic_cleared"] is False
    assert json.loads(path.read_text(encoding="utf-8"))["ntfy"]["topic"] == TOPIC


@pytest.mark.parametrize("url", ["https://10.0.0.5", "https://192.168.1.1:8443/x",
                                 "https://169.254.169.254", "https://127.0.0.1",
                                 "https://[::1]", "https://[fe80::1]", "https://172.16.0.1"])
def test_s2_private_ip_literal_ntfy_url_rejected(env, url):
    c, path, mon, _, _ = env
    r = c.put("/admin/config", json={"ntfy": {"url": url}})
    assert r.status_code == 400 and r.json()["field"] == "ntfy.url"
    assert not path.exists() and mon.applied == []


def test_s2_public_ip_and_loopback_http_still_allowed():
    assert cfgmod._ntfy_url_ok("https://8.8.8.8") and cfgmod._ntfy_url_ok("http://127.0.0.1:2586")


def _abort_before_start(app, path, headers):
    """Raw ASGI call whose client is already gone: the body generator never starts."""
    scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"}, "http_version": "1.1",
             "method": "GET", "path": path, "raw_path": path.encode(), "query_string": b"",
             "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
             "client": ("127.0.0.1", 1), "server": ("localhost", 8791), "scheme": "http"}

    async def receive():
        return {"type": "http.disconnect"}

    async def send(message):
        raise OSError("client gone")
    try:
        asyncio.run(app(scope, receive, send))
    except Exception:
        pass  # only the slot accounting matters here


def test_s3_admin_stream_aborted_before_start_frees_slot(env):
    _, _, _, _, app = env
    for _ in range(5):
        _abort_before_start(app, "/admin/live.mjpg", {"host": "localhost:8791", "origin": BASE,
                                                      "sec-fetch-site": "same-origin"})
    assert app.state.streams.count == 0


def test_s4_ports_bind_tested_on_change_only(env, monkeypatch):
    c, path, *_ = env
    monkeypatch.setattr(cfgmod, "port_ok", lambda h, p: False)
    for key in ("admin_port", "api_port"):
        r = c.put("/admin/config", json={"server": {key: 9123}})
        assert r.status_code == 400 and r.json()["field"] == f"server.{key}"
    assert not path.exists()
    # unchanged ports: no bind test (the running servers hold them)
    assert c.put("/admin/config", json={"server": {"api_port": 8790, "admin_port": 8791}}).status_code == 200
    monkeypatch.setattr(cfgmod, "port_ok", lambda h, p: True)
    assert c.put("/admin/config", json={"server": {"api_port": 9123}}).status_code == 200


def test_s4_port_ok_real_sockets():
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        busy = s.getsockname()[1]
        assert cfgmod.port_ok("127.0.0.1", busy) is False
    assert cfgmod.port_ok("127.0.0.1", busy) is True


def test_s5_live_needs_same_origin_or_none_fetch_site(env, monkeypatch):
    c, *_ = env
    from homewatch import server

    async def one(monitor, fps, disc):
        yield b"--hwframe\r\n\r\n"
    monkeypatch.setattr(server, "mjpeg_frames", one)
    assert c.get("/admin/live.mjpg").status_code == 403  # header absent
    assert c.get("/admin/live.mjpg", headers={"Sec-Fetch-Site": "same-site"}).status_code == 403
    assert c.get("/admin/live.mjpg", headers={"Sec-Fetch-Site": "same-origin"}).status_code == 200
    assert c.get("/admin/live.mjpg", headers={"Sec-Fetch-Site": "none"}).status_code == 200
    assert c.app.state.streams.count == 0


def test_s6_unhandled_exception_is_500_json_with_security_headers(env):
    _, _, mon, _, app = env
    mon.status = lambda: 1 / 0
    r = TestClient(app, base_url=BASE, raise_server_exceptions=False).get(
        "/admin/status", headers={"Origin": BASE})
    assert r.status_code == 500 and r.json() == {"detail": "internal error"}
    assert "default-src 'self'" in r.headers["content-security-policy"]
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["cache-control"] == "no-store"


def test_s7_non_ascii_digit_content_length_is_413_not_500(env):
    c = env[0]
    for bad in (b"\xb2", b"\xb9", "٣".encode("utf-8")):
        r = c.put("/admin/config", content=b"{}", headers={"Content-Length": bad})
        assert r.status_code == 413


def test_s9_apply_failure_rolls_back_file_and_state(env):
    c, path, mon, _, _ = env
    assert c.put("/admin/config", json={"depth": {"delta_mm": 250}}).status_code == 200
    before = path.read_bytes()

    def boom(cfg):
        raise RuntimeError("apply broke " + TOPIC)
    mon.apply = boom
    r = c.put("/admin/config", json={"depth": {"delta_mm": 111}})
    assert r.status_code == 500 and "apply" in r.json()["detail"] and TOPIC not in r.text
    assert path.read_bytes() == before
    assert c.get("/admin/config").json()["config"]["depth"]["delta_mm"] == 250
    r = c.post("/admin/ntfy/topic")
    assert r.status_code == 500 and path.read_bytes() == before


def test_s9_apply_failure_on_first_save_removes_new_file(env):
    c, path, mon, _, _ = env
    mon.apply = lambda cfg: 1 / 0
    assert c.put("/admin/config", json={"depth": {"delta_mm": 111}}).status_code == 500
    assert not path.exists()


def test_s9_monitor_apply_is_all_or_nothing(tmp_path, monkeypatch):
    from homewatch import monitor as monmod
    mon = Monitor(Config(), EventStore(tmp_path))
    old_cfg, old_depth = mon.cfg, mon._depth.cfg
    new = Config()
    new.depth.delta_mm = 99

    def boom(*a):
        raise RuntimeError("notifier")
    monkeypatch.setattr(monmod, "Notifier", boom)
    with pytest.raises(RuntimeError):
        mon.apply(new)
    assert mon.cfg is old_cfg and mon._depth.cfg is old_depth
    mon.store.close()


def test_s11_relearn_rate_limited_30s(env, monkeypatch):
    c, _, mon, _, _ = env
    from homewatch import admin
    now = [1000.0]
    monkeypatch.setattr(admin, "_clock", lambda: now[0])
    assert c.post("/admin/relearn").status_code == 200
    now[0] += 29
    r = c.post("/admin/relearn")
    assert r.status_code == 429 and mon.relearned == 1 and int(r.headers["retry-after"]) >= 1
    now[0] += 2
    assert c.post("/admin/relearn").status_code == 200 and mon.relearned == 2


# ---- apply semantics on the real Monitor: background must survive a save ----

def test_threshold_change_keeps_background_and_never_resets(tmp_path):
    cfg = Config()
    mon = Monitor(cfg, EventStore(tmp_path))
    bg = np.full((48, 64), 2000, np.float32)
    mon._depth._bg, mon._depth._ready = bg, True
    called = []
    mon._depth.reset = lambda: called.append("depth")
    mon._rgb.reset = lambda: called.append("rgb")
    app = make_admin_app(8791, tmp_path / "config.json", mon, mon.store, API_TOKEN, cfg)
    c = TestClient(app, base_url=BASE)
    c.headers.update({"Origin": BASE, "X-Admin-Token": app.state.csrf})
    r = c.put("/admin/config", json={"depth": {"delta_mm": 111, "roi": [0.2, 0.2, 0.8, 0.8]},
                                     "ntfy": {"url": "https://example.org", "topic": TOPIC}})
    assert r.status_code == 200
    assert mon._depth._bg is bg and mon._depth._ready and called == []
    assert mon._depth.cfg.delta_mm == mon.cfg.depth.delta_mm == 111
    assert mon._depth.cfg.roi == (0.2, 0.2, 0.8, 0.8)
    assert mon._depth.cfg.warmup_frames == mon._rgb.cfg.warmup_frames == 6
    assert mon._notifier._url == "https://example.org" and mon._notifier._topic == TOPIC
    mon.store.close()


def test_admin_without_monitor_has_only_boundary_routes():
    c = TestClient(make_admin_app(8791), base_url=BASE)
    assert c.get("/admin/health").status_code == 200
    assert c.get("/admin/config").status_code == 404
