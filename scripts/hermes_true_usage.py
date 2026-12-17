#!/usr/bin/env python3
"""Hermes gateway usage (the cloud swarm's 8th agent) → tokens.json schema.

The hermes-agent box runs the peat-ui swarm through the Hermes gateway
(OpenAI Codex OAuth), which does NOT write ~/.claude or ~/.codex session
logs — its token accounting lives only in /root/.hermes/**/state.db
`sessions` rows (per-session input/output/cache/reasoning counters,
started_at as epoch seconds). ccusage can't see any of it.

collect_cloud_tokens.sh dumps those rows to hermes-sessions.json and this
script folds them into data/hermes-cache.json keyed by profile:session-id,
keeping the LARGEST value seen per session (session counters only grow).
The committed cache is the durable record: the 2026-07-05 box rebuild
destroyed 16.4B tokens of raw logs, so cloud usage is never again trusted
to live only on the box. Pruned sessions and even a full box wipe cannot
shrink the cache.

Field mapping → tokens.json schema:
  inputTokens         = input_tokens
  outputTokens        = output_tokens + reasoning_tokens
  cacheReadTokens     = cache_read_tokens
  cacheCreationTokens = cache_write_tokens
Cost = 0 (subscription OAuth, no per-token price).

Usage:
  hermes_true_usage.py <hermes-sessions.json>   fold dump into cache, emit monthly
  hermes_true_usage.py                          emit from cache alone (box offline)
  hermes_true_usage.py <dump> --exclude-covered-dump-profile main <ccusage.json>
      fold every session into the durable cache, then omit only the current
      dump's profile sessions that ccusage proves it already includes. Older
      cached sessions stay visible even if the box prunes them.

Outputs {totals, monthly:[...]} (cursor/codex schema) to stdout.
"""
import datetime
import json
import os
import pathlib
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
# TOKENSTATS_CACHE_DIR: a sandboxed audit run keeps its caches out of data/.
CACHE = pathlib.Path(os.environ.get("TOKENSTATS_CACHE_DIR") or ROOT / "data") / "hermes-cache.json"
COMPONENTS = ["inputTokens", "outputTokens", "cacheCreationTokens", "cacheReadTokens"]


def load_cache():
    try:
        c = json.loads(CACHE.read_text())
        if isinstance(c.get("sessions"), dict):
            return c
    except Exception:
        pass
    return {"sessions": {}}


def save_cache(cache):
    """Replace the cache only after a complete write in the same directory."""
    fd, temporary = tempfile.mkstemp(prefix=".hermes-cache-", dir=str(CACHE.parent))
    try:
        with os.fdopen(fd, "w") as out:
            json.dump(cache, out, sort_keys=True)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, CACHE)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def month_of(started_at):
    try:
        return datetime.datetime.fromtimestamp(
            float(started_at), datetime.timezone.utc
        ).strftime("%Y-%m")
    except Exception:
        return "unknown"


def empty_month():
    bucket = {c: 0 for c in COMPONENTS}
    bucket.update({"totalTokens": 0, "totalCost": 0.0, "models": {}})
    return bucket


def empty_model():
    bucket = {c: 0 for c in COMPONENTS}
    bucket.update({"totalTokens": 0, "cost": 0.0})
    return bucket


def aggregate_sessions(sessions, excluded_profiles=None, excluded_keys=None):
    """Aggregate cache, optionally hiding already-counted profiles or sessions."""
    excluded_profiles = set(excluded_profiles or ())
    excluded_keys = set(excluded_keys or ())
    monthly = {}
    for key, entry in sessions.items():
        profile = key.split(":", 1)[0]
        if profile in excluded_profiles or key in excluded_keys:
            continue
        m = monthly.setdefault(entry["month"], empty_month())
        model = entry.get("model") or "unknown"
        mm = m["models"].setdefault(model, empty_model())
        for c in COMPONENTS:
            value = entry.get(c, 0)
            m[c] += value
            mm[c] += value
            m["totalTokens"] += value
            mm["totalTokens"] += value

    out_monthly = [{"month": key, **value} for key, value in sorted(monthly.items())]
    totals = {c: sum(month[c] for month in out_monthly) for c in COMPONENTS}
    totals["totalTokens"] = sum(month["totalTokens"] for month in out_monthly)
    totals["totalCost"] = 0.0
    return totals, out_monthly


def selected_usage(sessions, keys):
    """Collect the monthly evidence needed to check a direct scan.

    The cache folds reasoning into outputTokens while ccusage exposes reasoning
    only through totalTokens. Durable dump-backed entries also retain their raw
    output split, so compare raw output plus the other components and grand
    total. If an old entry lacks a provable output split, fail closed.
    """
    selected_monthly = {}
    for key in keys:
        entry = sessions.get(key)
        if not entry:
            continue
        month = entry["month"]
        bucket = selected_monthly.setdefault(month, {
            "inputTokens": 0,
            "outputTokens": 0,
            "cacheCreationTokens": 0,
            "cacheReadTokens": 0,
            "totalTokens": 0,
        })
        if "rawOutputTokens" not in entry:
            return {}
        for component in ("inputTokens", "cacheCreationTokens", "cacheReadTokens"):
            value = entry.get(component, 0)
            bucket[component] += value
        bucket["outputTokens"] += entry["rawOutputTokens"]
        bucket["totalTokens"] += sum(entry.get(component, 0) for component in COMPONENTS)

    return selected_monthly


def covers_usage(ccusage, selected_monthly):
    if not selected_monthly:
        return False
    ccusage_monthly = {row.get("period"): row for row in ccusage.get("monthly") or []}
    for month, expected in selected_monthly.items():
        observed = ccusage_monthly.get(month)
        if not observed:
            return False
        for component, value in expected.items():
            if (observed.get(component) or 0) < value:
                return False
    return True


def check_cloud_overlap(report, excluded_monthly, retained_months):
    """Reject partial mirrors before a duplicated total can become the new floor."""
    if excluded_monthly and not covers_usage(report, excluded_monthly):
        raise ValueError("Cloud scan no longer covers mirrored Hermes usage")
    # A pruned or unverified session remains in the cache. With additional
    # cloud activity in that month, its absence from the dump cannot prove
    # its absence from the monthly report. Disjoint months are safe.
    for month in report.get("monthly") or []:
        period = month.get("period")
        if period in retained_months:
            covered = excluded_monthly.get(period, {}).get("totalTokens", 0)
            if (month.get("totalTokens") or 0) > covered:
                raise ValueError("Cannot separate retained Hermes sessions from cloud usage")


def session_keys_are_covered_by_ccusage(sessions, keys, ccusage):
    return covers_usage(ccusage, selected_usage(sessions, keys))


def entry_from_row(row):
    raw_output = row.get("output_tokens") or 0
    reasoning = row.get("reasoning_tokens") or 0
    return {
        "month": month_of(row.get("started_at")),
        "model": row.get("model") or "unknown",
        "inputTokens": row.get("input_tokens") or 0,
        "outputTokens": raw_output + reasoning,
        "rawOutputTokens": raw_output,
        "reasoningTokens": reasoning,
        "cacheCreationTokens": row.get("cache_write_tokens") or 0,
        "cacheReadTokens": row.get("cache_read_tokens") or 0,
    }


def fold_rows(sessions, rows):
    """Fold a dump into the durable cache and return its non-empty session keys."""
    dump_keys = set()
    for row in rows:
        key = f"{row.get('profile', 'main')}:{row['id']}"
        entry = entry_from_row(row)
        if sum(entry[c] for c in COMPONENTS) == 0:
            continue
        dump_keys.add(key)
        old = sessions.get(key)
        if old is None:
            sessions[key] = entry
            continue

        # Session counters only grow, but providers can flush components at
        # different moments. Preserve the component-wise maximum rather than
        # replacing an entry merely because its grand total is larger.
        merged = dict(old)
        merged["month"] = old.get("month") or entry["month"]
        if not old.get("model") or old.get("model") == "unknown":
            merged["model"] = entry["model"]
        for component in ("inputTokens", "cacheCreationTokens", "cacheReadTokens"):
            merged[component] = max(old.get(component, 0), entry[component])

        raw_output = max(old.get("rawOutputTokens", 0), entry["rawOutputTokens"])
        reasoning = max(old.get("reasoningTokens", 0), entry["reasoningTokens"])
        split_total = raw_output + reasoning
        old_output = old.get("outputTokens", 0)
        if split_total >= old_output:
            merged["rawOutputTokens"] = raw_output
            merged["reasoningTokens"] = reasoning
            merged["outputTokens"] = split_total
        else:
            # A legacy cache value is larger than the fresh split. Keep it,
            # but remove the unprovable split so overlap fencing fails closed.
            merged["outputTokens"] = old_output
            merged.pop("rawOutputTokens", None)
            merged.pop("reasoningTokens", None)
        sessions[key] = merged
    return dump_keys


def profile_is_covered_by_ccusage(profile, rows, ccusage):
    """Compatibility helper: prove coverage for a profile in one dump."""
    sessions = {}
    dump_keys = fold_rows(sessions, rows)
    profile_keys = {
        key for key in dump_keys if key.split(":", 1)[0] == profile
    }
    return session_keys_are_covered_by_ccusage(sessions, profile_keys, ccusage)


def parse_output_args(args):
    dump_path = None
    covered_dump_profiles = []
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--exclude-covered-dump-profile":
            if index + 2 >= len(args):
                raise SystemExit(
                    "--exclude-covered-dump-profile requires a profile and ccusage file"
                )
            covered_dump_profiles.append((args[index + 1], args[index + 2]))
            index += 2
        elif dump_path is None:
            dump_path = arg
        else:
            raise SystemExit(f"unexpected argument: {arg}")
        index += 1
    return dump_path, covered_dump_profiles


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "--profile-covered-by-ccusage":
        if len(sys.argv) != 5:
            raise SystemExit(
                "usage: hermes_true_usage.py --profile-covered-by-ccusage "
                "<profile> <ccusage-monthly.json> <hermes-sessions.json>"
            )
        profile, ccusage_path, dump_path = sys.argv[2:]
        ccusage = json.loads(pathlib.Path(ccusage_path).read_text())
        rows = json.loads(pathlib.Path(dump_path).read_text())
        sessions = load_cache()["sessions"]
        dump_keys = fold_rows(sessions, rows)
        profile_keys = {
            key for key in dump_keys if key.split(":", 1)[0] == profile
        }
        raise SystemExit(
            0 if session_keys_are_covered_by_ccusage(
                sessions, profile_keys, ccusage
            ) else 1
        )

    dump_path, covered_dump_profiles = parse_output_args(sys.argv[1:])
    cache = load_cache()
    sessions = cache["sessions"]
    dump_keys = set()

    if dump_path:
        dump = json.loads(pathlib.Path(dump_path).read_text())
        dump_keys = fold_rows(sessions, dump)
        save_cache(cache)

    excluded_keys = set()
    covered_profiles = []
    retained_months = set()
    for profile, ccusage_path in covered_dump_profiles:
        profile_keys = {
            key for key in dump_keys if key.split(":", 1)[0] == profile
        }
        ccusage = json.loads(pathlib.Path(ccusage_path).read_text())
        if session_keys_are_covered_by_ccusage(
            sessions, profile_keys, ccusage
        ):
            excluded_keys.update(profile_keys)
            covered_profiles.append(profile)
        retained_months.update(entry["month"] for key, entry in sessions.items()
                               if key.startswith(profile + ":") and key not in excluded_keys)
        check_cloud_overlap(ccusage, selected_usage(sessions, excluded_keys), retained_months)

    totals, out_monthly = aggregate_sessions(sessions, excluded_keys=excluded_keys)
    generated = (datetime.datetime.now(datetime.timezone.utc)
                 .isoformat(timespec="seconds").replace("+00:00", "Z"))
    json.dump({
        "totals": totals,
        "monthly": out_monthly,
        "generated_at": generated,
        "excludedProfiles": sorted(set(covered_profiles)),
        "excludedSessionCount": len(excluded_keys),
        # Only monthly counts go to the merge step. It rechecks overlap
        # after making per-source corrections, before adding other machines.
        "excludedMonthly": selected_usage(sessions, excluded_keys),
        "retainedMonths": sorted(retained_months),
    }, sys.stdout)


if __name__ == "__main__":
    main()
