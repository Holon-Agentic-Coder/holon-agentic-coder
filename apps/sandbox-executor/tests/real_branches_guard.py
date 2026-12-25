import functools
import os
import subprocess
from collections.abc import Mapping, Sequence
from typing import Any

from tests.network_guard import _argv, split_git_argv

# why: the identity probe must bypass every patched Popen layer, or a guarded probe would recurse into the guard.
_REAL_POPEN = subprocess.Popen
_REF_LISTING_SUBCOMMANDS = frozenset({"for-each-ref", "show-ref"})
_REF_WALK_ALL_REFS_OPTIONS = frozenset({"--all", "--branches", "--remotes"})
_REF_WALK_OPTIONS = {
    "log": _REF_WALK_ALL_REFS_OPTIONS,
    "rev-parse": _REF_WALK_ALL_REFS_OPTIONS,
    "describe": frozenset({"--all"}),
}
_BRANCH_LIST_OPTIONS = frozenset(
    {"--list", "-l", "-a", "--all", "-r", "--remotes", "-v", "-vv", "--verbose", "--contains", "--no-contains"}
    | {"--merged", "--no-merged", "--points-at", "--format", "--sort"}
)
_BRANCH_NON_LIST_OPTIONS = frozenset(
    {"--show-current", "-d", "-D", "--delete", "-m", "-M", "-c", "-C", "--move", "--copy", "-u"}
    | {"--set-upstream-to", "--unset-upstream", "--edit-description"}
)


# why: a RuntimeError, not an OSError, so callers that swallow OSError still leave the violation for teardown.
class RealBranchesReadBlockedError(RuntimeError):
    pass


def _is_branch_listing(rest: Sequence[str]) -> bool:
    options = {token.split("=", 1)[0] for token in rest if token.startswith("-")}
    if options & _BRANCH_NON_LIST_OPTIONS:
        return False
    has_positional = any(not token.startswith("-") for token in rest)
    return not has_positional or bool(options & _BRANCH_LIST_OPTIONS)


def _is_ref_walk(subcommand: str | None, rest: Sequence[str]) -> bool:
    options_before_paths = rest[: rest.index("--")] if "--" in rest else rest
    option_names = {token.split("=", 1)[0] for token in options_before_paths}
    return bool(option_names & _REF_WALK_OPTIONS.get(subcommand or "", frozenset()))


def _is_worktree_listing(subcommand: str | None, rest: Sequence[str]) -> bool:
    return subcommand == "worktree" and rest[:1] == ["list"]


def _git_argv(args: Any, shell: bool) -> list[str] | None:
    try:
        argv = _argv(args, shell)
    except (TypeError, ValueError):
        return None
    if not argv or os.path.basename(argv[0]) != "git":
        return None
    return argv


def ref_listing_subcommand(args: Any, shell: bool = False) -> str | None:
    argv = _git_argv(args, shell)
    if argv is None:
        return None
    subcommand, rest, _directory = split_git_argv(argv)
    if subcommand in _REF_LISTING_SUBCOMMANDS or (subcommand == "branch" and _is_branch_listing(rest)):
        return f"git {subcommand}"
    if _is_ref_walk(subcommand, rest):
        return f"git {subcommand}"
    if _is_worktree_listing(subcommand, rest):
        return "git worktree list"
    return None


def _git_dir_option(global_options: Sequence[str]) -> str | None:
    git_dir: str | None = None
    for index, token in enumerate(global_options):
        if token == "--git-dir" and index + 1 < len(global_options):
            git_dir = global_options[index + 1]
        elif token.startswith("--git-dir="):
            git_dir = token.split("=", 1)[1]
    return git_dir


def _working_directory(cwd: Any, directory: str | None) -> str | None:
    try:
        base = os.path.abspath(os.fsdecode(cwd)) if cwd else os.getcwd()
    except FileNotFoundError:
        return None
    return os.path.abspath(os.path.join(base, directory)) if directory else base


def listing_target(argv: Sequence[str], cwd: Any, env: Mapping[str, str] | None) -> tuple[str, str | None] | None:
    _subcommand, rest, directory = split_git_argv(argv)
    working_directory = _working_directory(cwd, directory)
    if working_directory is None:
        return None
    global_options = argv[1 : len(argv) - len(rest) - 1]
    git_dir = _git_dir_option(global_options) or (env or {}).get("GIT_DIR")
    return working_directory, git_dir


def _probe(directory: str, git_dir: str | None, query: str) -> str | None:
    git_dir_option = ["--git-dir", git_dir] if git_dir else []
    probe = _REAL_POPEN(
        ["git", "-C", directory, *git_dir_option, "rev-parse", "--path-format=absolute", query],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    out, _ = probe.communicate()
    return out.strip() or None if probe.returncode == 0 else None


# why: both paths count, because a sandbox mount reports a host common dir that does not exist inside the container.
@functools.lru_cache(maxsize=256)
def repository_identity(directory: str, git_dir: str | None = None) -> frozenset[str]:
    common_dir = _probe(directory, git_dir, "--git-common-dir")
    top_level = _probe(directory, git_dir, "--show-toplevel")
    identity = {os.path.normpath(common_dir)} if common_dir else set()
    return frozenset(identity | ({os.path.realpath(top_level)} if top_level else set()))


def guarded_popen(blocked: list[str], guarded_identity: frozenset[str]) -> type[subprocess.Popen]:  # type: ignore[type-arg]
    base = subprocess.Popen

    class _RealBranchesGuardedPopen(base):  # type: ignore[valid-type, misc]
        def __init__(self, args: Any, *a: Any, **kw: Any) -> None:
            shell = bool(kw.get("shell", a[7] if len(a) > 7 else False))
            listing = ref_listing_subcommand(args, shell=shell)
            target = listing and listing_target(_argv(args, shell), kw.get("cwd"), kw.get("env"))
            if target and repository_identity(*target) & guarded_identity:
                blocked.append(f"{listing} in {target[0]}")
                raise RealBranchesReadBlockedError(
                    f"Ref listing of the real repository blocked by the test suite: {listing} in {target[0]}"
                )
            super().__init__(args, *a, **kw)

    return _RealBranchesGuardedPopen
