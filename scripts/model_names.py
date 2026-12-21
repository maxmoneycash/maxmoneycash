"""Model names for the README cards: canonical names, vendor families and
display labels.

This is a line-for-line port of commits.sh's README card port
(web/src/lib/badges/readme/ledger.ts: normalizeModel, familyOf,
formatModelLabel, and resolveAntigravityPlaceholder from modelPricing.ts).
The cards commits.sh gives other people must stay byte-identical to the ones
these scripts draw, so change both sides together.
"""
import re

# Antigravity logs some requests under numbered placeholders.
ANTIGRAVITY_PLACEHOLDER_MODELS = {
    "m318": "gemini-3.8-flash",
    "m402": "claude-opus-5-5",
    "m417": "gemini-4-argon",
    "m535": "gemini-4-neon",
    "m26": "claude-opus-4-6",
    "m35": "claude-sonnet-4-6",
    "m36": "gemini-3.1-pro",
    "m37": "gemini-3.1-pro",
    "m16": "gemini-3.1-pro",
    "m18": "gemini-3-flash-preview",
    "m84": "gemini-3-flash-preview",
    "m47": "gemini-3-flash-preview",
    "m132": "gemini-3.5-flash",
    "m133": "gemini-3.5-flash",
    "m20": "gemini-3.5-flash",
    "m187": "gemini-3.5-flash",
}

_PLACEHOLDER_RE = re.compile(r"(?:^|[^a-z0-9])model[_-]placeholder[_-](m\d+)(?=$|[^a-z0-9])")
_GOOGLE_PREFIX_RE = re.compile(
    r"^(?:openrouter/google/|vertex_ai/|vertex/|models/|google/|gemini/|antigravity-)+"
    r"(?=(?:gemini|gemma|nano-banana|genie-4|deep-research|lyria|learnlm|argon|carbon|neon|hydrogen|orchestrator))",
    re.I,
)
_GOOGLE_SUFFIX_RE = re.compile(
    r"-(?:preview-\d{2}-\d{4}|preview-\d{2}-\d{2}|exp-\d{2}-\d{2}|extended-thinking|extra-low|customtools"
    r"|permissive|thinking|preview|trial|exp|xhigh|medium|high|low|max|\d{4}-\d{2}-\d{2}|\d{3})$",
    re.I,
)
_GOOGLE_CODENAME_RE = re.compile(r"(?:^|[^a-z0-9])(argon|carbon|neon|hydrogen|orchestrator)(?=$|[^a-z0-9])")
_GOOGLE_CODENAME_ALIASES = {
    "argon": "gemini-4-argon",
    "carbon": "gemini-4-carbon",
    "neon": "gemini-4-neon",
    "hydrogen": "gemini-4-hydrogen",
    "orchestrator": "gemini-pro-orchestrator",
    "orchestrator-argon": "gemini-pro-orchestrator-argon",
    "orchestrator-carbon": "gemini-pro-orchestrator-carbon",
    "orchestrator-neon": "gemini-pro-orchestrator-neon",
}
_GOOGLE_WORD_CASE = {
    "gemini": "Gemini",
    "gemma": "Gemma",
    "genie": "Genie",
    "pro": "Pro",
    "flash": "Flash",
    "lite": "Lite",
    "live": "Live",
    "argon": "Argon",
    "carbon": "Carbon",
    "neon": "Neon",
    "hydrogen": "Hydrogen",
    "orchestrator": "Orchestrator",
    "cyber": "Cyber",
    "image": "Image",
    "omni": "Omni",
    "robotics": "Robotics",
    "er": "ER",
    "deep": "Deep",
    "research": "Research",
    "max": "Max",
    "nano": "Nano",
    "banana": "Banana",
    "lyria": "Lyria",
    "learnlm": "LearnLM",
    "it": "IT",
    "free": "Free",
}


def resolve_antigravity_placeholder(raw):
    match = _PLACEHOLDER_RE.search(raw.strip().lower())
    if not match:
        return None
    return ANTIGRAVITY_PLACEHOLDER_MODELS.get(match.group(1))


def strip_date_suffix(model):
    return re.sub(r"-\d{8}$", "", model)


def _is_google_model_name(lower):
    return (
        "gemini" in lower
        or "gemma" in lower
        or "nano-banana" in lower
        or "genie-4" in lower
        or "deep-research" in lower
        or "lyria" in lower
        or "learnlm" in lower
        or lower.startswith("google/")
        or lower.startswith("google-")
        or lower.startswith("openrouter/google/")
        or bool(_GOOGLE_CODENAME_RE.search(lower))
    )


def family_of(model):
    m = (resolve_antigravity_placeholder(model) or model).lower()
    if "claude" in m or "haiku" in m or "opus" in m or "sonnet" in m or "fable" in m:
        return "claude"
    if "gpt" in m or "codex" in m:
        return "gpt"
    if _is_google_model_name(m):
        return "gemini"
    # k3 is Moonshot's Kimi Code model id. commits.sh does not map it yet.
    if "kimi" in m or m == "k3" or m.startswith("k3-"):
        return "kimi"
    if "glm" in m:
        return "glm"
    return "other"


def normalize(model):
    """Collapse vendor date suffixes, dash/dot variants and Google aliases."""
    placeholder = resolve_antigravity_placeholder(model)
    cleaned = strip_date_suffix((placeholder or model).strip())
    cleaned = re.sub(r"^\[[^\]]+\]\s*", "", cleaned)
    cleaned = _GOOGLE_PREFIX_RE.sub("", cleaned)
    cleaned = re.sub(r"^gpt-(\d)-(\d)-", r"gpt-\1.\2-", cleaned)
    lower = cleaned.lower()
    if not _is_google_model_name(lower) or family_of(lower) != "gemini":
        return cleaned

    google = lower
    free_suffix = google.endswith(":free")
    if free_suffix:
        google = google[: -len(":free")]
    google = re.sub(r"^gemini-(\d)-(\d)(?=-|$)", r"gemini-\1.\2", google)
    google = re.sub(r"^(gemini-(?:omni|robotics-er|nano-banana))-(\d)-(\d)(?=-|$)", r"\1-\2.\3", google)
    for _ in range(4):
        if google == "deep-research-max":
            break
        nxt = _GOOGLE_SUFFIX_RE.sub("", google, count=1)
        if nxt == google:
            break
        google = nxt
    google = _GOOGLE_CODENAME_ALIASES.get(google, google)
    return f"{google}:free" if free_suffix else google


def _format_google_token(token):
    lower = token.lower()
    if lower in _GOOGLE_WORD_CASE:
        return _GOOGLE_WORD_CASE[lower]
    if re.fullmatch(r"\d+(?:\.\d+)*", lower):
        return lower
    if re.fullmatch(r"[ea]?\d+(?:\.\d+)?[bm]", lower):
        return lower.upper()
    return f"{lower[0].upper()}{lower[1:]}" if lower else ""


def _clamp_label(text, max_chars):
    if len(text) <= max_chars:
        return text
    trimmed = re.sub(r"[\s\-·.]+$", "", text[: max(1, max_chars - 1)])
    return f"{trimmed}…"


def format_model_label(model, max_chars=None):
    """Readable label for Google models; every other slug keeps its raw form
    (truncated to max_chars, as the cards always did)."""
    if family_of(model) != "gemini":
        return model[:max_chars] if max_chars is not None else model
    canonical = normalize(model)
    free_suffix = canonical.endswith(":free")
    base = canonical[: -len(":free")] if free_suffix else canonical
    base = base.split("/")[-1]
    base = re.sub(r"^gemini-nano-banana(?=-|$)", "nano-banana", base)
    base = re.sub(r"-latest$", "", base)

    if base == "gemini-pro-orchestrator":
        label = "Gemini Pro Orch" if max_chars is not None and max_chars < 23 else "Gemini Pro Orchestrator"
    elif base.startswith("gemini-pro-orchestrator-"):
        tier = " ".join(
            t for t in (_format_google_token(p) for p in base[len("gemini-pro-orchestrator-"):].split("-")) if t
        )
        label = f"Gemini Pro Orch {tier}" if tier else "Gemini Pro Orch"
    else:
        parts = [p for p in base.split("-") if p]
        if parts and parts[0] == "gemma" and len(parts) > 2 and parts[-1] in ("it", "pt"):
            parts = parts[:-1]
        words = []
        i = 0
        while i < len(parts):
            if parts[i] == "flash" and i + 1 < len(parts) and parts[i + 1] == "lite":
                words.append("Flash-Lite")
                i += 2
                continue
            words.append(_format_google_token(parts[i]))
            i += 1
        label = " ".join(w for w in words if w)

    if free_suffix:
        label = f"{label} Free"
    return _clamp_label(label, max_chars) if max_chars is not None else label


def claude_generation_label(model):
    """'claude-opus-5-5' -> 'OPUS 5.5', 'claude-fable-5' -> 'FABLE 5'."""
    name = re.sub(r"^claude-", "", strip_date_suffix(model))
    # Older ids put the version first: claude-4.5-sonnet-thinking.
    name = re.sub(r"^(\d+)(?:\.(\d+))?-([a-z]+)", lambda v: f"{v[3]}-{v[1]}" + (f"-{v[2]}" if v[2] else ""), name)
    m = re.fullmatch(r"([a-z]+)-(\d+)(?:-(\d+))?(-.+)?", name)
    if not m:
        return name.upper()
    tier, major, minor, rest = m.groups()
    version = f"{major}.{minor}" if minor else major
    tail = (rest or "").replace("-", " ").upper()
    return f"{tier.upper()} {version}{tail}"
