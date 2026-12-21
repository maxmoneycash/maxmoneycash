"""Carry the README's daily records past the 35-day daily window.

daily[] only covers the last 35 days, so a streak computed from it alone
read "36+ days" forever, and the "busiest day" was only the busiest of the
last five weeks. This keeps a small `records` object in the ledger instead:
the current streak's first day and the all-time busiest day. Each run
extends them from the previous published ledger and the new window.

A day counts as active when the scanner recorded tokens for it. The scanner
omits days with no usage, so gaps are found by calendar day, not by row.

The first run after this lands has no previous records; it starts from
data/daily_records_seed.json (computed once from a full-history daily scan).

Usage: daily_records.py <published tokens.json> <built tokens.json> [seed.json]
"""
import datetime
import json
import os
import sys

DAY = datetime.timedelta(days=1)
WINDOW = datetime.timedelta(days=35)


def _date(value):
    return datetime.date.fromisoformat(value)


def update(previous, daily):
    """New records from the previous ones (or None) and this run's daily rows."""
    rows = sorted(
        (d for d in daily if len(str(d.get("period", ""))) == 10 and (d.get("totalTokens") or 0) > 0),
        key=lambda d: d["period"],
    )
    previous = previous if isinstance(previous, dict) else {}
    if not rows:
        return previous or None
    active = {d["period"]: d["totalTokens"] for d in rows}
    window = sorted(d["period"] for d in daily if len(str(d.get("period", ""))) == 10)
    newest = _date(rows[-1]["period"])
    # The scanner omits idle days, so the oldest row can be later than the
    # scan's start (collect_tokens.sh: --since 35 days ago).
    first = min(_date(window[0]), newest - WINDOW)

    day = newest
    while day >= first and active.get(day.isoformat(), 0) > 0:
        day -= DAY
    if day >= first:
        start, complete = day + DAY, True
    else:
        # Active across the whole window: the streak started before it.
        prev_start, prev_end = previous.get("streakStart"), previous.get("streakEnd")
        if (prev_start and prev_end and _date(prev_end) >= first - DAY
                and _date(prev_start) <= first):
            start, complete = _date(prev_start), bool(previous.get("streakComplete", True))
        else:
            start, complete = first, False

    best_period = max(active, key=lambda p: (active[p], p))
    busiest = {"period": best_period, "totalTokens": active[best_period]}
    old = previous.get("busiestDay") or {}
    # Never lower a record: a short scan (cloud fallback, offloaded logs)
    # must not erase a bigger day. A day still in progress only grows.
    if old.get("period") and (old.get("totalTokens") or 0) > busiest["totalTokens"]:
        busiest = {"period": old["period"], "totalTokens": old["totalTokens"]}

    return {
        "streakStart": start.isoformat(),
        "streakEnd": newest.isoformat(),
        # False: the streak began before the oldest day on record here.
        "streakComplete": complete,
        "busiestDay": busiest,
    }


def main(published_path, built_path, seed_path=None):
    previous = None
    try:
        with open(published_path) as f:
            previous = json.load(f).get("records")
    except (OSError, ValueError, AttributeError):
        previous = None
    if previous is None and seed_path:
        try:
            with open(seed_path) as f:
                previous = json.load(f)
        except (OSError, ValueError):
            previous = None
    with open(built_path) as f:
        built = json.load(f)
    try:
        records = update(previous, built.get("daily") or [])
    except (TypeError, ValueError, KeyError, AttributeError):
        # Malformed stored records: rebuild from this window alone.
        records = update(None, built.get("daily") or [])
    if records is None:
        return 0
    built["records"] = records
    tmp = f"{built_path}.records"
    with open(tmp, "w") as f:
        json.dump(built, f)  # same compact form build_tokens_json prints
    os.replace(tmp, built_path)
    return 0


if __name__ == "__main__":
    if len(sys.argv) not in (3, 4):
        print(__doc__, file=sys.stderr)
        sys.exit(2)
    sys.exit(main(*sys.argv[1:]))
