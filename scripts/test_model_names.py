"""model_names.py must match commits.sh's README card port, name for name.

fixtures/model_names_ts.json holds the TypeScript output for every model in
the ledger plus Google edge cases. Regenerate it from the TypeScript when
commits.sh changes these functions.
"""
import json
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from model_names import claude_generation_label, family_of, format_model_label, normalize  # noqa: E402

FIXTURE = pathlib.Path(__file__).resolve().parent / "fixtures" / "model_names_ts.json"
# Deliberate differences, waiting for the same change on commits.sh.
PY_ONLY = {"k3": {"family": "kimi"}}


class ModelNamesParityTest(unittest.TestCase):
    def test_matches_typescript(self):
        for name, canon, family, l23, l28, label in json.loads(FIXTURE.read_text())["rows"]:
            family = PY_ONLY.get(name, {}).get("family", family)
            with self.subTest(name=name):
                self.assertEqual(normalize(name), canon)
                self.assertEqual(family_of(name), family)
                self.assertEqual(format_model_label(name, 23), l23)
                self.assertEqual(format_model_label(name, 28), l28)
                self.assertEqual(format_model_label(name), label)

    def test_claude_generation_labels(self):
        cases = {
            "claude-opus-5-5": "OPUS 5.5", "claude-opus-5": "OPUS 5", "claude-fable-5-2": "FABLE 5.2",
            "claude-opus-4-5-20251101": "OPUS 4.5", "claude-4.5-sonnet": "SONNET 4.5",
            "claude-opus-5-5-fast": "OPUS 5.5 FAST",
        }
        for model, label in cases.items():
            self.assertEqual(claude_generation_label(model), label)


if __name__ == "__main__":
    unittest.main()
