from __future__ import annotations

import contextlib
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import merge_commit_guard
from sandbox_executor.flow import resolved_merge_record, target_sync_merge
from sandbox_executor.flow.target_probe import probe_target
from sandbox_executor.flow.target_sync import sync_with_target
from sandbox_executor.flow.target_sync_result import SyncRequest, SyncResult
from sandbox_executor.flow.target_sync_resume import adopt_merge_in_progress

from tests.flow.test_stage5_host_records import (
    CONFLICTING,
    HIDDEN,
    LEDGER,
    RESOLVED_TEST,
    _adopted,
    _advance_target,
    _assert_parents,
    _move_head_to,
    _named_files,
    _sync_request,
)
from tests.flow.test_stage5_target_content import OWN, _commit, _git
from tests.flow.test_stage5_target_content import repo as repo

Patch = pytest.MonkeyPatch


class HostKilled(BaseException):
    pass


def _killed_during_the_push(monkeypatch: Patch) -> None:
    def killed(*_args: object, **_kwargs: object) -> None:
        raise HostKilled

    monkeypatch.setattr(target_sync_merge, "push_commit", killed)


def _commit_times_out_after_it_landed(monkeypatch: Patch) -> None:
    real_git = target_sync_merge.run_git

    def late(args: list[str], *rest: Any, **options: Any) -> subprocess.CompletedProcess[str]:
        answer = real_git(args, *rest, **options)
        if args[:2] == ["commit", "--no-edit"]:
            raise TimeoutError("Git command timed out after 60s: git commit")
        return answer

    monkeypatch.setattr(target_sync_merge, "run_git", late)


def _guard_cannot_remove_its_record(monkeypatch: Patch) -> None:
    def refused(_git: object, _record: object) -> None:
        raise merge_commit_guard._RecordNotRemoved("cannot lock ref")

    monkeypatch.setattr(merge_commit_guard, "_remove_record", refused)


STOPS = {
    "killed during the push": _killed_during_the_push,
    "commit times out after it landed": _commit_times_out_after_it_landed,
    "guard reference cannot be removed": _guard_cannot_remove_its_record,
}


@pytest.mark.parametrize("sync", [sync_with_target, _adopted], ids=["synced", "adopted"])
@pytest.mark.parametrize("stop", STOPS.values(), ids=STOPS.keys())
def test_a_sync_that_stops_after_its_merge_landed_leaves_the_resolved_files_recorded(
    repo: Path, stop: Callable[[Patch], None], sync: Callable[[SyncRequest], SyncResult], monkeypatch: Patch
) -> None:
    _advance_target(repo, **CONFLICTING)
    before = _git(repo, "rev-parse", "HEAD")
    stop(monkeypatch)

    with contextlib.suppress(HostKilled):
        assert sync(_sync_request(repo)).status == "blocked"

    _assert_parents(repo, before, _git(repo, "rev-parse", "main"))
    assert _named_files(repo) == (True, ())


def _killed_at_the_ledger_row(monkeypatch: Patch) -> None:
    def killed(*_args: object, **_kwargs: object) -> None:
        raise HostKilled

    monkeypatch.setattr(target_sync_merge, "append_sync_row", killed)


def _killed_at_the_commit(monkeypatch: Patch) -> None:
    real_git = target_sync_merge.run_git

    def killed(args: list[str], *rest: Any, **options: Any) -> subprocess.CompletedProcess[str]:
        if args[:2] == ["commit", "--no-edit"]:
            raise HostKilled
        return real_git(args, *rest, **options)

    monkeypatch.setattr(target_sync_merge, "run_git", killed)


def _killed_while_conflicts_are_confirmed(monkeypatch: Patch) -> None:
    def killed(*_args: object, **_kwargs: object) -> None:
        raise HostKilled

    monkeypatch.setattr(resolved_merge_record, "_confirmed_conflicts", killed)


def _killed_once_the_ledger_row_is_staged(monkeypatch: Patch) -> None:
    real_git = target_sync_merge.run_git

    def killed(args: list[str], *rest: Any, **options: Any) -> subprocess.CompletedProcess[str]:
        answer = real_git(args, *rest, **options)
        if args[:1] == ["add"]:
            raise HostKilled
        return answer

    monkeypatch.setattr(target_sync_merge, "run_git", killed)


@pytest.mark.parametrize("edited_afterwards", [False, True], ids=["resumed as it was", "edited before the resume"])
@pytest.mark.parametrize(
    "kill",
    [
        _killed_while_conflicts_are_confirmed,
        _killed_at_the_ledger_row,
        _killed_once_the_ledger_row_is_staged,
        _killed_at_the_commit,
    ],
)
def test_a_resume_after_a_stop_before_the_commit_keeps_only_the_edits_of_the_resolver(
    repo: Path, kill: Callable[[Patch], None], edited_afterwards: bool, monkeypatch: Patch
) -> None:
    # why: a test the resolver edits without a conflict is known only to the sync that was stopped
    _advance_target(repo, **CONFLICTING)
    with monkeypatch.context() as stopped:
        kill(stopped)
        with pytest.raises(HostKilled):
            sync_with_target(_sync_request(repo))
    if edited_afterwards:
        (repo / RESOLVED_TEST).write_text("edited\n")
        _git(repo, "add", "--", RESOLVED_TEST)

    adoption = adopt_merge_in_progress(_sync_request(repo))

    assert adoption is not None and adoption.action == "completed"
    assert _named_files(repo) == ((False, (RESOLVED_TEST,)) if edited_afterwards else (True, ()))


def test_a_commit_of_the_host_after_the_probe_does_not_stop_the_sync(repo: Path) -> None:
    _advance_target(repo, **CONFLICTING)
    probe = probe_target(str(repo), "main")
    _commit(repo, LEDGER, "{}\n")
    before = _git(repo, "rev-parse", "HEAD")

    result = sync_with_target(_sync_request(repo), probe=probe)

    assert (result.status, result.error) == ("merged", "")
    _assert_parents(repo, before, _git(repo, "rev-parse", "main"))
    assert _named_files(repo) == (True, ())


def _hook_before_the_commit(repo: Path, *lines: str) -> None:
    hooks = repo.parent / "hooks"
    hooks.mkdir()
    (hooks / "pre-commit").write_text("\n".join(["#!/bin/sh", 'rm -f "$0"', *lines, ""]))
    (hooks / "pre-commit").chmod(0o755)
    _git(repo, "config", "core.hooksPath", str(hooks))


@pytest.mark.parametrize(
    ("edited", "named"),
    [({RESOLVED_TEST: "edited\n"}, (RESOLVED_TEST,)), ({HIDDEN: "hidden\n"}, (HIDDEN, RESOLVED_TEST))],
    ids=["another resolution", "one more file"],
)
def test_a_record_whose_merge_never_landed_leaves_nothing_of_another_merge_out(
    repo: Path, edited: dict[str, str], named: tuple[str, ...]
) -> None:
    _advance_target(repo, **CONFLICTING)
    before = _git(repo, "rev-parse", "HEAD")
    _hook_before_the_commit(repo, "exit 1")
    assert sync_with_target(_sync_request(repo)).status == "blocked"
    assert list((repo.parent / "home" / ".holon" / "flow-trust" / "flow-merges").iterdir())

    _git(repo, "reset", "-q", "--hard", before)
    for path, text in {OWN: "resolved\n", RESOLVED_TEST: "resolved\n", **edited}.items():
        _commit(repo, path, text)
    _move_head_to(repo, "HEAD", before, "main")

    assert _named_files(repo) == (False, named)


def test_a_file_a_commit_hook_changed_in_the_merge_does_not_lose_the_record(repo: Path) -> None:
    _advance_target(repo, **CONFLICTING)
    _hook_before_the_commit(repo, f"echo formatted >> {RESOLVED_TEST}", f"git add {RESOLVED_TEST}")

    assert sync_with_target(_sync_request(repo)).status == "merged"

    assert _git(repo, "show", f"HEAD:{RESOLVED_TEST}") == "resolved\nformatted"
    assert _named_files(repo) == (True, ())
