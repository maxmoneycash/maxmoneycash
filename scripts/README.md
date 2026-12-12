# How the README stats stay fresh

GitHub Actions takes one public commits.sh snapshot per render. The header,
receipt, token dashboard and Wrapped card share its all-time counts and list
value. The renderer applies `data/value_baseline.json` once for the adjusted
value. Each receipt shows the report time and the separate agent scan time.

Turbo Tokens supplies the agent, model and period breakdowns from
`data/tokens.json`. The public totals never feed back into that file. If the
public report is unavailable, the workflow stops before publishing so the
last successfully rendered cards stay in place.

| Layer | Trigger | Covers |
|---|---|---|
| **Per-session hook** | Claude Code `SessionEnd` | Updates right after each coding session — the work you just did |
| **launchd interval** | every 15 minutes on this Mac | Runs the collector, which can skip a push when little has changed |
| **Freshness guard** | inside `readme.yml` | Opens a GitHub issue if `tokens.json` goes >8h stale |

## One-time setup on the Mac

```bash
bash scripts/install_launchd.sh     # interval + wake/boot catch-up
bash scripts/install_claude_hook.sh # per-session updates, every repo
```

- `install_launchd.sh` — see `scripts/launchd/README.md`.
- `install_claude_hook.sh` — adds the `SessionEnd` hook to `~/.claude/settings.json`
  so **every** Claude Code session (in any repo) refreshes stats. This repo also
  ships a per-repo hook in `.claude/settings.json`, so sessions opened here work
  even without the global install.

## The hook (`claude_session_hook.sh`)

Fires after a session ends and detaches a background worker that runs the
collector. It is guarded to no-op unless it's the owner's clone on macOS with
`bun` available, so it's safe in cloud sessions, forks, and other machines. A
mkdir lock prevents overlapping sessions from stacking pushes. Logs to
`~/Library/Logs/tokenstats.log` (same log as launchd).
