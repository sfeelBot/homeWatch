# Plan: M4 Localhost settings page

**Source PRD**: `.claude/prds/homewatch.prd.md`
**Selected Milestone**: M4
**Complexity**: Large (security triggers: config write, admin auth boundary, file paths, secrets display)
**Implementer**: Claude subagent (needs design skills). **Reviewers**: security (ECC skills + agent), Codex (code only, when quota returns). **Final check**: leader.

## Summary
A single-page UI at `http://localhost:8791/` to view live preview, draw the detection zone, tune
thresholds, arm/disarm, set notifications, and pair the phone. Vanilla HTML/CSS/JS served by the
admin app, no build step, no CDN. Korean copy. Must not look AI-generated (design gate below).

## Patterns to Mirror
| Category | Source | Pattern |
|---|---|---|
| Admin boundary | `homewatch/server.py` `make_admin_app` | Host/Origin/Sec-Fetch middleware; extend, do not replace |
| Config | `homewatch/config.py` | strict `_check_types`, `_merge`, `load/save`; reuse, no second validator |
| Streams | `homewatch/server.py` `_limited_frames` | stream cap + `no-store` |
| Tests | `tests/test_server.py` | FastAPI TestClient |

## Wireframe (leader's sketch; Drift compares the screenshot to this)
```
┌ homeWatch ───────────────────────────── ● 감시 중   [해제] ┐
│ ┌ 라이브 ──────────────────────────┐ ┌ 상태 ────────────┐ │
│ │  (preview, drag to draw 감지 구역) │ │ 카메라 depth 30fps│ │
│ │                                  │ │ 마이크  없음      │ │
│ └──────────────────────────────────┘ │ 폰 API  127.0.0.1 │ │
│  [구역 초기화] [배경 다시 학습 (10초)]  └──────────────────┘ │
├ 감지 ─────────────────────────────────────────────────────┤
│ 최소 크기 ▭  거리 범위 ▭~▭  민감도(delta) ▭  연속 프레임 ▭   │
├ 알림 ─────────────────────────────────────────────────────┤
│ 쿨다운 ▭초   푸시 주소 ▭   푸시 토픽 ●●●●●● [새로 만들기]     │
├ 폰 연결 ──────────────────────────────────────────────────┤
│ API 주소 http://…:8790   토큰 [보기] [복사]                  │
├ 최근 이벤트 ───────────────────────────────────────────────┤
│ 18:42 사람(depth) [snapshot] …                              │
└ 저장 시 "재시작 필요" 항목은 따로 표시 ─────────────────────┘
```

## Endpoints (all behind the existing Host/Origin/Sec-Fetch middleware)
| Route | Purpose |
|---|---|
| `GET /` + `/static/*` | page, css, js (packaged files; no directory listing, no path escape) |
| `GET /admin/config` | config JSON, `ntfy.topic` masked, never the API token |
| `PUT /admin/config` | validate with existing merge/validation, `save()`, return `{applied, restart_required}`; 400 + field path on `ValueError` |
| `POST /admin/arm` | runtime arm only; UI labels it separate from startup `alerts.armed` |
| `POST /admin/relearn` | explicit background relearn (countdown in UI) |
| `GET /admin/live.mjpg` | preview for ROI drawing; same stream cap |
| `GET /admin/pairing` | API URL + token, hidden in UI until clicked |
| `POST /admin/ntfy/topic` | server generates the topic (>=16 chars) |
| `GET /admin/events` | recent events for the list |

## Apply semantics (the background model is the trap)
- **Hot apply:** depth/rgb thresholds and ROI, `alerts.*`, `ntfy.*` (rebuild `Notifier`).
  Detectors read `self.cfg` on every frame, so swapping the section object is enough.
- **Restart required:** `camera.*`, `server.*`, `audio.enabled/device`, `live_fps`.
- **Never** rebuild or `reset()` detectors on save (warmup would learn the person tuning the page as background).
  Relearn only via the explicit button.
- Build a new `Config`, validate, save, then swap references. Never mutate the live object from the request thread field by field.

## Don't let the page brick the process
Verified: uvicorn calls `sys.exit(STARTUP_FAILURE)` when a bind fails (`server.py:118,192`).
- **On PUT:** bind-test a new `api_host` with `socket.bind((host, 0))`; reject if the address is not assigned. Not in `config.load()` (boot must not depend on network state).
- **At startup:** if the API server fails to bind, keep monitor + admin running and report `api: down` in status. Catch `SystemExit` around the API server task only.

## Security gate (user request: take security seriously, use the security skills)
Threat model: other websites in the browser (CSRF, DNS rebinding, clickjacking, XSS), other local web apps/ports, anything on the LAN trying to reach admin, secret leakage into a public repo or browser history.

Controls to build:
1. Admin listener `127.0.0.1` only (already). Host + Origin pinned to the admin port; unsafe methods require a matching Origin (already); extend to all new routes. Test every new route with foreign Host / foreign Origin / `Sec-Fetch-Site: cross-site`.
2. Response headers on every admin response: `Content-Security-Policy: default-src 'self'; img-src 'self' blob: data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, `Cache-Control: no-store` on JSON, `Cross-Origin-Resource-Policy: same-origin`. No inline JS or inline event handlers.
3. Per-process random **admin CSRF token** (belt and braces on top of Origin): embedded in the page, required as `X-Admin-Token` on every non-GET; compare with `secrets.compare_digest`.
4. Rendering: build DOM with `textContent` only; never `innerHTML` with server data (event details, topic, URLs).
5. Secrets: API token only from `/admin/pairing`; masked ntfy topic everywhere else; neither ever logged or in error messages. Static file route cannot serve `data/`.
6. Input hardening: body size limit on PUT, strict `_check_types`, unknown keys reported loudly, ROI values finite and ordered.
7. Never commit: `.gitignore` exception check for admin assets (`git check-ignore -v`); raster images are ignored by default, so use SVG/CSS only.
8. Secret grep of the tree and history (token, topic, home IP) before every push.

Security review (all must be done before M4 is marked done):
- ECC `security-reviewer` agent on the diff.
- Skill `ecc:security-review` checklist, and `ecc:web-perimeter-owasp-2025-audit` for the admin web surface.
- Skill `agent-skills:security-and-hardening`.
- `ecc:security-scan` on the repo config.
- Codex read-only review (code only) when quota returns, batched with the pending M3 fix-round re-review.
- Findings CRITICAL/HIGH fixed before the next milestone.

## Design gate (not "AI-looking")
- Subagent loads `impeccable:impeccable` first and uses it as the single primary design skill (`taste-skill` only for anti-generic checks). No purple-blue gradients, no emoji-as-icons, no generic card grid with identical rounded boxes, no placeholder-ish copy.
- Korean UI, system font stack (Malgun Gothic first), light + dark via `prefers-color-scheme`, keyboard accessible, visible focus, contrast >= 4.5:1.
- Gate: run on temp ports with a temp `--data-dir`; screenshot via chrome-devtools MCP or `webapp-testing`; zero console errors; a PUT round trip lands in `config.json`; `impeccable:impeccable-finish-reviewer` on the result; screenshot sent to the user for the final "AI 티" judgment.

## Files to Change
| File | Action | Why |
|---|---|---|
| `homewatch/admin.py` | CREATE | admin routes, headers, CSRF token, apply logic (keeps `server.py` from growing) |
| `homewatch/admin_static/index.html`, `app.css`, `app.js` | CREATE | the page (SVG/CSS only, no raster) |
| `homewatch/server.py` | UPDATE | `make_admin_app` takes config path, monitor, store, token; middleware reused |
| `homewatch/monitor.py` | UPDATE | `apply(cfg)` hot-swap, `relearn()`, `to_thread` JPEG encode, api status |
| `homewatch/config.py` | UPDATE | `Config` swap helpers, topic generator, bind test helper |
| `homewatch/__main__.py` | UPDATE | wire admin, tolerate API bind failure |
| `pyproject.toml` | UPDATE | package data for `admin_static` |
| `tests/test_admin.py` | CREATE | routes, CSRF, headers, masking, 400 on ValueError, `_bg` untouched on threshold change, foreign Origin 403 |
| `tests/test_monitor.py` | UPDATE | lazy JPEG: same frame = one encode, new frame = re-encode |

## Validation
```
E:\homeWatch\.venv\Scripts\python -m pytest -q --cov=homewatch --cov-report=term-missing
python -m homewatch --data-dir <temp>   # temp ports; open page; PUT round trip; screenshot
```

## Risks
| Risk | Likelihood | Mitigation |
|---|---|---|
| Settings save re-learns background with the user in view | High if naive | no reset on save; explicit relearn button |
| Bad `api_host` kills the whole process | High | bind test on PUT, `SystemExit` guard at startup |
| XSS / CSRF against the admin page | Medium | CSP, `textContent`, Origin + CSRF token |
| Generic AI-looking UI | Medium | impeccable + finish-reviewer + user screenshot judgment |
| Raster asset silently not committed | Medium | SVG/CSS only, `git check-ignore -v` |

## Acceptance
- [ ] Tests pass, coverage >= 80% on new/changed modules
- [ ] Every security control above has a test or a recorded manual check
- [ ] Security reviews done, no CRITICAL/HIGH open
- [ ] Screenshot reviewed by the user

## Fix round 1 (security-reviewer + impeccable finish-reviewer)
Leader decisions on the security findings:
- **S1 (any local process can scrape the CSRF token from `GET /`): ACCEPTED, documented.** Single-user PC assumption; browser attackers are blocked. Write it in README "Network safety" and the PRD. Do not add a cookie/launch-URL scheme.
- **S2 ntfy.url exfiltration:** if `ntfy.url` host changes in a PUT, the topic is cleared (UI warns, user must re-issue a topic). Reject https URLs whose host is an IP literal that is private, link-local or loopback.
- **S3 stream slot leak (admin AND M3 API):** acquire the slot inside the generator, or release via `BackgroundTask`; test an aborted-before-start request frees the slot.
- **S4:** bind-test `server.admin_port` and `server.api_port` on PUT when they change.
- **S5:** `/admin/live.mjpg` requires `Sec-Fetch-Site` same-origin or none (reject when absent too).
- **S6:** outer middleware wraps `call_next`; unhandled exceptions return a 500 JSON that still carries `ADMIN_HEADERS`.
- **S7:** `declared.isascii() and declared.isdigit()`.
- **S8:** CSP: drop `blob:`, add `object-src 'none'; script-src 'self'`.
- **S9:** `monitor.apply()` before swapping `state.saved`; roll back the file on failure; return a real error message.
- **S10:** revealed secrets auto-hide after 30 s and on `visibilitychange`.
- **S11:** `/admin/relearn` rejects within 30 s of the last one (429).

Design fixes (all from the finish-reviewer, items 1-8):
1. Move `.savebar` out of the form to the end of `<body>`; save button gets `form="form"`; inner wrapper max-width 1120px; drop `main` bottom padding; `html{scroll-padding-bottom:72px}`.
2. Korean line breaking: `body{word-break:keep-all;overflow-wrap:break-word}`, `text-wrap:pretty` on hints; `output{word-break:break-all}` only on `#pair-url,#pair-token,#pair-ntfy`; `.sec-head p` max-width ~30ch.
3. Live preview: hide the broken `<img>` on error and show 카메라 신호 없음; click without drag restores the value from pointerdown (not the saved config); handle `pointercancel`/`lostpointercapture`; ignore non-primary buttons; `--roi` amber `#f5a524` in both themes; flag invalid ROI inputs (`left>=right`, `top>=bottom`) with `aria-invalid`; hint says the box is a live preview until saved.
4. Field grid: inputs bottom-aligned (`.f input{margin-top:auto}`); split 감지 into 깊이 카메라 / 일반 카메라 sub-groups with a small legend; units as suffix spans, shorter labels.
5. Korean error text: map `data-path` -> label; "저장하지 못했습니다. '민감도' 값을 확인하세요."; same for the restart list; exact `field === el.dataset.path` match (`*.roi` -> ROI inputs); focus first invalid field, `aria-describedby="save-msg"`.
6. Type scale: `html{font-size:15px}`, scale 0.9333 / 1 / 1.133 / 1.333rem, labels/hints >= 14px, 4/8-based spacing tokens.
7. `.btn:hover` visible in dark mode (`color-mix(in srgb, var(--ink) 8%, transparent)`).
8. Right column: move relearn button + message under the status list; no filler.
Also check at runtime that 폰 API 주소 ("API 주소 -") populates.

Gate: tests green; re-screenshot light + dark (viewport, not full-page, so the sticky bar is judged correctly) and confirm 0 console errors; leader re-runs finish-reviewer; screenshot sent to the user.

## Drift
Reviewed by ECC `security-reviewer`, `impeccable-finish-reviewer`; fix round 1 applied by a Claude subagent. Final check by the leader: **259 passed**, coverage 97% (every module >= 90%), tracked-file secret scan clean, viewport screenshots (light, dark, 390px) checked, live-server WebSocket check passed.

**Verdict: on track, proceed to M5.** Codex re-review of M3 + M4 is still pending (quota).

### Matched
Endpoints, hot-apply vs restart-required, no detector reset on save, bind safety (`api: down`, `SystemExit` caught only for the API server), controls 1-8, wireframe sections.

### Changed (accepted)
| Change | Why |
|---|---|
| Added `GET /admin/status`, `GET /admin/events` shows "스냅샷 있음" text only (no admin snapshot route) | Status panel needs it; avoid new surface |
| `GET /admin/pairing` needs `X-Admin-Token` and also returns ntfy URL + topic | User must see the topic once to subscribe |
| `PUT /admin/config`: `********` = keep topic; unknown keys -> 400; audio.* all restart-required | Safer merge semantics |
| `make_admin_app(admin_port, config_path, monitor, store, token, running)` | Needs the live objects; no monitor = boundary only |
| ntfy host change clears the inherited topic; private/loopback/link-local https IPs rejected | Review S2 (topic exfiltration) |
| Stream slots released in `SlotResponse` (admin and M3 API) | Review S3 leak |
| Bind test for `api_port` / `admin_port` on change; relearn 429 within 30 s; CSP without `blob:` + `object-src 'none'` | Review S4, S11, S8 |
| Admin CSRF token readable by any local process (**accepted**, documented in README + PRD) | Single-user PC assumption |
| **`websockets` added to dependencies** | **Found by the leader:** uvicorn cannot serve `/api/ws` without a WebSocket library; TestClient does not go through uvicorn so 259 green tests missed it. A live client now connects (good token, Bearer header), rejects a bad token, caps at 8, and frees slots. Guard test added |
| `test_ws_limits_subscribers_to_eight` replaced by a `Hub` unit test | The TestClient version hung on Windows in ~65% of runs (anyio portal teardown with 9 sockets); `test_server.py` is now 10/10 stable |
| `ws()` receive loop returns on `websocket.disconnect` | Avoid a second `receive()` after disconnect |
| Design: save bar moved out of the form, Korean `keep-all`, grouped depth/2D fields, Korean error text, amber ROI, type scale, hover state | Finish-reviewer items 1-8 |

### Deferred
| Item | Where |
|---|---|
| Codex read-only re-review of M3 + M4 fix rounds | When Codex quota returns (`codex exec --ignore-user-config -m gpt-5.6-sol ...`) |
| Real depth preview (colorized depth) with a D435i attached | M6 |
| User judgment on the screenshot ("AI 티") | After this commit; screenshots sent to the user |
| Admin Sec-Fetch handling on browsers without the header (GET) | LOW, accepted; live route already requires it |
