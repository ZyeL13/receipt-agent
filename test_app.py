import unittest
from unittest.mock import patch

import app


class FetchEvidenceTests(unittest.TestCase):
    def test_pagination_collects_all_check_runs(self):
        pages = {
            1: {"total_count": 101, "check_runs": [
                {"id": i, "conclusion": "success"} for i in range(100)]},
            2: {"total_count": 101, "check_runs": [{"id": 100, "conclusion": "failure"}]},
        }
        def fake(provider, path):
            if "/pulls/" in path:
                return {"state": "closed", "merged": True, "title": "t",
                        "base": {"ref": "main"}, "head": {"sha": "abc1234"},
                        "merged_at": "2026-12-26T12:00:00Z"}, None, 200
            if "check-runs" in path:
                page = int(path.rsplit("page=", 1)[1])
                return pages[page], None, 200
            return {"default_branch": "main"}, None, 200
        with patch.object(app, "gw_get", fake):
            ev = app.fetch_evidence("o/r", "12")
        self.assertTrue(ev["check_runs_complete"])
        self.assertEqual(len(ev["check_runs"]), 101)
        from receipt_agent import REJECTED, evaluate
        self.assertEqual(evaluate("shipped", ev).verdict, REJECTED)

    def test_connector_failure_is_missing_not_rejected(self):
        def fake(provider, path):
            return None, "connector not connected", None
        with patch.object(app, "gw_get", fake):
            ev = app.fetch_evidence("o/r", "12")
        self.assertNotIn("commit_exists", ev)
        from receipt_agent import NEEDS_EVIDENCE, evaluate
        self.assertEqual(evaluate("bug_fixed", ev).verdict, NEEDS_EVIDENCE)

    def test_not_found_is_rejected_evidence(self):
        def fake(provider, path):
            return None, "HTTP 404", 404
        with patch.object(app, "gw_get", fake):
            ev = app.fetch_evidence("o/r", "12")
        self.assertFalse(ev["commit_exists"])

    def test_duplicate_pages_not_complete(self):
        def fake(provider, path):
            if "/pulls/" in path:
                return {"state": "closed", "merged": True, "title": "t",
                        "base": {"ref": "main"}, "head": {"sha": "abc1234"},
                        "merged_at": "2026-12-26T12:00:00Z"}, None, 200
            if "check-runs" in path:
                return {"total_count": 101, "check_runs": [
                    {"id": i, "conclusion": "success"} for i in range(100)]}, None, 200
            return {"default_branch": "main"}, None, 200
        with patch.object(app, "gw_get", fake):
            ev = app.fetch_evidence("o/r", "12")
        self.assertFalse(ev["check_runs_complete"])

    def test_merged_string_false_not_merged(self):
        def fake(provider, path):
            if "/pulls/" in path:
                return {"state": "closed", "merged": "false", "title": "t",
                        "base": {"ref": "main"}, "head": {"sha": "abc1234"},
                        "merged_at": "2026-12-26T12:00:00Z"}, None, 200
            if "check-runs" in path:
                return {"total_count": 1, "check_runs": [
                    {"id": 1, "conclusion": "success"}]}, None, 200
            return {"default_branch": "main"}, None, 200
        with patch.object(app, "gw_get", fake):
            ev = app.fetch_evidence("o/r", "12")
        self.assertFalse(ev["pr_merged"])

    def test_traversal_repo_rejected(self):
        ev = app.fetch_evidence("../..", "12")
        self.assertIn("error", ev)


if __name__ == "__main__":
    unittest.main()
