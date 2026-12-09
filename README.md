# homeWatch

Personal home-security monitor: Intel RealSense D435i + microphone on a Windows PC,
real-time alerts to a personal Android app.

Status: early development. See `.claude/prds/homewatch.prd.md`.

## Layout (planned)
- `homewatch/` – Python monitor + server
- `android/` – Kotlin/Compose app
- `.claude/` – PRD and per-milestone plans with drift reports

## Privacy
Config, captures and secrets live in `data/` and `.env`, both gitignored. Never commit them.

## Network safety
- The API binds to `127.0.0.1` by default. For phone access set `server.api_host` in `data/config.json` to the PC's Tailscale IP (a `100.x.y.z` address; find it with `tailscale ip -4`).
- Never port-forward the API or admin ports on your router.
- The access token is in `data/token` (gitignored). Treat it like a password.
