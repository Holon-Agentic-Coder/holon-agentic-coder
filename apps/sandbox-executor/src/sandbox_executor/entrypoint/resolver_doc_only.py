import subprocess
from collections.abc import Callable
from pathlib import PurePosixPath

_RunCmd = Callable[..., subprocess.CompletedProcess[str]]

# why: tests read prompts and golden fixtures under these directories, so Markdown there can turn the suite red
_CODE_DIRECTORIES = frozenset({"src", "tests", "holon-config", "scripts", ".github"})

_PORCELAIN_STATUS_WIDTH = 3


def _is_documentation(path: str) -> bool:
    directories = PurePosixPath(path).parts[:-1]
    return path.endswith(".md") and not _CODE_DIRECTORIES.intersection(directories)


def _changed_paths(repo_dir: str, run_cmd: _RunCmd, pathspec: list[str]) -> list[str] | None:
    status = ["git", "status", "--porcelain", "-z", "--untracked-files=all", "--no-renames", *pathspec]
    proc = run_cmd(status, cwd=repo_dir, check=False)
    if proc.returncode != 0:
        return None
    entries = (proc.stdout or "").split("\0")
    return [entry[_PORCELAIN_STATUS_WIDTH:] for entry in entries if entry]


def _documentation_only_change(repo_dir: str, run_cmd: _RunCmd, pathspec: list[str]) -> list[str]:
    paths = _changed_paths(repo_dir, run_cmd, pathspec)
    if paths and all(_is_documentation(path) for path in paths):
        return paths
    return []
