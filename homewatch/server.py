"""API app (token-protected, for the phone) and admin app (localhost-only boundary stub)."""
import asyncio
import json
import logging
import re
import secrets
import threading
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Path, Query, Request, WebSocket
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

from .monitor import ArmConflict

_bearer = HTTPBearer(auto_error=False)
BOUNDARY = "hwframe"
CAMERA_CHOICE = re.compile(r"(?:auto|realsense|webcam:(?:[0-9]|[1-5][0-9]|6[0-4]))")
CAMERA_REQUEST_ID = re.compile(r"[A-Za-z0-9_-]{8,64}")
log = logging.getLogger(__name__)


class InvalidCameraRequest(Exception):
    pass


async def camera_request(request):
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 1024:
            raise InvalidCameraRequest
        body.extend(chunk)
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        raise InvalidCameraRequest from None
    if not isinstance(data, dict) or data.keys() != {"choice", "request_id"}:
        raise InvalidCameraRequest
    choice, request_id = data["choice"], data["request_id"]
    if (not isinstance(choice, str) or not CAMERA_CHOICE.fullmatch(choice)
            or not isinstance(request_id, str) or not CAMERA_REQUEST_ID.fullmatch(request_id)):
        raise InvalidCameraRequest
    return choice, request_id


class ConnectionLimit:
    def __init__(self, maximum):
        self.maximum = maximum
        self.count = 0
        self._lock = threading.Lock()

    def acquire(self):
        with self._lock:
            if self.count >= self.maximum:
                return False
            self.count += 1
            return True

    def release(self):
        with self._lock:
            self.count = max(0, self.count - 1)


class Hub:
    """Fan-out of events from the monitor thread to per-client asyncio queues."""

    def __init__(self):
        self.loop = None
        self._queues: set[asyncio.Queue] = set()

    def publish(self, event: dict) -> None:  # called from any thread
        loop = self.loop
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(self._put, event)
            except RuntimeError:
                pass  # loop closed between the check and scheduling

    def _put(self, event):
        for q in self._queues:
            if q.full():
                q.get_nowait()  # slow client loses its oldest event, never blocks others
            q.put_nowait(event)

    def subscribe(self) -> asyncio.Queue | None:
        if len(self._queues) >= 8:
            return None
        q = asyncio.Queue(maxsize=100)
        self._queues.add(q)
        return q

    def unsubscribe(self, q):
        self._queues.discard(q)


class ArmBody(BaseModel):
    armed: bool


class AutoArmBody(BaseModel):
    instance_id: str = Field(min_length=1, max_length=64)
    expected_rev: int = Field(ge=0, strict=True)


class LeaseBody(AutoArmBody):
    ttl_s: int = Field(ge=60, le=7200, strict=True)
    lease_id: str | None = Field(default=None, min_length=1, max_length=64)
    operation_id: str | None = Field(default=None, min_length=1, max_length=64)
    expected_operation_id: str | None = Field(default=None, min_length=1, max_length=64)


def _ok(token: str, given) -> bool:
    return bool(given) and secrets.compare_digest(given.encode(), token.encode())


async def mjpeg_frames(monitor, fps, disconnected):
    """Yield multipart parts, encoding only while the client is connected, <= fps."""
    while not await disconnected():
        stamped = getattr(monitor, "live_frame", None)
        if stamped is None:
            generation, jpeg = None, await asyncio.to_thread(monitor.live_jpeg)
        else:
            generation, jpeg = await asyncio.to_thread(stamped)
        if jpeg:
            part = (f"--{BOUNDARY}\r\nContent-Type: image/jpeg\r\nContent-Length: {len(jpeg)}"
                    f"\r\n\r\n").encode() + jpeg + b"\r\n"
            if generation is None or monitor.can_yield_frame(generation):
                yield part
        await asyncio.sleep(1.0 / fps)


class SlotResponse(StreamingResponse):
    """Streaming response that owns one ConnectionLimit slot. The release lives in __call__'s
    finally, not in the body generator: a request aborted before the body starts never runs a
    generator's finally block, which used to leak the slot."""

    def __init__(self, limit, monitor, fps, is_disconnected, **kwargs):
        # the caller already acquired the slot, so it could answer 429 first
        super().__init__(mjpeg_frames(monitor, fps, is_disconnected),
                         media_type=f"multipart/x-mixed-replace; boundary={BOUNDARY}", **kwargs)
        self._limit = limit

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._limit.release()


def make_api_app(token: str, monitor, store, hub: Hub, live_fps: int = 5, *, camera_admin=None) -> FastAPI:
    streams = ConnectionLimit(3)

    @asynccontextmanager
    async def lifespan(app):
        hub.loop = asyncio.get_running_loop()
        try:
            yield
        finally:
            hub.loop = None

    def auth(request: Request, cred: HTTPAuthorizationCredentials | None = Depends(_bearer)):
        if cred is None or not _ok(token, cred.credentials):
            client = request.client.host if request.client else "unknown"
            log.warning("failed API authentication from %s", client)
            raise HTTPException(401, "unauthorized", headers={"WWW-Authenticate": "Bearer"})

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.streams = streams

    @app.get("/api/status", dependencies=[Depends(auth)])
    def status():
        return monitor.status()

    if camera_admin is not None:
        @app.exception_handler(InvalidCameraRequest)
        async def invalid_camera_request(_request, _error):
            return JSONResponse({"error": "invalid_request"}, status_code=422)

        @app.get("/api/camera", dependencies=[Depends(auth)])
        def get_camera():
            return monitor.camera_info()

        @app.post("/api/camera", dependencies=[Depends(auth)])
        async def post_camera(request: Request):
            choice, request_id = await camera_request(request)
            code, body = monitor.request_camera(camera_admin, choice, request_id)
            headers = {"Retry-After": str(body["retry_after_s"])} if code == 429 else None
            return JSONResponse(body, status_code=code, headers=headers)

    @app.get("/api/events", dependencies=[Depends(auth)])
    def events(limit: int = Query(50, ge=1, le=200),
               before: int | None = Query(None, ge=1)):
        return store.list(limit, before)

    @app.get("/api/events/{event_id}/snapshot", dependencies=[Depends(auth)])
    def snapshot(event_id: int = Path(ge=1)):
        p = store.snapshot_path(event_id)
        if p is None:
            raise HTTPException(404, "no snapshot")
        return FileResponse(p, media_type="image/jpeg", headers={"Cache-Control": "no-store"})

    @app.get("/api/live.mjpg", dependencies=[Depends(auth)])
    async def live(request: Request):
        if not streams.acquire():
            raise HTTPException(429, "too many live streams")
        return SlotResponse(streams, monitor, live_fps, request.is_disconnected,
                            headers={"Cache-Control": "no-store"})

    @app.post("/api/arm", dependencies=[Depends(auth)])
    def arm(body: ArmBody):
        monitor.armed = body.armed
        return monitor.status()

    @app.post("/api/lease", dependencies=[Depends(auth)])
    def lease(body: LeaseBody):
        try:
            return monitor.lease(**body.model_dump())
        except ArmConflict as error:
            raise HTTPException(409, str(error)) from error

    @app.post("/api/auto-arm", dependencies=[Depends(auth)])
    def auto_arm(body: AutoArmBody):
        try:
            return monitor.auto_arm(**body.model_dump())
        except ArmConflict as error:
            raise HTTPException(409, str(error)) from error

    @app.websocket("/api/ws")
    async def ws(websocket: WebSocket, given: str = Query("", alias="token")):
        authorization = websocket.headers.get("authorization", "")
        if authorization.startswith("Bearer "):
            given = authorization[7:]
        if not _ok(token, given):
            await websocket.close(code=1008)
            return
        q = hub.subscribe()
        if q is None:
            await websocket.close(code=1013)
            return
        await websocket.accept()

        async def send():
            while True:
                await websocket.send_json(await q.get())

        async def receive():
            while True:
                if (await websocket.receive())["type"] == "websocket.disconnect":
                    return

        try:
            tasks = {asyncio.create_task(send()), asyncio.create_task(receive())}
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            for task in done:
                task.result()
        except Exception:  # client went away
            pass
        finally:
            hub.unsubscribe(q)

    return app


ADMIN_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; script-src 'self'; "
                               "object-src 'none'; frame-ancestors 'none'; base-uri 'none'; "
                               "form-action 'self'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "Cross-Origin-Resource-Policy": "same-origin",
}


def make_admin_app(admin_port: int = 8791, config_path=None, monitor=None, store=None,
                   token: str | None = None, running=None, *, state=None) -> FastAPI:
    """Without `monitor` only the boundary + /admin/health exist (used by boundary tests)."""
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    hosts = {f"localhost:{admin_port}", f"127.0.0.1:{admin_port}"}
    origins = {f"http://localhost:{admin_port}", f"http://127.0.0.1:{admin_port}"}
    unsafe = {"POST", "PUT", "PATCH", "DELETE"}
    csrf = secrets.token_urlsafe(32)  # per process, embedded in the page, sent as X-Admin-Token
    app.state.csrf = csrf

    @app.middleware("http")
    async def localhost_only(request: Request, call_next):
        origin = request.headers.get("origin")
        fetch_site = request.headers.get("sec-fetch-site")
        if (request.headers.get("host", "") not in hosts
                or origin is not None and origin not in origins
                or request.method in unsafe and origin not in origins
                or fetch_site is not None and fetch_site not in ("same-origin", "none")
                or request.method in unsafe
                and not _ok(csrf, request.headers.get("x-admin-token"))):
            response = JSONResponse({"detail": "forbidden"}, status_code=403)
        else:
            try:
                response = await call_next(request)
            except Exception:  # still answer with the security headers, never a bare 500
                log.exception("admin request failed")
                response = JSONResponse({"detail": "internal error"}, status_code=500)
        for k, v in ADMIN_HEADERS.items():
            response.headers[k] = v
        return response

    @app.get("/admin/health")
    def health():
        return {"ok": True}

    if state is not None or monitor is not None:
        from .admin import AdminState, register
        register(app, state if state is not None else AdminState(config_path, running, monitor, store, token),
                 csrf)
    return app
