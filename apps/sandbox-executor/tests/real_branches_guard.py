import functools
import os
import subprocess
from collections.abc import Mapping, Sequence
from typing import Any, NamedTuple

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
_GIT_REPO_ENV_VARS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR")
_SKIPPED_GLOBAL_VALUE_OPTIONS = frozenset({"-c", "--namespace", "--exec-path"})


class ListingTarget(NamedTuple):
    directory: str
    git_dir: str | None
    work_tree: str | None
    common_dir: str | None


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


def _long_option_value(options: Sequence[str], index: int, flag: str) -> tuple[str | None, int]:
    token = options[index]
    if token == flag and index + 1 < len(options):
        return options[index + 1], 2
    prefix = f"{flag}="
    if token.startswith(prefix):
        return token[len(prefix) :], 1
    return None, 0


def _dash_c_value(options: Sequence[str], index: int) -> tuple[str | None, int]:
    token = options[index]
    if token == "-C" and index + 1 < len(options):
        return options[index + 1], 2
    if token.startswith("-C") and len(token) > 2:
        return token[2:], 1
    return None, 0


def _parse_global_options(global_options: Sequence[str]) -> tuple[list[str], str | None, str | None]:
    directories: list[str] = []
    git_dir: str | None = None
    work_tree: str | None = None
    index = 0
    while index < len(global_options):
        directory, step = _dash_c_value(global_options, index)
        if step:
            if directory is not None:
                directories.append(directory)
            index += step
            continue
        value, step = _long_option_value(global_options, index, "--git-dir")
        if step:
            git_dir = value
            index += step
            continue
        value, step = _long_option_value(global_options, index, "--work-tree")
        if step:
            work_tree = value
            index += step
            continue
        token = global_options[index]
        index += 2 if token in _SKIPPED_GLOBAL_VALUE_OPTIONS and index + 1 < len(global_options) else 1
    return directories, git_dir, work_tree


def _working_directory(cwd: Any, directories: Sequence[str]) -> str | None:
    try:
        base = os.path.abspath(os.fsdecode(cwd)) if cwd else os.getcwd()
    except FileNotFoundError:
        return None
    for entry in directories:
        if entry:
            base = os.path.abspath(os.path.join(base, entry))
    return base


def _env_value(env: Mapping[str, str], key: str) -> str | None:
    value = env.get(key)
    return None if value is None else os.fsdecode(value)


def listing_target(argv: Sequence[str], cwd: Any, env: Mapping[str, str] | None) -> ListingTarget | None:
    subcommand, rest, _directory = split_git_argv(argv)
    if subcommand is None:
        return None
    global_options = argv[1 : len(argv) - len(rest) - 1]
    directories, cli_git_dir, cli_work_tree = _parse_global_options(global_options)
    working_directory = _working_directory(cwd, directories)
    if working_directory is None:
        return None
    source_env = os.environ if env is None else env
    git_dir = cli_git_dir if cli_git_dir is not None else _env_value(source_env, "GIT_DIR")
    work_tree = cli_work_tree if cli_work_tree is not None else _env_value(source_env, "GIT_WORK_TREE")
    common_dir = _env_value(source_env, "GIT_COMMON_DIR")
    return ListingTarget(working_directory, git_dir, work_tree, common_dir)


def _probe_env(git_dir: str | None, work_tree: str | None, common_dir: str | None) -> dict[str, str]:
    probe_env = {key: value for key, value in os.environ.items() if key not in _GIT_REPO_ENV_VARS}
    overrides = (
        ("GIT_DIR", git_dir),
        ("GIT_WORK_TREE", work_tree),
        ("GIT_COMMON_DIR", common_dir),
    )
    for key, value in overrides:
        if value is not None:
            probe_env[key] = value
    return probe_env


def _probe(directory: str, probe_env: Mapping[str, str], query: str) -> str | None:
    probe = _REAL_POPEN(
        ["git", "-C", directory, "rev-parse", "--path-format=absolute", query],
        env=probe_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    out, _ = probe.communicate()
    return out.strip() or None if probe.returncode == 0 else None


# why: both paths count, because a sandbox mount reports a host common dir that does not exist inside the container.
@functools.lru_cache(maxsize=256)
def repository_identity(
    directory: str,
    git_dir: str | None = None,
    work_tree: str | None = None,
    common_dir: str | None = None,
) -> frozenset[str]:
    probe_env = _probe_env(git_dir, work_tree, common_dir)
    common = _probe(directory, probe_env, "--git-common-dir")
    top_level = _probe(directory, probe_env, "--show-toplevel")
    identity = {os.path.normpath(common)} if common else set()
    return frozenset(identity | ({os.path.realpath(top_level)} if top_level else set()))


def guarded_popen(blocked: list[str], guarded_identity: frozenset[str]) -> type[subprocess.Popen]:  # type: ignore[type-arg]
    base = subprocess.Popen

    class _RealBranchesGuardedPopen(base):  # type: ignore[valid-type, misc]
        def __init__(self, args: Any, *a: Any, **kw: Any) -> None:
            shell = bool(kw.get("shell", a[7] if len(a) > 7 else False))
            cwd = kw.get("cwd", a[8] if len(a) > 8 else None)
            env = kw.get("env", a[9] if len(a) > 9 else None)
            listing = ref_listing_subcommand(args, shell=shell)
            target = listing and listing_target(_argv(args, shell), cwd, env)
            if target and repository_identity(*target) & guarded_identity:
                blocked.append(f"{listing} in {target.directory}")
                raise RealBranchesReadBlockedError(
                    f"Ref listing of the real repository blocked by the test suite: {listing} in {target.directory}"
                )
            super().__init__(args, *a, **kw)

    return _RealBranchesGuardedPopen
