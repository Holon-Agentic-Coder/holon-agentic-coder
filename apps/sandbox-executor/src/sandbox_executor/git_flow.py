from __future__ import annotations

import os
import stat
import struct
import sys

from sandbox_executor.git import run_git
from sandbox_executor.git_container_common_dir import make_container_common_dir
from sandbox_executor.git_flow_overlays import _common_dir_read_only_overlays

SANDBOX_CONTAINER_UID = 1000
SANDBOX_CONTAINER_GID = 1000

_ACL_USER = 0x02
_ACL_MASK = 0x10
_ACL_WRITE = 0x02

_POSIX_ACL_XATTR = "system.posix_acl_access"
_POSIX_ACL_HEADER_BYTES = 4
_POSIX_ACL_ENTRY_BYTES = 8
_POSIX_ACL_ENTRY_FORMAT = "<HHI"

_DEFAULT_BRANCH = "main"
_BRANCH_REF_PREFIXES = ("refs/heads/", "refs/remotes/origin/", "origin/")

__all__ = [
    "checked_out_branch",
    "default_branch_worktree_problem",
    "is_bare_repository",
    "is_default_branch_worktree",
    "is_working_tree",
    "normalise_base_branch",
    "repository_default_branch",
    "sandbox_worktree_mounts",
    "target_worktree_problem",
    "worktree_toplevel",
]

TARGET_WORKTREE_PROBLEM_TEMPLATE: str = (
    "{subject} '{path}' {reason}. holon flow needs --target-worktree to be an attached, non-bare git worktree "
    "because Stages 4 and 5 run host git operations in it. Create one with 'git worktree add <path> <branch>' "
    "from your repository, or pass a bare clone as --target-worktree to auto-provision one{hint}."
)


def is_bare_repository(target_worktree: str) -> bool:
    if not target_worktree or not os.path.exists(target_worktree):
        return False

    res = run_git(["rev-parse", "--is-bare-repository"], cwd=target_worktree, check=False)
    return res.returncode == 0 and res.stdout.strip().lower() == "true"


def is_working_tree(target_worktree: str) -> bool:
    if not target_worktree or not os.path.isdir(target_worktree):
        return False

    res = run_git(["rev-parse", "--is-inside-work-tree"], cwd=target_worktree, check=False)
    if res.returncode != 0 or res.stdout.strip().lower() != "true":
        return False

    return not is_bare_repository(target_worktree)


def _target_worktree_reason(target_worktree: str) -> str | None:
    if not target_worktree or not os.path.exists(target_worktree):
        return "does not exist (it may have been deleted)"
    if not os.path.isdir(target_worktree):
        return "is not a directory"
    if is_bare_repository(target_worktree):
        return "is a bare repository with no working tree"
    if not is_working_tree(target_worktree):
        return "is not inside a git working tree"
    return None


def target_worktree_problem(
    target_worktree: str,
    subject: str = "Target worktree",
    hint: str = "",
) -> str | None:
    reason = _target_worktree_reason(target_worktree)
    if reason is None:
        return None
    return TARGET_WORKTREE_PROBLEM_TEMPLATE.format(
        subject=subject,
        path=os.path.abspath(target_worktree) if target_worktree else "",
        reason=reason,
        hint=hint,
    )


def checked_out_branch(worktree: str) -> str | None:
    if not worktree or not os.path.isdir(worktree):
        return None
    res = run_git(["symbolic-ref", "--short", "-q", "HEAD"], cwd=worktree, check=False)
    branch = res.stdout.strip()
    return branch if res.returncode == 0 and branch else None


def normalise_base_branch(target_branch: str | None) -> str:
    name = (target_branch or "").strip()
    for prefix in _BRANCH_REF_PREFIXES:
        if name.startswith(prefix):
            name = name[len(prefix) :]
            break
    return name or _DEFAULT_BRANCH


def repository_default_branch(worktree: str) -> str:
    if not worktree or not os.path.isdir(worktree):
        return _DEFAULT_BRANCH
    res = run_git(["symbolic-ref", "--short", "-q", "refs/remotes/origin/HEAD"], cwd=worktree, check=False)
    if res.returncode != 0 or not res.stdout.strip():
        return _DEFAULT_BRANCH
    return normalise_base_branch(res.stdout.strip())


def is_default_branch_worktree(worktree: str, target_branch: str | None) -> bool:
    # why: check the working tree first so checked_out_branch is never consulted for a non-worktree path.
    if not is_working_tree(worktree):
        return False
    return checked_out_branch(worktree) == normalise_base_branch(target_branch)


def worktree_toplevel(worktree: str) -> str:
    res = run_git(["rev-parse", "--show-toplevel"], cwd=worktree, check=False)
    top = res.stdout.strip()
    return os.path.normpath(top) if res.returncode == 0 and top else os.path.abspath(worktree)


def default_branch_worktree_problem(
    worktree: str,
    base_branch: str | None,
    flow_worktree: str | None = None,
    command: str = "holon flow",
    subject: str = "Target worktree",
) -> str | None:
    if not is_default_branch_worktree(worktree, base_branch):
        return None
    base = normalise_base_branch(base_branch)
    if flow_worktree:
        remedy = f"Use the flow worktree instead: pass --target-worktree {flow_worktree}"
    else:
        remedy = (
            f"Run it in the run's flow-<slug> worktree or another dedicated worktree instead: create one with "
            f"'git worktree add <path> <branch>' (or 'git worktree add <path> -b <branch> origin/{base}' for a new "
            f"branch) and pass --target-worktree <path>"
        )
    return (
        f"{subject} '{os.path.abspath(worktree)}' has the default branch '{base}' checked out. {command} checks out "
        f"branches, commits and writes ledger or calibration records in the worktree it runs in, and the "
        f"default-branch worktree must stay identical to origin/{base}. {remedy}."
    )


def _read_pointer(path: str, prefix: str = "") -> str | None:
    try:
        with open(path, encoding="utf-8") as f:
            content = f.read().strip()
    except OSError:
        return None
    if not content.startswith(prefix):
        return None
    target = content[len(prefix) :].strip()
    return os.path.normpath(os.path.join(os.path.dirname(path), target)) if target else None


def _acl_user_write(path: str, uid: int) -> bool | None:
    if sys.platform != "linux":
        return None
    try:
        acl = os.getxattr(path, _POSIX_ACL_XATTR)
    except OSError:
        return None
    offsets = range(_POSIX_ACL_HEADER_BYTES, len(acl) - _POSIX_ACL_ENTRY_BYTES + 1, _POSIX_ACL_ENTRY_BYTES)
    entries = [struct.unpack_from(_POSIX_ACL_ENTRY_FORMAT, acl, offset) for offset in offsets]
    user_perms = [perm for tag, perm, entry_id in entries if tag == _ACL_USER and entry_id == uid]
    if not user_perms:
        return None
    mask_perms = [perm for tag, perm, _ in entries if tag == _ACL_MASK]
    return bool(user_perms[0] & _ACL_WRITE) and all(perm & _ACL_WRITE for perm in mask_perms)


def _container_cannot_write(path: str) -> bool:
    st = os.stat(path)
    if st.st_uid == SANDBOX_CONTAINER_UID:
        return not st.st_mode & stat.S_IWUSR
    acl_write = _acl_user_write(path, SANDBOX_CONTAINER_UID)
    if acl_write is not None:
        return not acl_write
    if st.st_gid == SANDBOX_CONTAINER_GID:
        return not st.st_mode & stat.S_IWGRP
    return not st.st_mode & stat.S_IWOTH


def _container_write_problem(role: str, *paths: str) -> str | None:
    if not sys.platform.startswith("linux"):
        return None
    unwritable = [path for path in dict.fromkeys(paths) if _container_cannot_write(path)]
    if not unwritable:
        return None
    return (
        f"the {role} container runs as uid {SANDBOX_CONTAINER_UID} and a Linux bind mount keeps host ownership, "
        f"so it cannot write {', '.join(repr(p) for p in unwritable)}. Run holon as uid {SANDBOX_CONTAINER_UID}, "
        f"or grant it write access (for example 'setfacl -R -m u:{SANDBOX_CONTAINER_UID}:rwX,"
        f"d:u:{SANDBOX_CONTAINER_UID}:rwX <path>')."
    )


def _validated_sandbox_toplevel(target_worktree: str | None, role: str) -> str:
    if not target_worktree:
        raise RuntimeError(
            f"the {role} container works on a host worktree in place and needs an explicit target worktree; pass "
            "--target-worktree <path> (never the current directory implicitly)."
        )
    problem = target_worktree_problem(target_worktree, subject="Sandbox worktree")
    if problem:
        raise RuntimeError(problem)
    toplevel = worktree_toplevel(target_worktree)
    problem = default_branch_worktree_problem(
        toplevel, repository_default_branch(toplevel), command=f"The {role} container", subject="Sandbox worktree"
    )
    if problem:
        raise RuntimeError(problem)
    worktree_config = run_git(
        ["config", "--type=bool", "--get", "extensions.worktreeConfig"], cwd=toplevel, check=False
    )
    if (worktree_config.stdout or "").strip() == "true":
        raise RuntimeError(
            f"Sandbox worktree '{toplevel}' belongs to a repository with extensions.worktreeConfig enabled; a "
            "container could plant a config.worktree that later runs code on the host. Disable it with 'git config "
            "--unset extensions.worktreeConfig' or review in a fresh clone."
        )
    return toplevel


# why: git answers an unreadable configuration with an error that blames the worktree, so the file is opened first
def _require_readable_configuration(target_worktree: str | None) -> None:
    git_dir = _read_pointer(os.path.join(target_worktree, ".git"), "gitdir:") if target_worktree else None
    common_dir = _read_pointer(os.path.join(git_dir, "commondir")) if git_dir else None
    if common_dir is None:
        return
    config = os.path.join(common_dir, "config")
    try:
        with open(config, "rb"):
            return
    except FileNotFoundError:
        return
    except OSError as exc:
        raise RuntimeError(f"cannot read the repository configuration '{config}': {exc.strerror}") from exc


def _shared_read_only_paths(common_dir: str, git_dir: str) -> list[str]:
    try:
        return _common_dir_read_only_overlays(common_dir, git_dir)
    except OSError as exc:
        # why: the timeout of run_git is an OSError with neither an error text of the system nor a file name
        reason = exc.strerror or str(exc)
        location = f" ({exc.filename})" if exc.filename else ""
        raise RuntimeError(
            f"cannot prepare the git directory '{common_dir}' for a container: {reason}{location}"
        ) from exc


def _read_only_mount_args(
    read_only: list[str], toplevel: str, mountpoint: str, replaced_sources: dict[str, str]
) -> list[str]:
    args: list[str] = []
    for host_path in dict.fromkeys(read_only):
        if not os.path.exists(host_path):  # why: an empty stand-in for a missing entry is not inert
            continue
        rel = os.path.relpath(host_path, toplevel)
        in_toplevel = host_path == toplevel or host_path.startswith(toplevel + os.sep)
        container_path = os.path.join(mountpoint, rel) if in_toplevel else host_path
        args += ["-v", f"{replaced_sources.get(host_path, host_path)}:{container_path}:ro"]
    return args


def sandbox_worktree_mounts(target_worktree: str | None, mountpoint: str, role: str = "review-loop") -> list[str]:
    _require_readable_configuration(target_worktree)
    toplevel = _validated_sandbox_toplevel(target_worktree, role)
    dot_git = os.path.join(toplevel, ".git")
    args = ["-v", f"{toplevel}:{mountpoint}"]
    if os.path.isdir(dot_git):
        git_dir = common_dir = dot_git
        read_only: list[str] = []
    else:
        git_dir = _read_pointer(dot_git, "gitdir:") or ""
        if not os.path.isdir(git_dir):
            raise RuntimeError(f"cannot resolve the git directory of worktree '{toplevel}' from its .git file")
        common_dir = _read_pointer(os.path.join(git_dir, "commondir")) or git_dir
        args += ["-v", f"{common_dir}:{common_dir}"]
        if git_dir != common_dir:
            args += ["-v", f"{git_dir}:{git_dir}"]  # why: the worktree's own git writes HEAD, index and FETCH_HEAD
        read_only = [dot_git, os.path.join(git_dir, "commondir"), os.path.join(git_dir, "gitdir")]
    problem = _container_write_problem(role, toplevel, git_dir, common_dir)
    if problem:
        raise RuntimeError(problem)
    read_only += _shared_read_only_paths(common_dir, git_dir)
    read_only.append(os.path.join(git_dir, "config.worktree"))
    if git_dir == common_dir:
        return args + _read_only_mount_args(read_only, toplevel, mountpoint, {})
    # why: made last, because an error after this point would leave the directory behind
    own_common_dir = make_container_common_dir(common_dir, mountpoint)
    replaced_sources = {os.path.join(git_dir, "commondir"): own_common_dir.pointer_file}
    args += _read_only_mount_args(read_only, toplevel, mountpoint, replaced_sources)
    return [*args, "-v", f"{own_common_dir.host_path}:{own_common_dir.container_path}:ro"]
