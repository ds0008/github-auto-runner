import unittest

from app import ISSUE_TEMPLATES, run_cycle


class FakeGitHub:
    def __init__(self, prs, pr_files, issues):
        self.prs = prs
        self.pr_files = pr_files
        self.issues = issues
        self.merged = []
        self.created = []

    def __call__(self, method, path, payload=None):
        if method == "GET" and "/pulls?state=open" in path:
            repo = path.split("/")[3]
            return 200, self.prs.get(repo, [])
        if method == "GET" and path.endswith("/files?per_page=100"):
            parts = path.split("/")
            return 200, self.pr_files.get((parts[3], int(parts[5])), [])
        if method == "GET" and "/pulls/" in path:
            parts = path.split("/")
            repo, num = parts[3], int(parts[5])
            for pr in self.prs.get(repo, []):
                if pr["number"] == num:
                    return 200, pr
            return 404, {}
        if method == "PUT" and path.endswith("/merge"):
            parts = path.split("/")
            self.merged.append((parts[3], int(parts[5])))
            return 200, {"sha": "abc123"}
        if method == "GET" and "/issues?state=all" in path:
            repo = path.split("/")[3]
            return 200, self.issues.get(repo, [])
        if method == "POST" and path.endswith("/issues"):
            repo = path.split("/")[3]
            self.created.append((repo, payload["title"]))
            return 201, {"number": 99, "html_url": f"https://example/{repo}/issues/99"}
        return 404, {"message": f"unhandled {method} {path}"}


class TestRunCycle(unittest.TestCase):
    def test_merges_trusted_clean_pr_and_skips_untrusted_and_workflow_edits(self):
        fake = FakeGitHub(
            prs={
                "r1": [
                    {"number": 1, "user": {"login": "AAD0098"}, "mergeable": True, "mergeable_state": "clean"},
                    {"number": 2, "user": {"login": "stranger"}, "mergeable": True, "mergeable_state": "clean"},
                    {"number": 3, "user": {"login": "AAD0098"}, "mergeable": True, "mergeable_state": "clean"},
                ]
            },
            pr_files={
                ("r1", 1): [{"filename": "app.py"}],
                ("r1", 3): [{"filename": ".github/workflows/ci.yml"}],
            },
            issues={"r1": []},
        )
        res = run_cycle(
            fake,
            owner="ds0008",
            repos=["r1"],
            trusted_authors={"AAD0098"},
            max_open_per_repo=5,
            max_issues_per_run=10,
            sleep_fn=lambda _: None,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(fake.merged, [("r1", 1)])
        reasons = {s["pr"]: s["reason"] for s in res["skipped_prs"]}
        self.assertEqual(reasons[2], "untrusted_author")
        self.assertEqual(reasons[3], "touches_workflows")

    def test_respects_open_issue_cap_and_deduplicates_titles(self):
        fake = FakeGitHub(
            prs={},
            pr_files={},
            issues={
                "capped": [{"state": "open", "title": f"old {i}"} for i in range(5)],
                "open-repo": [{"state": "open", "title": ISSUE_TEMPLATES[0][0]}],
            },
        )
        res = run_cycle(
            fake,
            owner="ds0008",
            repos=["capped", "open-repo"],
            trusted_authors={"AAD0098"},
            max_open_per_repo=5,
            max_issues_per_run=10,
            sleep_fn=lambda _: None,
        )
        self.assertEqual(res["created_issues_count"], 1)
        self.assertEqual(fake.created, [("open-repo", ISSUE_TEMPLATES[1][0])])


if __name__ == "__main__":
    unittest.main()
