# Plan: M3 Monitor loop, event store, phone API, push

**Source PRD**: `.claude/prds/homewatch.prd.md`
**Selected Milestone**: M3
**Complexity**: Large (security trigger: auth, network listener, file paths)

## Summary
Glue M2 detectors into a running monitor, store events, and expose a token-protected API
for the phone (REST + WebSocket + MJPEG live + snapshot) plus ntfy push. Runs with no
camera and no mic (status reports "no camera"/"no mic", no crash). The localhost admin
listener is created here as a stub that only enforces the security boundary; its UI is M4.

## Patterns to Mirror
| Category | Source | Pattern |
|---|---|---|
| Config | `homewatch/config.py` | dataclass sections, `load/save`, ValueError on bad values |
| Detectors | `homewatch/detect_*.py` | plain class, `update(...)` -> result dataclass, `reset()` |
| Hardware | `homewatch/sources.py` | `open_*` returns `None` when absent, never raises |
| Tests | `tests/test_detect_*.py` | pytest, plain asserts, synthetic numpy |

## Files to Change
| File | Action | Why |
|---|---|---|
| `homewatch/config.py` | UPDATE | sections `server` (api_port 8765, admin_port 8766, live_fps 5), `alerts` (armed, cooldown_s, snapshot_keep), `ntfy` (url, topic) |
| `homewatch/events.py` | CREATE | `EventStore`: SQLite `data/events.db` (id, ts ISO-8601 UTC, kind person/voice, source depth/rgb/audio, detail JSON, snapshot filename); list/paginate/prune; snapshots in `data/captures/` with generated names only |
| `homewatch/monitor.py` | CREATE | thread: read frame -> detector -> rising edge + cooldown + armed -> event + snapshot + broadcast + push; keeps latest JPEG for live view; status dict (camera kind, mic, armed, fps) |
| `homewatch/notify.py` | CREATE | ntfy POST via `urllib.request` (stdlib), timeout, failures logged not raised |
| `homewatch/server.py` | CREATE | `api_app` (bearer token, constant-time compare): `GET /api/status`, `GET /api/events`, `GET /api/events/{id}/snapshot`, `GET /api/live.mjpg`, `POST /api/arm`, `WS /api/ws`; `admin_app` stub: Host/Origin localhost check + `GET /admin/health` |
| `homewatch/__main__.py` | CREATE | `python -m homewatch`: load config, ensure token (`data/token`, generated first run, printed once), start monitor + two uvicorn servers (api 0.0.0.0, admin 127.0.0.1) |
| `tests/test_events.py` | CREATE | store round-trip, prune, no path traversal |
| `tests/test_monitor.py` | CREATE | fake source/detector/clock: rising edge, cooldown, disarmed = no event, no-camera status |
| `tests/test_server.py` | CREATE | TestClient: 401 without/wrong token, events list, snapshot 404, WS receives broadcast; admin rejects foreign Host and Origin |
| `tests/test_notify.py` | CREATE | ntfy failure doesn't raise |

## Security rules (trigger -> security-reviewer runs)
- Token: `secrets.token_urlsafe(32)` in `data/token` (gitignored), `secrets.compare_digest`.
- Snapshots served by event id lookup only, never by client path.
- Admin: bound to `127.0.0.1` AND rejects `Host` not localhost/127.0.0.1[:port] and any non-localhost `Origin` (DNS rebinding / CSRF).
- No CORS on API. ntfy topic is secret (random), never logged.
- Phone reaches API over Tailscale (M6). README warns: never port-forward.

## Tasks
1. Config sections + validation (tests first).
2. EventStore (tests first).
3. Notify (tests first).
4. Monitor with injectable source/detector/clock (tests first).
5. Server apps + auth + admin boundary (tests first).
6. `__main__` wiring; smoke: starts with no camera, `/api/status` says no camera, Ctrl+C clean.

## Validation
```
E:\homeWatch\.venv\Scripts\python -m pytest -q --cov=homewatch --cov-report=term-missing
E:\homeWatch\.venv\Scripts\python -m homewatch
```

## Risks
| Risk | Likelihood | Mitigation |
|---|---|---|
| Token leak via logs | Medium | printed once at first run only, never logged |
| Alert flapping spam | Medium | M2 hysteresis + cooldown here |
| Thread/asyncio mixing in WS broadcast | Medium | `loop.call_soon_threadsafe` into per-client asyncio queue |
| MJPEG CPU cost | Low | encode at most `live_fps`, only while a client watches |

## Acceptance
- [ ] Tests pass, coverage >= 80% on new modules
- [ ] Runs with no camera/mic, clean shutdown
- [ ] security-reviewer + codex: no CRITICAL/HIGH open

## Fix round 1 (from security-reviewer + Codex review)
Implementer: Codex. Final check: leader.

HIGH
1. `server.api_host` config, default `127.0.0.1`. Owner sets it to the PC's Tailscale 100.x address. Never `0.0.0.0` by default. README: never port-forward; how to find the Tailscale IP.
2. `monitor.close()`: stop flag, close source so a blocked `read()` returns, join, verify thread stopped (log if not). No use of a closed source from the loop.

MEDIUM
3. Default ports `api_port` 8790, `admin_port` 8791 (8765/8766 collide with another app here).
4. Admin boundary: Host and Origin pinned to `localhost:{admin_port}` / `127.0.0.1:{admin_port}`; unsafe methods (POST/PUT/PATCH/DELETE) require an Origin that matches; reject `Sec-Fetch-Site` other than `same-origin`/`none` when present.
5. MJPEG: max 3 concurrent streams (429 beyond); encode one shared JPEG per new frame. WS: max 8 subscribers; receive loop so dead clients are dropped; accept token via `Authorization: Bearer` header too (query param kept).
6. ntfy: topic empty (off) or >= 16 chars `[A-Za-z0-9_-]`; URL must be https unless host is localhost.
7. `open_audio()` honors `audio.enabled` (default stays True; off => no mic opened).
8. `snapshot_path()`: name must match `^[0-9a-f]{32}\.jpg$` and resolve under `captures/`.
9. `__main__`: all resources (store, monitor, servers) under one cleanup scope; any startup exception closes them. `Hub` clears its loop on lifespan shutdown; publish after shutdown is a no-op.

LOW
10. `armed` guarded by a lock. Query/Path bounds on `before`/`event_id`/`limit`. `Cache-Control: no-store` on snapshot + MJPEG. `server_header=False`. Failed auth logged (client IP only), never the header. Token file shorter than 32 chars => abort with clear error. Snapshot written, then DB insert fails => unlink file; startup sweeps orphan JPEGs. Real worker-thread publish test + closed-loop publish test.

Validation: `E:\homeWatch\.venv\Scripts\python -m pytest -q --cov=homewatch` passes; new behavior has tests.

## Drift
Reviewed by ECC `security-reviewer` + `codex exec -s read-only` (round 1). Fix round 1 implemented by Codex (partial, quota ran out) and an ECC `tdd-guide` subagent; final check by the leader: `187 passed`, coverage 97% (every module >= 90%).

**Verdict: on track, proceed to M4.**

### Matched
Config sections + validation, SQLite event store with generated snapshot names, monitor loop (rising edge + cooldown + armed), ntfy notifier, REST / WS / MJPEG endpoints, bearer token (`compare_digest`), localhost-only admin boundary, no CORS, token and topic never logged.

### Changed (accepted)
| Change | Why |
|---|---|
| Default ports 8790 / 8791 | 8765 / 8766 already used by another program on this PC |
| `server.api_host` default `127.0.0.1`, validated to loopback or Tailscale `100.64.0.0/10` | Review HIGH: `0.0.0.0` plain HTTP exposed token and live view to the LAN |
| `monitor.close()` closes source before join, logs if thread survives | Review HIGH: closed a source still in `read()` |
| Admin Host/Origin pinned to admin port, unsafe methods need matching Origin, `Sec-Fetch-Site` checked | Review MEDIUM (CSRF from other localhost apps) |
| MJPEG cap 3, WS cap 8 + receive loop, Bearer header accepted on WS | Review MEDIUM (DoS, token in URL) |
| ntfy topic 16-64 chars, https unless localhost | Review MEDIUM |
| `audio.enabled` honored; snapshot name regex + path check; single cleanup scope in `__main__`; Hub loop cleared on shutdown | Review MEDIUM |
| `armed` lock, Query/Path bounds, `no-store`, `server_header=False`, auth-failure log (IP only), short-token abort, orphan snapshot sweep | Review LOW |
| JPEG now encoded lazily in `Monitor.live_jpeg()` and cached per frame (subagent had encoded every frame) | Leader check: wasted CPU when nobody watches |
| `--data-dir` also locates `config.json`; `armed` not persisted; `camera` status is `null`/`"starting"`/`"depth"`/`"rgb"` | Implementation detail |

### Deferred
| Item | Where |
|---|---|
| Real `python -m homewatch` run on the default ports and Ctrl+C | M6 (smoke test ran on temp ports with CTRL_BREAK; SIGINT unit-tested) |
| Token file ACL on Windows (`0600` has no effect), token printed to console | M6 hardening (icacls) |
| Plaintext HTTP even over Tailscale (WireGuard already encrypts the tunnel) | Accepted; revisit if LAN access is ever wanted |
| `pip-audit` of dependency pins | M6 before release |
| Codex read-only re-review of fix round | When Codex quota returns |
