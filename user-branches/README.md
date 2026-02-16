# user-branches

Find remote Git branches a specific user has worked on.

The script scans remote branches only and reports branches where the target user has qualifying commits.

## Script

- `get_branches.py`

## What counts as a qualifying commit

A commit is counted when it is:

1. On the branch's first-parent line (to avoid merge-side false positives)
2. On the branch side of the fork point vs default branch
3. Authored by the target username (name/email/noreply match)
4. Authored after the branch fork point timestamp

## Usage

```bash
python get_branches.py <github_username> [options]
```

Example:

```bash
python get_branches.py alice --repo-path /path/to/repo
```

## Common options

- `--repo-path <path>`: path to the local repo (default: current dir)
- `--default-branch <branch>`: override detected default branch
- `--commits-per-branch <n>`: max commits inspected per branch (default: 20)
- `--workers <n>`: worker threads for branch scanning (default: auto)
- `--skip-fetch`: skip `git fetch --all --prune`
- `--no-dedup`: keep duplicate short names across remotes (e.g. `origin/x`, `upstream/x`)
- `--show-created`: include branch creation date in output

## Large monorepo recommendation

For very large repos, start with:

```bash
python get_branches.py <github_username> --repo-path /path/to/repo --skip-fetch --workers 24
```

Tune `--workers` based on machine and repo performance.
