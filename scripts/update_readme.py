"""Orchestrates all card renderers. Run from repo root or scripts/."""
import datetime
import json
import math
import pathlib
import re
import sys
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import render_heatmaps
import render_holdings
import render_market
import render_neofetch
import render_wrapped
import render_receipt
import render_tokens
from common import LOGIN, gh_api, load_tokens


def commits_snapshot(scan, report):
    """Use the same accepted counters as the Mac, only for display.

    The scanner owns the agent and period breakdowns. Never write the public
    projection back into its ledger, which is also an input to Mac uploads.
    """
    if report.get("handle") != LOGIN or report.get("connected") is not True:
        raise ValueError("No public Commits report for this profile")
    updated = datetime.datetime.fromisoformat(report["updated"].replace("Z", "+00:00"))
    if updated.tzinfo is None:
        raise ValueError("Missing Commits report timezone")
    raw = report["tokens"]
    totals = {
        "totalTokens": raw["total"],
        "inputTokens": raw["input_total"],
        "outputTokens": raw["output_total"],
        "cacheReadTokens": raw["cache_read_total"],
        "cacheCreationTokens": raw["cache_write_total"],
    }
    if any(type(v) is not int or v < 0 for v in totals.values()) or not totals["totalTokens"]:
        raise ValueError("Invalid Commits counters")
    if any(v > totals["totalTokens"] for v in totals.values()):
        raise ValueError("Commits bucket exceeds the all-time total")
    # Mac publicCost uses list value. shown_value applies the owner's personal
    # baseline exactly once, after this step.
    value = raw["list_value_usd_total"]
    if type(value) not in (float, int) or not math.isfinite(value) or value < 0:
        raise ValueError("Invalid Commits list value")
    totals["listValueUsd"] = value
    return {
        **scan,
        "scan": scan,
        "generated_at": updated.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "totals": totals,
    }


def fetch_snapshot(scan):
    # No GitHub credentials on this public request. A failed read must leave
    # the last published cards intact instead of reverting to scanner totals.
    with urllib.request.urlopen(f"https://commits.sh/api/usage?handle={LOGIN}", timeout=15) as response:
        return commits_snapshot(scan, json.load(response))


def fetch_github():
    user = gh_api(f"/users/{LOGIN}")
    stars, langs, page = 0, {}, 1
    while True:
        repos = gh_api(f"/users/{LOGIN}/repos?per_page=100&page={page}")
        stars += sum(r["stargazers_count"] for r in repos)
        for r in repos:
            if r["language"] and not r["fork"]:
                langs[r["language"]] = langs.get(r["language"], 0) + 1
        if len(repos) < 100:
            break
        page += 1
    return {"user": user, "stars": stars, "langs": langs}


MONO = "ui-monospace,'JetBrains Mono','SF Mono',Menlo,Consolas,monospace"


def _inner(svg_text):
    m = re.match(
        r'<svg[^>]*viewBox="0 0 (\d+) (\d+)"[^>]*>(.*)</svg>\s*$', svg_text, re.S
    )
    return int(m.group(1)), int(m.group(2)), m.group(3)


def build_token_combos():
    """Combine receipt + token-ops into one row SVG (desktop, width 100%)
    and one stacked SVG (mobile, via a <picture> media query)."""
    from common import ASSETS, write_svg

    rw, rh, rb = _inner((ASSETS / "receipt.svg").read_text())
    ow, oh, ob = _inner((ASSETS / "token-ops.svg").read_text())
    gap = 28
    row = (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {rw + ow + gap} {max(rh, oh)}" '
        f'width="{rw + ow + gap}" font-family="{MONO}">'
        f"<g>{rb}</g>"
        f'<g transform="translate({rw + gap},0)">{ob}</g></svg>'
    )
    write_svg("tokens-row.svg", row)
    stack = (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {max(rw, ow)} {rh + oh + gap}" '
        f'width="{max(rw, ow)}" font-family="{MONO}">'
        f"<g>{rb}</g>"
        f'<g transform="translate(0,{rh + gap})">{ob}</g></svg>'
    )
    write_svg("tokens-stack.svg", stack)


def render_compute(gh, tokens):
    render_neofetch.render(gh, tokens)
    receipt_h = render_receipt.natural_height(gh, tokens)
    ops_h = render_tokens.render(gh, tokens, target_h=receipt_h)
    render_receipt.render(gh, tokens, target_h=ops_h)
    build_token_combos()
    render_wrapped.render(gh, tokens)


def main():
    gh = fetch_github()
    scan = load_tokens()
    render_heatmaps.render(gh, scan)
    render_market.render(gh, scan)
    if "<!-- HOLDINGS:START -->" in render_holdings.README.read_text():
        render_holdings.render(gh, scan)
    render_compute(gh, fetch_snapshot(scan))
    print("all cards rendered")


if __name__ == "__main__":
    main()
