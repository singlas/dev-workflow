#!/usr/bin/env python3
"""Token-free fingerprint of a project's pending work, for the orchestrator.

The pre-check runs a full pass whenever the queue is not empty. A ticket whose PR
is waiting for a human review stays in the queue, so the queue is "not empty" for
days and every scheduler tick becomes a pass that finds nothing to do. This tool
lets the orchestrator ask a cheaper question first: has anything CHANGED since the
last pass that did nothing?

    LINEAR_API_KEY=...  GH_TOKEN=...  work-fingerprint.py --config <work_tree>/dev-workflow.yml

Prints one hex digest on stdout (exit 0). It covers:

  * every actionable ticket (the same filter as queue-count.py) and its
    `updatedAt` — a new ticket, a label or state change, a comment all move it;
  * every open agent PR (head `agent/*`, or a title ending ` [agent]`) in the
    repo, and in each `repos:` child of a parent config: head commit,
    `updatedAt` (reviews and comments move it), review decision, mergeability
    and check results. A merged or closed PR leaves the list, which moves it too.

ANY failure — no key, no `gh`, a network error, an unreadable child clone — exits
non-zero with a message on stderr and prints nothing. The orchestrator treats
that as "cannot tell" and runs the pass (fail open): this tool may only ever
REMOVE passes that provably have nothing new to look at, never hide work.

Stdlib only. The Linear side is delegated to the sibling queue-count.py (same
directory in both layouts), so the eligibility filter is never duplicated.
"""

import argparse
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

PR_FIELDS = "number,title,headRefName,headRefOid,updatedAt,reviewDecision,mergeable,statusCheckRollup"
# A fine-grained token without the Checks permission cannot read
# statusCheckRollup, and gh then fails the WHOLE query. Such a runner cannot see
# checks in a pass either, so the fingerprint drops that one field rather than
# never being computable (which would silently disable the skip for that tenant).
PR_FIELDS_NO_CHECKS = "number,title,headRefName,headRefOid,updatedAt,reviewDecision,mergeable"


def _queue_count():
    path = Path(__file__).resolve().parent / "queue-count.py"
    if not path.exists():
        sys.exit(f"error: queue-count.py not found next to {__file__}")
    spec = importlib.util.spec_from_file_location("queue_count", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def issue_facts(nodes):
    """[(identifier, updatedAt)] for the eligible tickets."""
    return sorted((n["identifier"], n.get("updatedAt") or "") for n in nodes)


def is_agent_pr(pr):
    """The loop's two markers for a PR it owns (ticket-loop SKILL, step 2)."""
    return (pr.get("headRefName") or "").startswith("agent/") \
        or (pr.get("title") or "").endswith(" [agent]")


def pr_facts(repo, prs):
    """One tuple per open agent PR: everything a babysit sweep would react to."""
    out = []
    for pr in prs:
        if not is_agent_pr(pr):
            continue
        checks = sorted(
            "%s=%s" % (c.get("name") or c.get("context") or "",
                       c.get("conclusion") or c.get("state") or c.get("status") or "")
            for c in pr.get("statusCheckRollup") or [])
        out.append((repo, pr["number"], pr.get("headRefOid") or "", pr.get("updatedAt") or "",
                    pr.get("reviewDecision") or "", pr.get("mergeable") or "", checks))
    return sorted(out)


def digest(issues, prs):
    """Stable hex digest of the facts (order-independent: both lists are sorted)."""
    blob = json.dumps({"issues": issues, "prs": prs}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode()).hexdigest()[:32]


def repo_dirs(data, mod, config_path):
    """The config's own repo, plus each `repos:` child clone of a parent config."""
    base = Path(config_path).resolve().parent
    dirs = [("", base)]
    repos = mod.get(data, "repos")
    if isinstance(repos, list):
        for r in repos:
            if isinstance(r, dict) and r.get("path"):
                dirs.append((str(r["path"]), base / str(r["path"])))
    return dirs


def _gh_pr_list(directory, fields):
    return subprocess.run(
        ["gh", "pr", "list", "--state", "open", "--limit", "200", "--json", fields],
        cwd=str(directory), capture_output=True, text=True, timeout=60)


def open_prs(directory):
    """`gh pr list` for the repo checked out at `directory` (it reads the remote
    from git). Retries once without the checks field when the first query is
    refused. Exits non-zero on any other failure."""
    if not directory.is_dir():
        sys.exit(f"error: repo dir missing: {directory}")
    try:
        res = _gh_pr_list(directory, PR_FIELDS)
        if res.returncode != 0:
            first_err = res.stderr.strip()[:200]
            res = _gh_pr_list(directory, PR_FIELDS_NO_CHECKS)
            if res.returncode == 0:
                print(f"note: checks left out of the fingerprint for {directory} "
                      f"(gh refused them: {first_err})", file=sys.stderr)
    except (OSError, subprocess.TimeoutExpired) as exc:
        sys.exit(f"error: gh pr list failed in {directory}: {exc}")
    if res.returncode != 0:
        sys.exit(f"error: gh pr list failed in {directory}: {res.stderr.strip()[:200]}")
    try:
        return json.loads(res.stdout or "[]")
    except ValueError as exc:
        sys.exit(f"error: gh pr list gave bad JSON in {directory}: {exc}")


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", required=True, help="path to dev-workflow.yml")
    args = ap.parse_args()
    key = os.environ.get("LINEAR_API_KEY", "").strip()
    if not key:
        sys.exit("error: LINEAR_API_KEY is not set")
    qc = _queue_count()
    data, mod = qc.load_config(args.config)
    team, label, states, excludes, project = qc.read_roles(data, mod)
    body = qc.fetch(key, qc.build_payload(team, label, states, project))
    issues = issue_facts(qc.eligible_nodes(body, excludes))
    prs = []
    for name, directory in repo_dirs(data, mod, args.config):
        prs.extend(pr_facts(name, open_prs(directory)))
    print(digest(issues, sorted(prs)))


if __name__ == "__main__":
    main()
