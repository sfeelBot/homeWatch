"""2D-webcam person detector: MOG2 motion blob in ROI, optionally confirmed by HOG."""
import logging
import math
from dataclasses import dataclass

import cv2
import numpy as np

from .config import RgbConfig

log = logging.getLogger(__name__)
_KERNEL = np.ones((5, 5), np.uint8)
_SMALL_KERNEL = np.ones((3, 3), np.uint8)
_MOTION_WIDTH = 320
DEFAULT_HISTORY = 500  # OpenCV's MOG2 default, in frames
_HOG_H, _HOG_MIN_W = 256, 128
_HOG_PAD = 0.25  # HOG wants context around the person; motion blobs are tight


@dataclass
class RgbResult:
    person: bool = False
    area_frac: float = 0.0  # largest motion blob / ROI area
    bbox: tuple | None = None  # x, y, w, h in full-frame px
    learning: bool = False


class RgbDetector:
    """confirm(bgr, bbox) -> bool decides "is that blob a person"; default is HOG.

    ponytail: MOG2 slowly absorbs a person who stands still, so person drops to
    False after a while; fine for "someone entered", revisit if it matters.
    """

    def __init__(self, cfg: RgbConfig | None = None, confirm=None, *, history=DEFAULT_HISTORY):
        self.cfg = cfg or RgbConfig()
        self._history = history
        self._confirm = confirm or self._hog_confirm
        self._hog = None
        self.reset()

    def reset(self):
        """Forget the background and start warming up again."""
        self._mog = cv2.createBackgroundSubtractorMOG2(history=self._history, detectShadows=True)
        self._shape = None
        self._seen = 0
        self.reset_edges()

    def reset_edges(self):
        self._streak = 0
        self._miss = 0
        self._person = False

    def update(self, bgr: np.ndarray) -> RgbResult:
        cfg = self.cfg
        if self._shape != bgr.shape:
            if self._shape is not None:
                log.warning("rgb frame shape changed, relearning background")
            self.reset()
            self._shape = bgr.shape
        full_h, full_w = bgr.shape[:2]
        small = bgr
        if full_w > _MOTION_WIDTH:
            small_h = max(1, round(full_h * _MOTION_WIDTH / full_w))
            small = cv2.resize(bgr, (_MOTION_WIDTH, small_h), interpolation=cv2.INTER_AREA)
        mask = self._mog.apply(small)
        if self._seen < cfg.warmup_frames:
            self._seen += 1
            return RgbResult(learning=True)

        h, w = mask.shape
        sx, sy = full_w / w, full_h / h
        x0, y0, x1, y1 = cfg.roi
        left, top, right, bottom = int(x0 * full_w), int(y0 * full_h), int(x1 * full_w), int(y1 * full_h)
        rx0, ry0 = math.floor(left / sx), math.floor(top / sy)
        rx1, ry1 = math.ceil(right / sx), math.ceil(bottom / sy)
        fg = (mask[ry0:ry1, rx0:rx1] == 255).astype(np.uint8)  # 127 = shadow, dropped

        res = RgbResult()
        if right > left and bottom > top:
            fg = cv2.morphologyEx(fg, cv2.MORPH_OPEN, _SMALL_KERNEL if small is not bgr else _KERNEL)
            n, labels, stats, _ = cv2.connectedComponentsWithStats(fg, connectivity=8)
            if n > 1:
                res = _motion_result(labels, stats, (rx0, ry0), (sx, sy),
                                     (left, top, right, bottom), cfg.min_area_frac)
        # hysteresis: one miss keeps a rising streak, up to hold_frames misses keep person
        if res.bbox:
            self._streak += 1
            self._miss = 0
            if self._streak >= cfg.consecutive_frames:
                self._person = (not cfg.require_person) or bool(self._confirm(bgr, res.bbox))
        else:
            self._miss += 1
            limit = cfg.hold_frames if self._streak >= cfg.consecutive_frames else 1
            if self._miss > limit:
                self._streak = 0
                self._person = False
        res.person = self._person and self._streak >= cfg.consecutive_frames
        return res

    def _hog_confirm(self, bgr, bbox) -> bool:
        if self._hog is None:
            self._hog = cv2.HOGDescriptor()
            self._hog.setSVMDetector(cv2.HOGDescriptor_getDefaultPeopleDetector())
        x, y, bw, bh = _pad_bbox(bbox, bgr.shape)
        crop = bgr[y:y + bh, x:x + bw]
        scale = _HOG_H / crop.shape[0]
        crop = cv2.resize(crop, None, fx=scale, fy=scale)
        pad = max(0, _HOG_MIN_W - crop.shape[1])
        if pad:
            crop = cv2.copyMakeBorder(crop, 0, 0, pad // 2, pad - pad // 2, cv2.BORDER_REPLICATE)
        found, _ = self._hog.detectMultiScale(crop, winStride=(8, 8))
        return len(found) > 0


def _motion_result(labels, stats, origin, scale, roi, min_area_frac):
    rx0, ry0 = origin
    sx, sy = scale
    left, top, right, bottom = roi
    areas = stats[1:, cv2.CC_STAT_AREA].astype(float) * sx * sy
    # The outer mask pixels may cover only part of the full-resolution ROI.
    for edge, excess in ((labels[:, 0], left - rx0 * sx),
                         (labels[:, -1], (rx0 + labels.shape[1]) * sx - right)):
        if excess > 0:
            areas -= np.bincount(edge, minlength=len(stats))[1:] * excess * sy
    for edge, excess in ((labels[0], top - ry0 * sy),
                         (labels[-1], (ry0 + labels.shape[0]) * sy - bottom)):
        if excess > 0:
            widths = np.full(edge.size, sx)
            widths[0] -= left - rx0 * sx
            widths[-1] -= (rx0 + edge.size) * sx - right
            areas -= np.bincount(edge, weights=widths, minlength=len(stats))[1:] * excess
    i = 1 + int(np.argmax(areas))
    frac = min(1.0, float(areas[i - 1]) / ((right - left) * (bottom - top)))
    if frac < min_area_frac:
        return RgbResult(area_frac=frac)
    x, y, bw, bh = map(int, stats[i, :4])
    x0, y0 = max(left, math.floor((rx0 + x) * sx)), max(top, math.floor((ry0 + y) * sy))
    x1 = min(right, math.ceil((rx0 + x + bw) * sx))
    y1 = min(bottom, math.ceil((ry0 + y + bh) * sy))
    return RgbResult(area_frac=frac, bbox=(x0, y0, x1 - x0, y1 - y0))


def _pad_bbox(bbox, shape, frac=_HOG_PAD):
    """Grow x,y,w,h by frac of its size on every side, clamped to the frame."""
    x, y, bw, bh = bbox
    px, py = int(bw * frac), int(bh * frac)
    x0, y0 = max(0, x - px), max(0, y - py)
    x1, y1 = min(shape[1], x + bw + px), min(shape[0], y + bh + py)
    return x0, y0, x1 - x0, y1 - y0
