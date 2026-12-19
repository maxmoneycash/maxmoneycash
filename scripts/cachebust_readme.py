"""Stamp a changing version query on every generated README image URL.

GitHub proxies README images through its camo cache (camo.githubusercontent.com),
keyed by the source URL. When an asset's bytes change but its URL does not, camo
keeps serving the stale copy — so generated assets and live commits.sh badges can
look frozen even though their source updated. A token that changes each hourly
render gives camo a new URL and forces a re-fetch.

Run after rendering the assets. The Action supplies their immutable commit
and a run ID. Local runs default to data/tokens.json's generated_at.
"""
from __future__ import annotations

import json
import os
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parent.parent
README = ROOT / "README.md"

ASSET_PATTERN = re.compile(
    r"(assets/[^)?\"'\s]+\.(?:svg|png|jpg))(?:\?v=[^)?\"'\s]+)?"
)
LIVE_BADGE_PATTERN = re.compile(r"https://commits\.sh/api/badge\?[^\"'\s<>]+")


def pin_token_cards(text: str, repository: str, commit: str) -> str:
    """Point the token cards at one render, even while raw main is cached."""
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repository) or not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError("Expected an owner/repository and a full asset commit ID")
    root = f"https://raw.githubusercontent.com/{repository}/"
    pattern = re.compile(
        r"""(\b(?:src|srcset|href)=["'])"""
        rf"(?:\./|{re.escape(root)}(?:main|[0-9a-f]{{40}})/)"
        r"""(assets/(?:neofetch\.svg|tokens-(?:row|stack)\.svg|wrapped\.(?:png|svg)))(?=\?v=|["'])"""
    )
    return pattern.sub(lambda m: f"{m[1]}{root}{commit}/{m[2]}", text)


def stamp_image_versions(text: str, version: str) -> tuple[str, int]:
    """Return README text with one current version on local and live images."""
    stamped, asset_count = ASSET_PATTERN.subn(rf"\1?v={version}", text)

    def stamp_live_badge(match: re.Match[str]) -> str:
        url = re.sub(r"(?:&|&amp;)v=[^&\"'\s<>]+", "", match.group(0))
        separator = "&amp;" if "&amp;" in url else "&"
        return f"{url}{separator}v={version}"

    stamped, badge_count = LIVE_BADGE_PATTERN.subn(stamp_live_badge, stamped)
    return stamped, asset_count + badge_count


def main() -> None:
    version = os.environ.get("README_CACHE_VER", "").strip()
    if not version:
        with open(ROOT / "data" / "tokens.json", encoding="utf-8") as handle:
            meta = json.load(handle)
        version = re.sub(r"[^0-9]", "", meta.get("generated_at", "")) or "1"

    text = README.read_text()
    new_text, count = stamp_image_versions(text, version)
    if "README_ASSET_COMMIT" in os.environ:
        new_text = pin_token_cards(
            new_text, os.environ["GITHUB_REPOSITORY"], os.environ["README_ASSET_COMMIT"]
        )

    if new_text != text:
        README.write_text(new_text)
    print(f"cachebust: stamped version {version} on {count} image refs")


if __name__ == "__main__":
    main()
