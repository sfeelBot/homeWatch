# PRD: homeWatch

Personal home-security monitor. A Windows PC with an Intel RealSense D435i (depth + RGB)
and a microphone detects a person entering or a human voice, and pushes alerts, snapshots
and a live view to a personal Android app in real time. Single user, not on Google Play.

## Why
Know right away, from anywhere, when someone is in the house while nobody should be.

## Goals
- Detect a person entering (depth-based: robust to lighting, works in the dark).
- Detect human voice (VAD) **if** a microphone is present; otherwise run depth-only, no errors.
- Alert the phone within a few seconds, with snapshot; live view on demand.
- Tune everything (zones, thresholds, arm/disarm, devices) from a localhost web page on the PC.

## Non-goals
- Play Store release, multi-user accounts, cloud recording, face recognition.

## Anti-goals (fail even if it "works")
- House video, tokens, or home IP leaking (repo is **public**).
- Settings page reachable from the network or from a random website (CSRF / DNS rebinding).
- Alert spam that makes the user mute it (pets, curtains, sunlight).

## Locked decisions
| Decision | Choice | Reason |
|---|---|---|
| Camera | Intel RealSense D435i via `pyrealsense2` (depth detection); **any plain 2D webcam must also work** (OpenCV, motion + HOG person confirm). `auto` picks RealSense, else webcam | Detected hardware (VID_8086 PID_0B3A); user requirement |
| Mic | **Optional.** No mic attached now: audio detection off when no input device; depth-only must work alone. Device chosen in settings when one is added | D435i has no microphone; user has none |
| Runtime | Python 3.12 venv | All wheels resolve on 3.12 (`pyrealsense2`, `webrtcvad-wheels`) |
| Server | FastAPI + uvicorn, two listeners | Phone API vs. localhost admin separated |
| Phone API | `127.0.0.1:8790` by default; set `server.api_host` to the PC's Tailscale `100.x` IP for the phone. Bearer token, never port-forwarded. Needs the `websockets` package for `/api/ws` | No LAN exposure; no public exposure |
| Admin UI | `127.0.0.1:8791`, Host/Origin pinned to the admin port, CSRF token on non-GET | Security boundary |
| Assumption | Single-user PC: any local process can read the admin CSRF token from `GET /` (accepted, documented in README "Network safety") | Browser attackers are blocked; local-process defence out of scope |
| Push when app closed | ntfy (private random topic) | No Firebase setup |
| Android | Kotlin + Jetpack Compose, foreground service + WebSocket | Personal sideload via `adb` |
| Config | `data/config.json` (gitignored) | Local only |
| Review | ECC reviewers + `codex exec -s read-only` per milestone | User requirement |

## Delivery Milestones
| # | Milestone | Status | Plan |
|---|---|---|---|
| M1 | Repo, PRD, process | done | `.claude/plans/m1-repo.plan.md` |
| M2 | Detection core (depth + 2D + optional audio), tested on synthetic frames | done | `.claude/plans/m2-detection.plan.md` |
| M3 | Event store, phone API (REST + WebSocket + MJPEG), ntfy push | done | `.claude/plans/m3-server.plan.md` |
| M4 | Localhost settings UI (design skills: impeccable / taste) + security gate | done | `.claude/plans/m4-admin-ui.plan.md` |
| M5 | Android app (Compose) | pending | |
| M6 | Hardware integration (D435i + mic), Tailscale, autostart, hardening | pending | |

## Process (leader + subagents, ECC orch-build-mvp)
Per milestone:
1. Leader writes `.claude/plans/<m>.plan.md` (Files / Tasks / Validation).
2. Implement via `tdd-guide` subagent (tests first).
3. Review: `code-reviewer` + language reviewer (+ `security-reviewer` on triggers) + `codex exec -s read-only`.
4. **Drift check:** compare plan vs `git diff`; append a `## Drift` section (matched / changed / why).
5. Next milestone starts only after Drift is recorded and CRITICAL/HIGH findings are fixed.
