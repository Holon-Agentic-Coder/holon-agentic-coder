import subprocess
from collections.abc import Callable
from pathlib import Path, PurePosixPath

_RunCmd = Callable[..., subprocess.CompletedProcess[str]]
_OnFailure = Callable[[subprocess.CompletedProcess[str]], None]

# why: tests read prompts, fixtures and docs/ references here; docs/ is whole because a per-file allowlist drifts
_CODE_DIRECTORIES = frozenset({"src", "tests", "holon-config", "scripts", ".github", "docs"})

# why: tests also assert on READMEs and plan artefacts outside those directories
_TEST_READ_NAMES = frozenset({"README.md"})

# why: these tests scan every tracked file, Markdown included, so a documentation-only change still runs them
_REPO_WIDE_SCAN_TESTS = ("apps/sandbox-executor/tests/test_repository_hygiene.py",)

_PORCELAIN_STATUS_WIDTH = 3


def _is_read_by_tests(path: PurePosixPath) -> bool:
    if path.name in _TEST_READ_NAMES:
        return True
    return path.parts[0] == "plans" and path.name.startswith("P-")


def _is_documentation(path: str) -> bool:
    pure = PurePosixPath(path)
    if not path.endswith(".md") or _CODE_DIRECTORIES.intersection(pure.parts[:-1]):
        return False
    return not _is_read_by_tests(pure)


_UNTRACKED_STATUS = "??"


def _status_entries(
    repo_dir: str, run_cmd: _RunCmd, pathspec: list[str], on_failure: _OnFailure | None = None
) -> list[str] | None:
    status = ["git", "status", "--porcelain", "-z", "--untracked-files=all", "--no-renames", *pathspec]
    proc = run_cmd(status, cwd=repo_dir, check=False)
    if proc.returncode != 0:
        if on_failure is not None:
            on_failure(proc)
        return None
    return [entry for entry in (proc.stdout or "").split("\0") if entry]


def _changed_paths(
    repo_dir: str, run_cmd: _RunCmd, pathspec: list[str], on_failure: _OnFailure | None = None
) -> list[str] | None:
    entries = _status_entries(repo_dir, run_cmd, pathspec, on_failure)
    if entries is None:
        return None
    return [entry[_PORCELAIN_STATUS_WIDTH:] for entry in entries]


def _documentation_only_change(repo_dir: str, run_cmd: _RunCmd, pathspec: list[str]) -> list[str]:
    paths = _changed_paths(repo_dir, run_cmd, pathspec)
    if paths and all(_is_documentation(path) for path in paths):
        return paths
    return []


def _repo_wide_scan_tests(repo_dir: str) -> list[str]:
    return [test for test in _REPO_WIDE_SCAN_TESTS if (Path(repo_dir) / test).is_file()]


# why: the repo-wide scans list files with git ls-files, so a new untracked file is invisible to them until registered
def _register_untracked(repo_dir: str, run_cmd: _RunCmd, pathspec: list[str]) -> str | None:
    entries = _status_entries(repo_dir, run_cmd, pathspec)
    if entries is None:
        return "git status failed while registering untracked files"
    untracked = [entry[_PORCELAIN_STATUS_WIDTH:] for entry in entries if entry.startswith(_UNTRACKED_STATUS)]
    if not untracked:
        return None
    proc = run_cmd(["git", "add", "--intent-to-add", "--", *untracked], cwd=repo_dir, check=False)
    if proc.returncode != 0:
        return (proc.stderr or proc.stdout or "git add --intent-to-add failed").strip()
    return None
