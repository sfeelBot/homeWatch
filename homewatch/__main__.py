"""python -m homewatch: monitor thread + API (server.api_host, default 127.0.0.1) and admin (127.0.0.1) servers."""
import argparse
import asyncio
import contextlib
import logging
import os
import re
import secrets
import signal
import socket
import sys
from collections.abc import Callable
from logging.handlers import RotatingFileHandler
from pathlib import Path

import uvicorn

from .config import load
from .events import EventStore
from .monitor import Monitor, open_audio
from .notify import Notifier
from .server import Hub, make_admin_app, make_api_app
from .sources import open_camera

log = logging.getLogger("homewatch")
API_RETRY_INITIAL = 2
API_RETRY_MAX = 30


class _LogFormatter(logging.Formatter):
    def __init__(self):
        super().__init__("%(asctime)s %(levelname)s %(name)s: %(message)s")
        self.token = ""
        self.initial_topic = ""
        self.current_topic: Callable[[], str] | None = None

    def format(self, record):
        message = super().format(record)
        topic = self.current_topic() if self.current_topic is not None else ""
        for secret in sorted((self.token, self.initial_topic, topic), key=len, reverse=True):
            if secret:
                message = message.replace(secret, "[redacted]")
        return re.sub(r"https?://[^\s<>\"']+", "[url]", message, flags=re.IGNORECASE)


@contextlib.contextmanager
def _logging(path):
    if path is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(path, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8")
    else:
        handler = logging.StreamHandler(sys.stderr) if sys.stderr is not None else logging.NullHandler()
    formatter = _LogFormatter()
    handler.setFormatter(formatter)
    root = logging.getLogger()
    old_level, old_raise = root.level, logging.raiseExceptions
    logging.raiseExceptions = False  # Handler failures can dump the original record to stderr.
    root.setLevel(logging.INFO)
    root.addHandler(handler)
    try:
        yield formatter
    finally:
        root.removeHandler(handler)
        root.setLevel(old_level)
        logging.raiseExceptions = old_raise
        handler.close()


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
    if sys.stdout is not None:
        print(f"homeWatch access token (shown once, enter it in the phone app):\n{token}", flush=True)
    return token


def _listener(host, port):
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if sys.platform == "win32":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        sock.listen()
    except OSError:
        sock.close()
        raise
    return sock


class _Server(uvicorn.Server):
    def __init__(self, config, listener=None, on_status=None):
        super().__init__(config)
        self.listener = listener
        self.on_status = on_status
        self._stop = asyncio.Event()

    def request_stop(self):
        self.should_exit = True
        self._stop.set()

    def capture_signals(self):  # main() owns SIGINT/SIGTERM for both servers
        return contextlib.nullcontext()

    async def startup(self, sockets=None):
        await super().startup(sockets)
        if self.started and self.on_status is not None:
            self.on_status("up")
            log.info("phone API listening on port %s", self.config.port)

    async def serve(self):
        if self.on_status is None:
            await super().serve(sockets=[self.listener])
            return

        self.on_status("down")
        delay = API_RETRY_INITIAL
        next_warning = float("-inf")
        loop = asyncio.get_running_loop()
        while not self.should_exit:
            try:
                sock = _listener(self.config.host, self.config.port)
            except OSError as exc:
                if loop.time() >= next_warning:
                    log.warning("phone API failed to bind on port %s (error %s); retrying",
                                self.config.port, exc.errno)
                    next_warning = loop.time() + 60
                try:
                    await asyncio.wait_for(self._stop.wait(), delay)
                except TimeoutError:
                    delay = min(delay * 2, API_RETRY_MAX)
                continue

            with sock:
                try:
                    await super().serve(sockets=[sock])
                finally:
                    self.on_status("down")
            return


def _server(app, host, port, *, listener=None, on_status=None):
    # Access logs must stay off because /api/ws accepts the token in its query string.
    config = uvicorn.Config(app, host=host, port=port, log_level="warning", log_config=None,
                            access_log=False, server_header=False, workers=1)
    return _Server(config, listener, on_status)


async def serve(servers):
    loop = asyncio.get_running_loop()
    previous = {}

    def stop_servers():
        for server in servers:
            server.request_stop()

    def on_signal(*_):
        loop.call_soon_threadsafe(stop_servers)

    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):  # SIGBREAK: Windows only
        if hasattr(signal, name):
            signum = getattr(signal, name)
            previous[signum] = signal.signal(signum, on_signal)
    try:
        await asyncio.gather(*(s.serve() for s in servers))
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="homewatch")
    ap.add_argument("--data-dir", default=Path("data"), type=Path)
    ap.add_argument("--log-file", type=Path, help="write rotating logs to this file")
    args = ap.parse_args(argv)
    with _logging(args.log_file) as formatter:
        try:
            _run(args.data_dir, formatter)
        except Exception:
            log.exception("homeWatch failed")
            raise


def _run(data_dir, formatter):
    cfg = load(data_dir / "config.json")
    formatter.initial_topic = cfg.ntfy.topic
    with _listener("127.0.0.1", cfg.server.admin_port) as admin_listener:
        _run_monitor(data_dir, cfg, admin_listener, formatter)


def _run_monitor(data_dir, cfg, admin_listener, formatter):
    token = formatter.token = ensure_token(data_dir)
    store, hub = EventStore(data_dir), Hub()
    monitor = cam = mic = None
    try:
        voice, mic = open_audio(cfg.audio)
        cam = open_camera(cfg.camera)
        if cam is None:
            log.info("no camera, running without video")
        notifier = Notifier(cfg.ntfy.url, cfg.ntfy.topic)
        monitor = Monitor(cfg, store, cam, voice, mic, notifier=notifier, on_event=hub.publish)
        monitor.api = "down"
        monitor.start()
        formatter.current_topic = lambda: monitor.cfg.ntfy.topic

        servers = [
            _server(make_api_app(token, monitor, store, hub, cfg.server.live_fps),
                    cfg.server.api_host, cfg.server.api_port,
                    on_status=lambda state: setattr(monitor, "api", state)),
            _server(make_admin_app(cfg.server.admin_port, data_dir / "config.json", monitor,
                                   store, token, cfg), "127.0.0.1", cfg.server.admin_port,
                    listener=admin_listener),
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
    try:
        main()
    except Exception:  # noqa: BLE001 - main already logged the redacted exception.
        raise SystemExit(1) from None
