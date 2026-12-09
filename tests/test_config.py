import json

import pytest

from homewatch.config import Config, load


def test_missing_file_gives_defaults(tmp_path):
    assert load(tmp_path / "nope.json") == Config()


def test_round_trip(tmp_path):
    p = tmp_path / "sub" / "config.json"
    c = Config()
    c.depth.delta_mm = 123
    c.depth.roi = (0.1, 0.2, 0.9, 0.8)
    c.camera.mode = "webcam"
    c.audio.enabled = True
    c.save(p)
    assert load(p) == c
    assert not list(p.parent.glob("*.tmp"))


def test_unknown_keys_ignored(tmp_path):
    p = tmp_path / "c.json"
    p.write_text(json.dumps({"bogus": 1, "depth": {"delta_mm": 99, "zzz": 2}, "audio": 5}))
    c = load(p)
    assert c.depth.delta_mm == 99
    assert c.audio == Config().audio


@pytest.mark.parametrize("section,key,val", [
    ("camera", "mode", "kinect"),
    ("camera", "webcam_index", -1),
    ("depth", "min_mm", 7000),
    ("depth", "delta_mm", "far"),
    ("depth", "roi", 5),
    ("depth", "delta_mm", 0),
    ("depth", "learn_rate", 0),
    ("depth", "learn_rate", 1.5),
    ("depth", "consecutive_frames", 0),
    ("depth", "roi", (0.5, 0.5, 0.2, 0.9)),
    ("depth", "roi", (0, 0, 2, 1)),
    ("rgb", "min_area_frac", 0),
    ("rgb", "min_area_frac", 1.5),
    ("rgb", "roi", (0, 0, 1)),
    ("audio", "aggressiveness", 4),
    ("audio", "ratio", 0),
    ("audio", "min_rms", -1),
    ("audio", "window_frames", 0),
    ("audio", "enabled", 1),
    ("audio", "enabled", "yes"),
    ("audio", "device", 3),
    ("camera", "width", True),
    ("camera", "width", 848.0),
    ("camera", "fps", 1e9),
    ("depth", "delta_mm", 70000),
    ("depth", "max_mm", 70000),
    ("depth", "min_mm", -1),
    ("depth", "min_area_px", 10 ** 9),
    ("depth", "warmup_frames", 10 ** 6),
    ("depth", "consecutive_frames", 10 ** 6),
    ("depth", "adopt_frames", 0),
    ("depth", "hold_frames", -1),
    ("depth", "roi", [0, 0, True, 1]),
    ("depth", "roi", ["a", 0, 1, 1]),
    ("rgb", "hold_frames", 10 ** 6),
    ("rgb", "min_area_frac", "0.5"),
    ("audio", "min_rms", 1e9),
])
def test_bad_values_rejected(tmp_path, section, key, val):
    p = tmp_path / "c.json"
    p.write_text(json.dumps({section: {key: list(val) if isinstance(val, tuple) else val}}))
    with pytest.raises(ValueError):
        load(p)


def test_malformed_json_raises_valueerror(tmp_path):
    p = tmp_path / "c.json"
    p.write_text("{not json")
    with pytest.raises(ValueError):
        load(p)


@pytest.mark.parametrize("raw", ["NaN", "Infinity", "-Infinity"])
def test_non_finite_float_rejected(tmp_path, raw):
    p = tmp_path / "c.json"
    p.write_text('{"depth": {"learn_rate": %s}}' % raw)
    with pytest.raises(ValueError):
        load(p)


def test_unreadable_path_raises_valueerror(tmp_path):
    with pytest.raises(ValueError):
        load(tmp_path)  # a directory: exists() but read_text raises OSError


def test_int_accepted_for_float_field(tmp_path):
    p = tmp_path / "c.json"
    p.write_text('{"audio": {"ratio": 1}}')
    assert load(p).audio.ratio == 1
