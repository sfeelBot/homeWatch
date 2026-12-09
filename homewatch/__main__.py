"""python -m homewatch: monitor thread + API (server.api_host, default 127.0.0.1) and admin (127.0.0.1) servers."""
import argparse
import asyncio
import contextlib
import logging
import os
import secrets
import signal
from pathlib import Path

import uvicorn

from .config import load
from .events import EventStore
from .monitor import Monitor, open_audio
from .notify import Notifier
from .server import Hub, make_admin_app, make_api_app
from .sources import open_camera

log = logging.getLogger("homewatch")


def ensure_token(data_dir: Path) -> str:
    """Read data/token, creating it on first run (printed once, never logged)."""
    p = data_dir / "token"
    if p.exists():
        token = p.read_text(encoding="utf-8").strip()
        if len(token) < 32:
            raise ValueError(f"{p}: token must be at least 32 characters; delete it to regenerate")
        return token
    token = secrets.token_urlsafe(32)
    data_dir.mkdir(parents=True, exist_ok=True)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(token)
    print(f"homeWatch access token (shown once, enter it in the phone app):\n{token}", flush=True)
    return token


class _Server(uvicorn.Server):
    on_fail = None  # set for the API server: a bind failure must not kill monitor + admin

    def capture_signals(self):  # main() owns SIGINT/SIGTERM for both servers
        return contextlib.nullcontext()

    async def serve(self, sockets=None):
        try:
            await super().serve(sockets)
        except SystemExit:  # uvicorn calls sys.exit when it cannot bind
            if self.on_fail is None:
                raise
            log.error("server on port %s failed to start", self.config.port)
            self.on_fail()


def _server(app, host, port, on_fail=None):
    # access_log off: the WebSocket token travels in the query string
    server = _Server(uvicorn.Config(app, host=host, port=port, log_level="warning",
                                    access_log=False, server_header=False))
    server.on_fail = on_fail
    return server


async def serve(servers):
    stop = lambda *_: [setattr(s, "should_exit", True) for s in servers]  # noqa: E731
    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):  # SIGBREAK: Windows only
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), stop)
    await asyncio.gather(*(s.serve() for s in servers))


def main(argv=None):
    ap = argparse.ArgumentParser(prog="homewatch")
    ap.add_argument("--data-dir", default="data")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    data_dir = Path(args.data_dir)
    cfg = load(data_dir / "config.json")
    token = ensure_token(data_dir)
    store, hub = EventStore(data_dir), Hub()
    monitor = cam = mic = None
    try:
        voice, mic = open_audio(cfg.audio)
        cam = open_camera(cfg.camera)
        if cam is None:
            log.info("no camera, running without video")
        notifier = Notifier(cfg.ntfy.url, cfg.ntfy.topic)
        monitor = Monitor(cfg, store, cam, voice, mic, notifier=notifier, on_event=hub.publish)
        monitor.start()
        def api_down():
            monitor.api = "down"

        servers = [
            _server(make_api_app(token, monitor, store, hub, cfg.server.live_fps),
                    cfg.server.api_host, cfg.server.api_port, on_fail=api_down),
            _server(make_admin_app(cfg.server.admin_port, data_dir / "config.json", monitor,
                                   store, token, cfg), "127.0.0.1", cfg.server.admin_port),
        ]
        asyncio.run(serve(servers))
    finally:
        if monitor is not None:
            monitor.close()
        else:
            if cam is not None:
                try:
                    cam.close()
                except Exception:
                    log.exception("camera close failed")
            if mic is not None:
                try:
                    mic.stop()
                    mic.close()
                except Exception:
                    log.exception("mic close failed")
        store.close()
        log.info("stopped")


if __name__ == "__main__":
    main()
