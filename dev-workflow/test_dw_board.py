#!/usr/bin/env python3
"""Offline unittests for dw-board.py — tracker.project scoping of snapshot,
prune and import. Linear is replaced by an in-memory fake at the one network
seam (`_gql`); nothing here touches the network.

Run: python3 dev-workflow/test_dw_board.py
"""

import contextlib
import importlib.util
import io
import json
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, HERE / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


board = _load("dw_board", "dw-board.py")
qc = _load("queue_count", "queue-count.py")


class _FixedDT(datetime):
    """Pin "now" so the generated header stamp and the prune cutoff are stable."""
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 1, 15, 12, 0, 0, tzinfo=tz)


TEAM = "Personal SS"

CONFIG = """\
tracker:
  provider: linear
  team: Personal SS
  ticket_prefix: PSS
board:
  views: board
  gates: [launch]
"""
CONFIG_GOVI = CONFIG.replace("  ticket_prefix: PSS\n", "  ticket_prefix: PSS\n  project: Govi\n")
CONFIG_DELETE = "  prune:\n    allow_delete: true\n"
# A parent config: repos: present, tracker.project unset (validate.py forbids both).
CONFIG_PARENT = CONFIG + "repos:\n  - { project: Rasa, path: rasa }\n  - { project: Govi, path: govi }\n"


def _issue(ident, title, project, stype, priority=0, label=None, labels=(), milestone=None,
           completed=None, canceled=None):
    return {
        "id": "uuid-" + ident, "identifier": ident, "title": title,
        "priority": priority, "priorityLabel": label,
        "state": {"name": stype, "type": stype},
        "project": {"name": project} if project else None,
        "labels": {"nodes": [{"name": n} for n in labels]},
        "projectMilestone": {"name": milestone} if milestone else None,
        "completedAt": completed, "canceledAt": canceled,
    }


ISSUES = [
    _issue("PSS-1", "Rasa in progress", "Rasa", "started", 2, "High", ["agent"]),
    _issue("PSS-2", "Govi todo", "Govi", "unstarted", 1, "Urgent"),
    _issue("PSS-3", "Govi backlog", "Govi", "backlog"),
    _issue("PSS-4", "Rasa gated", "Rasa", "backlog", 3, "Medium", ["launch"]),
    _issue("PSS-5", "Govi milestone", "Govi", "backlog", 4, "Low", ["launch"], "M1"),
    _issue("PSS-6", "Onboarding stub", None, "unstarted"),
    _issue("PSS-7", "Rasa backlog", "Rasa", "backlog"),
    _issue("PSS-10", "Rasa old done", "Rasa", "completed", completed="2025-11-01T00:00:00.000Z"),
    _issue("PSS-11", "Govi old done", "Govi", "completed", completed="2025-11-02T00:00:00.000Z"),
    _issue("PSS-12", "Govi fresh cancel", "Govi", "canceled", canceled="2026-01-14T00:00:00.000Z"),
    _issue("PSS-13", "Stub old done", None, "completed", completed="2025-11-03T00:00:00.000Z"),
]
PROJECTS = [  # every Project of the team; "Empty" exists but holds no issue
    {"id": "p-rasa", "name": "Rasa", "projectMilestones": {"nodes": []}},
    {"id": "p-govi", "name": "Govi", "projectMilestones": {"nodes": [{"id": "m-1", "name": "M1"}]}},
    {"id": "p-empty", "name": "Empty", "projectMilestones": {"nodes": []}},
]


class FakeLinear:
    """Stands in for `_gql`. Honours the same filters Linear would (team, state
    type, project name — `eq` is case-sensitive). `ignore_project_filter` models
    a server that returns other Projects' issues anyway, to prove the client
    never trusts the query alone before a delete."""

    def __init__(self, ignore_project_filter=False):
        self.ignore_project_filter = ignore_project_filter
        self.issue_filters, self.deleted, self.created = [], [], []

    def __call__(self, key, query, variables):
        if "issueDelete" in query:
            self.deleted.append(variables["id"])
            return {"issueDelete": {"success": True}}
        if "issueCreate" in query:
            self.created.append(variables["input"])
            return {"issueCreate": {"success": True, "issue": {
                "identifier": "PSS-%d" % (100 + len(self.created)), "url": "u"}}}
        if "issueLabels" in query:           # import's name → id resolution
            ok = variables["team"] == TEAM
            return {"teams": {"nodes": [{"id": "t-1", "name": TEAM}] if ok else []},
                    "projects": {"nodes": PROJECTS},
                    "issueLabels": {"nodes": [{"id": "l-launch", "name": "launch"}]}}
        if "issues(" in query:
            flt = variables["filter"]
            self.issue_filters.append(flt)
            return {"issues": {"pageInfo": {"hasNextPage": False, "endCursor": None},
                               "nodes": [i for i in ISSUES if self._match(i, flt)]}}
        if "teams(" in query:                # the "does this Project exist" lookup
            if variables["team"] != TEAM:
                return {"teams": {"nodes": []}}
            hits = [{"id": p["id"]} for p in PROJECTS if p["name"] == variables["project"]]
            return {"teams": {"nodes": [{"id": "t-1", "projects": {"nodes": hits}}]}}
        raise AssertionError("unexpected query: %s" % query)

    def _match(self, issue, flt):
        if flt["team"]["name"]["eq"] != TEAM:
            return False
        st = flt["state"]["type"]
        stype = issue["state"]["type"]
        if "in" in st and stype not in st["in"]:
            return False
        if "nin" in st and stype in st["nin"]:
            return False
        if "project" in flt and not self.ignore_project_filter:
            return (issue["project"] or {}).get("name") == flt["project"]["name"]["eq"]
        return True


class Result:
    def __init__(self, rc, out, err, files, fake):
        self.rc, self.out, self.err, self.files, self.fake = rc, out, err, files, fake


def run(argv, config=CONFIG, fake=None, import_rows=None):
    """Run one dw-board command against the fake board in a temp repo. Returns
    the exit code, stdout/stderr, and the generated views (name → text)."""
    fake = fake or FakeLinear()
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Path(tmp) / "dev-workflow.yml"
        cfg.write_text(config)
        extra = []
        if import_rows is not None:
            f = Path(tmp) / "import.json"
            f.write_text(json.dumps(import_rows))
            extra = [str(f)]
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(board, "_gql", fake), \
                mock.patch.object(board, "datetime", _FixedDT), \
                mock.patch.dict(os.environ, {"LINEAR_API_KEY": "test-key"}), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = board.main(["dw-board", argv[0]] + extra + argv[1:] + ["--config", str(cfg)])
            except SystemExit as exc:
                rc = exc.code
        views = Path(tmp) / "board"
        files = {p.name: p.read_text() for p in sorted(views.glob("*.md"))} if views.is_dir() else {}
        return Result(rc, out.getvalue().replace(tmp, "<tmp>"), err.getvalue(), files, fake)


HEAD = ("<!-- GENERATED by dw-board.py snapshot on 2026-01-15T12:00:00Z — DO NOT EDIT.\n"
        "     Linear (%s) is the source of truth; re-run to refresh. -->\n\n# %s\n\n")
T_TODO = "TODO — active work (In Progress + Todo)"
T_BACKLOG = "BACKLOG — deferred, not yet a forward initiative"
T_V2 = "V2 — forward initiatives (gated / milestone work)"
T_GATE = "GATE — label: launch"

# Captured from dw-board BEFORE it knew about tracker.project. Team-wide mode
# must keep producing exactly this, byte for byte.
TEAM_HEAD = "team Personal SS"
TEAM_WIDE = {
    "todo.md": HEAD % (TEAM_HEAD, T_TODO) + (
        "### Urgent\n- **PSS-2** · Govi — Govi todo\n\n"
        "### High\n- **PSS-1** · Rasa `agent` — Rasa in progress\n"),
    "backlog.md": HEAD % (TEAM_HEAD, T_BACKLOG) + (
        "### Govi\n- **PSS-3** · No priority — Govi backlog\n\n"
        "### Rasa\n- **PSS-7** · No priority — Rasa backlog\n"),
    "v2.md": HEAD % (TEAM_HEAD, T_V2) + (
        "### (no milestone)\n- **PSS-4** · Medium · Rasa `launch` — Rasa gated\n\n"
        "### M1\n- **PSS-5** · Low · Govi `launch` — Govi milestone\n"),
    "launch.md": HEAD % (TEAM_HEAD, T_GATE) + (
        "### Backlog (queued for launch)\n"
        "- **PSS-4** · Medium · Rasa `launch` — Rasa gated\n"
        "- **PSS-5** · Low · Govi `launch` — Govi milestone\n"),
}
TEAM_WIDE_STDOUT = (
    "Wrote board snapshot (6 open issues) to <tmp>/board/:\n"
    "  todo.md        2 issues\n"
    "  backlog.md     2 issues\n"
    "  v2.md          2 issues\n"
    "  launch.md      2 issues (cross-cuts the above — gate label: launch)\n")
TEAM_WIDE_PRUNE = (
    "Linear prune — team=Personal SS  threshold=7d  cutoff=2026-01-08T12:00:00Z\n\n"
    "3 issue(s) eligible for prune (closed > 7d ago):\n\n"
    "ID         STATE      CLOSED                 TITLE\n"
    "PSS-10     completed  2025-11-01T00:00:00.000Z Rasa old done\n"
    "PSS-11     completed  2025-11-02T00:00:00.000Z Govi old done\n"
    "PSS-13     completed  2025-11-03T00:00:00.000Z Stub old done\n\n"
    "REPORT-ONLY — board.prune.allow_delete is false; nothing was deleted.\n"
    "Set board.prune.allow_delete: true (and pass --yes) to actually trash them.\n")

GOVI_HEAD = "team Personal SS, project Govi"
GOVI = {
    "todo.md": HEAD % (GOVI_HEAD, T_TODO) + "### Urgent\n- **PSS-2** — Govi todo\n",
    "backlog.md": HEAD % (GOVI_HEAD, T_BACKLOG) + "- **PSS-3** · No priority — Govi backlog\n",
    "v2.md": HEAD % (GOVI_HEAD, T_V2) + "### M1\n- **PSS-5** · Low `launch` — Govi milestone\n",
    "launch.md": HEAD % (GOVI_HEAD, T_GATE) + (
        "### Backlog (queued for launch)\n- **PSS-5** · Low `launch` — Govi milestone\n"),
}
RASA_IDS = ("PSS-1", "PSS-4", "PSS-7", "PSS-10")
GOVI_IDS = ("PSS-2", "PSS-3", "PSS-5", "PSS-11")


class TestSnapshotTeamWide(unittest.TestCase):
    def test_unset_project_is_byte_identical(self):
        r = run(["snapshot"])
        self.assertEqual(r.rc, 0)
        self.assertEqual(r.files, TEAM_WIDE)
        self.assertEqual(r.out, TEAM_WIDE_STDOUT)
        self.assertEqual(r.err, "")
        # ...and so is the query: no project clause, no extra lookup.
        self.assertEqual(r.fake.issue_filters, [
            {"team": {"name": {"eq": TEAM}}, "state": {"type": {"nin": ["completed", "canceled"]}}}])

    def test_parent_config_stays_team_wide(self):
        r = run(["snapshot"], config=CONFIG_PARENT)
        self.assertEqual(r.rc, 0)
        self.assertEqual(r.files, TEAM_WIDE)
        self.assertNotIn("project", r.fake.issue_filters[0])


class TestSnapshotScoped(unittest.TestCase):
    def test_set_project_lists_only_that_project(self):
        r = run(["snapshot"], config=CONFIG_GOVI)
        self.assertEqual(r.rc, 0)
        self.assertEqual(r.files, GOVI)
        text = "".join(r.files.values())
        for ident in RASA_IDS:
            self.assertNotIn(ident, text)
        self.assertIn("3 open issues in project Govi", r.out)

    def test_filter_is_in_the_query_and_matches_queue_count(self):
        r = run(["snapshot"], config=CONFIG_GOVI)
        flt = r.fake.issue_filters[0]
        want = qc.build_payload(TEAM, "agent", ["Todo"], project="Govi")["variables"]["filter"]
        self.assertEqual(flt["project"], want["project"])
        self.assertEqual(flt["team"], want["team"])

    def test_match_is_case_sensitive_like_queue_count(self):
        r = run(["snapshot", "--project", "govi"])
        self.assertEqual(r.rc, 1)
        self.assertIn("project 'govi' not found in team 'Personal SS'", r.err)

    def test_project_flag_overrides_config(self):
        r = run(["snapshot", "--project", "Rasa"], config=CONFIG_GOVI)
        self.assertEqual(r.rc, 0)
        text = "".join(r.files.values())
        self.assertIn("team Personal SS, project Rasa", text)
        for ident in ("PSS-1", "PSS-4", "PSS-7"):
            self.assertIn(ident, text)
        for ident in GOVI_IDS:
            self.assertNotIn(ident, text)

    def test_project_flag_scopes_an_unscoped_repo(self):
        self.assertEqual(run(["snapshot", "--project", "Govi"]).files, GOVI)

    def test_all_projects_overrides_config_and_flag(self):
        for argv in (["snapshot", "--all-projects"],
                     ["snapshot", "--all-projects", "--project", "Rasa"]):
            r = run(argv, config=CONFIG_GOVI)
            self.assertEqual(r.rc, 0)
            self.assertEqual(r.files, TEAM_WIDE)
            self.assertEqual(r.out, TEAM_WIDE_STDOUT)

    def test_unknown_project_is_an_error_not_an_empty_board(self):
        r = run(["snapshot"], config=CONFIG_GOVI.replace("project: Govi", "project: Nope"))
        self.assertEqual(r.rc, 1)
        self.assertIn("ERROR: project 'Nope' not found in team 'Personal SS'", r.err)
        self.assertEqual(r.files, {})           # nothing written

    def test_empty_project_writes_empty_views(self):
        r = run(["snapshot", "--project", "Empty"])
        self.assertEqual(r.rc, 0)
        self.assertEqual(r.err, "")
        head = "team Personal SS, project Empty"
        self.assertEqual(r.files, {
            "todo.md": HEAD % (head, T_TODO) + "_(nothing active)_\n",
            "backlog.md": HEAD % (head, T_BACKLOG) + "_(empty)_\n",
            "v2.md": HEAD % (head, T_V2) + "_(empty)_\n",
            "launch.md": HEAD % (head, T_GATE) + "_(nothing labeled launch)_\n",
        })

    def test_other_projects_dropped_even_if_server_ignores_filter(self):
        r = run(["snapshot"], config=CONFIG_GOVI, fake=FakeLinear(ignore_project_filter=True))
        self.assertEqual(r.files, GOVI)


class TestPrune(unittest.TestCase):
    def test_team_wide_unchanged(self):
        r = run(["prune"])
        self.assertEqual(r.rc, 0)
        self.assertEqual(r.out, TEAM_WIDE_PRUNE)
        self.assertNotIn("project", r.fake.issue_filters[0])

    def test_scoped_reports_only_own_project(self):
        r = run(["prune"], config=CONFIG_GOVI)
        self.assertEqual(r.rc, 0)
        self.assertIn("team=Personal SS  project=Govi", r.out)
        self.assertIn("1 issue(s) eligible", r.out)
        self.assertIn("PSS-11", r.out)
        for ident in ("PSS-10", "PSS-13"):
            self.assertNotIn(ident, r.out)
        self.assertEqual(r.fake.issue_filters[0]["project"], {"name": {"eq": "Govi"}})

    def test_scoped_delete_never_trashes_another_project(self):
        # Even against a server that hands back every Project's issues.
        for fake in (FakeLinear(), FakeLinear(ignore_project_filter=True)):
            r = run(["prune", "--yes"], config=CONFIG_GOVI + CONFIG_DELETE, fake=fake)
            self.assertEqual(r.rc, 0)
            self.assertEqual(fake.deleted, ["uuid-PSS-11"])
            self.assertNotIn("PSS-10", r.out)

    def test_all_projects_prunes_team_wide(self):
        r = run(["prune", "--all-projects"], config=CONFIG_GOVI)
        self.assertEqual(r.out, TEAM_WIDE_PRUNE)

    def test_unknown_project_errors_and_deletes_nothing(self):
        fake = FakeLinear()
        r = run(["prune", "--yes", "--project", "Nope"], config=CONFIG + CONFIG_DELETE, fake=fake)
        self.assertEqual(r.rc, 1)
        self.assertIn("project 'Nope' not found", r.err)
        self.assertEqual(fake.deleted, [])

    def test_empty_project_has_nothing_to_prune(self):
        r = run(["prune", "--project", "Empty"])
        self.assertEqual(r.rc, 0)
        self.assertIn("Nothing to prune", r.out)


class TestImport(unittest.TestCase):
    def test_team_wide_still_requires_a_project_per_item(self):
        r = run(["import"], import_rows=[{"title": "No home"}])
        self.assertEqual(r.rc, 1)
        self.assertIn("missing required 'project'", r.err)

    def test_team_wide_accepts_any_project(self):
        fake = FakeLinear()
        r = run(["import", "--yes"], fake=fake,
                import_rows=[{"title": "A", "project": "Rasa"}, {"title": "B", "project": "Govi"}])
        self.assertEqual(r.rc, 0)
        self.assertEqual([c["projectId"] for c in fake.created], ["p-rasa", "p-govi"])
        self.assertIn("linear-import — team=Personal SS  file=", r.out)

    def test_scoped_defaults_a_missing_project(self):
        fake = FakeLinear()
        rows = [{"title": "Implicit", "milestone": "M1"}, {"title": "Explicit", "project": "Govi"}]
        r = run(["import", "--yes"], config=CONFIG_GOVI, fake=fake, import_rows=rows)
        self.assertEqual(r.rc, 0, r.err)
        self.assertEqual([c["projectId"] for c in fake.created], ["p-govi", "p-govi"])
        self.assertEqual(fake.created[0]["projectMilestoneId"], "m-1")
        self.assertIn("project=Govi", r.out)

    def test_scoped_refuses_another_project_and_creates_nothing(self):
        fake = FakeLinear()
        rows = [{"title": "Mine"}, {"title": "Theirs", "project": "Rasa"}]
        r = run(["import", "--yes"], config=CONFIG_GOVI, fake=fake, import_rows=rows)
        self.assertEqual(r.rc, 1)
        self.assertIn("project 'Rasa' is outside this repo's project 'Govi'", r.err)
        self.assertEqual(fake.created, [])

    def test_all_projects_lifts_the_refusal(self):
        fake = FakeLinear()
        r = run(["import", "--yes", "--all-projects"], config=CONFIG_GOVI, fake=fake,
                import_rows=[{"title": "Theirs", "project": "Rasa"}])
        self.assertEqual(r.rc, 0)
        self.assertEqual(fake.created[0]["projectId"], "p-rasa")

    def test_scoped_unknown_project_errors(self):
        r = run(["import", "--project", "Nope"], import_rows=[{"title": "X"}])
        self.assertEqual(r.rc, 1)
        self.assertIn("project 'Nope' not found", r.err)


class TestUsage(unittest.TestCase):
    def test_flags_documented(self):
        self.assertIn("--project NAME", board.__doc__)
        self.assertIn("--all-projects", board.__doc__)


if __name__ == "__main__":
    unittest.main()
