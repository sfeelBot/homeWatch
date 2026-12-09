# Plan: M1 Repo, PRD, process

**Source PRD**: `.claude/prds/homewatch.prd.md`
**Complexity**: Small

## Files to Change
| File | Action | Why |
|---|---|---|
| `.gitignore` | CREATE | Block secrets, config, house media (public repo) |
| `README.md` | CREATE | Entry doc |
| `LICENSE` | CREATE | MIT, public repo |
| `.claude/prds/homewatch.prd.md` | CREATE | Milestones + locked decisions |

## Tasks
1. Local repo `E:\homeWatch`, author = sfeelBot noreply email (no personal email in public history).
2. `gh repo create sfeelBot/homeWatch --public`, push `main`.

## Validation
```
git log --format='%an <%ae>'   # only noreply
gh repo view sfeelBot/homeWatch --json visibility
```

## Drift
- Matched: all files and tasks.
- Changed: PRD updated mid-milestone: microphone is optional (user has none). Audio detection disabled when no input device; depth-only works on its own.
