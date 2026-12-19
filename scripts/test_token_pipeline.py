#!/usr/bin/env python3
import contextlib
import datetime
import hashlib
import importlib.util
import io
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import xml.etree.ElementTree as ET
from collections import defaultdict
from unittest.mock import patch

import update_readme


ROOT = pathlib.Path(__file__).resolve().parent


def load_module(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


codex = load_module("codex_true_usage")
merge = load_module("merge_token_sources")
build = load_module("build_tokens_json")
hermes = load_module("hermes_true_usage")
grok_usage = load_module("grok_true_usage")
common = load_module("common")
accounting = load_module("token_accounting")
baseline = load_module("make_cloud_baseline")
purge = load_module("make_purge_baseline")
reconcile = load_module("reconcile_server")
cursor_usage = load_module("cursor_usage")
audit_guard = load_module("audit_dir_guard")
carry_daily = load_module("carry_daily")
agent_drops = load_module("agent_drops")
heatmaps = load_module("render_heatmaps")

COMPONENT_KEYS = ["inputTokens", "outputTokens", "cacheCreationTokens", "cacheReadTokens"]


def usage_row(values, cost=0.0):
    row = dict(zip(COMPONENT_KEYS, values))
    row["totalTokens"] = sum(values)
    row["cost"] = cost
    return row


def write_scan(directory, usage, daily):
    """Write a collector input dir from {agent: {month: {model: (i, o, cw, cr)}}}.

    Claude rows carry a quoted cost; Codex rows report zero (subscription)."""
    directory.mkdir(parents=True, exist_ok=True)
    cost_of = lambda agent, v: round((v[0] + v[1]) / 1000, 6) if agent == "claude" else 0.0
    months = sorted({m for per_agent in usage.values() for m in per_agent})
    monthly = []
    for month in months:
        breakdowns, agents = [], []
        for agent in sorted(usage):
            for model, v in sorted(usage[agent].get(month, {}).items()):
                breakdowns.append({"modelName": model, **dict(zip(COMPONENT_KEYS, v)),
                                   "cost": cost_of(agent, v)})
                if agent not in agents:
                    agents.append(agent)
        row = {c: sum(b[c] for b in breakdowns) for c in COMPONENT_KEYS}
        monthly.append({
            "agent": "all", "period": month, **row,
            "totalTokens": sum(row.values()),
            "totalCost": sum(b["cost"] for b in breakdowns),
            "modelsUsed": [b["modelName"] for b in breakdowns],
            "modelBreakdowns": breakdowns,
            "metadata": {"agents": agents},
        })
    (directory / "monthly.json").write_text(json.dumps({"monthly": monthly}))
    (directory / "daily.json").write_text(json.dumps({"daily": [
        {"agent": "all", "period": day, **dict(zip(COMPONENT_KEYS, v)),
         "totalTokens": sum(v), "totalCost": 0.0, "modelsUsed": [],
         "modelBreakdowns": [], "metadata": {"agents": []}}
        for day, v in sorted(daily.items())
    ]}))
    empty = {"totals": {}, "monthly": []}
    for agent in ("claude", "codex", "droid", "kimi", "opencode"):
        rows = []
        for month, models in sorted(usage.get(agent, {}).items()):
            comps = {c: sum(dict(zip(COMPONENT_KEYS, v))[c] for v in models.values())
                     for c in COMPONENT_KEYS}
            rows.append({
                "month": month, **comps, "totalTokens": sum(comps.values()),
                "totalCost": sum(cost_of(agent, v) for v in models.values()),
                "models": {m: usage_row(v, cost_of(agent, v)) for m, v in models.items()},
            })
        totals = {c: sum(r[c] for r in rows) for c in COMPONENT_KEYS + ["totalTokens", "totalCost"]}
        doc = {"totals": totals, "monthly": rows} if rows else empty
        (directory / f"agent-{agent}.json").write_text(json.dumps(doc))
    # Under turbotokens the true counters are the counter's own agent reports.
    (directory / "codex-true.json").write_text((directory / "agent-codex.json").read_text())
    (directory / "kimi-true.json").write_text(json.dumps(empty))


def build_ledger(directory, *baselines):
    return json.loads(subprocess.check_output(
        [sys.executable, str(ROOT / "build_tokens_json.py"), str(directory),
         *[str(b) for b in baselines]],
        text=True,
    ))


MISSING = object()


class FakeServer:
    """Stands in for curl: GET /api/usage answers `total`, POST /api/ingest
    accepts the payload. Records every call; the network is never touched."""

    def __init__(self, total, by_model=None):
        self.total = total
        self.by_model = by_model
        self.calls = []

    def __call__(self, args, timeout):
        self.calls.append(list(args))
        if "-X" in args and args[args.index("-X") + 1] == "POST":
            payload = json.loads(args[args.index("--data-binary") + 1])
            return {"reconciled": True, "accepted": {"total": payload["tokens"]["total"]}}
        if self.total is MISSING:
            return {"tokens": {}}
        tokens = {"total": self.total}
        if self.by_model is not None:
            tokens["by_model"] = self.by_model
        return {"tokens": tokens}

    @property
    def posts(self):
        return [c for c in self.calls if "POST" in c]


# Loaded into every python3 the collector starts (PYTHONPATH): records and
# answers curl, `security` and urlopen in-process, so a shell-level test can
# never reach the network or the Keychain even if a guard under test breaks.
# GET answers an absurd production total so that any reconcile that gets past
# its guards would try to POST (and be recorded, not sent).
INTERCEPT = r'''
import json, os, subprocess, urllib.request
_LOG = os.environ["TOKENSTATS_INTERCEPT_LOG"]
_run = subprocess.run
def _record(kind, argv):
    with open(_LOG, "a") as fh:
        fh.write(json.dumps([kind, [a for a in argv if "Bearer" not in a]]) + "\n")
def run(args, *a, **kw):
    argv = [str(x) for x in args] if isinstance(args, (list, tuple)) else [str(args)]
    name = os.path.basename(argv[0])
    if name == "security":
        _record("security", argv[:2])
        return subprocess.CompletedProcess(argv, 0, "test-token\n", "")
    if name == "curl":
        posting = "-X" in argv
        _record("POST" if posting else "GET", argv[-1:] if not posting else ["POST"])
        body = {"reconciled": True, "accepted": {"total": 1}} if posting else {"tokens": {"total": 10 ** 15}}
        return subprocess.CompletedProcess(argv, 0, json.dumps(body), "")
    return _run(args, *a, **kw)
subprocess.run = run
def urlopen(*a, **kw):
    _record("urlopen", [str(a[0])[:60]])
    raise OSError("network blocked by test")
urllib.request.urlopen = urlopen
'''


def stale_ledger(generated_at="2026-10-13T05:49:22Z", total=126_563_586_184):
    comps = dict(zip(COMPONENT_KEYS, (1, 1, 1, total - 3)))
    return {
        "generated_at": generated_at,
        "totals": {**comps, "totalTokens": total, "totalCost": 0.0, "listValueUsd": 0.0},
        "monthly": [{"period": "2026-10", **comps, "totalTokens": total, "totalCost": 0.0,
                     "modelBreakdowns": [{"modelName": "claude-opus-4-8", **comps, "cost": 0.0}]}],
        "daily": [], "agents": {"claude": {"totals": {"totalTokens": total}, "monthly": []}},
        "sources": [], "corrections": {"accountingRevision": build.ACCOUNTING_REVISION},
    }


class CollectorSandbox:
    """A throwaway git repo holding a copy of scripts/ and data/, plus a
    HOME, fake lockf, interceptor and empty agent logs, for running
    collect_tokens.sh end to end without touching anything real."""

    def __init__(self, tmp, ledger):
        self.tmp = pathlib.Path(tmp)
        self.repo = self.tmp / "repo"
        (self.repo / "data").mkdir(parents=True)
        shutil.copytree(ROOT, self.repo / "scripts",
                        ignore=shutil.ignore_patterns("__pycache__", "agent-host", "launchd"))
        for name in ("cloud-baseline.json", "grok-cache.json", "hermes-cache.json",
                     "cursor-cache.json", "local-purge-baseline.json"):
            source = ROOT.parent / "data" / name
            if source.exists():
                shutil.copy(source, self.repo / "data" / name)
        (self.repo / "data" / "tokens.json").write_text(json.dumps(ledger))
        git = ["git", "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        subprocess.run(git[:3] + ["init", "-q"], check=True)
        subprocess.run(git + ["add", "."], check=True)
        subprocess.run(git + ["commit", "-q", "-m", "fixture"], check=True)
        self.home = self.tmp / "home"
        (self.home / "Library" / "Logs").mkdir(parents=True)
        (self.tmp / "tmpdir").mkdir()
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        lockf = self.bin / "lockf"
        lockf.write_text("#!/bin/sh\nexit 0\n")  # macOS-only tool; the lock is not under test
        lockf.chmod(0o755)
        self.site = self.tmp / "site"
        self.site.mkdir()
        (self.site / "sitecustomize.py").write_text(INTERCEPT)
        self.intercept_log = self.tmp / "intercept.log"
        self.intercept_log.write_text("")
        self.grok_home = self.tmp / "grok"
        (self.grok_home / "logs").mkdir(parents=True)

    def run(self, cwd=None, script=None, **env):
        full_env = {
            "PATH": f"{self.bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            "HOME": str(self.home),
            "TMPDIR": str(self.tmp / "tmpdir"),
            "PYTHONPATH": str(self.site),
            "TOKENSTATS_INTERCEPT_LOG": str(self.intercept_log),
            "GROK_HOME": str(self.grok_home),
            "CCUSAGE": "false",            # every scan fails fast
            "TOKENSTATS_OFFLINE": "1",     # no Cursor, no cloud box
            "TOKENSTATS_SCAN_TIMEOUT": "60",
            **env,
        }
        return subprocess.run(
            ["bash", str(script or self.repo / "scripts" / "collect_tokens.sh")],
            cwd=str(cwd or self.tmp), env=full_env, capture_output=True, text=True, timeout=600,
        )

    def intercepted(self):
        return [json.loads(line) for line in self.intercept_log.read_text().splitlines()]

    def digest(self, *names):
        return {n: hashlib.sha256((self.repo / "data" / n).read_bytes()).hexdigest()
                for n in names if (self.repo / "data" / n).exists()}


class TokenPipelineTests(unittest.TestCase):
    def test_commits_report_drives_every_card_without_changing_the_scan(self):
        # The list value and reported cost intentionally differ. The menu bar
        # applies its adjustment to the list value, once.
        report = {
            "handle": "maxmoneycash", "connected": True, "updated": "2026-12-12T22:58:03.978Z",
            "tokens": {"total": 251359387638, "input_total": 2867419721,
                       "output_total": 1143596594, "cache_read_total": 244507239443,
                       "cache_write_total": 2800189308, "cost_usd_total": 177382.03,
                       "list_value_usd_total": 177853.91927851242},
        }
        scan = common.load_tokens()
        original = json.dumps(scan)
        gh = {"user": {"created_at": "2018-02-01T00:00:00Z", "public_repos": 143,
                       "followers": 155}, "stars": 46}
        with patch.object(update_readme.urllib.request, "urlopen",
                          return_value=io.BytesIO(json.dumps(report).encode())) as get:
            snapshot = update_readme.fetch_snapshot(scan)
        get.assert_called_once_with("https://commits.sh/api/usage?handle=maxmoneycash", timeout=15)
        self.assertEqual(common.source_total(snapshot, "local"), common.source_total(scan, "local"))
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / "data").mkdir()
            (root / "data/value_baseline.json").write_text(json.dumps({
                "value": 192000, "calculatedAtSet": 118686.69608380074,
            }))
            with patch("common.ROOT", root), patch("common.ASSETS", root / "assets"):
                update_readme.render_compute(gh, snapshot)
            for name in ("neofetch", "receipt", "token-ops", "tokens-row", "tokens-stack", "wrapped"):
                svg = ET.parse(root / "assets" / f"{name}.svg")
                text = " ".join(svg.getroot().itertext())
                self.assertIn("251,359,387,638", text, name)
                if name != "token-ops":
                    self.assertIn("$251,167", text, name)
                    self.assertIn("2026-12-12 22:58", text, name)
                if name in ("receipt", "tokens-row", "tokens-stack"):
                    self.assertIn("$177,853.92", text)
                    self.assertIn("$251,167.22", text)
                    self.assertIn("244,507,239,443", text)
        self.assertEqual(json.dumps(scan), original)

    def test_bad_commits_report_cannot_replace_the_last_cards(self):
        base = {"handle": "maxmoneycash", "connected": True, "updated": "2026-12-12T22:58:03Z"}
        tokens = {"total": 120, "input_total": 20, "output_total": 10,
                  "cache_read_total": 70, "cache_write_total": 20, "list_value_usd_total": 10}
        for change in ({"handle": "other"}, {"connected": False}, {"updated": "invalid"},
                       {"tokens": {**tokens, "total": True}}, {"tokens": {**tokens, "total": 0}},
                       {"tokens": {**tokens, "list_value_usd_total": float("nan")}},
                       {"tokens": {**tokens, "output_total": -1}},
                       {"tokens": {**tokens, "cache_read_total": 121}}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                update_readme.commits_snapshot({}, {**base, "tokens": tokens, **change})
        with patch.object(update_readme.urllib.request, "urlopen", side_effect=TimeoutError):
            with self.assertRaises(TimeoutError):
                update_readme.fetch_snapshot({})

    def test_placeholder_recovery_conserves_tokens_and_existing_quotes(self):
        month = {"period": "2026-12", "inputTokens": 3_000_000, "totalCost": 7,
                 "modelBreakdowns": [
                     {"modelName": "model_placeholder_m318", "inputTokens": 1_000_000, "cost": 7},
                     {"modelName": "model_placeholder_m318", "inputTokens": 1_000_000, "cost": 0},
                     {"modelName": "gemini-3.8-flash", "inputTokens": 1_000_000, "cost": 0},
                 ]}
        for period, expected in [("2026-12", 8.5), ("2027-01", 10)]:
            priced = build.price_model_breakdowns({**month, "period": period})
            self.assertEqual(sum(r["inputTokens"] for r in priced), 3_000_000)
            self.assertEqual(sum(r["cost"] for r in priced), 7)
            self.assertAlmostEqual(sum(r["listValue"] for r in priced), expected)

    def test_agent_corrections_keep_separate_source_quotes_until_pricing(self):
        for agent, corrected in (("codex", 1_000_000), ("codex", 500_000), ("kimi", 500_000)):
            with self.subTest(agent=agent, corrected=corrected), tempfile.TemporaryDirectory() as tmp:
                directory = pathlib.Path(tmp)
                name = "model_placeholder_m318"
                model = "gpt-6.3-astra" if agent == "codex" else "kimi-k2"
                million = (1_000_000, 0, 0, 0)
                write_scan(directory, {
                    "claude": {"2026-12": {name: million}},
                    "opencode": {"2026-12": {name: million}},
                    agent: {"2026-12": {model: million}},
                }, {})
                true_row = usage_row((corrected, 0, 0, 0))
                (directory / f"{agent}-true.json").write_text(json.dumps({
                    "totals": true_row, "monthly": [
                        {"month": "2026-12", **true_row, "models": {model: true_row}},
                    ],
                }))
                ledger = build_ledger(directory)
                self.assertEqual(ledger["totals"]["totalTokens"], 2_000_000 + corrected)
                rows = {r["modelName"]: r for r in ledger["monthly"][0]["modelBreakdowns"]}
                self.assertEqual(rows[model]["inputTokens"], corrected)
                self.assertEqual(rows[name]["inputTokens"], 2_000_000)
                self.assertEqual(rows[name]["cost"], 1000)
                self.assertAlmostEqual(rows[name]["listValue"], 1000.75)

    def test_correcting_one_source_preserves_other_agents_quote_on_same_model(self):
        for corrected in (1_000_000, 500_000):
            with self.subTest(corrected=corrected), tempfile.TemporaryDirectory() as tmp:
                directory = pathlib.Path(tmp)
                name = "gpt-6.3-astra"
                write_scan(directory, {a: {"2026-12": {name: (1_000_000, 0, 0, 0)}}
                                       for a in ("claude", "codex")}, {})
                true_row = usage_row((corrected, 0, 0, 0))
                (directory / "codex-true.json").write_text(json.dumps({
                    "totals": true_row, "monthly": [
                        {"month": "2026-12", **true_row, "models": {name: true_row}},
                    ],
                }))
                ledger = build_ledger(directory)
                row, = ledger["monthly"][0]["modelBreakdowns"]
                self.assertEqual(row["inputTokens"], 1_000_000 + corrected)
                self.assertEqual(row["cost"], 1000)
                self.assertAlmostEqual(row["listValue"], 1000 + 8 * corrected / 1_000_000)

    def test_identity_correction_keeps_original_unified_month_when_native_agent_advanced(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = pathlib.Path(tmp)
            name = "gpt-6.3-astra"
            write_scan(directory, {"codex": {"2026-12": {name: (1_000_000, 0, 0, 0)}}}, {})
            later = usage_row((1_500_000, 0, 0, 0))
            doc = {"totals": later, "monthly": [{"month": "2026-12", **later, "models": {name: later}}]}
            for path in ("agent-codex.json", "codex-true.json"):
                (directory / path).write_text(json.dumps(doc))
            ledger = build_ledger(directory)
            row, = ledger["monthly"][0]["modelBreakdowns"]
            self.assertEqual(ledger["totals"]["totalTokens"], 1_000_000)
            self.assertEqual(row["inputTokens"], 1_000_000)
            self.assertAlmostEqual(row["listValue"], 8)

    def test_cloud_correction_does_not_scale_local_quote_for_same_agent(self):
        for agent, name, expected in (("codex", "gpt-6.3-astra", 12), ("kimi", "kimi-k2", 8.30)):
            with self.subTest(agent=agent), tempfile.TemporaryDirectory() as tmp:
                local, cloud, merged = [pathlib.Path(tmp) / d for d in ("local", "cloud", "merged")]
                for directory, price, actual in ((local, 8, 1_000_000), (cloud, 0, 500_000)):
                    write_scan(directory, {agent: {"2026-12": {name: (1_000_000, 0, 0, 0)}}}, {})
                    path = directory / "monthly.json"
                    monthly = json.loads(path.read_text())
                    monthly["monthly"][0]["modelBreakdowns"][0]["cost"] = price
                    monthly["monthly"][0]["totalCost"] = price
                    path.write_text(json.dumps(monthly))
                    for filename, count in ((f"agent-{agent}.json", 1_000_000),
                                            (f"{agent}-true.json", actual)):
                        row = usage_row((count, 0, 0, 0), price)
                        (directory / filename).write_text(json.dumps({
                            "totals": row, "monthly": [{"month": "2026-12", **row, "models": {name: row}}],
                        }))
                subprocess.run([sys.executable, str(ROOT / "merge_token_sources.py"), str(merged),
                                f"local:{local}", f"cloud:{cloud}"], check=True, capture_output=True)
                ledger = build_ledger(merged)
                row, = ledger["monthly"][0]["modelBreakdowns"]
                self.assertEqual(ledger["totals"]["totalTokens"], 1_500_000)
                self.assertEqual(row["inputTokens"], 1_500_000)
                self.assertEqual(row["cost"], 8)
                self.assertAlmostEqual(row["listValue"], expected)

    def test_same_model_quote_does_not_swallow_unquoted_source_tokens(self):
        rows = [
            {"modelName": "gpt-6-sol", **usage_row((1_000_000, 0, 0, 0), 2)},
            {"modelName": "GPT-6-SOL", **usage_row((1_000_000, 0, 0, 0))},
        ]
        month = {**usage_row((2_000_000, 0, 0, 0)), "totalCost": 2, "modelBreakdowns": rows}
        priced = build.price_model_breakdowns(month)
        self.assertEqual(len(priced), 1)
        self.assertEqual(priced[0]["cost"], 2)
        self.assertEqual(priced[0]["inputTokens"], 2_000_000)
        self.assertEqual(priced[0]["listValue"], 4)
        month["inputTokens"] = 1_000_000
        capped = build.price_model_breakdowns(month)[0]
        self.assertEqual(capped["inputTokens"], 1_000_000)
        self.assertEqual(capped["listValue"], 3)
        self.assertEqual(rows[1]["inputTokens"], 1_000_000)  # inputs unchanged

    def test_source_value_handles_quote_caps_free_and_unknown_models(self):
        rows = [
            {"modelName": "gpt-6-sol", **usage_row((1_000_000, 0, 0, 0), 9)},
            {"modelName": "private-model", **usage_row((1_000_000, 0, 0, 0))},
            {"modelName": "free-auto", **usage_row((1_000_000, 0, 0, 0))},
        ]
        month = {**usage_row((3_000_000, 0, 0, 0)), "totalCost": 3, "modelBreakdowns": rows}
        priced = {r["modelName"]: r for r in build.price_model_breakdowns(month)}
        self.assertEqual(priced["gpt-6-sol"]["listValue"], 3)
        self.assertEqual(priced["private-model"]["listValue"], 0)
        self.assertEqual(priced["free-auto"]["listValue"], 0)
        month["totalCost"] = 0
        capped = {r["modelName"]: r for r in build.price_model_breakdowns(month)}
        self.assertEqual(capped["gpt-6-sol"]["listValue"], 0)

    def test_pipeline_prices_separate_cursor_and_grok_rows_before_merge(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = pathlib.Path(tmp)
            write_scan(directory, {}, {})
            for filename, cost in (("cursor.json", 2), ("grok-true.json", 0)):
                row = usage_row((1_000_000, 0, 0, 0), cost)
                source = {"monthly": [{"month": "2026-09", **row, "totalCost": cost,
                    "models": {"gpt-6-sol": row}}], "totals": {**row, "totalCost": cost}}
                (directory / filename).write_text(json.dumps(source))
            ledger = build_ledger(directory)
            self.assertEqual(ledger["totals"]["totalTokens"], 2_000_000)
            self.assertEqual(ledger["totals"]["totalCost"], 2)
            self.assertEqual(ledger["totals"]["listValueUsd"], 4)

    def test_readme_keeps_the_july_card_compositions(self):
        readme = (ROOT.parent / "README.md").read_text()
        readme = re.sub(
            r"https://raw\.githubusercontent\.com/maxmoneycash/maxmoneycash/[0-9a-f]{40}/assets/",
            "./assets/", readme,
        )

        for expected in (
            './assets/neofetch.svg',
            'style=pro-classic',
            './assets/tokens-row.svg',
            'assets/tokens-stack.svg',
            './assets/wrapped.svg',
        ):
            self.assertIn(expected, readme)

        for redesigned in (
            'style=profile',
            'style=ledger-row',
            'style=ledger-stack',
            'style=wrapped&',
        ):
            self.assertNotIn(redesigned, readme)

    def test_grok_build_model_timeline_tracks_the_active_recorded_model(self):
        timelines = {"session-a": [
            ("2026-07-08T00:00:00.000Z", "grok-4.20"),
            ("2026-07-08T08:00:00.000Z", "grok-4.5"),
        ]}

        self.assertEqual(
            grok_usage.model_at(
                timelines, "session-a", "2026-07-08T07:59:59.999Z"
            ),
            "grok-4.20",
        )
        self.assertEqual(
            grok_usage.model_at(
                timelines, "session-a", "2026-07-08T08:00:00.000Z"
            ),
            "grok-4.5",
        )
        self.assertEqual(
            grok_usage.model_at(timelines, "missing", "2026-07-08T09:00:00.000Z"),
            "unknown",
        )
        self.assertEqual(
            grok_usage.model_at(
                timelines, "session-a", "2026-07-07T23:59:59.999Z"
            ),
            "unknown",
        )

    def test_grok_build_cache_migration_preserves_total_and_marks_rotated_history(self):
        monthly = {"2026-07": {
            "inputTokens": 20,
            "outputTokens": 10,
            "cacheCreationTokens": 0,
            "cacheReadTokens": 70,
            "totalTokens": 100,
            "calls": 3,
        }}
        records = [{
            "id": "inference-a",
            "month": "2026-07",
            "model": "grok-4.5",
            "usage": {
                "inputTokens": 5,
                "outputTokens": 2,
                "cacheCreationTokens": 0,
                "cacheReadTokens": 28,
                "totalTokens": 35,
            },
        }]

        grok_usage.migrate_legacy_months(monthly, records, {"inference-a"})

        month = monthly["2026-07"]
        self.assertEqual(month["totalTokens"], 100)
        self.assertEqual(month["models"]["grok-4.5"]["totalTokens"], 35)
        self.assertEqual(month["models"]["unknown"]["totalTokens"], 65)
        for component in grok_usage.COMPONENTS + ["totalTokens"]:
            self.assertEqual(
                sum(model[component] for model in month["models"].values()),
                month[component],
            )

    def test_public_calendar_fallback_parses_exact_counts_and_bounds_future_days(self):
        markup = """
        <td data-date="2025-12-31" id="day-0"></td>
        <tool-tip for="day-0">5 contributions on December 31st.</tool-tip>
        <td data-date="2026-07-17" id="day-1"></td>
        <tool-tip for="day-1">1,234 contributions on July 17th.</tool-tip>
        <td data-date="2026-07-18" id="day-2"></td>
        <tool-tip for="day-2">No contributions on July 18th.</tool-tip>
        <td data-date="2026-07-19" id="day-3"></td>
        <tool-tip for="day-3">9 contributions on July 19th.</tool-tip>
        """
        calendar = heatmaps.parse_public_calendar(markup, through="2026-07-18")
        days = calendar["weeks"][0]["contributionDays"]
        self.assertEqual(days, [
            {"date": "2026-07-17", "contributionCount": 1234},
            {"date": "2026-07-18", "contributionCount": 0},
        ])
        self.assertEqual(calendar["totalContributions"], 1234)

    def test_public_calendar_fallback_rejects_malformed_numeric_grouping(self):
        markup = """
        <td data-date="2026-07-17" id="day-1"></td>
        <tool-tip for="day-1">1,,234 contributions on July 17th.</tool-tip>
        """
        with self.assertRaises(RuntimeError):
            heatmaps.parse_public_calendar(markup, through="2026-07-18")

    def test_public_calendar_fallback_rejects_partial_or_duplicate_markup(self):
        mismatched = """
        <td data-date="2026-07-17" id="day-1"></td>
        <tool-tip for="day-1">1,234 contributions on July 17th.</tool-tip>
        <td data-date="2026-07-18" id="day-2"></td>
        <tool-tip for="wrong-day">2 contributions on July 18th.</tool-tip>
        """
        with self.assertRaises(RuntimeError):
            heatmaps.parse_public_calendar(mismatched, through="2026-07-18")

        duplicate = """
        <td data-date="2026-07-17" id="day-1"></td>
        <tool-tip for="day-1">1,234 contributions on July 17th.</tool-tip>
        <td data-date="2026-07-17" id="day-2"></td>
        <tool-tip for="day-2">2 contributions on July 17th.</tool-tip>
        """
        with self.assertRaises(RuntimeError):
            heatmaps.parse_public_calendar(duplicate, through="2026-07-18")

    def test_public_calendar_fallback_validates_every_cell_before_bounding(self):
        malformed_future = """
        <td data-date="2026-07-17" id="day-1"></td>
        <tool-tip for="day-1">1 contribution on July 17th.</tool-tip>
        <td data-date="2026-7-19" id="day-2"></td>
        <tool-tip for="day-2">2 contributions on July 19th.</tool-tip>
        """
        with self.assertRaises(RuntimeError):
            heatmaps.parse_public_calendar(malformed_future, through="2026-07-18")

        impossible_date = """
        <td data-date="2026-00-99" id="day-1"></td>
        <tool-tip for="day-1">1 contribution on July 17th.</tool-tip>
        """
        with self.assertRaises(RuntimeError):
            heatmaps.parse_public_calendar(impossible_date, through="2026-07-18")

        missing_id = '<td data-date="2026-07-17"></td>'
        with self.assertRaises(RuntimeError):
            heatmaps.parse_public_calendar(missing_id, through="2026-07-18")

    def test_calendar_fallback_requires_exact_structured_limit_error_type(self):
        self.assertTrue(heatmaps.is_github_limit_error(RuntimeError([
            {"type": "RESOURCE_LIMITS_EXCEEDED", "message": "limited"},
        ])))
        self.assertTrue(heatmaps.is_github_limit_error(RuntimeError([
            {"type": "RATE_LIMITED", "message": "limited"},
        ])))
        self.assertFalse(heatmaps.is_github_limit_error(RuntimeError([
            {"type": "OTHER", "message": "not RESOURCE_LIMITS_EXCEEDED"},
        ])))
        self.assertFalse(heatmaps.is_github_limit_error(RuntimeError([
            {"type": "RATE_LIMITED"}, {"type": "OTHER"},
        ])))
        self.assertFalse(heatmaps.is_github_limit_error(
            RuntimeError("RESOURCE_LIMITS_EXCEEDED")
        ))

    def assert_components_conserved(self, row):
        if all(component in row and row[component] is not None for component in accounting.COMPONENTS):
            self.assertGreaterEqual(
                row.get("totalTokens", 0),
                accounting.component_total(row),
            )

    def test_component_floor_raises_undercount_and_preserves_provider_surplus(self):
        undercount = {
            "inputTokens": 5,
            "outputTokens": 7,
            "cacheCreationTokens": 11,
            "cacheReadTokens": 13,
            "totalTokens": 30,
        }
        provider_surplus = dict(undercount, totalTokens=50)

        accounting.floor_total_tokens(undercount)
        accounting.floor_total_tokens(provider_surplus)

        self.assertEqual(undercount["totalTokens"], 36)
        self.assertEqual(provider_surplus["totalTokens"], 50)

    def test_frozen_baseline_conserves_subtracted_rows_and_headline(self):
        rows = baseline.sub_series(
            [
                {
                    "period": "2026-06",
                    "inputTokens": 5,
                    "outputTokens": 7,
                    "cacheCreationTokens": 11,
                    "cacheReadTokens": 13,
                    "totalTokens": 50,
                    "totalCost": 0,
                    "modelBreakdowns": [{
                        "modelName": "model-a",
                        "inputTokens": 5,
                        "outputTokens": 7,
                        "cacheCreationTokens": 11,
                        "cacheReadTokens": 13,
                        "cost": 0,
                    }],
                },
                {
                    "period": "2026-07",
                    "inputTokens": 5,
                    "outputTokens": 7,
                    "cacheCreationTokens": 11,
                    "cacheReadTokens": 13,
                    "totalTokens": 30,
                    "totalCost": 0,
                },
            ],
            [],
            "period",
        )

        self.assertEqual([row["totalTokens"] for row in rows], [50, 36])
        self.assertEqual(
            accounting.component_total(rows[0]["modelBreakdowns"][0]),
            36,
        )
        self.assertEqual(baseline.totals_of(rows)["totalTokens"], 86)

    def test_merge_conserves_month_daily_agent_and_true_source_totals(self):
        def row(period_key, period, total):
            return {
                period_key: period,
                "inputTokens": 5,
                "outputTokens": 7,
                "cacheCreationTokens": 11,
                "cacheReadTokens": 13,
                "totalTokens": total,
                "totalCost": 0,
                "modelsUsed": [],
                "modelBreakdowns": [],
                "metadata": {"agents": []},
                "models": {},
            }

        monthly_rows = [row("period", "2026-07", 30), row("period", "2026-07", 50)]
        daily_rows = [row("period", "2026-07-18", 30), row("period", "2026-07-18", 50)]
        agent_rows = [row("month", "2026-07", 30), row("month", "2026-07", 50)]
        true_rows = [row("month", "2026-07", 30), row("month", "2026-07", 50)]
        for rows in (agent_rows, true_rows):
            for source_row in rows:
                source_row["models"] = {"model-a": {
                    "inputTokens": 5,
                    "outputTokens": 7,
                    "cacheCreationTokens": 11,
                    "cacheReadTokens": 13,
                    "totalTokens": source_row["totalTokens"],
                    "cost": 0,
                }}

        monthly = merge.merge_monthly([
            {"monthly": [monthly_rows[0]]},
            {"monthly": [monthly_rows[1]]},
        ])
        daily = merge.merge_daily([
            {"daily": [daily_rows[0]]},
            {"daily": [daily_rows[1]]},
        ])
        agent = merge.merge_agent([
            {"monthly": [agent_rows[0]]},
            {"monthly": [agent_rows[1]]},
        ])
        true_source = merge.merge_true([
            {"monthly": [true_rows[0]]},
            {"monthly": [true_rows[1]]},
        ])

        for result, section in (
            (monthly, "monthly"),
            (daily, "daily"),
            (agent, "monthly"),
            (true_source, "monthly"),
        ):
            self.assertEqual(result[section][0]["totalTokens"], 86)
            self.assertEqual(result["totals"]["totalTokens"], 86)
        self.assertEqual(agent["monthly"][0]["models"]["model-a"]["totalTokens"], 86)
        self.assertEqual(true_source["monthly"][0]["models"]["model-a"]["totalTokens"], 86)

        # Finalization must operate on copies, not mutate caller-owned receipts.
        for rows in (monthly_rows, daily_rows, agent_rows, true_rows):
            self.assertEqual([source_row["totalTokens"] for source_row in rows], [30, 50])
        self.assertEqual(agent_rows[0]["models"]["model-a"]["totalTokens"], 30)
        self.assertEqual(true_rows[0]["models"]["model-a"]["totalTokens"], 30)

    def test_build_conserves_every_public_accounting_boundary(self):
        def components(total):
            return {
                "inputTokens": 5,
                "outputTokens": 7,
                "cacheCreationTokens": 11,
                "cacheReadTokens": 13,
                "totalTokens": total,
            }

        monthly = []
        agent_monthly = []
        for period, total in (("2026-06", 50), ("2026-07", 30)):
            monthly.append({
                "agent": "all",
                "period": period,
                **components(total),
                "totalCost": 0,
                "modelsUsed": [],
                "modelBreakdowns": [],
                "metadata": {"agents": ["droid"]},
            })
            agent_monthly.append({
                "month": period,
                **components(total),
                "totalCost": 0,
                "modelsUsed": [],
                "models": {},
            })

        with tempfile.TemporaryDirectory() as tmp:
            directory = pathlib.Path(tmp)
            (directory / "monthly.json").write_text(json.dumps({"monthly": monthly}))
            (directory / "daily.json").write_text(json.dumps({
                "daily": [{
                    "agent": "all",
                    "period": "2026-07-18",
                    **components(30),
                    "totalCost": 0,
                    "modelsUsed": [],
                    "modelBreakdowns": [],
                    "metadata": {"agents": ["droid"]},
                }],
            }))
            empty = {"totals": {}, "monthly": []}
            for name in ("claude", "codex", "kimi", "opencode"):
                (directory / f"agent-{name}.json").write_text(json.dumps(empty))
            droid = {
                "totals": {**components(80), "totalCost": 0},
                "monthly": agent_monthly,
            }
            (directory / "agent-droid.json").write_text(json.dumps(droid))
            (directory / "codex-true.json").write_text(json.dumps(empty))
            (directory / "kimi-true.json").write_text(json.dumps(empty))
            (directory / "sources.json").write_text(json.dumps([
                {"label": "provider-surplus", "totals": components(50)},
                {"label": "component-undercount", "totals": components(30)},
            ]))
            baseline = {
                "totals": {**components(30), "totalCost": 0},
                "monthly": [{
                    "agent": "all",
                    "period": "2026-06",
                    **components(30),
                    "totalCost": 0,
                    "modelsUsed": [],
                    "modelBreakdowns": [],
                    "metadata": {"agents": []},
                }],
                "daily": [],
                "agents": {},
            }
            baseline_path = directory / "baseline.json"
            baseline_path.write_text(json.dumps(baseline))

            artifact = json.loads(subprocess.check_output(
                [
                    sys.executable,
                    str(ROOT / "build_tokens_json.py"),
                    str(directory),
                    str(baseline_path),
                ],
                text=True,
            ))

        months = {row["period"]: row for row in artifact["monthly"]}
        sources = {row["label"]: row["totals"] for row in artifact["sources"]}
        # Independent provider surplus (50 vs 36 components) and baseline
        # undercount (30 vs 36) are conserved before their rows are added.
        self.assertEqual(months["2026-06"]["totalTokens"], 86)
        self.assertEqual(months["2026-07"]["totalTokens"], 36)
        self.assertEqual(artifact["totals"]["totalTokens"], 122)
        self.assertEqual(artifact["daily"][0]["totalTokens"], 36)
        self.assertEqual(artifact["agents"]["droid"]["totals"]["totalTokens"], 80)
        self.assertEqual(artifact["agents"]["droid"]["monthly"][1]["totalTokens"], 36)
        self.assertEqual(sources["provider-surplus"]["totalTokens"], 50)
        self.assertEqual(sources["component-undercount"]["totalTokens"], 36)
        self.assertEqual(sources["cloud-baseline"]["totalTokens"], 36)
        self.assertEqual(
            artifact["corrections"]["accountingRevision"],
            build.ACCOUNTING_REVISION,
        )

    def test_cloud_source_family_includes_baseline_and_live_hermes(self):
        tokens = {"totals": {"totalTokens": 150}, "sources": [
            {"label": "local", "totals": {"totalTokens": 100}},
            {"label": "cloud", "totals": {"totalTokens": 20}},
            {"label": "cloud-baseline", "totals": {"totalTokens": 30}},
            {"label": "cloud-hermes", "totals": {"totalTokens": 40}},
        ]}
        self.assertEqual(common.source_total(tokens, "cloud"), 90)
        self.assertEqual(common.source_total(tokens, "local"), 60)

    def test_hermes_profile_overlap_fence_counts_cloud_sessions_once(self):
        rows = [
            {
                "profile": "main",
                "id": "mirrored",
                "started_at": 1783294784,
                "model": "gpt-main",
                "input_tokens": 10,
                "output_tokens": 3,
                "reasoning_tokens": 2,
                "cache_write_tokens": 5,
                "cache_read_tokens": 20,
            },
            {
                "profile": "builder",
                "id": "cloud-only",
                "started_at": 1783294785,
                "model": "gpt-builder",
                "input_tokens": 7,
                "output_tokens": 1,
                "reasoning_tokens": 0,
                "cache_write_tokens": 0,
                "cache_read_tokens": 12,
            },
        ]
        ccusage = {"monthly": [{
            "period": "2026-07",
            "inputTokens": 10,
            "outputTokens": 3,
            "cacheCreationTokens": 5,
            "cacheReadTokens": 20,
            "totalTokens": 40,
        }]}
        self.assertTrue(hermes.profile_is_covered_by_ccusage("main", rows, ccusage))

        sessions = {}
        for row in rows:
            key = f"{row['profile']}:{row['id']}"
            sessions[key] = {
                "month": hermes.month_of(row["started_at"]),
                "model": row["model"],
                "inputTokens": row["input_tokens"],
                "outputTokens": row["output_tokens"] + row["reasoning_tokens"],
                "cacheCreationTokens": row["cache_write_tokens"],
                "cacheReadTokens": row["cache_read_tokens"],
            }

        full, _ = hermes.aggregate_sessions(sessions)
        cloud_only, _ = hermes.aggregate_sessions(sessions, {"main"})
        self.assertEqual(full["totalTokens"], 60)
        self.assertEqual(cloud_only["totalTokens"], 20)
        self.assertEqual(ccusage["monthly"][0]["totalTokens"] + cloud_only["totalTokens"], 60)

        incomplete = json.loads(json.dumps(ccusage))
        incomplete["monthly"][0]["cacheReadTokens"] = 19
        self.assertFalse(hermes.profile_is_covered_by_ccusage("main", rows, incomplete))

    def test_hermes_pruned_sessions_survive_current_dump_overlap_fence(self):
        sessions = {
            "main:old": {
                "month": "2026-06",
                "model": "gpt-main",
                "inputTokens": 25,
                "outputTokens": 5,
                "cacheCreationTokens": 0,
                "cacheReadTokens": 70,
            }
        }
        rows = [{
            "profile": "main",
            "id": "live",
            "started_at": 1783294784,
            "model": "gpt-main",
            "input_tokens": 2,
            "output_tokens": 1,
            "reasoning_tokens": 0,
            "cache_write_tokens": 0,
            "cache_read_tokens": 7,
        }]
        dump_keys = hermes.fold_rows(sessions, rows)
        ccusage = {"monthly": [{
            "period": "2026-07",
            "inputTokens": 2,
            "outputTokens": 1,
            "cacheCreationTokens": 0,
            "cacheReadTokens": 7,
            "totalTokens": 10,
        }]}
        self.assertTrue(
            hermes.session_keys_are_covered_by_ccusage(
                sessions, dump_keys, ccusage
            )
        )
        full, _ = hermes.aggregate_sessions(sessions)
        publishable, _ = hermes.aggregate_sessions(
            sessions, excluded_keys=dump_keys
        )
        self.assertEqual(full["totalTokens"], 110)
        self.assertEqual(publishable["totalTokens"], 100)
        self.assertEqual(
            publishable["totalTokens"]
            + ccusage["monthly"][0]["totalTokens"],
            full["totalTokens"],
        )

    def test_hermes_regressed_live_row_cannot_hide_larger_cached_session(self):
        sessions = {
            "main:live": {
                "month": "2026-07",
                "model": "gpt-main",
                "inputTokens": 25,
                "outputTokens": 5,
                "cacheCreationTokens": 0,
                "cacheReadTokens": 70,
            }
        }
        dump_keys = hermes.fold_rows(sessions, [{
            "profile": "main",
            "id": "live",
            "started_at": 1783294784,
            "model": "gpt-main",
            "input_tokens": 2,
            "output_tokens": 1,
            "reasoning_tokens": 0,
            "cache_write_tokens": 0,
            "cache_read_tokens": 7,
        }])
        ccusage = {"monthly": [{
            "period": "2026-07",
            "inputTokens": 2,
            "outputTokens": 1,
            "cacheCreationTokens": 0,
            "cacheReadTokens": 7,
            "totalTokens": 10,
        }]}
        self.assertFalse(
            hermes.session_keys_are_covered_by_ccusage(
                sessions, dump_keys, ccusage
            )
        )
        full, _ = hermes.aggregate_sessions(sessions)
        self.assertEqual(full["totalTokens"], 100)

    def test_hermes_fold_is_componentwise_monotonic(self):
        sessions = {
            "main:offset": {
                "month": "2026-07",
                "model": "gpt-main",
                "inputTokens": 100,
                "outputTokens": 10,
                "cacheCreationTokens": 0,
                "cacheReadTokens": 100,
            }
        }
        hermes.fold_rows(sessions, [{
            "profile": "main",
            "id": "offset",
            "started_at": 1783294784,
            "model": "gpt-main",
            "input_tokens": 90,
            "output_tokens": 31,
            "reasoning_tokens": 0,
            "cache_write_tokens": 0,
            "cache_read_tokens": 100,
        }])
        entry = sessions["main:offset"]
        self.assertEqual(entry["inputTokens"], 100)
        self.assertEqual(entry["outputTokens"], 31)
        self.assertEqual(entry["cacheReadTokens"], 100)
        total, _ = hermes.aggregate_sessions(sessions)
        self.assertEqual(total["totalTokens"], 231)

    def test_hermes_overlap_requires_raw_output_coverage(self):
        rows = [{
            "profile": "main",
            "id": "output",
            "started_at": 1783294784,
            "model": "gpt-main",
            "input_tokens": 100,
            "output_tokens": 100,
            "reasoning_tokens": 0,
            "cache_write_tokens": 0,
            "cache_read_tokens": 0,
        }]
        ccusage = {"monthly": [{
            "period": "2026-07",
            "inputTokens": 200,
            "outputTokens": 0,
            "cacheCreationTokens": 0,
            "cacheReadTokens": 0,
            "totalTokens": 200,
        }]}
        self.assertFalse(
            hermes.profile_is_covered_by_ccusage("main", rows, ccusage)
        )

    def test_accounting_revision_is_stable_for_one_time_consumer_adoption(self):
        # Pinned on purpose: consumers adopt a corrected total exactly once per
        # distinct revision string, so this must only change deliberately and
        # together with the committed artifact below.
        self.assertEqual(build.ACCOUNTING_REVISION, "turbotokens-counter-v4")
        with open(ROOT.parent / "data" / "tokens.json") as fh:
            artifact = json.load(fh)
        self.assertEqual(
            artifact.get("corrections", {}).get("accountingRevision"),
            build.ACCOUNTING_REVISION,
        )
        self.assertTrue(artifact.get("corrections", {}).get("componentTotalsConserved"))
        self.assert_components_conserved(artifact["totals"])
        for month in artifact.get("monthly", []):
            self.assert_components_conserved(month)
            rows = month.get("modelBreakdowns", [])
            for component in build.COMPONENTS:
                self.assertLessEqual(
                    sum(row.get(component, 0) or 0 for row in rows),
                    month.get(component, 0) or 0,
                )
            self.assertLessEqual(
                sum(row.get("cost", 0) or 0 for row in rows),
                (month.get("totalCost", 0) or 0) + 1e-9,
            )
        for day in artifact.get("daily", []):
            self.assert_components_conserved(day)
        for agent in artifact.get("agents", {}).values():
            self.assert_components_conserved(agent.get("totals", {}))
            for month in agent.get("monthly", []):
                self.assert_components_conserved(month)
                for model in (month.get("models") or {}).values():
                    self.assert_components_conserved(model)
        for source in artifact.get("sources", []):
            self.assert_components_conserved(source.get("totals", {}))

    def test_codex_uses_cumulative_deltas_and_preserves_model_components(self):
        rows = [
            {"type": "session_meta", "timestamp": "2026-07-16T10:00:00Z", "payload": {}},
            {"type": "turn_context", "payload": {"model": "gpt-5.3-codex"}},
            self.token_event(100, 80, 20, 120, "2026-07-16T10:00:01Z"),
            self.token_event(100, 80, 20, 120, "2026-07-16T10:00:02Z"),
            self.token_event(160, 120, 30, 190, "2026-07-16T10:00:03Z"),
        ]
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl") as fh:
            for row in rows:
                fh.write(json.dumps(row) + "\n")
            fh.flush()
            totals = codex.new_bucket()
            monthly = defaultdict(codex.new_bucket)
            models = defaultdict(lambda: defaultdict(codex.new_bucket))
            codex.process_file(fh.name, totals, monthly, models)

        expected = {
            "inputTokens": 40,
            "outputTokens": 30,
            "cacheCreationTokens": 0,
            "cacheReadTokens": 120,
            "totalTokens": 190,
        }
        self.assertEqual(totals, expected)
        self.assertEqual(models["2026-07"]["gpt-5.3-codex"], expected)

    def test_true_source_merge_keeps_the_full_model_receipt(self):
        source = {
            "monthly": [{
                "month": "2026-07",
                "inputTokens": 5,
                "outputTokens": 7,
                "cacheCreationTokens": 11,
                "cacheReadTokens": 13,
                "totalTokens": 36,
                "totalCost": 2.5,
                "models": {"model-a": {
                    "inputTokens": 5,
                    "outputTokens": 7,
                    "cacheCreationTokens": 11,
                    "cacheReadTokens": 13,
                    "totalTokens": 36,
                    "cost": 2.5,
                }},
            }],
        }
        result = merge.merge_true([source])
        self.assertEqual(result["monthly"][0]["models"]["model-a"], source["monthly"][0]["models"]["model-a"])

    def test_verified_slice_replaces_inflated_rows_and_drops_placeholders(self):
        month = {
            "inputTokens": 110,
            "outputTokens": 55,
            "cacheCreationTokens": 0,
            "cacheReadTokens": 1_100,
            "totalTokens": 1_265,
            "modelBreakdowns": [
                {"modelName": "other", "inputTokens": 10, "outputTokens": 5, "cacheCreationTokens": 0, "cacheReadTokens": 100, "cost": 1},
                {"modelName": "gpt-5-3-codex", "inputTokens": 100, "outputTokens": 50, "cacheCreationTokens": 0, "cacheReadTokens": 1_000, "cost": 10},
                {"modelName": "default", "inputTokens": 0, "outputTokens": 0, "cacheCreationTokens": 0, "cacheReadTokens": 0, "cost": 0},
            ],
        }
        reported = {
            "inputTokens": 100,
            "outputTokens": 50,
            "cacheCreationTokens": 0,
            "cacheReadTokens": 1_000,
            "totalTokens": 1_150,
            "models": {"gpt-5-3-codex": {
                "inputTokens": 100,
                "outputTokens": 50,
                "cacheCreationTokens": 0,
                "cacheReadTokens": 1_000,
                "totalTokens": 1_150,
                "cost": 10,
            }},
        }
        corrected = {
            "inputTokens": 20,
            "outputTokens": 10,
            "cacheCreationTokens": 0,
            "cacheReadTokens": 200,
            "totalTokens": 230,
            "models": {"gpt-5.3-codex": {
                "inputTokens": 20,
                "outputTokens": 10,
                "cacheCreationTokens": 0,
                "cacheReadTokens": 200,
                "totalTokens": 230,
            }},
        }

        build.replace_agent_month(month, reported, corrected)

        self.assertEqual(month["totalTokens"], 345)
        self.assertEqual(month["modelsUsed"], ["gpt-5.3-codex", "other"])
        rows = {row["modelName"]: row for row in month["modelBreakdowns"]}
        self.assertNotIn("default", rows)
        self.assertEqual(build.model_total(rows["gpt-5.3-codex"]), 230)
        self.assertAlmostEqual(rows["gpt-5.3-codex"]["cost"], 2.0)
        self.assertEqual(build.model_total(rows["other"]), 115)

    def test_codex_replacement_removes_orphan_codex_rows(self):
        month = {
            "inputTokens": 250,
            "outputTokens": 0,
            "cacheCreationTokens": 0,
            "cacheReadTokens": 0,
            "totalTokens": 250,
            "modelBreakdowns": [
                {"modelName": "gpt-5.5", "inputTokens": 100, "outputTokens": 0, "cacheCreationTokens": 0, "cacheReadTokens": 0, "cost": 10},
                {"modelName": "gpt-5-3-codex", "inputTokens": 50, "outputTokens": 0, "cacheCreationTokens": 0, "cacheReadTokens": 0, "cost": 5},
                {"modelName": "gpt-5", "inputTokens": 50, "outputTokens": 0, "cacheCreationTokens": 0, "cacheReadTokens": 0, "cost": 3},
                {"modelName": "other", "inputTokens": 50, "outputTokens": 0, "cacheCreationTokens": 0, "cacheReadTokens": 0, "cost": 2},
            ],
        }
        reported = {
            "inputTokens": 200,
            "totalTokens": 200,
            "models": {
                "gpt-5.5": {"inputTokens": 100},
                "gpt-5": {"inputTokens": 50},
            },
        }
        corrected = {
            "inputTokens": 80,
            "totalTokens": 80,
            "models": {"gpt-5.5": {"inputTokens": 80}},
        }

        build.replace_agent_month(
            month,
            reported,
            corrected,
            reported_model_predicate=lambda name: "codex" in name,
        )

        self.assertEqual(month["inputTokens"], 130)
        self.assertEqual(
            sum(row["inputTokens"] for row in month["modelBreakdowns"]),
            130,
        )
        self.assertNotIn(
            "gpt-5.3-codex",
            {row["modelName"] for row in month["modelBreakdowns"]},
        )
        self.assertNotIn(
            "gpt-5",
            {row["modelName"] for row in month["modelBreakdowns"]},
        )

    def test_model_breakdowns_are_capped_to_verified_components(self):
        month = {
            "inputTokens": 100,
            "outputTokens": 20,
            "cacheCreationTokens": 0,
            "cacheReadTokens": 200,
            "totalCost": 10.0,
            "modelBreakdowns": [
                {"modelName": "a", "inputTokens": 60, "outputTokens": 15, "cacheCreationTokens": 0, "cacheReadTokens": 150, "cost": 8.0},
                {"modelName": "b", "inputTokens": 60, "outputTokens": 15, "cacheCreationTokens": 0, "cacheReadTokens": 150, "cost": 8.0},
            ],
        }
        rows = build.cap_model_breakdowns(month)
        self.assertEqual(sum(row["inputTokens"] for row in rows), 100)
        self.assertEqual(sum(row["outputTokens"] for row in rows), 20)
        self.assertEqual(sum(row["cacheReadTokens"] for row in rows), 200)
        self.assertAlmostEqual(sum(row["cost"] for row in rows), 10.0)

        rounded = build.cap_model_breakdowns({
            "inputTokens": 1,
            "outputTokens": 0,
            "cacheCreationTokens": 0,
            "cacheReadTokens": 0,
            "totalCost": 0,
            "modelBreakdowns": [
                {"modelName": "a", "inputTokens": 1},
                {"modelName": "b", "inputTokens": 1},
            ],
        })
        self.assertEqual(len(rounded), 1)
        self.assertEqual(rounded[0]["inputTokens"], 1)


    # --- local purge baseline (2026-10-12 transcript deletion) ---------------

    FULL_USAGE = {
        "claude": {
            "2026-08": {"claude-opus-4-8": (100, 50, 10, 1000), "claude-haiku-4-5": (20, 10, 0, 70)},
            "2026-09": {"claude-opus-4-8": (10, 5, 1, 100)},
            "2026-10": {"claude-opus-4-8": (1, 1, 1, 10)},
        },
        "codex": {
            "2026-08": {"gpt-5.5": (200, 20, 0, 2000)},
            "2026-10": {"gpt-6-sol": (5, 5, 0, 50)},
        },
    }
    # After the purge: August lost most Claude and Codex transcripts, the
    # Haiku session entirely; September survived; October kept accruing.
    PURGED_USAGE = {
        "claude": {
            "2026-08": {"claude-opus-4-8": (40, 20, 4, 400)},
            "2026-09": {"claude-opus-4-8": (10, 5, 1, 100)},
            "2026-10": {"claude-opus-4-8": (3, 3, 3, 30)},
        },
        "codex": {
            "2026-08": {"gpt-5.5": (50, 5, 0, 500)},
            "2026-10": {"gpt-6-sol": (9, 9, 0, 90)},
        },
    }
    FULL_DAILY = {"2026-09-20": (10, 5, 1, 100), "2026-10-02": (1, 1, 1, 10)}
    PURGED_DAILY = {"2026-09-20": (4, 2, 0, 40), "2026-10-02": (3, 3, 3, 30)}

    def purge_fixture(self, tmp):
        tmp = pathlib.Path(tmp)
        cloud = tmp / "cloud-baseline.json"
        cloud.write_text(json.dumps({
            "totals": {**dict(zip(COMPONENT_KEYS, (1, 2, 3, 994))), "totalTokens": 1000, "totalCost": 0.5},
            "monthly": [{
                "agent": "all", "period": "2026-06",
                **dict(zip(COMPONENT_KEYS, (1, 2, 3, 994))), "totalTokens": 1000, "totalCost": 0.5,
                "modelsUsed": ["claude-opus-4-8"],
                "modelBreakdowns": [{"modelName": "claude-opus-4-8",
                                     **dict(zip(COMPONENT_KEYS, (1, 2, 3, 994))), "cost": 0.5}],
                "metadata": {"agents": ["claude"]},
            }],
            "daily": [],
            "agents": {"claude": {
                "totals": {**dict(zip(COMPONENT_KEYS, (1, 2, 3, 994))), "totalTokens": 1000, "totalCost": 0.5},
                "monthly": [{"month": "2026-06", **dict(zip(COMPONENT_KEYS, (1, 2, 3, 994))),
                             "totalTokens": 1000, "totalCost": 0.5, "models": {}}],
            }},
        }))
        write_scan(tmp / "full", self.FULL_USAGE, self.FULL_DAILY)
        write_scan(tmp / "purged", self.PURGED_USAGE, self.PURGED_DAILY)
        old = build_ledger(tmp / "full", cloud)
        old["generated_at"] = "2026-10-13T05:49:22Z"
        fresh = build_ledger(tmp / "purged", cloud)
        return tmp, cloud, old, fresh

    def test_purge_baseline_is_old_minus_fresh_per_month_agent_and_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, _, old, fresh = self.purge_fixture(tmp)
        result = purge.compute_baseline(old, fresh, "2026-10")

        # Only August lost usage: September is fully covered by the fresh
        # scan, October is the open month, and June is the cloud baseline
        # present on both sides.
        self.assertEqual([m["period"] for m in result["monthly"]], ["2026-08"])
        august = result["monthly"][0]
        lost = {"claude-opus-4-8": (60, 30, 6, 600), "claude-haiku-4-5": (20, 10, 0, 70),
                "gpt-5.5": (150, 15, 0, 1500)}
        self.assertEqual(
            {b["modelName"]: tuple(b[c] for c in COMPONENT_KEYS) for b in august["modelBreakdowns"]},
            lost,
        )
        self.assertEqual(august["totalTokens"], sum(sum(v) for v in lost.values()))
        self.assertEqual(august["metadata"]["agents"], ["claude", "codex"])
        self.assertAlmostEqual(august["totalCost"], (60 + 30) / 1000 + (20 + 10) / 1000)

        self.assertEqual(sorted(result["agents"]), ["claude", "codex"])
        claude = result["agents"]["claude"]
        self.assertEqual([r["month"] for r in claude["monthly"]], ["2026-08"])
        self.assertEqual(claude["monthly"][0]["models"]["claude-haiku-4-5"]["totalTokens"], 100)
        self.assertEqual(claude["totals"]["totalTokens"], 696 + 100)
        self.assertEqual(result["agents"]["codex"]["totals"]["totalTokens"], 1665)

        # September's day lost usage too; October's day belongs to the scan.
        self.assertEqual([(d["period"], d["totalTokens"]) for d in result["daily"]],
                         [("2026-09-20", 70)])
        # A day before the fresh scan's 35-day window is out of range, not purged.
        early = json.loads(json.dumps(old))
        early["daily"].insert(0, dict(early["daily"][0], period="2026-09-01"))
        self.assertEqual([d["period"] for d in purge.compute_baseline(early, fresh, "2026-10")["daily"]],
                         ["2026-09-20"])
        self.assertEqual(result["totals"]["totalTokens"],
                         sum(m["totalTokens"] for m in result["monthly"]))
        self.assertEqual(result["label"], purge.LABEL)

        # Floors: a model that GREW in a finished month never goes negative,
        # and attributed models stay within the month's components.
        grown = json.loads(json.dumps(fresh))
        for row in grown["monthly"]:
            if row["period"] == "2026-08":
                row["modelBreakdowns"].append({"modelName": "gpt-5.4", **dict(zip(COMPONENT_KEYS, (5, 0, 0, 0))), "cost": 0})
        floored = purge.compute_baseline(old, grown, "2026-10")
        for month in floored["monthly"]:
            for c in COMPONENT_KEYS:
                self.assertGreaterEqual(month[c], 0)
                self.assertLessEqual(sum(b[c] for b in month["modelBreakdowns"]), month[c])

    def test_rebuild_with_purge_baseline_restores_finished_months_and_keeps_open_month_fresh(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp, cloud, old, fresh = self.purge_fixture(tmp)
            baseline_path = tmp / "local-purge-baseline.json"
            baseline_path.write_text(json.dumps(purge.compute_baseline(old, fresh, "2026-10")))
            rebuilt = build_ledger(tmp / "purged", cloud, baseline_path)

        old_m = {m["period"]: m for m in old["monthly"]}
        new_m = {m["period"]: m for m in rebuilt["monthly"]}
        fresh_m = {m["period"]: m for m in fresh["monthly"]}
        models = lambda m: {b["modelName"]: tuple(b[c] for c in COMPONENT_KEYS) for b in m["modelBreakdowns"]}
        for period in ("2026-06", "2026-08", "2026-09"):
            for key in COMPONENT_KEYS + ["totalTokens"]:
                self.assertEqual(new_m[period][key], old_m[period][key], (period, key))
            self.assertEqual(models(new_m[period]), models(old_m[period]))
            self.assertAlmostEqual(new_m[period]["totalCost"], old_m[period]["totalCost"])
            self.assertAlmostEqual(new_m[period]["listValueUsd"], old_m[period]["listValueUsd"])
        self.assertEqual(new_m["2026-10"]["totalTokens"], fresh_m["2026-10"]["totalTokens"])
        self.assertEqual(models(new_m["2026-10"]), models(fresh_m["2026-10"]))
        self.assertEqual(
            rebuilt["totals"]["totalTokens"],
            old["totals"]["totalTokens"] - old_m["2026-10"]["totalTokens"]
            + fresh_m["2026-10"]["totalTokens"],
        )
        self.assertGreater(rebuilt["totals"]["totalTokens"], old["totals"]["totalTokens"])

        for agent in ("claude", "codex"):
            old_a = {r["month"]: r for r in old["agents"][agent]["monthly"]}
            new_a = {r["month"]: r for r in rebuilt["agents"][agent]["monthly"]}
            fresh_a = {r["month"]: r for r in fresh["agents"][agent]["monthly"]}
            for month in old_a:
                expected = fresh_a if month == "2026-10" else old_a
                self.assertEqual(new_a[month]["totalTokens"], expected[month]["totalTokens"], (agent, month))
        days = {d["period"]: d["totalTokens"] for d in rebuilt["daily"]}
        self.assertEqual(days, {"2026-09-20": 116, "2026-10-02": 39})
        self.assertEqual(
            sorted(s["label"] for s in rebuilt["sources"]),
            ["cloud-baseline", "local-purge-baseline"],
        )
        self.assert_components_conserved(rebuilt["totals"])

    def test_purge_baseline_refuses_partial_or_disagreeing_scans(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp, _, old, fresh = self.purge_fixture(tmp)

            def audit_dir(name, ledger, failures=""):
                d = tmp / name
                d.mkdir()
                (d / "tokens.json").write_text(json.dumps(ledger))
                (d / "scan-failures.txt").write_text(failures)
                return d

            old_path = tmp / "last-good.json"
            old_path.write_text(json.dumps(old))
            a = audit_dir("fresh-a", fresh)
            b = audit_dir("fresh-b", fresh)
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(purge.main([str(old_path), str(a), str(b)]), 0)
            written = json.loads(out.getvalue())
            self.assertEqual(written["open_month"], "2026-10")
            self.assertGreater(written["agreement"]["finished_rows_compared"], 0)

            # A finished month that moved between the two runs: refuse.
            moved = json.loads(json.dumps(fresh))
            next(m for m in moved["monthly"] if m["period"] == "2026-08")["totalTokens"] += 1
            # ...while the open month may keep growing between runs.
            grown = json.loads(json.dumps(fresh))
            next(m for m in grown["monthly"] if m["period"] == "2026-10")["totalTokens"] += 99
            self.assertGreater(purge.check_agreement(fresh, grown, "2026-10"), 0)
            # A timed-out scan, an agent that vanished, an already-patched
            # build, and a non-purged agent losing usage: refuse.
            vanished = json.loads(json.dumps(fresh))
            vanished["agents"]["codex"] = {"totals": {}, "monthly": []}
            patched = json.loads(json.dumps(fresh))
            patched["sources"].append({"label": purge.LABEL, "totals": {}})
            cases = [
                (audit_dir("moved", moved), "disagree on 1 finished-month row(s): monthly/2026-08"),
                (audit_dir("timed-out", fresh, "grok-true exit=124 300s\n"), "timed out: grok-true exit=124"),
                (audit_dir("vanished", vanished), "agent 'codex' has no usage at all"),
                (audit_dir("patched", patched), "already includes local-purge-baseline"),
            ]
            for second, reason in cases:
                err = io.StringIO()
                stdout = io.StringIO()
                with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(err):
                    self.assertEqual(purge.main([str(old_path), str(a), str(second)]), 2, second)
                self.assertIn("REFUSED", err.getvalue())
                self.assertIn(reason, err.getvalue())
                self.assertEqual(stdout.getvalue(), "")  # nothing to redirect into the data file
            with self.assertRaises(purge.BaselineError):
                purge.compute_baseline(old, fresh, "2026-10", purged_agents=("claude",))

    def test_committed_purge_baseline_is_conserved_and_finished_months_only(self):
        path = ROOT.parent / "data" / "local-purge-baseline.json"
        if not path.exists():
            self.skipTest("no committed purge baseline")
        data = json.loads(path.read_text())
        self.assertEqual(data["label"], purge.LABEL)
        for row in data["monthly"]:
            self.assertLess(row["period"], data["open_month"])
            self.assert_components_conserved(row)
            for c in COMPONENT_KEYS:
                self.assertLessEqual(sum(b[c] for b in row["modelBreakdowns"]), row[c])
        self.assertEqual(data["totals"]["totalTokens"], sum(r["totalTokens"] for r in data["monthly"]))
        for agent in data["agents"].values():
            for row in agent["monthly"]:
                self.assertLess(row["month"], data["open_month"])
                self.assert_components_conserved(row)
        for row in data["daily"]:
            self.assertLess(row["period"], data["open_month"])


    def test_purge_baseline_rerun_after_a_later_deletion_replaces_the_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp, cloud, old, fresh = self.purge_fixture(tmp)
            first = tmp / "first-baseline.json"
            first.write_text(json.dumps(purge.compute_baseline(old, fresh, "2026-10")))
            # The ledger that shipped with the first baseline, built in November.
            shipped = build_ledger(tmp / "purged", cloud, first)
            shipped["generated_at"] = "2026-11-02T00:00:00Z"
            self.assertIn(purge.LABEL, purge.source_labels(shipped))
            # A second cleanup takes more of August and part of September and
            # October; November keeps accruing.
            again = json.loads(json.dumps(self.PURGED_USAGE))
            again["codex"]["2026-08"] = {"gpt-5.5": (10, 1, 0, 100)}
            again["claude"]["2026-09"] = {"claude-opus-4-8": (2, 1, 0, 20)}
            again["claude"]["2026-10"] = {"claude-opus-4-8": (1, 1, 1, 10)}
            again["claude"]["2026-11"] = {"claude-opus-4-8": (7, 7, 7, 70)}
            write_scan(tmp / "purged-again", again, self.PURGED_DAILY)
            fresh_again = build_ledger(tmp / "purged-again", cloud)  # no purge baseline
            fresh_again["generated_at"] = "2026-11-05T00:00:00Z"
            dirs = []
            for name in ("again-a", "again-b"):
                d = tmp / name
                d.mkdir()
                (d / "tokens.json").write_text(json.dumps(fresh_again))
                (d / "scan-failures.txt").write_text("")
                dirs.append(str(d))
            shipped_path = tmp / "shipped.json"
            shipped_path.write_text(json.dumps(shipped))
            second = tmp / "second-baseline.json"
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(purge.main([str(shipped_path), *dirs, "--out", str(second)]), 0,
                                 err.getvalue())
            replaced = json.loads(second.read_text())
            self.assertEqual(replaced["open_month"], "2026-11")
            rebuilt = build_ledger(tmp / "purged-again", cloud, second)

        shipped_m = {m["period"]: m for m in shipped["monthly"]}
        rebuilt_m = {m["period"]: m for m in rebuilt["monthly"]}
        fresh_m = {m["period"]: m for m in fresh_again["monthly"]}
        for period, row in shipped_m.items():  # every finished month, both purges restored
            for key in COMPONENT_KEYS + ["totalTokens"]:
                self.assertEqual(rebuilt_m[period][key], row[key], (period, key))
        self.assertEqual(rebuilt_m["2026-11"]["totalTokens"], fresh_m["2026-11"]["totalTokens"])
        self.assertEqual(sum(1 for s in rebuilt["sources"] if s["label"] == purge.LABEL), 1)
        first_aug = next(m for m in json.loads(json.dumps(purge.compute_baseline(old, fresh, "2026-10")))["monthly"]
                         if m["period"] == "2026-08")
        second_aug = next(m for m in replaced["monthly"] if m["period"] == "2026-08")
        self.assertGreater(second_aug["totalTokens"], first_aug["totalTokens"])

    # --- collect_tokens.sh in a sandbox repo ----------------------------------

    def test_hook_path_reconcile_with_a_stale_ledger_makes_no_post(self):
        """The SessionEnd hook runs collect_tokens.sh, whose first step is
        reconcile_server.py against data/tokens.json. With the Oct 13 ledger it
        must refuse before any network call; the positive control (a fresh
        ledger, production absurdly high) shows the harness does see a POST."""
        with tempfile.TemporaryDirectory() as tmp:
            box = CollectorSandbox(tmp, stale_ledger())
            # Offline mode skips reconciliation. Exercise the live hook with
            # mocked HTTP/Keychain and disable unrelated network collectors.
            (box.repo / "scripts/cursor_usage.py").write_text("raise SystemExit(1)\n")
            (box.repo / "scripts/run_cloud_collection.sh").write_text("exit 1\n")
            flags = {"TOKENSTATS_OFFLINE": "0", "TOKENSTATS_STRICT_SCANS": "1"}
            before = box.digest("tokens.json")
            result = box.run(**flags)
            log = (box.home / "Library" / "Logs" / "tokenstats-reconcile.log").read_text()
            self.assertIn("REFUSED, not posting", log, result.stdout + result.stderr)
            self.assertIn("server drift check refused or failed", result.stdout)
            self.assertEqual(box.intercepted(), [])  # no GET, no Keychain, no POST
            self.assertEqual(result.returncode, 3, result.stdout)  # strict: stops before building
            self.assertEqual(box.digest("tokens.json"), before)

            fresh_now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            (box.repo / "data" / "tokens.json").write_text(json.dumps(stale_ledger(fresh_now)))
            box.run(**flags)
            kinds = [kind for kind, _ in box.intercepted()]
            self.assertEqual(kinds, ["GET", "security", "POST"])  # recorded, never sent

    def test_audit_dir_inside_any_checkout_of_the_repo_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            box = CollectorSandbox(tmp, stale_ledger())
            worktree = box.tmp / "worktree"
            subprocess.run(["git", "-C", str(box.repo), "worktree", "add", "-q", "--detach",
                            str(worktree)], check=True)
            (box.tmp / "elsewhere").mkdir()
            (box.tmp / "link").symlink_to(box.repo / "data")
            before = box.digest("tokens.json", "grok-cache.json")
            script = worktree / "scripts" / "collect_tokens.sh"
            cases = [
                (worktree, "data"),                                   # relative, in the worktree
                (worktree, "."),
                (worktree, "data/new/deeper"),
                (box.tmp, str(box.repo / "data")),                    # another checkout, same repo
                (box.tmp, str(box.tmp / "elsewhere" / ".." / "repo" / "data")),
                (box.tmp, str(box.tmp / "nope" / ".." / "repo" / "data")),
                (box.tmp, str(box.tmp / "link")),                     # symlink into a checkout
                (box.tmp, str(box.repo / ".git" / "audit")),
            ]
            refused, _, _ = self.guard_fixture(box)
            cases += [(box.tmp, str(path)) for path in refused]   # wrong case, symlinked parent, clones
            for cwd, audit_dir in cases:
                result = box.run(cwd=cwd, script=script, TOKENSTATS_AUDIT_DIR=audit_dir)
                self.assertEqual(result.returncode, 2, (audit_dir, result.stdout, result.stderr))
                self.assertIn("inside a checkout of this repository", result.stdout)
            self.assertFalse((worktree / "data" / "cache").exists())
            self.assertFalse((worktree / "data" / "new").exists())
            self.assertFalse((box.repo / "data" / "cache").exists())
            self.assertFalse((box.repo / ".git" / "audit").exists())
            self.assertFalse((box.tmp / "nope").exists())
            self.assertFalse((box.tmp / "clone" / "data" / "cache").exists())
            self.assertFalse((box.tmp / "clone" / "deep").exists())
            self.assertFalse((box.tmp / "origin-only" / "out").exists())
            self.assertEqual(box.digest("tokens.json", "grok-cache.json"), before)
            self.assertEqual(box.intercepted(), [])

    def guard_fixture(self, box):
        """Other spellings and copies of the sandbox repo, for the audit guard."""
        t = box.tmp
        (t / "alias").symlink_to(t, target_is_directory=True)          # symlinked parent
        subprocess.run(["git", "clone", "-q", str(box.repo), str(t / "clone")], check=True)
        subprocess.run(["git", "init", "-q", str(t / "origin-only")], check=True)
        subprocess.run(["git", "-C", str(t / "origin-only"), "remote", "add", "origin",
                        "https://github.com/MaxMoneyCash/maxmoneycash.git"], check=True)
        (t / "elsewhere").mkdir(exist_ok=True)
        refused = [
            t / "alias" / "repo" / "data",
            t / "alias" / "alias" / "repo" / "data" / "new",
            t / "clone" / "data",                     # separate full clone
            t / "clone" / "deep" / "er",
            t / "origin-only" / "out",                # same origin, no collector checked out
        ]
        wrong_case = t / "REPO" / "data"
        case_insensitive = wrong_case.exists()
        if case_insensitive:                         # APFS default: same directory
            refused += [wrong_case, t / "Repo" / "DATA" / "new", t / "alias" / "REPO" / ".GIT" / "x"]
        allowed = [t / "elsewhere", t / "elsewhere" / "new" / "dir", t / "alias" / "elsewhere"]
        return refused, allowed, case_insensitive

    def test_audit_dir_guard_compares_directories_by_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            box = CollectorSandbox(tmp, stale_ledger())
            refused, allowed, case_insensitive = self.guard_fixture(box)
            missing = [path for path in refused + allowed if not path.exists()]
            for path in refused:
                self.assertIsNotNone(audit_guard.refusal(str(path), str(box.repo)), path)
            for path in allowed:
                self.assertIsNone(audit_guard.refusal(str(path), str(box.repo)), path)
            if not case_insensitive:
                # Case-sensitive disk (CI): REPO really is another directory.
                self.assertIsNone(audit_guard.refusal(str(box.tmp / "REPO" / "data"), str(box.repo)))
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(audit_guard.main([str(refused[0]), str(box.repo)]), 2)
            self.assertTrue(out.getvalue().startswith("REFUSED: "))
            self.assertEqual([path for path in missing if path.exists()], [])  # nothing created

    # --- per-agent drop guard ---------------------------------------------------

    def test_cloud_guard_uses_corrected_rows_instead_of_the_raw_header(self):
        with tempfile.TemporaryDirectory() as tmp:
            local, cloud, merged = (pathlib.Path(tmp) / d for d in ("local", "cloud", "merged"))
            def candidate(local_count, verified, empty=False):
                for path, count in ((local, local_count), (cloud, 100)):
                    write_scan(path, {"codex": {"2026-09": {"gpt-6.3-astra": (count, 0, 0, 0)}}}, {})
                header = cloud / "monthly.json"
                raw = json.loads(header.read_text())
                raw["totals"] = usage_row((100, 0, 0, 0))
                if empty:
                    raw["monthly"] = []
                header.write_text(json.dumps(raw))
                row = usage_row((verified, 0, 0, 0))
                (cloud / "codex-true.json").write_text(json.dumps({
                    "totals": row, "monthly": [{"month": "2026-09", **row, "models": {"gpt-6.3-astra": row}}],
                }))
                subprocess.run([sys.executable, str(ROOT / "merge_token_sources.py"), str(merged),
                                f"local:{local}", f"cloud:{cloud}"], check=True, capture_output=True)
                return build_ledger(merged)

            old = candidate(500, 100)
            for empty, remaining in ((False, 1), (True, 0)):
                new = candidate(700, 1, empty)
                self.assertEqual(new["totals"]["totalTokens"], 700 + remaining)
                self.assertIn(f"direct cloud 100->{remaining}", agent_drops.source_drops(old, new))
            (cloud / "hermes-true.json").write_text(json.dumps({
                "excludedMonthly": {"2026-09": {"inputTokens": 40, "totalTokens": 40}},
            }))
            with self.assertRaises(subprocess.CalledProcessError) as error:
                candidate(700, 1)
            self.assertIn(b"no longer covers", error.exception.stderr)

    def test_frozen_usage_requires_the_months_behind_its_header(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            write_scan(root, {"claude": {"2026-09": {"claude-opus-5": (100, 0, 0, 0)}}}, {})
            frozen = root / "frozen.json"
            for label in ("cloud-baseline", "local-purge-baseline"):
                frozen.write_text(json.dumps({"label": label, "totals": {"totalTokens": 40}, "monthly": []}))
                result = subprocess.run([sys.executable, str(ROOT / "build_tokens_json.py"), str(root),
                                         str(frozen)], capture_output=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(b"Frozen baseline monthly usage", result.stderr)
                self.assertFalse(result.stdout)

    def test_cloud_source_loss_is_independent_of_local_growth_and_frozen_history(self):
        def source(label, count, **extra):
            return {"label": label, "totals": {"totalTokens": count}, **extra}

        # Before overlap metadata existed, September's cache restored part
        # of the direct scan. Only the combined loss is provable.
        old = {"sources": [source("cloud", 162_719_671), source("cloud-hermes", 782_640_508)]}
        new = {"sources": [source("cloud-hermes", 900_061_464), source("local", 10 ** 10),
                           source("cloud-baseline", 16_365_116_988)]}
        self.assertEqual(agent_drops.source_drops(old, new), ["cloud + Hermes 945360179->900061464"])
        self.assertEqual(agent_drops.source_drops({}, new), [])
        self.assertEqual(agent_drops.source_drops(new, new), [])
        for label in ("cloud-baseline", "local-purge-baseline"):
            missing = agent_drops.source_drops({"sources": [source(label, 10)]},
                                               {"sources": [source("cloud-hermes", 100)]})
            self.assertEqual(missing, [f"{label} 10->0"])

        old = {"sources": [source("cloud", 100, mirroredHermesTokens=60)]}
        # Other Hermes activity must not mask a missing direct token, or vice versa.
        for direct, mirror, expected in [(200, 161, "direct cloud 40->39"), (200, 59, "Hermes 60->59")]:
            new = {"sources": [source("cloud", direct, mirroredHermesTokens=mirror)]}
            self.assertEqual(agent_drops.source_drops(old, new), [expected])
        ambiguous = {"sources": [source("cloud", 100, mirroredHermesTokens=0),
                                  source("cloud-hermes", 60)]}
        self.assertIn("ambiguous", agent_drops.source_drops(old, ambiguous)[0])
        unverified = {"sources": [source("cloud", 200)]}
        self.assertEqual(agent_drops.source_drops(old, unverified), ["missing cloud overlap count"])
        with self.assertRaises(ValueError):
            agent_drops.source_drops(old, {"sources": [source("cloud", 100)] * 2})
        for invalid in (-1, 101, True, "60"):
            with self.assertRaises(ValueError):
                agent_drops.source_drops(old, {"sources": [source("cloud", 100, mirroredHermesTokens=invalid)]})

    def test_hermes_reconnect_can_move_proven_usage_without_increasing_the_headline(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            direct = root / "direct"
            write_scan(direct, {"claude": {"2026-09": {"claude-opus-5": (10, 5, 5, 20)}}}, {})
            report = direct / "monthly.json"
            data = json.loads(report.read_text())
            data["totals"] = usage_row((10, 5, 5, 20))
            report.write_text(json.dumps(data))
            dump = root / "dump.json"
            dump.write_text(json.dumps([
                {"profile": "main", "id": "one", "started_at": 1_788_480_000, "model": "claude-opus-5",
                 "input_tokens": 10, "output_tokens": 3, "reasoning_tokens": 2,
                 "cache_write_tokens": 5, "cache_read_tokens": 20},
                {"profile": "worker", "id": "two", "started_at": 1_788_480_000, "input_tokens": 4},
            ]))
            def scan(*args):
                return subprocess.check_output(
                    [sys.executable, str(ROOT / "hermes_true_usage.py"), *args],
                    env={**os.environ, "TOKENSTATS_CACHE_DIR": tmp}, text=True, stderr=subprocess.PIPE)
            mirrored = scan(str(dump), "--exclude-covered-dump-profile", "main", str(report))
            self.assertEqual(json.loads(mirrored)["excludedMonthly"]["2026-09"]["totalTokens"], 40)
            (direct / "hermes-true.json").write_text(mirrored)
            merged = root / "merged"
            subprocess.run([sys.executable, str(ROOT / "merge_token_sources.py"), str(merged),
                            f"cloud:{direct}"], check=True, capture_output=True)
            online = build_ledger(merged)
            offline_dir = root / "offline"
            write_scan(offline_dir, {}, {})
            (offline_dir / "hermes-true.json").write_text(scan())
            offline = build_ledger(offline_dir)
            for before, after in ((offline, online), (online, offline)):
                self.assertEqual(after["totals"]["totalTokens"], 44)
                self.assertEqual(agent_drops.source_drops(before, after), [])
                self.assertEqual(agent_drops.drops(before, after), [])
            dump.write_text("[]")
            with self.assertRaises(subprocess.CalledProcessError):
                scan(str(dump), "--exclude-covered-dump-profile", "main", str(report))
            self.assertEqual(agent_drops.agent_totals(online)["hermes"], 44)
            self.assertEqual(online["agents"]["hermes"]["totals"]["totalTokens"], 4)

    def test_mirror_host_requires_unique_rows_only_in_the_covered_months(self):
        with tempfile.TemporaryDirectory() as tmp:
            direct = pathlib.Path(tmp)
            write_scan(direct, {"claude": {"2026-08": {"claude-opus-5": (10, 0, 0, 0)},
                                            "2026-09": {"claude-opus-5": (40, 0, 0, 0)}}}, {})
            evidence = {"2026-09": {"inputTokens": 40, "outputTokens": 0, "cacheReadTokens": 0,
                                    "cacheCreationTokens": 0, "totalTokens": 40}}
            self.assertEqual(merge.mirror_agent(direct, evidence), "claude")
            host = direct / "agent-claude.json"
            doc = json.loads(host.read_text())
            doc["monthly"].append(dict(doc["monthly"][-1]))
            host.write_text(json.dumps(doc))
            self.assertIsNone(merge.mirror_agent(direct, evidence))

    def test_incomplete_mirror_cannot_double_count_a_retained_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            dump, report = (pathlib.Path(tmp) / n for n in ("dump.json", "report.json"))
            sessions = [{"profile": "main", "id": str(n), "started_at": 1_788_480_000,
                         "model": "claude-opus-5", "input_tokens": n} for n in (40, 20)]
            def scan(rows, total):
                dump.write_text(json.dumps(rows))
                report.write_text(json.dumps({"monthly": [{"period": "2026-09",
                    "inputTokens": total, "totalTokens": total}]}))
                return subprocess.run([sys.executable, str(ROOT / "hermes_true_usage.py"),
                                       str(dump), "--exclude-covered-dump-profile", "main", str(report)],
                                      env={**os.environ, "TOKENSTATS_CACHE_DIR": tmp}, capture_output=True)

            self.assertEqual(scan(sessions, 60).returncode, 0)
            for partial in (39, 60):
                result = scan(sessions[:1], partial)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(result.stdout)
                self.assertIn(b"Cannot separate", result.stderr)
            # Only the active 40 appear in the direct scan. Keep the other
            # 20 in the cache, then allow the full mirror to come back.
            self.assertEqual(json.loads(scan(sessions[:1], 40).stdout)["totals"]["totalTokens"], 20)
            self.assertEqual(json.loads(scan(sessions, 60).stdout)["totals"]["totalTokens"], 0)

    def test_collector_refuses_lost_direct_cloud_history_with_growing_local_usage(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = stale_ledger(total=1_000)
            ledger["sources"] = [{"label": "cloud", "totals": {"totalTokens": 500},
                                  "mirroredHermesTokens": 0}]
            box = CollectorSandbox(tmp, ledger)
            fake = self.fake_counter(box, codex_fails=False, knows_muse=True)
            before = box.digest("tokens.json", "hermes-cache.json")
            audit = box.tmp / "audit"
            result = box.run(CCUSAGE=str(fake), TOKENSTATS_AUDIT_DIR=str(audit))
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("direct cloud 500->0", result.stderr)
            candidate = json.loads((audit / "tokens.json").read_text())
            self.assertGreater(candidate["totals"]["totalTokens"], ledger["totals"]["totalTokens"])
            self.assertEqual(box.digest(*before), before)
            self.assertFalse(box.intercepted())

    def test_agent_drop_guard_names_an_agent_a_failed_scan_erased(self):
        old = {"agents": {"codex": {"totals": {"totalTokens": 39_852_796_916}},
                          "claude": {"totals": {"totalTokens": 90_000_000_000}}}}
        new = {"agents": {"codex": {"totals": {"totalTokens": 22_686_433_567}},
                          "claude": {"totals": {"totalTokens": 90_400_000_000}}}}
        self.assertEqual(agent_drops.drops(old, new), ["codex 39852796916->22686433567"])
        self.assertEqual(agent_drops.drops(old, old), [])
        one = {"agents": {"kimi": {"totals": {"totalTokens": 1_000_000}}}}
        self.assertEqual(agent_drops.drops(one, {"agents": {"kimi": {"totals": {"totalTokens": 996_000}}}}), [],
                         "rounding noise is not a lost source")
        self.assertEqual(agent_drops.drops(one, {"agents": {}}), ["kimi 1000000->0"])
        self.assertEqual(agent_drops.drops({}, new), [], "a first ledger has nothing to lose")
        self.assertEqual(agent_drops.drops(new, {**new, "agents": {**new["agents"], "droid": {}}}), [])

    def fake_counter(self, box, codex_fails, knows_muse=False):
        """A stand-in for turbotokens whose Codex scans fail like the 300 s
        timeouts of 2026-10-20 while every other scan succeeds."""
        comps = {"inputTokens": 1, "outputTokens": 1, "cacheCreationTokens": 1, "cacheReadTokens": 97}
        breakdown = {"modelName": "claude-opus-4-8", **comps, "cost": 0}
        model = {**comps, "totalTokens": 100, "cost": 0}
        def row(key, period):
            return {key: period, **comps, "totalTokens": 100, "totalCost": 0,
                    "modelsUsed": ["claude-opus-4-8"], "modelBreakdowns": [breakdown],
                    "metadata": {"agents": []}, "models": {"claude-opus-4-8": model}}
        fixtures = box.tmp / "fake-counter"
        fixtures.mkdir()
        month = row("period", "2026-10")
        month["agents"] = [{"agent": "claude", **comps, "totalTokens": 100, "totalCost": 0}]
        month["metadata"]["agents"] = ["claude"]
        (fixtures / "monthly.json").write_text(json.dumps({"monthly": [month],
            "totals": {**comps, "totalTokens": 100, "totalCost": 0}}))
        (fixtures / "daily.json").write_text(json.dumps({"daily": [row("period", "2026-10-20")]}))
        (fixtures / "agent.json").write_text(json.dumps({"monthly": [row("month", "2026-10")],
                                                         "totals": {**comps, "totalTokens": 100}}))
        fake = box.bin / "fake-turbotokens"
        codex = "exit 124" if codex_fails else 'cat "$D/agent.json"'
        fake.write_text("#!/bin/sh\n"
                        f"D='{fixtures}'\n"
                        'case "$1" in\n'
                        f"  --help) printf '  {'muse' if knows_muse else 'kimi'}   Show usage commands\\n' ;;\n"
                        '  monthly) cat "$D/monthly.json" ;;\n'
                        '  daily) cat "$D/daily.json" ;;\n'
                        f"  codex) {codex} ;;\n"
                        '  *) cat "$D/agent.json" ;;\n'
                        "esac\n")
        fake.chmod(0o755)
        return fake

    def test_collector_refuses_a_ledger_where_a_failed_scan_erased_an_agent(self):
        """2026-10-20: agent-codex and codex-true timed out and fell back to empty;
        Codex fell from 39.85B to 22.69B while the overall total still grew, so
        the total guard alone published it."""
        with tempfile.TemporaryDirectory() as tmp:
            ledger = stale_ledger(generated_at="2026-10-20T16:14:31Z", total=1_000)
            ledger["agents"]["codex"] = {"totals": {"totalTokens": 10 ** 13}, "monthly": []}
            box = CollectorSandbox(tmp, ledger)
            before = box.digest("tokens.json")
            fake = self.fake_counter(box, codex_fails=True)
            result = box.run(CCUSAGE=str(fake), TOKENSTATS_AUDIT_DIR=str(box.tmp / "audit"))
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("agent total dropped (codex", result.stdout)
            self.assertNotIn("guard accepts", result.stdout)
            self.assertEqual(box.digest("tokens.json"), before)
            self.assertFalse((box.tmp / "audit" / "tokens.json").exists() and "guard accepts" in result.stdout)

    def test_failed_monthly_source_blocks_publication_even_when_no_agent_total_dropped(self):
        with tempfile.TemporaryDirectory() as tmp:
            box = CollectorSandbox(tmp, stale_ledger(total=1_000))
            fake = self.fake_counter(box, codex_fails=True)
            before = box.digest("tokens.json")
            result = box.run(CCUSAGE=str(fake), TOKENSTATS_AUDIT_DIR=str(box.tmp / "audit"))
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("incomplete monthly scan", result.stdout)
            self.assertEqual(before, box.digest("tokens.json"))

    def test_successful_empty_reports_must_agree_with_the_native_scan(self):
        for agent, output, accepted in (("claude", "empty", False), ("muse", "blank", False),
                                        ("droid", "empty", True)):
            with self.subTest(agent=agent), tempfile.TemporaryDirectory() as tmp:
                box = CollectorSandbox(tmp, stale_ledger(total=10))
                fake = self.fake_counter(box, codex_fails=False, knows_muse=True)
                cmd = "exit 0" if output == "blank" else """echo '{"monthly":[],"totals":{}}'"""
                fake.write_text(fake.read_text().replace("  *)", f"  {agent}) {cmd} ;;\n  *)"))
                before = box.digest("tokens.json")
                result = box.run(CCUSAGE=str(fake), TOKENSTATS_AUDIT_DIR=str(box.tmp / "audit"))
                self.assertEqual(result.returncode == 0, accepted, result.stdout + result.stderr)
                self.assertEqual("guard accepts" in result.stdout, accepted)
                self.assertEqual(box.digest("tokens.json"), before)

    def test_collector_accepts_the_same_ledger_when_every_agent_holds(self):
        with tempfile.TemporaryDirectory() as tmp:
            box = CollectorSandbox(tmp, stale_ledger(generated_at="2026-10-20T16:14:31Z", total=1_000))
            fake = self.fake_counter(box, codex_fails=False)
            result = box.run(CCUSAGE=str(fake), TOKENSTATS_AUDIT_DIR=str(box.tmp / "audit"))
            self.assertIn("guard accepts", result.stdout, result.stdout + result.stderr)
            self.assertNotIn("agent total dropped", result.stdout)

    def test_collection_uses_the_time_of_the_first_read_and_refuses_a_suspended_scan(self):
        with tempfile.TemporaryDirectory() as tmp:
            box = CollectorSandbox(tmp, stale_ledger(total=1_000))
            fake = self.fake_counter(box, codex_fails=False)
            # Simulate wall time passing during a successful scan. Only the
            # collector's start time is stubbed. The real clock is unchanged.
            dates = box.home / ".bun/bin"
            dates.mkdir(parents=True)
            stub = dates / "date"
            stub.write_text('#!/bin/sh\nif [ "$*" = "-u +%Y-%m-%dT%H:%M:%SZ" ]; then\n'
                            '  echo "$FIXTURE_START"\nelse\n  exec /bin/date "$@"\nfi\n')
            stub.chmod(0o755)
            before = box.digest("tokens.json")
            now = datetime.datetime.now(datetime.timezone.utc)
            for seconds in (83_654, -600, 30):
                with self.subTest(seconds=seconds):
                    started = (now - datetime.timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")
                    audit = box.tmp / f"audit-{seconds}"
                    result = box.run(CCUSAGE=str(fake), FIXTURE_START=started,
                                     TOKENSTATS_AUDIT_DIR=str(audit))
                    candidate = audit / "tokens.json"
                    if seconds == 30:
                        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                        self.assertEqual(json.loads(candidate.read_text())["generated_at"], started)
                    else:
                        self.assertNotEqual(result.returncode, 0, result.stdout)
                        self.assertIn("scan start", result.stderr)
                        self.assertFalse(candidate.exists())
                    self.assertEqual(box.digest("tokens.json"), before)
                    self.assertEqual(box.intercepted(), [])

    def test_standalone_rebuild_keeps_the_monthly_export_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = pathlib.Path(tmp)
            write_scan(directory, {"claude": {"2026-10": {"model": (8, 9, 1, 2)}}}, {})
            timestamp = self.NOW.timestamp()
            os.utime(directory / "monthly.json", (timestamp, timestamp))
            ledger = build_ledger(directory)
            self.assertEqual(ledger["generated_at"], self.NOW.strftime("%Y-%m-%dT%H:%M:%SZ"))
            self.assertEqual(ledger["totals"]["totalTokens"], 20)
            self.assertIsNotNone(reconcile.stale_reason(ledger, self.NOW + datetime.timedelta(hours=24)))

    def test_standalone_rebuild_can_be_compared_with_only_one_active_agent(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = pathlib.Path(tmp)
            write_scan(directory, {"claude": {"2026-10": {"model": (8, 9, 1, 2)}}}, {})
            ledger = build_ledger(directory)
            tokens = reconcile.build_payload(ledger)["tokens"]
            self.assertEqual(tokens["total"], 20)
            self.assertEqual(tokens["apps_used"], 1)
            self.assertEqual(tokens["by_agent"], [{"name": "claude", "tokens": 20}])
            ledger["agents"]["grokbot"] = {"totals": {"totalTokens": 0, "totalCost": 0.07}}
            self.assertIn({"name": "grokbot", "tokens": 0}, reconcile.build_payload(ledger)["tokens"]["by_agent"])
            for invalid in ({}, {"totalTokens": -1}, {"totalTokens": True}):
                ledger["agents"]["claude"]["totals"] = invalid
                with self.assertRaisesRegex(ValueError, "invalid total for agent claude"):
                    reconcile.build_payload(ledger)

    def test_incomplete_reconcile_payload_stops_before_keychain_or_post(self):
        with patch.object(reconcile, "build_payload", side_effect=ValueError("invalid agent")):
            code, server, reads, out = self.run_reconcile(2_000_000)
        self.assertEqual((code, server.posts, reads), (2, [], []), out)
        self.assertIn("REFUSED", out)

    def test_monthly_reader_returning_success_after_deadline_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            box = CollectorSandbox(tmp, stale_ledger(total=1_000))
            fake = self.fake_counter(box, codex_fails=False)
            tools = box.home / ".bun/bin"
            tools.mkdir(parents=True)
            timeout = tools / "timeout"
            # The external timer paused during sleep and the reader returned 0.
            timeout.write_text('#!/bin/sh\nshift\nsleep 2\nexec "$@"\n')
            timeout.chmod(0o755)
            audit = box.tmp / "audit"
            before = box.digest("tokens.json")
            for limit in ("1", "1s", "1.0"):
                with self.subTest(limit=limit):
                    result = box.run(CCUSAGE=str(fake), TOKENSTATS_SCAN_TIMEOUT=limit,
                                     TOKENSTATS_AUDIT_DIR=str(audit))
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("monthly timed out", result.stdout)
                    self.assertNotIn("1ss", result.stdout)
                    self.assertFalse((audit / "tokens.json").exists())
                    self.assertEqual(box.digest("tokens.json"), before)
                    self.assertEqual(box.intercepted(), [])

    def test_strict_pricing_keeps_published_ledger_when_a_month_is_repriced(self):
        with tempfile.TemporaryDirectory() as tmp:
            box = CollectorSandbox(tmp, stale_ledger(total=1_000))
            fake = self.fake_counter(box, codex_fails=False)
            audit = box.tmp / "audit"
            options = {"CCUSAGE": str(fake), "TOKENSTATS_AUDIT_DIR": str(audit)}
            first = box.run(**options)
            self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
            ledger = json.loads((audit / "tokens.json").read_text())
            ledger["monthly"][0]["modelBreakdowns"][0]["listValue"] += 50
            (box.repo / "data/tokens.json").write_text(json.dumps(ledger))
            before = box.digest("tokens.json")
            second = box.run(**options, TOKENSTATS_STRICT_PRICING="1")
            self.assertNotEqual(second.returncode, 0)
            self.assertIn("unchanged token counts", second.stderr)
            self.assertNotIn("guard accepts", second.stdout)
            self.assertEqual(before, box.digest("tokens.json"))
            self.assertNotEqual(json.loads((audit / "tokens.json").read_text()), ledger)

    def test_collector_aborts_on_corrupt_cursor_cache_before_rewriting_ledger(self):
        with tempfile.TemporaryDirectory() as tmp:
            box = CollectorSandbox(tmp, stale_ledger(total=1_000))
            cache = box.repo / "data" / "cursor-cache.json"
            cache.write_text('{"monthly":')
            before = box.digest("tokens.json", "cursor-cache.json")
            fake = self.fake_counter(box, codex_fails=False)
            result = box.run(CCUSAGE=str(fake), TOKENSTATS_AUDIT_DIR=str(box.tmp / "audit"))
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("Cursor cache is invalid; keeping previous tokens.json", result.stdout)
            self.assertEqual(box.digest("tokens.json", "cursor-cache.json"), before)

    def test_collector_refuses_even_a_small_lifetime_total_decrease(self):
        # A missing slice can be less than 2% while individual agent totals
        # still hold. The published lifetime total must not move backwards.
        with tempfile.TemporaryDirectory() as tmp:
            box = CollectorSandbox(tmp, stale_ledger(total=1_000))
            fake = self.fake_counter(box, codex_fails=False)
            audit = box.tmp / "audit"
            first = box.run(CCUSAGE=str(fake), TOKENSTATS_AUDIT_DIR=str(audit))
            self.assertIn("guard accepts", first.stdout, first.stdout + first.stderr)
            candidate = json.loads((audit / "tokens.json").read_text())
            candidate["totals"]["totalTokens"] += 1
            candidate["corrections"]["codexCumulativeAdjusted"] = True
            candidate["agents"] = {}
            (box.repo / "data" / "tokens.json").write_text(json.dumps(candidate))
            before = box.digest("tokens.json")
            result = box.run(CCUSAGE=str(fake), TOKENSTATS_AUDIT_DIR=str(audit))
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("keeping previous tokens.json", result.stdout)
            self.assertEqual(box.digest("tokens.json"), before)

    def test_reader_selection_orders_numeric_versions_and_handles_broken_installs(self):
        selector = load_module("select_counter")
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            self.assertIsNone(selector.newest_reader([root / "absent"]))
            readers = []
            for i, value in enumerate(("1.9.8", "1.10.0", "1.10.0", "2.0.0-beta")):
                path = root / f"reader {i}"
                path.write_text(f"#!/bin/sh\necho turbotokens {value}\n")
                path.chmod(0o755)
                readers.append(path)
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(selector.newest_reader(readers), ((1, 10, 0), readers[1]))
                with self.assertRaises(ValueError):
                    selector.newest_reader([readers[-1]])
                with patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("reader", 5)):
                    self.assertIsNone(selector.native_version(readers[0]))

    def test_new_native_agents_reuse_the_monthly_reading_and_keep_loss_detection(self):
        with tempfile.TemporaryDirectory() as tmp:
            box = CollectorSandbox(tmp, stale_ledger(total=1_000))
            fake = self.fake_counter(box, codex_fails=False)
            monthly = box.tmp / "fake-counter/monthly.json"
            original = json.loads(monthly.read_text())
            report = json.loads(monthly.read_text())
            month = report["monthly"][0]
            for name, count, cost in (("openrouter", 12000, 0.02), ("grokbot", 0, 0.05),
                                      ("t3code", 25, 0), ("antigravity", 197, 0.000567)):
                counts = {"inputTokens": count, "outputTokens": 0, "cacheReadTokens": 0,
                          "cacheCreationTokens": 0}
                model = {"modelName": "sample/" + name, **counts, "cost": cost}
                month["agents"].append({"agent": name, **counts, "totalTokens": count,
                                         "totalCost": cost, "modelBreakdowns": [model],
                                         "private": "should-never-be-copied"})
                month["metadata"]["agents"].append(name)
                month["modelBreakdowns"].append(model)
                for row in [month, report["totals"]]:
                    row["inputTokens"] += count
                    row["totalTokens"] += count
                    row["totalCost"] += cost
            def collect(value, name):
                monthly.write_text(json.dumps(value))
                audit = box.tmp / name
                result = box.run(CCUSAGE=str(fake), TOKENSTATS_AUDIT_DIR=str(audit))
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                return json.loads((audit / "tokens.json").read_text())
            old = collect(original, "old")
            new = collect(report, "new")
            self.assertNotIn("openrouter", old["agents"])
            self.assertEqual(new["totals"]["totalTokens"] - old["totals"]["totalTokens"], 12222)
            self.assertAlmostEqual(new["totals"]["totalCost"] - old["totals"]["totalCost"], 0.070567)
            self.assertNotIn("antigravity", old["agents"])
            anti = new["agents"]["antigravity"]
            self.assertEqual(anti["totals"]["totalTokens"], 197)
            self.assertEqual(anti["monthly"][0]["models"]["sample/antigravity"]["totalTokens"], 197)
            self.assertAlmostEqual(anti["totals"]["totalCost"], 0.000567)
            self.assertEqual(new["agents"]["openrouter"]["totals"]["totalTokens"], 12000)
            self.assertEqual(new["agents"]["t3code"]["totals"]["totalTokens"], 25)
            self.assertEqual(new["agents"]["grokbot"]["totals"]["totalCost"], 0.05)
            self.assertNotIn("should-never-be-copied", json.dumps(new))
            old["totals"]["totalTokens"] = new["totals"]["totalTokens"] + 1
            losses = agent_drops.drops(new, old)
            self.assertIn("antigravity 197->0", losses)
            self.assertIn("openrouter 12000->0", losses)
            self.assertIn("grokbot 2026-10 recorded cost 0.05->0", losses)

    def test_nested_model_totals_must_match_the_agent_before_projection(self):
        row = {"agent": "openrouter", "inputTokens": 10, "outputTokens": 0,
               "cacheReadTokens": 0, "cacheCreationTokens": 0, "totalTokens": 10, "totalCost": 0.1}
        model = {key: row[key] for key in COMPONENT_KEYS}
        model.update(modelName="sample/main", cost=0.1)
        source = {"monthly": [{"period": "2026-10", "agents": [row]}]}
        for change in ({"inputTokens": 500000}, {"cost": 1000}, {"outputTokens": -10}):
            row["modelBreakdowns"] = [{**model, **change}]
            with self.assertRaises(ValueError):
                merge.unified_agent_reports([source])
        row["modelBreakdowns"] = [model]
        report = merge.unified_agent_reports([source])["openrouter"]
        self.assertEqual(report["monthly"][0]["models"]["sample/main"]["totalTokens"], 10)

    def test_recorded_charges_cannot_disappear_behind_a_busier_month(self):
        def ledger(first, second):
            return {"agents": {name: {"monthly": [{"month": "2026-09", "totalCost": first},
                                                  {"month": "2026-10", "totalCost": second}]}
                               for name in ("openrouter", "grokbot", "t3code", "claude")}}
        before = ledger(0.05, 0)
        self.assertEqual(agent_drops.drops(before, ledger(0.05 - 1e-16, 1)), [])
        self.assertEqual(agent_drops.drops(before, ledger(0.01, 20)), [
            "openrouter 2026-09 recorded cost 0.05->0.01",
            "grokbot 2026-09 recorded cost 0.05->0.01",
        ])

    def test_collector_uses_the_newest_installed_reader_for_every_native_scan(self):
        with tempfile.TemporaryDirectory() as tmp:
            box = CollectorSandbox(tmp, stale_ledger(total=1_000))
            fake = self.fake_counter(box, codex_fails=False, knows_muse=True)
            local = box.home / ".local/bin/turbotokens"
            bundled = box.tmp / "Example App/Contents/Resources/turbotokens"
            trace = box.tmp / "reader.calls"
            collector = box.repo / "scripts/collect_tokens.sh"
            # Keep auto-discovery entirely inside the sandbox, even on a Mac
            # with multiple native versions installed.
            source = collector.read_text()
            for system in ("/usr/local/bin", "/opt/homebrew/bin"):
                source = source.replace(system + "/turbotokens", str(box.tmp / "absent/turbotokens"))
            source = source.replace("/Applications/commits.sh.app/Contents/Resources/turbotokens",
                                    str(bundled))
            collector.write_text(source)
            for path, version in ((local, "1.1.8"), (bundled, "1.4.1")):
                path.parent.mkdir(parents=True)
                path.write_text("#!/bin/sh\n"
                                f'if [ "$1" = --version ]; then echo "turbotokens {version}"; exit; fi\n'
                                f'echo "{version} $1" >> "{trace}"\n'
                                f'exec "{fake}" "$@"\n')
                path.chmod(0o755)
            for override, version in (("", "1.4.1"), (str(local), "1.1.8"), (str(bundled), "1.4.1")):
                with self.subTest(override=override):
                    trace.write_text("")
                    audit = box.tmp / ("auto" if not override else "explicit-" + version)
                    before = box.digest("tokens.json", "grok-cache.json")
                    result = box.run(CCUSAGE=override, TOKENSTATS_AUDIT_DIR=str(audit),
                                     TOKENSTATS_STRICT_SCANS="1")
                    self.assertIn("guard accepts", result.stdout, result.stdout + result.stderr)
                    calls = [line.split() for line in trace.read_text().splitlines()]
                    self.assertEqual({v for v, _ in calls}, {version})
                    self.assertEqual([op for _, op in calls],
                                     ["monthly", "daily", "--help", "claude", "codex", "droid",
                                      "kimi", "opencode", "muse"])
                    self.assertEqual(box.digest("tokens.json", "grok-cache.json"), before)

    def test_collector_scans_muse_only_when_the_counter_knows_it(self):
        """Muse needs turbotokens 1.1.6+; an older counter's `muse --help`
        still exits 0, so only its root help can tell."""
        for knows_muse in (True, False):
            with self.subTest(knows_muse=knows_muse), tempfile.TemporaryDirectory() as tmp:
                box = CollectorSandbox(tmp, stale_ledger(generated_at="2026-10-20T16:14:31Z", total=1_000))
                fake = self.fake_counter(box, codex_fails=False, knows_muse=knows_muse)
                audit = box.tmp / "audit"
                result = box.run(CCUSAGE=str(fake), TOKENSTATS_AUDIT_DIR=str(audit),
                                 TOKENSTATS_STRICT_SCANS="1")
                self.assertIn("guard accepts", result.stdout, result.stdout + result.stderr)
                scans = (audit / "scan-times.txt").read_text()
                for name in ("codex", "kimi"):
                    self.assertEqual(scans.count(f"agent-{name} ok"), 1)
                    self.assertNotIn(f"{name}-true", scans)
                agents = json.loads((audit / "tokens.json").read_text())["agents"]
                if knows_muse:
                    self.assertEqual(agents["muse"]["totals"]["totalTokens"], 100)
                else:
                    self.assertNotIn("muse", agents)
                    self.assertNotIn("agent-muse", (audit / "scan-times.txt").read_text())

    def test_all_native_labels_fit_the_wrapped_card_and_receipt(self):
        data = common.load_tokens()
        for agent in build.UNIFIED_AGENTS:
            data["agents"][agent] = {"totals": {"totalTokens": 12000, "outputTokens": 150}}
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            with patch("common.ROOT", root), patch("common.ASSETS", root / "assets"):
                update_readme.render_wrapped.render({}, data)
                update_readme.render_receipt.render({}, data)
            receipt = " ".join(ET.parse(root / "assets/receipt.svg").getroot().itertext())
            svg = ET.parse(root / "assets/wrapped.svg").getroot()
            labels = [node for node in svg.iter("{http://www.w3.org/2000/svg}text")
                      if node.text and node.text.endswith("%") and node.get("font-size") == "11"]
            for agent in build.UNIFIED_AGENTS:
                name = common.AGENT_LABELS[agent]
                self.assertIn(name, receipt)
                self.assertIn(name + " <1%", [node.text for node in labels])
            self.assertIn("150 (<1%)", receipt)
            self.assertEqual(common.share_label(0, 1000), "0%")
            self.assertEqual(common.share_label(1, 100), "1%")
            for node in labels:
                self.assertLessEqual(float(node.get("x")) + 7 * len(node.text), 1130)
                self.assertLess(float(node.get("y")), 470)

    def test_every_ledger_agent_has_a_readme_label_and_color(self):
        """render_receipt/render_wrapped index AGENT_LABELS[name]; an agent the
        ledger can emit without a label would crash the README render."""
        for name in [*merge.AGENTS, *build.UNIFIED_AGENTS, "cursor", "grok", "hermes"]:
            self.assertIn(name, common.AGENT_LABELS)
            self.assertIn(name, common.AGENT_COLORS)

    def test_build_adds_a_muse_row_only_from_a_muse_scan(self):
        usage = {
            "claude": {"2026-10": {"claude-opus-4-8": (100, 10, 0, 900)}},
            "muse": {"2026-10": {"muse-wonder-1.0": (40, 5, 0, 360)}},
        }
        with tempfile.TemporaryDirectory() as tmp:
            directory = pathlib.Path(tmp) / "scan"
            write_scan(directory, usage, {"2026-10-24": (140, 15, 0, 1260)})
            without = build_ledger(directory)
            month = {"month": "2026-10", **usage_row((40, 5, 0, 360)), "totalCost": 0.0,
                     "models": {"muse-wonder-1.0": usage_row((40, 5, 0, 360))}}
            del month["cost"]
            totals = {k: month[k] for k in COMPONENT_KEYS + ["totalTokens", "totalCost"]}
            (directory / "agent-muse.json").write_text(json.dumps({"totals": totals, "monthly": [month]}))
            ledger = build_ledger(directory)
        self.assertNotIn("muse", without["agents"])
        self.assertEqual(ledger["agents"]["muse"]["totals"]["totalTokens"], 405)
        # The headline already counted Muse through the unified monthly scan.
        self.assertEqual(ledger["totals"]["totalTokens"], without["totals"]["totalTokens"])

    def test_audit_run_keeps_side_caches_and_ledger_out_of_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            box = CollectorSandbox(tmp, stale_ledger())
            # One new Grok inference, so grok_true_usage.py must rewrite its cache.
            (box.grok_home / "logs" / "unified.jsonl").write_text(json.dumps({
                "msg": "shell.turn.inference_done", "ts": "2026-10-17T10:00:00.000Z",
                "sid": "sandbox-session", "ctx": {"prompt_tokens": 100, "cached_prompt_tokens": 40,
                                                  "completion_tokens": 7, "loop_index": 0},
            }) + "\n")
            names = ("tokens.json", "grok-cache.json", "hermes-cache.json", "cursor-cache.json")
            before = box.digest(*names)
            audit = box.tmp / "audit"
            result = box.run(TOKENSTATS_AUDIT_DIR=str(audit))
            self.assertIn("audit mode", result.stdout, result.stderr)
            self.assertEqual(box.digest(*names), before)  # data/ byte-identical
            status = subprocess.run(["git", "-C", str(box.repo), "status", "--porcelain", "--", "data"],
                                    capture_output=True, text=True, check=True).stdout
            self.assertEqual(status, "")
            grok = json.loads((audit / "cache" / "grok-cache.json").read_text())
            self.assertIn("2026-10", grok["monthly"])
            self.assertTrue(any("sandbox-session" in seen for seen in grok["seen"]))
            for name in ("hermes-cache.json", "cursor-cache.json"):
                if (box.repo / "data" / name).exists():
                    self.assertTrue((audit / "cache" / name).exists(), name)
            self.assertEqual(box.intercepted(), [])

    # --- reconcile guards (network mocked) ------------------------------------

    NOW = datetime.datetime(2026, 10, 18, 12, 0, tzinfo=datetime.timezone.utc)

    def run_reconcile(self, server_total, ledger_age_hours=0.25, extra=(),
                      ledger_flag=False, ledger_total=1_000_000, by_model=None, clock=None):
        """Run main() against a temp ledger with curl and the Keychain mocked.
        The temp file stands in for data/tokens.json (reconcile.LEDGER) unless
        ledger_flag passes it with --ledger instead."""
        with tempfile.TemporaryDirectory() as tmp:
            ledger = {
                "generated_at": (self.NOW - datetime.timedelta(hours=ledger_age_hours))
                .strftime("%Y-%m-%dT%H:%M:%SZ"),
                "totals": {"totalTokens": ledger_total, "inputTokens": 100_000,
                           "outputTokens": 50_000, "cacheCreationTokens": 50_000,
                           "cacheReadTokens": 800_000, "totalCost": 10.0,
                           "listValueUsd": 12.0},
                "monthly": [{"period": "2026-10", "modelBreakdowns": [{
                    "modelName": "claude-opus-4-8", "inputTokens": 100_000,
                    "outputTokens": 50_000, "cacheCreationTokens": 50_000,
                    "cacheReadTokens": 800_000, "cost": 10.0, "listValue": 12.0}]}],
                "agents": {"claude": {"totals": {"totalTokens": 1_000_000}}},
            }
            path = pathlib.Path(tmp) / "tokens.json"
            path.write_text(json.dumps(ledger))
            server = FakeServer(server_total, by_model)
            keychain_reads = []
            saved = reconcile._curl, reconcile.keychain_token, reconcile.LEDGER
            reconcile._curl = server
            reconcile.keychain_token = lambda: keychain_reads.append(1) or "test-token"
            argv = list(extra)
            if ledger_flag:
                argv += ["--ledger", str(path)]
            else:
                reconcile.LEDGER = path
            out = io.StringIO()
            try:
                with contextlib.redirect_stdout(out):
                    code = reconcile.main(argv, clock=clock or (lambda: self.NOW))
            finally:
                reconcile._curl, reconcile.keychain_token, reconcile.LEDGER = saved
        return code, server, keychain_reads, out.getvalue()

    def test_inflated_model_rows_are_replaced_without_lowering_the_total(self):
        # Oct 21: rows summed to 1.85x the total while the total sat within 2%.
        inflated = [{"name": "claude-opus-5-5", "in": 1, "out": 1, "cacheRead": 1_850_000, "cacheWrite": 0}]
        code, server, _, out = self.run_reconcile(990_000, by_model=inflated)
        self.assertEqual((code, len(server.posts)), (0, 1), out)
        payload = json.loads(server.posts[0][server.posts[0].index("--data-binary") + 1])
        self.assertEqual(payload["tokens"]["total"], 1_000_000)
        self.assertEqual(sum(r["in"] + r["out"] + r["cacheRead"] + r["cacheWrite"]
                             for r in payload["tokens"]["by_model"]), 1_000_000)
        self.assertIn("model rows sum to", out)
        # Above the ledger the counter never goes down for a model fix.
        code, server, keychain_reads, out = self.run_reconcile(1_010_000, by_model=inflated)
        self.assertEqual((code, server.posts, keychain_reads), (0, [], []), out)
        self.assertIn("never lowers", out)
        # Rows that roughly match the total leave everything alone.
        matching = [{"name": "claude-opus-5-5", "in": 0, "out": 0, "cacheRead": 1_020_000, "cacheWrite": 0}]
        code, server, _, out = self.run_reconcile(990_000, by_model=matching)
        self.assertEqual((code, server.posts), (0, []), out)
        # A stale ledger still refuses first, model drift or not.
        code, server, _, out = self.run_reconcile(990_000, ledger_age_hours=3, by_model=inflated)
        self.assertEqual((code, server.calls), (2, []), out)

    def test_reconcile_refuses_a_stale_ledger_without_any_network_call(self):
        code, server, keychain_reads, out = self.run_reconcile(2_000_000, ledger_age_hours=3)
        self.assertEqual(code, 2)
        self.assertEqual(server.calls, [])
        self.assertEqual(keychain_reads, [])
        self.assertIn("REFUSED", out)

    def test_reconcile_rechecks_time_after_waits_before_adjusting_the_server(self):
        for pause_at in ("server read", "keychain"):
            for server_total in (950_000, 2_000_000):
                with self.subTest(pause_at=pause_at, server_total=server_total):
                    resumed = self.NOW + datetime.timedelta(hours=23)
                    times = iter([self.NOW, resumed if pause_at == "server read" else self.NOW, resumed])
                    code, server, reads, out = self.run_reconcile(
                        server_total, extra=["--force"], clock=lambda: next(times))
                    self.assertEqual(code, 2, out)
                    self.assertIn("REFUSED", out)
                    self.assertEqual(server.posts, [])
                    self.assertEqual(len(reads), int(pause_at == "keychain"))

    def test_comparison_expires_even_while_a_ledger_is_still_fresh(self):
        for seconds in (-1, 90, 91):
            with self.subTest(seconds=seconds):
                times = iter([self.NOW, self.NOW, self.NOW + datetime.timedelta(seconds=seconds)])
                code, server, _, out = self.run_reconcile(2_000_000, clock=lambda: next(times))
                self.assertEqual(code, 0 if seconds == 90 else 2, out)
                self.assertEqual(len(server.posts), int(seconds == 90))

    def test_reconcile_refuses_a_backwards_step_between_checks_and_expired_dry_runs(self):
        for server_total in (950_000, 2_000_000):
            times = iter(self.NOW + datetime.timedelta(seconds=n) for n in (0, 2, 1))
            code, server, _, out = self.run_reconcile(server_total, clock=lambda: next(times))
            self.assertEqual((code, server.posts), (2, []), out)
        for extra in ([], ["--dry-run"]):
            times = iter([self.NOW, self.NOW + datetime.timedelta(seconds=91)])
            code, server, reads, out = self.run_reconcile(
                2_000_000 if extra else 1_000_000, extra=extra, clock=lambda: next(times))
            self.assertEqual((code, server.posts, reads), (2, [], []), out)
            self.assertNotIn("WOULD POST", out)

    def test_reconcile_lowers_production_only_at_the_inflation_floor(self):
        code, server, _, out = self.run_reconcile(2_000_000)
        self.assertEqual(code, 0)
        self.assertEqual(len(server.posts), 1)
        payload = json.loads(server.posts[0][server.posts[0].index("--data-binary") + 1])
        self.assertTrue(payload["reconcile"])
        self.assertEqual(payload["tokens"]["total"], 1_000_000)
        self.assertIn("lower", out)

        for above in (1_030_000, 1_099_000):
            code, server, keychain_reads, out = self.run_reconcile(above)
            self.assertEqual((code, server.posts, keychain_reads), (0, [], []), above)
            self.assertIn("not lowering", out)

    def test_reconcile_raises_production_past_two_percent_drift(self):
        code, server, _, out = self.run_reconcile(950_000)
        self.assertEqual(code, 0)
        self.assertEqual(len(server.posts), 1)
        self.assertIn("raise", out)
        code, server, _, _ = self.run_reconcile(985_000)
        self.assertEqual((code, server.posts), (0, []))

    def test_reconcile_dry_run_reports_without_keychain_or_post(self):
        code, server, keychain_reads, out = self.run_reconcile(2_000_000, extra=["--dry-run"])
        self.assertEqual(code, 0)
        self.assertEqual(server.posts, [])
        self.assertEqual(len(server.calls), 1)  # the read-only GET
        self.assertEqual(keychain_reads, [])
        self.assertIn("WOULD POST", out)
        self.assertIn("total=1,000,000", out)

    def test_reconcile_ledger_flag_is_always_a_dry_run(self):
        # Reviewer probe: a fresh 97.8B audit build passed with --ledger used
        # to POST and lower 131.6B production (1.346x is past the 1.10x floor).
        for extra in ((), ("--force",)):
            code, server, keychain_reads, out = self.run_reconcile(
                1_346_000, ledger_flag=True, extra=extra)
            self.assertEqual(code, 0)
            self.assertEqual(server.posts, [], extra)
            self.assertEqual(keychain_reads, [], extra)
            self.assertIn("--ledger audits only", out)
            self.assertIn("WOULD POST", out)

    def test_reconcile_refuses_unusable_server_or_ledger_totals(self):
        for total in (0, None, MISSING, "131573155351", True, -5, 1.5, float("nan")):
            code, server, keychain_reads, out = self.run_reconcile(total)
            self.assertEqual(code, 2, total)
            self.assertEqual(server.posts, [], total)
            self.assertEqual(keychain_reads, [], total)
            self.assertIn("REFUSED", out)
            self.assertIn("server total", out)
        for total in (0, True, None, "1000000"):
            code, server, keychain_reads, out = self.run_reconcile(2_000_000, ledger_total=total)
            self.assertEqual((code, server.calls, keychain_reads), (2, [], []), total)
            self.assertIn("ledger total", out)
        # A whole-number float total is a count (JSON has no int type).
        code, server, _, _ = self.run_reconcile(2_000_000.0)
        self.assertEqual((code, len(server.posts)), (0, 1))

    # --- cursor dashboard time budget -----------------------------------------

    def test_cursor_fetches_newest_months_first_and_caches_the_rest(self):
        months = [(f"2026-{m:02d}", m, m) for m in range(1, 11)]
        cache = {f"2026-{m:02d}": {"month": f"2026-{m:02d}", "inputTokens": 1, "outputTokens": 0,
                                    "cacheCreationTokens": 0, "cacheReadTokens": 0,
                                    "totalTokens": 1, "totalCost": 0.0, "models": {}}
                 for m in range(1, 10)}
        clock = {"t": 0.0}
        fetched = []

        def fetch(s_ms, e_ms):
            clock["t"] += 40  # every request is slow
            fetched.append(s_ms)
            return {"aggregations": [{"modelIntent": "gpt-5", "inputTokens": 10 * s_ms}]}

        out, degraded = cursor_usage.collect(months, fetch, cache, clock=lambda: clock["t"],
                                             budget=100, sleep=lambda _: None)
        self.assertEqual(fetched, [10, 9, 8])  # newest first, then the budget ran out
        by_month = {r["month"]: r["totalTokens"] for r in out["monthly"]}
        self.assertEqual(by_month["2026-10"], 100)  # the current month is live
        self.assertEqual(by_month["2026-08"], 80)
        self.assertEqual(by_month["2026-01"], 1)    # served from cache
        self.assertEqual([r["month"] for r in out["monthly"]], sorted(by_month))
        self.assertEqual(out["totals"]["totalTokens"], sum(by_month.values()))
        self.assertEqual(len(degraded), 7)

        def forbidden(s_ms, e_ms):
            raise urllib.error.HTTPError("u", 401, "no", {}, None)
        with self.assertRaises(urllib.error.HTTPError):
            cursor_usage.collect(months, forbidden, cache, clock=lambda: 0, sleep=lambda _: None)

    def test_cursor_preserves_cached_month_when_dashboard_returns_fewer_tokens(self):
        months = [("2026-09", 1, 2)]
        prior = cursor_usage.month_entry("2026-09", [
            {"modelIntent": "gpt-5", "inputTokens": 100, "totalCents": 250},
        ])
        cache = {"2026-09": prior}
        for aggs in ([], [{"modelIntent": "gpt-5", "inputTokens": 99}]):
            with self.subTest(aggregations=aggs):
                out, degraded = cursor_usage.collect(months, lambda *_: {"aggregations": aggs},
                    cache, clock=lambda: 0, sleep=lambda _: None)
                self.assertEqual(out["monthly"], [prior])
                self.assertEqual(out["totals"]["totalTokens"], 100)
                self.assertEqual(degraded, ["2026-09 (dashboard token decrease)"])

        # New usage and a corrected price at the same token count stay live.
        for tokens in (100, 101):
            out, degraded = cursor_usage.collect(months, lambda *_: {"aggregations": [
                {"modelIntent": "gpt-5", "inputTokens": tokens, "totalCents": 100},
            ]}, cache, clock=lambda: 0, sleep=lambda _: None)
            self.assertEqual(out["totals"]["totalTokens"], tokens)
            self.assertEqual(out["totals"]["totalCost"], 1.0)
            self.assertEqual(degraded, [])

        # A malformed cached count must not crash an otherwise healthy scan.
        malformed = {"2026-09": {**prior, "totalTokens": "100"}}
        out, degraded = cursor_usage.collect(months, lambda *_: {"aggregations": [
            {"modelIntent": "gpt-5", "inputTokens": 101},
        ]}, malformed, clock=lambda: 0, sleep=lambda _: None)
        self.assertEqual(out["totals"]["totalTokens"], 101)
        self.assertEqual(degraded, [])

    @staticmethod
    def token_event(input_tokens, cached_tokens, output_tokens, total_tokens, timestamp):
        return {
            "type": "event_msg",
            "timestamp": timestamp,
            "payload": {
                "type": "token_count",
                "info": {"total_token_usage": {
                    "input_tokens": input_tokens,
                    "cached_input_tokens": cached_tokens,
                    "output_tokens": output_tokens,
                    "total_tokens": total_tokens,
                }},
            },
        }

    def test_failed_daily_scan_keeps_the_published_daily_window(self):
        previous = {"generated_at": "a", "totals": {"totalTokens": 5}, "daily": [{"period": "2026-10-31"}], "agents": {}}
        built = {"generated_at": "b", "totals": {"totalTokens": 6}, "daily": [], "agents": {}}
        ledger, carried = carry_daily.carry_forward(previous, built)
        self.assertTrue(carried)
        self.assertEqual(ledger["daily"], previous["daily"])
        self.assertEqual(ledger["totals"], built["totals"])
        self.assertEqual(list(ledger), list(built))  # key order unchanged
        # A build that has its own rows, or nothing to carry, is left alone.
        fresh = {**built, "daily": [{"period": "2026-11-01"}]}
        self.assertEqual(carry_daily.carry_forward(previous, fresh), (fresh, False))
        self.assertEqual(carry_daily.carry_forward({"daily": []}, built), (built, False))

    def test_carry_daily_rewrites_only_the_built_ledger(self):
        with tempfile.TemporaryDirectory() as tmp:
            published = pathlib.Path(tmp, "tokens.json")
            built = pathlib.Path(tmp, "tokens.out")
            published.write_text(json.dumps({"daily": [{"period": "2026-10-31"}]}))
            built.write_text(json.dumps({"totals": {}, "daily": []}))
            before = published.read_bytes()
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(carry_daily.main(str(published), str(built)), 0)
            self.assertIn("kept 1", out.getvalue())
            self.assertEqual(json.loads(built.read_text())["daily"], [{"period": "2026-10-31"}])
            self.assertNotIn("\n", built.read_text())
            self.assertEqual(published.read_bytes(), before)
            # No published ledger yet: nothing to carry, the build is untouched.
            published.unlink()
            built.write_text('{"daily": []}')
            self.assertEqual(carry_daily.main(str(published), str(built)), 0)
            self.assertEqual(built.read_text(), '{"daily": []}')

    def test_collector_carries_daily_only_after_a_recorded_daily_failure(self):
        script = (ROOT / "collect_tokens.sh").read_text()
        build = script.index('build_tokens_json.py" "$MERGED"')
        hook = script.index("if grep -q '^daily ' \"$SCAN_FAILURES\"; then")
        guard = script.index("# --- safety: all-time totals normally only grow")
        self.assertLess(build, hook)
        self.assertLess(hook, guard)
        self.assertIn('carry_daily.py" data/tokens.json "$TMP/tokens.out"', script[hook:guard])


if __name__ == "__main__":
    unittest.main()
