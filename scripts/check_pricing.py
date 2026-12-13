"""Compare two monthly ledgers or check one ledger for unpriced usage."""
import argparse
import json
from decimal import Decimal
import pathlib
import sys

from model_pricing import ANTIGRAVITY_PRICES, family_of, model_price, reference_cost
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


def unpriced_rows(index):
    """A newly available rate does not change a previously saved zero."""
    for (period, name), row in index.items():
        if row["listValue"] or row.get("cost") or family_of(name) == "free":
            continue
        rate = model_price(name, period)
        if component_total(row) and (rate is None or any(rate)):
            yield period, name, row


def unpriced_models(index):
    return {name for _, name, _ in unpriced_rows(index)}


def price_changed(a, b):
    # Apply the half-cent threshold to the decimal values printed in the ledger.
    return abs(Decimal(str(a)) - Decimal(str(b))) > Decimal("0.005")


def changes(old, new):
    # A renamed model or a different allocation of cache reads can hide
    # a drop from the per-model comparisons below.
    previous_totals, current_totals = old.get("totals") or {}, new.get("totals") or {}
    old_value = previous_totals.get("listValueUsd")
    new_value = current_totals.get("listValueUsd")
    if (old_value is not None and new_value is not None and old_value > new_value and price_changed(old_value, new_value)
            and current_totals.get("totalTokens", 0) >= previous_totals.get("totalTokens", 0)):
        yield (f"All-time list value fell from ${old_value:,.2f} to ${new_value:,.2f} "
               "while the total token count held steady or grew.")
    before, after = rows(old), rows(new)
    for name in sorted(unpriced_models(after) - unpriced_models(before)):
        yield f"{ascii(name)} has usage but no recorded or reference price in the ledger."
    for name in sorted(family_estimates(after) - family_estimates(before)):
        yield f"{ascii(name)} has no model-specific rate. Using the {family_of(name)} estimate."
    for key in sorted(before.keys() & after.keys()):
        previous, current = before[key], after[key]
        a, b = previous["listValue"], current["listValue"]
        if not price_changed(a, b):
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
    parser.add_argument("ledger", type=pathlib.Path)
    parser.add_argument("candidate", nargs="?", type=pathlib.Path)
    parser.add_argument("--coverage", action="store_true", help="Summarize unpriced usage in one ledger")
    parser.add_argument("--strict", action="store_true", help="Exit 1 on findings")
    args = parser.parse_args()
    if args.coverage:
        if args.candidate is not None:
            parser.error("--coverage takes one ledger")
        index = rows(json.loads(args.ledger.read_text()))
        if not index:
            parser.error("No monthly model rows with list values to check")
        missing = list(unpriced_rows(index))
        total = sum(component_total(r) for _, _, r in missing)
        names = {name for _, name, _ in missing}
        placeholders = sum(component_total(r) for _, name, r in missing
                           if name.lower().startswith("model_placeholder_"))
        units = "model ID" if len(names) == 1 else "model IDs"
        print(f"Unpriced monthly rows contain {total:,} tokens across "
              f"{len(names)} {units}, including {placeholders:,} tokens with placeholder IDs.")
        known = [(p, n, r) for p, n, r in missing if n.lower() in ANTIGRAVITY_PRICES]
        if known:
            recovered = sum(component_total(r) for _, _, r in known)
            estimate = sum(reference_cost(n, r, p) for p, n, r in known)
            print(f"Verified Antigravity IDs cover {recovered:,} tokens with an estimated "
                  f"list value of ${estimate:,.2f}. The ledger is unchanged.")
        other = [(p, n, r) for p, n, r in missing
                 if n.lower() not in ANTIGRAVITY_PRICES and model_price(n, p)]
        if other:
            value = sum(reference_cost(n, r, p) for p, n, r in other)
            print(f"Other exact rates cover {sum(component_total(r) for _, _, r in other):,} "
                  f"tokens with an estimated list value of ${value:,.2f}.")
        unresolved = sum(component_total(r) for p, n, r in missing if model_price(n, p) is None)
        print(f"{unresolved:,} tokens remain without a verified model rate.")
        return 1 if missing and args.strict else 0
    if args.candidate is None:
        parser.error("Supply a candidate ledger or use --coverage")
    previous = json.loads(args.ledger.read_text()) if args.ledger.exists() else {}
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
