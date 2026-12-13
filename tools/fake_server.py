"""Development-only phone API with synthetic frames and security events."""
import argparse
import asyncio
import json
import os
import threading
import time
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

import cv2
import numpy as np
import uvicorn

from homewatch.admin import AdminState
from homewatch.config import Config
from homewatch.monitor import Monitor
from homewatch.events import EventStore
from homewatch.server import Hub, make_api_app


def synthetic_frame(mode):
    depth = np.full((480, 640), 2000, dtype=np.uint16) if mode == "realsense" else None
    return depth, np.zeros((480, 640, 3), dtype=np.uint8)


class FakeMonitor(Monitor):
    def __init__(self, *, camera_outcome="success", camera_delay=2.0):
        cfg = Config()
        cfg.alerts.cooldown_s = 0
        super().__init__(cfg, None, source=SyntheticCamera("webcam"), camera_opener=self._open_fake)
        self._owner.cfg = replace(cfg.camera, mode="webcam")
        self._owner.resolved = ("webcam", cfg.camera.webcam_index)
        self._kind, self._fps = "rgb", 5.0
        self._frame_number = 0
        self._camera_outcome, self._camera_delay = camera_outcome, camera_delay
        self._fake_attempted = None
        self.admin_selector_write = camera_outcome == "busy"
        self.next_frame()

    @staticmethod
    def realsense_available():
        return True

    @staticmethod
    def _open_fake(cfg):
        return SyntheticCamera(cfg.mode)

    def _open_owner(self, config, transition=None, *, retry=False):
        if transition is not None and self._fake_attempted is not transition:
            self._fake_attempted = transition
            if self._stop.wait(self._camera_delay):
                return None, "timeout"
            if self._camera_outcome == "failure":
                return None, "open_failed"
        return super()._open_owner(config, transition, retry=retry)

    def next_frame(self):
        with self._armed_lock:
            owner = self._owner
            generation = self._generation
            if owner is None or not self._can_yield_locked(generation):
                return None
        self._frame_number += 1
        depth, image = synthetic_frame(owner.resolved[0])
        x = 30 + self._frame_number * 37 % 480
        cv2.rectangle(image, (x, 120), (x + 120, 360), (50, 190, 120), -1)
        cv2.putText(image, f"homeWatch fake event {self._frame_number}", (24, 48),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.8, (255, 255, 255), 2)
        frame = (depth, image)
        with self._armed_lock:
            if not self._can_yield_locked(generation):
                return None
            self._latest = frame
            self._kind = "depth" if depth is not None else "rgb"
            self._fps = 5.0
            self._learning = False
            if owner.thread.ident is None:
                owner.last_frame = self._clock()
        return self.live_jpeg()


class SyntheticCamera:
    def __init__(self, mode):
        self._frame = synthetic_frame(mode)

    def read(self):
        return self._frame

    def close(self):
        pass


class EventPublisher:
    def __init__(self, monitor, store, hub, interval):
        self.monitor, self.store, self.hub, self.interval = monitor, store, hub, interval
        monitor.store, monitor._on_event = store, hub.publish
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="fake-events", daemon=True)

    def start(self):
        self.monitor._owner.thread.start()
        self._thread.start()

    def close(self):
        self._stop.set()
        self.monitor._wake.set()
        self._thread.join(timeout=self.interval + 1)

    def _run(self):
        next_tick = time.monotonic() + self.interval
        while not self._stop.is_set():
            self.monitor._wake.clear()
            gated = self.monitor._camera_boundary()
            now = time.monotonic()
            if now >= next_tick:
                next_tick = now + self.interval
                if not gated and self.monitor.next_frame():
                    kind = self.monitor._kind
                    self.monitor._edge("person", kind, True, {"fake": True})
                    self.monitor._edge("person", kind, False, {})
            with self.monitor._armed_lock:
                lease = self.monitor._lease_deadline
            due = min(next_tick, lease) if lease is not None else next_tick
            self.monitor._wake.wait(max(0, due - time.monotonic()))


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
    parser.add_argument("--camera-outcome", choices=("success", "failure", "busy"), default="success")
    parser.add_argument("--camera-delay", type=float, default=2.0)
    args = parser.parse_args(argv)
    if not args.token:
        parser.error("set HOMEWATCH_TOKEN or pass --token")
    if not 1024 <= args.port <= 65535:
        parser.error("--port must be between 1024 and 65535")
    if args.interval <= 0:
        parser.error("--interval must be positive")
    if not 0 <= args.camera_delay <= 30:
        parser.error("--camera-delay must be between 0 and 30 seconds")
    return args


def main(argv=None):
    args = parse_args(argv)
    with TemporaryDirectory(prefix="homewatch-fake-") as data_dir:
        monitor = FakeMonitor(camera_outcome=args.camera_outcome, camera_delay=args.camera_delay)
        store, hub = EventStore(data_dir), Hub()
        publisher = EventPublisher(monitor, store, hub, args.interval)
        admin = AdminState(Path(data_dir) / "config.json", monitor.cfg, monitor, store, args.token)
        app = make_api_app(args.token, monitor, store, hub, camera_admin=admin)
        if args.trace_arm:
            trace_arm_requests(app, monitor, lambda record: print(json.dumps(record), flush=True))
        publisher.start()
        try:
            uvicorn.run(app, host="127.0.0.1", port=args.port, access_log=False)
        finally:
            publisher.close()
            monitor.close()
            store.close()


if __name__ == "__main__":
    main()
