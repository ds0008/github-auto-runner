# github-auto-runner

Automated GitHub Actions runner that runs every 30 minutes (even when your PC is off) to:
1. Squash-merge **clean** open PRs from trusted authors (`AAD0098` by default), skipping draft PRs, failing checks, and `.github/workflows/` edits.
2. Create up to **10 new issues per run** across your 10 repositories, capped at **5 open issues per repo** and deduplicated by title.

## One-time setup (required)

1. Go to **Settings → Secrets and variables → Actions → New repository secret**.
2. Add a secret named **`AUTO_RUNNER_PAT`** with a rotated GitHub PAT (`repo` scope; add `workflow` only if needed).
3. *(Optional)* Go to **Actions → Auto Runner → Run workflow** to test it immediately (try `dry_run = true` first).

After that, GitHub Actions runs it automatically every 30 minutes (`*/30 * * * *`).
