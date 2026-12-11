"""Thin hardware adapters. Every failure path returns None, never raises."""
import logging

from .config import CameraConfig

log = logging.getLogger(__name__)


class RealSenseCamera:
    """Aligned depth (uint16 mm) + color (BGR) frames."""

    def __init__(self, pipeline, align):
        self._pipe, self._align = pipeline, align
        self._frameset = None

    def grab(self, timeout_ms=2000):
        try:
            self._frameset = self._pipe.wait_for_frames(timeout_ms)
            return bool(self._frameset)
        except Exception:
            log.exception("realsense read failed")
            return False

    def retrieve(self):
        """-> (depth_mm, bgr) or None on timeout/error."""
        import numpy as np
        try:
            fs = self._align.process(self._frameset)
            d, c = fs.get_depth_frame(), fs.get_color_frame()
            if not d or not c:
                return None
            return np.array(d.get_data()), np.array(c.get_data())  # copies: SDK reuses buffers
        except Exception:
            log.exception("realsense read failed")
            return None

    def read(self, timeout_ms=2000):
        return self.retrieve() if self.grab(timeout_ms) else None

    def close(self):
        try:
            self._pipe.stop()
        except Exception:
            log.exception("realsense stop failed")


class Webcam:
    """Color-only frames via OpenCV."""

    def __init__(self, cap):
        self._cap = cap
        self._warned = False

    def read(self):
        """-> (None, bgr) or None. DSHOW grab() can return immediately."""
        try:
            ok, frame = self._cap.read()
        except Exception:
            if not self._warned:
                self._warned = True
                log.exception("webcam read failed")
            return None
        return (None, frame) if ok else None

    def close(self):
        self._cap.release()


def _open_realsense(cfg: CameraConfig):
    pipe = None
    try:
        import pyrealsense2 as rs
        if not rs.context().query_devices().size():
            return None
        pipe, rc = rs.pipeline(), rs.config()
        rc.enable_stream(rs.stream.depth, cfg.width, cfg.height, rs.format.z16, cfg.fps)
        rc.enable_stream(rs.stream.color, cfg.width, cfg.height, rs.format.bgr8, cfg.fps)
        pipe.start(rc)
        return RealSenseCamera(pipe, rs.align(rs.stream.color))
    except Exception as e:
        log.info("realsense unavailable: %s", e)
        if pipe is not None:
            try:
                pipe.stop()
            except Exception:
                pass  # never started
        return None


def _open_webcam(cfg: CameraConfig):
    cap = None
    try:
        import cv2
        cap = cv2.VideoCapture(cfg.webcam_index)
        if not cap.isOpened():
            cap.release()
            return None
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, cfg.width)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, cfg.height)
        cap.set(cv2.CAP_PROP_FPS, cfg.fps)
        return Webcam(cap)
    except Exception as e:
        log.info("webcam unavailable: %s", e)
        if cap is not None:
            try:
                cap.release()
            except Exception:
                pass
        return None


def open_camera(cfg: CameraConfig):
    """RealSense (depth+color) if present, else webcam (color only), else None."""
    if cfg.mode in ("auto", "realsense"):
        cam = _open_realsense(cfg)
        if cam or cfg.mode == "realsense":
            return cam
    return _open_webcam(cfg)


def _input_devices():
    import sounddevice as sd
    return [d for d in sd.query_devices() if d["max_input_channels"] > 0]


def open_mic(device=None):
    """-> started 16 kHz mono int16 RawInputStream, or None when no mic/library."""
    try:
        if not _input_devices():
            log.info("no audio input device, voice detection off")
            return None
        import sounddevice as sd
        stream = sd.RawInputStream(samplerate=16000, channels=1, dtype="int16", device=device)
    except Exception as e:
        log.info("microphone unavailable: %s", e)
        return None
    try:
        stream.start()
        return stream
    except Exception as e:
        log.info("microphone unavailable: %s", e)
        try:
            stream.close()
        except Exception:
            pass
        return None
