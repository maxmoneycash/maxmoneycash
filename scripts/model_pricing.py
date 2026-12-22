"""Published model prices with legacy family estimates for unlisted models.

Keep these rates aligned with commit-markets/web/src/lib/modelPricing.ts,
the Mac's UsageCostEstimator.swift and the bundled Turbo Tokens scanner.

Two different numbers, deliberately kept apart:
  * cost      — what the scanner reported, which may itself be an estimate.
  * listValue — cost, plus a reference quote for the rows that reported 0.
                What the same tokens would have cost at published API rates.
"""
import re

# USD per 1,000,000 tokens: (input, output, cache read, cache write)
REFERENCE = {
    "anthropic-opus": (15.0, 75.0, 1.5, 18.75),
    "anthropic-sonnet": (3.0, 15.0, 0.3, 3.75),
    "anthropic-haiku": (0.8, 4.0, 0.08, 1.0),
    "openai-flagship": (1.25, 10.0, 0.125, 1.25),
    "openai-reasoning": (2.0, 8.0, 0.5, 2.0),
    "openai-4o": (2.5, 10.0, 1.25, 2.5),
    "moonshot-kimi": (0.6, 2.5, 0.15, 0.6),
    "zhipu-glm": (0.6, 2.2, 0.11, 0.6),
    "xai-grok-legacy": (3.0, 15.0, 0.75, 3.0),
    "xai-grok-4.20": (1.25, 2.5, 0.2, 1.25),
    "xai-grok-4.5": (2.0, 6.0, 0.3, 2.0),
    "xai-grok-build-0.1": (1.0, 2.0, 0.2, 1.0),
    "deepseek": (0.27, 1.1, 0.07, 0.27),
    "alibaba-qwen": (0.4, 1.2, 0.1, 0.4),
    "google-gemma": (0.1, 0.4, 0.025, 0.1),
    "free": (0.0, 0.0, 0.0, 0.0),
}


# Standard API rates verified 2026-12-21; short-TTL cache writes.
# https://platform.claude.com/docs/en/about-claude/pricing
# https://developers.openai.com/api/docs/pricing
# Fable 5.2, Astra 6.2/6.3 and Sol 6.2 use the standard per-token rates
# from Turbo Tokens v1.3.0's LiteLLM input, converted to USD per million.
# https://github.com/BerriAI/litellm/blob/04f1b9478b7c52c3eb44930ea54b8b4d72d74a9f/model_prices_and_context_window.json
MODEL_REFERENCE = {
    # Turbo Tokens, turbotokens-core/src/pricing.rs. Flash switches at
    # 2027-01-01 UTC. Use the usage period, never the time of a rescan.
    "gemini-3.8-flash": (0.75, 3.75, 0.075, 0.75),
    "gemini-4-argon": (4, 20, 0.2, 5),
    "gemini-4-carbon": (4, 20, 0.2, 5),
    "gemini-4-hydrogen": (1.5, 7.5, 0.075, 1.875),
    "gemini-4-neon": (3, 15, 0.15, 3.75),
    # Standard list equivalents for subscription usage. The pinned scanner
    # reports zero for Ember 1.1. No separate cache-write rate is published.
    # https://dev.meta.ai/docs/pricing-rate-limits
    "muse-ember-1.1": (0.07, 0.35, 0.002, 0.07),
    # https://docs.grok.com/build/agents-window/models/cursor-composer-2-5
    "grok-composer-2.5-fast": (3, 15, 0.5, 3),
    # https://opencode.ai/docs/console/models
    "big-pickle": (0, 0, 0, 0),
    "claude-opus-5-6-fast": (8, 40, 0.4, 10),
    "claude-opus-5-6": (4, 20, 0.2, 5),
    "claude-opus-5-5-fast": (8, 40, 0.4, 10),
    "claude-opus-5-5": (4, 20, 0.2, 5),
    "claude-opus-5-fast": (10, 50, 1, 12.5),
    "claude-opus-5": (5, 25, 0.5, 6.25),
    "claude-opus-4-8-fast": (10, 50, 1, 12.5),
    "claude-opus-4-8": (5, 25, 0.5, 6.25),
    "claude-opus-4-7": (5, 25, 0.5, 6.25),
    "claude-opus-4-6": (5, 25, 0.5, 6.25),
    "claude-opus-4-5": (5, 25, 0.5, 6.25),
    "claude-fable-5-2-fast": (16, 80, 0.4, 20),
    "claude-fable-5-2": (8, 40, 0.2, 10),
    "claude-fable-5-1": (10, 50, 0.25, 12.5),
    "claude-fable-5": (10, 50, 1, 12.5),
    "claude-sonnet-5-6": (2, 10, 0.1, 2.5),
    "claude-sonnet-5-5": (2, 10, 0.1, 2.5),
    "claude-sonnet-5": (2, 10, 0.2, 2.5),
    "claude-haiku-4-5": (1, 5, 0.1, 1.25),
    # Short-context reference; the ledger preserves quoted long-prompt costs.
    "claude-haiku-5-5": (0.1, 0.5, 0.01, 0.125),
    "gpt-6.3-astra": (8, 40, 0.4, 10),
    "gpt-6.2-astra": (8, 40, 0.4, 10),
    "gpt-6.2-sol": (2, 10, 0.1, 2.5),
    "gpt-6-astra": (10, 50, 1, 12.5),
    "gpt-6-sol": (2, 10, 0.2, 2.5),
    "gpt-6.1-sol": (2, 10, 0.1, 2.5),
    "gpt-6.1-terra": (1, 5, 0.05, 1.25),
    "gpt-6-luna": (0.1, 0.5, 0.01, 0.125),
    "gpt-5.6-sol": (4, 20, 0.4, 5),
    # No separate cache-write tariff for these models; use the input rate.
    "gpt-5.5": (5, 30, 0.5, 5),
    "gpt-5.3-codex": (1.75, 14, 0.175, 1.75),
    # No separate cache-write tariff, so writes use the input rate. The two Pro
    # models have no cached rate either. Kimi is from LiteLLM; the rest are the
    # vendors' own pages, short-context tier.
    "gpt-5.6-terra": (2, 12, 0.2, 2.5),
    "gpt-5.6-luna": (0.2, 1.2, 0.02, 0.25),
    "gpt-5.5-pro": (30, 180, 30, 30),
    "gpt-5.4": (2.5, 15, 0.25, 2.5),
    "gpt-5.4-pro": (30, 180, 30, 30),
    "gpt-5.4-mini": (0.75, 4.5, 0.075, 0.75),
    "gpt-5.4-nano": (0.2, 1.25, 0.02, 0.2),
    "gpt-5.2": (1.75, 14, 0.175, 1.75),
    "grok-4.7": (2, 6, 0.5, 2),
    "grok-4.6": (2, 6, 0.5, 2),
    "glm-5.4": (1.4, 4.4, 0.26, 1.4),
    "glm-5.3": (1.4, 4.4, 0.26, 1.4),
    "glm-5.3-flash": (0.15, 0.5, 0.03, 0.15),
    "glm-5.2": (1.4, 4.4, 0.26, 1.4),
    "glm-5.1": (1.4, 4.4, 0.26, 1.4),
    "glm-5": (1, 3.2, 0.2, 1),
    "kimi-k3.1-pro": (2, 10, 0.2, 2),
    "kimi-k3": (3, 15, 0.3, 3),
}

MODEL_PATTERN = re.compile(
    r"(?:^|[^a-z0-9])(claude-(?:opus|fable|sonnet|haiku)-\d+(?:[.-]\d+)?(?:-fast)?|gpt-\d+(?:\.\d+)?(?:-(?:astra|sol|terra|luna|codex))?)(?:-(?:\d{8}|\d{4}-\d{2}-\d{2}|thinking(?:-(?:low|medium|high|xhigh|max))?|extended-thinking|extra-low|low|medium|high|xhigh|max))?(?=$|[^a-z0-9.-])"
)


# Antigravity's generator and step metadata pair numeric IDs with labels.
# Older counters emitted model_placeholder_mN for numeric ID 1000 + N.
# Keep the original key in the ledger. Resolve only for pricing.
ANTIGRAVITY_PRICES = {
    "model_placeholder_m318": "gemini-3.8-flash",
    "model_placeholder_m402": "claude-opus-5-5",
    "model_placeholder_m417": "gemini-4-argon",
    "model_placeholder_m427": "gemini-4-carbon",
    "model_placeholder_m525": "gemini-4-hydrogen",
    "model_placeholder_m530": "gemini-4-hydrogen",
    "model_placeholder_m531": "gemini-4-hydrogen",
    "model_placeholder_m532": "gemini-4-neon",
    "model_placeholder_m533": "gemini-4-neon",
    "model_placeholder_m534": "gemini-4-neon",
    "model_placeholder_m535": "gemini-4-neon",
}


def model_price(raw, period=None):
    """Return the model-specific rate, if available."""
    if isinstance(raw, str):
        key = raw.strip().lower()
        key = ANTIGRAVITY_PRICES.get(key, key)
        if key == "gemini-3.8-flash" and period and period >= "2027-01":
            return (1.5, 7.5, 0.15, 1.5)
        if key in MODEL_REFERENCE:
            return MODEL_REFERENCE[key]
        # The id alone: "[openclaw] x-ai/grok-4.7-latest" is "grok-4.7". Effort has no price.
        exact = re.sub(r"^\[[^\]]*\]\s*", "", key).rsplit("/", 1)[-1]
        exact = re.sub(r"(?:-(?:extra-low|low|medium|high|xhigh))?(?:-(?:latest|\d{8}|\d{4}-\d{2}-\d{2}))?$", "", exact)
        if exact in MODEL_REFERENCE and "gemini" not in exact:
            return MODEL_REFERENCE[exact]
        normalized = re.sub(r"claude-(\d+(?:[.-]\d+)?)-(opus|sonnet|haiku)",
                            r"claude-\2-\1", raw.lower())
        match = MODEL_PATTERN.search(normalized)
        if match:
            name = match.group(1)
            if name.startswith("claude-"):
                name = name.replace(".", "-")
            if name in MODEL_REFERENCE:
                return MODEL_REFERENCE[name]
    return None


def reference_price(raw, period=None):
    """Prefer a published model rate; keep legacy estimates for unlisted ids."""
    family = family_of(raw)
    if family == "free":
        return REFERENCE[family]
    return model_price(raw, period) or REFERENCE.get(family)


def family_of(raw):
    """Model name → REFERENCE key, or "unknown" when we have no quote."""
    if not isinstance(raw, str):
        return "unknown"
    n = raw.strip().lower()
    if not n:
        return "unknown"

    if "free" in n or n.startswith("nvidia/") or "nemotron" in n:
        return "free"

    if (n.startswith("claude") or "opus" in n or "sonnet" in n
            or "haiku" in n or "fable" in n):
        if "opus" in n or "fable" in n:
            return "anthropic-opus"
        if "haiku" in n:
            return "anthropic-haiku"
        return "anthropic-sonnet"

    if (n.startswith("gpt") or n.startswith("o1") or n.startswith("o3")
            or n.startswith("o4") or "codex" in n):
        if re.match(r"^o[1-9]", n):
            return "openai-reasoning"
        if "4o" in n:
            return "openai-4o"
        return "openai-flagship"

    if "kimi" in n or n.startswith("moonshot"):
        return "moonshot-kimi"
    if "glm" in n or n.startswith("z-ai") or "zhipu" in n:
        return "zhipu-glm"

    # Grok Build is a CLI/source. Its events can name xAI or Composer models,
    # or no model at all, so keep source placeholders unpriced.
    if "composer-2.5" in n:
        return "unknown"
    if "grok-4.20" in n:
        return "xai-grok-4.20"
    if "grok-4.5" in n:
        return "xai-grok-4.5"
    if "grok-build-0.1" in n:
        return "xai-grok-build-0.1"
    if n in ("grok-build", "grok-build-latest", "grok model unknown"):
        return "unknown"
    if "grok" in n:
        return "xai-grok-legacy"

    if "deepseek" in n:
        return "deepseek"
    if "qwen" in n:
        return "alibaba-qwen"
    if "gemma" in n or "gemini" in n or n.startswith("google"):
        return "google-gemma"

    return "unknown"


def reference_cost(name, row, period=None):
    """List price for one model row. 0 when the family has no published quote."""
    price = reference_price(name, period)
    if not price:
        return 0.0
    return (
        (row.get("inputTokens", 0) or 0) * price[0]
        + (row.get("outputTokens", 0) or 0) * price[1]
        + (row.get("cacheReadTokens", 0) or 0) * price[2]
        + (row.get("cacheCreationTokens", 0) or 0) * price[3]
    ) / 1_000_000


def list_value(name, row, period=None):
    """Reported cost when the provider quoted one, else the reference estimate.

    Mirrors estimatedListValue() in web/src/lib/usageValue.ts: priced rows are
    left alone so a real invoice is never double-counted against a list quote.
    """
    reported = row.get("cost", 0) or 0
    if reported > 0:
        return float(reported)
    return reference_cost(name, row, period)
