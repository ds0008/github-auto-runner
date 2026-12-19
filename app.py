"""Google Cloud Run service for safe GitHub PR auto-merge and capped issue creation.

Environment variables:
  GH_OWNER                  GitHub owner/org (default: ds0008)
  GH_REPOS                  Comma-separated repository names
  GH_PAT                    GitHub token stored in Secret Manager
  TRUSTED_AUTHORS           Comma-separated GitHub logins allowed for auto-merge (default: AAD0098)
  MAX_OPEN_ISSUES_PER_REPO  Skip creating new issues once a repo has this many open (default: 5)
  MAX_ISSUES_PER_RUN        Maximum new issues created per /run call (default: 10)
  ALLOW_WORKFLOW_EDITS      Set "true" to allow auto-merging PRs modifying .github/workflows/ (default: false)
  RUN_SECRET                Optional shared secret required via X-Run-Secret header on POST /run
  PORT                      HTTP port (default: 8080)
"""

from __future__ import annotations

import hmac
import json
import os
import sys
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

API_BASE = "https://api.github.com"

DEFAULT_REPOS = [
    "schema-guard",
    "pagecraft-api",
    "ttl-cache-kit",
    "sqlite-migrate",
    "item-service-ci",
    "webhook-relay",
    "env-config-guard",
    "job-queue-lite",
    "csv-sanitizer",
    "audit-trail-py",
]

# Backlog templates rotated across repositories (skipped if title already exists).
ISSUE_TEMPLATES: list[tuple[str, str]] = [
    (
        "Add stricter edge-case unit tests for public API",
        "## Goal\nExpand unit test coverage around boundary inputs, empty payloads, and error paths.\n\n## Acceptance Criteria\n- Cover empty, malformed, and boundary values.\n- Assert exact error types/messages on invalid inputs.\n- Keep tests deterministic and stdlib-only.",
    ),
    (
        "Add type annotations and mypy-compatible docstrings",
        "## Goal\nImprove maintainability by completing type hints across public functions and classes.\n\n## Acceptance Criteria\n- Annotate all public function parameters and return types.\n- Add concise docstrings describing error conditions.\n- Preserve existing runtime behavior.",
    ),
    (
        "Add benchmark script for core hot-path operations",
        "## Goal\nProvide a lightweight `bench.py` script to track latency and catch regressions.\n\n## Acceptance Criteria\n- Measure typical and large-input workloads using `time.perf_counter`.\n- Print concise median/p95 timings.\n- Avoid adding third-party dependencies.",
    ),
    (
        "Harden error messages to prevent accidental data leaks",
        "## Goal\nEnsure exceptions and structured errors never include raw secrets or sensitive values.\n\n## Acceptance Criteria\n- Audit error formatting across public entrypoints.\n- Replace raw value echoes with safe field names or error codes.\n- Add regression tests verifying redaction.",
    ),
    (
        "Add reproducible GitHub Actions lint and test workflow",
        "## Goal\nRun syntax checks and unit tests automatically on every push and pull request.\n\n## Acceptance Criteria\n- Run `python -m compileall -q .` and `python -m unittest -v`.\n- Target Python 3.12 on `ubuntu-latest`.\n- Keep workflow permissions minimal (`contents: read`).",
    ),
    (
        "Document architecture, invariants, and usage examples in README",
        "## Goal\nMake onboarding easier with clear examples and explicit contract invariants.\n\n## Acceptance Criteria\n- Include a copy-pasteable quickstart snippet.\n- Document failure modes and thread-safety guarantees.\n- List local test commands.",
    ),
]


def _parse_csv(value: str | None, default: list[str]) -> list[str]:
    if not value:
        return list(default)
    return [item.strip() for item in value.split(",") if item.strip()]


class GitHubClient:
    def __init__(self, token: str) -> None:
        self._headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "User-Agent": "cloud-run-github-runner",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
        }

    def request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> tuple[int, Any]:
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(f"{API_BASE}{path}", data=data, headers=self._headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            try:
                body = json.loads(raw)
            except ValueError:
                body = {"message": raw}
            return exc.code, body


def _touches_workflows(files: list[dict[str, Any]]) -> bool:
    return any(str(f.get("filename", "")).startswith(".github/workflows/") for f in files)


def run_cycle(
    api: Callable[[str, str, dict[str, Any] | None], tuple[int, Any]],
    *,
    owner: str,
    repos: list[str],
    trusted_authors: set[str],
    max_open_per_repo: int = 5,
    max_issues_per_run: int = 10,
    allow_workflow_edits: bool = False,
    dry_run: bool = False,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Merge clean trusted PRs, then create capped issues across repos below limit."""
    merged: list[dict[str, Any]] = []
    skipped_prs: list[dict[str, Any]] = []
    created_issues: list[dict[str, Any]] = []
    errors: list[str] = []

    # Step 1: Review and merge clean PRs from trusted authors only.
    for repo in repos:
        status, prs = api("GET", f"/repos/{owner}/{repo}/pulls?state=open&per_page=50", None)
        if status != 200 or not isinstance(prs, list):
            errors.append(f"{repo}: list PRs failed (HTTP {status})")
            continue

        for pr in prs:
            num = pr["number"]
            author = str(pr.get("user", {}).get("login", ""))
            if author not in trusted_authors:
                skipped_prs.append({"repo": repo, "pr": num, "author": author, "reason": "untrusted_author"})
                continue

            full = pr
            for _ in range(4):
                s_full, fetched = api("GET", f"/repos/{owner}/{repo}/pulls/{num}", None)
                if s_full == 200 and isinstance(fetched, dict):
                    full = fetched
                    if full.get("mergeable") is not None:
                        break
                sleep_fn(1.0)

            if full.get("draft"):
                skipped_prs.append({"repo": repo, "pr": num, "author": author, "reason": "draft"})
                continue
            if full.get("mergeable") is not True or full.get("mergeable_state") != "clean":
                skipped_prs.append({
                    "repo": repo,
                    "pr": num,
                    "author": author,
                    "reason": f"not_clean ({full.get('mergeable')}/{full.get('mergeable_state')})",
                })
                continue

            if not allow_workflow_edits:
                s_files, files = api("GET", f"/repos/{owner}/{repo}/pulls/{num}/files?per_page=100", None)
                if s_files != 200 or not isinstance(files, list):
                    skipped_prs.append({"repo": repo, "pr": num, "author": author, "reason": "files_check_failed"})
                    continue
                if _touches_workflows(files):
                    skipped_prs.append({"repo": repo, "pr": num, "author": author, "reason": "touches_workflows"})
                    continue

            if dry_run:
                merged.append({"repo": repo, "pr": num, "author": author, "dry_run": True})
                continue

            s_merge, res = api("PUT", f"/repos/{owner}/{repo}/pulls/{num}/merge", {"merge_method": "squash"})
            if s_merge == 200:
                merged.append({"repo": repo, "pr": num, "author": author, "sha": res.get("sha")})
            else:
                errors.append(f"{repo}#{num}: merge failed (HTTP {s_merge})")

    # Step 2: Create up to max_issues_per_run new issues in repos under max_open_per_repo.
    for repo in repos:
        if len(created_issues) >= max_issues_per_run:
            break

        status, items = api("GET", f"/repos/{owner}/{repo}/issues?state=all&per_page=100", None)
        if status != 200 or not isinstance(items, list):
            errors.append(f"{repo}: list issues failed (HTTP {status})")
            continue

        issues_only = [i for i in items if "pull_request" not in i]
        open_count = sum(1 for i in issues_only if i.get("state") == "open")
        if open_count >= max_open_per_repo:
            continue

        existing_titles = {str(i.get("title", "")).strip().lower() for i in issues_only}
        for title, body in ISSUE_TEMPLATES:
            if title.lower() in existing_titles:
                continue
            if dry_run:
                created_issues.append({"repo": repo, "title": title, "dry_run": True})
                break
            s_create, created = api("POST", f"/repos/{owner}/{repo}/issues", {"title": title, "body": body})
            if s_create == 201 and isinstance(created, dict):
                created_issues.append({
                    "repo": repo,
                    "number": created.get("number"),
                    "title": title,
                    "url": created.get("html_url"),
                })
            else:
                errors.append(f"{repo}: create issue failed (HTTP {s_create})")
            break

    return {
        "ok": len(errors) == 0,
        "dry_run": dry_run,
        "merged_count": len(merged),
        "merged": merged,
        "skipped_prs": skipped_prs,
        "created_issues_count": len(created_issues),
        "created_issues": created_issues,
        "errors": errors,
    }


class Handler(BaseHTTPRequestHandler):
    def _send_json(self, status: int, body: dict[str, Any]) -> None:
        raw = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        if self.path == "/healthz":
            self._send_json(200, {"status": "ok"})
            return
        self._send_json(404, {"error": "not_found"})

    def do_POST(self) -> None:
        if self.path.split("?", 1)[0] != "/run":
            self._send_json(404, {"error": "not_found"})
            return

        expected_secret = os.environ.get("RUN_SECRET", "").strip()
        if expected_secret:
            provided = self.headers.get("X-Run-Secret", "").strip()
            if not hmac.compare_digest(provided, expected_secret):
                self._send_json(401, {"error": "unauthorized"})
                return

        token = os.environ.get("GH_PAT", "").strip()
        if not token:
            self._send_json(500, {"error": "GH_PAT_not_configured"})
            return

        dry_run = "dry_run=true" in self.path.lower()
        client = GitHubClient(token)
        result = run_cycle(
            client.request,
            owner=os.environ.get("GH_OWNER", "ds0008").strip(),
            repos=_parse_csv(os.environ.get("GH_REPOS"), DEFAULT_REPOS),
            trusted_authors=set(_parse_csv(os.environ.get("TRUSTED_AUTHORS"), ["AAD0098"])),
            max_open_per_repo=int(os.environ.get("MAX_OPEN_ISSUES_PER_REPO", "5")),
            max_issues_per_run=int(os.environ.get("MAX_ISSUES_PER_RUN", "10")),
            allow_workflow_edits=os.environ.get("ALLOW_WORKFLOW_EDITS", "false").lower() == "true",
            dry_run=dry_run,
        )
        print(json.dumps(result), flush=True)
        self._send_json(200 if result["ok"] else 207, result)

    def log_message(self, format: str, *args: Any) -> None:
        # Structured JSON logs emitted explicitly above.
        return


def main() -> None:
    port = int(os.environ.get("PORT", "8080"))
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print(f"listening on :{port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--dry-run":
        tok = os.environ.get("GH_PAT", "").strip()
        if not tok:
            sys.exit("GH_PAT not set")
        c = GitHubClient(tok)
        print(
            json.dumps(
                run_cycle(
                    c.request,
                    owner=os.environ.get("GH_OWNER", "ds0008").strip(),
                    repos=_parse_csv(os.environ.get("GH_REPOS"), DEFAULT_REPOS),
                    trusted_authors=set(_parse_csv(os.environ.get("TRUSTED_AUTHORS"), ["AAD0098"])),
                    max_open_per_repo=int(os.environ.get("MAX_OPEN_ISSUES_PER_REPO", "5")),
                    max_issues_per_run=int(os.environ.get("MAX_ISSUES_PER_RUN", "10")),
                    dry_run=True,
                ),
                indent=2,
            )
        )
    else:
        main()
