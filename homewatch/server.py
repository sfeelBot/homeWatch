"""API app (token-protected, for the phone) and admin app (localhost-only boundary stub)."""
import asyncio
import logging
import re
import secrets
import threading
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Path, Query, Request, WebSocket
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel

_bearer = HTTPBearer(auto_error=False)
BOUNDARY = "hwframe"
log = logging.getLogger(__name__)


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


def _ok(token: str, given) -> bool:
    return bool(given) and secrets.compare_digest(given.encode(), token.encode())


async def mjpeg_frames(monitor, fps, disconnected):
    """Yield multipart parts, encoding only while the client is connected, <= fps."""
    while not await disconnected():
        jpeg = await asyncio.to_thread(monitor.live_jpeg)
        if jpeg:
            yield (f"--{BOUNDARY}\r\nContent-Type: image/jpeg\r\nContent-Length: {len(jpeg)}"
                   f"\r\n\r\n").encode() + jpeg + b"\r\n"
        await asyncio.sleep(1.0 / fps)


async def _limited_frames(limit, monitor, fps, disconnected):
    try:
        async for part in mjpeg_frames(monitor, fps, disconnected):
            yield part
    finally:
        limit.release()


def make_api_app(token: str, monitor, store, hub: Hub, live_fps: int = 5) -> FastAPI:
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

    @app.get("/api/status", dependencies=[Depends(auth)])
    def status():
        return monitor.status()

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
        return StreamingResponse(
            _limited_frames(streams, monitor, live_fps, request.is_disconnected),
            media_type=f"multipart/x-mixed-replace; boundary={BOUNDARY}",
            headers={"Cache-Control": "no-store"})

    @app.post("/api/arm", dependencies=[Depends(auth)])
    def arm(body: ArmBody):
        monitor.armed = body.armed
        return monitor.status()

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
                await websocket.receive()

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


def make_admin_app(admin_port: int = 8791) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    hosts = {f"localhost:{admin_port}", f"127.0.0.1:{admin_port}"}
    origins = {f"http://localhost:{admin_port}", f"http://127.0.0.1:{admin_port}"}
    unsafe = {"POST", "PUT", "PATCH", "DELETE"}

    @app.middleware("http")
    async def localhost_only(request: Request, call_next):
        origin = request.headers.get("origin")
        fetch_site = request.headers.get("sec-fetch-site")
        if (request.headers.get("host", "") not in hosts
                or origin is not None and origin not in origins
                or request.method in unsafe and origin not in origins
                or fetch_site is not None and fetch_site not in ("same-origin", "none")):
            return JSONResponse({"detail": "forbidden"}, status_code=403)
        return await call_next(request)

    @app.get("/admin/health")
    def health():
        return {"ok": True}

    return app
