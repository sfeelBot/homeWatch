"""Depth person detector: near blob vs learned per-pixel background."""
import logging
import warnings
from dataclasses import dataclass

import cv2
import numpy as np

from .config import DepthConfig

log = logging.getLogger(__name__)
_KERNEL = np.ones((5, 5), np.uint8)
_LEARN_KERNEL = np.ones((15, 15), np.uint8)  # wider guard than detection so body edges never leak in


@dataclass
class DepthResult:
    person: bool = False
    area: int = 0  # px of largest foreground blob
    bbox: tuple | None = None  # x, y, w, h in full-frame px
    distance_mm: int | None = None  # median depth of that blob
    learning: bool = False  # still in warmup


class DepthDetector:
    def __init__(self, cfg: DepthConfig | None = None):
        self.cfg = cfg or DepthConfig()
        self.reset()

    def reset(self):
        """Forget the background and start warming up again."""
        self._bg = None
        self._warm = []  # non-blank warmup frames (uint16)
        self._ready = False
        self._cand = None  # candidate depth for unknown (bg == 0) pixels
        self._cnt = None  # consecutive stable-valid frames of that candidate
        self.reset_edges()

    def reset_edges(self):
        self._streak = 0
        self._miss = 0

    def update(self, depth_mm: np.ndarray) -> DepthResult:
        cfg = self.cfg
        if self._bg is None or self._bg.shape != depth_mm.shape:
            if self._bg is not None:
                log.warning("depth frame shape changed, relearning background")
            self.reset()
            self._bg = np.zeros(depth_mm.shape, np.float32)
        d = depth_mm.astype(np.float32)
        valid = d > 0

        if not self._ready and len(self._warm) >= cfg.warmup_frames:
            self._finish_warmup()
        if not self._ready:
            if valid.any():  # blank frames don't count
                self._warm.append(depth_mm.astype(np.uint16))
            return DepthResult(learning=True)

        h, w = d.shape
        x0, y0, x1, y1 = cfg.roi
        rx0, ry0, rx1, ry1 = int(x0 * w), int(y0 * h), int(x1 * w), int(y1 * h)
        sl = (slice(ry0, ry1), slice(rx0, rx1))

        bg = self._bg
        known = bg > 0
        fg_full = valid & known & (d >= cfg.min_mm) & (d <= cfg.max_mm) & (bg - d > cfg.delta_mm)
        fg = np.zeros_like(fg_full)
        fg[sl] = fg_full[sl]
        opened = cv2.morphologyEx(fg.astype(np.uint8), cv2.MORPH_OPEN, _KERNEL)

        # never learn under anything even marginally closer than bg: whole frame,
        # lower threshold and wider dilation than detection (body edges, partial depth)
        near = valid & known & (bg - d > cfg.delta_mm / 3)
        keep = cv2.dilate(near.astype(np.uint8), _LEARN_KERNEL) == 0
        m = valid & keep & known
        bg[m] += cfg.learn_rate * (d[m] - bg[m])
        self._adopt(d, valid & keep & ~known)

        n, labels, stats, _ = cv2.connectedComponentsWithStats(opened, connectivity=8)
        res = DepthResult()
        if n > 1:
            i = 1 + int(np.argmax(stats[1:, cv2.CC_STAT_AREA]))
            area = int(stats[i, cv2.CC_STAT_AREA])
            if area >= cfg.min_area_px:
                x, y, bw, bh = (int(stats[i, k]) for k in (
                    cv2.CC_STAT_LEFT, cv2.CC_STAT_TOP, cv2.CC_STAT_WIDTH, cv2.CC_STAT_HEIGHT))
                res = DepthResult(area=area, bbox=(x, y, bw, bh),
                                  distance_mm=int(np.median(d[labels == i])))
            else:
                res.area = area
        # hysteresis: one miss keeps a rising streak, up to hold_frames misses keep person
        if res.bbox:
            self._streak += 1
            self._miss = 0
        else:
            self._miss += 1
            limit = cfg.hold_frames if self._streak >= cfg.consecutive_frames else 1
            if self._miss > limit:
                self._streak = 0
        res.person = self._streak >= cfg.consecutive_frames
        return res

    def _finish_warmup(self):
        if self._warm:
            stack = np.stack(self._warm).astype(np.float32)
            stack[stack == 0] = np.nan
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", RuntimeWarning)  # all-zero pixels
                med = np.nanmedian(stack, axis=0)
            self._bg = np.nan_to_num(med, nan=0.0).astype(np.float32)
        self._warm = []
        self._cand = np.zeros_like(self._bg)
        self._cnt = np.zeros(self._bg.shape, np.uint16)
        self._ready = True

    def _adopt(self, d, ok):
        """Unknown pixel joins the background only after adopt_frames stable valid frames."""
        bg = self._bg
        if not (bg == 0).any():
            return
        stable = ok & (self._cnt > 0) & (np.abs(d - self._cand) <= self.cfg.delta_mm / 3)
        self._cnt = np.where(stable, self._cnt + 1, ok.astype(np.uint16)).astype(np.uint16)
        self._cand = np.where(stable, self._cand, d)
        done = self._cnt >= self.cfg.adopt_frames
        bg[done] = d[done]
        self._cnt[done] = 0
