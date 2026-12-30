from __future__ import annotations

import os
import struct
import sys
from pathlib import Path

import pytest
from sandbox_executor import git_flow, git_flow_worktrees

from tests.process_helpers import checked_git
from tests.worktree_repo_templates import build_primary_with_remote, copy_of

MOUNT = "/sandbox/workspace"


def prepare_sandbox_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> Path:
    # why: the host user plays the container user, so the write preflight holds whatever uid runs the tests
    monkeypatch.setattr(git_flow, "SANDBOX_CONTAINER_UID", os.getuid())
    monkeypatch.setattr(git_flow, "SANDBOX_CONTAINER_GID", os.getgid())
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Holon Test")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "test@holon.com")
    # why: built once per run under the isolated git environment above, then copied for speed
    copy_of(tmp_path_factory, tmp_path, "host-worktree-sandbox-repo", build_primary_with_remote)
    return (tmp_path / "repo").resolve()


def create_flow_worktree(repo: Path) -> Path:
    path = repo.parent / "flow-demo"
    checked_git(repo, "worktree", "add", "-q", "-b", "flow-demo", str(path))
    return path.resolve()


repo = pytest.fixture(prepare_sandbox_repo)
flow_worktree = pytest.fixture(create_flow_worktree)


def _mount_pairs(args: list[str]) -> list[str]:
    assert args[::2] == ["-v"] * (len(args) // 2), args
    return args[1::2]


def _host_writable(args: list[str], host_path: str) -> bool:
    # why: docker layers a deeper destination over a shallower one, so the deepest covering mount decides ro or rw
    table = [(pair.split(":")[0], pair.split(":")[1], pair.endswith(":ro")) for pair in _mount_pairs(args)]

    def effective_read_only(container_path: str) -> bool:
        covering = [m for m in table if container_path == m[1] or container_path.startswith(m[1] + "/")]
        return max(covering, key=lambda m: len(m[1]))[2]

    return any(
        (host_path == source or host_path.startswith(source + "/"))
        and not effective_read_only(destination + host_path[len(source) :])
        for source, destination, _ in table
    )


def _worktrees(repo: Path) -> list[str]:
    return [
        line[len("worktree ") :] for line in checked_git(repo, "worktree", "list", "--porcelain").splitlines() if line
    ]


def test_a_linked_worktree_mounts_its_git_dirs_at_host_paths_and_overlays_git_code_paths_read_only(
    repo: Path, flow_worktree: Path
) -> None:
    common = repo / ".git"
    git_dir = common / "worktrees" / "flow-demo"

    mounts = _mount_pairs(git_flow.sandbox_worktree_mounts(str(flow_worktree), MOUNT))

    [own_common_dir] = (Path.home() / ".holon" / "tmp" / "git-common").iterdir()
    assert mounts == [
        f"{flow_worktree}:{MOUNT}",
        # why: the .git pointer names these host paths, so they are mounted at the identical path in the container
        f"{common}:{common}",
        # why: the own admin dir is re-mounted read-write over the read-only worktrees/ overlay (deeper mount wins)
        f"{git_dir}:{git_dir}",
        # why: nothing the container writes may later run code on the host
        f"{flow_worktree / '.git'}:{MOUNT}/.git:ro",
        # why: git in the container finds its own common directory only through this pointer
        f"{own_common_dir / 'commondir'}:{git_dir / 'commondir'}:ro",
        f"{git_dir / 'gitdir'}:{git_dir / 'gitdir'}:ro",
        f"{common / 'config'}:{common / 'config'}:ro",
        f"{common / 'config.worktree'}:{common / 'config.worktree'}:ro",
        f"{common / 'hooks'}:{common / 'hooks'}:ro",
        f"{common / 'modules'}:{common / 'modules'}:ro",
        f"{common / 'worktrees'}:{common / 'worktrees'}:ro",
        # why: whole directories, not single files, so a new host-read file cannot be planted beside the known ones
        f"{common / 'objects' / 'info'}:{common / 'objects' / 'info'}:ro",
        f"{common / 'info'}:{common / 'info'}:ro",
        # why: refs/ stays writable for loose refs; shallow is a directory because an empty FILE marks it shallow
        f"{common / 'refs' / 'replace'}:{common / 'refs' / 'replace'}:ro",
        f"{common / 'packed-refs'}:{common / 'packed-refs'}:ro",
        f"{common / 'shallow'}:{common / 'shallow'}:ro",
        # why: an absent rr-cache gets a zero-length FILE stand-in; a created directory would turn host rerere on
        f"{common / 'rr-cache'}:{common / 'rr-cache'}:ro",
        # why: the common HEAD and index belong to the primary checkout; absent transient state gets no overlay
        f"{common / 'HEAD'}:{common / 'HEAD'}:ro",
        f"{common / 'index'}:{common / 'index'}:ro",
        f"{git_dir / 'config.worktree'}:{git_dir / 'config.worktree'}:ro",
        f"{own_common_dir / 'common'}:{MOUNT}-git-common:ro",
    ]
    # why: a zero-length FILE is inert for host git and cannot be replaced as a read-only mountpoint in-container
    assert (common / "rr-cache").is_file()
    assert (common / "rr-cache").read_text(encoding="utf-8") == ""
    assert (flow_worktree / ".git").read_text(encoding="utf-8").strip() == f"gitdir: {git_dir}"
    assert checked_git(flow_worktree, "rev-parse", "HEAD") == checked_git(repo, "rev-parse", "HEAD")
    assert checked_git(flow_worktree, "status", "--porcelain") == ""


def test_a_primary_checkout_needs_no_extra_git_mount_but_still_protects_config_and_hooks(repo: Path) -> None:
    checked_git(repo, "checkout", "-q", "-b", "feature")

    args = git_flow.sandbox_worktree_mounts(str(repo), MOUNT)

    assert _mount_pairs(args) == [
        f"{repo}:{MOUNT}",
        f"{repo / '.git' / 'config'}:{MOUNT}/.git/config:ro",
        f"{repo / '.git' / 'config.worktree'}:{MOUNT}/.git/config.worktree:ro",
        f"{repo / '.git' / 'hooks'}:{MOUNT}/.git/hooks:ro",
        f"{repo / '.git' / 'modules'}:{MOUNT}/.git/modules:ro",
        f"{repo / '.git' / 'worktrees'}:{MOUNT}/.git/worktrees:ro",
        f"{repo / '.git' / 'objects' / 'info'}:{MOUNT}/.git/objects/info:ro",
        f"{repo / '.git' / 'info'}:{MOUNT}/.git/info:ro",
        f"{repo / '.git' / 'refs' / 'replace'}:{MOUNT}/.git/refs/replace:ro",
        f"{repo / '.git' / 'packed-refs'}:{MOUNT}/.git/packed-refs:ro",
        f"{repo / '.git' / 'shallow'}:{MOUNT}/.git/shallow:ro",
        f"{repo / '.git' / 'rr-cache'}:{MOUNT}/.git/rr-cache:ro",
    ]
    # why: the primary's own per-worktree state stays writable for in-container commits; overlays are gated to linked
    assert _host_writable(args, str(repo / ".git" / "HEAD"))
    assert _host_writable(args, str(repo / ".git" / "index"))
    assert _host_writable(args, str(repo / ".git" / "FETCH_HEAD"))
    assert _host_writable(args, str(repo / ".git" / "rebase-merge" / "git-rebase-todo"))
    assert _host_writable(args, str(repo / ".git" / "sequencer" / "todo"))
    # why: absent paths are created before overlaying so the container cannot create them; shallow as a directory
    # why: (an empty file marks the repo shallow) and rr-cache as an empty file (a directory turns host rerere on)
    assert (repo / ".git" / "worktrees").is_dir()
    assert (repo / ".git" / "config.worktree").read_text(encoding="utf-8") == ""
    assert (repo / ".git" / "objects" / "info").is_dir()
    assert (repo / ".git" / "info").is_dir()
    assert (repo / ".git" / "refs" / "replace").is_dir()
    # why: the header line avoids the emptyPackedRefsFile warning host 'git fsck' reports for a zero-byte file
    packed_refs = (repo / ".git" / "packed-refs").read_text(encoding="utf-8")
    assert packed_refs == "# pack-refs with: peeled fully-peeled sorted \n"
    assert (repo / ".git" / "shallow").is_dir()
    assert (repo / ".git" / "rr-cache").is_file()
    assert (repo / ".git" / "rr-cache").read_text(encoding="utf-8") == ""
    for planted in (
        repo / ".git" / "info" / "grafts",
        repo / ".git" / "objects" / "info" / "commit-graph",
        repo / ".git" / "objects" / "info" / "commit-graphs" / "commit-graph-chain",
        repo / ".git" / "refs" / "replace" / "0123456789abcdef0123456789abcdef01234567",
        repo / ".git" / "packed-refs",
        repo / ".git" / "shallow",
        repo / ".git" / "rr-cache",
        repo / ".git" / "rr-cache" / "0123456789abcdef0123456789abcdef01234567" / "postimage",
    ):
        assert not _host_writable(args, str(planted)), planted
    assert checked_git(repo, "rev-parse", "--is-shallow-repository") == "false"
    checked_git(repo, "fetch", "-q", "origin")
    assert checked_git(repo, "log", "--oneline", "-1")


@pytest.mark.parametrize("enabled", ["true", "yes", "1", "on"])
def test_rr_cache_is_a_read_only_empty_directory_when_host_rerere_is_enabled(repo: Path, enabled: str) -> None:
    # why: a stand-in FILE would make a conflicting host merge die ('could not create directory') and break 'git gc'
    checked_git(repo, "checkout", "-q", "-b", "feature")
    checked_git(repo, "config", "rerere.enabled", enabled)

    args = git_flow.sandbox_worktree_mounts(str(repo), MOUNT)

    assert (repo / ".git" / "rr-cache").is_dir()
    assert list((repo / ".git" / "rr-cache").iterdir()) == []
    assert f"{repo / '.git' / 'rr-cache'}:{MOUNT}/.git/rr-cache:ro" in _mount_pairs(args)
    assert not _host_writable(args, str(repo / ".git" / "rr-cache" / "0123456789abcdef" / "postimage"))


def test_a_stand_in_rr_cache_file_from_an_earlier_mount_is_replaced_by_a_directory_once_rerere_is_enabled(
    repo: Path,
) -> None:
    checked_git(repo, "checkout", "-q", "-b", "feature")
    (repo / ".git" / "rr-cache").write_text("", encoding="utf-8")
    checked_git(repo, "config", "rerere.enabled", "true")

    git_flow.sandbox_worktree_mounts(str(repo), MOUNT)

    assert (repo / ".git" / "rr-cache").is_dir()


def test_rr_cache_is_an_inert_read_only_file_when_host_rerere_is_disabled_or_unset(repo: Path) -> None:
    checked_git(repo, "checkout", "-q", "-b", "feature")
    for setting in (None, "false"):
        if setting is not None:
            checked_git(repo, "config", "rerere.enabled", setting)

        args = git_flow.sandbox_worktree_mounts(str(repo), MOUNT)

        assert f"{repo / '.git' / 'rr-cache'}:{MOUNT}/.git/rr-cache:ro" in _mount_pairs(args)
        assert (repo / ".git" / "rr-cache").is_file()
        assert (repo / ".git" / "rr-cache").read_text(encoding="utf-8") == ""
        (repo / ".git" / "rr-cache").unlink()


def test_a_non_empty_rr_cache_file_is_refused_when_host_rerere_is_enabled(repo: Path) -> None:
    checked_git(repo, "checkout", "-q", "-b", "feature")
    checked_git(repo, "config", "rerere.enabled", "true")
    (repo / ".git" / "rr-cache").write_text("stray\n", encoding="utf-8")

    with pytest.raises(RuntimeError, match=r"non-empty regular file but rerere is enabled"):
        git_flow.sandbox_worktree_mounts(str(repo), MOUNT)

    assert (repo / ".git" / "rr-cache").is_file()
    assert (repo / ".git" / "rr-cache").read_text(encoding="utf-8") == "stray\n"


def test_a_sibling_worktree_admin_dirs_are_unwritable_while_own_admin_and_object_database_stay_writable(
    repo: Path, flow_worktree: Path
) -> None:
    # why: host git reads a sibling's pointer and config files on its next command there
    sibling = repo.parent / "sibling"
    checked_git(repo, "worktree", "add", "-q", "-b", "sibling", str(sibling))
    common = repo / ".git"
    own = common / "worktrees" / "flow-demo"
    sib = common / "worktrees" / "sibling"
    # why: a container-writable rebase-merge/git-rebase-todo is host code execution: 'git rebase --continue' runs exec
    head = checked_git(repo, "rev-parse", "HEAD")
    for transient in ("FETCH_HEAD", "MERGE_HEAD", "ORIG_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "REBASE_HEAD"):
        (common / transient).write_text(head + "\n", encoding="utf-8")
    (common / "AUTO_MERGE").write_text(head + "\n", encoding="utf-8")
    (common / "MERGE_MSG").write_text("merge msg\n", encoding="utf-8")
    (common / "MERGE_MODE").write_text("", encoding="utf-8")
    (common / "MERGE_AUTOSTASH").write_text(head + "\n", encoding="utf-8")
    (common / "MERGE_RR").write_text("0123456789abcdef0123456789abcdef01234567\tREADME.md\n", encoding="utf-8")
    (common / "SQUASH_MSG").write_text("squash msg\n", encoding="utf-8")
    (common / "BISECT_LOG").write_text("git bisect start\n", encoding="utf-8")
    (common / "BISECT_START").write_text("main\n", encoding="utf-8")
    (common / "BISECT_EXPECTED_REV").write_text(head + "\n", encoding="utf-8")
    (common / "BISECT_ANCESTORS_OK").write_text("", encoding="utf-8")
    (common / "BISECT_NAMES").write_text("\n", encoding="utf-8")
    (common / "BISECT_TERMS").write_text("bad\ngood\n", encoding="utf-8")
    (common / "BISECT_HEAD").write_text(head + "\n", encoding="utf-8")
    (common / "BISECT_FIRST_PARENT").write_text("", encoding="utf-8")
    # why: a container-rewritten postimage would be applied silently to the maintainer's next conflicting host merge
    (common / "rr-cache" / "0123456789abcdef0123456789abcdef01234567").mkdir(parents=True)
    (common / "rr-cache" / "0123456789abcdef0123456789abcdef01234567" / "postimage").write_text(
        "resolved\n", encoding="utf-8"
    )
    (common / "rebase-merge").mkdir()
    (common / "rebase-merge" / "git-rebase-todo").write_text("exec true\n", encoding="utf-8")
    (common / "rebase-apply").mkdir()
    (common / "rebase-apply" / "next").write_text("1\n", encoding="utf-8")
    (common / "sequencer").mkdir()
    (common / "sequencer" / "todo").write_text(f"pick {head} subject\n", encoding="utf-8")

    args = git_flow.sandbox_worktree_mounts(str(flow_worktree), MOUNT)

    for path in (
        sib,
        sib / "commondir",
        sib / "gitdir",
        sib / "HEAD",
        sib / "index",
        sib / "config.worktree",
        sib / "planted-new-file",
        common / "worktrees",
        common / "worktrees" / "planted-new-worktree",
    ):
        assert not _host_writable(args, str(path)), path
    for path in (
        common / "config",
        common / "config.worktree",
        common / "hooks" / "pre-commit",
        common / "modules",
        own / "commondir",
        own / "gitdir",
        own / "config.worktree",
        common / "objects" / "info" / "alternates",
        common / "objects" / "info" / "commit-graph",
        common / "objects" / "info" / "commit-graphs" / "commit-graph-chain",
        common / "info" / "exclude",
        common / "info" / "attributes",
        common / "info" / "grafts",
        # why: a sibling's MERGE_RR lives in its worktrees/<name>/ admin dir, covered by the worktrees/ overlay
        common / "refs" / "replace",
        common / "refs" / "replace" / "0123456789abcdef0123456789abcdef01234567",
        common / "packed-refs",
        common / "shallow",
        common / "rr-cache",
        common / "rr-cache" / "0123456789abcdef0123456789abcdef01234567" / "postimage",
        common / "HEAD",
        common / "index",
        common / "FETCH_HEAD",
        common / "MERGE_HEAD",
        common / "MERGE_MSG",
        common / "MERGE_MODE",
        common / "ORIG_HEAD",
        common / "CHERRY_PICK_HEAD",
        common / "REVERT_HEAD",
        common / "REBASE_HEAD",
        common / "AUTO_MERGE",
        common / "MERGE_AUTOSTASH",
        common / "MERGE_RR",
        common / "SQUASH_MSG",
        common / "BISECT_LOG",
        common / "BISECT_START",
        common / "BISECT_EXPECTED_REV",
        common / "BISECT_ANCESTORS_OK",
        common / "BISECT_NAMES",
        common / "BISECT_TERMS",
        common / "BISECT_HEAD",
        common / "BISECT_FIRST_PARENT",
        common / "rebase-merge",
        common / "rebase-merge" / "git-rebase-todo",
        common / "rebase-apply",
        common / "rebase-apply" / "next",
        common / "sequencer",
        common / "sequencer" / "todo",
        flow_worktree / ".git",
    ):
        assert not _host_writable(args, str(path)), path
    [own_common_dir] = (Path.home() / ".holon" / "tmp" / "git-common").iterdir()
    for path in (own_common_dir / "commondir", own_common_dir / "common", *(own_common_dir / "common").iterdir()):
        assert not _host_writable(args, str(path)), path
    assert not _host_writable(args, str(own_common_dir / "common" / "planted-new-file"))
    # why: fetch, commit and push write loose refs; only ref deletion and pack-refs rewrite packed-refs
    for path in (
        own / "HEAD",
        own / "index",
        own / "FETCH_HEAD",
        common / "objects",
        common / "refs",
        common / "refs" / "heads" / "flow-demo",
        flow_worktree / "README.md",
    ):
        assert _host_writable(args, str(path)), path


def test_a_primary_checkout_with_linked_worktrees_keeps_their_admin_dirs_unwritable(repo: Path) -> None:
    # why: the linked worktrees' admin dirs are reachable through the primary's read-write workspace mount
    linked = repo.parent / "linked"
    checked_git(repo, "worktree", "add", "-q", "-b", "linked", str(linked))
    checked_git(repo, "checkout", "-q", "-b", "feature")
    admin = repo / ".git" / "worktrees" / "linked"

    args = git_flow.sandbox_worktree_mounts(str(repo), MOUNT)

    for path in (admin, admin / "commondir", admin / "gitdir", admin / "HEAD", repo / ".git" / "worktrees"):
        assert not _host_writable(args, str(path)), path
    for path in (
        repo / ".git" / "info" / "exclude",
        repo / ".git" / "info" / "attributes",
        repo / ".git" / "info" / "grafts",
        repo / ".git" / "objects" / "info" / "commit-graph",
        repo / ".git" / "refs" / "replace",
        repo / ".git" / "packed-refs",
        repo / ".git" / "shallow",
    ):
        assert not _host_writable(args, str(path)), path
    for path in (repo / ".git" / "HEAD", repo / ".git" / "index", repo / ".git" / "objects", repo / ".git" / "refs"):
        assert _host_writable(args, str(path)), path


@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("none", "needs an explicit target worktree"),
        ("missing", "does not exist"),
        ("plain-dir", "is not inside a git working tree"),
        ("bare", "is a bare repository"),
        ("default-branch", "has the default branch 'main' checked out"),
    ],
)
def test_a_only_an_attached_non_default_branch_worktree_is_ever_mounted(
    repo: Path, tmp_path: Path, case: str, message: str
) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    target = {
        "none": None,
        "missing": str(tmp_path / "gone"),
        "plain-dir": str(plain),
        "bare": str(tmp_path / "remote.git"),
        "default-branch": str(repo),
    }[case]

    with pytest.raises(RuntimeError, match=message):
        git_flow.sandbox_worktree_mounts(target, MOUNT)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the uid preflight applies to Linux bind mounts")
def test_a_a_worktree_the_container_uid_cannot_write_is_refused_before_any_container_starts(
    flow_worktree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # why: reproduces a CI runner whose uid 1001 owns a 0755 worktree that the image's uid cannot write
    monkeypatch.setattr(git_flow, "SANDBOX_CONTAINER_UID", os.getuid() + 1)
    monkeypatch.setattr(git_flow, "SANDBOX_CONTAINER_GID", os.getgid() + 1)
    common = flow_worktree.parent / "repo" / ".git"
    git_dirs = (flow_worktree, common, common / "worktrees" / "flow-demo")
    for path in git_dirs:
        path.chmod(0o755)

    with pytest.raises(RuntimeError, match=rf"runs as uid {os.getuid() + 1}.*cannot write.*{flow_worktree}"):
        git_flow.sandbox_worktree_mounts(str(flow_worktree), MOUNT)

    monkeypatch.setattr(git_flow, "SANDBOX_CONTAINER_GID", os.getgid())
    for path in git_dirs:
        path.chmod(0o775)
    assert git_flow.sandbox_worktree_mounts(str(flow_worktree), MOUNT)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the uid preflight applies to Linux bind mounts")
def test_a_a_named_user_acl_grants_the_container_uid_write_access(
    flow_worktree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # why: mirrors the 'setfacl -m u:<uid>:rwX' fix the refusal message recommends
    uid = os.getuid() + 1
    monkeypatch.setattr(git_flow, "SANDBOX_CONTAINER_UID", uid)
    monkeypatch.setattr(git_flow, "SANDBOX_CONTAINER_GID", os.getgid() + 1)
    common = flow_worktree.parent / "repo" / ".git"
    for path in (flow_worktree, common, common / "worktrees" / "flow-demo"):
        path.chmod(0o755)

    def acl(user_perm: int, mask_perm: int) -> bytes:
        none = 0xFFFFFFFF
        entries = [(0x01, 7, none), (0x02, user_perm, uid), (0x04, 5, none), (0x10, mask_perm, none), (0x20, 5, none)]
        return struct.pack("<I", 2) + b"".join(struct.pack("<HHI", *entry) for entry in entries)

    monkeypatch.setattr(git_flow.os, "getxattr", lambda path, name: acl(7, 7), raising=False)
    assert git_flow.sandbox_worktree_mounts(str(flow_worktree), MOUNT)

    for user_perm, mask_perm in ((7, 5), (5, 7)):
        blob = acl(user_perm, mask_perm)
        monkeypatch.setattr(git_flow.os, "getxattr", lambda path, name, blob=blob: blob, raising=False)
        with pytest.raises(RuntimeError, match=rf"runs as uid {uid}.*cannot write"):
            git_flow.sandbox_worktree_mounts(str(flow_worktree), MOUNT)


def test_g_a_resumed_run_reuses_the_existing_flow_worktree(repo: Path, flow_worktree: Path) -> None:
    before = _worktrees(repo)

    reused = git_flow_worktrees.ensure_flow_worktree_off_default(str(repo), "demo", "main")

    assert reused == str(flow_worktree)
    assert _worktrees(repo) == before


def test_g_a_pr_review_reuses_the_flow_worktree_and_never_creates_a_pr_worktree(
    repo: Path, flow_worktree: Path
) -> None:
    checked_git(flow_worktree, "push", "-q", "origin", "flow-demo")
    before = _worktrees(repo)

    assert git_flow_worktrees.ensure_pr_worktree(str(repo), 42, "flow-demo") == str(flow_worktree)
    assert git_flow_worktrees.resolve_review_worktree(str(repo), "flow-demo", 42) == str(flow_worktree)
    assert git_flow_worktrees.resolve_review_worktree(str(flow_worktree), "flow-demo", 42) == str(flow_worktree)

    assert _worktrees(repo) == before
    assert not list(repo.parent.glob("pr42-*"))


def test_g_a_pr_without_any_worktree_gets_a_pr_worktree_of_its_head_branch(repo: Path) -> None:
    checked_git(repo, "push", "-q", "origin", "main:refs/heads/feature/z")

    path = git_flow_worktrees.ensure_pr_worktree(str(repo), 7, "feature/z")

    assert path == str(repo.parent / "pr7-feature-z")
    assert checked_git(path, "symbolic-ref", "--short", "HEAD") == "feature/z"
    assert git_flow_worktrees.ensure_pr_worktree(str(repo), 7, "feature/z") == path


def test_g_a_branch_target_without_a_worktree_is_refused_not_provisioned(repo: Path) -> None:
    before = _worktrees(repo)

    with pytest.raises(RuntimeError, match="No worktree has branch 'feature/q' checked out"):
        git_flow_worktrees.resolve_review_worktree(str(repo), "feature/q")

    assert _worktrees(repo) == before


def test_g_ephemeral_reviewer_worktrees_are_removed_and_pruned_even_on_error(flow_worktree: Path) -> None:
    rev = Path(f"{flow_worktree}-rev2")

    with (
        pytest.raises(RuntimeError, match="reviewer crashed"),
        git_flow_worktrees.ephemeral_reviewer_worktree(str(flow_worktree), 2) as path,
    ):
        assert path == str(rev)
        assert checked_git(path, "rev-parse", "HEAD") == checked_git(flow_worktree, "rev-parse", "HEAD")
        raise RuntimeError("reviewer crashed")

    assert not rev.exists()
    assert str(rev) not in _worktrees(flow_worktree)


def test_g_a_survivor_reviewer_worktree_from_a_crash_is_replaced(flow_worktree: Path) -> None:
    survivor = git_flow_worktrees.provision_reviewer_worktree(str(flow_worktree), 1)
    (Path(survivor) / "leftover.txt").write_text("from a crashed turn\n", encoding="utf-8")

    fresh = git_flow_worktrees.provision_reviewer_worktree(str(flow_worktree), 1)

    assert fresh == survivor
    assert not (Path(fresh) / "leftover.txt").exists()
    git_flow_worktrees.prune_reviewer_worktree(str(flow_worktree), 1)
    assert not Path(fresh).exists()
    with pytest.raises(ValueError, match="positive integer"):
        git_flow_worktrees.provision_reviewer_worktree(str(flow_worktree), 0)


def test_h_a_repository_with_worktree_config_enabled_is_never_mounted(repo: Path, flow_worktree: Path) -> None:
    # why: git would read every worktree's config.worktree, and the container can create one in the writable git dir
    checked_git(repo, "config", "extensions.worktreeConfig", "true")

    with pytest.raises(RuntimeError, match=r"extensions\.worktreeConfig enabled"):
        git_flow.sandbox_worktree_mounts(str(flow_worktree), MOUNT)
