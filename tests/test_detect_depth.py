import numpy as np

from homewatch.config import DepthConfig
from homewatch.detect_depth import DepthDetector

H, W = 480, 848
RNG = np.random.default_rng(0)


def room(mm=3000, noise=8):
    f = np.full((H, W), mm, np.int32) + RNG.integers(-noise, noise + 1, (H, W))
    return f.astype(np.uint16)


def with_blob(frame, x=300, y=100, w=100, h=250, mm=1500):
    f = frame.copy()
    f[y:y + h, x:x + w] = mm
    return f


def warmed(**kw):
    cfg = DepthConfig(warmup_frames=10, consecutive_frames=3, **kw)
    d = DepthDetector(cfg)
    for _ in range(cfg.warmup_frames):
        assert not d.update(room()).person
    return d


def test_empty_room_never_triggers():
    d = warmed()
    assert not any(d.update(room()).person for _ in range(50))


def test_person_triggers_only_after_consecutive_frames():
    d = warmed()
    res = [d.update(with_blob(room())) for _ in range(3)]
    assert [r.person for r in res] == [False, False, True]
    r = res[-1]
    assert r.area >= 20000
    assert abs(r.distance_mm - 1500) < 5
    x, y, w, h = r.bbox
    assert (x, y, w, h) == (300, 100, 100, 250)


def test_streak_resets_when_person_leaves():
    d = warmed()
    d.update(with_blob(room()))
    d.update(with_blob(room()))
    d.update(room())
    assert not d.update(room()).person  # two misses reset the rising streak
    assert not d.update(with_blob(room())).person


def test_single_miss_keeps_rising_streak():
    d = warmed()
    d.update(with_blob(room()))
    d.update(with_blob(room()))
    d.update(room())  # one sub-threshold frame
    assert d.update(with_blob(room())).person


def test_person_held_through_misses_then_drops():
    d = warmed(hold_frames=4)
    for _ in range(3):
        d.update(with_blob(room()))
    held = [d.update(room()).person for _ in range(6)]
    assert held == [True] * 4 + [False] * 2


def test_flapping_input_stays_person():
    d = warmed(hold_frames=4)
    for _ in range(3):
        d.update(with_blob(room()))
    pattern = [True, False, False, True, False, True, False, False, False, True]
    assert all(d.update(with_blob(room()) if hit else room()).person for hit in pattern)


def test_small_blob_ignored():
    d = warmed()
    for _ in range(10):
        r = d.update(with_blob(room(), w=30, h=30))  # 900 px: pet / speckle
        assert not r.person
    assert r.area == 0 or r.area < d.cfg.min_area_px


def test_speckle_removed_by_open():
    d = warmed()
    f = room()
    ys = RNG.integers(0, H, 3000)
    xs = RNG.integers(0, W, 3000)
    f[ys, xs] = 800  # isolated close pixels
    for _ in range(5):
        assert not d.update(f).person


def test_blob_outside_roi_ignored():
    d = DepthDetector(DepthConfig(warmup_frames=10, consecutive_frames=2, roi=(0.0, 0.0, 0.3, 1.0)))
    for _ in range(10):
        d.update(room())
    for _ in range(5):
        assert not d.update(with_blob(room(), x=500)).person  # x 500-600 > 0.3*848
    assert any(d.update(with_blob(room(), x=100)).person for _ in range(3))


def test_invalid_zero_pixels_ignored():
    d = warmed()
    f = room()
    f[100:350, 300:400] = 0  # IR shadow / dropout, not an object
    for _ in range(10):
        assert not d.update(f).person


def test_out_of_range_depth_ignored():
    d = DepthDetector(DepthConfig(warmup_frames=10, consecutive_frames=2, min_mm=1000))
    for _ in range(10):
        d.update(room())
    for _ in range(5):
        assert not d.update(with_blob(room(), mm=600)).person  # closer than min_mm


def test_drift_beyond_delta_absorbed():
    d = warmed()
    for i in range(400):  # 1 mm/frame: 400 mm total > delta_mm 300
        assert not d.update(room(3000 - i)).person
    # fails if learning were off: bg - d would exceed delta_mm after ~300 frames


def test_static_object_not_absorbed():
    d = warmed()
    results = [d.update(with_blob(room())).person for _ in range(300)]
    assert results[-1] and all(results[2:])


def hole_detector(adopt=20):
    d = DepthDetector(DepthConfig(warmup_frames=5, consecutive_frames=2, adopt_frames=adopt))
    hole = room()
    hole[:, :200] = 0  # no depth on left during warmup
    for _ in range(5):
        d.update(hole)
    return d


def test_unknown_pixels_not_foreground():
    d = hole_detector()
    for _ in range(5):
        assert not d.update(room()).person  # left side appears: new, not foreground


def test_intruder_in_unknown_region_not_absorbed_before_adopt_frames():
    d = hole_detector(adopt=20)
    for _ in range(10):  # intruder at 1500 where bg was invalid
        d.update(with_blob(room(), x=50, y=100, w=100, h=250))
    blob = (slice(100, 350), slice(50, 150))
    assert d._bg[blob].max() == 0  # not adopted at first sight
    for _ in range(30):  # intruder leaves, far wall is stable
        d.update(room())
    assert abs(float(d._bg[blob].mean()) - 3000) < 20
    assert any(d.update(with_blob(room(), x=50, y=100)).person for _ in range(3))  # wall learned


def test_unknown_pixels_next_to_foreground_not_adopted():
    d = hole_detector(adopt=10)
    for _ in range(25):  # person in known area, touching the unknown region
        d.update(with_blob(room(), x=200, y=100, w=100, h=250))
    assert d._bg[120:330, 195:200].max() == 0  # inside dilated foreground
    assert d._bg[120:330, :150].min() > 2900  # far from it: adopted


def test_marginal_body_pixels_not_learned():
    d = warmed()
    for _ in range(300):  # 250 mm in front: below delta_mm 300 but above delta/3
        d.update(with_blob(room(), mm=2750))
    assert d._bg[110:340, 310:390].min() > 2900


def test_noisy_blob_edges_stay_detected_and_protected():
    d = warmed()
    for _ in range(100):
        f = with_blob(room())
        rim = RNG.random((H, W)) < 0.5  # ragged 6 px rim, depth jumps between wall and body
        ring = np.zeros((H, W), bool)
        ring[94:356, 294:406] = True
        ring[100:350, 300:400] = False
        f[ring & rim] = 1500
        r = d.update(f)
    assert r.person
    assert d._bg[110:340, 310:390].max() > 2900 and d._bg[110:340, 310:390].min() > 2900


def test_blank_frames_do_not_count_toward_warmup():
    d = DepthDetector(DepthConfig(warmup_frames=3))
    blank = np.zeros((H, W), np.uint16)
    assert all(d.update(blank).learning for _ in range(10))
    for _ in range(3):
        assert d.update(room()).learning
    assert not d.update(room()).learning


def test_warmup_median_ignores_zero_dropouts_and_outliers():
    d = DepthDetector(DepthConfig(warmup_frames=5))
    frames = [room(), room(), room(), room(), room()]
    frames[0] = np.zeros((H, W), np.uint16)  # blank, skipped
    frames[1][:, :10] = 0  # dropout in one frame
    frames[2][200:300, 400:500] = 1000  # person walking through during warmup
    for f in frames + [room()]:
        d.update(f)
    d.update(room())
    assert abs(float(d._bg[250, 450]) - 3000) < 20
    assert abs(float(d._bg[0, 5]) - 3000) < 20


def test_reset_relearns():
    d = warmed()
    d.reset()
    assert d.update(room()).learning


def test_shape_change_resets_background():
    d = warmed()
    small = np.full((100, 100), 3000, np.uint16)
    assert not d.update(small).person  # re-warming, no exception
    assert d.update(small).learning
