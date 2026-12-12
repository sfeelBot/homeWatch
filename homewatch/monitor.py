"""Frame/audio loop: detectors -> rising edge + cooldown + armed -> event, snapshot, push."""
import logging
import math
import uuid
import threading
import time
from collections import deque
from dataclasses import replace

import cv2

from .config import Config
from .detect_audio import make_voice_detector
from .detect_depth import DepthDetector
from .detect_rgb import DEFAULT_HISTORY, RgbDetector
from .notify import Notifier
from .sources import open_mic

log = logging.getLogger(__name__)
STORE_RETRY_SECONDS = 5
TIMING_REFERENCE_FPS = 30
MIN_CAPTURE_INTERVAL = 1 / 240  # Allow the highest supported camera FPS.


def _detector_timing(cfg, fps):
    """Translate persisted 30 fps settings into the detector's frame units."""
    def count(frames, minimum=1):
        return max(minimum, round(frames * fps / TIMING_REFERENCE_FPS)) if frames else 0

    def common(section):
        return dict(warmup_frames=count(section.warmup_frames),
                    consecutive_frames=count(section.consecutive_frames,
                                             min(2, section.consecutive_frames)),
                    hold_frames=count(section.hold_frames))

    depth = replace(cfg.depth, **common(cfg.depth), adopt_frames=count(cfg.depth.adopt_frames),
                    learn_rate=1 - (1 - cfg.depth.learn_rate) ** (TIMING_REFERENCE_FPS / fps))
    return depth, replace(cfg.rgb, **common(cfg.rgb))


def open_audio(cfg):
    """-> (voice_detector, mic) or (None, None); audio-off is logged exactly once."""
    if not cfg.enabled:
        log.info("audio off (disabled by config)")
        return None, None
    voice = make_voice_detector(cfg)
    mic = open_mic(cfg.device) if voice else None
    if voice is None or mic is None:
        log.info("audio off (voice detector or microphone unavailable)")
        return None, None
    return voice, mic


def to_jpeg(depth, bgr, max_mm=6000):
    """JPEG of the color frame, else a colorized depth frame. None if neither/failed."""
    img = bgr
    if img is None and depth is not None:
        img = cv2.applyColorMap(cv2.convertScaleAbs(depth, alpha=255.0 / max_mm), cv2.COLORMAP_JET)
    if img is None:
        return None
    ok, buf = cv2.imencode(".jpg", img)
    return buf.tobytes() if ok else None


class ArmConflict(Exception):
    pass


class Monitor:
    def __init__(self, cfg: Config, store, source=None, voice=None, mic=None,
                 depth_det=None, rgb_det=None, notifier=None, on_event=None,
                 clock=time.monotonic):
        self.cfg, self.store, self._source = cfg, store, source
        self._voice, self._mic = voice, mic
        self._detection_fps = cfg.camera.detection_fps
        self._frame_period = 1 / self._detection_fps
        self._next_frame = None
        depth_cfg, rgb_cfg = _detector_timing(cfg, self._detection_fps)
        self._depth = depth_det or DepthDetector(depth_cfg)
        self._rgb = rgb_det or RgbDetector(rgb_cfg, history=round(
            DEFAULT_HISTORY * self._detection_fps / TIMING_REFERENCE_FPS))
        self._notifier, self._on_event, self._clock = notifier, on_event, clock
        self._armed_lock = threading.Lock()
        self._armed = cfg.alerts.armed
        self._arm_rev = 0
        self._instance_id = uuid.uuid4().hex
        self._lease_id = None
        self._lease_deadline = None
        self._lease_operation_id = None
        self._lease_operations = set()
        self._lease_start_operation_id = None
        self._latest = None  # (depth, bgr) of the most recently processed frame
        self._jpeg_cache = (None, None)  # (frame, jpeg)
        self._kind = None  # "depth" | "rgb" once a frame arrived
        self._prev, self._last = {}, {}
        self._edge_reset = 0
        self._store_retry_at = float("-inf")
        self._frames, self._fps, self._fps_t = 0, 0.0, clock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._pending = deque(maxlen=2 * self._detection_fps)
        self._camera_thread = None
        self._relearn = threading.Event()
        self.api = "up"  # The CLI reports actual listener state.
        self._thread = None

    def status(self) -> dict:
        with self._armed_lock:
            now = self._clock()
            self._expire_locked(now)
            return self._status_locked(now)

    def _status_locked(self, now):
        camera = None if self._source is None else (self._kind or "starting")
        return {"camera": camera, "mic": None if self._mic is None else "on",
                "armed": self._armed, "fps": round(self._fps, 1), "api": self.api,
                "instance_id": self._instance_id, "arm_rev": self._arm_rev,
                "lease": self._lease_locked(now),
                "lease_start_operation_id": self._lease_start_operation_id}

    def _lease_locked(self, now):
        if self._lease_deadline is None:
            return None
        return {"lease_id": self._lease_id,
                "expires_in_s": math.ceil(self._lease_deadline - now),
                "operation_id": self._lease_operation_id}

    def _reset_edges_locked(self):
        self._prev.clear()
        self._edge_reset += 1

    def _write_arm_locked(self, armed):
        if armed and not self._armed:
            self._reset_edges_locked()
        self._armed = armed
        self._arm_rev += 1
        self._lease_id = self._lease_deadline = None
        self._lease_operation_id = self._lease_start_operation_id = None
        self._lease_operations.clear()

    def _expire_locked(self, now):
        if self._lease_deadline is not None and now >= self._lease_deadline:
            start_operation_id = self._lease_start_operation_id
            self._write_arm_locked(True)
            self._lease_start_operation_id = start_operation_id

    def _check_baseline_locked(self, instance_id, expected_rev):
        if instance_id != self._instance_id or expected_rev != self._arm_rev:
            raise ArmConflict("stale_baseline")

    def auto_arm(self, instance_id, expected_rev):
        with self._armed_lock:
            now = self._clock()
            self._expire_locked(now)
            self._check_baseline_locked(instance_id, expected_rev)
            self._write_arm_locked(True)
            return self._status_locked(now)

    def lease(self, instance_id, expected_rev, ttl_s, lease_id, operation_id=None,
              expected_operation_id=None):
        with self._armed_lock:
            now = self._clock()
            self._expire_locked(now)
            self._check_baseline_locked(instance_id, expected_rev)
            starting = lease_id is None
            if starting:
                if not self._armed:
                    raise ArmConflict("already_disarmed")
                lease_id = uuid.uuid4().hex
            elif lease_id != self._lease_id:
                raise ArmConflict("inactive_lease")
            elif (operation_id is None or operation_id in self._lease_operations
                  or expected_operation_id != self._lease_operation_id):
                raise ArmConflict("stale_lease_operation")
            deadline = now + ttl_s
            response = {"lease_id": lease_id, "expires_in_s": math.ceil(deadline - now),
                        "operation_id": operation_id, "arm_rev": self._arm_rev + starting}
            if starting:
                self._write_arm_locked(False)
                self._lease_start_operation_id = operation_id
            self._lease_id = lease_id
            self._lease_deadline = deadline
            self._lease_operation_id = operation_id
            if operation_id is not None:
                self._lease_operations.add(operation_id)
            self._wake.set()
            return response

    def apply(self, cfg: Config) -> None:
        """Hot-swap settings. Detectors read their section every frame, so swapping the
        reference is enough; they are never reset (that would relearn the background)."""
        notifier = Notifier(cfg.ntfy.url, cfg.ntfy.topic)  # the only step that can fail: first
        self._depth.cfg, self._rgb.cfg = _detector_timing(cfg, self._detection_fps)
        self._notifier = notifier
        self.cfg = cfg

    def relearn(self) -> None:
        """Ask for a fresh background; the monitor thread does it on its next frame."""
        self._relearn.set()

    @property
    def armed(self):
        with self._armed_lock:
            self._expire_locked(self._clock())
            return self._armed

    @armed.setter
    def armed(self, value):
        with self._armed_lock:
            self._expire_locked(self._clock())
            self._write_arm_locked(bool(value))

    def live_jpeg(self):
        """Encode the most recently processed frame on demand."""
        latest = self._latest
        if latest is None:
            return None
        cached_frame, jpeg = self._jpeg_cache
        if jpeg is None or cached_frame is not latest:
            jpeg = to_jpeg(*latest, self.cfg.depth.max_mm)
            self._jpeg_cache = (latest, jpeg)
        return jpeg

    def step(self) -> bool:
        """Process the oldest queued frame and any available audio."""
        if self._source is not None and self._camera_thread is None:
            self._capture_step()
        if self._stop.is_set():
            return False
        did = False
        if self._pending:
            self._on_frame(*self._pending.popleft())
            did = True
        if self._mic is not None and self._voice is not None:
            n = self._mic.read_available
            if n:
                data, _ = self._mic.read(n)
                self._edge("voice", "audio", self._voice.feed(bytes(data)), {})
                did = True
        return did

    def _capture_step(self):
        grab = getattr(self._source, "grab", None)
        frame = None
        if grab is not None:
            if not grab():
                return False
        else:
            frame = self._source.read()
            if frame is None:
                return False
        if self._stop.is_set():
            return False
        now = self._clock()
        period = self._frame_period
        # Allow a little arrival jitter at native 6 fps while keeping the long-run cap.
        due = self._next_frame
        if due is not None and now + min(0.005, period / 20) < due:
            return True
        if grab is not None:
            frame = self._source.retrieve()
            if frame is None:
                return False
        # Keep phase through ordinary capture jitter and discard missed time slots.
        self._next_frame = (now + period if due is None or now >= due + period
                            else max(due + period, now + 0.8 * period))
        if not self._stop.is_set():
            self._pending.append(frame)
            self._wake.set()
        return True

    def _capture(self):
        while not self._stop.is_set():
            started = self._clock()
            try:
                if not self._capture_step():
                    self._stop.wait(0.05)
                    continue
                remaining = MIN_CAPTURE_INTERVAL - (self._clock() - started)
                if remaining > 0:
                    self._stop.wait(remaining)
            except Exception:
                log.exception("camera step failed")
                self._stop.wait(1.0)

    def _on_frame(self, depth, bgr):
        if self._relearn.is_set():
            self._relearn.clear()
            self._depth.reset()
            self._rgb.reset()
            with self._armed_lock:
                self._reset_edges_locked()
            log.info("background relearn requested")
        self._latest = (depth, bgr)
        now = self._clock()
        self._frames += 1
        if now - self._fps_t >= 1.0:
            self._fps, self._frames, self._fps_t = self._frames / (now - self._fps_t), 0, now
        if depth is not None:
            self._kind = "depth"
            r = self._depth.update(depth)
            self._edge("person", "depth", r.person, {"area": r.area, "distance_mm": r.distance_mm})
        elif bgr is not None:
            self._kind = "rgb"
            r = self._rgb.update(bgr)
            self._edge("person", "rgb", r.person, {"area_frac": round(r.area_frac, 4)})

    def _edge(self, kind, source, active, detail):
        with self._armed_lock:
            now = self._clock()
            self._expire_locked(now)
            rising = active and not self._prev.get(kind, False)
            self._prev[kind] = active
            if not rising or not self._armed:
                return
            if now - self._last.get(kind, float("-inf")) < self.cfg.alerts.cooldown_s:
                return
            if now < self._store_retry_at:
                self._prev[kind] = False
                return
            edge_reset = self._edge_reset
        jpeg = self.live_jpeg()
        try:
            ev = self.store.add(kind, source, detail, jpeg, keep=self.cfg.alerts.snapshot_keep)
        except Exception as e:  # noqa: BLE001 - any failed write must leave the detection retryable.
            with self._armed_lock:
                if edge_reset == self._edge_reset:
                    self._prev[kind] = False
            self._store_retry_at = self._clock() + STORE_RETRY_SECONDS
            log.warning("event storage failed (%s); retrying detections in %s seconds",
                        type(e).__name__, STORE_RETRY_SECONDS)
            return
        self._last[kind] = now
        log.info("event %s id=%s", kind, ev["id"])
        if self._on_event:
            self._on_event(ev)
        if self._notifier:
            self._notifier.notify(f"homeWatch: {kind}", f"{kind} detected ({source})")

    def _run(self):
        audio_poll = 0.05 if self._mic is not None else None
        while not self._stop.is_set():
            self._wake.clear()
            poll = audio_poll
            try:
                self.step()
            except Exception:
                log.exception("monitor step failed")
                poll = 1.0
            if not self._stop.is_set() and not self._pending:
                with self._armed_lock:
                    now = self._clock()
                    self._expire_locked(now)
                    if self._lease_deadline is not None:
                        lease_wait = self._lease_deadline - now
                        poll = lease_wait if poll is None else min(poll, lease_wait)
                self._wake.wait(poll)

    def start(self):
        if self._source is not None:
            self._camera_thread = threading.Thread(target=self._capture, name="camera", daemon=True)
            self._camera_thread.start()
        self._thread = threading.Thread(target=self._run, name="monitor", daemon=True)
        self._thread.start()

    def close(self):
        self._stop.set()
        self._wake.set()
        if self._source is not None:
            try:
                self._source.close()
            except Exception:
                log.exception("camera close failed")
        for thread in (self._camera_thread, self._thread):
            if thread is not None and thread.ident is not None:
                thread.join(timeout=5)
                if thread.is_alive():
                    log.error("%s thread did not stop", thread.name)
        self._pending.clear()
        if self._mic is not None:
            try:
                self._mic.stop()
                self._mic.close()
            except Exception:
                log.exception("mic close failed")
