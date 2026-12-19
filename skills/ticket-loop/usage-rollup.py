#!/usr/bin/env python3
"""Daily per-tenant usage rollup for the ops channel.

Scans <state-root>/*/usage.jsonl (EVERY tenant's state dir — single-mode and
paused tenants included, not just roster-enabled ones), aggregates the given
day's per-pass records, and prints a Telegram-ready summary to stdout. The
orchestrator sends the output verbatim to the ops channel. Pure aggregation —
no model call, no subscription tokens. Stdlib only.

Usage:
  usage-rollup.py --state-root /home/agent/state --date 2026-07-15

Prints nothing (empty) when no passes ran that day, so the caller sends nothing.

Alerts. The script checks each tenant against five thresholds for the day:

  1. Context per turn. The median of (cache_read + cache_creation) / num_turns
     over the real passes is above 120K tokens. A healthy pass is about 50K.
  2. Cost jump. The estimated cost is above 2.0x the daily average of the 7
     days before the date. The script skips this check when that average is
     $1 or less, so a near-idle tenant does not alert on noise.
  3. Pass count. The tenant ran more than 30 real passes.
  4. Instant failures. 5 or more passes failed without doing work, and were
     not recorded as a limit hit. The alert quotes the most common error text.
  5. Limit hits. A pass hit a Claude limit. The alert gives the kind and the
     reset hint when the record has them.

A real pass is one that ran a model: num_turns > 1 or output_tokens > 0.
Each alert is one line at the top of the message, above the summary. With no
alert, the output is the plain summary. Set an environment variable to change
a threshold (see the THRESHOLDS table below). The script ignores a value that
does not parse. The cost is the CLI's estimate at API prices: use it to
compare days, not as a bill.
"""

import argparse
import collections
import datetime
import glob
import json
import math
import os
import statistics
import sys

# All four token fields matter: for a cached agent, `input_tokens` is only the
# tiny non-cached delta — the real volume is `cache_read` (context re-read every
# turn). Summing just input+output made the digest read "in 170" while millions
# of cache-read tokens were invisible. Track all four; report a real input total.
TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_read", "cache_creation")

# Alert thresholds. The numbers match scripts/nt-health.py (the laptop-side
# health check); keep the two in step. Each one can be overridden by the env
# var named beside it.
CONTEXT_PER_TURN_WARN = 120_000   # tokens; a healthy pass was ~50K, the bad state ~300K
COST_JUMP_FACTOR = 2.0            # the day vs the daily average of the 7 days before
COST_JUMP_FLOOR_USD = 1.0         # no cost-jump alert while that average is at or below this
PASSES_PER_DAY_WARN = 30          # real passes per tenant per day
INSTANT_FAIL_WARN = 5             # passes that failed without work and without a limit hit

THRESHOLDS = {  # name -> (env var, default)
    "context_per_turn": ("USAGE_ALERT_CONTEXT_PER_TURN", CONTEXT_PER_TURN_WARN),
    "cost_jump_factor": ("USAGE_ALERT_COST_JUMP_FACTOR", COST_JUMP_FACTOR),
    "cost_jump_floor": ("USAGE_ALERT_COST_FLOOR_USD", COST_JUMP_FLOOR_USD),
    "passes_per_day": ("USAGE_ALERT_PASSES_PER_DAY", PASSES_PER_DAY_WARN),
    "instant_fails": ("USAGE_ALERT_INSTANT_FAILS", INSTANT_FAIL_WARN),
}


def parse_records(text):
    """Parse a usage.jsonl body into dict records, skipping malformed lines."""
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except (ValueError, TypeError):
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def _add(a, b):
    """Sum treating None/missing as 0, but keep None if neither contributes."""
    if a is None and b is None:
        return None
    return (a or 0) + (b or 0)


def aggregate(tenants, date):
    """tenants: {name: [record, ...]} -> {'per': {name: stats}, 'total': stats}.
    Only records whose `ts` starts with `date` count. stats keys: passes,
    input_tokens, output_tokens, limits."""
    def _blank():
        d = {"passes": 0, "limits": 0}
        for f in TOKEN_FIELDS:
            d[f] = None
        return d

    per = {}
    total = _blank()
    for name in sorted(tenants):
        recs = [r for r in tenants[name] if str(r.get("ts", "")).startswith(date)]
        if not recs:
            continue
        s = _blank()
        s["passes"] = len(recs)
        for r in recs:
            for f in TOKEN_FIELDS:
                s[f] = _add(s[f], r.get(f))
            if r.get("limit"):
                s["limits"] += 1
        per[name] = s
        total["passes"] += s["passes"]
        total["limits"] += s["limits"]
        for f in TOKEN_FIELDS:
            total[f] = _add(total[f], s[f])
    return {"per": per, "total": total}


def _hk(n):
    if n is None:
        return "?"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1000:
        return f"{n / 1000:.0f}k"
    return str(n)


def _input_total(s):
    """Real input volume = non-cached input + cache reads + cache creation.
    None only when every contributing field is missing."""
    parts = [s.get(f) for f in ("input_tokens", "cache_read", "cache_creation")]
    if all(p is None for p in parts):
        return None
    return sum(p or 0 for p in parts)


def _line(name, s):
    flag = f" · {s['limits']} limit-hit{'s' if s['limits'] != 1 else ''}"
    flag += " ⚠️" if s["limits"] else ""
    cached = _add(s.get("cache_read"), s.get("cache_creation"))
    cache_note = f" (cache {_hk(cached)})" if cached else ""
    return (f"{name}: {s['passes']} pass{'es' if s['passes'] != 1 else ''} · "
            f"in {_hk(_input_total(s))}{cache_note} / out {_hk(s['output_tokens'])}{flag}")


def _num(rec, key):
    """A record field as a finite float; 0 when missing, malformed or not finite."""
    v = rec.get(key)
    if isinstance(v, bool):
        return float(v)
    try:
        f = float(v)
    except (TypeError, ValueError):
        return 0.0
    return f if math.isfinite(f) else 0.0


def thresholds(env=None):
    """{name: value} from THRESHOLDS, each overridden by its env var when that
    parses as a finite number >= 0. A bad value falls back to the default."""
    env = os.environ if env is None else env
    out = {}
    for name, (var, default) in THRESHOLDS.items():
        out[name] = default
        raw = env.get(var)
        if raw is None or not str(raw).strip():
            continue
        try:
            val = float(str(raw).strip())
        except ValueError:
            continue
        if math.isfinite(val) and val >= 0:
            out[name] = val
    return out


def _real(rec):
    """A pass that actually ran a model (not an instant limit/auth failure)."""
    return _num(rec, "num_turns") > 1 or _num(rec, "output_tokens") > 0


def _day(rec):
    return str(rec.get("ts", ""))[:10]


def _prior_days(date):
    """The 7 dates before `date` (not including it), or [] if `date` is malformed."""
    try:
        d = datetime.date.fromisoformat(date)
    except (TypeError, ValueError):
        return []
    return [(d - datetime.timedelta(days=i)).isoformat() for i in range(1, 8)]


def _tenant_alerts(name, recs, date, t):
    out = []
    today = [r for r in recs if _day(r) == date]
    if not today:
        return out
    real = [r for r in today if _real(r)]

    if real:
        ctx = statistics.median(
            (_num(r, "cache_read") + _num(r, "cache_creation")) / max(_num(r, "num_turns"), 1)
            for r in real)
        if ctx > t["context_per_turn"]:
            out.append(f"⚠️ {name}: context is {ctx / 1000:.0f}K tokens per turn "
                       f"(healthy is about 50K; alert above {t['context_per_turn'] / 1000:.0f}K)")

    prior = set(_prior_days(date))
    if prior:
        cost = sum(_num(r, "total_cost_usd") for r in today)
        avg = sum(_num(r, "total_cost_usd") for r in recs if _day(r) in prior) / 7.0
        if avg > t["cost_jump_floor"] and cost > t["cost_jump_factor"] * avg:
            out.append(f"⚠️ {name}: estimated cost ${cost:.0f} is {cost / avg:.1f}x the "
                       f"prior week's daily average of ${avg:.0f} "
                       f"(alert above {t['cost_jump_factor']:g}x)")

    if len(real) > t["passes_per_day"]:
        out.append(f"⚠️ {name}: {len(real)} real passes "
                   f"(alert above {t['passes_per_day']:g} a day)")

    instant = [r for r in today
               if _num(r, "rc") != 0 and not _real(r) and not r.get("limit")]
    if instant and len(instant) >= t["instant_fails"]:
        said, n = collections.Counter(
            str(r.get("error") or "no error text recorded")[:120] for r in instant
        ).most_common(1)[0]
        out.append(f"⚠️ {name}: {len(instant)} passes failed instantly, not as a limit hit "
                   f"(healthy is 0). Most common: {said} (x{n})")

    limits = [r for r in today if r.get("limit")]
    if limits:
        last = limits[-1]
        # Old records can carry stray text after the hint, or the bare word
        # "reset": keep only a short, clean hint.
        hint = str(last.get("reset") or "").split("`")[0].split("\n")[0].strip()[:50]
        reset = f" — {hint}" if len(hint.split()) > 1 else ""
        out.append(f"⚠️ {name}: {len(limits)} pass{'es' if len(limits) != 1 else ''} hit a "
                   f"Claude {last.get('kind') or 'usage'} limit{reset}")
    return out


def alerts(tenants, date, env=None):
    """Alert lines for `date`, ordered by tenant. Never raises: a tenant whose
    records cannot be judged yields no alert rather than breaking the summary."""
    t = thresholds(env)
    out = []
    for name in sorted(tenants):
        try:
            recs = [r for r in tenants[name] if isinstance(r, dict)]
            out.extend(_tenant_alerts(name, recs, date, t))
        except Exception:  # usage tracking must never break the orchestrator
            continue
    return out


def render(agg, date, alert_lines=None):
    """Build the summary string, or '' when nothing ran that day. Alert lines,
    when given, go first; without them the output is the plain summary."""
    if not agg["per"]:
        return ""
    lines = list(alert_lines or [])
    if lines:
        lines.append("")
    lines.append(f"📊 Agent usage — {date}")
    for name in agg["per"]:
        lines.append(_line(name, agg["per"][name]))
    lines.append(_line("Total", agg["total"]))
    return "\n".join(lines)


def collect(state_root):
    """{tenant_name: [records]} from <state_root>/*/usage.jsonl."""
    tenants = {}
    for path in sorted(glob.glob(os.path.join(state_root, "*", "usage.jsonl"))):
        name = os.path.basename(os.path.dirname(path))
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                tenants[name] = parse_records(fh.read())
        except OSError:
            continue
    return tenants


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--state-root", required=True)
    ap.add_argument("--date", required=True, help="YYYY-MM-DD")
    args = ap.parse_args(argv)
    tenants = collect(args.state_root)
    summary = render(aggregate(tenants, args.date), args.date, alerts(tenants, args.date))
    if summary:
        print(summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())
