#!/usr/bin/env python3
"""Unit tests for usage-parse.py + usage-rollup.py. Stdlib only:
    python3 skills/ticket-loop/test_usage.py
"""

import importlib.util
import json
import os
import tempfile
import unittest


def _load(name, filename):
    path = os.path.join(os.path.dirname(__file__), filename)
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


up = _load("usage_parse", "usage-parse.py")
ur = _load("usage_rollup", "usage-rollup.py")


class ParseResult(unittest.TestCase):
    def test_valid_json_extracts_result_and_usage(self):
        obj = {"result": "Pass summary here.", "num_turns": 4,
               "duration_ms": 12000, "total_cost_usd": 0,
               "usage": {"input_tokens": 3571, "output_tokens": 727,
                         "cache_read_input_tokens": 6656,
                         "cache_creation_input_tokens": 0}}
        result, usage = up.parse_result(json.dumps(obj))
        self.assertEqual(result, "Pass summary here.")
        self.assertEqual(usage["input_tokens"], 3571)
        self.assertEqual(usage["output_tokens"], 727)
        self.assertEqual(usage["cache_read"], 6656)
        self.assertEqual(usage["num_turns"], 4)

    def test_non_json_falls_back_to_raw(self):
        result, usage = up.parse_result("You've hit your session limit\n")
        self.assertIn("session limit", result)
        self.assertEqual(usage, {})

    def test_empty(self):
        self.assertEqual(up.parse_result("   "), ("", {}))

    def test_json_without_usage_yields_none_tokens(self):
        result, usage = up.parse_result(json.dumps({"result": "ok"}))
        self.assertEqual(result, "ok")
        self.assertIsNone(usage["input_tokens"])


class DetectLimit(unittest.TestCase):
    def test_real_outage_wording(self):
        # The exact 2.1.210 outage line.
        hit, kind, reset = up.detect_limit(
            "You've hit your session limit · resets 2pm (Asia/Kolkata)")
        self.assertTrue(hit)
        self.assertEqual(kind, "session")
        self.assertIn("2pm", reset)

    def test_bare_session_limit(self):
        hit, kind, _ = up.detect_limit("Error: session limit reached, try later")
        self.assertTrue(hit)
        self.assertEqual(kind, "session")

    def test_limit_resets_phrasing(self):
        hit, kind, reset = up.detect_limit("your limit resets at 14:00 UTC")
        self.assertTrue(hit)
        self.assertEqual(kind, "session")
        self.assertIn("14:00", reset)

    def test_real_weekly_limit_wording(self):
        # Seen on the box 2026-12-17/18: recorded as limit=false for two days.
        hit, kind, reset = up.detect_limit(
            "You've hit your weekly limit · resets 5:30pm (Asia/Kolkata)")
        self.assertTrue(hit)
        self.assertEqual(kind, "session")           # resets on its own, unlike a spend cap
        self.assertIn("5:30pm", reset)
        hit, _, reset = up.detect_limit(
            "You've hit your weekly limit · resets Dec 18, 5:30pm (Asia/Kolkata)")
        self.assertTrue(hit)
        self.assertIn("Dec 18", reset)

    def test_normal_output_is_not_a_limit(self):
        hit, kind, reset = up.detect_limit("Pass complete. Opened PR #12. All green.")
        self.assertFalse(hit)
        self.assertEqual(kind, "")
        self.assertEqual(reset, "")

    def test_real_spend_limit_wording(self):
        # The exact 2026-08-18 outage line: an org spend cap, not a session limit.
        hit, kind, reset = up.detect_limit(
            "You've hit your org's monthly spend limit · ask your admin to "
            "raise it at claude.ai/settings/usage?from=cc_cli_limit_message")
        self.assertTrue(hit)
        self.assertEqual(kind, "spend")
        self.assertEqual(reset, "")

    def test_spend_beats_session_when_both_words_present(self):
        hit, kind, _ = up.detect_limit(
            "usage limit: you've hit your monthly spend limit")
        self.assertTrue(hit)
        self.assertEqual(kind, "spend")


class BuildRecord(unittest.TestCase):
    def test_shape(self):
        usage = {"input_tokens": 10, "output_tokens": 5, "cache_read": None,
                 "cache_creation": None, "num_turns": 1, "duration_ms": 900,
                 "total_cost_usd": 0}
        rec = up.build_record("paytunes", 1, usage, True, "resets 2pm", "2026-07-15T10:00:00")
        self.assertEqual(rec["tenant"], "paytunes")
        self.assertEqual(rec["rc"], 1)
        self.assertTrue(rec["limit"])
        self.assertEqual(rec["reset"], "resets 2pm")
        self.assertEqual(rec["input_tokens"], 10)

    def test_kind_recorded_only_on_limit(self):
        usage = {"input_tokens": None, "output_tokens": None, "cache_read": None,
                 "cache_creation": None, "num_turns": None, "duration_ms": None,
                 "total_cost_usd": None}
        rec = up.build_record("t", 1, usage, True, "", "2026-08-18T10:24:00",
                              kind="spend")
        self.assertEqual(rec["kind"], "spend")
        rec = up.build_record("t", 0, usage, False, "", "2026-08-18T10:24:00",
                              kind="")
        self.assertNotIn("kind", rec)


class ErrorText(unittest.TestCase):
    def test_empty_on_success(self):
        self.assertEqual(up.error_text(0, "all good", "{}", "noise"), "")

    def test_prefers_envelope_result(self):
        # A failed pass can still print a JSON envelope: its `.result` is the cause.
        self.assertEqual(up.error_text(1, "You've hit your weekly limit", '{"result": "x"}', ""),
                         "You've hit your weekly limit")

    def test_falls_back_to_stderr_then_stdout(self):
        self.assertEqual(up.error_text(1, "", "", "boom\n  on stderr\n"), "boom on stderr")
        # non-JSON stdout: parse_result returns the raw text AS the result
        self.assertEqual(up.error_text(1, "plain failure", "plain failure", ""), "plain failure")

    def test_truncated_and_masked(self):
        got = up.error_text(1, "", "", "bad key sk-ant-abc123DEF_456 " + "x" * 500)
        self.assertEqual(len(got), up.ERROR_MAX)
        self.assertIn("[redacted]", got)
        self.assertNotIn("abc123", got)

    def test_recorded_only_when_present(self):
        usage = {k: None for k in ("input_tokens", "output_tokens", "cache_read",
                                   "cache_creation", "num_turns", "duration_ms", "total_cost_usd")}
        self.assertNotIn("error", up.build_record("t", 0, usage, False, "", "2026-12-19T10:00:00"))
        rec = up.build_record("t", 1, usage, False, "", "2026-12-19T10:00:00", error="nope")
        self.assertEqual(rec["error"], "nope")


class Rollup(unittest.TestCase):
    def _recs(self, n, date, ins, limit=False):
        return [{"ts": f"{date}T0{i}:00:00", "tenant": "x",
                 "input_tokens": ins, "output_tokens": ins // 4,
                 "limit": limit} for i in range(n)]

    def test_aggregate_filters_by_date_and_sums(self):
        tenants = {
            "niptao": self._recs(3, "2026-07-15", 1000),
            "paytunes": self._recs(2, "2026-07-15", 500, limit=True)
                        + self._recs(1, "2026-07-14", 999),  # other day, excluded
        }
        agg = ur.aggregate(tenants, "2026-07-15")
        self.assertEqual(agg["per"]["niptao"]["passes"], 3)
        self.assertEqual(agg["per"]["niptao"]["input_tokens"], 3000)
        self.assertEqual(agg["per"]["paytunes"]["passes"], 2)
        self.assertEqual(agg["per"]["paytunes"]["limits"], 2)
        self.assertEqual(agg["total"]["passes"], 5)
        self.assertEqual(agg["total"]["input_tokens"], 4000)
        self.assertEqual(agg["total"]["limits"], 2)

    def test_render_has_lines_and_total(self):
        agg = ur.aggregate({"niptao": self._recs(1, "2026-07-15", 2000)}, "2026-07-15")
        out = ur.render(agg, "2026-07-15")
        self.assertIn("📊 Agent usage — 2026-07-15", out)
        self.assertIn("niptao:", out)
        self.assertIn("Total:", out)

    def test_render_empty_when_no_passes(self):
        agg = ur.aggregate({"niptao": self._recs(1, "2026-07-14", 2000)}, "2026-07-15")
        self.assertEqual(ur.render(agg, "2026-07-15"), "")

    def test_collect_reads_state_dirs(self):
        with tempfile.TemporaryDirectory() as root:
            d = os.path.join(root, "paytunes")
            os.makedirs(d)
            with open(os.path.join(d, "usage.jsonl"), "w") as fh:
                fh.write(json.dumps({"ts": "2026-07-15T01:00:00", "tenant": "paytunes",
                                     "input_tokens": 42, "output_tokens": 8}) + "\n")
                fh.write("garbage line — should be skipped\n")
            tenants = ur.collect(root)
            self.assertIn("paytunes", tenants)
            self.assertEqual(len(tenants["paytunes"]), 1)

    def test_cache_tokens_counted_in_input_total(self):
        # The "in 170" bug: a cached agent has tiny input_tokens but millions of
        # cache_read tokens; the digest must report the REAL input, not the delta.
        recs = [{"ts": "2026-07-15T01:00:00", "tenant": "rasa",
                 "input_tokens": 170, "output_tokens": 58000,
                 "cache_read": 4_000_000, "cache_creation": 200_000}]
        agg = ur.aggregate({"rasa": recs}, "2026-07-15")
        s = agg["per"]["rasa"]
        self.assertEqual(ur._input_total(s), 170 + 4_000_000 + 200_000)
        line = ur._line("rasa", s)
        self.assertIn("in 4.2M", line)      # real input total, not "in 170"
        self.assertIn("cache 4.2M", line)   # cache made visible
        self.assertNotIn("in 170", line)


DAY = "2026-12-18"


def _pass(date=DAY, hour=1, turns=20, ctx=50_000, cost=1.0, **extra):
    """A real pass: `turns` turns at `ctx` context tokens per turn."""
    rec = {"ts": f"{date}T{hour:02d}:00:00", "tenant": "t", "rc": 0, "limit": False,
           "input_tokens": 100, "output_tokens": 5000,
           "cache_read": ctx * turns, "cache_creation": 0,
           "num_turns": turns, "total_cost_usd": cost}
    rec.update(extra)
    return rec


def _fail(date=DAY, hour=1, **extra):
    """A pass that failed before any work: one turn, zero tokens."""
    rec = {"ts": f"{date}T{hour:02d}:00:00", "tenant": "t", "rc": 1, "limit": False,
           "input_tokens": 0, "output_tokens": 0, "cache_read": 0, "cache_creation": 0,
           "num_turns": 1, "total_cost_usd": 0}
    rec.update(extra)
    return rec


def _prior_week(daily_cost, date=DAY):
    d = ur.datetime.date.fromisoformat(date)
    return [_pass(date=(d - ur.datetime.timedelta(days=i)).isoformat(), cost=daily_cost)
            for i in range(1, 8)]


class Alerts(unittest.TestCase):
    def _alerts(self, recs, env=None):
        return ur.alerts({"x": recs}, DAY, env=env or {})

    def test_healthy_day_has_no_alert_and_output_is_unchanged(self):
        tenants = {"x": _prior_week(5) + [_pass(hour=h) for h in range(10)]}
        agg = ur.aggregate(tenants, DAY)
        self.assertEqual(ur.alerts(tenants, DAY, env={}), [])
        self.assertEqual(ur.render(agg, DAY, ur.alerts(tenants, DAY, env={})),
                         ur.render(agg, DAY))
        self.assertTrue(ur.render(agg, DAY).startswith("📊 Agent usage"))

    def test_context_per_turn_threshold(self):
        self.assertEqual(self._alerts([_pass(ctx=120_000)]), [])
        got = self._alerts([_pass(ctx=120_001)])
        self.assertEqual(len(got), 1)
        self.assertIn("x: context is 120K tokens per turn", got[0])
        self.assertIn("healthy is about 50K", got[0])

    def test_context_ignores_instant_failures(self):
        # A failed pass has 1 turn and no tokens: it must not drag the median.
        self.assertEqual(self._alerts([_pass(ctx=50_000)] + [_fail(rc=0)] * 3), [])

    def test_cost_jump_threshold(self):
        prior = _prior_week(10)                     # $10/day average
        self.assertEqual(self._alerts(prior + [_pass(cost=20)]), [])
        got = self._alerts(prior + [_pass(cost=20.5)])
        self.assertEqual(len(got), 1)
        self.assertIn("estimated cost $20 is 2.0x the prior week's daily average of $10", got[0])

    def test_cost_jump_floor_skips_near_idle_tenant(self):
        # Prior average $1/day (at the floor): 50x is noise, not a regression.
        self.assertEqual(self._alerts(_prior_week(1) + [_pass(cost=50)]), [])

    def test_prior_week_is_the_seven_days_before_not_including_the_date(self):
        d = ur.datetime.date.fromisoformat(DAY)
        far = (d - ur.datetime.timedelta(days=8)).isoformat()
        # The report date's own cost must not raise the baseline; day 8 must not count.
        recs = _prior_week(10) + [_pass(date=far, cost=10_000)] + [_pass(cost=30)]
        got = self._alerts(recs)
        self.assertEqual(len(got), 1)
        self.assertIn("average of $10", got[0])
        self.assertEqual(ur._prior_days(DAY)[0], "2026-12-17")
        self.assertEqual(ur._prior_days(DAY)[-1], "2026-12-11")
        self.assertNotIn(DAY, ur._prior_days(DAY))

    def test_pass_count_threshold(self):
        self.assertEqual(self._alerts([_pass(hour=h % 24) for h in range(30)]), [])
        got = self._alerts([_pass(hour=h % 24) for h in range(31)])
        self.assertEqual(got, ["⚠️ x: 31 real passes (alert above 30 a day)"])

    def test_instant_failure_threshold_quotes_the_error(self):
        err = "You've hit your weekly limit · resets 5:30pm (Asia/Kolkata)"
        self.assertEqual(self._alerts([_fail(error=err)] * 4), [])
        got = self._alerts([_fail(error=err)] * 4 + [_fail(error="other")])
        self.assertEqual(len(got), 1)
        self.assertIn("x: 5 passes failed instantly", got[0])
        self.assertIn(f"Most common: {err} (x4)", got[0])

    def test_instant_failures_recorded_as_limit_are_not_counted_twice(self):
        got = self._alerts([_fail(limit=True, kind="session", reset="resets 2pm")] * 6)
        self.assertEqual(got, ["⚠️ x: 6 passes hit a Claude session limit — resets 2pm"])


    def test_limit_reset_hint_is_cleaned(self):
        # Real old records: stray text after a backtick, or the bare word "reset".
        junk = "resets 5:30pm (Asia/Kolkata)` — so 11-18 and 11-19 got no digest a"
        for reset, want in ((junk, " — resets 5:30pm (Asia/Kolkata)"), ("reset", ""), (None, "")):
            recs = {"x": [{"ts": "2026-12-18T10:00:00", "rc": 1, "limit": True,
                           "kind": "session", "reset": reset, "num_turns": 1}]}
            got = ur.alerts(recs, "2026-12-18")
            self.assertEqual(got, ["⚠️ x: 1 pass hit a Claude session limit" + want])
    def test_limit_hit_fires_on_one(self):
        got = self._alerts([_pass(), _fail(limit=True)])
        self.assertEqual(got, ["⚠️ x: 1 pass hit a Claude usage limit"])

    def test_env_override(self):
        recs = [_pass(hour=h) for h in range(5)]
        self.assertEqual(self._alerts(recs), [])
        got = self._alerts(recs, env={"USAGE_ALERT_PASSES_PER_DAY": "4"})
        self.assertEqual(got, ["⚠️ x: 5 real passes (alert above 4 a day)"])
        got = self._alerts([_pass(ctx=60_000)], env={"USAGE_ALERT_CONTEXT_PER_TURN": "55000"})
        self.assertEqual(len(got), 1)

    def test_bad_env_value_falls_back_to_default(self):
        for bad in ("abc", "", "-3", "nan", "inf"):
            t = ur.thresholds({"USAGE_ALERT_PASSES_PER_DAY": bad})
            self.assertEqual(t["passes_per_day"], ur.PASSES_PER_DAY_WARN, bad)

    def test_alerts_go_first(self):
        tenants = {"x": [_pass(ctx=300_000)]}
        out = ur.render(ur.aggregate(tenants, DAY), DAY, ur.alerts(tenants, DAY, env={}))
        lines = out.split("\n")
        self.assertTrue(lines[0].startswith("⚠️ x: context is 300K"))
        self.assertEqual(lines[1], "")
        self.assertEqual(lines[2], f"📊 Agent usage — {DAY}")

    def test_malformed_records_do_not_crash(self):
        recs = [
            {"ts": f"{DAY}T01:00:00"},                                   # nothing else
            {"ts": f"{DAY}T02:00:00", "num_turns": "lots", "rc": "x",
             "total_cost_usd": "free", "cache_read": None, "error": 42},
            {"ts": f"{DAY}T03:00:00", "num_turns": 0, "output_tokens": 10},  # zero turns
            {"ts": None, "num_turns": 9},
            {"num_turns": float("nan"), "total_cost_usd": float("inf")},
            "not a dict",
            {"ts": f"{DAY}T04:00:00", "limit": True, "kind": None, "reset": None},
        ]
        got = ur.alerts({"x": recs, "y": "not a list", "z": None}, DAY, env={})
        self.assertEqual(got, ["⚠️ x: 1 pass hit a Claude usage limit"])
        self.assertEqual(ur.alerts({"x": recs}, "not-a-date", env={}), [])

    def test_main_end_to_end(self):
        import contextlib
        import io
        with tempfile.TemporaryDirectory() as root:
            d = os.path.join(root, "x")
            os.makedirs(d)
            with open(os.path.join(d, "usage.jsonl"), "w") as fh:
                for r in [_pass(ctx=300_000)]:
                    fh.write(json.dumps(r) + "\n")
                fh.write("{broken\n")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.assertEqual(ur.main(["--state-root", root, "--date", DAY]), 0)
            self.assertTrue(buf.getvalue().startswith("⚠️ x: context is 300K"))


if __name__ == "__main__":
    unittest.main()
