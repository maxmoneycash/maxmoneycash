"""Require a complete native monthly scope with Grok excluded at its source."""
import json
import math
from pathlib import Path
import sys

from token_accounting import COMPONENTS

COUNTS = COMPONENTS + ["totalTokens"]


def require(ok, message):
    if not ok:
        raise ValueError("Unsafe monthly scanner scope: " + message)


def validate_models(row):
    models = row.get("modelBreakdowns")
    require(isinstance(models, list), "missing model breakdown")
    for model in models:
        require(isinstance(model, dict) and isinstance(model.get("modelName"), str) and model["modelName"],
                "invalid model")
        require(all(type(model.get(k)) is int and model[k] >= 0 for k in COMPONENTS), "invalid model counters")
        cost = model.get("cost")
        require(type(cost) in (int, float) and math.isfinite(cost) and cost >= 0, "invalid model cost")
    require(all(sum(m[k] for m in models) == row[k] for k in COMPONENTS), "model counters disagree")
    require(math.isclose(sum(m["cost"] for m in models), row["totalCost"],
                         rel_tol=1e-9, abs_tol=1e-8), "model costs disagree")


def validate(report):
    def counts(row):
        require(isinstance(row, dict) and all(type(row.get(k)) is int and row[k] >= 0 for k in COUNTS),
                "invalid counters")
        require(row["totalTokens"] >= sum(row[k] for k in COMPONENTS), "invalid headline")
        cost = row.get("totalCost")
        require(type(cost) in (int, float) and math.isfinite(cost) and cost >= 0, "invalid cost")

    def conserved(parent, children):
        counts(parent)
        for child in children:
            counts(child)
        require(all(parent[k] == sum(c[k] for c in children) for k in COUNTS),
                "agent or month token totals disagree")
        require(math.isclose(parent["totalCost"], sum(c["totalCost"] for c in children),
                             rel_tol=1e-9, abs_tol=1e-8), "agent or month costs disagree")

    require(isinstance(report, dict) and isinstance(report.get("monthly"), list), "missing months")
    periods = set()
    for month in report["monthly"]:
        require(isinstance(month, dict), "invalid month")
        period = month.get("period")
        require(isinstance(period, str) and period and period not in periods, "invalid or duplicate period")
        periods.add(period)
        agents = month.get("agents")
        require(isinstance(agents, list), "missing --by-agent breakdown")
        names = []
        for agent in agents:
            require(isinstance(agent, dict) and isinstance(agent.get("agent"), str) and agent["agent"],
                    "invalid agent")
            names.append(agent["agent"])
        require(len(names) == len(set(names)), "duplicate agents")
        require("grok" not in names, "native Grok was not excluded")
        metadata = month.get("metadata")
        require(isinstance(metadata, dict) and isinstance(metadata.get("agents"), list), "missing source names")
        require(sorted(metadata["agents"]) == sorted(names), "source names disagree")
        conserved(month, agents)
        validate_models(month)
    conserved(report.get("totals"), report["monthly"])


def has_agent_models(report):
    return all("modelBreakdowns" in a for m in report["monthly"] for a in m["agents"])


def has_activity(row):
    # A missing or zero headline can still become positive when the merger
    # floors it to the component sum. Also catch model-only and fee-only rows.
    fields = COUNTS + ["reasoningOutputTokens", "totalCost", "cost", "costUSD"]
    models = (row.get("models") or {}).values()
    breakdowns = row.get("modelBreakdowns") or []
    return any(item.get(k) for item in (row, *models, *breakdowns) for k in fields)


def validate_agents(path, agents):
    # Scans run at different times and may cross a local month boundary.
    # A positive all-time native result still requires some local activity.
    with path.open() as source:
        report = json.load(source)
    rows = [a for month in report["monthly"] for a in month["agents"]]
    present = {a["agent"] for a in rows}
    active = {a["agent"] for a in rows if a["totalTokens"]}
    complete = has_agent_models(report)
    for agent in agents:
        with (path.parent / f"agent-{agent}.json").open() as source:
            scan = json.load(source)
        months = scan.get("monthly")
        if not isinstance(months, list) or not isinstance(scan.get("totals"), dict):
            raise ValueError(f"Invalid monthly report for {agent}")
        if complete and agent not in present and any(has_activity(r) for r in [scan["totals"], *months]):
            raise ValueError(f"Activity for {agent} absent from the monthly snapshot")
        if agent in active and (not scan["totals"].get("totalTokens")
                                or not any(row.get("totalTokens") for row in months)):
            raise ValueError(f"Empty monthly report for active agent {agent}")


if __name__ == "__main__":
    if len(sys.argv) > 2:
        validate_agents(Path(sys.argv[1]), sys.argv[2:])
    else:
        with open(sys.argv[1]) as source:
            validate(json.load(source))
