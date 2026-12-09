import pytest

from homewatch.__main__ import ensure_token


def test_token_created_once_and_printed_once(tmp_path, capsys):
    t = ensure_token(tmp_path / "d")
    assert len(t) >= 43 and t in capsys.readouterr().out
    assert ensure_token(tmp_path / "d") == t
    assert t not in capsys.readouterr().out


def test_websocket_library_installed():
    # uvicorn silently cannot serve /api/ws (the phone's live channel) without one of these;
    # TestClient does not go through uvicorn, so only this check catches a missing dependency.
    import importlib.util
    assert any(importlib.util.find_spec(m) for m in ("websockets", "wsproto"))


def test_main_wires_up_without_hardware(tmp_path, monkeypatch, capsys):
    from homewatch import __main__ as m
    seen = {}

    async def fake_serve(servers):
        seen["hosts"] = [s.config.host for s in servers]
        seen["ports"] = [s.config.port for s in servers]
        seen["access_log"] = [s.config.access_log for s in servers]

    monkeypatch.setattr(m, "serve", fake_serve)
    monkeypatch.setattr(m, "open_camera", lambda c: None)
    monkeypatch.setattr(m, "open_audio", lambda c: (None, None))
    m.main(["--data-dir", str(tmp_path)])
    assert seen == {"hosts": ["127.0.0.1", "127.0.0.1"], "ports": [8790, 8791],
                    "access_log": [False, False]}
    assert (tmp_path / "token").exists() and (tmp_path / "events.db").exists()


def test_serve_stops_both_servers_on_sigint(monkeypatch):
    import asyncio
    import signal
    from homewatch import __main__ as m

    class S:
        should_exit = False

        async def serve(self):
            signal.raise_signal(signal.SIGINT)
            while not self.should_exit:
                await asyncio.sleep(0.01)

    a, b = S(), S()
    old = signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM)
    try:
        asyncio.run(asyncio.wait_for(m.serve([a, b]), 5))
    finally:
        signal.signal(signal.SIGINT, old[0])
        signal.signal(signal.SIGTERM, old[1])
    assert a.should_exit and b.should_exit


def test_short_existing_token_is_rejected(tmp_path):
    data = tmp_path / "d"
    data.mkdir()
    (data / "token").write_text("short")
    with pytest.raises(ValueError, match="at least 32"):
        ensure_token(data)


def test_api_bind_failure_is_contained_but_admin_failure_is_not(monkeypatch):
    import asyncio
    import uvicorn
    from homewatch.__main__ import _server

    async def die(self, sockets=None):
        raise SystemExit(1)
    monkeypatch.setattr(uvicorn.Server, "serve", die)
    down = []
    asyncio.run(_server(object(), "127.0.0.1", 8790, on_fail=lambda: down.append(1)).serve())
    assert down == [1]
    with pytest.raises(SystemExit):
        asyncio.run(_server(object(), "127.0.0.1", 8791).serve())


def test_main_marks_api_down_and_wires_admin(tmp_path, monkeypatch):
    import asyncio
    from homewatch import __main__ as m
    seen = {}

    async def fake_serve(servers):
        seen["admin_paths"] = {r.path for r in servers[1].config.app.routes}
        servers[0].on_fail()  # API failed to bind
        seen["api"] = servers[1].config.app.state.csrf and m_monitor[0].api

    m_monitor = []
    real = m.Monitor

    def spy(*a, **k):
        mon = real(*a, **k)
        m_monitor.append(mon)
        return mon
    monkeypatch.setattr(m, "Monitor", spy)
    monkeypatch.setattr(m, "serve", fake_serve)
    monkeypatch.setattr(m, "open_camera", lambda c: None)
    monkeypatch.setattr(m, "open_audio", lambda c: (None, None))
    m.main(["--data-dir", str(tmp_path)])
    assert seen["api"] == "down" and "/admin/config" in seen["admin_paths"]


def test_server_disables_identifying_header():
    from homewatch.__main__ import _server
    assert _server(object(), "127.0.0.1", 8790).config.server_header is False


def test_startup_failure_closes_open_resources(tmp_path, monkeypatch):
    from homewatch import __main__ as m
    closed = []

    class Store:
        def __init__(self, path): pass
        def close(self): closed.append("store")

    class Monitor:
        def __init__(self, *a, **k): pass
        def start(self): raise RuntimeError("start failed")
        def close(self): closed.append("monitor")

    monkeypatch.setattr(m, "EventStore", Store)
    monkeypatch.setattr(m, "Monitor", Monitor)
    monkeypatch.setattr(m, "open_camera", lambda c: None)
    monkeypatch.setattr(m, "open_audio", lambda c: (None, None))
    with pytest.raises(RuntimeError, match="start failed"):
        m.main(["--data-dir", str(tmp_path)])
    assert closed == ["monitor", "store"]


def test_monitor_construction_failure_closes_open_hardware(tmp_path, monkeypatch):
    from homewatch import __main__ as m
    closed = []

    class Store:
        def __init__(self, path): pass
        def close(self): closed.append("store")

    class Camera:
        def close(self): closed.append("camera")

    class Mic:
        def stop(self): closed.append("mic stopped")
        def close(self): closed.append("mic closed")

    monkeypatch.setattr(m, "EventStore", Store)
    monkeypatch.setattr(m, "open_camera", lambda cfg: Camera())
    monkeypatch.setattr(m, "open_audio", lambda cfg: (object(), Mic()))
    monkeypatch.setattr(
        m, "Monitor", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("construct failed"))
    )

    with pytest.raises(RuntimeError, match="construct failed"):
        m.main(["--data-dir", str(tmp_path)])

    assert closed == ["camera", "mic stopped", "mic closed", "store"]
