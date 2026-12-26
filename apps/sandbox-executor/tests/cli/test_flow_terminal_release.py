from __future__ import annotations

import json
import subprocess
from typing import Any

import pytest
from sandbox_executor.cli.commands import _flow_terminal as terminal
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.github.adapter import GitHubAdapter
from sandbox_executor.flow.github.issues import GitHubIssues
from sandbox_executor.flow.limit_wait import BEYOND_WINDOW, LIMIT_WAIT_KEY
from sandbox_executor.flow.stages import intent as intent_module

from tests.cli.test_flow_terminal_gate import FakeGh, _view_payload

EXECUTION_BRANCH = "I-1797553512-demo/P-1-release-work-item/E-2-run/_"
_SLUG = "release-on-halt"
_WORK_ITEM = 815
_GH_PATH = "/usr/bin/gh"
_ISSUE_LABELS = ("in-progress", "In review", "type:task")
_LABEL_READ = ["gh", "issue", "view", "815", "--json", "labels"]
_HALTED_EXIT = 1
_LIMIT_PARKED_EXIT = 3


class _LabelledIssueGh:
    def __init__(self, label_read_code: int = 0, label_removal_code: int = 0) -> None:
        self.label_read_code = label_read_code
        self.label_removal_code = label_removal_code
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(args))
        if "view" in args:
            labels = json.dumps({"labels": [{"name": name} for name in _ISSUE_LABELS]})
            return subprocess.CompletedProcess(
                args, self.label_read_code, labels if self.label_read_code == 0 else "", ""
            )
        return subprocess.CompletedProcess(args, self.label_removal_code, "", "")


def _install_issue_seam(monkeypatch: pytest.MonkeyPatch, run: _LabelledIssueGh, gh_path: str | None = _GH_PATH) -> None:
    monkeypatch.setattr(
        intent_module,
        "GitHubIssues",
        lambda repo_dir, proxy_env: GitHubIssues(repo_dir, proxy_env, run=run, which=lambda name: gh_path),
    )


def _context(tmp_path: Any, **intent_fields: Any) -> FlowContext:
    return FlowContext(
        target_worktree=str(tmp_path),
        token_reduce=False,
        intent_data={"slug": _SLUG, **intent_fields},
        execution_branch=EXECUTION_BRANCH,
    )


def _halted_context(tmp_path: Any, **intent_fields: Any) -> FlowContext:
    context = _context(tmp_path, **intent_fields)
    context.stage_results["execute"] = StageResult(
        stage=FlowStage.EXECUTE, status=StageStatus.FAILED, payload={}, error="the executor halted"
    )
    return context


def _limit_parked_context(tmp_path: Any, **intent_fields: Any) -> FlowContext:
    context = _context(tmp_path, **intent_fields)
    context.stage_results["review"] = StageResult(
        stage=FlowStage.REVIEW,
        status=StageStatus.FAILED,
        payload={
            LIMIT_WAIT_KEY: {
                "status": BEYOND_WINDOW,
                "resume_after": "2025-01-01T00:00:00+00:00",
                "max_wait_seconds": 3600,
            }
        },
        error="out of quota",
    )
    return context


def _state_status(tmp_path: Any) -> str:
    path = tmp_path / ".holon" / "flow" / f"state-{_SLUG}.json"
    return json.loads(path.read_text(encoding="utf-8"))["status"]


def test_a_halted_flow_removes_the_stale_column_labels_without_closing_the_issue(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    issue_gh = _LabelledIssueGh()
    _install_issue_seam(monkeypatch, issue_gh)

    code = terminal.apply_terminal_gate(_halted_context(tmp_path, work_item=_WORK_ITEM), _HALTED_EXIT, {})

    assert code == _HALTED_EXIT
    assert issue_gh.calls == [
        _LABEL_READ,
        ["gh", "issue", "edit", "815", "--remove-label", "in-progress"],
        ["gh", "issue", "edit", "815", "--remove-label", "In review"],
    ]
    assert all("type:task" not in call for call in issue_gh.calls)
    assert all("close" not in call for call in issue_gh.calls)
    assert _state_status(tmp_path) == "halted"


@pytest.mark.parametrize(
    ("label_read_code", "label_removal_code", "gh_path"),
    [
        pytest.param(1, 0, _GH_PATH, id="label-read-fails"),
        pytest.param(0, 1, _GH_PATH, id="label-removal-fails"),
        pytest.param(0, 0, None, id="gh-missing"),
    ],
)
def test_a_failing_github_call_never_changes_the_halted_exit_code(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
    label_read_code: int,
    label_removal_code: int,
    gh_path: str | None,
) -> None:
    issue_gh = _LabelledIssueGh(label_read_code, label_removal_code)
    _install_issue_seam(monkeypatch, issue_gh, gh_path)

    code = terminal.apply_terminal_gate(_halted_context(tmp_path, work_item=_WORK_ITEM), _HALTED_EXIT, {})

    assert code == _HALTED_EXIT
    assert all("close" not in call for call in issue_gh.calls)
    assert _state_status(tmp_path) == "halted"


def test_a_halted_flow_without_work_item_never_contacts_github(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    def _forbidden(repo_dir: str, proxy_env: Any) -> None:
        raise AssertionError("GitHub must not be contacted without a work_item")

    monkeypatch.setattr(intent_module, "GitHubIssues", _forbidden)

    code = terminal.apply_terminal_gate(_halted_context(tmp_path), _HALTED_EXIT, {})

    assert code == _HALTED_EXIT
    assert _state_status(tmp_path) == "halted"


def test_a_limit_parked_flow_keeps_its_issue_untouched(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    issue_gh = _LabelledIssueGh()
    _install_issue_seam(monkeypatch, issue_gh)

    code = terminal.apply_terminal_gate(_limit_parked_context(tmp_path, work_item=_WORK_ITEM), _LIMIT_PARKED_EXIT, {})

    assert code == _LIMIT_PARKED_EXIT
    assert issue_gh.calls == []
    assert _state_status(tmp_path) == "parked"


@pytest.mark.parametrize(
    ("pull_request_view", "expected_exit", "expected_status"),
    [
        pytest.param({}, 4, "awaiting_independent_check", id="ready-without-a-parsed-criterion"),
        pytest.param({"mergeable": "CONFLICTING", "mergeStateStatus": "DIRTY"}, 1, "not_ready", id="not-ready"),
    ],
)
def test_a_flow_that_finished_its_pipeline_keeps_its_issue_untouched(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
    pull_request_view: dict[str, str],
    expected_exit: int,
    expected_status: str,
) -> None:
    issue_gh = _LabelledIssueGh()
    _install_issue_seam(monkeypatch, issue_gh)
    pull_request_gh = FakeGh(view=(0, _view_payload(**pull_request_view)))
    monkeypatch.setattr(
        terminal, "GitHubAdapter", lambda repo, proxy_env=None: GitHubAdapter(repo, proxy_env, run=pull_request_gh)
    )
    monkeypatch.setattr(terminal, "review_proxy_env", lambda _context: {})
    monkeypatch.setattr(
        terminal,
        "move_card_to_in_review",
        lambda _adapter, _ctx: {"moved": False, "reason": "no_linked_issue"},
    )

    code = terminal.apply_terminal_gate(_context(tmp_path, work_item=_WORK_ITEM), 0, {})

    assert code == expected_exit
    assert issue_gh.calls == []
    assert _state_status(tmp_path) == expected_status
