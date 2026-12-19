"""Records that outlive the 35-day daily window (scripts/daily_records.py)."""
import datetime
import json
import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import daily_records  # noqa: E402
import render_tokens  # noqa: E402


def window(end, days, tokens=lambda i: 1_000 + i, skip=()):
    end = datetime.date.fromisoformat(end)
    rows = []
    for i in range(days):
        day = end - datetime.timedelta(days=days - 1 - i)
        if day.isoformat() in skip:
            continue  # the scanner omits idle days
        rows.append({"period": day.isoformat(), "totalTokens": tokens(i)})
    return rows


class DailyRecordsTest(unittest.TestCase):
    def test_streak_inside_window_counts_calendar_days(self):
        rows = window("2026-12-19", 36, skip={"2026-12-10"})
        rec = daily_records.update(None, rows)
        self.assertEqual(rec["streakStart"], "2026-12-11")
        self.assertTrue(rec["streakComplete"])

    def test_full_window_without_history_is_a_floor(self):
        rec = daily_records.update(None, window("2026-12-19", 36))
        self.assertEqual(rec["streakStart"], "2026-11-14")
        self.assertFalse(rec["streakComplete"])

    def test_previous_streak_is_carried_across_the_window(self):
        seed = {"streakStart": "2026-10-27", "streakEnd": "2026-12-19", "streakComplete": True,
                "busiestDay": {"period": "2026-12-12", "totalTokens": 5}}
        rec = daily_records.update(seed, window("2026-12-20", 36))
        self.assertEqual(rec["streakStart"], "2026-10-27")
        self.assertEqual(rec["streakEnd"], "2026-12-20")
        self.assertTrue(rec["streakComplete"])

    def test_stale_previous_streak_is_not_carried(self):
        old = {"streakStart": "2026-01-01", "streakEnd": "2026-10-01", "streakComplete": True}
        rec = daily_records.update(old, window("2026-12-19", 36))
        self.assertEqual(rec["streakStart"], "2026-11-14")
        self.assertFalse(rec["streakComplete"])

    def test_busiest_day_keeps_an_older_record(self):
        old = {"busiestDay": {"period": "2026-09-01", "totalTokens": 10**12}}
        rec = daily_records.update(old, window("2026-12-19", 36))
        self.assertEqual(rec["busiestDay"]["period"], "2026-09-01")

    def test_busiest_day_is_never_lowered_by_a_short_scan(self):
        old = {"busiestDay": {"period": "2026-12-19", "totalTokens": 10**12}}
        rec = daily_records.update(old, window("2026-12-19", 36))
        self.assertEqual(rec["busiestDay"], {"period": "2026-12-19", "totalTokens": 10**12})

    def test_idle_days_at_the_window_start_do_not_make_a_floor(self):
        rows = window("2026-12-19", 33)  # Nov 17..Dec 19; Nov 14-16 idle, so omitted
        rec = daily_records.update(None, rows)
        self.assertEqual(rec["streakStart"], "2026-11-17")
        self.assertTrue(rec["streakComplete"])

    def test_malformed_previous_records_rebuild_from_the_window(self):
        import tempfile, json as _json
        with tempfile.TemporaryDirectory() as tmp:
            tmp = pathlib.Path(tmp)
            (tmp / "published.json").write_text(_json.dumps({"records": {"streakStart": "junk", "streakEnd": "2026-12-19"}}))
            (tmp / "built.json").write_text(_json.dumps({"daily": window("2026-12-19", 10)}))
            daily_records.main(tmp / "published.json", tmp / "built.json")
            self.assertEqual(_json.loads((tmp / "built.json").read_text())["records"]["streakStart"], "2026-12-10")

    def test_main_uses_the_seed_only_without_published_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = pathlib.Path(tmp)
            seed = {"streakStart": "2026-10-27", "streakEnd": "2026-12-19", "streakComplete": True}
            (tmp / "seed.json").write_text(json.dumps(seed))
            (tmp / "published.json").write_text(json.dumps({"daily": []}))
            built = {"generated_at": "x", "daily": window("2026-12-19", 36)}
            (tmp / "built.json").write_text(json.dumps(built))
            daily_records.main(tmp / "published.json", tmp / "built.json", tmp / "seed.json")
            out = json.loads((tmp / "built.json").read_text())
            self.assertEqual(out["records"]["streakStart"], "2026-10-27")
            self.assertEqual(list(out)[:2], ["generated_at", "daily"])  # existing keys untouched

            published = {"records": {"streakStart": "2026-12-01", "streakEnd": "2026-12-19"}}
            (tmp / "published.json").write_text(json.dumps(published))
            (tmp / "built.json").write_text(json.dumps(built))
            daily_records.main(tmp / "published.json", tmp / "built.json", tmp / "seed.json")
            out = json.loads((tmp / "built.json").read_text())
            self.assertEqual(out["records"]["streakStart"], "2026-11-14")  # not the seed


class FitListTest(unittest.TestCase):
    def test_long_agent_lists_end_in_a_count(self):
        import render_neofetch
        names = ["claude", "codex", "muse", "grok", "antigravity", "gemini", "cursor"]
        text = render_neofetch.fit_list(names, " / ", 58)
        self.assertLessEqual(len(text), 58)
        self.assertTrue(text.endswith("+1"))
        self.assertEqual(render_neofetch.fit_list(names[:3], " / ", 58), "claude / codex / muse")


class ActiveRunLabelTest(unittest.TestCase):
    def test_label_uses_records_that_reach_the_newest_day(self):
        rows = window("2026-12-19", 36)
        tokens = {"records": {"streakStart": "2026-10-27", "streakEnd": "2026-12-19", "streakComplete": True}}
        self.assertEqual(render_tokens._active_run(tokens, rows), "54 days")

    def test_label_without_records_counts_calendar_days(self):
        rows = window("2026-12-19", 36, skip={"2026-12-17"})
        self.assertEqual(render_tokens._active_run({}, rows), "2 days")
        self.assertEqual(render_tokens._active_run({}, window("2026-12-19", 36)), "36+ days")


if __name__ == "__main__":
    unittest.main()
