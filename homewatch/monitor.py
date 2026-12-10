"""Frame/audio loop: detectors -> rising edge + cooldown + armed -> event, snapshot, push."""
import logging
import threading
import time

import cv2

from .config import Config
from .detect_audio import make_voice_detector
from .detect_depth import DepthDetector
from .detect_rgb import RgbDetector
from .notify import Notifier
from .sources import open_mic

log = logging.getLogger(__name__)
STORE_RETRY_SECONDS = 5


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


class Monitor:
    def __init__(self, cfg: Config, store, source=None, voice=None, mic=None,
                 depth_det=None, rgb_det=None, notifier=None, on_event=None,
                 clock=time.monotonic):
        self.cfg, self.store, self._source = cfg, store, source
        self._voice, self._mic = voice, mic
        self._depth = depth_det or DepthDetector(cfg.depth)
        self._rgb = rgb_det or RgbDetector(cfg.rgb)
        self._notifier, self._on_event, self._clock = notifier, on_event, clock
        self._armed_lock = threading.Lock()
        self._armed = cfg.alerts.armed
        self._latest = None  # (depth, bgr) of the newest frame
        self._latest_jpeg = None
        self._jpeg_src = None  # frame the cached JPEG was encoded from
        self._kind = None  # "depth" | "rgb" once a frame arrived
        self._prev, self._last = {}, {}
        self._store_retry_at = float("-inf")
        self._frames, self._fps, self._fps_t = 0, 0.0, clock()
        self._stop = threading.Event()
        self._relearn = threading.Event()
        self.api = "up"  # The CLI reports actual listener state.
        self._thread = None

    def status(self) -> dict:
        camera = None if self._source is None else (self._kind or "starting")
        return {"camera": camera, "mic": None if self._mic is None else "on",
                "armed": self.armed, "fps": round(self._fps, 1), "api": self.api}

    def apply(self, cfg: Config) -> None:
        """Hot-swap settings. Detectors read their section every frame, so swapping the
        reference is enough; they are never reset (that would relearn the background)."""
        notifier = Notifier(cfg.ntfy.url, cfg.ntfy.topic)  # the only step that can fail: first
        self._depth.cfg, self._rgb.cfg = cfg.depth, cfg.rgb
        self._notifier = notifier
        self.cfg = cfg

    def relearn(self) -> None:
        """Ask for a fresh background; the monitor thread does it on its next frame."""
        self._relearn.set()

    @property
    def armed(self):
        with self._armed_lock:
            return self._armed

    @armed.setter
    def armed(self, value):
        with self._armed_lock:
            self._armed = bool(value)

    def live_jpeg(self):
        """Encode the newest frame on demand; cached until the next frame arrives."""
        latest = self._latest
        if latest is None:
            return None
        if self._latest_jpeg is None or self._jpeg_src is not latest:
            self._latest_jpeg, self._jpeg_src = to_jpeg(*latest, self.cfg.depth.max_mm), latest
        return self._latest_jpeg

    def step(self) -> bool:
        """One pass over camera and mic. -> True if any data was processed."""
        did = False
        if self._source is not None:
            got = self._source.read()
            if self._stop.is_set():
                return False
            if got is not None:
                self._on_frame(*got)
                did = True
        if self._mic is not None and self._voice is not None:
            n = self._mic.read_available
            if n:
                data, _ = self._mic.read(n)
                self._edge("voice", "audio", self._voice.feed(bytes(data)), {})
                did = True
        return did

    def _on_frame(self, depth, bgr):
        if self._relearn.is_set():
            self._relearn.clear()
            self._depth.reset()
            self._rgb.reset()
            self._prev.clear()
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
        rising = active and not self._prev.get(kind, False)
        self._prev[kind] = active
        if not rising or not self.armed:
            return
        now = self._clock()
        if now - self._last.get(kind, float("-inf")) < self.cfg.alerts.cooldown_s:
            return
        if now < self._store_retry_at:
            self._prev[kind] = False
            return
        jpeg = self.live_jpeg()
        try:
            ev = self.store.add(kind, source, detail, jpeg, keep=self.cfg.alerts.snapshot_keep)
        except Exception as e:  # noqa: BLE001 - any failed write must leave the detection retryable.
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
        while not self._stop.is_set():
            try:
                did = self.step()
            except Exception:
                log.exception("monitor step failed")
                did = False
                self._stop.wait(1.0)
            if not did:
                self._stop.wait(0.05)

    def start(self):
        self._thread = threading.Thread(target=self._run, name="monitor", daemon=True)
        self._thread.start()

    def close(self):
        self._stop.set()
        if self._source is not None:
            try:
                self._source.close()
            except Exception:
                log.exception("camera close failed")
        if self._thread:
            self._thread.join(timeout=5)
            if self._thread.is_alive():
                log.error("monitor thread did not stop")
        if self._mic is not None:
            try:
                self._mic.stop()
                self._mic.close()
            except Exception:
                log.exception("mic close failed")
