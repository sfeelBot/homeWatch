"""Config dataclasses, JSON load/save, validation. Defaults suit D435i 848x480."""
import copy
import json
import ipaddress
import math
import os
import re
import secrets
import socket
import types
from dataclasses import dataclass, field, fields, asdict, is_dataclass
from pathlib import Path
from urllib.parse import urlsplit

DEFAULT_PATH = Path("data/config.json")
FULL = (0.0, 0.0, 1.0, 1.0)


@dataclass
class CameraConfig:
    mode: str = "auto"  # auto | realsense | webcam
    webcam_index: int = 0
    width: int = 848
    height: int = 480
    fps: int = 30  # requested device rate
    detection_fps: int = 6  # software cap, even if the device ignores fps


@dataclass
class DepthConfig:
    roi: tuple = FULL  # normalized x0,y0,x1,y1
    min_mm: int = 400
    max_mm: int = 6000
    delta_mm: int = 300  # how much closer than background counts as foreground
    min_area_px: int = 4000
    consecutive_frames: int = 5
    warmup_frames: int = 30
    learn_rate: float = 0.02
    adopt_frames: int = 60  # stable valid frames before an unknown pixel joins the background
    hold_frames: int = 10  # consecutive misses person survives


@dataclass
class RgbConfig:
    roi: tuple = FULL
    min_area_frac: float = 0.05  # of ROI area
    consecutive_frames: int = 5
    warmup_frames: int = 30
    hold_frames: int = 10  # consecutive misses person survives
    require_person: bool = False  # False: motion alone triggers (HOG untuned until real data)


@dataclass
class AudioConfig:
    enabled: bool = True
    device: str | None = None
    aggressiveness: int = 2
    min_rms: float = 300.0
    window_frames: int = 33  # ~1 s of 30 ms frames
    ratio: float = 0.6


@dataclass
class ServerConfig:
    api_host: str = "127.0.0.1"
    api_port: int = 8790
    admin_port: int = 8791
    live_fps: int = 5


@dataclass
class AlertsConfig:
    armed: bool = True
    cooldown_s: int = 60  # per kind (person / voice)
    snapshot_keep: int = 200  # newest events (and their snapshots) kept


@dataclass
class NtfyConfig:
    url: str = "https://ntfy.sh"
    topic: str = ""  # secret, empty = push off


@dataclass
class Config:
    camera: CameraConfig = field(default_factory=CameraConfig)
    depth: DepthConfig = field(default_factory=DepthConfig)
    rgb: RgbConfig = field(default_factory=RgbConfig)
    audio: AudioConfig = field(default_factory=AudioConfig)
    server: ServerConfig = field(default_factory=ServerConfig)
    alerts: AlertsConfig = field(default_factory=AlertsConfig)
    ntfy: NtfyConfig = field(default_factory=NtfyConfig)

    def validate(self) -> None:
        _check_types(self)
        c, d, r, a = self.camera, self.depth, self.rgb, self.audio
        _check(c.mode in ("auto", "realsense", "webcam"), "camera.mode")
        _check(0 <= c.webcam_index <= 64, "camera.webcam_index")
        _check(0 < c.width <= 8192 and 0 < c.height <= 8192, "camera.width/height")
        _check(0 < c.fps <= 240, "camera.fps")
        _check(0 < c.detection_fps <= 30, "camera.detection_fps")
        _check(0 <= d.min_mm < d.max_mm <= 65535, "depth.min_mm/max_mm")
        _check(0 < d.delta_mm <= 65535, "depth.delta_mm")
        _check(0 < d.min_area_px <= c.width * c.height, "depth.min_area_px")
        _check(1 <= d.consecutive_frames <= 1000, "depth.consecutive_frames")
        _check(1 <= r.consecutive_frames <= 1000, "rgb.consecutive_frames")
        _check(0 <= d.warmup_frames <= 120 and 0 <= r.warmup_frames <= 1000, "warmup_frames")
        _check(0 < d.learn_rate <= 1, "depth.learn_rate")
        _check(1 <= d.adopt_frames <= 10000, "depth.adopt_frames")
        _check(0 <= d.hold_frames <= 1000 and 0 <= r.hold_frames <= 1000, "hold_frames")
        _check(0 < r.min_area_frac <= 1, "rgb.min_area_frac")
        _check(_roi_ok(d.roi), "depth.roi")
        _check(_roi_ok(r.roi), "rgb.roi")
        _check(a.aggressiveness in (0, 1, 2, 3), "audio.aggressiveness")
        _check(0 <= a.min_rms <= 32768, "audio.min_rms")
        _check(1 <= a.window_frames <= 1000, "audio.window_frames")
        _check(0 < a.ratio <= 1, "audio.ratio")
        sv, al, nt = self.server, self.alerts, self.ntfy
        _check(_api_host_ok(sv.api_host), "server.api_host")
        _check(1024 <= sv.api_port <= 65535 and 1024 <= sv.admin_port <= 65535, "server.port")
        _check(sv.api_port != sv.admin_port, "server.ports must differ")
        _check(1 <= sv.live_fps <= 30, "server.live_fps")
        _check(0 <= al.cooldown_s <= 86400, "alerts.cooldown_s")
        _check(1 <= al.snapshot_keep <= 100000, "alerts.snapshot_keep")
        _check(_ntfy_url_ok(nt.url), "ntfy.url")
        _check(not nt.topic or re.fullmatch(r"[A-Za-z0-9_-]{16,64}", nt.topic) is not None,
               "ntfy.topic")

    def save(self, path=DEFAULT_PATH) -> None:
        """Atomic write: temp file in same dir, fsync, os.replace."""
        self.validate()
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(asdict(self), f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)


RESTART_PREFIXES = ("camera.", "server.", "audio.")  # read once at startup, not hot-appliable


def new_topic() -> str:
    """Fresh unguessable ntfy topic (matches the validator: 16-64 of [A-Za-z0-9_-])."""
    return secrets.token_urlsafe(24)


def bind_ok(host: str) -> bool:
    """Can this machine bind `host` right now? (a bad api_host makes uvicorn sys.exit)"""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind((host, 0))
        return True
    except (OSError, ValueError):
        return False


def port_ok(host: str, port: int) -> bool:
    """Is host:port free to bind right now? (a taken port makes uvicorn sys.exit)"""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind((host, port))
        return True
    except (OSError, ValueError, OverflowError):
        return False


def from_dict(base: Config, data) -> Config:
    """Copy of `base` with `data` merged in. Unknown keys and wrong shapes raise ValueError
    (field path only, never the value). Result is validated; `base` is never mutated."""
    new = copy.deepcopy(base)
    _strict_merge(new, data, "")
    new.validate()
    return new


def _strict_merge(obj, data, path):
    if not isinstance(data, dict):
        raise ValueError(f"invalid config value: {path.rstrip('.') or 'config'} (expected object)")
    known = {f.name for f in fields(obj)}
    for key in data:
        if key not in known:
            raise ValueError(f"unknown config key: {path}{key}")
    for f in fields(obj):
        if f.name not in data:
            continue
        cur, v = getattr(obj, f.name), data[f.name]
        if is_dataclass(cur):
            _strict_merge(cur, v, path + f.name + ".")
        else:
            setattr(obj, f.name, tuple(v) if isinstance(cur, tuple) and isinstance(v, list) else v)


def diff(a: Config, b: Config) -> list[str]:
    """Dotted names of every leaf field whose value differs."""
    out = []
    for sec in fields(a):
        sa, sb = getattr(a, sec.name), getattr(b, sec.name)
        out += [f"{sec.name}.{f.name}" for f in fields(sa)
                if getattr(sa, f.name) != getattr(sb, f.name)]
    return out


def _check(ok: bool, name: str) -> None:
    if not ok:
        raise ValueError(f"invalid config value: {name}")


def _num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _roi_ok(roi) -> bool:
    if not isinstance(roi, tuple) or len(roi) != 4 or not all(_num(v) for v in roi):
        return False
    x0, y0, x1, y1 = roi
    return 0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1


def _api_host_ok(host: str) -> bool:
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address == ipaddress.ip_address("127.0.0.1") or address in ipaddress.ip_network(
        "100.64.0.0/10")


def _ntfy_url_ok(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        if parsed.scheme == "https":
            host = parsed.hostname
            if not host:
                return False
            try:  # an IP literal must be public: no LAN / link-local / loopback targets
                ip = ipaddress.ip_address(host)
            except ValueError:
                return True  # a name; DNS is not resolved here
            return not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_unspecified)
        return parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1")
    except ValueError:
        return False


def _check_types(obj, path="") -> None:
    """Exact types per field: no bool-as-int, no float-as-int, floats finite."""
    for f in fields(obj):
        v, t, name = getattr(obj, f.name), f.type, path + f.name
        if is_dataclass(v):
            _check_types(v, name + ".")
            continue
        if t is bool or t is int:
            ok = type(v) is t
        elif t is float:
            ok = _num(v)
        elif t is str:
            ok = isinstance(v, str)
        elif isinstance(t, types.UnionType):  # str | None
            ok = v is None or isinstance(v, str)
        else:  # roi tuple, content checked in _roi_ok
            ok = isinstance(v, tuple)
        _check(ok, name + " (type)")


def _merge(obj, data):
    """Copy known keys from dict into dataclass instance; ignore the rest."""
    if not isinstance(data, dict):
        return
    for f in fields(obj):
        if f.name not in data:
            continue
        cur = getattr(obj, f.name)
        if is_dataclass(cur):
            _merge(cur, data[f.name])
        else:
            v = data[f.name]
            setattr(obj, f.name, tuple(v) if isinstance(cur, tuple) and isinstance(v, list) else v)


def load(path=DEFAULT_PATH) -> Config:
    cfg = Config()
    path = Path(path)
    if path.exists():
        try:
            _merge(cfg, json.loads(path.read_text(encoding="utf-8")))
        except OSError as e:
            raise ValueError(f"config unreadable: {e}") from e
        except json.JSONDecodeError as e:
            raise ValueError(f"config is not valid JSON: {e}") from e
    cfg.validate()
    return cfg
