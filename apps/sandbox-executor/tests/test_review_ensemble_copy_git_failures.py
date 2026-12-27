from __future__ import annotations

import functools
import json
import logging
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import review_ensemble, review_ensemble_isolation
from sandbox_executor.flow.review.stall_guard import _handle_all_stall_round
from sandbox_executor.git import GitCommandError, run_git
from sandbox_executor.review_ensemble_copy import CopyConfig, prepare_reviewer_copy
from sandbox_executor.review_ensemble_copy_git import optional_answer
from sandbox_executor.review_ensemble_types import MAX_REASON_CHARS, ReviewerResult
from sandbox_executor.review_failure import OnceSleeper

from tests.flow.review.test_stall_guard import _stub_round
from tests.test_review_ensemble_copy import _commit_file, _git, _init_repo_with_lineage, _make_request

LEDGER_DIR = "holon-knowledge/ledger"
GIT_WORDS = "error: could not lock config file .git/config\nfatal: a message that no list of known messages holds"


class _GitFailingAt:
    def __init__(self, failing_calls: range, recorded: dict[str, subprocess.CompletedProcess[str]]) -> None:
        self.failing_calls = failing_calls
        self.recorded = recorded
        self.commands: list[str] = []

    def __call__(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        position = len(self.commands)
        command = " ".join(args)
        self.commands.append(command)
        if command not in self.recorded:
            self.recorded[command] = run_git(args, **kwargs)
        if position not in self.failing_calls:
            return self.recorded[command]
        if kwargs.get("check", True):
            raise GitCommandError(128, command, GIT_WORDS)
        return subprocess.CompletedProcess(args, 128, "", GIT_WORDS)


def _repo_with_every_kind_of_read(tmp_path: Path) -> tuple[Path, str]:
    repo, _ = _init_repo_with_lineage(tmp_path)
    _git(repo, "rm", "--quiet", f"{LEDGER_DIR}/plans.jsonl")
    row = {"plan_id": "P-200", "plan_branch": "I-100/P-200/_", "intent_branch": "I-100/_"}
    head_sha = _commit_file(repo, f"{LEDGER_DIR}/pending/plans/I-100.jsonl", json.dumps(row) + "\n", "pending plan row")
    return repo, head_sha


def _state_of(repo: Path) -> tuple[str, str, str]:
    config = (repo / ".git" / "config").read_text(encoding="utf-8")
    return _git(repo, "for-each-ref"), config, _git(repo, "status", "--porcelain", "--branch")


def _state_of_copy(tree: Path) -> tuple[str, str]:
    config = (tree / ".git" / "config").read_text(encoding="utf-8")
    return _git(tree, "show-ref", "--head"), config


def test_a_copy_is_made_again_when_any_one_of_its_git_commands_fails_once(tmp_path: Path) -> None:
    repo, head_sha = _repo_with_every_kind_of_read(tmp_path)
    request = _make_request(repo, head_sha, base_ref="main")
    tree = tmp_path / "copy"
    waits: list[float] = []
    recorded: dict[str, subprocess.CompletedProcess[str]] = {}
    healthy = _GitFailingAt(range(0), recorded)
    prepare_reviewer_copy(request, str(tree), config=CopyConfig(sleep=waits.append, git=healthy))
    assert waits == []
    assert {"rev-parse", "symbolic-ref", "for-each-ref", "show", "ls-tree", "fetch", "remote"} <= {
        command.split()[0] for command in healthy.commands
    }

    def wait_without_a_partial_copy(seconds: float) -> None:
        assert not tree.exists()
        waits.append(seconds)

    not_repeated: list[str] = []
    for position, command in enumerate(healthy.commands):
        shutil.rmtree(tree)
        waits.clear()
        failing_once = _GitFailingAt(range(position, position + 1), recorded)
        config = CopyConfig(sleep=wait_without_a_partial_copy, git=failing_once)
        prepare_reviewer_copy(request, str(tree), config=config)
        assert failing_once.commands[-len(healthy.commands) :] == healthy.commands, command
        if waits != [5.0]:
            not_repeated.append(command)

    # why: git show fails for an absent file anyway, and the listing that follows it proves the file absent
    assert not_repeated == [f"show {head_sha}:{LEDGER_DIR}/plans.jsonl"]


@pytest.mark.parametrize("failing_command", ["rev-parse --path-format=absolute", "for-each-ref --format=%(refname) "])
def test_the_copy_made_again_equals_a_healthy_one_and_leaves_the_repository_alone(
    tmp_path: Path, failing_command: str
) -> None:
    repo, head_sha = _repo_with_every_kind_of_read(tmp_path)
    request = _make_request(repo, head_sha, base_ref="main")
    source_before = _state_of(repo)
    healthy = _GitFailingAt(range(0), {})
    prepare_reviewer_copy(request, str(tmp_path / "healthy"), config=CopyConfig(git=healthy))
    position = next(index for index, name in enumerate(healthy.commands) if name.startswith(failing_command))
    waits: list[float] = []
    calls = 0

    def real_git_failing_once(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal calls
        calls += 1
        if calls == position + 1:
            raise GitCommandError(128, " ".join(args), GIT_WORDS)
        return run_git(args, **kwargs)

    config = CopyConfig(sleep=waits.append, git=real_git_failing_once)
    prepare_reviewer_copy(request, str(tmp_path / "again"), config=config)

    assert waits == [5.0]
    assert _state_of_copy(tmp_path / "again") == _state_of_copy(tmp_path / "healthy")
    assert _state_of(repo) == source_before


def test_a_detached_head_and_a_missing_origin_are_answers_and_a_failed_read_is_not(tmp_path: Path) -> None:
    repo, head_sha = _init_repo_with_lineage(tmp_path)
    _git(repo, "checkout", "--quiet", "--detach")
    _git(repo, "remote", "remove", "origin")
    detached: list[str] = ["symbolic-ref", "--short", "-q", "HEAD"]
    no_origin: list[str] = ["remote", "get-url", "origin"]

    assert optional_answer(str(repo), detached, run_git, no_answer_code=1) == ""
    assert optional_answer(str(repo), no_origin, run_git, no_answer_code=2) == ""
    waits: list[float] = []
    config = CopyConfig(sleep=waits.append)
    prepare_reviewer_copy(_make_request(repo, head_sha, base_ref="main"), str(tmp_path / "copy"), config=config)
    assert waits == []

    (repo / ".git" / "config").write_text("[broken\n", encoding="utf-8")
    with pytest.raises(GitCommandError, match="config"):
        optional_answer(str(repo), no_origin, run_git, no_answer_code=2)


def test_a_lasting_git_failure_gives_git_whole_words_before_the_command_and_in_the_log(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    repo, head_sha = _init_repo_with_lineage(tmp_path)
    waits: list[float] = []
    config = CopyConfig(sleep=waits.append, git=_GitFailingAt(range(1000), {}))

    with (
        caplog.at_level(logging.WARNING, logger="sandbox_executor.review_ensemble_copy"),
        pytest.raises(RuntimeError) as failure,
    ):
        prepare_reviewer_copy(_make_request(repo, head_sha), str(tmp_path / "copy"), config=config)

    message = str(failure.value)
    assert message.startswith("copy failed after 3 attempts (waited 20s between them, ")
    assert message.index(GIT_WORDS) < message.index("git rev-parse --path-format=absolute --git-common-dir")
    assert [GIT_WORDS in record.getMessage() for record in caplog.records] == [True, True, True]
    assert waits == [5.0, 15.0]
    assert not (tmp_path / "copy").exists()


def _failed_reviewers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, waits: list[float], git: Callable[..., Any] = run_git
) -> list[ReviewerResult]:
    repo, head_sha = _init_repo_with_lineage(tmp_path)
    if git is run_git:
        (repo / ".git" / "config").write_text("[broken\n", encoding="utf-8")
    monkeypatch.setattr(review_ensemble, "_record", lambda _request, results, result: results.append(result))
    monkeypatch.setattr(review_ensemble_isolation, "CopyConfig", functools.partial(CopyConfig, git=git))
    seams = {review_ensemble_isolation.COPY_SLEEP_SEAM: waits.append}
    slots = review_ensemble._ReviewerSlots(
        _make_request(repo, head_sha), "claude-agent", "fake-model", seams, OnceSleeper(lambda _seconds: None)
    )
    results: list[ReviewerResult] = []
    review_ensemble._record_isolated_reviewer(slots, str(tmp_path), results, 1)
    return results


def test_a_broken_configuration_file_is_named_and_the_round_stays_resumable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    waits: list[float] = []
    rt, state = _stub_round(_failed_reviewers(tmp_path, monkeypatch, waits))

    assert _handle_all_stall_round(rt, state) is True
    assert state.iteration == 2
    assert "the flow is resumable" in str(state.infra_error)
    assert "copy failed after 3 attempts (waited 20s between them, " in str(state.infra_error)
    assert ".git/config" in str(state.infra_error)
    assert waits == [5.0, 15.0]


def test_the_reviewer_failure_reason_shows_git_words_although_the_command_is_longer_than_the_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    command_lengths: list[int] = []

    def failing_listing(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if args[:2] != ["for-each-ref", "--format=%(refname)"]:
            return run_git(args, **kwargs)
        command_lengths.append(len(" ".join(args)))
        raise GitCommandError(128, " ".join(args), GIT_WORDS)

    waits: list[float] = []
    [reviewer] = _failed_reviewers(tmp_path, monkeypatch, waits, failing_listing)

    assert len(command_lengths) == 3
    assert min(command_lengths) > MAX_REASON_CHARS
    assert len(str(reviewer.failure_reason)) == MAX_REASON_CHARS
    assert "copy failed after 3 attempts (waited 20s between them, " in str(reviewer.failure_reason)
    assert GIT_WORDS in str(reviewer.failure_reason)
