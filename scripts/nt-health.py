#!/usr/bin/env python3
"""nt-health.py — read-only health check of the orchestrator box.

    scripts/nt-health.py                  # collect over ssh, print the report
    scripts/nt-health.py --save FILE      # also keep the raw data (JSON)
    scripts/nt-health.py --from-file FILE # re-read saved data, no ssh
    scripts/nt-health.py --json           # print the raw data, not the report

Env (defaults match the nt deployment, same names as deploy-nt.sh):
HOST=nt  CONTAINER=dw-orchestrator  ROOT=/home/agent

Exit code: 0 all clear, 1 at least one warning, 2 at least one failure,
3 the box could not be reached.

It only READS. It never restarts a container, edits a file or moves a ticket, and
it never opens an env file: the collector reads usage records, scheduler state,
file names and sizes, and counts of known log lines.

Every check below exists because the thing it looks for happened on this box and
went unseen (2026-10 to 2026-12):

  * Idle passes grew from ~50K to ~300K tokens of context per turn, and from ~20
    to ~70 turns, because the agent re-read 440 memory files it had written for
    itself. Nothing watched cost per pass.            -> context/turn, turns, memory
  * A tenant with nothing to do ran a full pass every 30 minutes, because one
    queued ticket made the pre-check say "work".      -> skips, fingerprint file
  * The work fingerprint never computed (the token could not read check runs) and
    the error was thrown away.                        -> work-fingerprint log lines
  * The plan's weekly limit locked the box out for whole days; the passes were
    recorded as plain failures.                       -> limit hits, instant failures
  * 1,041 stale questions sat in one state file.      -> open questions
  * The sweep script was missing from the image for months, visible only as one
    note per pass in a log nobody read.               -> image files, log notes
  * The box ran an older framework version than main. -> version drift
"""

import argparse
import collections
import datetime
import json
import os
import statistics
import subprocess
import sys
from pathlib import Path

# ── thresholds ────────────────────────────────────────────────────────────────
CONTEXT_PER_TURN_WARN = 120_000   # tokens; a healthy pass was ~50K, the bad state ~300K
IDLE_TURNS_WARN = 40              # median turns of passes that did nothing
PASSES_PER_DAY_WARN = 30          # real passes per tenant per day
OPEN_QUESTIONS_WARN = 50
MEMORY_BYTES_WARN = 50_000        # auto-memory is off for passes; growth means it is back
INSTANT_FAIL_WARN = 5             # passes that failed with zero turns of work, last 24h
COST_JUMP_FACTOR = 2.0            # last 24h vs the daily average of the 7 days before

# ── the collector: runs INSIDE the container, prints one JSON object ──────────
# Kept as text so it can be piped to `python3 -` over ssh. Stdlib only. It must
# stay read-only. `ROOT` and `DAYS` are prepended by collect().
COLLECTOR = r'''
import datetime, json, os
from pathlib import Path

root = Path(ROOT)
# Everything is reported in UTC. Usage records carry a naive LOCAL timestamp in
# the tenant's own timezone (the pass runs with TZ set; `docker exec` does not),
# so each tenant's offset is measured: the last record's timestamp against the
# file's modification time, which is when that record was appended.
now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
cutoff = (now - datetime.timedelta(days=DAYS + 1)).isoformat(timespec="seconds")
out = {"now": now.isoformat(timespec="seconds"),
       "now_utc": now.isoformat(timespec="seconds"),
       "root": str(root), "tenants": {},
       "memory": [], "image": {}, "errors": []}

def tail_lines(path, max_bytes=400000):
    try:
        with open(path, "rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - max_bytes))
            return fh.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return []

state_root = root / "state"
for sd in sorted(p for p in state_root.glob("*") if p.is_dir()) if state_root.is_dir() else []:
    t = {"usage": [], "questions": None, "fingerprint": False, "log": {}}
    for line in tail_lines(sd / "usage.jsonl", 3000000):
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict) and str(rec.get("ts", "")) >= cutoff:
            t["usage"].append({k: rec.get(k) for k in (
                "ts", "rc", "limit", "kind", "reset", "error", "num_turns", "duration_ms",
                "output_tokens", "cache_read", "cache_creation", "total_cost_usd")})
    offset = datetime.timedelta(0)
    try:
        last = datetime.datetime.fromisoformat(str(t["usage"][-1]["ts"])[:19])
        wrote = datetime.datetime.fromtimestamp((sd / "usage.jsonl").stat().st_mtime, datetime.timezone.utc).replace(tzinfo=None)
        offset = datetime.timedelta(minutes=15 * round((last - wrote).total_seconds() / 900.0))
    except (IndexError, KeyError, ValueError, OSError):
        pass
    t["utc_offset_min"] = int(offset.total_seconds() // 60)
    for rec in t["usage"]:
        try:
            rec["ts"] = (datetime.datetime.fromisoformat(str(rec["ts"])[:19]) - offset).isoformat(timespec="seconds")
        except ValueError:
            pass
    try:
        st = json.loads((sd / "state.json").read_text())
        t["questions"] = len(st.get("questions") or {})
    except (OSError, ValueError):
        pass
    t["fingerprint"] = (sd / "noop-fingerprint").is_file()
    # Counts of known lines in the LATEST pass's part of the log — never the log
    # text itself, and never older passes (a fixed problem must stop showing).
    lines = tail_lines(sd / "logs" / "ticket-loop-cron.log")
    starts = [i for i, l in enumerate(lines) if " — start (" in l]
    if starts:
        # the sweep note is written just BEFORE the start line of its pass
        lines = lines[max(0, starts[-1] - 6):]
    for key, needle in (("sweep_missing", "sweep-worktrees.sh not found"),
                        ("warn", "WARN"), ("starts", " — start ("),
                        ("stale_marked", "stale: marked PR")):
        t["log"][key] = sum(1 for l in lines if needle in l)
    out["tenants"][sd.name] = t

for name in ("orch/orch-state.json",):
    try:
        out["scheduler"] = json.loads((root / name).read_text()).get("projects", {})
    except (OSError, ValueError) as exc:
        out["errors"].append("scheduler state unreadable: %s" % exc)

projects = root / ".claude" / "projects"
if projects.is_dir():
    for mem in sorted(projects.glob("*/memory")):
        files = [f for f in mem.rglob("*") if f.is_file()]
        if files:
            out["memory"].append({
                "project": mem.parent.name, "files": len(files),
                "bytes": sum(f.stat().st_size for f in files),
                "newest": datetime.datetime.fromtimestamp(
                    max(f.stat().st_mtime for f in files)).isoformat(timespec="seconds")})

bin_dir = Path("/opt/dev-workflow/bin")
out["image"]["files"] = {n: (bin_dir / n).is_file() for n in (
    "orchestrator.sh", "orch.py", "cron-run.sh", "queue-count.py",
    "work-fingerprint.py", "sweep-worktrees.sh", "usage-parse.py", "telegram.py")}
try:
    out["image"]["version"] = json.loads(
        Path("/opt/dev-workflow/plugin/.claude-plugin/plugin.json").read_text()).get("version")
except (OSError, ValueError):
    out["image"]["version"] = None
try:
    s = os.statvfs(str(root))
    out["disk_free_pct"] = round(100.0 * s.f_bavail / s.f_blocks, 1)
except OSError:
    pass
print(json.dumps(out))
'''


def run_collector(root, days):
    """Run the collector in THIS process against `root` (tests, or on the box)."""
    import contextlib
    import io
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        exec(compile("ROOT=%r\nDAYS=%d\n%s" % (str(root), days, COLLECTOR), "collector", "exec"), {})
    return json.loads(buf.getvalue())


def _ssh(host, remote_cmd, stdin_text=None, timeout=120):
    args = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15"]
    if stdin_text is None:
        args.append("-n")
    res = subprocess.run(args + [host, remote_cmd], input=stdin_text, capture_output=True,
                         text=True, timeout=timeout)
    return res.returncode, res.stdout, res.stderr


def collect(host, container, root, days, log_since):
    """Three read-only ssh calls: container status, the collector, the orchestrator log."""
    data = {"host": host, "container": container}
    rc, out, err = _ssh(host, "sudo docker inspect --format "
                              "'{{.State.Status}} {{.State.StartedAt}} {{.Config.Image}}' %s" % container)
    if rc != 0:
        raise RuntimeError("cannot inspect %s on %s: %s" % (container, host, (err or out).strip()[:200]))
    status, started, image = (out.split() + ["", "", ""])[:3]
    data["container_status"], data["container_started"], data["container_image"] = status, started, image
    if status == "running":
        rc, out, err = _ssh(host, "sudo docker exec -i %s python3 -" % container,
                            stdin_text="ROOT=%r\nDAYS=%d\n%s" % (root, days, COLLECTOR))
        if rc != 0:
            raise RuntimeError("collector failed: %s" % (err or out).strip()[:300])
        data.update(json.loads(out))
        rc, out, err = _ssh(host, "sudo docker logs --since %s --tail 6000 %s 2>&1" % (log_since, container))
        data["orch_log"] = out.splitlines() if rc == 0 else []
    return data


def local_version():
    try:
        return json.loads((Path(__file__).resolve().parent.parent
                           / ".claude-plugin" / "plugin.json").read_text()).get("version")
    except (OSError, ValueError):
        return None


# ── analysis: pure, tested offline ────────────────────────────────────────────
OK, WARN, FAIL, INFO = "ok", "warn", "fail", "info"


def _n(rec, key):
    return rec.get(key) or 0


def _real(rec):
    """A pass that actually ran a model (not an instant limit/auth failure)."""
    return _n(rec, "num_turns") > 1 or _n(rec, "output_tokens") > 0


def _median(values):
    values = list(values)
    return statistics.median(values) if values else 0


def tenant_stats(usage, now):
    day_ago = (now - datetime.timedelta(days=1)).isoformat(timespec="seconds")
    week_ago = (now - datetime.timedelta(days=8)).isoformat(timespec="seconds")
    last = [r for r in usage if str(r.get("ts")) >= day_ago]
    prev = [r for r in usage if week_ago <= str(r.get("ts")) < day_ago]
    real = [r for r in last if _real(r)]
    return {
        "passes": len(real),
        "turns": _median(_n(r, "num_turns") for r in real),
        "context_per_turn": _median(
            (_n(r, "cache_read") + _n(r, "cache_creation")) / max(_n(r, "num_turns"), 1) for r in real),
        "cost": sum(_n(r, "total_cost_usd") for r in last),
        "prev_daily_cost": sum(_n(r, "total_cost_usd") for r in prev) / 7.0,
        "instant_fails": [r for r in last if r.get("rc") and not _real(r)],
        "limits": [r for r in last if r.get("limit")],
    }


def restart_local(data):
    """When the container started (UTC, like every timestamp the collector
    reports), or None when the data does not carry it."""
    try:
        if not data.get("now_utc"):
            return None
        return datetime.datetime.fromisoformat(str(data["container_started"])[:19])
    except (KeyError, ValueError, TypeError):
        return None


def analyze(data, expect_version=None):
    """[(level, area, message)] from collected data. No I/O."""
    f = []
    if data.get("container_status") != "running":
        return [(FAIL, "container", "%s is %s — nothing else can be checked"
                 % (data.get("container"), data.get("container_status") or "missing"))]
    f.append((OK, "container", "%s running since %s (%s)" % (
        data.get("container"), str(data.get("container_started"))[:19], data.get("container_image"))))
    for e in data.get("errors") or []:
        f.append((WARN, "collector", e))

    image = data.get("image") or {}
    version = image.get("version")
    if expect_version and version and version != expect_version:
        f.append((WARN, "version", "box runs %s, this checkout is %s — rebuild with scripts/deploy-nt.sh"
                  % (version, expect_version)))
    else:
        f.append((OK, "version", "framework %s on the box" % (version or "unknown")))
    missing = sorted(n for n, present in (image.get("files") or {}).items() if not present)
    if missing:
        f.append((FAIL, "image", "missing from /opt/dev-workflow/bin: %s" % ", ".join(missing)))

    log = data.get("orch_log") or []
    fp_lines = [l for l in log if "work-fingerprint" in l]
    # "checks left out" is the tool working around a token that cannot read check
    # runs — the fingerprint WAS computed. Only other lines are failures.
    fp_notes = [l for l in fp_lines if "checks left out" in l]
    fp_errors = [l for l in fp_lines if "checks left out" not in l]
    if fp_notes:
        f.append((INFO, "skip", "fingerprint computed without check results (the GitHub token cannot "
                                "read them) — %d time(s) in the log window" % len(fp_notes)))
    if fp_errors:
        f.append((WARN, "skip", "work fingerprint failing (%d line(s)); the unchanged-work skip is off "
                                "for that tenant. Last: %s" % (len(fp_errors), fp_errors[-1][-200:])))
    ingress_errors = sum(1 for l in log if "poll error" in l)
    if ingress_errors > 20:
        f.append((WARN, "telegram", "%d Telegram poll errors in the log window" % ingress_errors))

    now = datetime.datetime.fromisoformat(data["now"])
    restarted = restart_local(data)
    if restarted is not None:
        up_min = int((now - restarted).total_seconds() // 60)
        f.append((INFO, "uptime", "%s UTC; restarted %d min ago%s" % (
            data["now"][11:16], up_min,
            " — too soon to judge the skip (it needs two cycles, about 40 min)" if up_min < 40 else "")))
    sched = data.get("scheduler") or {}
    for name, t in sorted((data.get("tenants") or {}).items()):
        ps = sched.get(name) or {}
        ran = sum(1 for l in log if "pre-check %s:" % name in l and "running pass" in l) \
            + sum(1 for l in log if "pass %s: no pre-check" % name in l)
        skipped = sum(1 for l in log if "pre-check %s:" % name in l and "unchanged since" in l)
        idle = sum(1 for l in log if "pre-check %s: idle" % name in l)
        s = tenant_stats(t.get("usage") or [], now)
        active = bool(s["passes"] or ran or skipped or idle)
        if not active and not s["instant_fails"]:
            f.append((INFO, name, "no passes in the last 24h (paused or idle)"))
            continue

        f.append((INFO, name, "24h: %d passes, median %d turns, %dK context/turn, est. $%.2f "
                              "(prior week avg $%.2f/day) | log window: %d ran, %d skipped unchanged, %d idle"
                  % (s["passes"], s["turns"], s["context_per_turn"] / 1000, s["cost"],
                     s["prev_daily_cost"], ran, skipped, idle)))
        # What the CURRENT image has done. After a deploy this is the line that
        # says whether a fix worked; the 24h figures still carry the old image.
        since = [r for r in (t.get("usage") or [])
                 if restarted is not None and str(r.get("ts")) >= restarted.isoformat(timespec="seconds")]
        since_real = [r for r in since if _real(r)]
        if since_real:
            f.append((INFO, name, "since restart: %d passes, median %d turns, %dK context/turn, est. $%.2f"
                      % (len(since_real), _median(_n(r, "num_turns") for r in since_real),
                         _median((_n(r, "cache_read") + _n(r, "cache_creation")) / max(_n(r, "num_turns"), 1)
                                 for r in since_real) / 1000,
                         sum(_n(r, "total_cost_usd") for r in since_real))))
        fresh = restarted is None or bool(since_real)   # has this image finished a pass here?
        if ps.get("parked_until"):
            f.append((FAIL, name, "parked until %s after repeated crashes" % ps["parked_until"]))
        if (ps.get("error_streak") or 0) >= 3:
            f.append((FAIL, name, "%d failed passes in a row" % ps["error_streak"]))
        if s["limits"]:
            last = s["limits"][-1]
            newest = max((str(r.get("ts")) for r in t.get("usage") or []), default="")
            # Locked out NOW only if the newest record is itself a limit hit.
            locked = str(last.get("ts")) == newest
            f.append((FAIL if locked else WARN, name, "%d pass(es) hit a Claude %s limit in 24h, latest at "
                      "%s UTC%s%s" % (len(s["limits"]), last.get("kind") or "usage",
                                      str(last.get("ts"))[5:16].replace("T", " "),
                                      " — %s" % last["reset"] if last.get("reset") else "",
                                      "" if locked else "; passes have run since")))
        unexplained = [r for r in s["instant_fails"] if not r.get("limit")]
        if len(unexplained) >= INSTANT_FAIL_WARN:
            said = collections.Counter((r.get("error") or "no error text recorded")[:120]
                                       for r in unexplained).most_common(1)[0]
            f.append((WARN, name, "%d passes failed instantly in 24h, latest at %s UTC. Most common: %s (x%d)"
                      % (len(unexplained), str(unexplained[-1].get("ts"))[5:16].replace("T", " "),
                         said[0], said[1])))
        # Judge cost per pass on the current image when it has run here, else on 24h.
        basis = since_real if (restarted is not None and since_real) else \
            [r for r in (t.get("usage") or []) if _real(r)
             and str(r.get("ts")) >= (now - datetime.timedelta(days=1)).isoformat(timespec="seconds")]
        ctx = _median((_n(r, "cache_read") + _n(r, "cache_creation")) / max(_n(r, "num_turns"), 1)
                      for r in basis)
        turns = _median(_n(r, "num_turns") for r in basis)
        if ctx > CONTEXT_PER_TURN_WARN:
            f.append((WARN, name, "context is %dK tokens per turn (healthy is about 50K) — "
                                  "something large is loaded every pass" % (ctx / 1000)))
        if turns > IDLE_TURNS_WARN and ps.get("last_outcome") in ("dry", "waiting"):
            f.append((WARN, name, "passes that do nothing take a median of %d turns" % turns))
        if s["passes"] > PASSES_PER_DAY_WARN:
            f.append((WARN, name, "%d real passes in 24h" % s["passes"]))
        if s["prev_daily_cost"] > 1 and s["cost"] > COST_JUMP_FACTOR * s["prev_daily_cost"]:
            f.append((WARN, name, "cost in the last 24h is %.1fx the prior week's daily average"
                      % (s["cost"] / s["prev_daily_cost"])))
        if (t.get("questions") or 0) > OPEN_QUESTIONS_WARN:
            f.append((WARN, name, "%d open questions in state.json — send `prune questions` in the group"
                      % t["questions"]))
        if ps.get("last_outcome") in ("dry", "waiting") and not t.get("fingerprint") and not fp_errors:
            if fresh:
                f.append((WARN, name, "last pass did nothing (%s) but no noop-fingerprint was stored — "
                                      "the next pass cannot be skipped" % ps["last_outcome"]))
            else:
                f.append((INFO, name, "no pass has finished since the restart, so no fingerprint yet"))
        tl = t.get("log") or {}
        if tl.get("sweep_missing") and fresh:
            f.append((WARN, name, "the latest pass could not find sweep-worktrees.sh — "
                                  "worktree clean-up and the stale-PR rule are not running"))

    for m in data.get("memory") or []:
        level = WARN if m["bytes"] > MEMORY_BYTES_WARN else INFO
        f.append((level, "memory", "%s: %d auto-memory file(s), %d KB, newest %s%s" % (
            m["project"], m["files"], m["bytes"] // 1024, m["newest"],
            " — passes should not be writing these" if level == WARN else "")))
    if data.get("disk_free_pct") is not None and data["disk_free_pct"] < 10:
        f.append((FAIL, "disk", "only %.1f%% free under %s" % (data["disk_free_pct"], data.get("root"))))
    return f


MARK = {OK: "✅", INFO: "  ", WARN: "⚠️ ", FAIL: "❌"}


def render(findings):
    lines = ["%s %-16s %s" % (MARK[level], area, msg) for level, area, msg in findings]
    fails = sum(1 for l, _, _ in findings if l == FAIL)
    warns = sum(1 for l, _, _ in findings if l == WARN)
    lines.append("")
    lines.append("%d failure(s), %d warning(s)." % (fails, warns) if fails or warns else "All clear.")
    return "\n".join(lines)


def exit_code(findings):
    levels = {l for l, _, _ in findings}
    return 2 if FAIL in levels else (1 if WARN in levels else 0)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--from-file", help="analyze saved data; no ssh")
    ap.add_argument("--save", help="write the collected data to this file")
    ap.add_argument("--json", action="store_true", help="print the collected data, not the report")
    ap.add_argument("--since", default="3h", help="orchestrator log window (docker --since; default 3h)")
    ap.add_argument("--days", type=int, default=8, help="days of usage records to read (default 8)")
    args = ap.parse_args(argv)

    if args.from_file:
        with open(args.from_file) as fh:
            data = json.load(fh)
    else:
        try:
            data = collect(os.environ.get("HOST", "nt"), os.environ.get("CONTAINER", "dw-orchestrator"),
                           os.environ.get("ROOT", "/home/agent"), args.days, args.since)
        except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
            print("❌ could not collect from the box: %s" % exc, file=sys.stderr)
            return 3
    if args.save:
        with open(args.save, "w") as fh:
            json.dump(data, fh)
    if args.json:
        print(json.dumps(data, indent=1))
        return 0
    findings = analyze(data, expect_version=local_version())
    print(render(findings))
    return exit_code(findings)


if __name__ == "__main__":
    sys.exit(main())
