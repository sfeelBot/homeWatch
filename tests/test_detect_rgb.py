import cv2
import numpy as np
import pytest

from homewatch.config import RgbConfig
from homewatch.detect_rgb import RgbDetector, _pad_bbox

H, W = 480, 640
RNG = np.random.default_rng(0)


def scene(rect=None, size=200):
    f = np.full((H, W, 3), 90, np.int16) + RNG.integers(-2, 3, (H, W, 3))
    f = f.astype(np.uint8)
    if rect is not None:
        x, y = rect
        f[y:y + size, x:x + size] = (230, 40, 40)
    return f


def det(confirm=None, **kw):
    kw.setdefault("warmup_frames", 20)
    kw.setdefault("consecutive_frames", 3)
    d = RgbDetector(RgbConfig(**kw), confirm=confirm)
    for _ in range(kw["warmup_frames"]):
        assert d.update(scene()).learning
    return d


def test_static_scene_never_triggers():
    d = det(require_person=False)
    assert not any(d.update(scene()).person for _ in range(40))


def test_moving_rect_triggers_after_n_frames():
    d = det(require_person=False)
    res = [d.update(scene((40 + 30 * i, 100))) for i in range(5)]
    assert [r.person for r in res[:2]] == [False, False]
    assert res[3].person
    assert res[3].area_frac >= 0.05 and res[3].bbox is not None


def test_tiny_motion_ignored():
    d = det(require_person=False)
    for i in range(10):
        assert not d.update(scene((40 + 10 * i, 100), size=15)).person


def test_require_person_blocks_when_confirm_false():
    calls = []

    def no(frame, bbox):
        calls.append(bbox)
        return False

    d = det(confirm=no, require_person=True)
    assert not any(d.update(scene((40 + 30 * i, 100))).person for i in range(8))
    assert calls  # was consulted


def test_require_person_passes_when_confirm_true():
    d = det(confirm=lambda f, b: True, require_person=True)
    assert any(d.update(scene((40 + 30 * i, 100))).person for i in range(8))


def test_default_hog_confirm_runs_and_rejects_rectangle():
    d = det(require_person=True)  # real HOG
    assert not any(d.update(scene((40 + 30 * i, 100))).person for i in range(8))


def test_motion_outside_roi_ignored():
    d = det(require_person=False, roi=(0.0, 0.0, 0.2, 1.0))  # x < 128
    assert not any(d.update(scene((400 + 10 * (i % 3), 100))).person for i in range(8))


def test_shape_change_relearns():
    d = det(require_person=False)
    small = np.zeros((60, 80, 3), np.uint8)
    assert d.update(small).learning


def test_default_is_motion_alone():
    assert RgbConfig().require_person is False
    d = det()
    assert any(d.update(scene((40 + 30 * i, 100))).person for i in range(8))


def test_hold_through_misses_then_drops():
    d = det(require_person=False, hold_frames=3)
    for i in range(6):
        d.update(scene((40 + 30 * i, 100)))
    held = [d.update(scene()).person for _ in range(5)]
    assert held[:3] == [True] * 3 and held[-1] is False


def test_single_miss_keeps_rising_streak():
    d = det(require_person=False, consecutive_frames=4)
    d.update(scene((40, 100)))
    d.update(scene((70, 100)))
    d.update(scene((100, 100)))
    assert d.update(scene()).person is False  # one miss: no hit, no reset
    assert d.update(scene((160, 100))).person


def test_reset_relearns():
    d = det(require_person=False)
    d.reset()
    assert d.update(scene()).learning


def test_pad_bbox_grows_and_clamps():
    assert _pad_bbox((100, 100, 40, 200), (480, 640, 3)) == (90, 50, 60, 300)
    assert _pad_bbox((0, 0, 40, 200), (480, 640, 3)) == (0, 0, 50, 250)
    assert _pad_bbox((600, 440, 40, 40), (480, 640, 3)) == (590, 430, 50, 50)


def test_hog_crop_is_padded(monkeypatch):
    seen = []

    class Hog:
        def detectMultiScale(self, img, **kw):
            seen.append(img.shape)
            return [], []

    d = det(require_person=True)
    d._hog = Hog()
    frame = scene()
    d._hog_confirm(frame, (200, 100, 100, 100))  # padded to 150x150 -> scaled to 256 high
    assert seen and seen[0][0] == 256 and seen[0][1] == 256


def test_downscaled_motion_preserves_roi_area_and_full_frame_confirm(monkeypatch):
    cfg = RgbConfig(roi=(321 / 1280, 181 / 720, 959 / 1280, 539 / 720), warmup_frames=6,
                    consecutive_frames=1, require_person=True)
    seen = []
    detector = RgbDetector(cfg, confirm=lambda frame, bbox: seen.append((frame, bbox)) or True)
    subtractor = cv2.createBackgroundSubtractorMOG2
    shapes = []

    class Mog:
        def __init__(self, **kwargs):
            self.mog = subtractor(**kwargs)

        def apply(self, frame):
            shapes.append(frame.shape)
            return self.mog.apply(frame)

    monkeypatch.setattr(cv2, "createBackgroundSubtractorMOG2", Mog)
    frame = np.full((720, 1280, 3), 90, np.uint8)
    for _ in range(cfg.warmup_frames):
        detector.update(frame)
    outside = frame.copy()
    outside[200:400, :200] = 230
    assert detector.update(outside).area_frac == 0
    inside = frame.copy()
    inside[160:360, 280:560] = 230
    result = detector.update(inside)
    assert shapes and all(shape == (180, 320, 3) for shape in shapes)
    assert result.person and result.bbox == (321, 181, 239, 179)
    assert result.area_frac == pytest.approx(239 * 179 / (638 * 358))
    assert seen[0][0] is inside and seen[0][1] == result.bbox
