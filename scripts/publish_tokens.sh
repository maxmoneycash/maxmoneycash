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
# Remember a failed checkpoint locally. An ordinary small scan that never
# reached the publication threshold has no marker and needs no network call.
pending_ref=refs/tokenstats/pending-push
if [ "$retry_queued" = true ]; then
  pending=$(git rev-parse --verify --quiet "$pending_ref") || exit 0
  retry_is_clean() {
    [ "$(git symbolic-ref -q HEAD)" = refs/heads/main ] &&
      [ "$(git rev-parse HEAD)" = "$pending" ] &&
      git diff --quiet HEAD -- && git diff --cached --quiet
  }
  retry_is_clean || { log "queued update deferred during local work"; exit 0; }
  # A stalled network must not postpone the next local scan indefinitely.
  deadline=$(command -v timeout || command -v gtimeout) || exit 0
  if ! "$deadline" 30 git fetch -q origin main; then
    log "queued update still offline, continuing collection"; exit 0
  fi
  ensure_git_idle
  retry_is_clean || exit 0
  if git merge-base --is-ancestor "$pending" origin/main; then
    git update-ref -d "$pending_ref" "$pending"
    exit 0
  fi

  # A card render can land while this Mac is asleep. Never replay a
  # conflicting ledger, apply code changes mid-scan or include user commits.
  base=$(git merge-base "$pending" origin/main)
  git diff --quiet "$base" origin/main -- . ':(exclude)assets/**' ':(exclude)README.md' || exit 0
  commits=$(git rev-list "origin/main..$pending")
  for commit in $commits; do
    [ "$(git rev-list --parents -1 "$commit" | awk '{print NF}')" = 2 ] || exit 0
    [[ "$(git log -1 --format=%s "$commit")" =~ ^chore:\ token\ stats\ [0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}Z$ ]] || exit 0
    git diff --quiet "$commit^" "$commit" -- . ':(exclude)data/tokens.json' \
      ':(exclude)data/cursor-cache.json' ':(exclude)data/grok-cache.json' \
      ':(exclude)data/hermes-cache.json' || exit 0
  done

  ensure_git_idle
  retry_is_clean || exit 0
  if [ "$base" != "$(git rev-parse origin/main)" ]; then
    if ! git rebase --no-autostash origin/main; then
      # Stop the collector if the checkout cannot be restored.
      git rebase --abort
      exit 0
    fi
    rebased=$(git rev-parse HEAD)
    git diff --exit-code --quiet "$pending" "$rebased" -- data/
    git update-ref "$pending_ref" "$rebased" "$pending"
    pending="$rebased"
  fi
  if "$deadline" 30 git push -q origin "$pending:refs/heads/main"; then
    git update-ref -d "$pending_ref" "$pending"
    log "published queued token stats"
  else
    log "queued update still pending, continuing collection"
  fi
  exit 0
fi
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

# Fetch/push failures do not own a rebase or a Git lock. Only abort after our
# own rebase command failed, and never unlink Git state files to force a retry.
for i in 1 2 3 4 5; do
  if git fetch -q origin main; then
    ensure_git_idle
    if git rebase -X theirs --autostash origin/main; then
      if git push -q origin main; then
        git update-ref -d "$pending_ref"
        log "pushed token stats"
        exit 0
      fi
    else
      if ! git rebase --abort; then
        log "ERROR: collector rebase failed without a recoverable rebase; preserving Git state"
        exit 1
      fi
    fi
  fi
  sleep 5
done
git update-ref "$pending_ref" HEAD
log "failed to push after 5 attempts, queued for the next collection"
exit 1
