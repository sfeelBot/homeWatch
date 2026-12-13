"""Frame/audio loop: detectors -> rising edge + cooldown + armed -> event, snapshot, push."""
import logging
import math
import threading
import time
import uuid
from collections import deque
from contextlib import contextmanager
from dataclasses import replace

import cv2

from . import camera
from .camera import CameraOwner, choice_for, frame_size, select_choice, selector
from .config import Config
from .detect_audio import make_voice_detector
from .detect_depth import DepthDetector
from .detect_rgb import DEFAULT_HISTORY, RgbDetector
from .notify import Notifier
from .sources import open_camera, open_mic

log = logging.getLogger(__name__)
STORE_RETRY_SECONDS = 5
TIMING_REFERENCE_FPS = 30
CAMERA_COOLDOWN = 5
VOICE_HANDOFF_SUPPRESSION = 2.0
MIC_POLL_SECONDS = 0.05


class CameraTransition:
    def __init__(self, request_id, target):
        self.status = dict(request_id=request_id, target=target, state="switching", error=None)
        self.ack = threading.Event()
        self.result = None


def _detector_timing(cfg, fps):
    """Translate persisted 30 fps settings into the detector's frame units."""
    def count(frames, minimum=1):
        return max(minimum, round(frames * fps / TIMING_REFERENCE_FPS)) if frames else 0

    def common(section):
        return dict(warmup_frames=count(section.warmup_frames),
                    consecutive_frames=count(section.consecutive_frames,
                                             min(2, section.consecutive_frames)),
                    hold_frames=count(section.hold_frames))

    depth = replace(cfg.depth, **common(cfg.depth), adopt_frames=count(cfg.depth.adopt_frames),
                    learn_rate=1 - (1 - cfg.depth.learn_rate) ** (TIMING_REFERENCE_FPS / fps))
    return depth, replace(cfg.rgb, **common(cfg.rgb))


def open_audio(cfg):
    """-> (voice_detector, mic) or (None, None); audio-off is logged exactly once."""
    if not cfg.enabled:
        log.info("audio off (disabled by config)")
        return None, None
    voice = make_voice_detector(cfg)
    mic = open_mic(cfg.device) if voice else None
    if voice is None or mic is None:
        log.info("audio off (voice detector or microphone unavailable)")
        return None, None
    return voice, mic


def to_jpeg(depth, bgr, max_mm=6000):
    """JPEG of the color frame, else a colorized depth frame. None if neither/failed."""
    img = bgr
    if img is None and depth is not None:
        img = cv2.applyColorMap(cv2.convertScaleAbs(depth, alpha=255.0 / max_mm), cv2.COLORMAP_JET)
    if img is None:
        return None
    ok, buf = cv2.imencode(".jpg", img)
    return buf.tobytes() if ok else None


class ArmConflict(Exception):
    pass


class CameraBusy(Exception):
    pass


class Monitor:
    def __init__(self, cfg: Config, store, source=None, voice=None, mic=None,
                 depth_det=None, rgb_det=None, notifier=None, on_event=None,
                 clock=time.monotonic, camera_opener=None):
        self.cfg, self.store = cfg, store
        self._camera_opener = camera_opener if camera_opener is not None else open_camera
        self._voice, self._mic = voice, mic
        self._mic_failed = False
        self._mic_thread = None
        self._audio = deque(maxlen=20)
        self._last_mic_poll = float("-inf")
        self._suppress_voice_until = float("-inf")
        self._detection_fps = cfg.camera.detection_fps
        depth_cfg, rgb_cfg = _detector_timing(cfg, self._detection_fps)
        self._depth = depth_det or DepthDetector(depth_cfg)
        self._rgb = rgb_det or RgbDetector(rgb_cfg, history=round(
            DEFAULT_HISTORY * self._detection_fps / TIMING_REFERENCE_FPS))
        self._notifier, self._on_event, self._clock = notifier, on_event, clock
        self._armed_lock = threading.Lock()
        self._generation = 0
        self._owner = (CameraOwner(cfg.camera, 0, self, source=source) if source is not None else None)
        self._candidate = None
        self._transition = None  # non-null while detection is gated
        self._camera_terminal = dict(request_id=None, target=None, state="idle", error=None)
        self._camera_started = float("-inf")
        self._swap_thread = None
        self.admin_selector_write = False
        self._live_camera = cfg.camera
        self._learning = False
        self._started = False
        self._armed = cfg.alerts.armed
        self._arm_rev = 0
        self._instance_id = uuid.uuid4().hex
        self._lease_id = None
        self._lease_deadline = None
        self._lease_operation_id = None
        self._lease_operations = set()
        self._lease_start_operation_id = None
        self._latest = None  # (depth, bgr) of the most recently processed frame
        self._jpeg_cache = (None, None)  # (frame, jpeg)
        self._kind = None  # "depth" | "rgb" once a frame arrived
        self._prev, self._last = {}, {}
        self._edge_reset = 0
        self._store_retry_at = float("-inf")
        self._frames, self._fps, self._fps_t = 0, 0.0, clock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._relearn = threading.Event()
        self.api = "up"  # The CLI reports actual listener state.
        self._thread = None

    def status(self) -> dict:
        with self._armed_lock:
            now = self._clock()
            self._expire_locked(now)
            return self._status_locked(now)

    def _status_locked(self, now):
        kind = None if self._owner is None else (self._kind or "starting")
        operation = self._transition.status if self._transition else self._camera_terminal
        return {"camera": kind, "mic": None if self._mic is None or self._mic_failed else "on",
                "armed": self._armed, "fps": round(self._fps, 1), "api": self.api,
                "instance_id": self._instance_id, "arm_rev": self._arm_rev,
                "lease": self._lease_locked(now),
                "lease_start_operation_id": self._lease_start_operation_id,
                "camera_choice": choice_for(self._live_camera), "camera_switch": dict(operation),
                "learning": self._learning and self._owner is not None}

    def camera_info(self):
        with self._armed_lock:
            choice = choice_for(self._live_camera)
            kind = self._kind if self._owner is not None else None
        shortcuts = ["auto", "realsense", *(f"webcam:{i}" for i in range(4))]
        if choice not in shortcuts:
            shortcuts.append(choice)
        return dict(choice=choice, kind=kind, instance_id=self._instance_id,
                    options=[dict(choice=item, available=self.realsense_available()
                                  if item == "realsense" else None) for item in shortcuts])

    realsense_available = staticmethod(camera.realsense_available)

    @contextmanager
    def reserve_admin_selector(self):
        with self._armed_lock:
            if self._transition is not None:
                raise CameraBusy
            self.admin_selector_write = True
        try:
            yield
        finally:
            with self._armed_lock:
                self.admin_selector_write = False

    def request_camera(self, admin, choice, request_id):
        with self._armed_lock:
            now = self._clock()
            self._expire_locked(now)
            active = self._transition
            for record in (active.status if active else {}, self._camera_terminal):
                if record.get("request_id") == request_id:
                    if record["target"] != choice:
                        return 409, {"error": "request_mismatch"}
                    status = self._status_locked(now)
                    status["camera_switch"] = dict(record)
                    return (202 if record["state"] == "switching" else 200), status
            if active or self.admin_selector_write or self._stop.is_set():
                return 409, {"error": "busy"}
            config = select_choice(admin.running.camera, choice)
            owner = self._owner
            if (owner is not None and owner.thread.is_alive() and not owner.stop.is_set()
                    and now - owner.last_frame <= 5
                    and selector(config) == selector(self._live_camera)
                    and selector(config) == selector(admin.saved.camera)):
                self._camera_terminal = dict(request_id=request_id, target=choice, state="done", error=None)
                return 200, self._status_locked(now)
            elapsed = now - self._camera_started
            if elapsed < CAMERA_COOLDOWN:
                remaining = math.ceil(CAMERA_COOLDOWN - elapsed)
                return 429, {"error": "cooldown", "retry_after_s": remaining}
            transition = self._transition = CameraTransition(request_id, choice)
            self._camera_started = now
            self._swap_thread = threading.Thread(target=self._switch_camera,
                                                 args=(transition, admin, config),
                                                 name="camera-switch", daemon=True)
            self._swap_thread.start()
            self._wake.set()
            return 202, self._status_locked(now)

    def _current_locked(self, transition):
        return not self._stop.is_set() and self._transition is transition

    def _open_owner(self, config, transition=None, *, retry=False):
        modes = ("realsense", "webcam") if config.mode == "auto" else (config.mode,)
        for attempt in range(2 if retry else 1):
            if attempt and self._stop.wait(camera.RETRY_DELAY):
                return None, "timeout"
            for mode in modes:
                with self._armed_lock:
                    if not self._current_locked(transition):
                        return None, "timeout"
                    owner = self._candidate = CameraOwner(replace(config, mode=mode), self._generation,
                                                           self, opener=self._camera_opener)
                    owner.thread.start()
                if not owner.ready.wait(camera.DEADLINE):
                    with self._armed_lock:
                        owner.stop.set()
                        if self._current_locked(transition):
                            self._generation += 1
                    return None, "timeout"
                if self._stop.is_set():
                    return None, "timeout"
                if owner.error is None:
                    return owner, None
                error = owner.error
        return None, error

    def _switch_camera(self, transition, admin, config):
        try:
            self._perform_switch(transition, admin, config)
        except Exception:
            log.error("camera transition failed unexpectedly")
            with self._armed_lock:
                if self._current_locked(transition):
                    if self._candidate is not None:
                        self._candidate.stop.set()
                    self._finish_locked(transition, self._owner, "open_failed", preserve=True)

    def _perform_switch(self, transition, admin, config):
        acknowledged = transition.ack.wait(camera.DEADLINE)
        with self._armed_lock:
            if not self._current_locked(transition):
                return
            old = self._owner
            if not acknowledged:
                self._finish_locked(transition, old, "timeout", preserve=True, learning=self._learning)
                transition.status = transition.result[1]  # visible before the slow loop returns
                return
            self._owner = None
            self._generation += 1
            if old is not None:
                old.stop.set()
            old_size = frame_size(self._latest) if self._latest is not None else None
            old_learning = self._learning
        if old is not None and old.thread.ident is not None:
            old.thread.join(camera.RETIRE_DEADLINE)
            if old.thread.is_alive():
                with self._armed_lock:
                    self._finish_locked(transition, None, "timeout")
                return

        owner, error = self._open_owner(config, transition, retry=True)
        if owner is not None:
            try:
                with admin.lock:
                    with self._armed_lock:
                        if not self._current_locked(transition):
                            return
                    admin.save_camera(config)
                    with self._armed_lock:
                        self._live_camera = admin.running.camera
                        self.cfg = replace(self.cfg, camera=replace(
                            self.cfg.camera, mode=config.mode, webcam_index=config.webcam_index))
                        self._finish_locked(transition, owner, None)
                return
            except Exception:
                error = "save_failed"
                with self._armed_lock:
                    owner.stop.set()
                    if self._current_locked(transition):
                        self._generation += 1
                owner.thread.join(camera.RETIRE_DEADLINE)
                if owner.thread.is_alive():
                    with self._armed_lock:
                        self._finish_locked(transition, None, "timeout")
                    return

        if old is not None and error != "timeout":
            owner, rollback_error = self._open_owner(old.cfg, transition, retry=True)
            if rollback_error == "timeout":
                error = "timeout"
        with self._armed_lock:
            preserve = owner is not None and owner.resolved == old.resolved and owner.size == old_size
            self._finish_locked(transition, owner, error, preserve=preserve, learning=old_learning)

    def _finish_locked(self, transition, owner, error, *, preserve=False, learning=False):
        if self._current_locked(transition):
            status = dict(transition.status, state="failed" if error else "done", error=error)
            transition.result = (owner, status, preserve, learning)
            self._wake.set()

    def _camera_boundary(self):
        with self._armed_lock:
            self._expire_locked(self._clock())
            transition = self._transition
            if transition is None:
                return False
            transition.ack.set()
            result = transition.result
        if result is None:
            return True
        owner, status, preserve, learning = result
        if self._voice is not None:
            self._voice.reset()
        if not preserve:
            self._depth.reset()
            self._rgb.reset()
        elif owner is not self._owner:
            self._depth.reset_edges()
            self._rgb.reset_edges()
        with self._armed_lock:
            if self._current_locked(transition):
                self._reopen_camera_locked(owner, status, preserve, learning)
        return True

    def _reopen_camera_locked(self, owner, status, preserve, learning):
        if owner is not None:
            owner.frames.clear()
            if owner is self._owner:  # ack timed out: invalidate JPEGs while retaining the owner
                self._generation += 1
                owner.generation = self._generation
        self._owner, self._candidate = owner, None
        self._latest, self._jpeg_cache = None, (None, None)
        if owner is None:
            self._kind = None
        elif owner.size is not None:
            self._kind = "depth" if owner.size[0] is not None else "rgb"
        self._frames, self._fps, self._fps_t = 0, 0.0, self._clock()
        self._suppress_voice_until = self._fps_t + VOICE_HANDOFF_SUPPRESSION
        self._audio.clear()
        self._learning = owner is not None and (learning if preserve else True)
        self._reset_edges_locked()
        self._camera_terminal = status
        self._transition = None

    def _lease_locked(self, now):
        if self._lease_deadline is None:
            return None
        return {"lease_id": self._lease_id,
                "expires_in_s": math.ceil(self._lease_deadline - now),
                "operation_id": self._lease_operation_id}

    def _reset_edges_locked(self):
        self._prev.clear()
        self._edge_reset += 1

    def _write_arm_locked(self, armed):
        if armed and not self._armed:
            self._reset_edges_locked()
        self._armed = armed
        self._arm_rev += 1
        self._lease_id = self._lease_deadline = None
        self._lease_operation_id = self._lease_start_operation_id = None
        self._lease_operations.clear()

    def _expire_locked(self, now):
        if self._lease_deadline is not None and now >= self._lease_deadline:
            start_operation_id = self._lease_start_operation_id
            self._write_arm_locked(True)
            self._lease_start_operation_id = start_operation_id

    def _check_baseline_locked(self, instance_id, expected_rev):
        if instance_id != self._instance_id or expected_rev != self._arm_rev:
            raise ArmConflict("stale_baseline")

    def auto_arm(self, instance_id, expected_rev):
        with self._armed_lock:
            now = self._clock()
            self._expire_locked(now)
            self._check_baseline_locked(instance_id, expected_rev)
            self._write_arm_locked(True)
            return self._status_locked(now)

    def lease(self, instance_id, expected_rev, ttl_s, lease_id, operation_id=None,
              expected_operation_id=None):
        with self._armed_lock:
            now = self._clock()
            self._expire_locked(now)
            self._check_baseline_locked(instance_id, expected_rev)
            starting = lease_id is None
            if starting:
                if not self._armed:
                    raise ArmConflict("already_disarmed")
                lease_id = uuid.uuid4().hex
            elif lease_id != self._lease_id:
                raise ArmConflict("inactive_lease")
            elif (operation_id is None or operation_id in self._lease_operations
                  or expected_operation_id != self._lease_operation_id):
                raise ArmConflict("stale_lease_operation")
            deadline = now + ttl_s
            response = {"lease_id": lease_id, "expires_in_s": math.ceil(deadline - now),
                        "operation_id": operation_id, "arm_rev": self._arm_rev + starting}
            if starting:
                self._write_arm_locked(False)
                self._lease_start_operation_id = operation_id
            self._lease_id = lease_id
            self._lease_deadline = deadline
            self._lease_operation_id = operation_id
            if operation_id is not None:
                self._lease_operations.add(operation_id)
            self._wake.set()
            return response

    def apply(self, cfg: Config) -> None:
        """Hot-swap settings. Detectors read their section every frame, so swapping the
        reference is enough; they are never reset (that would relearn the background)."""
        notifier = Notifier(cfg.ntfy.url, cfg.ntfy.topic)  # the only step that can fail: first
        self._depth.cfg, self._rgb.cfg = _detector_timing(cfg, self._detection_fps)
        self._notifier = notifier
        self.cfg = cfg

    def relearn(self) -> None:
        """Ask for a fresh background; the monitor thread does it on its next frame."""
        self._relearn.set()

    @property
    def armed(self):
        with self._armed_lock:
            self._expire_locked(self._clock())
            return self._armed

    @armed.setter
    def armed(self, value):
        with self._armed_lock:
            self._expire_locked(self._clock())
            self._write_arm_locked(bool(value))

    def live_jpeg(self):
        return self.live_frame()[1]

    def live_frame(self, *, admitted_event=False):
        """Return a stamped JPEG so streaming can reject it after an async handoff."""
        with self._armed_lock:
            generation, latest = self._generation, self._latest
            if latest is None or not admitted_event and not self._can_yield_locked(generation):
                return generation, None
            cached_frame, jpeg = self._jpeg_cache
        if jpeg is None or cached_frame is not latest:
            jpeg = to_jpeg(*latest, self.cfg.depth.max_mm)
            with self._armed_lock:
                if not admitted_event and not self._can_yield_locked(generation):
                    return generation, None
                if self._latest is latest:
                    self._jpeg_cache = (latest, jpeg)
        return generation, jpeg

    def _can_yield_locked(self, generation):
        return (self._generation == generation and self._transition is None
                and not self._stop.is_set())

    def can_yield_frame(self, generation):
        with self._armed_lock:
            return self._can_yield_locked(generation)

    def _read_audio(self):
        if self._mic is None or self._mic_failed:
            return None
        try:
            # This snapshot and read drain all samples available at the snapshot.
            # Only the next batch can be treated as captured after this poll began.
            captured_after = self._last_mic_poll
            self._last_mic_poll = self._clock()
            n = self._mic.read_available
            if n:
                data, _ = self._mic.read(n)
                return captured_after, bytes(data)
        except Exception:
            with self._armed_lock:
                self._mic_failed = True
            log.warning("audio off (microphone read failed)")
        return None

    def _run_mic(self):
        try:
            while not self._stop.is_set() and not self._mic_failed:
                chunk = self._read_audio()
                if chunk is not None:
                    with self._armed_lock:
                        if (self._transition is None and not self._stop.is_set()
                                and chunk[0] >= self._suppress_voice_until):
                            self._audio.append(chunk)
                            self._wake.set()
                self._stop.wait(MIC_POLL_SECONDS)
            self._stop.wait()
        finally:
            self._close_mic()

    def step(self) -> bool:
        """Process the oldest queued frame and any available audio."""
        if self._stop.is_set() or self._camera_boundary():
            return False
        owner = self._owner
        if owner is not None and not self._started:
            owner._capture_step()
        did = False
        with self._armed_lock:
            frame = owner.frames.popleft() if owner is not None and owner.frames else None
        if frame is not None:
            self._on_frame(*frame, generation=owner.generation)
            did = True
        if self._voice is not None:
            chunk = self._read_audio() if not self._started else None
            with self._armed_lock:
                if self._audio:
                    chunk = self._audio.popleft()
                gated = self._transition is not None or self._stop.is_set()
            if chunk is not None:
                captured_after, data = chunk
                if not gated and captured_after >= self._suppress_voice_until:
                    self._edge("voice", "audio", self._voice.feed(data), {})
                did = True
        return did

    def _on_frame(self, depth, bgr, *, generation=None):
        with self._armed_lock:
            if not self._can_yield_locked(self._generation if generation is None else generation):
                return
            self._latest = (depth, bgr)
            self._kind = "depth" if depth is not None else "rgb"
            now = self._clock()
            self._frames += 1
            if now - self._fps_t >= 1.0:
                self._fps, self._frames, self._fps_t = self._frames / (now - self._fps_t), 0, now
        if self._relearn.is_set():
            self._relearn.clear()
            self._depth.reset()
            self._rgb.reset()
            with self._armed_lock:
                self._reset_edges_locked()
            log.info("background relearn requested")
        if depth is not None:
            r = self._depth.update(depth)
            self._learning = r.learning
            self._edge("person", "depth", r.person, {"area": r.area, "distance_mm": r.distance_mm})
        elif bgr is not None:
            r = self._rgb.update(bgr)
            self._learning = r.learning
            self._edge("person", "rgb", r.person, {"area_frac": round(r.area_frac, 4)})
    def _edge(self, kind, source, active, detail):
        with self._armed_lock:
            now = self._clock()
            self._expire_locked(now)
            if self._transition or self._stop.is_set():
                return
            if kind == "voice" and now < self._suppress_voice_until:
                return
            rising = active and not self._prev.get(kind, False)
            self._prev[kind] = active
            if not rising or not self._armed:
                return
            if now - self._last.get(kind, float("-inf")) < self.cfg.alerts.cooldown_s:
                return
            if now < self._store_retry_at:
                self._prev[kind] = False
                return
            edge_reset = self._edge_reset
        jpeg = self.live_frame(admitted_event=True)[1]
        try:
            ev = self.store.add(kind, source, detail, jpeg, keep=self.cfg.alerts.snapshot_keep)
        except Exception as e:  # noqa: BLE001 - any failed write must leave the detection retryable.
            with self._armed_lock:
                if edge_reset == self._edge_reset:
                    self._prev[kind] = False
            self._store_retry_at = self._clock() + STORE_RETRY_SECONDS
            log.warning("event storage failed (%s); retrying detections in %s seconds",
                        type(e).__name__, STORE_RETRY_SECONDS)
            return
        self._last[kind] = now
        log.info("event %s id=%s", kind, ev["id"])
        if self._on_event:
            self._on_event(ev)
        if self._notifier:
            self._notifier.notify(f"homeWatch: {kind}", f"{kind} detected ({source})")

    def _run(self):
        while not self._stop.is_set():
            self._wake.clear()
            poll = None
            try:
                self.step()
            except Exception:
                log.exception("monitor step failed")
                poll = 1.0
            with self._armed_lock:
                owner = self._owner
                if self._transition is None and (self._audio or (owner is not None and owner.frames)):
                    continue
                now = self._clock()
                self._expire_locked(now)
                if self._lease_deadline is not None:
                    lease_wait = self._lease_deadline - now
                    poll = lease_wait if poll is None else min(poll, lease_wait)
            if self._stop.is_set():
                break
            self._wake.wait(poll)

    def start(self, *, open_configured=False):
        self._started = True
        if open_configured:
            owner, error = self._open_owner(self._live_camera)
            with self._armed_lock:
                if not self._stop.is_set():
                    self._owner = owner
                    self._candidate = None
                    self._learning = owner is not None
            if error:
                log.info("no camera, running without video (%s)", error)
        with self._armed_lock:
            if self._stop.is_set():
                return
            if self._owner is not None and self._owner.thread.ident is None:
                self._owner.thread.start()
            if self._mic is not None:
                self._mic_thread = threading.Thread(target=self._run_mic, name="microphone", daemon=True)
                self._mic_thread.start()
            self._thread = threading.Thread(target=self._run, name="monitor", daemon=True)
            self._thread.start()

    def close(self):
        with self._armed_lock:
            if self._stop.is_set():
                return
            self._stop.set()
            self._generation += 1
            if self._transition is not None:
                self._transition.ack.set()
                self._transition = None
            owners = (self._owner, self._candidate)
            self._owner = self._candidate = None
            for owner in owners:
                if owner is not None:
                    owner.stop.set()
                    owner.ready.set()
                    owner.frames.clear()
            self._wake.set()
        deadline = time.monotonic() + camera.DEADLINE
        threads = (self._swap_thread, self._thread, self._mic_thread,
                   *(o.thread for o in owners if o is not None))
        for thread in threads:
            if thread is not None and thread.ident is not None:
                thread.join(max(0, deadline - time.monotonic()))
                if thread.is_alive():
                    log.error("%s thread did not stop", thread.name)
        if self._mic_thread is None:
            self._close_mic()

    def _close_mic(self):
        if self._mic is not None:
            try:
                self._mic.stop()
                self._mic.close()
            except Exception:
                log.exception("mic close failed")
