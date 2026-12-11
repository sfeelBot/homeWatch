import json
import dataclasses

import pytest

from homewatch.config import Config, load


def test_missing_file_gives_defaults(tmp_path):
    assert load(tmp_path / "nope.json") == Config()


def test_saved_capture_fps_gets_independent_default_detection_cap(tmp_path):
    p = tmp_path / "config.json"
    p.write_text('{"camera": {"fps": 30}}')
    camera = load(p).camera
    assert (camera.fps, camera.detection_fps) == (30, 6)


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
    ("camera", "detection_fps", 0),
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


def test_server_alert_ntfy_defaults_and_bad_values():
    c = Config()
    c.validate()
    assert (c.server.api_host, c.server.api_port, c.server.admin_port, c.server.live_fps) == (
        "127.0.0.1", 8790, 8791, 5)
    assert c.alerts.armed is True and c.ntfy.topic == ""
    for mut in (
        lambda c: setattr(c.server, "admin_port", c.server.api_port),
        lambda c: setattr(c.server, "live_fps", 0),
        lambda c: setattr(c.server, "api_port", 80),
        lambda c: setattr(c.alerts, "snapshot_keep", 0),
        lambda c: setattr(c.alerts, "armed", 1),
        lambda c: setattr(c.ntfy, "url", "file:///x"),
        lambda c: setattr(c.ntfy, "url", "http://ntfy.sh"),
        lambda c: setattr(c.ntfy, "topic", "a/b"),
        lambda c: setattr(c.ntfy, "topic", "too-short"),
    ):
        c = Config()
        mut(c)
        with pytest.raises(ValueError):
            c.validate()


@pytest.mark.parametrize("host", ["127.0.0.1", "100.64.0.1", "100.127.255.254"])
def test_api_host_accepts_loopback_and_tailscale(host):
    c = Config()
    c.server.api_host = host
    c.validate()


@pytest.mark.parametrize("host", ["0.0.0.0", "localhost", "192.168.1.2", "100.128.0.1"])
def test_api_host_rejects_non_tailscale_addresses(host):
    c = Config()
    c.server.api_host = host
    with pytest.raises(ValueError):
        c.validate()


@pytest.mark.parametrize("url", ["http://localhost:8080", "http://127.0.0.1:8080"])
def test_ntfy_allows_local_http(url):
    c = Config()
    c.ntfy.url = url
    c.validate()


def test_audio_is_enabled_by_default():
    assert Config().audio.enabled is True
