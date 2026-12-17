"""Name every agent whose all-time total fell between two ledgers.

collect_tokens.sh refuses to publish such a ledger. A scan that times out
falls back to empty JSON, which can erase one agent while the overall total
still grows: on 2026-10-20 agent-codex and codex-true timed out under load
and data/tokens.json published Codex at 22.69B instead of 39.85B.

Usage: agent_drops.py OLD_LEDGER NEW_LEDGER
Print agent drops for the collector's one-time Codex correction check.
Exit unsuccessfully if a separate cloud or frozen source lost history.
"""
import json
import math
import sys

# Rounding and pricing noise only; a lost source moves far more than this.
TOLERANCE = 0.005


def cloud_counts(ledger):
    """Separate direct usage from Hermes without adding a mirrored session twice."""
    rows = ledger.get("sources") or []
    sources = {row["label"]: row for row in rows}
    if len(rows) != len(sources):
        raise ValueError("Duplicate source labels")

    def count(label):
        value = (sources.get(label, {}).get("totals") or {}).get("totalTokens", 0)
        if type(value) is not int or value < 0:
            raise ValueError(f"Invalid token count for {label}")
        return value

    cloud = sources.get("cloud", {})
    direct = count("cloud")
    cached = count("cloud-hermes")
    mirrored = cloud.get("mirroredHermesTokens", 0)
    if type(mirrored) is not int or not 0 <= mirrored <= direct:
        raise ValueError("Invalid mirrored Hermes token count")
    counts = {"cloud + Hermes": direct + cached,
              "cloud-baseline": count("cloud-baseline"),
              "local-purge-baseline": count("local-purge-baseline")}
    # Older online ledgers do not say how much of the direct scan was
    # mirrored. Only the combined cloud volume is comparable in that case.
    if not direct or "mirroredHermesTokens" in cloud:
        counts["direct cloud"] = direct - mirrored
        counts["Hermes"] = cached + mirrored
    return counts, mirrored, cloud.get("mirroredAgent")


def source_drops(old, new):
    before, old_mirror, _ = cloud_counts(old)
    after, new_mirror, _ = cloud_counts(new)
    if "direct cloud" in before and "direct cloud" not in after:
        return ["missing cloud overlap count"]
    lost = [f"{name} {total}->{after[name]}" for name, total in before.items()
            if after[name] < total]
    if lost:
        return lost
    if (new_mirror < old_mirror and
            after.get("direct cloud", 0) > before.get("direct cloud", 0)):
        return ["ambiguous transfer of mirrored Hermes usage to direct cloud"]
    return []


def agent_totals(ledger):
    agents = (ledger or {}).get("agents") or {}
    totals = {name: ((agent or {}).get("totals") or {}).get("totalTokens") or 0
              for name, agent in agents.items()}
    # Only compare the complete Hermes count. A proven mirror is already
    # included in cloud usage and must never be added to the headline.
    _, mirrored, host = cloud_counts(ledger or {})
    if mirrored:
        totals["hermes"] = totals.get("hermes", 0) + mirrored
        if host:
            if host == "hermes" or totals.get(host, 0) < mirrored:
                raise ValueError("Inconsistent mirrored agent total")
            totals[host] -= mirrored
    return totals


def receipt_drops(old, new):
    """Recorded fees can disappear without moving the token counters."""
    def charges(ledger):
        agents = (ledger or {}).get("agents") or {}
        return {
            (name, row["month"]): row["totalCost"]
            for name in ("openrouter", "grokbot")
            for row in agents.get(name, {}).get("monthly", [])
            if row.get("totalCost", 0) > 0
        }

    previous, current = charges(old), charges(new)
    lost = []
    for (name, month), amount in previous.items():
        value = current.get((name, month), 0)
        if value < amount and not math.isclose(value, amount, rel_tol=1e-12, abs_tol=1e-12):
            lost.append(f"{name} {month} recorded cost {amount:.12g}->{value:.12g}")
    return lost


def drops(old, new, tolerance=TOLERANCE):
    before, after = agent_totals(old), agent_totals(new)
    return [f"{name} {before[name]}->{after.get(name, 0)}"
            for name in sorted(before)
            if before[name] > 0 and after.get(name, 0) < before[name] * (1 - tolerance)] + receipt_drops(old, new)


def main(argv):
    try:
        with open(argv[1]) as handle:
            old = json.load(handle)
    except (OSError, ValueError):
        old = {}
    with open(argv[2]) as handle:
        new = json.load(handle)
    lost = source_drops(old, new)
    if lost:
        print("Source total dropped: " + "; ".join(lost), file=sys.stderr)
        sys.exit(1)
    print("; ".join(drops(old, new)))


if __name__ == "__main__":
    main(sys.argv)
