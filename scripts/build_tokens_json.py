"""Assemble data/tokens.json from ccusage outputs + true counters.

Codex is corrected with cumulative token deltas because ccusage counts repeated
token_count events. Kimi is corrected because ccusage reads ~/.kimi/user-history
(user prompts only) and misses token metadata; we replace it with
scripts/kimi_true_usage.py's wire.jsonl parsing.
Unified months/totals are then rebuilt so everything sums exactly.

Usage: python3 build_tokens_json.py <dir with monthly.json daily.json
agent-*.json codex-true.json kimi-true.json> [baseline.json ...] [--scan-start UTC] → tokens.json
on stdout.

Each optional baseline is a frozen slice of usage whose raw logs no longer
exist, added on top of everything recounted from live logs:
  data/cloud-baseline.json        old cloud box, logs destroyed in the
                                  2026-07-05 rebuild (make_cloud_baseline.py)
  data/local-purge-baseline.json  this Mac's transcripts deleted by the
                                  2026-10-12 disk cleanup (make_purge_baseline.py)
A baseline's "label" names its sources[] row (default "cloud-baseline").
A missing baseline file is skipped; the collector's monotonic guard then
refuses the smaller total.
"""
import argparse
import copy
import datetime
import json
import pathlib
import platform
import sys

from model_pricing import reference_cost
from reconcile_server import stale_reason
from token_accounting import COMPONENTS, floor_total_tokens


# These readers already provide an agent breakdown in the unified monthly scan.
UNIFIED_AGENTS = ("openrouter", "grokbot", "t3code", "antigravity")
PLACEHOLDER_MODELS = {"auto", "default", "unknown"}
MODEL_ALIASES = {
    "gpt-5-3-codex": "gpt-5.3-codex",
    "gpt-5-codex-high": "gpt-5-codex",
    "gpt-5.1-codex-high": "gpt-5.1-codex",
}
# Bumping this string is the signal that lets commits.sh lower a cached total
# exactly once (AppDelegate → adoptAccountingRevisionIfNeeded). Change it
# whenever this file changes what the headline numbers mean.
ACCOUNTING_REVISION = "turbotokens-counter-v4"


def load(d, name):
    with open(d / name) as f:
        text = f.read()
    if not text.strip():
        raise FileNotFoundError(d / name)
    return json.loads(text)


def model_total(row):
    return sum(row.get(c, 0) or 0 for c in COMPONENTS)


def canonical_model(name):
    if not isinstance(name, str):
        return None
    normalized = name.strip().lower()
    if not normalized or normalized in PLACEHOLDER_MODELS:
        return None
    return MODEL_ALIASES.get(normalized, normalized)


def aggregate_breakdowns(rows):
    """Canonicalize aliases, drop placeholders, and merge duplicate rows."""
    merged = {}
    for raw in rows or []:
        name = canonical_model(raw.get("modelName") or raw.get("model"))
        if not name:
            continue
        row = merged.setdefault(
            name,
            {"modelName": name, **{c: 0 for c in COMPONENTS}, "cost": 0.0},
        )
        for c in COMPONENTS:
            row[c] += raw.get(c, 0) or 0
        row["cost"] += raw.get("cost", 0) or 0
    return sorted(
        (
            row
            for row in merged.values()
            if model_total(row) > 0 or row["cost"] > 0
        ),
        key=lambda row: (-model_total(row), -row["cost"], row["modelName"]),
    )


def aggregate_model_map(models):
    return {
        row["modelName"]: row
        for row in aggregate_breakdowns(
            {"modelName": name, **values}
            for name, values in (models or {}).items()
        )
    }


def replace_agent_month(month, reported, corrected, reported_model_predicate=None):
    """Replace one ccusage agent slice with its independently verified truth."""
    reported_models = aggregate_model_map(reported.get("models"))
    corrected_models = aggregate_model_map(corrected.get("models"))
    # With native counters the two reports describe the same later scan.
    # Do not graft newer counters or model names onto the unified snapshot.
    if (all(reported.get(c, 0) == corrected.get(c, 0) for c in COMPONENTS + ["totalTokens"])
            and reported_models == corrected_models):
        return
    for c in COMPONENTS + ["totalTokens"]:
        month[c] = max(0, month.get(c, 0) - reported.get(c, 0)) + corrected.get(c, 0)

    # A model may have a priced local row and an unpriced cloud row. Keep
    # them apart until pricing, including across consecutive agent corrections.
    sources = {}
    for raw in month.get("modelBreakdowns", []):
        key = canonical_model(raw.get("modelName") or raw.get("model"))
        if key:
            sources.setdefault(key, []).append(raw)

    untouched = []
    grouped = {}
    for key, rows in sources.items():
        if key not in reported_models and reported_model_predicate and reported_model_predicate(key):
            reported_models.update((r["modelName"], r) for r in aggregate_breakdowns(rows))
        prior = reported_models.get(key)
        after = corrected_models.get(key)
        if not prior:
            untouched.extend(rows)
            continue
        if after and all(prior[c] == after[c] for c in COMPONENTS):
            # Identical counters need no subtraction or repricing.
            untouched.extend(rows)
            del reported_models[key], corrected_models[key]
            continue
        # If one source matches the agent slice exactly, only replace it.
        for i, row in enumerate(rows):
            if all((row.get(c) or 0) == prior[c] for c in COMPONENTS + ["cost"]):
                untouched.extend(rows[:i] + rows[i + 1:])
                rows = [row]
                break
        for row in aggregate_breakdowns(rows):
            grouped[key] = row
    for key, raw in reported_models.items():
        if key not in grouped:
            continue
        row = grouped[key]
        raw = dict(raw)
        raw_total = model_total(raw)
        row_total = model_total(row)
        if not raw.get("cost") and raw_total > 0 and row_total > 0:
            raw["cost"] = row.get("cost", 0) * min(1.0, raw_total / row_total)
            reported_models[key] = raw
        for c in COMPONENTS:
            row[c] = max(0, row[c] - (raw.get(c, 0) or 0))
        row["cost"] = max(0.0, row["cost"] - (raw.get("cost", 0) or 0))

    for key, raw in corrected_models.items():
        row = grouped.setdefault(
            key,
            {"modelName": key, **{c: 0 for c in COMPONENTS}, "cost": 0.0},
        )
        for c in COMPONENTS:
            row[c] += raw.get(c, 0) or 0
        reported_row = reported_models.get(key)
        reported_total = model_total(reported_row or {})
        if reported_row and reported_total > 0:
            row["cost"] += (reported_row.get("cost", 0) or 0) * model_total(raw) / reported_total

    month["modelBreakdowns"] = untouched + aggregate_breakdowns(grouped.values())
    month["modelsUsed"] = [r["modelName"] for r in aggregate_breakdowns(month["modelBreakdowns"])]


def cap_model_breakdowns(month):
    """Keep attributed model components within their verified month totals."""
    rows = aggregate_breakdowns(month.get("modelBreakdowns", []))
    for component in COMPONENTS:
        cap = int(month.get(component, 0) or 0)
        values = [int(row.get(component, 0) or 0) for row in rows]
        assigned = sum(values)
        if assigned <= cap or assigned == 0:
            continue
        allocations = []
        for index, value in enumerate(values):
            scaled, remainder = divmod(value * cap, assigned)
            rows[index][component] = scaled
            allocations.append((remainder, rows[index]["modelName"], index))
        remaining = cap - sum(row[component] for row in rows)
        for _, _, index in sorted(allocations, key=lambda item: (-item[0], item[1]))[:remaining]:
            rows[index][component] += 1

    cost_cap = float(month.get("totalCost", 0) or 0)
    assigned_cost = sum(float(row.get("cost", 0) or 0) for row in rows)
    if assigned_cost > cost_cap and assigned_cost > 0:
        factor = cost_cap / assigned_cost
        for row in rows:
            row["cost"] = float(row.get("cost", 0) or 0) * factor
    return aggregate_breakdowns(rows)


def price_model_breakdowns(month):
    """Value unquoted source rows before a quoted source can hide them.

    Component caps retain the existing model allocation. Apply the same
    per-model component ratios to the unquoted portion for pricing only;
    these fractional allocations are never emitted as token counters.
    Reducing a recorded quote under its month budget does not turn its
    already quoted tokens into a new reference-price estimate.
    """
    raw_totals = {}
    unquoted = {}
    for raw in month.get("modelBreakdowns", []):
        name = canonical_model(raw.get("modelName") or raw.get("model"))
        if not name:
            continue
        totals = raw_totals.setdefault(name, {c: 0 for c in COMPONENTS})
        remainder = unquoted.setdefault(name, {c: 0 for c in COMPONENTS})
        for c in COMPONENTS:
            amount = raw.get(c, 0) or 0
            totals[c] += amount
            if not (raw.get("cost", 0) or 0) > 0:
                remainder[c] += amount
    rows = cap_model_breakdowns(month)
    for row in rows:
        name = row["modelName"]
        components = {
            c: row[c] * unquoted[name][c] / raw_totals[name][c]
            if raw_totals[name][c] else 0
            for c in COMPONENTS
        }
        row["listValue"] = row["cost"] + reference_cost(name, components, month.get("period"))
    return rows


def infer_single_reported_model(reported, corrected):
    """Keep a verified identity when the true counter only lacks model splits."""
    if corrected.get("models") or len(reported.get("models") or {}) != 1:
        return corrected
    name = next(iter(reported["models"]))
    out = dict(corrected)
    out["models"] = {name: {c: corrected.get(c, 0) for c in COMPONENTS}}
    out["models"][name]["totalTokens"] = corrected.get("totalTokens", 0)
    return out


def conserve_agent_rows(agent):
    floor_total_tokens(agent["totals"])
    for month in agent["monthly"]:
        floor_total_tokens(month)
        for model in (month.get("models") or {}).values():
            floor_total_tokens(model)


def rep_total(rep):
    return rep.get("totalTokens") or sum(rep.get(c, 0) for c in COMPONENTS)


def corrected_months(unified, agents_raw, codex_true, kimi_true):
    """Apply corrections within one machine's scan before combining models."""
    codex_rep = {m["month"]: m for m in agents_raw["codex"].get("monthly") or []}
    codex_tru = {m["month"]: m for m in codex_true.get("monthly") or []}
    kimi_rep = {m["month"]: m for m in agents_raw["kimi"].get("monthly") or []}
    kimi_tru = {m["month"]: m for m in kimi_true["monthly"]}

    if rep_total(agents_raw["codex"].get("totals") or {}) > 0 and rep_total(codex_true.get("totals") or {}) <= 0:
        raise RuntimeError("codex true counter is empty while ccusage reported data")
    if rep_total(agents_raw["kimi"].get("totals") or {}) > 0 and rep_total(kimi_true.get("totals") or {}) <= 0:
        raise RuntimeError("kimi true counter is empty while ccusage reported data")

    monthly = []
    for m in unified["monthly"]:
        m = dict(m)
        month = m["period"]

        # ccusage's Codex adapter sums repeated cumulative token_count events.
        # Replace that slice before adding side sources or the frozen baseline.
        crep = codex_rep.get(month)
        if crep:
            replace_agent_month(
                m,
                crep,
                codex_tru.get(month, {"models": {}}),
                reported_model_predicate=lambda name: "codex" in name,
            )

        # Correct kimi (ccusage reads user-history, missing token metadata).
        krep = kimi_rep.get(month)
        ktru = kimi_tru.get(month)
        if krep and rep_total(krep):
            replace_agent_month(m, krep, infer_single_reported_model(krep, ktru or {"models": {}}))

        # Rebuild the month's cost from the (possibly corrected) model rows.
        breakdowns = []
        total_cost = 0.0
        for b in m.get("modelBreakdowns", []):
            total_cost += b.get("cost", 0)
            breakdowns.append(dict(b))
        m["modelBreakdowns"] = breakdowns
        m["totalCost"] = total_cost
        floor_total_tokens(m)
        monthly.append(m)

    return monthly


def scan_host():
    release = platform.mac_ver()[0]
    return {
        "os": f"macOS {release}" if release else platform.system(),
        "arch": platform.machine(),
        "kernel": f"{platform.system()} {platform.release()}",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=pathlib.Path)
    parser.add_argument("baselines", nargs="*")
    parser.add_argument("--scan-start", help="UTC time when the first scanner began")
    args = parser.parse_args()
    d = args.directory
    # A direct rebuild can also be used to examine old exports. Retain
    # the monthly file's age instead of stamping archived usage as current.
    generated_at = args.scan_start
    if generated_at is None:
        mtime = (d / "monthly.json").stat().st_mtime
        generated_at = datetime.datetime.fromtimestamp(mtime, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    unified = load(d, "monthly.json")
    daily = load(d, "daily.json")
    for day in daily["daily"]:
        floor_total_tokens(day)
    agents_raw = {
        a: load(d, f"agent-{a}.json")
        for a in ("claude", "codex", "droid", "kimi", "opencode")
    }
    for name in UNIFIED_AGENTS:
        if name in unified.get("agentReports", {}):
            agents_raw[name] = unified["agentReports"][name]
    # Muse is scanned only when the counter supports it (turbotokens 1.1.6+).
    try:
        agents_raw["muse"] = load(d, "agent-muse.json")
    except FileNotFoundError:
        pass
    codex_true = load(d, "codex-true.json")
    try:
        cursor = load(d, "cursor.json")
    except FileNotFoundError:
        cursor = {"totals": {}, "monthly": []}
    try:
        grok = load(d, "grok-true.json")
    except FileNotFoundError:
        grok = {"totals": {}, "monthly": []}
    try:
        hermes = load(d, "hermes-true.json")
    except FileNotFoundError:
        hermes = {"totals": {}, "monthly": []}
    try:
        kimi_true = load(d, "kimi-true.json")
    except FileNotFoundError:
        kimi_true = {"totals": {}, "monthly": []}
    try:
        sources = load(d, "sources.json")
    except FileNotFoundError:
        sources = []

    if unified.get("correctedBySource"):
        monthly = unified["monthly"]
    else:
        monthly = corrected_months(unified, agents_raw, codex_true, kimi_true)

    # Merge a token-accounted side source (cursor dashboard, grok logs) into the
    # unified monthly series — each contributes its own components + model rows.
    by_period = {m["period"]: m for m in monthly}

    def merge_source(src, label):
        for raw_month in src.get("monthly") or []:
            cm = dict(raw_month)
            floor_total_tokens(cm)
            m = by_period.get(cm["month"])
            if m is None:
                m = {
                    "period": cm["month"], "agent": "all",
                    "inputTokens": 0, "outputTokens": 0, "cacheCreationTokens": 0,
                    "cacheReadTokens": 0, "totalTokens": 0, "totalCost": 0.0,
                    "modelsUsed": [], "modelBreakdowns": [],
                    "metadata": {"agents": [label]},
                }
                by_period[cm["month"]] = m
                monthly.append(m)
            else:
                m.setdefault("metadata", {}).setdefault("agents", []).append(label)
            for c in COMPONENTS:
                m[c] = m.get(c, 0) + cm.get(c, 0)
            m["totalTokens"] += cm["totalTokens"]
            m["totalCost"] += cm.get("totalCost", 0)
            for model, mm in (cm.get("models") or {}).items():
                m["modelBreakdowns"].append({
                    "modelName": model,
                    "inputTokens": mm.get("inputTokens", 0),
                    "outputTokens": mm.get("outputTokens", 0),
                    "cacheCreationTokens": mm.get("cacheCreationTokens", 0),
                    "cacheReadTokens": mm.get("cacheReadTokens", 0),
                    "cost": mm.get("cost", 0),
                })
                if model not in m.get("modelsUsed", []):
                    m.setdefault("modelsUsed", []).append(model)

    merge_source(cursor, "cursor")  # token accounting from 2025-07 (earlier was request-based)
    merge_source(grok, "grok")
    merge_source(hermes, "hermes")  # cloud swarm gateway; only visible in its sqlite DBs
    if rep_total(hermes.get("totals") or {}) > 0:
        # monthly.json only describes ccusage's direct/mirrored cloud logs.
        # Preserve the Hermes side ledger as its own source so README fleet
        # totals include every cloud profile and offline cache fallback.
        sources = list(sources) + [{
            "label": "cloud-hermes",
            "totals": copy.deepcopy(hermes.get("totals") or {}),
        }]

    # --- frozen baselines: usage whose raw logs no longer exist (the old cloud
    #     box, purged local transcripts). Everything above is recounted from
    #     raw logs on every run; these slices have no raw logs left, so they
    #     are added back verbatim. ---
    baselines = []
    for path in args.baselines:
        try:
            with open(path) as fh:
                loaded = json.load(fh)
        except FileNotFoundError:
            print(f"build_tokens_json: baseline {path} missing; skipped", file=sys.stderr)
            continue
        if loaded:
            baselines.append(loaded)
    for baseline in baselines:
        expected = floor_total_tokens(dict(baseline.get("totals") or {})).get("totalTokens")
        actual = sum(floor_total_tokens(dict(m)).get("totalTokens", 0)
                     for m in baseline.get("monthly", []))
        if expected is not None and actual != expected:
            raise ValueError("Frozen baseline monthly usage disagrees with its total")
        for raw_month in baseline.get("monthly", []):
            bm = dict(raw_month)
            floor_total_tokens(bm)
            m = by_period.get(bm["period"])
            if m is None:
                m = {
                    "period": bm["period"], "agent": "all",
                    "inputTokens": 0, "outputTokens": 0, "cacheCreationTokens": 0,
                    "cacheReadTokens": 0, "totalTokens": 0, "totalCost": 0.0,
                    "modelsUsed": [], "modelBreakdowns": [],
                    "metadata": {"agents": []},
                }
                by_period[bm["period"]] = m
                monthly.append(m)
            for c in COMPONENTS + ["totalTokens", "totalCost"]:
                m[c] = m.get(c, 0) + bm.get(c, 0)
            m["modelBreakdowns"].extend(bm.get("modelBreakdowns", []))
            for model in bm.get("modelsUsed", []):
                if model not in m.get("modelsUsed", []):
                    m.setdefault("modelsUsed", []).append(model)
            for agent in (bm.get("metadata") or {}).get("agents", []):
                agents_list = m.setdefault("metadata", {}).setdefault("agents", [])
                if agent not in agents_list:
                    agents_list.append(agent)

        by_day = {dd["period"]: dd for dd in daily["daily"]}
        for raw_day in baseline.get("daily", []):
            bd = dict(raw_day)
            floor_total_tokens(bd)
            dd = by_day.get(bd["period"])
            if dd is None:
                continue  # outside the live 35-day window; totals come from monthly
            for c in COMPONENTS + ["totalTokens", "totalCost"]:
                dd[c] = dd.get(c, 0) + bd.get(c, 0)

    # One public row per real model. Placeholder router labels remain counted
    # in all-time totals but are intentionally left unattributed.
    for m in monthly:
        floor_total_tokens(m)
        m["modelBreakdowns"] = price_model_breakdowns(m)
        m["modelsUsed"] = [row["modelName"] for row in m["modelBreakdowns"]]
    for day in daily["daily"]:
        floor_total_tokens(day)

    monthly.sort(key=lambda m: m["period"])

    # Sum the values computed before source rows lost their quote coverage.
    # Recorded cost and reference value for unquoted sources stay separate.
    for m in monthly:
        m["listValueUsd"] = 0.0
        for row in m["modelBreakdowns"]:
            m["listValueUsd"] += row["listValue"]

    totals = {c: sum(m.get(c, 0) for m in monthly) for c in COMPONENTS}
    totals["totalTokens"] = sum(m["totalTokens"] for m in monthly)
    totals["totalCost"] = sum(m["totalCost"] for m in monthly)
    totals["listValueUsd"] = sum(m["listValueUsd"] for m in monthly)
    floor_total_tokens(totals)

    agents = {}
    for name, raw in agents_raw.items():
        agents[name] = {
            "totals": copy.deepcopy(raw.get("totals") or {}),
            "monthly": copy.deepcopy(raw.get("monthly") or []),
        }
    # Use the same corrected Codex scope in the per-agent receipt.
    agents["codex"] = {
        "totals": copy.deepcopy(codex_true.get("totals") or {}),
        "monthly": copy.deepcopy(codex_true.get("monthly") or []),
    }
    agents["cursor"] = {
        "totals": copy.deepcopy(cursor.get("totals") or {}),
        "monthly": copy.deepcopy(cursor.get("monthly") or []),
    }
    agents["grok"] = {
        "totals": copy.deepcopy(grok.get("totals") or {}),
        "monthly": copy.deepcopy(grok.get("monthly") or []),
    }
    agents["kimi"] = {
        "totals": copy.deepcopy(kimi_true.get("totals") or {}),
        "monthly": copy.deepcopy(kimi_true.get("monthly") or []),
    }
    agents["hermes"] = {
        "totals": copy.deepcopy(hermes.get("totals") or {}),
        "monthly": copy.deepcopy(hermes.get("monthly") or []),
    }
    for agent in agents.values():
        conserve_agent_rows(agent)

    for baseline in baselines:
        for name, b in (baseline.get("agents") or {}).items():
            a = agents.setdefault(name, {"totals": {}, "monthly": []})
            at = a["totals"]
            baseline_totals = dict(b.get("totals", {}))
            floor_total_tokens(baseline_totals)
            for c in COMPONENTS + ["totalTokens", "totalCost"]:
                at[c] = at.get(c, 0) + baseline_totals.get(c, 0)
            by_month = {m["month"]: m for m in a["monthly"]}
            for raw_month in b.get("monthly", []):
                bm = copy.deepcopy(raw_month)
                floor_total_tokens(bm)
                for model in (bm.get("models") or {}).values():
                    floor_total_tokens(model)
                m = by_month.get(bm["month"])
                if m is None:
                    a["monthly"].append(dict(bm))
                    continue
                for c in COMPONENTS + ["totalTokens", "totalCost"]:
                    m[c] = m.get(c, 0) + bm.get(c, 0)
                models = m.setdefault("models", {})
                for model, mm in (bm.get("models") or {}).items():
                    om = models.setdefault(model, {})
                    for c in COMPONENTS + ["totalTokens", "cost"]:
                        om[c] = om.get(c, 0) + mm.get(c, 0)
                    if model not in m.get("modelsUsed", []):
                        m.setdefault("modelsUsed", []).append(model)
            a["monthly"].sort(key=lambda m: m["month"])
        sources = list(sources) + [{
            "label": baseline.get("label") or "cloud-baseline",
            "totals": copy.deepcopy(baseline.get("totals", {})),
        }]

    for agent in agents.values():
        conserve_agent_rows(agent)
    for source in sources:
        if isinstance(source.get("totals"), dict):
            floor_total_tokens(source["totals"])

    # A suspended collector can finish many hours after its first input was
    # read. Carry the oldest read time through publication and reconciliation.
    now = datetime.datetime.now(datetime.timezone.utc)
    reason = stale_reason({"generated_at": generated_at}, now)
    if args.scan_start is not None and reason:
        sys.exit(f"Refusing scan start time: {reason}")
    out = {
        "generated_at": generated_at,
        "totals": totals,
        "monthly": monthly,
        "daily": daily["daily"],
        "agents": agents,
        "sources": sources,
        # The Mac that ran the scan, for the README header (the cards render
        # on a Linux runner and can't read it themselves).
        "host": scan_host(),
        "corrections": {
            "accountingRevision": ACCOUNTING_REVISION,
            "codexCumulativeAdjusted": True,
            "codexReportedTotal": agents_raw["codex"].get("totals", {}).get("totalTokens"),
            "codexTrueTotal": codex_true.get("totals", {}).get("totalTokens"),
            "kimiWireAdjusted": True,
            "kimiReportedTotal": agents_raw["kimi"].get("totals", {}).get("totalTokens"),
            "kimiTrueTotal": kimi_true["totals"].get("totalTokens"),
            "cloudHermesAccounted": rep_total(hermes.get("totals") or {}) > 0,
            "cloudHermesTotal": hermes.get("totals", {}).get("totalTokens", 0),
            "componentTotalsConserved": True,
            "listValuePriced": True,
            "listValueUsd": totals["listValueUsd"],
            "reportedCostUsd": totals["totalCost"],
            "note": (
                "totals.listValueUsd is the list-price equivalent: every provider-quoted "
                "cost kept as-is, plus a reference quote for the subscription rows that "
                "report zero (codex/kimi/grok/hermes). totals.totalCost remains what was "
                "actually quoted. "
                "codex counted from monotonic total_token_usage deltas; repeated token_count events removed. "
                "kimi counted from ~/.kimi/sessions/**/wire.jsonl StatusUpdate "
                "token_usage; ccusage reads user-history and undercounts. "
                "complete component rows are floored at input + output + cache write + cache read "
                "while larger provider totals preserve unclassified/reasoning tokens. "
                "daily[] period components remain as reported (relative shape only)."
            ),
        },
    }
    json.dump(out, sys.stdout)


if __name__ == "__main__":
    main()
