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
