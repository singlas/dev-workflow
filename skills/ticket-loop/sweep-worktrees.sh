#!/bin/bash
# sweep-worktrees.sh — the agent-tier worktree/branch prune policy, the twin of
# the laptop-side `worktree-reset.sh --gc`. The ticket-loop's build subagents make
# isolated worktrees under `<repo>/.claude/worktrees/agent-*` plus local branches
# (`agent/<key>`, `worktree-agent-*`), and nothing in the agent tier ever deletes
# them — so disk leaks. This reclaims them, safely, pre-pass under the singleton
# lock (no build can be in flight), mirroring worktree-reset.sh's careful style.
#
# Standalone-callable so it's testable and usable by hand via `docker exec`:
#   sweep-worktrees.sh <repo-dir> [<repo-dir> ...]
#
# Per repo, in order:
#   1. `git worktree prune` — clear metadata for already-deleted dirs.
#   2. Remove ONLY loop-owned worktrees under .claude/worktrees/ whose checked-out
#      branch matches `agent/*` or `worktree-agent-*` (`git worktree remove --force`);
#      then `rm -rf` orphan dirs under .claude/worktrees/ named `agent-*` that are NOT
#      registered worktrees. Any other worktree (a human's, a `feature-x`) is left
#      alone. Branches survive worktree removal — work is never lost.
#   3. Delete local `agent/*` / `worktree-agent-*` branches merged into origin/<base>:
#      ancestry check first (`git merge-base --is-ancestor`); for `agent/*` only, a
#      squash-merge fallback via `gh pr list --head <branch> --state merged` (branches
#      always have a PR). `worktree-agent-*` harness branches never get PRs, so they
#      get ancestry-only. No gh / no network / query error → skip the fallback,
#      never guess. Never touch the checked-out branch, base, prod, or main/master/dev.
#   4. Stale agent PRs — `agent.stale_pr_days: <N>` in the repo's config, DEFAULT 14
#      when the key is absent; `0` turns the step off. An OPEN agent PR (head
#      `agent/*`, or a title ending ` [agent]`) with no activity for N days gets the `stale` label and ONE comment saying so. For every PR that
#      carries the label, the local `agent/*` branch is deleted — but only when its
#      tip is exactly the PR's head commit on GitHub, so nothing unpushed is lost.
#      The PR and its remote branch are never closed or deleted here. No gh / no
#      python3 / a query error → skip the step. `SWEEP_DRYRUN=1` reports what it
#      would mark and delete, and changes nothing.
#   5. No remote sweep — GitHub auto-delete-on-merge owns remote branches.
#
# Never exits nonzero in a way that would abort a pass (set -uo, no -e; always exit 0);
# logs what it swept/kept to stdout. `TICKET_LOOP_NO_SWEEP=1` makes it a no-op.
set -uo pipefail

if [ "${TICKET_LOOP_NO_SWEEP:-}" = "1" ]; then
  echo "sweep: TICKET_LOOP_NO_SWEEP=1 — skipping"
  exit 0
fi

if [ "$#" -eq 0 ]; then
  echo "usage: sweep-worktrees.sh <repo-dir> [<repo-dir> ...]" >&2
  exit 0
fi

# ── config reader (dev-workflow.yml + dw-config.py) — same idiom as cron-run.sh ──
# DW_ROOT is where this script + its siblings live (dw-config.py in the image);
# on a framework checkout it also lives at <repo>/dev-workflow/dw-config.py.
DW_ROOT="${DW_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)}"
DW_RUN=""
if [ -n "${DW_PYTHON:-}" ]; then
  DW_RUN="$DW_PYTHON"
elif command -v uv >/dev/null 2>&1; then
  DW_RUN="uv run --quiet --no-project"
elif command -v python3 >/dev/null 2>&1; then
  DW_RUN="python3"
fi

# cfg <repo> <dotted.path> [default] — print the repo's config value, else default.
cfg() {
  local repo="$1" key="$2" def="${3:-}" cfgfile="$1/dev-workflow.yml" py=""
  local _c
  for _c in "$DW_ROOT/dw-config.py" "$repo/dev-workflow/dw-config.py"; do
    [ -f "$_c" ] && { py="$_c"; break; }
  done
  if [ -f "$cfgfile" ] && [ -n "$py" ] && [ -n "$DW_RUN" ]; then
    $DW_RUN "$py" "$cfgfile" "$key" 2>/dev/null && return 0
  fi
  [ -n "$def" ] && { printf '%s\n' "$def"; return 0; }
  return 1
}

# ── squash-merge fallback: does <branch> have a merged PR in <repo>? ──
# Bounded, repo-scoped, degrades silently. `gh pr list` targets the cwd repo, so
# run it inside <repo>. Missing gh / unauthenticated / network error / no PR → 1.
gh_pr_merged() {  # $1 repo, $2 branch
  command -v gh >/dev/null 2>&1 || return 1
  local out to=""
  command -v timeout >/dev/null 2>&1 && to="timeout 20"
  out="$( cd "$1" 2>/dev/null && $to gh pr list --head "$2" --state merged --limit 1 --json number 2>/dev/null )" || return 1
  case "$out" in
    *'"number"'*) return 0 ;;
    *) return 1 ;;
  esac
}

# ── is <branch> loop-owned (the loop's own naming)? ──
loop_owned() {  # $1 branch
  case "$1" in agent/*|worktree-agent-*) return 0 ;; *) return 1 ;; esac
}

sweep_repo() {
  local repo="$1"
  if [ ! -d "$repo" ] || ! git -C "$repo" rev-parse --git-dir >/dev/null 2>&1; then
    echo "sweep: skip $repo — not a git repo"
    return 0
  fi
  # Normalize to the physical path so the wt_dir prefix test below matches git's
  # porcelain output, which reports resolved (symlink-free) absolute paths.
  repo="$(cd "$repo" && pwd -P)"
  echo "sweep: $repo"

  local base prod current
  # Base branch from config, else the repo dir's current checked-out branch.
  current="$(git -C "$repo" symbolic-ref --quiet --short HEAD 2>/dev/null || true)"
  base="$(cfg "$repo" repo.base_branch "" || true)"
  [ -n "$base" ] || base="${current:-dev}"
  prod="$(cfg "$repo" repo.prod_branch main || echo main)"

  # 1. prune metadata for already-deleted worktree dirs.
  git -C "$repo" worktree prune 2>/dev/null || true

  local wt_dir="$repo/.claude/worktrees"

  # 2. Remove loop-owned worktrees under .claude/worktrees/, then orphan agent-* dirs.
  local cur_wt="" cur_br="" removed=0
  while IFS= read -r line; do
    case "$line" in
      "worktree "*) cur_wt="${line#worktree }" ;;
      "branch "*)   cur_br="${line#branch }"; cur_br="${cur_br#refs/heads/}" ;;
      "")  # end of a porcelain record
        if [ -n "$cur_wt" ]; then
          case "$cur_wt/" in
            "$wt_dir"/*)
              if [ -n "$cur_br" ] && loop_owned "$cur_br"; then
                if git -C "$repo" worktree remove --force "$cur_wt" 2>/dev/null; then
                  echo "  swept  worktree $(basename "$cur_wt") (branch '$cur_br')"
                  removed=$((removed+1))
                else
                  echo "  keep   worktree $(basename "$cur_wt") — could not remove (branch '$cur_br')"
                fi
              else
                echo "  keep   worktree $(basename "$cur_wt") — branch '${cur_br:-detached}' not loop-owned"
              fi
              ;;
          esac
        fi
        cur_wt=""; cur_br="" ;;
    esac
  done < <(git -C "$repo" worktree list --porcelain 2>/dev/null; printf '\n')

  # Orphan dirs: named agent-* under .claude/worktrees/ but not a registered worktree.
  if [ -d "$wt_dir" ]; then
    local registered d
    registered="$(git -C "$repo" worktree list --porcelain 2>/dev/null | sed -n 's/^worktree //p')"
    for d in "$wt_dir"/agent-*; do
      [ -e "$d" ] || continue          # no glob match
      [ -d "$d" ] || continue
      local abs
      abs="$(cd "$d" 2>/dev/null && pwd -P || echo "$d")"
      if printf '%s\n' "$registered" | grep -Fxq "$abs"; then
        continue                        # still a live worktree — leave it
      fi
      rm -rf "$d" && echo "  swept  orphan dir $(basename "$d")"
    done
  fi
  echo "  worktrees: removed $removed loop-owned."

  # 3. Delete merged loop-owned local branches.
  local b swept=0
  for b in $(git -C "$repo" for-each-ref --format='%(refname:short)' \
               'refs/heads/agent/*' 'refs/heads/worktree-agent-*' 2>/dev/null); do
    loop_owned "$b" || continue
    case "$b" in "$base"|"$prod"|main|master|dev|"$current") continue ;; esac
    if git -C "$repo" merge-base --is-ancestor "$b" "origin/$base" 2>/dev/null; then
      if git -C "$repo" branch -D "$b" >/dev/null 2>&1; then
        echo "  swept  local branch '$b' (merged into $base)"; swept=$((swept+1))
      fi
    else
      # Squash-merge fallback: agent/* only (worktree-agent-* never get a PR).
      case "$b" in
        agent/*)
          if gh_pr_merged "$repo" "$b"; then
            if git -C "$repo" branch -D "$b" >/dev/null 2>&1; then
              echo "  swept  local branch '$b' (squash-merged PR)"; swept=$((swept+1))
            fi
          fi
          ;;
      esac
    fi
  done
  echo "  branches: deleted $swept merged loop-owned."

  # 4. Stale agent PRs (on by default; agent.stale_pr_days: 0 opts a repo out).
  sweep_stale_prs "$repo" "$base" "$prod" "$current"
}

STALE_LABEL="stale"
STALE_DEFAULT_DAYS=14      # used when agent.stale_pr_days is absent

# One line per OPEN agent PR: <number> TAB <head branch> TAB <head sha> TAB
# <labeled 0|1> TAB <whole days since updatedAt>. Empty on any failure.
open_agent_prs() {  # $1 repo
  command -v gh >/dev/null 2>&1 && command -v python3 >/dev/null 2>&1 || return 1
  local out to=""
  command -v timeout >/dev/null 2>&1 && to="timeout 30"
  out="$( cd "$1" 2>/dev/null && $to gh pr list --state open --limit 200 \
            --json number,title,headRefName,headRefOid,updatedAt,labels 2>/dev/null )" || return 1
  printf '%s' "$out" | STALE_LABEL="$STALE_LABEL" python3 -c '
import datetime, json, os, sys
try:
    prs = json.load(sys.stdin)
except ValueError:
    sys.exit(1)
now = datetime.datetime.now(datetime.timezone.utc)
for pr in prs:
    head = pr.get("headRefName") or ""
    if not (head.startswith("agent/") or (pr.get("title") or "").endswith(" [agent]")):
        continue
    try:
        updated = datetime.datetime.fromisoformat((pr.get("updatedAt") or "").replace("Z", "+00:00"))
    except ValueError:
        continue
    labeled = any((l.get("name") or "") == os.environ["STALE_LABEL"] for l in pr.get("labels") or [])
    print("%s\t%s\t%s\t%d\t%d" % (pr["number"], head, pr.get("headRefOid") or "",
                                  1 if labeled else 0, (now - updated).days))
' 2>/dev/null
}

sweep_stale_prs() {  # $1 repo, $2 base, $3 prod, $4 current branch
  local repo="$1" base="$2" prod="$3" current="$4" days
  days="$(cfg "$repo" agent.stale_pr_days "$STALE_DEFAULT_DAYS" || true)"
  case "$days" in
    0) return 0 ;;                                    # explicit opt-out
    ''|*[!0-9]*) days="$STALE_DEFAULT_DAYS" ;;        # unreadable value → the default, never a guess
  esac

  local rows
  if ! rows="$(open_agent_prs "$repo")"; then
    echo "  stale: could not list open PRs (no gh / python3 / network) — skipped"
    return 0
  fi
  local dry="${SWEEP_DRYRUN:-0}" marked=0 dropped=0 num head oid labeled age
  while IFS="$(printf '\t')" read -r num head oid labeled age; do
    [ -n "$num" ] || continue
    if [ "$labeled" != 1 ]; then
      [ "$age" -ge "$days" ] || continue
      if [ "$dry" = 1 ]; then
        echo "  stale: would mark PR #$num ($head) — no activity for ${age}d"
      else
        ( cd "$repo" && gh label create "$STALE_LABEL" --color ededed \
            --description "Agent PR with no activity; the agent has stopped watching it" ) >/dev/null 2>&1 || true
        if ( cd "$repo" && gh pr edit "$num" --add-label "$STALE_LABEL" ) >/dev/null 2>&1; then
          ( cd "$repo" && gh pr comment "$num" --body "Marked \`$STALE_LABEL\`: no activity for $age days (limit: $days). The agent has stopped watching this PR and removed its local copy of the branch. The PR and the branch on GitHub are untouched. To bring it back, remove the \`$STALE_LABEL\` label." ) >/dev/null 2>&1 || true
          echo "  stale: marked PR #$num ($head) — no activity for ${age}d"
          marked=$((marked+1))
        else
          echo "  stale: could not label PR #$num ($head) — left as is"
          continue
        fi
      fi
    fi
    # The PR is stale (just marked, or marked earlier): drop the local copy.
    loop_owned "$head" || continue
    case "$head" in "$base"|"$prod"|main|master|dev|"$current") continue ;; esac
    git -C "$repo" show-ref --verify --quiet "refs/heads/$head" || continue
    if [ "$(git -C "$repo" rev-parse "refs/heads/$head" 2>/dev/null)" != "$oid" ]; then
      echo "  stale: keep local branch '$head' — its tip is not the PR head on GitHub"
      continue
    fi
    if [ "$dry" = 1 ]; then
      echo "  stale: would delete local branch '$head' (PR #$num, same commit on GitHub)"
    elif git -C "$repo" branch -D "$head" >/dev/null 2>&1; then
      echo "  stale: deleted local branch '$head' (PR #$num, same commit on GitHub)"
      dropped=$((dropped+1))
    fi
  done <<STALE_ROWS_END
$rows
STALE_ROWS_END
  echo "  stale: marked $marked PR(s), deleted $dropped local branch(es) (limit ${days}d)."
}

for repo in "$@"; do
  sweep_repo "$repo"
done

exit 0
