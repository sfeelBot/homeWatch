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

## Drift
_(filled after implementation)_
