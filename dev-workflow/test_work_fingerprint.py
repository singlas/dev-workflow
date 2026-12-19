#!/usr/bin/env python3
"""Offline unittests for work-fingerprint.py — the facts it hashes and what does
and does not move the digest. The Linear and `gh` calls are never exercised.

Run: python3 dev-workflow/test_work_fingerprint.py
"""

import importlib.util
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("work_fingerprint", HERE / "work-fingerprint.py")
wf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(wf)
qc = wf._queue_count()


def pr(number, head="agent/abc-1", title="Fix", sha="s1", updated="2026-12-01T00:00:00Z",
       review="", mergeable="MERGEABLE", checks=(("test", "SUCCESS"),)):
    return {"number": number, "headRefName": head, "title": title, "headRefOid": sha,
            "updatedAt": updated, "reviewDecision": review, "mergeable": mergeable,
            "statusCheckRollup": [{"name": n, "conclusion": c} for n, c in checks]}


def issue(ident, updated="2026-12-01T00:00:00Z"):
    return {"identifier": ident, "updatedAt": updated, "labels": {"nodes": [{"name": "agent"}]}}


def fp(issues, prs):
    return wf.digest(wf.issue_facts(issues), wf.pr_facts("", prs))


class TestAgentPrFilter(unittest.TestCase):
    def test_both_markers(self):
        self.assertTrue(wf.is_agent_pr(pr(1, head="agent/abc-1")))
        self.assertTrue(wf.is_agent_pr(pr(2, head="feature-3", title="Fix thing [agent]")))
        self.assertFalse(wf.is_agent_pr(pr(3, head="feature-3", title="Fix thing")))

    def test_human_prs_do_not_move_the_digest(self):
        base = fp([issue("ABC-1")], [pr(1)])
        self.assertEqual(base, fp([issue("ABC-1")], [pr(1), pr(9, head="feature-9", sha="zz")]))


class TestDigest(unittest.TestCase):
    BASE_I = [issue("ABC-1"), issue("ABC-2")]
    BASE_P = [pr(1), pr(2, head="agent/abc-2")]

    def test_stable_and_order_independent(self):
        a = fp(self.BASE_I, self.BASE_P)
        self.assertEqual(a, fp(list(reversed(self.BASE_I)), list(reversed(self.BASE_P))))
        self.assertRegex(a, r"^[0-9a-f]{32}$")

    def assert_moves(self, issues, prs):
        self.assertNotEqual(fp(self.BASE_I, self.BASE_P), fp(issues, prs))

    def test_ticket_changes_move_it(self):
        self.assert_moves(self.BASE_I + [issue("ABC-3")], self.BASE_P)           # new ticket
        self.assert_moves(self.BASE_I[:1], self.BASE_P)                           # ticket left the queue
        self.assert_moves([issue("ABC-1", "2026-12-02T00:00:00Z"), issue("ABC-2")], self.BASE_P)  # comment/edit

    def test_pr_changes_move_it(self):
        other = pr(2, head="agent/abc-2")
        self.assert_moves(self.BASE_I, [other])                                   # merged or closed
        self.assert_moves(self.BASE_I, [pr(1, sha="s2"), other])                  # new commit
        self.assert_moves(self.BASE_I, [pr(1, updated="2026-12-05T00:00:00Z"), other])  # review comment
        self.assert_moves(self.BASE_I, [pr(1, review="CHANGES_REQUESTED"), other])
        self.assert_moves(self.BASE_I, [pr(1, mergeable="CONFLICTING"), other])
        self.assert_moves(self.BASE_I, [pr(1, checks=(("test", "FAILURE"),)), other])

    def test_same_pr_number_in_another_repo_is_distinct(self):
        self.assertNotEqual(wf.digest([], wf.pr_facts("pt-api", [pr(1)])),
                            wf.digest([], wf.pr_facts("pt-web", [pr(1)])))

    def test_excluded_tickets_are_not_part_of_it(self):
        body = {"data": {"issues": {"nodes": [
            issue("ABC-1"),
            {"identifier": "ABC-2", "updatedAt": "x", "labels": {"nodes": [{"name": "manual"}]}}]}}}
        self.assertEqual(wf.issue_facts(qc.eligible_nodes(body, ["manual"])),
                         [("ABC-1", "2026-12-01T00:00:00Z")])


class TestRepoDirs(unittest.TestCase):
    def dirs(self, text):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "dev-workflow.yml"
            cfg.write_text(text)
            data, mod = qc.load_config(str(cfg))
            base = Path(tmp).resolve()
            return [(n, str(d.relative_to(base))) for n, d in wf.repo_dirs(data, mod, str(cfg))]

    def test_single_repo(self):
        self.assertEqual(self.dirs("tracker:\n  team: Acme\n"), [("", ".")])

    def test_parent_includes_each_child_clone(self):
        got = self.dirs("tracker:\n  team: Acme\nrepos:\n"
                        "  - { project: pt-api, path: pt-api }\n"
                        "  - { project: pt-web, path: web/pt-web }\n")
        self.assertEqual(got, [("", "."), ("pt-api", "pt-api"), ("web/pt-web", "web/pt-web")])


class TestFailsClosedOnMissingInputs(unittest.TestCase):
    def test_missing_repo_dir_exits_nonzero(self):
        with self.assertRaises(SystemExit) as cm:
            wf.open_prs(Path("/nonexistent/dw-test-dir"))
        self.assertNotEqual(cm.exception.code, 0)


if __name__ == "__main__":
    unittest.main()
