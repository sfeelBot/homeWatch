"""A camera handle stays on its owner thread for its entire lifetime."""
import logging
import threading
from collections import deque
from dataclasses import replace
from time import monotonic

log = logging.getLogger(__name__)
DEADLINE = 5
RETIRE_DEADLINE = 20
FIRST_FRAME_TIMEOUT = 3
RETRY_DELAY = 1
MIN_CAPTURE_INTERVAL = 1 / 240


def selector(cfg):
    return cfg.mode, cfg.webcam_index


def choice_for(cfg):
    return f"webcam:{cfg.webcam_index}" if cfg.mode == "webcam" else cfg.mode


def select_choice(cfg, choice):
    mode, _, index = choice.partition(":")
    return replace(cfg, mode=mode, webcam_index=int(index) if index else cfg.webcam_index)


def resolved_camera(cfg):
    return (cfg.mode, cfg.webcam_index) if cfg.mode == "webcam" else (cfg.mode,)


def frame_size(frame):
    return tuple(None if image is None else image.shape for image in frame)


def realsense_available():
    try:
        import pyrealsense2 as rs
        return bool(rs.context().query_devices().size())
    except Exception:
        return False


class CameraOwner:
    def __init__(self, cfg, generation, monitor, *, source=None, opener=None):
        self.monitor, self.cfg, self.generation = monitor, cfg, generation
        self.resolved = resolved_camera(cfg)
        self.source, self.opener = source, opener
        self.stop = threading.Event()
        self.ready = threading.Event()
        self.frames = deque(maxlen=12)
        self.last_frame = float("-inf")
        self.size = None
        self.error = "timeout"
        self._next_frame = None
        self.thread = threading.Thread(target=self.run, name="camera", daemon=True)

    def _capture_step(self, *, probe=False):
        generation = self.generation
        source = self.source
        grab = getattr(source, "grab", None)
        frame = None
        if grab is not None:
            if not grab():
                return False
        else:
            frame = source.read()
            if frame is None:
                return False
        if self.stop.is_set() or self.monitor._stop.is_set():
            return False
        now = self.monitor._clock()
        period = 1 / self.cfg.detection_fps
        due = self._next_frame
        # Allow native arrival jitter while keeping the long-run detection cap.
        if not probe and due is not None and now + min(0.005, period / 20) < due:
            return True
        if grab is not None:
            frame = source.retrieve()
        if frame is None or not any(getattr(part, "size", 0) for part in frame):
            return False
        with self.monitor._armed_lock:
            if self.stop.is_set() or generation != self.monitor._generation:
                return False
            self._next_frame = (now + period if due is None or now >= due + period
                                else max(due + period, now + 0.8 * period))
            self.last_frame = now
            self.size = frame_size(frame)
            self.frames.append(frame)
        self.monitor._wake.set()
        return True

    def run(self):
        try:
            if self.opener is not None:
                self.error = "open_failed"
                if self.stop.is_set():
                    return
                self.source = self.opener(self.cfg)
                if self.source is None or self.stop.is_set():
                    return
                self.error = "no_frame"
                # The caller's outer deadline still bounds a stuck open, read or close.
                deadline = monotonic() + FIRST_FRAME_TIMEOUT
                while not self.stop.is_set() and monotonic() < deadline:
                    if self._capture_step(probe=True):
                        break
                    self.stop.wait(min(0.05, max(0, deadline - monotonic())))
                else:
                    return
                if self.stop.is_set() or monotonic() >= deadline:
                    return
            self.error = None
            self.ready.set()
            while not self.stop.is_set() and not self.monitor._stop.is_set():
                started = self.monitor._clock()
                try:
                    if not self._capture_step():
                        self.stop.wait(0.05)
                        continue
                    self.stop.wait(max(0, MIN_CAPTURE_INTERVAL - (self.monitor._clock() - started)))
                except Exception:
                    log.warning("camera read failed")
                    self.stop.wait(1)
        except Exception:
            log.warning("camera probe failed")
        finally:
            try:
                if self.source is not None:
                    self.source.close()
            except Exception:
                log.warning("camera close failed")
            finally:
                self.ready.set()
