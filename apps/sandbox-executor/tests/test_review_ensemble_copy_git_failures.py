from __future__ import annotations

import json
import logging
import subprocess
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import review_ensemble
from sandbox_executor.flow.review.stall_guard import _handle_all_stall_round
from sandbox_executor.git import GitCommandError, run_git
from sandbox_executor.review_ensemble_copy import CopyConfig, prepare_reviewer_copy
from sandbox_executor.review_ensemble_copy_git import failure_reason
from sandbox_executor.review_ensemble_isolation import COPY_SLEEP_SEAM
from sandbox_executor.review_ensemble_types import MAX_REASON_CHARS
from sandbox_executor.review_failure import OnceSleeper

from tests.flow.review.test_stall_guard import _stub_round
from tests.test_review_ensemble_copy import _commit_file, _git, _init_repo_with_lineage, _make_request

LEDGER_DIR = "holon-knowledge/ledger"
GIT_WORDS = "error: could not lock config file .git/config\nfatal: a message that no list of known messages holds"


class _GitFailingAt:
    def __init__(self, failing_calls: range) -> None:
        self.failing_calls = failing_calls
        self.commands: list[str] = []

    def __call__(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        position = len(self.commands)
        self.commands.append(" ".join(args))
        result = run_git(args, **kwargs)
        if position not in self.failing_calls:
            return result
        if kwargs.get("check", True):
            raise GitCommandError(128, " ".join(args), GIT_WORDS)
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


def _state_of_copy(tree: Path) -> tuple[str, str, str]:
    refs = _git(tree, "for-each-ref", "--format=%(objectname) %(refname)")
    return refs, _git(tree, "rev-parse", "HEAD"), _git(tree, "remote", "-v")


def test_a_copy_is_made_again_when_any_one_of_its_git_commands_fails_once(tmp_path: Path) -> None:
    repo, head_sha = _repo_with_every_kind_of_read(tmp_path)
    request = _make_request(repo, head_sha, base_ref="main")
    source_before = _state_of(repo)
    waits: list[float] = []
    healthy = _GitFailingAt(range(0))
    prepare_reviewer_copy(request, str(tmp_path / "healthy"), config=CopyConfig(sleep=waits.append, git=healthy))
    expected = _state_of_copy(tmp_path / "healthy")
    assert waits == []
    assert {"rev-parse", "symbolic-ref", "for-each-ref", "show", "ls-tree", "fetch", "remote"} <= {
        command.split()[0] for command in healthy.commands
    }

    not_repeated: list[str] = []
    for position, command in enumerate(healthy.commands):
        waits.clear()
        tree = tmp_path / f"copy-{position}"
        failing_once = _GitFailingAt(range(position, position + 1))
        prepare_reviewer_copy(request, str(tree), config=CopyConfig(sleep=waits.append, git=failing_once))
        assert _state_of_copy(tree) == expected, command
        if waits != [5.0]:
            not_repeated.append(command)

    # why: git show fails for an absent file anyway, and the listing that follows it proves the file absent
    assert not_repeated == [f"show {head_sha}:{LEDGER_DIR}/plans.jsonl"]
    assert _state_of(repo) == source_before

    _git(repo, "checkout", "--quiet", "--detach")
    _git(repo, "remote", "remove", "origin")
    waits.clear()
    prepare_reviewer_copy(request, str(tmp_path / "detached"), config=CopyConfig(sleep=waits.append))
    assert waits == []
    assert _git(tmp_path / "detached", "remote") == ""


def test_a_lasting_git_failure_gives_git_whole_words_before_the_command_and_in_the_log(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    repo, head_sha = _init_repo_with_lineage(tmp_path)
    waits: list[float] = []
    config = CopyConfig(sleep=waits.append, git=_GitFailingAt(range(1000)))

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


def test_a_broken_configuration_file_is_named_and_the_round_stays_resumable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, head_sha = _init_repo_with_lineage(tmp_path)
    (repo / ".git" / "config").write_text("[broken\n", encoding="utf-8")
    monkeypatch.setattr(review_ensemble, "_record", lambda _request, results, result: results.append(result))
    waits: list[float] = []
    seams = {COPY_SLEEP_SEAM: waits.append}
    slots = review_ensemble._ReviewerSlots(
        _make_request(repo, head_sha), "claude-agent", "fake-model", seams, OnceSleeper(lambda _seconds: None)
    )
    results: list[Any] = []

    review_ensemble._record_isolated_reviewer(slots, str(tmp_path), results, 1)
    rt, state = _stub_round(results)

    assert _handle_all_stall_round(rt, state) is True
    assert state.iteration == 2
    assert "the flow is resumable" in str(state.infra_error)
    assert "copy failed after 3 attempts (waited 20s between them, " in str(state.infra_error)
    assert ".git/config" in str(state.infra_error)
    assert waits == [5.0, 15.0]


def test_a_failed_listing_of_many_refs_keeps_git_words_in_the_short_reason() -> None:
    many_refs = " ".join(f"refs/heads/I-1/P-{number}/_" for number in range(200))
    reason = failure_reason(GitCommandError(128, f"for-each-ref {many_refs}", GIT_WORDS))

    assert GIT_WORDS in reason[: MAX_REASON_CHARS // 2]
