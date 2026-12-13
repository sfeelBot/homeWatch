"""Admin routes (settings page backend). Mounted by server.make_admin_app, which owns the
Host/Origin/Sec-Fetch/CSRF/header middleware, so every route here is already behind it."""
import copy
import json
import logging
import secrets
import math
import threading
import time
from contextlib import nullcontext
from dataclasses import asdict, replace
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from starlette.concurrency import run_in_threadpool

from . import config as cfgmod
from .camera import selector
from .monitor import CameraBusy
from .server import ArmBody, ConnectionLimit, SlotResponse

log = logging.getLogger(__name__)
STATIC = Path(__file__).resolve().parent / "admin_static"
ASSETS = {"app.css": "text/css", "app.js": "text/javascript"}  # allowlist: no path ever reaches disk
MASK = "********"
MAX_BODY = 16 * 1024
RELEARN_GAP_S = 30
_clock = time.monotonic  # patched in tests


class ApplyError(Exception):
    """The monitor refused a saved config; the file was rolled back."""


class AdminState:
    """Saved config (disk), running config (what the process started with), apply logic."""

    def __init__(self, config_path, running: cfgmod.Config, monitor, store, token):
        self.path, self.monitor, self.store, self.token = Path(config_path), monitor, store, token
        self.running = copy.deepcopy(running)
        self.saved = copy.deepcopy(running)
        self.lock = threading.Lock()
        self.last_relearn = None

    def _commit(self, new: cfgmod.Config) -> None:
        """Save, apply to the monitor, and only then adopt `new`. A failed apply restores the
        file exactly as it was. Caller holds self.lock."""
        prev = self.path.read_bytes() if self.path.exists() else None
        new.save(self.path)
        try:
            self.monitor.apply(new)
        except Exception as e:
            log.error("config apply failed (%s), rolling back", type(e).__name__)  # text may hold secrets
            try:
                if prev is None:
                    self.path.unlink(missing_ok=True)
                else:
                    tmp = self.path.with_name(self.path.name + ".tmp")
                    tmp.write_bytes(prev)
                    tmp.replace(self.path)
            except OSError:
                log.exception("config rollback failed")
            raise ApplyError("could not apply config; previous settings restored") from None
        self.saved = new

    def save_camera(self, config):
        """Commit only the selector. Caller holds the admin lock."""
        def merge(settings):
            return replace(settings, camera=replace(
                settings.camera, mode=config.mode, webcam_index=config.webcam_index))

        saved = merge(self.saved)
        running = merge(self.running)
        saved.save(self.path)
        self.saved, self.running = saved, running

    def restart_required(self) -> list[str]:
        return [n for n in cfgmod.diff(self.running, self.saved)
                if n.startswith(cfgmod.RESTART_PREFIXES)]

    def public_config(self) -> dict:
        d = asdict(self.saved)
        d["ntfy"]["topic"] = MASK if self.saved.ntfy.topic else ""
        return d

    def update(self, data) -> dict:
        """Validate, bind-test, save, then hot-swap. ValueError carries the field path."""
        if isinstance(data, dict) and isinstance(data.get("ntfy"), dict) \
                and data["ntfy"].get("topic") == MASK:
            data = {**data, "ntfy": {k: v for k, v in data["ntfy"].items() if k != "topic"}}
        with self.lock:
            old = self.saved
            new = cfgmod.from_dict(old, data)
            reservation = (self.monitor.reserve_admin_selector()
                           if selector(old.camera) != selector(new.camera) else nullcontext())
            with reservation:
                sv, osv = new.server, old.server
                if sv.api_host != osv.api_host and not cfgmod.bind_ok(sv.api_host):
                    raise ValueError("invalid config value: server.api_host (address not on this machine)")
                for key, host in (("api_port", sv.api_host), ("admin_port", "127.0.0.1")):
                    if getattr(sv, key) != getattr(osv, key) and not cfgmod.port_ok(host, getattr(sv, key)):
                        raise ValueError(f"invalid config value: server.{key} (port in use)")
                # A changed push host may only receive a freshly supplied topic.
                cleared = bool(new.ntfy.topic) and new.ntfy.topic == old.ntfy.topic and \
                    urlsplit(new.ntfy.url).hostname != urlsplit(old.ntfy.url).hostname
                if cleared:
                    new.ntfy.topic = ""
                changed = cfgmod.diff(old, new)
                self._commit(new)
                return {"applied": [n for n in changed if not n.startswith(cfgmod.RESTART_PREFIXES)],
                        "restart_required": self.restart_required(), "topic_cleared": cleared}


def _index(csrf: str) -> str:
    return (STATIC / "index.html").read_text(encoding="utf-8").replace("{{ADMIN_TOKEN}}", csrf)


async def _read_limited(request: Request) -> bytes:
    declared = request.headers.get("content-length")
    if declared is not None and (not (declared.isascii() and declared.isdigit())
                                     or int(declared) > MAX_BODY):
        raise HTTPException(413, "body too large")
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY:
            raise HTTPException(413, "body too large")
    return body


def register(app: FastAPI, state: AdminState, csrf: str) -> None:
    streams = app.state.streams = ConnectionLimit(2)
    monitor, store = state.monitor, state.store

    @app.get("/", response_class=HTMLResponse)
    def index():
        return HTMLResponse(_index(csrf))

    @app.get("/static/{name}")
    def static(name: str):
        kind = ASSETS.get(name)
        if kind is None:
            raise HTTPException(404, "not found")
        return FileResponse(STATIC / name, media_type=kind)

    @app.get("/admin/config")
    def get_config():
        with state.lock:
            return {"config": state.public_config(), "restart_required": state.restart_required()}

    @app.put("/admin/config")
    async def put_config(request: Request):
        body = await _read_limited(request)
        try:
            data = json.loads(body)
            return await run_in_threadpool(state.update, data)
        except CameraBusy:
            return JSONResponse({"detail": "camera switch in progress"}, status_code=409)
        except (ValueError, RecursionError) as e:  # JSONDecodeError is a ValueError
            msg = str(e) if str(e).startswith(("invalid config", "unknown config")) \
                else "invalid JSON body"
            field = msg.split(": ", 1)[1].split(" ")[0] if ": " in msg else None
            return JSONResponse({"detail": msg, "field": field}, status_code=400)
        except ApplyError as e:
            return JSONResponse({"detail": str(e)}, status_code=500)
        except OSError:
            log.exception("config save failed")
            return JSONResponse({"detail": "could not write config"}, status_code=500)

    @app.get("/admin/status")
    def status():
        with state.lock:
            s = monitor.status()
            sv = state.running.server
            return {**s, "api_addr": f"{sv.api_host}:{sv.api_port}", "restart_required": state.restart_required()}

    @app.post("/admin/arm")
    def arm(body: ArmBody):
        monitor.armed = body.armed
        return monitor.status()

    @app.post("/admin/relearn")
    def relearn():
        now, last = _clock(), state.last_relearn
        if last is not None and now - last < RELEARN_GAP_S:
            wait = math.ceil(RELEARN_GAP_S - (now - last))
            return JSONResponse({"detail": "relearn requested too recently", "retry_after": wait},
                                status_code=429, headers={"Retry-After": str(wait)})
        state.last_relearn = now
        monitor.relearn()
        return {"ok": True}

    @app.get("/admin/events")
    def events(limit: int = Query(20, ge=1, le=100)):
        return store.list(limit)

    @app.get("/admin/pairing")
    def pairing(request: Request):
        # the one place secrets leave the process; also needs the CSRF header on a GET
        given = request.headers.get("x-admin-token", "")
        if not secrets.compare_digest(given.encode(), csrf.encode()):
            raise HTTPException(403, "forbidden")
        sv, nt = state.running.server, state.saved.ntfy
        return {"url": f"http://{sv.api_host}:{sv.api_port}", "token": state.token,
                "ntfy_url": nt.url, "ntfy_topic": nt.topic}

    @app.post("/admin/ntfy/topic")
    def new_topic():
        try:
            with state.lock:
                new = copy.deepcopy(state.saved)
                new.ntfy.topic = cfgmod.new_topic()
                state._commit(new)
        except ApplyError as e:
            return JSONResponse({"detail": str(e)}, status_code=500)
        except OSError:
            log.exception("config save failed")
            return JSONResponse({"detail": "could not write config"}, status_code=500)
        return {"topic": MASK}

    @app.get("/admin/live.mjpg")
    async def live(request: Request):
        # <img> loads send Sec-Fetch-Site: same-origin; reject when absent too (curl, old browsers)
        if request.headers.get("sec-fetch-site") not in ("same-origin", "none"):
            raise HTTPException(403, "forbidden")
        if not streams.acquire():
            raise HTTPException(429, "too many live streams")
        return SlotResponse(streams, monitor, state.running.server.live_fps, request.is_disconnected)
