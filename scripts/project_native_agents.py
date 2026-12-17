"""Reuse complete local Turbo Tokens breakdowns before separate reads can drift."""
import json
import math
from pathlib import Path
import sys

from merge_token_sources import AGENTS, unified_agent_reports
from token_accounting import COMPONENTS
from validate_monthly_scope import has_agent_models, require, validate, validate_models


def model_totals(rows):
    totals = {}
    for row in rows:
        model = totals.setdefault(row["modelName"], dict.fromkeys([*COMPONENTS, "cost"], 0))
        for key in model:
            model[key] += row[key]
    return totals


def project(report):
    validate(report)
    for month in report["monthly"]:
        for agent in month["agents"]:
            if "modelBreakdowns" in agent:
                validate_models(agent)
    # Older readers omit this field. Never project a partial history.
    if not has_agent_models(report):
        return {}

    for month in report["monthly"]:
        expected = model_totals(month["modelBreakdowns"])
        actual = model_totals(row for a in month["agents"] for row in a["modelBreakdowns"])
        require(actual.keys() == expected.keys(), "agent and month model names disagree")
        for name, totals in expected.items():
            require(all(actual[name][k] == totals[k] for k in COMPONENTS),
                    "agent and month model counters disagree")
            require(math.isclose(actual[name]["cost"], totals["cost"], rel_tol=1e-9, abs_tol=1e-8),
                    "agent and month model costs disagree")
    return unified_agent_reports([report], names=AGENTS)


if __name__ == "__main__":
    path = Path(sys.argv[1])
    for name, report in project(json.loads(path.read_text())).items():
        # Only fixed local agent names can become filenames in the scan directory.
        with (path.parent / f"agent-{name}.json").open("x") as output:
            json.dump(report, output)
