from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
FAILURE_MODES_DIR = "holon-knowledge/kb/failure_modes"


class GitDiffError(RuntimeError):
    pass


def check_no_added_failure_modes(base: str, head: str, repo: Path = REPO_ROOT) -> list[str]:
    done = subprocess.run(
        ["git", "-C", str(repo), "diff", "--name-only", "--diff-filter=A", f"{base}...{head}", "--", FAILURE_MODES_DIR],
        capture_output=True,
        text=True,
        check=False,
    )
    if done.returncode != 0:
        raise GitDiffError(f"git diff failed ({done.returncode}): {done.stderr.strip()}")
    return sorted(line for line in done.stdout.splitlines() if line.strip())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Fail when a pull request adds files under holon-knowledge/kb/failure_modes."
    )
    parser.add_argument("--repo", type=Path, default=REPO_ROOT)
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", required=True)
    args = parser.parse_args(argv)
    try:
        added = check_no_added_failure_modes(args.base, args.head, repo=args.repo)
    except (GitDiffError, OSError) as error:
        print(f"cannot inspect failure-mode diff: {error}", file=sys.stderr)
        return 2
    if added:
        print("flow PRs must not add files under holon-knowledge/kb/failure_modes:", file=sys.stderr)
        for path in added:
            print(path, file=sys.stderr)
        return 1
    print(f"no added failure-mode files under {FAILURE_MODES_DIR}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
