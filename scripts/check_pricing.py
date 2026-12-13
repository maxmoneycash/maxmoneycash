"""Compare two monthly ledgers before replacing an existing estimate."""
import argparse
import json
import math
import pathlib
import sys

from model_pricing import family_of, model_price
from token_accounting import COMPONENTS, component_total


def rows(ledger):
    index = {}
    for month in ledger.get("monthly") or []:
        period = month.get("period")
        for row in month.get("modelBreakdowns") or []:
            name = row.get("modelName") or row.get("model")
            if period and name and row.get("listValue") is not None:
                index[period, name] = row
    return index


def family_estimates(index):
    """Identify family estimates, including rows with partial recorded cost."""
    return {name for (_, name), row in index.items()
            if row["listValue"] > (row.get("cost") or 0)
            and model_price(name) is None and family_of(name) not in ("free", "unknown")}


def unpriced(index):
    return {name for (_, name), row in index.items()
            if row["listValue"] == 0 and component_total(row) > 0
            and family_of(name) == "unknown" and model_price(name) is None}


def changes(old, new):
    # A renamed model or a different allocation of cache reads can hide
    # a drop from the per-model comparisons below.
    previous_totals, current_totals = old.get("totals") or {}, new.get("totals") or {}
    old_value = previous_totals.get("listValueUsd")
    new_value = current_totals.get("listValueUsd")
    if (old_value is not None and new_value is not None and old_value - new_value > 0.005
            and current_totals.get("totalTokens", 0) >= previous_totals.get("totalTokens", 0)):
        yield (f"All-time list value fell from ${old_value:,.2f} to ${new_value:,.2f} "
               "while the total token count held steady or grew.")
    before, after = rows(old), rows(new)
    for name in sorted(unpriced(after) - unpriced(before)):
        yield f"{ascii(name)} has usage but no recorded or reference price."
    for name in sorted(family_estimates(after) - family_estimates(before)):
        yield f"{ascii(name)} has no model-specific rate. Using the {family_of(name)} estimate."
    for key in sorted(before.keys() & after.keys()):
        previous, current = before[key], after[key]
        a, b = previous["listValue"], current["listValue"]
        if math.isclose(a, b, rel_tol=1e-12, abs_tol=0.005):
            continue
        counts = tuple(previous.get(c) or 0 for c in COMPONENTS)
        updated = tuple(current.get(c) or 0 for c in COMPONENTS)
        if counts == updated:
            reason = "unchanged token counts"
        elif b < a and all(y >= x for x, y in zip(counts, updated)):
            reason = "growing token counts"
        else:
            continue
        period, name = key
        yield (f"{ascii(period)} {ascii(name)} list value changed from "
               f"${a:,.2f} to ${b:,.2f} with {reason}.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("previous", type=pathlib.Path)
    parser.add_argument("candidate", type=pathlib.Path)
    parser.add_argument("--strict", action="store_true", help="Reject an unexpected pricing change")
    args = parser.parse_args()
    previous = json.loads(args.previous.read_text()) if args.previous.exists() else {}
    candidate = json.loads(args.candidate.read_text())
    findings = list(changes(previous, candidate))
    for finding in findings:
        print(f"Pricing warning: {finding}", file=sys.stderr)
    if findings and args.strict:
        print("Pricing check stopped publication. Review the candidate ledger.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
