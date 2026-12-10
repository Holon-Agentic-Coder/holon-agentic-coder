from __future__ import annotations

import os

from sandbox_executor.git import run_git

_HOST_READ_ADMIN_DIRS: tuple[tuple[str, ...], ...] = (
    ("hooks",),
    ("modules",),
    ("worktrees",),
    ("objects", "info"),  # why: host-read alternates and commit-graph; objects/ itself stays writable
    ("info",),  # why: no in-container fetch, commit, push, gc or repack writes these
    ("refs", "replace"),
)
_PACKED_REFS_HEADER = "# pack-refs with: peeled fully-peeled sorted \n"
_PRIMARY_WORKTREE_STATE_ENTRIES: tuple[str, ...] = (
    "HEAD",
    "index",
    "FETCH_HEAD",
    "MERGE_HEAD",
    "MERGE_MSG",
    "MERGE_MODE",
    "MERGE_AUTOSTASH",
    "ORIG_HEAD",
    "CHERRY_PICK_HEAD",
    "REVERT_HEAD",
    "SQUASH_MSG",
    "AUTO_MERGE",
    "MERGE_RR",
    "REBASE_HEAD",
    "rebase-merge",
    "rebase-apply",
    "sequencer",
    "BISECT_LOG",
    "BISECT_START",
    "BISECT_EXPECTED_REV",
    "BISECT_ANCESTORS_OK",
    "BISECT_NAMES",
    "BISECT_TERMS",
    "BISECT_FIRST_PARENT",
    "BISECT_HEAD",
)


def _is_rerere_enabled(common_dir: str) -> bool:
    rerere_res = run_git(["--git-dir", common_dir, "config", "--type=bool", "--get", "rerere.enabled"], check=False)
    return rerere_res.returncode == 0 and rerere_res.stdout.strip() == "true"


def _ensure_inert_shallow_sentinel(common_dir: str) -> str:
    shallow = os.path.join(common_dir, "shallow")
    if not os.path.isfile(shallow):
        os.makedirs(shallow, exist_ok=True)
    return shallow


def _ensure_rerere_cache_sentinel(common_dir: str) -> str:
    rr_cache = os.path.join(common_dir, "rr-cache")
    if _is_rerere_enabled(common_dir):
        if os.path.isfile(rr_cache) and os.path.getsize(rr_cache) == 0:
            os.remove(rr_cache)
        if os.path.exists(rr_cache) and not os.path.isdir(rr_cache):
            raise RuntimeError(
                f"{rr_cache} is a non-empty regular file but rerere is enabled: host git needs a directory there; "
                "remove the stray file and retry"
            )
        os.makedirs(rr_cache, exist_ok=True)
    elif not os.path.isdir(rr_cache):
        open(rr_cache, "a", encoding="utf-8").close()  # why: an empty file is inert; enabling rerere later fails loudly
    return rr_cache


def _ensure_host_read_config_files(common_dir: str, git_dir: str) -> None:
    for path in dict.fromkeys(
        (
            os.path.join(common_dir, "config"),
            os.path.join(common_dir, "config.worktree"),
            os.path.join(git_dir, "config.worktree"),
        )
    ):
        open(path, "a", encoding="utf-8").close()


def _ensure_inert_packed_refs(common_dir: str) -> str:
    packed_refs = os.path.join(common_dir, "packed-refs")
    if not os.path.exists(packed_refs):
        with open(packed_refs, "w", encoding="utf-8") as handle:
            handle.write(_PACKED_REFS_HEADER)
    return packed_refs


def _common_dir_read_only_overlays(common_dir: str, git_dir: str) -> list[str]:
    for parts in _HOST_READ_ADMIN_DIRS:
        os.makedirs(os.path.join(common_dir, *parts), exist_ok=True)
    shallow = _ensure_inert_shallow_sentinel(common_dir)
    rr_cache = _ensure_rerere_cache_sentinel(common_dir)
    _ensure_host_read_config_files(common_dir, git_dir)
    packed_refs = _ensure_inert_packed_refs(common_dir)
    overlays = [
        os.path.join(common_dir, "config"),
        os.path.join(common_dir, "config.worktree"),
        *(os.path.join(common_dir, *parts) for parts in _HOST_READ_ADMIN_DIRS),
        packed_refs,  # why: only ref deletion and gc rewrite it; role containers run neither
        shallow,  # why: shallowing this full clone later fails loudly, never silently
        rr_cache,
    ]
    if git_dir != common_dir:  # why: the primary checkout's own state must stay writable
        overlays += [os.path.join(common_dir, name) for name in _PRIMARY_WORKTREE_STATE_ENTRIES]
    return overlays
