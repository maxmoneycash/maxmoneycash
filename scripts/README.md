# How the README stats stay fresh

GitHub Actions takes one public commits.sh snapshot per render. The header,
receipt, token dashboard and Wrapped card share its all-time counts and list
value. The renderer applies `data/value_baseline.json` once for the adjusted
value. Each receipt shows the report time and the separate agent scan time.

Turbo Tokens supplies the agent, model and period breakdowns from
`data/tokens.json`. The public totals never feed back into that file. If the
public report is unavailable, the workflow stops before publishing so the
last successfully rendered cards stay in place.

The renderer commits changed assets first, then points the header, desktop
and mobile receipts, Wrapped SVG and PNG download at that commit. Both
commits go to GitHub in one push. A new query string alone can fetch old
bytes while the raw `main` URL is cached. The live commits.sh badges keep
their run-specific query strings.

If another scan or script change reaches GitHub first, its workflow
publishes the newer render. The publisher never rebases a stamped link.
An unrelated concurrent edit leaves the remote untouched and reports a
failed publication. The next scheduled render can use the updated README.

| Layer | Trigger | Covers |
|---|---|---|
| **Per-session hook** | Claude Code `SessionEnd` | Updates right after each coding session — the work you just did |
| **launchd interval** | every 15 minutes on this Mac | Runs the collector, which can skip a push when little has changed |
| **Freshness guard** | inside `readme.yml` | Opens a GitHub issue if `tokens.json` goes >8h stale |

## Keeping the agent totals on the same scan

For Claude, Codex, Droid, Kimi, OpenCode and Muse the collector reuses the
local monthly report when every agent row includes model detail. It checks
the token categories and costs per model across agents against the month.
A conflicting breakdown stops publication. This keeps activity that arrives
during the daily scan out of the earlier agent totals until the next run.

Older readers that omit model detail keep their standalone scans. The
collector still checks agents missing from the monthly report separately.
If a new agent starts recording tokens after a complete monthly scan,
publication waits for a matching scan. Cloud data, older readers and
historical recovery estimates can differ from the local monthly snapshot.

## Choosing the local scanner

The collector checks installed Turbo Tokens versions in the user's local
bin directory, both Homebrew locations and the commits.sh Mac app. It
uses the newest stable version for the whole run. Equal versions keep
that search order. Set `CCUSAGE` to pin a different executable or command.

An unreadable version gets a warning. If all installed readers fail the
version check, the scan stops before publication. The existing ccusage
fallback still applies when no native executable is installed.

OpenRouter, Grokbot, T3 Code and Antigravity counts come from the same monthly scan
as the overall total. The receipt labels those rows separately. They
also take part in the existing check for lost agent history. A supplied
model breakdown must reconcile with its agent. A drop in an OpenRouter or
Grokbot month's recorded charges stops publication, even when the missing
receipts contain no tokens.

## Sleep and wake

The collector records the start of its first monthly read as `generated_at`.
A laptop can hibernate while a reader is running and wake up hours later
with a successful exit code. For readers run by `run_scan` and the Cursor
fetch, a result over the configured deadline follows the timeout fallback.
The elapsed time check uses whole seconds.
An expired monthly scan leaves the last accepted ledger in place.

The builder rejects explicit scan start times more than two hours old or
more than five minutes in the future. For standalone rebuilds without
`--scan-start`, it uses the modification time of the monthly export.
Copying or editing that file can change its timestamp.
Reconciliation checks the time again before looking up the credential and
before sending an adjustment. A comparison that took over 90 seconds or
crossed a backwards clock change is discarded. The next normal run retries.

Standalone exports can have empty reports for agents that were never used.
Reconciliation skips those rows, retains explicit zero counts and refuses
to send a populated report that is missing its token total.

## Checking price changes

The collector keeps the scanner's positive quotes. For usage without a
quote, it checks the model rate in `model_pricing.py` first, then the family
estimate. Token counts are independent of the rates. List value estimates
what the usage would cost at API rates and can change after a scanner update.

Before replacing the ledger, the collector warns when a model first uses a
family estimate or has usage with no known price. It also compares each model
and month with the previous ledger. A change over half a cent triggers a
warning if the token counts are identical, or if the estimate fell while
every token category held steady or grew. A separate check catches drops
in all-time value while the total token count holds steady or grows, even
if model names changed.

By default warnings go to stderr and collection continues. Set
`TOKENSTATS_STRICT_PRICING=1` to keep the existing ledger on any warning.
Use `TOKENSTATS_AUDIT_DIR` outside the checkout to retain the candidate for
review without publishing. To compare two files offline, run

```bash
python3 scripts/check_pricing.py --strict data/tokens.json /path/to/candidate.json
```

To include gaps that already existed in earlier scans, check one ledger offline.

```bash
python3 scripts/check_pricing.py --coverage data/tokens.json
```

This prints aggregate counts without model names. Add `--strict` to exit 1
if any monthly model row has usage but no recorded cost or known rate.
Recognized free models are excluded. The count only covers rows with a
model ID and a list value. It cannot recover missing model splits or isolate
unpriced tokens mixed into a row that has a positive quote.

For older Antigravity reports, the audit also estimates the portion that
can now be priced. It uses only exact IDs matched to labels in generator
and step metadata. It keeps every saved zero visible until a new ledger
actually includes the estimate. Rebuilds preserve recorded quotes, apply
rates only to unquoted usage and select the Gemini 3.8 Flash price by UTC
usage month. The collector corrects each machine before merging its model
rows. Identical agent counters leave the original unified snapshot intact. If an older scanner already combined sources, the collector
can only use the aggregate.

A failed local monthly or per-agent scan stops publication even when the
combined count grew. The collector also rejects blank reports and checks
that each active native agent returned usage before adding cloud sources.
It reuses each native Codex and Kimi report for its corrected totals.
The existing daily carry-forward and optional cloud cache paths are unchanged.

For newly priced subscription rows the audit reports the standard API
equivalent separately. It uses [Meta's Ember 1.1 rates](https://dev.meta.ai/docs/pricing-rate-limits)
and [Grok's Composer 2.5 Fast rates](https://docs.grok.com/build/agents-window/models/cursor-composer-2-5).
[OpenCode lists Big Pickle as free](https://opencode.ai/docs/console/models).
[Meta lists Wonder Full](https://dev.meta.ai/products/meta-model-api) without
a per-token rate, so it stays unpriced.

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

## Records and the header card

The ledger's daily rows cover 35 days. `daily_records.py` keeps the current
streak's first day and the all-time busiest day in `records`, carried from
the previous ledger on every run (first run: `data/daily_records_seed.json`).
The token-ops RECORDS rows read them, so the streak keeps counting past five
weeks.

The header card's OS, Shell, Agents, CPU and GPU rows come from the ledger:
`host` (the Mac that ran the scan), agents with usage in the last 30 days,
and the two agents with the most tokens all-time with their share of the
newest month. Model families and labels come from `model_names.py`, a port
of commits.sh's card code that `test_model_names.py` checks name by name.
