#!/usr/bin/env python3
"""merge_token_sources.py - merge token-usage JSON from multiple machines.

The README stats pipeline runs locally on a Mac, but the user also runs a fleet
of agents on a cloud box (agent-host). This script merges the local ccusage
outputs with one or more remote machine outputs so build_tokens_json.py sees a
single combined source directory.

Usage: python3 merge_token_sources.py <output_dir> <source_dir> [<source_dir> ...]
"""

import json
import pathlib
import sys

from build_tokens_json import UNIFIED_AGENTS, aggregate_breakdowns
from build_tokens_json import corrected_months
from hermes_true_usage import check_cloud_overlap
from token_accounting import COMPONENTS, floor_total_tokens
from validate_monthly_scope import validate_models


AGENTS = ["claude", "codex", "droid", "kimi", "opencode", "muse"]  # muse: turbotokens 1.1.6+
TRUE_SOURCES = ["codex-true", "kimi-true", "grok-true", "cursor", "hermes-true"]


def load(d, name):
    with open(d / name) as f:
        text = f.read()
    if not text.strip():
        raise FileNotFoundError(d / name)
    return json.loads(text)


def optional_scan(directory, name):
    try:
        return load(directory, name)
    except FileNotFoundError:
        return {"monthly": [], "totals": {}}


def merge_monthly(sources):
    """Merge ccusage monthly.json sources by period."""
    by_period = {}
    for src in sources:
        for raw_month in src.get("monthly", []):
            m = dict(raw_month)
            floor_total_tokens(m)
            period = m["period"]
            if period not in by_period:
                by_period[period] = {
                    "agent": "all",
                    "period": period,
                    "inputTokens": 0,
                    "outputTokens": 0,
                    "cacheCreationTokens": 0,
                    "cacheReadTokens": 0,
                    "totalTokens": 0,
                    "totalCost": 0.0,
                    "modelsUsed": [],
                    "modelBreakdowns": [],
                    "metadata": {"agents": []},
                }
            out = by_period[period]
            for c in COMPONENTS:
                out[c] += m.get(c, 0)
            out["totalTokens"] += m.get("totalTokens", 0)
            out["totalCost"] += m.get("totalCost", 0.0)
            for model in m.get("modelsUsed", []):
                if model not in out["modelsUsed"]:
                    out["modelsUsed"].append(model)
            out["modelBreakdowns"].extend(
                dict(row) for row in m.get("modelBreakdowns", [])
            )
            for agent in m.get("metadata", {}).get("agents", []):
                if agent not in out["metadata"]["agents"]:
                    out["metadata"]["agents"].append(agent)
    monthly = sorted(by_period.values(), key=lambda m: m["period"])
    for month in monthly:
        floor_total_tokens(month)
    totals = {c: sum(m.get(c, 0) for m in monthly) for c in COMPONENTS}
    totals["totalTokens"] = sum(m["totalTokens"] for m in monthly)
    totals["totalCost"] = sum(m["totalCost"] for m in monthly)
    floor_total_tokens(totals)
    return {"monthly": monthly, "totals": totals}


def merge_daily(sources):
    """Merge ccusage daily.json sources by period."""
    by_period = {}
    for src in sources:
        for raw_day in src.get("daily", []):
            d = dict(raw_day)
            floor_total_tokens(d)
            period = d["period"]
            if period not in by_period:
                by_period[period] = {
                    "agent": "all",
                    "period": period,
                    "inputTokens": 0,
                    "outputTokens": 0,
                    "cacheCreationTokens": 0,
                    "cacheReadTokens": 0,
                    "totalTokens": 0,
                    "totalCost": 0.0,
                    "modelsUsed": [],
                    "modelBreakdowns": [],
                    "metadata": {"agents": []},
                }
            out = by_period[period]
            for c in COMPONENTS:
                out[c] += d.get(c, 0)
            out["totalTokens"] += d.get("totalTokens", 0)
            out["totalCost"] += d.get("totalCost", 0.0)
            for model in d.get("modelsUsed", []):
                if model not in out["modelsUsed"]:
                    out["modelsUsed"].append(model)
            out["modelBreakdowns"].extend(
                dict(row) for row in d.get("modelBreakdowns", [])
            )
            for agent in d.get("metadata", {}).get("agents", []):
                if agent not in out["metadata"]["agents"]:
                    out["metadata"]["agents"].append(agent)
    daily = sorted(by_period.values(), key=lambda d: d["period"])
    for day in daily:
        floor_total_tokens(day)
    totals = {c: sum(d.get(c, 0) for d in daily) for c in COMPONENTS}
    totals["totalTokens"] = sum(d["totalTokens"] for d in daily)
    totals["totalCost"] = sum(d["totalCost"] for d in daily)
    floor_total_tokens(totals)
    return {"daily": daily, "totals": totals}


def merge_agent(sources):
    """Merge per-agent ccusage JSON (agent-<name>.json) sources by month."""
    by_month = {}
    for src in sources:
        for raw_month in src.get("monthly", []):
            m = dict(raw_month)
            floor_total_tokens(m)
            month = m["month"]
            if month not in by_month:
                by_month[month] = {
                    "month": month,
                    "inputTokens": 0,
                    "outputTokens": 0,
                    "cacheCreationTokens": 0,
                    "cacheReadTokens": 0,
                    "totalTokens": 0,
                    "totalCost": 0.0,
                    "models": {},
                    "modelsUsed": [],
                }
            out = by_month[month]
            for c in COMPONENTS:
                out[c] += m.get(c, 0)
            out["totalTokens"] += m.get("totalTokens", 0)
            out["totalCost"] += m.get("totalCost", 0.0)
            for model, raw_model in (m.get("models") or {}).items():
                mm = dict(raw_model)
                floor_total_tokens(mm)
                if model not in out["models"]:
                    out["models"][model] = {
                        "inputTokens": 0,
                        "outputTokens": 0,
                        "cacheCreationTokens": 0,
                        "cacheReadTokens": 0,
                        "totalTokens": 0,
                        "cost": 0.0,
                    }
                om = out["models"][model]
                for c in COMPONENTS + ["totalTokens", "cost"]:
                    om[c] = om.get(c, 0) + mm.get(c, 0)
                if model not in out["modelsUsed"]:
                    out["modelsUsed"].append(model)
    monthly = sorted(by_month.values(), key=lambda m: m["month"])
    for month in monthly:
        floor_total_tokens(month)
        for model in month["models"].values():
            floor_total_tokens(model)
    totals = {c: sum(m.get(c, 0) for m in monthly) for c in COMPONENTS}
    totals["totalTokens"] = sum(m["totalTokens"] for m in monthly)
    totals["totalCost"] = sum(m["totalCost"] for m in monthly)
    floor_total_tokens(totals)
    return {"monthly": monthly, "totals": totals}


def unified_agent_reports(monthly_sources, names=UNIFIED_AGENTS):
    """Project the scanner's named rows without adding usage to the grand total."""
    months = {}
    for source in monthly_sources:
        for month in source.get("monthly", []):
            for row in month.get("agents") or []:
                if not isinstance(row, dict) or row.get("agent") not in names:
                    continue
                # Share only the same counters as a standalone agent report.
                if "modelBreakdowns" in row:
                    validate_models(row)
                models = {m["modelName"]: m for m in aggregate_breakdowns(row.get("modelBreakdowns"))}
                counts = {k: row[k] for k in COMPONENTS + ["totalTokens", "totalCost"]}
                months.setdefault(row["agent"], []).append({
                    "month": month["period"], **counts, "models": models,
                })
    return {name: merge_agent([{"monthly": rows}]) for name, rows in months.items()}


def merge_true(sources):
    """Merge codex-true / kimi-true / grok-true / cursor sources by month."""
    by_month = {}
    for src in sources:
        for raw_month in src.get("monthly", []):
            m = dict(raw_month)
            floor_total_tokens(m)
            month = m["month"]
            if month not in by_month:
                by_month[month] = {
                    "month": month,
                    "inputTokens": 0,
                    "outputTokens": 0,
                    "cacheCreationTokens": 0,
                    "cacheReadTokens": 0,
                    "totalTokens": 0,
                    "totalCost": 0.0,
                    "models": {},
                }
            out = by_month[month]
            for c in COMPONENTS:
                out[c] += m.get(c, 0)
            out["totalTokens"] += m.get("totalTokens", 0)
            out["totalCost"] += m.get("totalCost", 0.0)
            for model, raw_model in (m.get("models") or {}).items():
                mm = dict(raw_model)
                floor_total_tokens(mm)
                if model not in out["models"]:
                    out["models"][model] = {
                        "inputTokens": 0,
                        "outputTokens": 0,
                        "cacheCreationTokens": 0,
                        "cacheReadTokens": 0,
                        "totalTokens": 0,
                        "cost": 0.0,
                    }
                om = out["models"][model]
                for c in COMPONENTS + ["totalTokens", "cost"]:
                    om[c] += mm.get(c, 0)
    monthly = sorted(by_month.values(), key=lambda m: m["month"])
    for month in monthly:
        floor_total_tokens(month)
        for model in month["models"].values():
            floor_total_tokens(model)
    totals = {c: sum(m.get(c, 0) for m in monthly) for c in COMPONENTS}
    totals["totalTokens"] = sum(m["totalTokens"] for m in monthly)
    totals["totalCost"] = sum(m["totalCost"] for m in monthly)
    floor_total_tokens(totals)
    return {"monthly": monthly, "totals": totals}


def mirror_agent(directory, evidence):
    """Require one agent with an exact match in every mirrored month."""
    matches = []
    for name in AGENTS:
        filename = f"{name}-true.json" if name in ("codex", "kimi") else f"agent-{name}.json"
        report = optional_scan(directory, filename)
        months = [m for m in report.get("monthly") or [] if m.get("month") in evidence]
        if len(months) != len(evidence):
            continue
        # Some readers fold reasoning into output. Compare both possible
        # representations alongside the total and every other component.
        def matches_month(row):
            expected = evidence.get(row.get("month"))
            if not expected:
                return False
            folded = expected["totalTokens"] - sum(expected[c] for c in COMPONENTS if c != "outputTokens")
            return (row.get("outputTokens") in (expected["outputTokens"], folded)
                    and all(row.get(k, 0) == v for k, v in expected.items() if k != "outputTokens"))
        if {m["month"] for m in months} == set(evidence) and all(matches_month(m) for m in months):
            matches.append(name)
    return matches[0] if len(matches) == 1 else None


def main():
    if len(sys.argv) < 3:
        print("usage: merge_token_sources.py <out_dir> <label>:<src_dir> [<label>:<src_dir> ...]", file=sys.stderr)
        sys.exit(1)

    out_dir = pathlib.Path(sys.argv[1])
    labels, src_dirs = [], []
    for arg in sys.argv[2:]:
        if ":" in arg:
            label, path = arg.split(":", 1)
        else:
            label, path = f"source-{len(labels) + 1}", arg
        labels.append(label)
        src_dirs.append(pathlib.Path(path))
    out_dir.mkdir(parents=True, exist_ok=True)

    # monthly
    monthly_sources = [load(d, "monthly.json") for d in src_dirs]
    if len(src_dirs) > 1:
        # Keep quotes associated with the machine that recorded them. Once
        # merged, a changed cloud counter could also scale a local quote.
        for directory, report in zip(src_dirs, monthly_sources):
            agents = {a: optional_scan(directory, f"agent-{a}.json") for a in ("codex", "kimi")}
            report["monthly"] = corrected_months(
                report, agents, optional_scan(directory, "codex-true.json"),
                optional_scan(directory, "kimi-true.json"),
            )
    # Compare the rows that enter the ledger. A scanner's raw header can
    # survive a failed read or precede a per-machine Codex/Kimi correction.
    sources = []
    for label, directory, report in zip(labels, src_dirs, monthly_sources):
        totals = merge_monthly([report])["totals"]
        source = {"label": label, "totals": totals}
        if label == "cloud":
            hermes = optional_scan(directory, "hermes-true.json")
            evidence = hermes.get("excludedMonthly", {})
            check_cloud_overlap(report, evidence, hermes.get("retainedMonths", []))
            mirrored = sum(m["totalTokens"] for m in evidence.values())
            source["mirroredHermesTokens"] = mirrored
            if mirrored:
                host = mirror_agent(directory, evidence)
                if host:
                    source["mirroredAgent"] = host
        sources.append(source)
    (out_dir / "sources.json").write_text(json.dumps(sources))
    merged = merge_monthly(monthly_sources)
    # Only local scans have been checked by validate_monthly_scope.py.
    local = [report for label, report in zip(labels, monthly_sources) if label == "local"]
    reports = unified_agent_reports(local)
    if reports:
        merged["agentReports"] = reports
    if len(src_dirs) > 1:
        merged["correctedBySource"] = True
    (out_dir / "monthly.json").write_text(json.dumps(merged))

    # daily
    daily_sources = [load(d, "daily.json") for d in src_dirs]
    (out_dir / "daily.json").write_text(json.dumps(merge_daily(daily_sources)))

    # agents
    for agent in AGENTS:
        agent_sources = []
        for d in src_dirs:
            try:
                agent_sources.append(load(d, f"agent-{agent}.json"))
            except FileNotFoundError:
                pass
        if agent_sources:
            (out_dir / f"agent-{agent}.json").write_text(json.dumps(merge_agent(agent_sources)))

    # true counters / side sources
    for name in TRUE_SOURCES:
        true_sources = []
        for d in src_dirs:
            try:
                true_sources.append(load(d, f"{name}.json"))
            except FileNotFoundError:
                pass
        if true_sources:
            (out_dir / f"{name}.json").write_text(json.dumps(merge_true(true_sources)))

    print(f"merged {len(src_dirs)} source(s) into {out_dir}")


if __name__ == "__main__":
    main()
