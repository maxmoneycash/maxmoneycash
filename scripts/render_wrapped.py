"""Year-in-tokens wrapped card: 1200x630 editorial share card for X."""
import datetime
import re
from collections import defaultdict

from model_names import family_of, normalize
from common import (
    AGENT_COLORS,
    AGENT_LABELS,
    THEME,
    compact,
    esc,
    money,
    share_label,
    shown_value,
    write_svg,
)

MONO = "ui-monospace,'JetBrains Mono','SF Mono',Menlo,Consolas,monospace"
CURSOR_COLOR = "#e3e9f0"

W, H = 1200, 630


def vendor(model):
    family = family_of(model)
    if family != "other":
        return family
    name = re.sub(r"^cursor-", "", normalize(model).lower().split("/")[-1])
    if re.fullmatch(r"o\d+(?:-.*)?", name):
        return "gpt"
    return re.split(r"[-.\d]", name)[0] or "other"


def vendor_line(tokens):
    """The model makers behind most of the tokens, e.g. 'claude · gpt · grok · gemini +'."""
    volume = defaultdict(int)
    for m in tokens["monthly"]:
        for b in m["modelBreakdowns"]:
            volume[vendor(b["modelName"])] += (
                b["inputTokens"] + b["outputTokens"]
                + b.get("cacheCreationTokens", 0) + b.get("cacheReadTokens", 0)
            )
    ranked = [v for v, n in sorted(volume.items(), key=lambda kv: (-kv[1], kv[0])) if n and v != "other"]
    return " · ".join(ranked[:4]) + (" +" if len(ranked) > 4 else "")


def render(gh, tokens):
    t = THEME
    totals = tokens["totals"]
    spend, adjusted = shown_value(totals)
    agents = tokens["agents"]
    first = datetime.datetime.strptime(tokens["monthly"][0]["period"], "%Y-%m")
    last = datetime.datetime.strptime(tokens["monthly"][-1]["period"], "%Y-%m")
    as_of = tokens["generated_at"][:16].replace("T", " ")

    total_str = f"{totals['totalTokens']:,}"
    novels = totals["outputTokens"] * 0.75 / 90_000
    cache_pct = 100 * totals["cacheReadTokens"] / totals["totalTokens"]
    n_models = len({
        b["modelName"] for m in tokens["monthly"] for b in m["modelBreakdowns"]
    })

    parts = []

    # masthead
    period = f"{first:%b %Y} — {last:%b %Y}".upper()
    parts.append(
        f'<text x="70" y="84" font-size="15" letter-spacing="6" fill="{t["muted"]}">MAXMONEYCASH · ANNUAL COMPUTE REPORT</text>'
        f'<text x="70" y="146" font-size="44" font-weight="700" fill="{t["fg"]}">YEAR IN <tspan fill="{t["phosphor"]}">TOKENS</tspan></text>'
        f'<text x="{W - 70}" y="84" text-anchor="end" font-size="13" fill="{t["amber"]}">{period}</text>'
    )

    # hero number
    size = min(96, int((W - 140) / (len(total_str) * 0.62)))
    parts.append(
        f'<text x="{W / 2}" y="276" text-anchor="middle" font-size="{size}" '
        f'font-weight="700" fill="{t["phosphor"]}">{total_str}</text>'
        f'<text x="{W / 2}" y="316" text-anchor="middle" font-size="15" letter-spacing="4" '
        f'fill="{t["muted"]}">ALL-TIME TOKENS · {esc(money(spend))} {"ADJUSTED" if adjusted else "ESTIMATED"} VALUE</text>'
    )

    # agent split stacked bar
    bar_x, bar_y, bar_w, bar_h = 70, 366, W - 140, 30
    order = sorted(
        agents.items(), key=lambda kv: -(kv[1]["totals"].get("totalTokens") or 0)
    )
    x = bar_x
    # The bar shows the agent scan, whose coverage differs from the Mac total.
    grand = sum(a["totals"].get("totalTokens") or 0 for _, a in order) or 1
    for name, a in order:
        v = a["totals"].get("totalTokens") or 0
        if not v:
            continue
        w = bar_w * v / grand
        color = AGENT_COLORS.get(name, CURSOR_COLOR)
        parts.append(
            f'<rect x="{x:.1f}" y="{bar_y}" width="{max(w - 2, 1):.1f}" height="{bar_h}" rx="4" fill="{color}"/>'
        )
        bar_label = f"{AGENT_LABELS[name]} {compact(v)}"
        if w > max(88, 16 + 7 * len(bar_label)):
            parts.append(
                f'<text x="{x + 8:.1f}" y="{bar_y + 20}" font-size="11" font-weight="700" '
                f'fill="#070b10">{bar_label}</text>'
            )
        x += w
    legend_x, legend_y = bar_x, bar_y + 56
    for name, a in order:
        v = a["totals"].get("totalTokens") or 0
        if not v:
            continue
        color = AGENT_COLORS.get(name, CURSOR_COLOR)
        label = f"{AGENT_LABELS[name]} {share_label(v, grand)}"
        width = 16 + len(label) * 7
        if legend_x + width > bar_x + bar_w:
            legend_x = bar_x
            legend_y += 20
        parts.append(
            f'<circle cx="{legend_x + 5}" cy="{legend_y - 4}" r="5" fill="{color}"/>'
            f'<text x="{legend_x + 16}" y="{legend_y}" font-size="11" fill="{t["fg"]}">{esc(label)}</text>'
        )
        legend_x += width + 26

    # stat columns
    stats = [
        ("OUTPUT WRITTEN", compact(totals["outputTokens"]), f"≈ {novels:,.0f} novels"),
        ("CACHE HIT RATE", f"{cache_pct:.1f}%", "context re-reads"),
        ("MODELS USED", str(n_models), vendor_line(tokens)),
        ("AVG / MONTH", money(spend / max(len(tokens["monthly"]), 1)), f"over {len(tokens['monthly'])} months"),
    ]
    col_w = (W - 140) / 4
    for i, (label, value, sub) in enumerate(stats):
        cx = 70 + i * col_w + col_w / 2
        parts.append(
            f'<text x="{cx}" y="{510}" text-anchor="middle" font-size="34" font-weight="700" '
            f'fill="{t["amber"] if i % 2 else t["phosphor"]}">{esc(value)}</text>'
            f'<text x="{cx}" y="{533}" text-anchor="middle" font-size="10" letter-spacing="2" '
            f'fill="{t["muted"]}">{esc(label)}</text>'
            f'<text x="{cx}" y="{550}" text-anchor="middle" font-size="10" fill="{t["fg"]}" '
            f'opacity="0.75">{esc(sub)}</text>'
        )
        if i:
            parts.append(
                f'<line x1="{70 + i * col_w}" y1="478" x2="{70 + i * col_w}" y2="552" stroke="{t["border"]}"/>'
            )

    parts.append(
        f'<line x1="70" y1="582" x2="{W - 70}" y2="582" stroke="{t["border"]}"/>'
        f'<text x="70" y="606" font-size="11" fill="{t["muted"]}">github.com/maxmoneycash</text>'
        f'<text x="{W - 70}" y="606" text-anchor="end" font-size="11" fill="{t["muted"]}">'
        f'chart shows named agents only · commits.sh totals as of {esc(as_of)} UTC</text>'
    )

    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" width="{W}" font-family="{MONO}">
<defs>
  <linearGradient id="wbg" x1="0" y1="0" x2="0" y2="1">
    <stop offset="0" stop-color="#0a0f17"/><stop offset="1" stop-color="#070b10"/>
  </linearGradient>
  <pattern id="wdots" width="26" height="26" patternUnits="userSpaceOnUse">
    <circle cx="2" cy="2" r="1" fill="#16202c"/>
  </pattern>
</defs>
<rect width="{W}" height="{H}" fill="url(#wbg)"/>
<rect width="{W}" height="{H}" fill="url(#wdots)"/>
<rect x="14" y="14" width="{W - 28}" height="{H - 28}" fill="none" stroke="{t['border']}" stroke-width="1.5"/>
{"".join(parts)}
</svg>"""
    write_svg("wrapped.svg", svg)
