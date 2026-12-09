# Plan: M2 Detection core

**Source PRD**: `.claude/prds/homewatch.prd.md`
**Selected Milestone**: M2
**Complexity**: Medium

## Summary
Pure-logic detectors, no hardware needed. Depth detector finds a person-sized object
that is closer than the learned background. Voice detector is optional (no mic now).
Everything tested on synthetic frames. Camera/mic adapters wrap hardware thinly and fail
soft when the device is absent.

## Patterns to Mirror
None yet (first code in repo). Conventions set here: `snake_case` modules, dataclasses for
config, detectors are plain classes with `update(...)`, `logging` module (no print), pytest
with plain asserts, numpy synthetic fixtures inline.

## Files to Change
| File | Action | Why |
|---|---|---|
| `pyproject.toml` | CREATE | deps + pytest config, Python >=3.12 |
| `homewatch/__init__.py` | CREATE | package |
| `homewatch/config.py` | CREATE | dataclass config, defaults, load/save `data/config.json`, validation, unknown keys ignored |
| `homewatch/detect_depth.py` | CREATE | `DepthDetector.update(depth_mm: np.ndarray[uint16]) -> DepthResult` |
| `homewatch/detect_audio.py` | CREATE | `VoiceDetector.feed(pcm16: bytes) -> bool`, VAD injectable for tests |
| `homewatch/detect_rgb.py` | CREATE | `RgbDetector.update(bgr: np.ndarray) -> RgbResult` for plain 2D webcams |
| `homewatch/sources.py` | CREATE | `open_camera(cfg)`: RealSense (depth+color) if present, else OpenCV webcam (color only), else `None`; `open_mic()` -> `None` when absent |
| `tests/test_detect_rgb.py` | CREATE | synthetic motion / no-motion / person-confirm via injected detector |
| `tests/test_config.py` | CREATE | round-trip, bad values rejected |
| `tests/test_detect_depth.py` | CREATE | synthetic scenes |
| `tests/test_detect_audio.py` | CREATE | silence/noise/voiced, no-mic path |

## Detection design
- Depth: invalid pixels (0) ignored. Background = per-pixel EMA in mm, learned during
  `warmup_frames`, then updated only where no foreground (slow `learn_rate`).
  Foreground = valid & in ROI & in [`min_mm`,`max_mm`] & `bg - depth > delta_mm`.
  Morphological open (cv2) to drop speckle. Largest blob area (connected components)
  >= `min_area_px` for `consecutive_frames` frames => `person=True`. Result carries
  area, bbox, centroid distance mm. ROI = normalized rect (x0,y0,x1,y1).
- RGB (2D-only mode, user request): `cv2.createBackgroundSubtractorMOG2` motion mask in
  ROI (shadows excluded), largest blob >= `min_area_frac` of ROI for `consecutive_frames`
  => candidate; confirm with `cv2.HOGDescriptor_getDefaultPeopleDetector` on the blob bbox
  (confirm function injectable so tests don't depend on HOG). `require_person` setting:
  false = motion alone triggers. No new dependency. Weaker than depth in the dark/light
  changes: documented, tunable.
- `camera.mode`: `auto` (RealSense -> webcam) | `realsense` | `webcam`; `camera.webcam_index`.
  With RealSense, depth detector is primary; RGB not required.
- Voice: 16 kHz mono 30 ms frames, `webrtcvad` aggressiveness 0-3, frame counts only if
  RMS >= `min_rms`; voice=True when voiced ratio in a sliding `window_frames` >= `ratio`.
- Mic absent: `audio.enabled` auto false, monitor logs once, no exceptions.

## Tasks
1. Config — tests first; defaults sane for D435i 848x480.
2. Depth detector — tests: empty room never triggers; person-sized near blob triggers only
   after `consecutive_frames`; small blob (pet/speckle) ignored; blob outside ROI ignored;
   invalid zeros ignored; slow global drift (sunlight/IR noise) absorbed; object that stays
   still is NOT absorbed while foreground (no learn under foreground).
3. Voice detector — tests with injected fake VAD + real webrtcvad on silence/white noise.
4. RGB detector — tests: static scene never triggers; moving large rectangle triggers after
   N frames; tiny motion ignored; `require_person=True` blocks when confirm returns False.
5. Sources — thin adapters, import guarded; unit test only the "device absent => None" path.

## Validation
```
py -3.12 -m venv .venv && .venv\Scripts\pip install -e .[dev]
.venv\Scripts\python -m pytest -q --cov=homewatch --cov-report=term-missing   # >= 80% on detect_*/config
```

## Risks
| Risk | Likelihood | Mitigation |
|---|---|---|
| Synthetic tests too easy vs real D435i noise | High | Tunables in config; real tuning in M6 |
| Static intruder absorbed into background | Medium | No learning under foreground mask |
| cv2/pyrealsense2 import cost in tests | Low | Import guarded in `sources.py` only |

## Acceptance
- [ ] All tasks complete, tests pass, coverage >= 80% on detection + config
- [ ] Runs with no camera and no mic without exceptions

## Drift
Reviewed by ECC `python-reviewer` + `codex exec -s read-only`. Fix round applied. Result: `107 passed`, coverage config/detect_depth/detect_audio 100%, detect_rgb 99%, sources 90%.

**Verdict: on track, proceed to M3.** All planned files, detection design and tasks implemented.

### Matched
- Depth EMA background, ROI, invalid-zero handling, morphology, largest-blob area, consecutive frames, no learning under foreground.
- RGB MOG2 + shadow exclusion + injectable HOG confirm; `camera.mode` auto/realsense/webcam.
- Voice VAD 16 kHz/30 ms, RMS gate, sliding ratio, injectable VAD.
- Hardware imports guarded; absent camera/mic -> `None`.

### Changed (accepted)
| Change | Why |
|---|---|
| `opencv-python-headless<5` pin | 5.x has no `HOGDescriptor` |
| Unknown depth pixels adopt only after `adopt_frames` (60) stable frames | Review HIGH: intruder in a warmup-invalid region was learned in 1 frame |
| Learning-exclusion mask delta/3 + 15x15 dilation; warmup = per-pixel median, blank frames skipped; `reset()` | Review HIGH: marginal body pixels / warmup walkers absorbed |
| `hold_frames` hysteresis (depth + rgb) | Review HIGH: flapping = missed detections + alert spam |
| `require_person` default **False**, HOG on 25%-padded bbox | Review HIGH: HOG path unproven; missed intruder worse than false alert |
| Strict config types/bounds; `make_voice_detector()`; webcam fail-soft + cfg applied; RealSense arrays copied; init cleanup | Review MEDIUM/LOW |
| Extra config knobs (width/height/fps, audio.device, rgb warmup) and extra result fields | Needed by sources / later layers |
| fastapi/uvicorn already in deps | M3 scope leak, harmless |

### Deferred (tracked)
| Item | Where |
|---|---|
| Distance-scaled `min_area_px` (far intruder > ~5 m missed) | M6 tuning on real D435i |
| Static object (delivered box) latches `person` forever | M3 cooldown/re-arm + M6 |
| MOG2 absorbs a person standing still (~17 s) | Known 2D limit (`ponytail:` comment); M6 |
| webrtcvad treats loud broadband noise as voice | M6, when a mic exists |
| Runtime "audio auto-disable, log once" | M3 monitor |
