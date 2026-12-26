import tempfile
import unittest
from pathlib import Path

from receipt_agent import ACCEPTED, NEEDS_EVIDENCE, REJECTED, Ledger, evaluate

GOOD = {"commit_exists": True, "pr_state": "closed", "pr_merged": True,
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
