#!/usr/bin/env python3
"""Offline unittests for nt-health.py — the collector against a fake box root,
and the analysis against synthetic data. No ssh, no docker.

Run: python3 scripts/test_nt_health.py
"""

import datetime
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("nt_health", HERE / "nt-health.py")
nh = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(nh)

NOW = datetime.datetime(2026, 12, 19, 15, 0, 0)


def rec(hours_ago, turns=20, ctx=50_000, cost=1.0, rc=0, **extra):
    r = {"ts": (NOW - datetime.timedelta(hours=hours_ago)).isoformat(timespec="seconds"),
         "rc": rc, "limit": False, "num_turns": turns, "duration_ms": 1000,
         "output_tokens": 1000 if turns > 1 else 0,
         "cache_read": ctx * turns, "cache_creation": 0, "total_cost_usd": cost}
    r.update(extra)
    return r


def box(tenants=None, **over):
    data = {"container": "dw-orchestrator", "container_status": "running",
            "container_started": "2026-12-19T09:28:57Z", "container_image": "dw-agent:x",
            "now": NOW.isoformat(timespec="seconds"), "root": "/home/agent", "errors": [],
            "image": {"version": "1.0.0", "files": {"orch.py": True, "sweep-worktrees.sh": True}},
            "scheduler": {}, "memory": [], "orch_log": [], "disk_free_pct": 60.0,
            "tenants": tenants or {}}
    data.update(over)
    return data


def tenant(usage, questions=0, fingerprint=True, **log):
    return {"usage": usage, "questions": questions, "fingerprint": fingerprint, "log": log}


def levels(findings, area=None):
    return [(l, m) for l, a, m in findings if area is None or a == area]


def has(findings, level, text):
    return any(l == level and text in m for l, _, m in findings)


class TestAnalyze(unittest.TestCase):
    def test_healthy_box_is_all_clear(self):
        data = box({"acme": tenant([rec(h) for h in (1, 5, 9)])},
                   scheduler={"acme": {"last_outcome": "productive", "error_streak": 0}},
                   orch_log=["pre-check acme: queue depth 2 — running pass"])
        f = nh.analyze(data, expect_version="1.0.0")
        self.assertEqual(nh.exit_code(f), 0, f)
        self.assertIn("All clear.", nh.render(f))

    def test_container_down_is_the_only_finding(self):
        f = nh.analyze(box(container_status="exited"))
        self.assertEqual(len(f), 1)
        self.assertEqual(nh.exit_code(f), 2)

    def test_bloated_context_and_long_idle_passes(self):
        data = box({"hq": tenant([rec(h, turns=70, ctx=300_000, cost=15) for h in range(1, 20)])},
                   scheduler={"hq": {"last_outcome": "waiting"}})
        f = nh.analyze(data)
        self.assertTrue(has(f, nh.WARN, "300K tokens per turn"), f)
        self.assertTrue(has(f, nh.WARN, "median of 70 turns"), f)

    def test_many_turns_are_fine_when_the_pass_is_productive(self):
        data = box({"hq": tenant([rec(2, turns=70, ctx=60_000)])},
                   scheduler={"hq": {"last_outcome": "productive"}})
        self.assertFalse(has(nh.analyze(data), nh.WARN, "do nothing"))

    def test_limit_hit_is_a_failure_and_names_the_reset(self):
        hit = rec(1, turns=1, cost=0, rc=1, limit=True, kind="session", reset="resets 5:30pm (Asia/Kolkata)")
        f = nh.analyze(box({"hq": tenant([hit])}))
        self.assertTrue(has(f, nh.FAIL, "Claude session limit"), f)
        self.assertTrue(has(f, nh.FAIL, "resets 5:30pm"), f)

    def test_a_limit_hit_that_passes_have_recovered_from_is_only_a_warning(self):
        hit = rec(20, turns=1, cost=0, rc=1, limit=True, kind="session")
        f = nh.analyze(box({"hq": tenant([hit, rec(2), rec(1)])}))
        self.assertTrue(has(f, nh.WARN, "passes have run since"), f)
        self.assertFalse(has(f, nh.FAIL, "limit"), f)

    def test_checks_left_out_is_a_note_not_a_failure(self):
        data = box({"a": tenant([rec(1)])}, orch_log=[
            "work-fingerprint pubx-hq: note: checks left out of the fingerprint for /x (gh refused them: …)"])
        f = nh.analyze(data)
        self.assertTrue(has(f, nh.INFO, "computed without check results"), f)
        self.assertFalse(has(f, nh.WARN, "work fingerprint failing"), f)

    def test_unexplained_instant_failures_quote_the_error(self):
        fails = [rec(h, turns=1, cost=0, rc=1, error="You've hit your weekly limit") for h in range(1, 8)]
        f = nh.analyze(box({"hq": tenant(fails)}))
        self.assertTrue(has(f, nh.WARN, "7 passes failed instantly"), f)
        self.assertTrue(has(f, nh.WARN, "weekly limit"), f)

    def test_fingerprint_failure_in_the_log(self):
        data = box({"a": tenant([rec(1)])},
                   orch_log=["work-fingerprint a: error: gh pr list failed … Resource not accessible"])
        self.assertTrue(has(nh.analyze(data), nh.WARN, "work fingerprint failing"))

    def test_noop_pass_without_a_stored_fingerprint(self):
        data = box({"a": tenant([rec(1)], fingerprint=False)}, scheduler={"a": {"last_outcome": "waiting"}})
        self.assertTrue(has(nh.analyze(data), nh.WARN, "no noop-fingerprint"))

    def test_skips_are_counted_from_the_log(self):
        log = ["pre-check a: queue depth 3 but unchanged since the last no-op pass, no pending messages — skipping pass"] * 4
        f = nh.analyze(box({"a": tenant([rec(1)])}, orch_log=log))
        self.assertTrue(has(f, nh.INFO, "4 skipped unchanged"), f)

    def test_version_drift_questions_memory_image_disk_streak(self):
        data = box({"a": tenant([rec(1)], questions=1041, sweep_missing=3)},
                   scheduler={"a": {"last_outcome": "error", "error_streak": 4, "parked_until": None}},
                   memory=[{"project": "-home-agent-a", "files": 440, "bytes": 900_000, "newest": "x"}],
                   image={"version": "0.9.0", "files": {"sweep-worktrees.sh": False, "orch.py": True}},
                   disk_free_pct=4.0)
        f = nh.analyze(data, expect_version="1.0.0")
        self.assertTrue(has(f, nh.WARN, "box runs 0.9.0, this checkout is 1.0.0"), f)
        self.assertTrue(has(f, nh.WARN, "1041 open questions"), f)
        self.assertTrue(has(f, nh.WARN, "440 auto-memory file(s)"), f)
        self.assertTrue(has(f, nh.FAIL, "missing from /opt/dev-workflow/bin: sweep-worktrees.sh"), f)
        self.assertTrue(has(f, nh.FAIL, "4 failed passes in a row"), f)
        self.assertTrue(has(f, nh.FAIL, "4.0% free"), f)
        self.assertTrue(has(f, nh.WARN, "could not find sweep-worktrees.sh"), f)
        self.assertEqual(nh.exit_code(f), 2)

    def test_cost_jump_against_the_prior_week(self):
        usage = [rec(h, cost=1) for h in range(30, 190, 8)] + [rec(h, cost=10) for h in range(1, 20)]
        self.assertTrue(has(nh.analyze(box({"a": tenant(usage)})), nh.WARN, "the prior week's daily average"))

    def test_small_memory_is_only_reported(self):
        data = box(memory=[{"project": "p", "files": 2, "bytes": 1331, "newest": "x"}])
        f = nh.analyze(data)
        self.assertTrue(has(f, nh.INFO, "2 auto-memory file(s)"), f)
        self.assertEqual(nh.exit_code(f), 0)

    def test_after_a_restart_the_current_image_is_judged_not_the_old_one(self):
        # 23h of bloated passes on the old image, then a restart 60 min ago and two lean passes.
        old = [rec(h, turns=70, ctx=300_000, cost=15) for h in range(2, 24)]
        new = [rec(0.6, turns=25, ctx=45_000, cost=1), rec(0.2, turns=28, ctx=50_000, cost=1.5)]
        data = box({"hq": tenant(old + new)}, scheduler={"hq": {"last_outcome": "dry"}},
                   now_utc=NOW.isoformat(), container_started="2026-12-19T14:00:00.5Z")
        f = nh.analyze(data)
        self.assertTrue(has(f, nh.INFO, "since restart: 2 passes, median 26 turns"), f)
        self.assertFalse(has(f, nh.WARN, "tokens per turn"), f)
        self.assertFalse(has(f, nh.WARN, "do nothing take"), f)
        self.assertTrue(has(f, nh.INFO, "restarted 60 min ago"), f)

    def test_no_fingerprint_is_not_a_warning_before_the_first_pass_finishes(self):
        data = box({"hq": tenant([rec(3)], fingerprint=False)}, scheduler={"hq": {"last_outcome": "dry"}},
                   now_utc=NOW.isoformat(), container_started="2026-12-19T14:50:00Z")
        f = nh.analyze(data)
        self.assertFalse(has(f, nh.WARN, "no noop-fingerprint"), f)
        self.assertTrue(has(f, nh.INFO, "no pass has finished since the restart"), f)
        self.assertTrue(has(f, nh.INFO, "too soon to judge the skip"), f)

    def test_paused_tenant_is_quiet(self):
        f = nh.analyze(box({"rasa": tenant([])}))
        self.assertTrue(has(f, nh.INFO, "no passes in the last 24h"))
        self.assertEqual(nh.exit_code(f), 0)


class TestCollector(unittest.TestCase):
    def test_reads_a_fake_box_and_never_the_env_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sd = root / "state" / "acme"
            (sd / "logs").mkdir(parents=True)
            # The pass writes LOCAL time; pretend the tenant runs at UTC+5:30.
            utc_now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
            now = utc_now + datetime.timedelta(hours=5, minutes=30)
            fresh = {"ts": now.isoformat(timespec="seconds"), "rc": 0, "num_turns": 9, "total_cost_usd": 1}
            old = dict(fresh, ts="2020-01-01T00:00:00")
            (sd / "usage.jsonl").write_text(json.dumps(old) + "\n" + json.dumps(fresh) + "\nnot json\n")
            (sd / "state.json").write_text(json.dumps({"questions": {"A-1": {}, "A-2": {}}}))
            (sd / "noop-fingerprint").write_text("abc\n")
            (sd / "logs" / "ticket-loop-cron.log").write_text(
                "a note: sweep-worktrees.sh not found at /opt — skipping sweep\n"      # an OLD pass
                "b === /ticket-loop  — start (HEAD a) ===\n" + "filler\n" * 20 +
                "x note: sweep-worktrees.sh not found at /opt — skipping sweep\n"      # the latest pass
                "y === /ticket-loop  — start (HEAD a) ===\n")
            (root / "orch").mkdir()
            (root / "orch" / "orch-state.json").write_text(json.dumps({"projects": {"acme": {"error_streak": 0}}}))
            mem = root / ".claude" / "projects" / "-home-agent-acme" / "memory"
            mem.mkdir(parents=True)
            (mem / "MEMORY.md").write_text("x" * 145)
            (root / "acme.env").write_text("LINEAR_API_KEY=supersecret-value\n")

            data = nh.run_collector(root, 8)
            t = data["tenants"]["acme"]
            self.assertEqual(len(t["usage"]), 1)                    # the 2020 record is out of window
            self.assertEqual(t["usage"][0]["num_turns"], 9)
            self.assertEqual(t["utc_offset_min"], 330)                # offset measured from the file
            got = datetime.datetime.fromisoformat(t["usage"][0]["ts"])
            self.assertLess(abs((got - utc_now).total_seconds()), 120)  # reported in UTC
            self.assertEqual(t["questions"], 2)
            self.assertTrue(t["fingerprint"])
            self.assertEqual(t["log"]["sweep_missing"], 1)
            self.assertEqual(t["log"]["starts"], 1)
            self.assertEqual(data["scheduler"], {"acme": {"error_streak": 0}})
            self.assertEqual(data["memory"][0]["files"], 1)
            self.assertEqual(data["memory"][0]["bytes"], 145)
            self.assertNotIn("supersecret", json.dumps(data))       # env files are never read
            # ...and the collected data feeds the analysis as-is.
            data.update(container="c", container_status="running", orch_log=[])
            self.assertTrue(nh.analyze(data))

    def test_empty_root_does_not_crash(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = nh.run_collector(Path(tmp), 8)
            self.assertEqual(data["tenants"], {})
            self.assertTrue(data["errors"])                          # scheduler state missing is reported


if __name__ == "__main__":
    unittest.main()
