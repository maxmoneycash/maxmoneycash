#!/usr/bin/env bash
# Run in the disposable Actions checkout after rendering.
set -euo pipefail
if [[ "${GITHUB_REF:-}" != refs/heads/main || "$(git rev-parse HEAD)" != "${GITHUB_SHA:-}" ]]; then
  echo 'Expected the original main checkout' >&2
  exit 1
fi
git diff --cached --quiet

for card in assets/{neofetch.svg,tokens-row.svg,tokens-stack.svg,wrapped.svg,wrapped.png}; do
  if [[ ! -f "$card" || ! -s "$card" || -L "$card" ]]; then
    echo "Missing or invalid rendered card: $card" >&2
    exit 1
  fi
done

# Publish both commits with one fast-forward. The README must reference an
# ancestor that remains reachable after the push, even on a shallow checkout.
git add -- assets/
if ! git diff --cached --quiet; then
  git commit -m "chore: render README cards"
fi
export README_ASSET_COMMIT
README_ASSET_COMMIT=$(git rev-parse HEAD)
python3 scripts/cachebust_readme.py
git add -- README.md
if ! git diff --cached --quiet; then
  git commit -m "chore: link README to rendered cards"
fi
if [[ "$(git rev-parse HEAD)" == "$GITHUB_SHA" ]]; then
  echo 'No changes'
  exit 0
fi

for attempt in 1 2 3 4 5; do
  if git push origin HEAD:refs/heads/main; then
    exit 0
  fi
  # A rebase would change the asset ID after stamping the links. A new
  # collector push already queues a fresh render with the newer data.
  if git fetch origin main && [[ "$(git rev-parse FETCH_HEAD)" != "$GITHUB_SHA" ]]; then
    if git merge-base --is-ancestor HEAD FETCH_HEAD; then
      exit 0
    fi
    if ! git diff --quiet "$GITHUB_SHA" FETCH_HEAD -- data/ scripts/; then
      echo 'New data or scripts arrived. Leaving publication to the newer run.'
      exit 0
    fi
    echo 'Main changed during rendering. Preserving the newer edits.' >&2
    exit 1
  fi
  if [[ "$attempt" != 5 ]]; then sleep 5; fi
done
echo 'Could not publish README cards after five attempts' >&2
exit 1
