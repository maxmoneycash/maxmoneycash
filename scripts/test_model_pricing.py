import json
import pathlib
import subprocess
import sys
import tempfile
import unittest

from check_pricing import changes
from model_pricing import reference_cost, reference_price, list_value


class ModelPricingTests(unittest.TestCase):
    def test_antigravity_prices_only_exact_ids_and_uses_the_usage_month(self):
        sample = {"inputTokens": 1000, "outputTokens": 200, "cacheCreationTokens": 100,
                  "cacheReadTokens": 100000}
        for ids, expected in [
            ([318], 0.009075), ([402, 417, 427], 0.0285),
            ([525, 530, 531], 0.0106875), ([532, 533, 534, 535], 0.021375),
        ]:
            for model in ids:
                name = f"MODEL_PLACEHOLDER_M{model}"
                with self.subTest(name=name):
                    self.assertAlmostEqual(list_value(name, sample, "2026-12"), expected)
                    self.assertEqual(list_value(name, {**sample, "cost": 5}, "2026-12"), 5)
        self.assertAlmostEqual(list_value("model_placeholder_m318", sample, "2027-01"), 0.01815)
        self.assertEqual(list_value("model_placeholder_m5321", sample), 0)
        self.assertEqual(list_value("model_placeholder_m536", sample), 0)
        self.assertEqual(list_value("muse-wonder-full-1.0", sample), 0)

    def test_offline_coverage_counts_only_unpriced_rows_and_keeps_model_names_private(self):
        def model(name, tokens, value=0):
            return {"modelName": name, "cacheReadTokens": tokens, "listValue": value, "cost": value}

        months = [
            {"period": "2026-10", "modelBreakdowns": [
                model("private-model", 500), model("model_placeholder_m1", 1000),
                model("free-auto", 100), model("idle", 0),
            ]},
            {"period": "2026-11", "modelBreakdowns": [
                model("private-model", 5), model("model_placeholder_m1", 600, 1),
            ]},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            ledger = pathlib.Path(tmp) / "ledger.json"
            original = json.dumps({"monthly": months})
            ledger.write_text(original)
            command = [sys.executable, str(pathlib.Path(__file__).with_name("check_pricing.py")),
                       "--coverage", str(ledger)]
            report = subprocess.run(command, capture_output=True, text=True)
            self.assertEqual(report.returncode, 0, report.stderr)
            self.assertIn("1,505 tokens", report.stdout)
            self.assertIn("2 model IDs", report.stdout)
            self.assertIn("1,000 tokens", report.stdout)
            self.assertNotIn("private-model", report.stdout + report.stderr)
            strict = subprocess.run(command + ["--strict"], capture_output=True, text=True)
            self.assertEqual(strict.returncode, 1)
            self.assertEqual(strict.stdout, report.stdout)
            self.assertEqual(ledger.read_text(), original)
            ledger.write_text(json.dumps({"monthly": [{"period": "2026-12", "modelBreakdowns": [
                model("model_placeholder_m532", 1_000_000), model("big-pickle", 50),
            ]}]}))
            estimate = subprocess.run(command + ["--strict"], capture_output=True, text=True)
            self.assertEqual(estimate.returncode, 1)
            self.assertIn("1,000,000 tokens across 1 model ID", estimate.stdout)
            self.assertIn("cover 1,000,000 tokens", estimate.stdout)
            self.assertIn("$0.15", estimate.stdout)
            self.assertNotIn("m532", estimate.stdout)
            ledger.write_text(json.dumps({"monthly": [{"period": "2026-12", "modelBreakdowns": [
                model("free-auto", 100), model("private-model", 200, 1),
            ]}]}))
            self.assertEqual(subprocess.run(command + ["--strict"], capture_output=True).returncode, 0)

    def test_exact_list_rates_do_not_leak_to_subscription_or_fast_variants(self):
        sample = {"inputTokens": 1_000_000, "outputTokens": 1_000_000, "cacheReadTokens": 1_000_000}
        self.assertAlmostEqual(list_value("muse-ember-1.1", sample), 0.422)
        self.assertAlmostEqual(list_value("grok-composer-2.5-fast", sample), 18.5)
        self.assertEqual(list_value("grok-composer-2.5", sample), 0)
        self.assertEqual(list_value("big-pickle", sample), 0)
        self.assertEqual(list_value("muse-wonder-full-1.0", sample), 0)
        self.assertEqual(list_value("muse-ember-1.1", {**sample, "cost": 2}), 2)

    def test_total_drop_is_visible_even_without_matching_model_names(self):
        old = {"totals": {"totalTokens": 100, "listValueUsd": 5}}
        new = {"totals": {"totalTokens": 110, "listValueUsd": 4}}
        self.assertIn("All-time list value fell from $5.00 to $4.00", next(changes(old, new)))
        self.assertEqual(list(changes(new, old)), [])

    def test_warn_on_repricing_and_new_family_estimates_even_when_totals_increase(self):
        def ledger(name, reads, value, cost):
            model = {"modelName": name, "cacheReadTokens": reads, "listValue": value, "cost": cost}
            return {"monthly": [{"period": "2026-10", "modelBreakdowns": [model]}]}

        old = ledger("claude-opus-5-5", 1_000_000, 1.5, 0)
        for reads in (1_000_000, 1_100_000):
            new = ledger("claude-opus-5-5", reads, 0.2, 0.2)
            self.assertIn("$1.50 to $0.20", next(changes(old, new)))
        self.assertEqual(list(changes(old, ledger("claude-opus-5-5", 1_100_000, 1.6, 1.6))), [])
        self.assertEqual(list(changes(old, ledger("claude-opus-5-5", 1_000_000, 1.500001, 1.5))), [])
        self.assertIn("$1.50 to $3.00", next(changes(old, ledger("claude-opus-5-5", 1_000_000, 3, 3))))
        future = ledger("claude-opus-99-9", 1_000_000, 1.5, 0)
        self.assertIn("no model-specific rate", next(changes(old, future)))
        self.assertEqual(list(changes(future, future)), [])
        self.assertEqual(list(changes({}, ledger("claude-fable-5-2", 1_000_000, 0.2, 0))), [])
        self.assertEqual(list(changes({}, ledger("private", 1_000_000, 0.5, 0.5))), [])
        missing = ledger("private", 1_000_000, 0, 0)
        self.assertIn("no recorded or reference price", next(changes({}, missing)))
        self.assertEqual(list(changes(missing, missing)), [])
        self.assertEqual(list(changes({}, ledger("private-free", 1_000_000, 0, 0))), [])
        self.assertEqual(list(changes({}, ledger("private", 0, 0, 0))), [])

    def test_legacy_months_without_estimates_are_skipped(self):
        old = {"monthly": [{"period": "2026-10", "modelBreakdowns": [
            {"model": "claude-fable-5-2", "cost": None, "listValue": 1.0},
            {"modelName": "legacy"}, {"listValue": None},
        ]}]}
        self.assertEqual(list(changes(old, old)), [])

    def test_unquoted_rows_match_the_offline_scanner_on_cached_usage(self):
        # Standard tier, same four counters as the Turbo Tokens release fixture.
        sample = {"inputTokens": 1_000, "outputTokens": 200, "cacheCreationTokens": 100,
                  "cacheReadTokens": 100_000, "cost": 0.0}
        for name, expected in [
            ("claude-opus-5-5", 0.0285),
            ("claude-fable-5-2", 0.037),
            ("anthropic/claude-fable-5.2", 0.037),
            ("claude-fable-5-2-thinking-high", 0.037),
            ("gpt-6.2-astra", 0.057),
            ("gpt-6.3-astra", 0.057),
            ("gpt-6.3-astra-2026-12-12", 0.057),
            ("gpt-6.2-sol", 0.01425),
        ]:
            with self.subTest(name=name):
                self.assertAlmostEqual(list_value(name, sample), expected)
                self.assertEqual(list_value(name, {**sample, "cost": 3.21}), 3.21)

    def test_half_cent_boundary_is_stable_across_prices(self):
        def ledger(value):
            return {"totals": {"listValueUsd": value, "totalTokens": 1},
                    "monthly": [{"period": "2026-12", "modelBreakdowns": [
                        {"modelName": "gpt-6.3-astra", "inputTokens": 1, "listValue": value, "cost": value},
                    ]}]}
        for a, b in ((1, 0.995), (10, 10.005), (128, 127.995)):
            self.assertEqual(list(changes(ledger(a), ledger(b))), [])
        self.assertEqual(len(list(changes(ledger(1), ledger(0.99499)))), 2)

    def test_published_generations(self):
        for name, rates in [
            ("claude-opus-5-5", (4, 20, 0.2, 5)),
            ("claude-opus-5-5-fast", (8, 40, 0.4, 10)),
            ("claude-opus-5-6", (4, 20, 0.2, 5)),
            ("claude-opus-5-6-fast", (8, 40, 0.4, 10)),
            ("claude-fable-5-2", (8, 40, 0.2, 10)),
            ("claude-fable-5-2-fast", (16, 80, 0.4, 20)),
            ("claude-sonnet-5-6", (2, 10, 0.1, 2.5)),
            ("claude-opus-4-8", (5, 25, 0.5, 6.25)),
            ("claude-fable-5-1", (10, 50, 0.25, 12.5)),
            ("claude-fable-5", (10, 50, 1, 12.5)),
            ("claude-sonnet-5", (2, 10, 0.2, 2.5)),
            ("claude-haiku-4-5", (1, 5, 0.1, 1.25)),
            ("claude-haiku-5-5", (0.1, 0.5, 0.01, 0.125)),
            ("gpt-6-astra", (10, 50, 1, 12.5)),
            ("gpt-6-sol", (2, 10, 0.2, 2.5)),
            ("gpt-6.1-sol", (2, 10, 0.1, 2.5)),
            ("gpt-5.6-sol", (4, 20, 0.4, 5)),
            ("gpt-5.3-codex", (1.75, 14, 0.175, 1.75)),
        ]:
            with self.subTest(name=name):
                self.assertEqual(reference_price(name), rates)

    def test_aliases_and_snapshot_ids(self):
        for name in ["CLAUDE-OPUS-5.5", "anthropic/claude-opus-5-5",
                     "cursor-claude-opus-5-5-thinking-high", "claude-opus-5-5-20260901"]:
            self.assertEqual(reference_price(name), (4, 20, 0.2, 5), name)
        self.assertEqual(reference_price("claude-4.5-opus-thinking"), (5, 25, 0.5, 6.25))
        self.assertEqual(reference_price("[openclaw] gpt-5.6-sol"), (4, 20, 0.4, 5))
        self.assertEqual(reference_price("gpt-5.5-2026-04-23"), reference_price("gpt-5.5"))
        self.assertEqual(reference_price("gpt-6.1-sol-2026-09-29"), reference_price("gpt-6.1-sol"))
        for name in ["[openclaw] x-ai/grok-4.7-latest", "GROK-4.7", "grok-4.7-2026-09-01", "grok-4.7-high", "x-ai/grok-4.7-xhigh", "grok-4.7-high-20260901"]:
            self.assertEqual(reference_price(name), (2, 6, 0.5, 2), name)
        self.assertEqual(reference_price("gpt-5.4-extended-thinking"), reference_price("gpt-5.4"))
        self.assertEqual(reference_price("claude-opus-5-6-extra-low"), reference_price("claude-opus-5-6"))
        for name in ["grok-4.7-preview", "grok-4.7-cyber", "grok-4.7-123", "grok-4.7/", "grok-4.7-max", "grok-4.70"]:
            self.assertNotEqual(reference_price(name), (2, 6, 0.5, 2), name)
        self.assertNotEqual(reference_price("claude-opus-5-50"), (4, 20, 0.2, 5))
        self.assertNotEqual(reference_price("gpt-5.5-pro"), reference_price("gpt-5.5"))
        self.assertNotEqual(reference_price("gpt-6-sol-fast"), reference_price("gpt-6-sol"))
        self.assertEqual(reference_price("claude-opus-4-1"), (15, 75, 1.5, 18.75))

    def test_real_costs_survive_and_free_models_stay_free(self):
        row = {"cacheReadTokens": 1_000_000_000, "cost": 321.5}
        self.assertEqual(reference_cost("claude-opus-5-5", row), 200)
        self.assertEqual(list_value("claude-opus-5-5", row), 321.5)
        self.assertEqual(reference_cost("claude-opus-5-5-free", row), 0)
        self.assertEqual(reference_cost("unknown-model", row), 0)
        self.assertIsNone(reference_price(None))


if __name__ == "__main__":
    unittest.main()
