#!/usr/bin/env python3
"""
Find all branches a specific user has worked on in a local Git repository,
considering ONLY commits that are:
  1. Unique to the feature branch (not on the default/mainline branch)
  2. Authored AFTER the branch was created (fork point)

Sorted by most recent commit activity first.

Usage:
    python find_user_branches.py <github_username> [--repo-path /path/to/repo]
"""

import subprocess
import sys
import argparse
import os
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime


def run_git(
    args: list[str], cwd: str | None = None, check: bool = True
) -> str:
    """Run a git command and return stdout."""
    cmd = ["git"] + args
    result = subprocess.run(
        cmd,
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=300,
    )
    if check and result.returncode != 0:
        raise RuntimeError(
            f"Git command failed: {' '.join(cmd)}\nstderr: {result.stderr.strip()}"
        )
    return result.stdout.strip()


def fetch_all_remotes(repo_path: str) -> None:
    """Fetch all remote refs so we have up-to-date branch info."""
    print("Fetching all remote branches...")
    run_git(["fetch", "--all", "--prune"], cwd=repo_path)
    print("Fetch complete.\n")


def detect_default_branch(repo_path: str) -> str:
    """
    Detect the default/mainline branch of the repository.
    Checks for origin/HEAD, then falls back to common names.
    """
    try:
        symbolic = run_git(
            ["symbolic-ref", "refs/remotes/origin/HEAD"], cwd=repo_path
        )
        if symbolic:
            return symbolic
    except RuntimeError:
        pass

    for candidate in [
        "refs/remotes/origin/main",
        "refs/remotes/origin/master",
        "refs/remotes/origin/develop",
        "refs/heads/main",
        "refs/heads/master",
    ]:
        try:
            run_git(["rev-parse", "--verify", candidate], cwd=repo_path)
            return candidate
        except RuntimeError:
            continue

    print(
        "Error: Could not detect default branch. "
        "Use --default-branch to specify it.",
        file=sys.stderr,
    )
    sys.exit(1)


def get_all_branches(repo_path: str) -> list[str]:
    """
    Get all remote branches as full ref names.
    Uses for-each-ref (plumbing command) for speed.
    """
    output = run_git(
        [
            "for-each-ref",
            "--sort=-committerdate",
            "--format=%(refname)",
            "refs/remotes/",
        ],
        cwd=repo_path,
    )
    if not output:
        return []

    branches = []
    for ref in output.splitlines():
        ref = ref.strip()
        if not ref:
            continue
        if ref.endswith("/HEAD"):
            continue
        branches.append(ref)

    return branches


def get_friendly_branch_name(refname: str) -> str:
    """Convert a full refname to a human-friendly name."""
    if refname.startswith("refs/remotes/"):
        return refname[len("refs/remotes/"):]
    elif refname.startswith("refs/heads/"):
        return refname[len("refs/heads/"):]
    return refname


def get_branch_fork_point(
    repo_path: str, refname: str, default_branch: str
) -> str | None:
    """
    Determine the best fork point SHA between default_branch and refname.

    Prefers --fork-point (reflog-aware for local branches), then falls back
    to a plain merge-base.
    """
    try:
        fork_sha = run_git(
            ["merge-base", "--fork-point", default_branch, refname],
            cwd=repo_path,
            check=False,
        )
        if fork_sha and len(fork_sha) >= 7:
            return fork_sha
    except RuntimeError:
        pass

    try:
        merge_base_sha = run_git(
            ["merge-base", default_branch, refname],
            cwd=repo_path,
            check=False,
        )
        if merge_base_sha and len(merge_base_sha) >= 7:
            return merge_base_sha
    except RuntimeError:
        pass

    return None


def get_commit_timestamp(repo_path: str, sha: str) -> int | None:
    """Get commit timestamp for a specific SHA."""
    try:
        ts = run_git(["log", "-1", "--format=%ct", sha], cwd=repo_path)
        if ts.strip():
            return int(ts.strip())
    except (RuntimeError, ValueError):
        pass
    return None


def author_matches_username(author_line: str, username: str) -> bool:
    """
    Check if an author line matches the given username.
    
    Git author format is typically: "Name <email>"
    We check if username matches:
      - The name part (case-insensitive)
      - The email local part (before @)
      - The full email
      - GitHub noreply email pattern
    """
    username_lower = username.lower()
    author_lower = author_line.lower()
    
    # Direct substring match on the author line
    if username_lower in author_lower:
        return True
    
    # Check GitHub noreply email pattern: username@users.noreply.github.com
    # or: 12345678+username@users.noreply.github.com
    if f"{username_lower}@users.noreply.github.com" in author_lower:
        return True
    if f"+{username_lower}@users.noreply.github.com" in author_lower:
        return True
    
    return False


def check_branch_for_user(
    repo_path: str,
    refname: str,
    default_branch: str,
    username: str,
    max_commits: int,
) -> tuple[str, int | None, int, int | None]:
    """
    Check if a user has commits unique to this branch that were authored
    AFTER the branch was created.

    Steps:
      1. Find the branch fork point (merge-base with default branch)
      2. Get commits unique to the branch: default_branch..refname
      3. Filter by author matching username
      4. Discard any commits with author date BEFORE the fork point date

    Returns:
        (refname, most_recent_timestamp_or_None, qualifying_commit_count, branch_creation_ts)
    """
    # Skip if this IS the default branch
    if refname == default_branch:
        return (refname, None, 0, None)

    friendly = get_friendly_branch_name(refname)
    default_friendly = get_friendly_branch_name(default_branch)
    if friendly == default_friendly:
        return (refname, None, 0, None)

    # Step 1: Find when the branch was created (fork point)
    fork_point_sha = get_branch_fork_point(repo_path, refname, default_branch)
    branch_creation_ts = (
        get_commit_timestamp(repo_path, fork_point_sha)
        if fork_point_sha
        else None
    )

    # Step 2: Get branch-line commits on first-parent path only.
    # This avoids false positives from commits introduced via merge side-branches.
    commit_range = f"{fork_point_sha}..{refname}" if fork_point_sha else f"{default_branch}..{refname}"

    try:
        # Get author and timestamp for each commit
        # Format: author_timestamp<TAB>author_name_and_email
        # %at = author date as unix timestamp
        # %an = author name
        # %ae = author email
        output = run_git(
            [
                "log",
                commit_range,
                "--first-parent",
                f"--max-count={max_commits}",
                "--format=%at\t%an <%ae>",
            ],
            cwd=repo_path,
            check=False,
        )
    except RuntimeError:
        return (refname, None, 0, branch_creation_ts)

    if not output.strip():
        return (refname, None, 0, branch_creation_ts)

    lines = [line.strip() for line in output.strip().splitlines() if line.strip()]
    if not lines:
        return (refname, None, 0, branch_creation_ts)

    # Step 3: Parse and filter commits by author
    qualifying_timestamps = []
    
    for line in lines:
        parts = line.split('\t', 1)
        if len(parts) != 2:
            continue
        
        try:
            timestamp = int(parts[0])
        except ValueError:
            continue
        
        author_info = parts[1]
        
        # Check if this commit's author matches the username
        if not author_matches_username(author_info, username):
            continue
        
        # Step 4: Filter out commits before branch creation
        if branch_creation_ts is not None:
            if timestamp < branch_creation_ts:
                continue
        
        qualifying_timestamps.append(timestamp)

    if not qualifying_timestamps:
        return (refname, None, 0, branch_creation_ts)

    most_recent = max(qualifying_timestamps)
    return (refname, most_recent, len(qualifying_timestamps), branch_creation_ts)


def find_user_branches(
    repo_path: str,
    username: str,
    default_branch: str | None = None,
    max_commits_per_branch: int = 20,
    skip_fetch: bool = False,
    workers: int | None = None,
) -> list[dict]:
    """
    Find all branches where `username` has commits that are:
      - Unique to the feature branch (not on default branch)
      - Authored after the branch was created
    """
    if not skip_fetch:
        fetch_all_remotes(repo_path)

    # Verify we're in a git repo
    try:
        run_git(["rev-parse", "--git-dir"], cwd=repo_path)
    except RuntimeError:
        print(
            f"Error: '{repo_path}' is not a valid Git repository.",
            file=sys.stderr,
        )
        sys.exit(1)

    # Detect or use provided default branch
    if default_branch:
        try:
            full_ref = run_git(
                ["rev-parse", "--symbolic-full-name", default_branch],
                cwd=repo_path,
            )
            default_branch = full_ref
        except RuntimeError:
            pass
    else:
        default_branch = detect_default_branch(repo_path)

    default_friendly = get_friendly_branch_name(default_branch)
    print(f"Default branch: {default_friendly}")
    print(f"Scanning for feature-branch commits by '{username}'...")
    print(f"(Checking up to {max_commits_per_branch} unique commits per branch)")
    print(f"(Excluding commits dated before branch creation)\n")

    branches = get_all_branches(repo_path)
    total = len(branches)
    print(f"Found {total} branch(es) to scan.\n")

    if workers is None:
        cpu = os.cpu_count() or 4
        effective_workers = min(total, max(8, min(32, cpu * 2))) if total else 1
    else:
        effective_workers = min(total, max(1, workers)) if total else 1

    print(f"Using {effective_workers} worker(s).\n")

    results = []
    skipped = 0

    with ThreadPoolExecutor(max_workers=effective_workers) as executor:
        future_map = {
            executor.submit(
                check_branch_for_user,
                repo_path,
                refname,
                default_branch,
                username,
                max_commits_per_branch,
            ): refname
            for refname in branches
        }

        for i, future in enumerate(as_completed(future_map), 1):
            if total > 50 and i % 100 == 0:
                pct = (i / total) * 100
                print(f"  Progress: {i}/{total} ({pct:.0f}%) branches scanned...")

            try:
                (
                    refname_out,
                    timestamp,
                    commit_count,
                    creation_ts,
                ) = future.result()
            except Exception:
                skipped += 1
                continue

            if timestamp is not None and commit_count > 0:
                friendly = get_friendly_branch_name(refname_out)
                results.append(
                    {
                        "branch": friendly,
                        "refname": refname_out,
                        "most_recent_commit_ts": timestamp,
                        "most_recent_commit_date": datetime.fromtimestamp(
                            timestamp
                        ).strftime("%Y-%m-%d %H:%M:%S"),
                        "user_commits_on_branch": commit_count,
                        "branch_created_ts": creation_ts,
                        "branch_created_date": (
                            datetime.fromtimestamp(creation_ts).strftime(
                                "%Y-%m-%d %H:%M:%S"
                            )
                            if creation_ts
                            else "unknown"
                        ),
                    }
                )
            else:
                skipped += 1

    results.sort(key=lambda r: r["most_recent_commit_ts"], reverse=True)

    if total > 50:
        print(f"\n  Scan complete. {len(results)} matched, {skipped} skipped.")

    return results


def deduplicate_results(results: list[dict]) -> list[dict]:
    """
    If multiple remote branches share the same short name (e.g., 'origin/main'
    and 'upstream/main'), keep only the one with the most recent commit.
    """
    seen: dict[str, dict] = {}
    for r in results:
        branch = r["branch"]
        parts = branch.split("/", 1)
        short_name = parts[1] if len(parts) == 2 else parts[0]

        if short_name not in seen:
            seen[short_name] = r
        else:
            existing = seen[short_name]
            if (
                r["user_commits_on_branch"],
                r["most_recent_commit_ts"],
            ) > (
                existing["user_commits_on_branch"],
                existing["most_recent_commit_ts"],
            ):
                seen[short_name] = r

    deduped = list(seen.values())
    deduped.sort(key=lambda r: r["most_recent_commit_ts"], reverse=True)
    return deduped


def main():
    parser = argparse.ArgumentParser(
        description=(
            "Find all Git branches a user has worked on, "
            "considering only commits unique to each feature branch "
            "that were authored after the branch was created. "
            "Sorted by most recent activity."
        )
    )
    parser.add_argument(
        "username",
        help="GitHub username to search for in commit authors.",
    )
    parser.add_argument(
        "--repo-path",
        default=".",
        help="Path to the local Git repository (default: current directory).",
    )
    parser.add_argument(
        "--default-branch",
        default=None,
        help=(
            "The mainline branch to compare against (e.g., 'main', 'master'). "
            "Auto-detected if not specified."
        ),
    )
    parser.add_argument(
        "--commits-per-branch",
        type=int,
        default=20,
        help="Max unique commits to inspect per branch (default: 20).",
    )
    parser.add_argument(
        "--skip-fetch",
        action="store_true",
        help="Skip 'git fetch --all' (use existing local data).",
    )
    parser.add_argument(
        "--no-dedup",
        action="store_true",
        help="Don't deduplicate remote branches with the same short name.",
    )
    parser.add_argument(
        "--show-created",
        action="store_true",
        help="Show the branch creation date in the output.",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=None,
        help=(
            "Number of worker threads for branch scanning "
            "(default: auto based on CPU and branch count)."
        ),
    )

    args = parser.parse_args()

    results = find_user_branches(
        repo_path=args.repo_path,
        username=args.username,
        default_branch=args.default_branch,
        max_commits_per_branch=args.commits_per_branch,
        skip_fetch=args.skip_fetch,
        workers=args.workers,
    )

    if not args.no_dedup:
        results = deduplicate_results(results)

    if not results:
        print(f"\nNo feature branches found with qualifying commits by '{args.username}'.")
        sys.exit(0)

    print(
        f"\nFeature branches with commits by '{args.username}' "
        f"(sorted by most recent activity):\n"
    )

    if args.show_created:
        print(
            f"{'#':<5} {'Branch':<50} {'Last Commit':<22} "
            f"{'Commits':<9} {'Branch Created':<22}"
        )
        print("-" * 110)
        for i, r in enumerate(results, 1):
            print(
                f"{i:<5} "
                f"{r['branch']:<50} "
                f"{r['most_recent_commit_date']:<22} "
                f"{r['user_commits_on_branch']:<9} "
                f"{r['branch_created_date']:<22}"
            )
    else:
        print(
            f"{'#':<5} {'Branch':<55} {'Last Commit':<22} {'Commits':<8}"
        )
        print("-" * 92)
        for i, r in enumerate(results, 1):
            print(
                f"{i:<5} "
                f"{r['branch']:<55} "
                f"{r['most_recent_commit_date']:<22} "
                f"{r['user_commits_on_branch']:<8}"
            )

    print(f"\nTotal: {len(results)} feature branch(es)")


if __name__ == "__main__":
    main()
