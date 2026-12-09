"""2D-webcam person detector: MOG2 motion blob in ROI, optionally confirmed by HOG."""
import logging
from dataclasses import dataclass

import cv2
import numpy as np

from .config import RgbConfig

log = logging.getLogger(__name__)
_KERNEL = np.ones((5, 5), np.uint8)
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

    def __init__(self, cfg: RgbConfig | None = None, confirm=None):
        self.cfg = cfg or RgbConfig()
        self._confirm = confirm or self._hog_confirm
        self._hog = None
        self.reset()

    def reset(self):
        """Forget the background and start warming up again."""
        self._mog = cv2.createBackgroundSubtractorMOG2(detectShadows=True)
        self._shape = None
        self._seen = 0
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
        mask = self._mog.apply(bgr)
        if self._seen < cfg.warmup_frames:
            self._seen += 1
            return RgbResult(learning=True)

        h, w = mask.shape
        x0, y0, x1, y1 = cfg.roi
        rx0, ry0, rx1, ry1 = int(x0 * w), int(y0 * h), int(x1 * w), int(y1 * h)
        fg = (mask[ry0:ry1, rx0:rx1] == 255).astype(np.uint8)  # 127 = shadow, dropped
        fg = cv2.morphologyEx(fg, cv2.MORPH_OPEN, _KERNEL)

        res = RgbResult()
        n, _, stats, _ = cv2.connectedComponentsWithStats(fg, connectivity=8)
        if n > 1:
            i = 1 + int(np.argmax(stats[1:, cv2.CC_STAT_AREA]))
            frac = float(stats[i, cv2.CC_STAT_AREA]) / fg.size
            res.area_frac = frac
            if frac >= cfg.min_area_frac:
                res.bbox = (rx0 + int(stats[i, cv2.CC_STAT_LEFT]), ry0 + int(stats[i, cv2.CC_STAT_TOP]),
                            int(stats[i, cv2.CC_STAT_WIDTH]), int(stats[i, cv2.CC_STAT_HEIGHT]))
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


def _pad_bbox(bbox, shape, frac=_HOG_PAD):
    """Grow x,y,w,h by frac of its size on every side, clamped to the frame."""
    x, y, bw, bh = bbox
    px, py = int(bw * frac), int(bh * frac)
    x0, y0 = max(0, x - px), max(0, y - py)
    x1, y1 = min(shape[1], x + bw + px), min(shape[0], y + bh + py)
    return x0, y0, x1 - x0, y1 - y0
