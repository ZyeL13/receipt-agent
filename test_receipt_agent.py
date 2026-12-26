import tempfile
import unittest
from pathlib import Path

from receipt_agent import ACCEPTED, NEEDS_EVIDENCE, REJECTED, Ledger, evaluate

GOOD = {"commit_exists": True, "pr_state": "closed", "pr_merged": True,
        "pr_base": "main", "default_branch": "main",
        "pr_merged_at": "2026-12-26T12:00:00Z",
        "check_runs_complete": True,
        "check_runs": [{"conclusion": "success"}, {"conclusion": "success"}]}


class EvaluateTests(unittest.TestCase):
    def test_accepted_when_evidence_complete(self):
        self.assertEqual(evaluate("shipped", GOOD).verdict, ACCEPTED)
        self.assertEqual(evaluate("tests_pass", GOOD).verdict, ACCEPTED)

    def test_no_evidence_needs_evidence(self):
        self.assertEqual(evaluate("bug_fixed", None).verdict, NEEDS_EVIDENCE)
        self.assertEqual(evaluate("bug_fixed", {}).verdict, NEEDS_EVIDENCE)

    def test_failing_checks_rejected(self):
        ev = dict(GOOD, check_runs=[{"conclusion": "failure"}])
        self.assertEqual(evaluate("tests_pass", ev).verdict, REJECTED)

    def test_open_pr_needs_evidence_not_accepted(self):
        ev = dict(GOOD, pr_state="open", pr_merged=False)
        self.assertEqual(evaluate("shipped", ev).verdict, NEEDS_EVIDENCE)

    def test_closed_unmerged_rejected(self):
        ev = dict(GOOD, pr_state="closed", pr_merged=False)
        self.assertEqual(evaluate("bug_fixed", ev).verdict, REJECTED)

    def test_unknown_claim_type_rejected(self):
        self.assertEqual(evaluate("trust_me", GOOD).verdict, REJECTED)

    def test_unfinished_checks_never_accepted(self):
        ev = dict(GOOD, check_runs=[{"conclusion": None}])
        self.assertEqual(evaluate("tests_pass", ev).verdict, NEEDS_EVIDENCE)

    def test_skipped_only_ci_never_accepted(self):
        for concl in ("skipped", "neutral"):
            ev = dict(GOOD, check_runs=[{"conclusion": concl}])
            self.assertEqual(evaluate("tests_pass", ev).verdict, NEEDS_EVIDENCE)

    def test_incomplete_check_set_never_accepted(self):
        ev = dict(GOOD, check_runs_complete=False)
        self.assertEqual(evaluate("shipped", ev).verdict, NEEDS_EVIDENCE)
        ev = {k: v for k, v in GOOD.items() if k != "check_runs_complete"}
        self.assertEqual(evaluate("shipped", ev).verdict, NEEDS_EVIDENCE)

    def test_malformed_evidence_fails_closed(self):
        self.assertEqual(evaluate("tests_pass", ["x"]).verdict, NEEDS_EVIDENCE)
        ev = dict(GOOD, check_runs="nope")
        self.assertEqual(evaluate("tests_pass", ev).verdict, NEEDS_EVIDENCE)
        ev = dict(GOOD, check_runs=[None])
        self.assertEqual(evaluate("tests_pass", ev).verdict, NEEDS_EVIDENCE)

    def test_merged_into_non_default_branch_needs_evidence(self):
        ev = dict(GOOD, pr_base="throwaway", default_branch="main")
        self.assertEqual(evaluate("shipped", ev).verdict, NEEDS_EVIDENCE)

    def test_missing_branch_evidence_never_accepted(self):
        for drop in ("pr_base", "default_branch", "pr_merged_at", "pr_state"):
            ev = {k: v for k, v in GOOD.items() if k != drop}
            self.assertEqual(evaluate("shipped", ev).verdict, NEEDS_EVIDENCE, drop)
        ev = dict(GOOD, pr_base="throwaway")
        del ev["default_branch"]
        self.assertEqual(evaluate("shipped", ev).verdict, NEEDS_EVIDENCE)

    def test_malformed_but_truthy_evidence_never_accepted(self):
        for ev in (dict(GOOD, pr_base=" ", default_branch=" "),
                   dict(GOOD, pr_base="main\n", default_branch="main\n"),
                   dict(GOOD, pr_merged_at="garbage"),
                   dict(GOOD, pr_merged_at=123),
                   dict(GOOD, pr_merged_at=True)):
            self.assertEqual(evaluate("shipped", ev).verdict, NEEDS_EVIDENCE, ev)


class LedgerTests(unittest.TestCase):
    def test_chain_and_tamper_detection(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(Path(tmp) / "receipts.jsonl")
            ledger.append("fixed login bug", "bug_fixed", GOOD, evaluate("bug_fixed", GOOD))
            ledger.append("tests green", "tests_pass", GOOD, evaluate("tests_pass", GOOD))
            ok, msg = ledger.verify()
            self.assertTrue(ok, msg)
            # Tamper: flip a verdict in the stored file.
            text = ledger.path.read_text().replace(ACCEPTED, REJECTED, 1)
            ledger.path.write_text(text)
            ok, _ = ledger.verify()
            self.assertFalse(ok)

    def test_concurrent_appends_keep_chain_valid(self):
        import threading
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(Path(tmp) / "receipts.jsonl")
            threads = [threading.Thread(
                target=ledger.append,
                args=(f"claim {i}", "tests_pass", GOOD, evaluate("tests_pass", GOOD)))
                for i in range(20)]
            for t in threads: t.start()
            for t in threads: t.join()
            ok, msg = ledger.verify()
            self.assertTrue(ok, msg)
            self.assertEqual(len(ledger.entries()), 20)

    def test_corrupt_line_reported_not_crash(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(Path(tmp) / "receipts.jsonl")
            ledger.append("ok", "tests_pass", GOOD, evaluate("tests_pass", GOOD))
            with ledger.path.open("a") as fh:
                fh.write("{not json\n")
            ok, msg = ledger.verify()
            self.assertFalse(ok)
            self.assertIn("corrupt", msg)
            ledger.append("still works", "tests_pass", GOOD, evaluate("tests_pass", GOOD))
            self.assertEqual(len(ledger.entries()), 2)

    def test_duplicate_detection(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(Path(tmp) / "receipts.jsonl")
            ledger.append("fixed the login redirect bug", "bug_fixed", GOOD,
                          evaluate("bug_fixed", GOOD))
            dup = ledger.find_duplicate("fixed the login redirect bug again")
            self.assertIsNotNone(dup)
            self.assertIsNone(ledger.find_duplicate("added dark mode toggle"))


if __name__ == "__main__":
    unittest.main()
