import copy
import json
from pathlib import Path
import tempfile
import unittest

import test_token_pipeline as pipeline
from project_native_agents import project
from validate_monthly_scope import validate, validate_agents


def fixture():
    usage = {"inputTokens": 10, "outputTokens": 3, "cacheReadTokens": 5,
             "cacheCreationTokens": 0, "totalTokens": 20, "totalCost": 2.5}
    return {"monthly": [{"period": "2026-10", **usage,
                         "metadata": {"agents": ["new-agent"]},
                         "modelBreakdowns": [{"modelName": "shared", **{k: v for k, v in usage.items()
                                              if k not in ("totalTokens", "totalCost")}, "cost": 2.5}],
                         "agents": [{"agent": "new-agent", **usage}]}], "totals": usage.copy()}


class MonthlyScopeTests(unittest.TestCase):
    def test_absent_agent_cannot_hide_activity_under_an_empty_headline(self):
        report = fixture()
        month = report["monthly"][0]
        month["agents"][0]["modelBreakdowns"] = month["modelBreakdowns"]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "monthly.json"
            path.write_text(json.dumps(report))
            agent = path.parent / "agent-codex.json"
            for evidence in ({"inputTokens": 1}, {"cacheReadTokens": 1}, {"outputTokens": 1},
                             {"cacheCreationTokens": 1}, {"totalCost": 0.01}, {"costUSD": 0.01},
                             {"models": {"name": {"inputTokens": 1}}},
                             {"modelBreakdowns": [{"modelName": "other", "cost": 0.01}]}):
                for position in ("month", "totals"):
                    with self.subTest(evidence=evidence, position=position):
                        row = {"month": month["period"], "totalTokens": 0}
                        totals = {"totalTokens": 0}
                        (row if position == "month" else totals).update(evidence)
                        agent.write_text(json.dumps({"monthly": [row], "totals": totals}))
                        with self.assertRaisesRegex(ValueError, "Activity for codex absent"):
                            validate_agents(path, ["codex"])

    def test_present_fee_only_agent_is_not_mistaken_for_an_absent_agent(self):
        report = fixture()
        month = report["monthly"][0]
        month["metadata"]["agents"] = ["codex"]
        row = month["agents"][0]
        row["agent"] = "codex"
        row["modelBreakdowns"] = month["modelBreakdowns"]
        for target in (month, report["totals"], row, row["modelBreakdowns"][0]):
            for key in target.keys() & {"inputTokens", "outputTokens", "cacheReadTokens", "totalTokens"}:
                target[key] = 0
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "monthly.json"
            path.write_text(json.dumps(report))
            codex = project(report)["codex"]
            self.assertEqual(codex["totals"]["totalCost"], 2.5)
            (path.parent / "agent-codex.json").write_text(json.dumps(codex))
            validate_agents(path, ["codex"])

    def test_projected_rows_keep_shared_models_quotes_and_provider_totals(self):
        report = fixture()
        month = report["monthly"][0]
        month["metadata"]["agents"] = ["claude", "kimi", "../ignored"]
        model = month["modelBreakdowns"][0]
        month["agents"] = [
            {**month["agents"][0], "agent": name, "modelBreakdowns": [model.copy()]}
            for name in month["metadata"]["agents"]
        ]
        for key in report["totals"]:
            report["totals"][key] *= 3
            month[key] *= 3
        month["modelBreakdowns"] = [model] * 3
        before = copy.deepcopy(report)
        projected = project(report)
        self.assertEqual(set(projected), {"claude", "kimi"})
        for agent in projected.values():
            self.assertEqual(agent["totals"]["totalTokens"], 20)
            self.assertEqual(agent["totals"]["totalCost"], 2.5)
            self.assertEqual(agent["monthly"][0]["models"]["shared"]["inputTokens"], 10)
        self.assertEqual(report, before)

    def test_older_month_without_model_detail_keeps_standalone_scans(self):
        report = fixture()
        month = report["monthly"][0]
        month["metadata"]["agents"] = ["codex"]
        month["agents"][0]["agent"] = "codex"
        previous = copy.deepcopy(month)
        previous["period"] = "2026-09"
        month["agents"][0]["modelBreakdowns"] = month["modelBreakdowns"]
        report["monthly"].insert(0, previous)
        for key in report["totals"]:
            report["totals"][key] *= 2
        self.assertEqual(project(report), {})

    def test_projection_refuses_conflicting_models_even_when_totals_match(self):
        for defect in ("name", "counts", "cost", "invalid"):
            with self.subTest(defect=defect):
                report = fixture()
                month = report["monthly"][0]
                model = month["modelBreakdowns"][0]
                month["modelBreakdowns"] = [
                    dict(model, inputTokens=5, cost=1.25),
                    dict(model, modelName="other", inputTokens=5, outputTokens=0,
                         cacheReadTokens=0, cost=1.25),
                ]
                first, second = copy.deepcopy(month["modelBreakdowns"])
                if defect == "name":
                    first["modelName"] = "wrong"
                if defect == "counts":
                    first["inputTokens"], second["inputTokens"] = 4, 6
                if defect == "cost":
                    first["cost"], second["cost"] = 1, 1.5
                if defect == "invalid":
                    first["inputTokens"] = True
                month["agents"][0]["modelBreakdowns"] = [first, second]
                with self.assertRaises(ValueError):
                    project(report)

    def test_complete_native_codex_report_does_not_pick_up_later_turns(self):
        with tempfile.TemporaryDirectory() as tmp:
            box = pipeline.CollectorSandbox(tmp, pipeline.stale_ledger(total=10))
            fake = pipeline.TokenPipelineTests().fake_counter(box, codex_fails=False)
            monthly = box.tmp / "fake-counter/monthly.json"
            report = fixture()
            month = report["monthly"][0]
            month["metadata"]["agents"] = ["codex"]
            row = month["agents"][0]
            row["agent"] = "codex"
            row["modelBreakdowns"] = month["modelBreakdowns"]
            monthly.write_text(json.dumps(report))
            # A later standalone scan would return 100 instead of the original
            # 20 tokens. Other agents have no detailed rows and still need it.
            trace = box.tmp / "calls"
            fake.write_text(fake.read_text().replace(
                "#!/bin/sh\n", f"#!/bin/sh\necho \"$1\" >> '{trace}'\n").replace(
                '  *) cat "$D/agent.json"', """  *) echo '{"monthly":[],"totals":{}}'"""))
            before = box.digest("tokens.json")
            audit = box.tmp / "audit"
            result = box.run(CCUSAGE=str(fake), TOKENSTATS_AUDIT_DIR=str(audit))
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            calls = trace.read_text().splitlines()
            self.assertNotIn("codex", calls)
            self.assertIn("claude", calls)
            ledger = json.loads((audit / "tokens.json").read_text())
            self.assertEqual(ledger["corrections"]["codexTrueTotal"], 20)
            self.assertEqual(ledger["corrections"]["codexReportedTotal"], 20)
            local = next(s for s in ledger["sources"] if s["label"] == "local")
            self.assertEqual(local["totals"]["totalTokens"], 20)
            self.assertEqual(local["totals"]["totalCost"], 2.5)
            self.assertEqual(box.digest("tokens.json"), before)

    def test_newly_active_agent_must_wait_for_a_matching_monthly_scan(self):
        with tempfile.TemporaryDirectory() as tmp:
            box = pipeline.CollectorSandbox(tmp, pipeline.stale_ledger(total=10))
            fake = pipeline.TokenPipelineTests().fake_counter(box, codex_fails=False)
            monthly = box.tmp / "fake-counter/monthly.json"
            report = json.loads(monthly.read_text())
            month = report["monthly"][0]
            month["agents"][0]["modelBreakdowns"] = month["modelBreakdowns"]
            monthly.write_text(json.dumps(report))
            before = box.digest("tokens.json")
            audit = box.tmp / "audit"
            result = box.run(CCUSAGE=str(fake), TOKENSTATS_AUDIT_DIR=str(audit))
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Activity for codex absent", result.stderr)
            self.assertFalse((audit / "tokens.json").exists())
            self.assertEqual(box.digest("tokens.json"), before)

    def test_accepts_unknown_agents_and_headline_reasoning_without_mutation(self):
        report = fixture()
        before = copy.deepcopy(report)
        validate(report)
        self.assertEqual(report, before)
        validate({"monthly": [], "totals": {k: 0 for k in report["totals"]}})

    def test_rejects_missing_scope_grok_and_inconsistent_totals(self):
        for defect in ("no-agents", "no-metadata", "grok", "bad-count", "bad-total",
                       "bad-cost", "duplicate", "bad-headline", "missing-models", "wrong-model-cost"):
            with self.subTest(defect=defect):
                report = fixture()
                month = report["monthly"][0]
                if defect == "no-agents": del month["agents"]
                if defect == "no-metadata": del month["metadata"]
                if defect == "grok":
                    month["agents"][0]["agent"] = "grok"
                    month["metadata"]["agents"] = ["grok"]
                if defect == "bad-count": month["agents"][0]["inputTokens"] = True
                if defect == "bad-total": report["totals"]["totalTokens"] += 1
                if defect == "bad-cost": month["agents"][0]["totalCost"] = float("nan")
                if defect == "duplicate": month["agents"] *= 2
                if defect == "bad-headline": month["agents"][0]["totalTokens"] = 1
                if defect == "missing-models": month["modelBreakdowns"] = []
                if defect == "wrong-model-cost": month["modelBreakdowns"][0]["cost"] = 0
                with self.assertRaises(ValueError): validate(report)

    def test_collector_excludes_only_monthly_scan_and_preserves_real_grok_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            box = pipeline.CollectorSandbox(tmp, pipeline.stale_ledger(total=1_000))
            fake = pipeline.TokenPipelineTests().fake_counter(box, codex_fails=False)
            trace = box.tmp / "scope-trace"
            fake.write_text(fake.read_text().replace('#!/bin/sh\n',
                '#!/bin/sh\nprintf "%s|%s|%s\\n" "$1" "$GROK_HOME" "$*" >> ' + str(trace) + '\n'))
            before = box.digest("tokens.json", "grok-cache.json")
            audit = box.tmp / "audit"
            result = box.run(CCUSAGE=str(fake), TOKENSTATS_AUDIT_DIR=str(audit))
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("guard accepts", result.stdout)
            calls = [line.split("|", 2) for line in trace.read_text().splitlines()]
            for name, grok_home, args in calls:
                if name == "monthly":
                    self.assertNotEqual(grok_home, str(box.grok_home))
                    self.assertTrue(grok_home.endswith("/grok-excluded"))
                    self.assertIn("--by-agent", args)
                else:
                    self.assertEqual(grok_home, str(box.grok_home))
            self.assertEqual(box.digest("tokens.json", "grok-cache.json"), before)
            saved = json.loads((audit / "cache/grok-cache.json").read_text())
            self.assertGreater(sum(m["totalTokens"] for m in saved["monthly"].values()), 0)

    def test_collector_aborts_on_invalid_scope_or_failed_durable_scan_without_strict_mode(self):
        for defect in ("native-grok", "missing-breakdown", "cache-unreadable", "cache-missing",
                       "multiple-homes", "empty-home", "missing-home"):
            with self.subTest(defect=defect), tempfile.TemporaryDirectory() as tmp:
                box = pipeline.CollectorSandbox(tmp, pipeline.stale_ledger(total=1_000))
                fake = pipeline.TokenPipelineTests().fake_counter(box, codex_fails=False)
                monthly = box.tmp / "fake-counter/monthly.json"
                data = json.loads(monthly.read_text())
                if defect == "native-grok":
                    data["monthly"][0]["agents"][0]["agent"] = "grok"
                    data["monthly"][0]["metadata"]["agents"] = ["grok"]
                if defect == "missing-breakdown": del data["monthly"][0]["agents"]
                monthly.write_text(json.dumps(data))
                if defect == "cache-unreadable": (box.repo / "data/grok-cache.json").write_text('{"monthly":')
                if defect == "cache-missing":
                    (box.repo / "data/grok-cache.json").unlink()
                    ledger = pipeline.stale_ledger(total=1_000)
                    ledger["agents"]["grok"] = {"totals": {"totalTokens": 100}}
                    (box.repo / "data/tokens.json").write_text(json.dumps(ledger))
                before = box.digest("tokens.json", "grok-cache.json")
                env = {"GROK_HOME": str(box.grok_home) + ",other"} if defect == "multiple-homes" else {}
                if defect == "empty-home": env["GROK_HOME"] = ""
                if defect == "missing-home": env["GROK_HOME"] = str(box.tmp / "missing-home")
                audit = box.tmp / "audit"
                result = box.run(CCUSAGE=str(fake), TOKENSTATS_AUDIT_DIR=str(audit), **env)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertFalse((audit / "tokens.json").exists())
                self.assertEqual(box.digest("tokens.json", "grok-cache.json"), before)
                if defect in ("cache-unreadable", "cache-missing"):
                    self.assertIn("durable Grok scan failed", result.stdout)
                if defect == "cache-missing": self.assertFalse((audit / "cache/grok-cache.json").exists())


if __name__ == "__main__":
    unittest.main()
