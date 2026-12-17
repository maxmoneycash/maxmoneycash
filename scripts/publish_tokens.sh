#!/usr/bin/env bash
# Publish collected artifacts without disturbing other Git operations.
set -euo pipefail
REPO_DIR="${1:?repository path required}"
shift
lock_held=false
check_only=false
retry_queued=false
for argument in "$@"; do
  case "$argument" in
    --lock-held) lock_held=true ;;
    --retry-queued) retry_queued=true ;;
    --check-git-idle) check_only=true ;;
    *) echo "unknown publication option: $argument" >&2; exit 2 ;;
  esac
done
cd "$REPO_DIR"
if [ "$lock_held" = false ]; then
  exec 9>"$(git rev-parse --git-path tokenstats.flock)"
  if ! lockf -s -t 0 9; then
    echo "collector is active; not publishing"
    exit 0
  fi
fi
log() { echo "[$(date -u +%H:%M:%S)] $*"; }

ensure_git_idle() {
  local state path unmerged
  for state in index.lock rebase-merge rebase-apply MERGE_HEAD SQUASH_MSG CHERRY_PICK_HEAD REVERT_HEAD; do
    path="$(git rev-parse --git-path "$state")"
    if [ -e "$path" ]; then
      log "ERROR: Git state $state exists; leaving it untouched and deferring publication"
      return 1
    fi
  done
  if ! unmerged="$(git ls-files --unmerged)"; then
    log "ERROR: could not inspect unresolved index entries; preserving Git state"
    return 1
  fi
  if [ -n "$unmerged" ]; then
    log "ERROR: unresolved index entries exist; leaving them untouched and deferring publication"
    return 1
  fi
}
ensure_git_idle
if [ "$check_only" = true ]; then exit 0; fi

commit_snapshot() {
  # A collector commit must never include, unstage or stash somebody's staged
  # source edits. Keep collected data on disk and retry after their Git work.
  if git diff --cached --quiet -- . \
    ':(exclude)data/tokens.json' ':(exclude)data/cursor-cache.json' \
    ':(exclude)data/grok-cache.json' ':(exclude)data/hermes-cache.json'; then
    :
  else
    staged_status=$?
    if [ "$staged_status" -ne 1 ]; then
      log "ERROR: could not inspect staged changes; leaving Git state untouched"
      exit "$staged_status"
    fi
    log "unrelated staged changes exist; leaving the index untouched and deferring publication"
    exit 0
  fi
  git add data/tokens.json data/cursor-cache.json data/grok-cache.json data/hermes-cache.json
  if git diff --cached --quiet -- data/tokens.json data/cursor-cache.json data/grok-cache.json data/hermes-cache.json; then
    log "tokens.json unchanged; checking for unpublished commits"
  else
    git commit -q --only -m "chore: token stats $(date -u +%Y-%m-%dT%H:%MZ)" -- data/tokens.json data/cursor-cache.json data/grok-cache.json data/hermes-cache.json
  fi

  # Real-time cadence with noise guard: push immediately on meaningful token
  # burn, but batch tiny changes. Compare with the last published ledger, never
  # the preceding local commit: small scans accumulate and become due once the
  # published ledger reaches the age limit. Failed pushes stay eligible.
  THRESHOLD=${TOKENSTATS_PUSH_THRESHOLD:-25000000}
  MAX_AGE_SEC=${TOKENSTATS_MAX_AGE_SEC:-3600}
  if PUBLICATION=$(python3 "$REPO_DIR/scripts/publication_checkpoint.py" \
    --repo "$REPO_DIR" --threshold "$THRESHOLD" --max-age "$MAX_AGE_SEC"); then
    log "$PUBLICATION"
  else
    publication_status=$?
    log "$PUBLICATION"
    if [ "$publication_status" -eq 3 ]; then
      exit 0
    fi
    exit "$publication_status"
  fi
}

# The pending ref identifies a publication that already qualified but could
# not reach GitHub. A normal deferred scan requires no pre-scan network call.
pending_ref=refs/tokenstats/pending-push
if [ "${TOKENSTATS_OFFLINE:-0}" = 1 ] || [ "${TOKENSTATS_NO_GIT:-0}" = 1 ] || [ -n "${TOKENSTATS_AUDIT_DIR:-}" ]; then
  exit 0
fi
[ "$(git symbolic-ref -q HEAD)" = refs/heads/main ] || exit 0
if [ "$retry_queued" = true ]; then
  expected=$(git rev-parse --verify --quiet "$pending_ref") || exit 0
  [ "$(git rev-parse HEAD)" = "$expected" ] || exit 0
  git diff --quiet HEAD -- && git diff --cached --quiet || exit 0
else
  commit_snapshot
  expected=$(git rev-parse HEAD)
fi

# Never push a user's local commit, including on a successful collection
# following an unsuccessful retry. Verify every commit, not just the net diff.
check_history() {
  local commits commit
  commits=$(git rev-list "$upstream..$expected")
  for commit in $commits; do
    [ "$(git rev-list --parents -1 "$commit" | awk '{print NF}')" = 2 ] || exit 0
    [[ "$(git log -1 --format=%s "$commit")" =~ ^chore:\ token\ stats\ [0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}Z$ ]] || exit 0
    git diff --quiet "$commit^" "$commit" -- . ':(exclude)data/tokens.json' \
      ':(exclude)data/cursor-cache.json' ':(exclude)data/grok-cache.json' \
      ':(exclude)data/hermes-cache.json' || exit 0
  done
}

check_checkout() {
  ensure_git_idle
  [ "$(git symbolic-ref -q HEAD)" = refs/heads/main ] || exit 0
  [ "$(git rev-parse HEAD)" = "$expected" ] || exit 0
  git diff --cached --quiet || exit 0
}

# Git normally permits an ignored file to be overwritten during checkout.
# Include ignored paths when checking newly added files and parent directories.
check_additions() {
  git diff --name-only --no-renames --diff-filter=A -z "$base" "$upstream" |
    python3 -c '
import os, sys
from pathlib import Path
for raw in sys.stdin.buffer.read().split(b"\0"):
    if raw:
        path = Path(os.fsdecode(raw))
        if os.path.lexists(path) or any(p.is_symlink() or (p.exists() and not p.is_dir())
                                      for p in path.parents):
            sys.exit(1)
'
}

# Use one bounded attempt at startup. A network failure must still let
# collection proceed. The normal publisher keeps its existing five attempts.
network_git() {
  if [ "$retry_queued" = true ]; then
    "$deadline" 30 git "$@"
  else
    git "$@"
  fi
}
if [ "$retry_queued" = true ]; then
  deadline=$(command -v timeout || command -v gtimeout) || exit 0
  attempts=1
else
  attempts=5
fi
for ((i=1; i<=attempts; i++)); do
  if network_git fetch -q origin main; then
    check_checkout
    upstream=$(git rev-parse origin/main)
    if git merge-base --is-ancestor "$expected" "$upstream"; then
      git update-ref -d "$pending_ref"
      exit 0
    fi
    check_history
    base=$(git merge-base "$expected" "$upstream")
    if [ "$base" != "$upstream" ]; then
      # Before scanning, only a card render is safe to pick up. A changed
      # ledger on the remote must never be overwritten by a stale snapshot.
      if [ "$retry_queued" = true ]; then
        git diff --quiet "$base" "$upstream" -- . ':(exclude)assets/**' ':(exclude)README.md' || exit 0
      fi
      if ! git diff --quiet "$base" "$upstream" -- data; then
        log "remote data changed, keeping both ledgers for reconciliation"; exit 1
      fi
      git diff --quiet HEAD -- || exit 0
      check_additions || { log "deferring publication to preserve local files"; exit 0; }
      check_checkout
      # No automatic stash, movement of other branches or abort of a
      # competing operation. A failure stops the collector with Git intact.
      git -c rebase.updateRefs=false rebase --no-autostash "$upstream"
      rebased=$(git rev-parse HEAD)
      git diff --quiet "$expected" "$rebased" -- data/
      if [ "$retry_queued" = true ]; then
        git update-ref "$pending_ref" "$rebased" "$expected"
      fi
      expected="$rebased"
      check_history
    fi
    check_checkout
    if network_git push -q origin "$expected:refs/heads/main"; then
      git update-ref -d "$pending_ref"
      if [ "$retry_queued" = true ]; then
        log "published queued token stats"
      else
        log "pushed token stats"
      fi
      exit 0
    fi
  fi
  if [ "$i" -lt "$attempts" ]; then sleep 5; fi
done
if [ "$retry_queued" = true ]; then
  log "queued update still offline, continuing collection"; exit 0
fi
git update-ref "$pending_ref" "$expected"
log "failed to push after 5 attempts, queued for the next collection"
exit 1
