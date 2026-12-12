"""Development-only phone API with synthetic frames and security events."""
import argparse
import asyncio
import json
import os
import threading
from tempfile import TemporaryDirectory

import cv2
import numpy as np
import uvicorn

from homewatch.config import Config
from homewatch.monitor import Monitor
from homewatch.events import EventStore
from homewatch.server import Hub, make_api_app


class FakeMonitor(Monitor):
    def __init__(self):
        super().__init__(Config(), None, source=object())
        self._lock = threading.Lock()
        self._kind, self._fps = "rgb", 5.0
        self._frame_number = 0
        self._jpeg = b""
        self.next_frame()

    def live_jpeg(self):
        with self._lock:
            return self._jpeg

    def next_frame(self):
        with self._lock:
            self._frame_number += 1
            image = np.zeros((480, 640, 3), dtype=np.uint8)
            x = 30 + self._frame_number * 37 % 480
            cv2.rectangle(image, (x, 120), (x + 120, 360), (50, 190, 120), -1)
            cv2.putText(image, f"homeWatch fake event {self._frame_number}", (24, 48),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.8, (255, 255, 255), 2)
            ok, encoded = cv2.imencode(".jpg", image)
            if not ok:
                raise RuntimeError("could not encode fake frame")
            self._jpeg = encoded.tobytes()
            return self._jpeg


class EventPublisher:
    def __init__(self, monitor, store, hub, interval):
        self.monitor, self.store, self.hub, self.interval = monitor, store, hub, interval
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="fake-events", daemon=True)

    def start(self):
        self._thread.start()

    def close(self):
        self._stop.set()
        self._thread.join(timeout=self.interval + 1)

    def _run(self):
        while not self._stop.wait(self.interval):
            jpeg = self.monitor.next_frame()
            if self.monitor.armed:
                event = self.store.add("person", "rgb", {"fake": True}, jpeg)
                self.hub.publish(event)


def trace_arm_requests(app, monitor, trace):
    lock = asyncio.Lock()

    @app.middleware("http")
    async def record(request, call_next):
        path = request.url.path
        if (path, request.method) not in {
            ("/api/status", "GET"), ("/api/arm", "POST"),
            ("/api/lease", "POST"), ("/api/auto-arm", "POST"),
        }:
            return await call_next(request)
        async with lock:
            body = await request.body()
            response = await call_next(request)
            status = monitor.status()
            record = {"path": path, "armed": status["armed"], "arm_rev": status["arm_rev"],
                      "lease_active": status["lease"] is not None,
                      "accepted": response.status_code == 200}
            if record["accepted"] and path == "/api/arm":
                record["body"] = {"armed": json.loads(body)["armed"]}
            trace(record)
            return response


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--token", default=os.environ.get("HOMEWATCH_TOKEN"))
    parser.add_argument("--port", type=int, default=8790)
    parser.add_argument("--trace-arm", action="store_true", help="print ordered synthetic arm/status records")
    parser.add_argument("--interval", type=float, default=4.0)
    args = parser.parse_args(argv)
    if not args.token:
        parser.error("set HOMEWATCH_TOKEN or pass --token")
    if not 1024 <= args.port <= 65535:
        parser.error("--port must be between 1024 and 65535")
    if args.interval <= 0:
        parser.error("--interval must be positive")
    return args


def main(argv=None):
    args = parse_args(argv)
    with TemporaryDirectory(prefix="homewatch-fake-") as data_dir:
        monitor, store, hub = FakeMonitor(), EventStore(data_dir), Hub()
        publisher = EventPublisher(monitor, store, hub, args.interval)
        app = make_api_app(args.token, monitor, store, hub)
        if args.trace_arm:
            trace_arm_requests(app, monitor, lambda record: print(json.dumps(record), flush=True))
        publisher.start()
        try:
            uvicorn.run(app, host="127.0.0.1", port=args.port, access_log=not args.trace_arm)
        finally:
            publisher.close()
            store.close()


if __name__ == "__main__":
    main()
