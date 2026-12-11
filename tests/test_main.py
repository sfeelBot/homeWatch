import asyncio
import logging
import signal
import socket
import sys
from contextlib import nullcontext
from logging.handlers import RotatingFileHandler

import pytest

from homewatch import __main__ as cli
from homewatch.__main__ import ensure_token


@pytest.fixture
def no_admin_socket(monkeypatch):
    """Startup wiring tests supply a fake server or fail before serving."""
    monkeypatch.setattr(cli, "_listener", lambda *_: nullcontext())


def test_token_created_once_and_printed_once(tmp_path, capsys):
    t = ensure_token(tmp_path / "d")
    assert len(t) >= 43 and t in capsys.readouterr().out
    assert ensure_token(tmp_path / "d") == t
    assert t not in capsys.readouterr().out


def test_first_run_token_with_no_console(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(cli, "print", None, raising=False)
    assert ensure_token(tmp_path) == (tmp_path / "token").read_text()


def test_file_log_rotates_and_redacts_messages_and_tracebacks(tmp_path, monkeypatch, no_admin_socket):
    from homewatch.config import Config

    cfg = Config()
    cfg.ntfy.topic = "fixture-topic-initial"
    cfg.save(tmp_path / "config.json")
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    monkeypatch.setattr(cli, "open_camera", lambda c: None)
    monkeypatch.setattr(cli, "open_audio", lambda c: (None, None))
    monitors = []
    make_monitor = cli.Monitor

    def capture_monitor(*args, **kwargs):
        monitor = make_monitor(*args, **kwargs)
        monitors.append(monitor)
        return monitor

    monkeypatch.setattr(cli, "Monitor", capture_monitor)
    def small_log(path, **kwargs):
        kwargs["maxBytes"] = 600
        return RotatingFileHandler(path, **kwargs)

    monkeypatch.setattr(cli, "RotatingFileHandler", small_log, raising=False)

    async def fake_serve(servers):
        token = (tmp_path / "token").read_text()
        logger = logging.getLogger("uvicorn.error")
        for _ in range(10):
            logger.warning("retry %s https://example.invalid/%s", token, cfg.ntfy.topic)
        changed = Config()
        changed.ntfy.topic = "fixture-topic-rotated"
        monitors[0].apply(changed)
        try:
            raise RuntimeError(f"{token} {cfg.ntfy.topic} {changed.ntfy.topic}")
        except RuntimeError:
            logger.exception("test exception")

    monkeypatch.setattr(cli, "serve", fake_serve)
    path = tmp_path / "logs" / "homewatch.log"
    cli.main(["--data-dir", str(tmp_path), "--log-file", str(path)])
    assert path.with_suffix(".log.1").is_file()
    content = "".join(p.read_text(encoding="utf-8") for p in path.parent.glob("homewatch.log*"))
    assert "test exception" in content and "stopped" in content
    assert (tmp_path / "token").read_text() not in content
    assert cfg.ntfy.topic not in content and "fixture-topic-rotated" not in content
    assert "https://example.invalid/" not in content


def test_websocket_library_installed():
    # uvicorn silently cannot serve /api/ws (the phone's live channel) without one of these;
    # TestClient does not go through uvicorn, so only this check catches a missing dependency.
    import importlib.util
    assert any(importlib.util.find_spec(m) for m in ("websockets", "wsproto"))


def test_main_wires_up_without_hardware(tmp_path, monkeypatch, capsys, no_admin_socket):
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
    class S:
        should_exit = False

        async def serve(self):
            signal.raise_signal(signal.SIGINT)
            while not self.should_exit:
                await asyncio.sleep(0.01)

        def request_stop(self):
            self.should_exit = True

    a, b = S(), S()
    old = signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM)
    try:
        asyncio.run(asyncio.wait_for(cli.serve([a, b]), 5))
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


def test_api_retries_occupied_port_and_serves_after_release(monkeypatch, caplog):
    from fastapi import FastAPI

    monkeypatch.setattr(cli, "API_RETRY_INITIAL", 0.01, raising=False)
    monkeypatch.setattr(cli, "API_RETRY_MAX", 0.02, raising=False)

    async def assert_responds(host, port):
        reader, writer = await asyncio.open_connection(host, port)
        try:
            writer.write(b"GET /openapi.json HTTP/1.0\r\n\r\n")
            assert (await reader.readline()).startswith(b"HTTP/1.1 200")
        finally:
            writer.close()
            await writer.wait_closed()

    async def check():
        states = []
        with socket.socket() as occupied, cli._listener("127.0.0.1", 0) as admin_listener:
            occupied.bind(("127.0.0.1", 0))
            occupied.listen()
            host, port = occupied.getsockname()
            server = cli._server(FastAPI(), host, port, on_status=states.append)
            admin_host, admin_port = admin_listener.getsockname()
            admin = cli._server(FastAPI(), admin_host, admin_port, listener=admin_listener)
            task = asyncio.gather(server.serve(), admin.serve())
            try:
                await assert_responds(admin_host, admin_port)
                await asyncio.sleep(0.08)
                assert states == ["down"]
                assert caplog.text.count("failed to bind") == 1
                occupied.close()
                while "up" not in states:
                    await asyncio.sleep(0.01)
                await assert_responds(host, port)
            finally:
                server.request_stop()
                admin.request_stop()
                await task
            assert states == ["down", "up", "down"]

    asyncio.run(asyncio.wait_for(check(), 5))


def test_api_stops_during_long_retry_wait(monkeypatch):
    attempted = asyncio.Event()

    def unavailable(*args):
        attempted.set()
        raise OSError("synthetic unavailable address")

    monkeypatch.setattr(cli, "_listener", unavailable, raising=False)

    async def check():
        server = cli._server(object(), "100.64.0.1", 8790, on_status=lambda _: None)
        task = asyncio.create_task(server.serve())
        try:
            await asyncio.wait_for(attempted.wait(), 1)
        finally:
            server.request_stop()
            await asyncio.wait_for(task, 1)

    asyncio.run(check())


def test_main_starts_with_api_down_and_wires_admin(tmp_path, monkeypatch, no_admin_socket):
    from homewatch import __main__ as m
    seen = {}

    async def fake_serve(servers):
        seen["admin_paths"] = {r.path for r in servers[1].config.app.routes}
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


def test_occupied_admin_port_fails_before_opening_hardware(tmp_path, monkeypatch):
    from homewatch.config import Config

    with socket.socket() as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen()
        cfg = Config()
        cfg.server.admin_port = occupied.getsockname()[1]
        cfg.save(tmp_path / "config.json")
        monkeypatch.setattr(cli, "open_camera", lambda _: pytest.fail("camera opened"))
        monkeypatch.setattr(cli, "open_audio", lambda _: pytest.fail("audio opened"))
        with pytest.raises(OSError):
            cli.main(["--data-dir", str(tmp_path)])


def test_server_disables_identifying_header():
    from homewatch.__main__ import _server
    assert _server(object(), "127.0.0.1", 8790).config.server_header is False


def test_startup_failure_closes_open_resources(tmp_path, monkeypatch, no_admin_socket):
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


def test_monitor_construction_failure_closes_open_hardware(tmp_path, monkeypatch, no_admin_socket):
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
