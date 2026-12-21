from __future__ import annotations

import logging
import subprocess

import pytest
from sandbox_executor.flow import StageStatus, execution_recovery
from sandbox_executor.flow.execution_recovery import RecoveredExecution
from sandbox_executor.flow.github import token_scopes
from sandbox_executor.flow.github.token_scopes import REFRESH_COMMAND, TokenScopeReport, scope_report
from sandbox_executor.flow.host_remote import HostRemoteError
from sandbox_executor.flow.stages import token_scope_guard
from sandbox_executor.flow.stages.token_scope_guard import (
    declared_paths,
    push_url,
    pushes_over_https_github,
    token_scope_failure,
)
from sandbox_executor.touch_set import TouchSet, TouchSetEntry

from tests.flow.stages.test_execute import EXEC_BRANCH, EXEC_ID, run_stage3, stage3_context

SENTINEL = "ghp_TESTSENTINEL"
HTTPS_ORIGIN = "https://github.com/o/r.git"
WORKFLOW = ".github/workflows/ci.yml"


class _CallStub:
    def __init__(self, return_value: object = None) -> None:
        self.return_value = return_value
        self.calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def __call__(self, *args: object, **kwargs: object) -> object:
        self.calls.append((args, kwargs))
        return self.return_value


def workflow_refusal(*_args: object) -> None:
    raise HostRemoteError(
        "push", EXEC_BRANCH, "origin", "refusing to allow an OAuth App to update workflow without `workflow` scope"
    )


def _touch_set(*paths: str) -> TouchSet:
    return TouchSet(tuple(TouchSetEntry(path) for path in paths))


@pytest.fixture
def run_stage(tmp_path, monkeypatch: pytest.MonkeyPatch):
    def _run(
        report: TokenScopeReport,
        touch_set: TouchSet | None,
        *,
        scope: list[str] | None = None,
        url: str = HTTPS_ORIGIN,
    ):
        intent = {"slug": "x", **({"scope": scope} if scope is not None else {})}
        ctx = stage3_context(tmp_path, intent_data=intent)
        report_fn = _CallStub(report)
        monkeypatch.setattr(token_scope_guard, "read_plan_touch_set", lambda *_args, **_kwargs: touch_set)
        monkeypatch.setattr(token_scopes, "scope_report", report_fn)
        monkeypatch.setattr(token_scope_guard, "push_url", lambda *_args, **_kwargs: url)
        result, mocks = run_stage3(ctx)
        return ctx, result, mocks, report_fn

    return _run


@pytest.fixture(autouse=True)
def _sentinel_token(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", SENTINEL)


def test_a_token_lacking_workflow_fails_a_workflow_touch_set_before_any_container_starts(run_stage):
    report = TokenScopeReport("classic", "GITHUB_TOKEN", ("repo",))
    ctx, result, mocks, _ = run_stage(report, _touch_set(WORKFLOW, "src/app.py"))
    assert result.status == StageStatus.FAILED
    assert result.error is not None and REFRESH_COMMAND in result.error and WORKFLOW in result.error
    assert result.payload == {"dispatched": False, "token_scope": "missing", "workflow_paths": [WORKFLOW]}
    for name in ("_dispatch_role", "admission_stage_failure", "plan_refresh_stage_failure", "_snapshot_child_branches"):
        assert mocks[name].call_count == 0
    assert ctx.stage_results["execute"] is result
    assert all(SENTINEL not in line for line in ctx.logs) and SENTINEL not in result.error


def test_the_intent_scope_alone_triggers_the_pre_flight(run_stage):
    report = TokenScopeReport("oauth", "gh", ("repo", "read:org"))
    _, result, mocks, _ = run_stage(report, None, scope=["apps/x.py", WORKFLOW])
    assert result.status == StageStatus.FAILED and REFRESH_COMMAND in str(result.error)
    assert mocks["_dispatch_role"].call_count == 0


def test_the_same_token_passes_a_touch_set_without_workflow_files_without_a_request(run_stage):
    report = TokenScopeReport("classic", "GITHUB_TOKEN", ("repo",))
    _, result, mocks, report_fn = run_stage(report, _touch_set("src/app.py", ".github/CODEOWNERS"))
    assert result.status == StageStatus.SUCCESS
    assert len(report_fn.calls) == 0
    assert mocks["_dispatch_role"].call_count == 1


def test_a_token_with_the_workflow_scope_passes_a_workflow_touch_set(run_stage):
    report = TokenScopeReport("classic", "GITHUB_TOKEN", ("repo", "workflow"))
    ctx, result, mocks, report_fn = run_stage(report, _touch_set(WORKFLOW))
    assert result.status == StageStatus.SUCCESS
    assert len(report_fn.calls) == 1
    assert mocks["_dispatch_role"].call_count == 1
    assert any("scopes=repo,workflow" in line for line in ctx.logs)


def test_an_unverifiable_fine_grained_token_passes_with_a_note(run_stage):
    report = TokenScopeReport("fine-grained", "GITHUB_TOKEN", None, "fine-grained tokens carry no scopes header")
    ctx, result, mocks, _ = run_stage(report, _touch_set(".github/**"))
    assert result.status == StageStatus.SUCCESS
    assert mocks["_dispatch_role"].call_count == 1
    assert any("could not be verified" in line for line in ctx.logs)


def test_the_real_report_over_a_failed_request_leaks_no_token(tmp_path, caplog, monkeypatch):
    caplog.set_level(logging.DEBUG)
    ctx = stage3_context(tmp_path, intent_data={"slug": "x", "scope": [WORKFLOW]})

    def failing_fetch(url, headers, timeout):
        raise OSError(f"blocked {headers['Authorization']}")

    monkeypatch.setattr(token_scope_guard, "read_plan_touch_set", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(token_scope_guard, "push_url", lambda *_args, **_kwargs: HTTPS_ORIGIN)
    result = token_scope_failure(ctx, "2026-11-23T00:00:00Z", lambda: scope_report(fetch=failing_fetch))
    assert result is None
    assert all(SENTINEL not in line for line in ctx.logs) and SENTINEL not in caplog.text
    assert any("could not be verified" in line for line in ctx.logs)


@pytest.mark.parametrize("url", ["git@github.com:o/r.git", "ssh://git@github.com/o/r.git", ""])
def test_a_remote_not_pushing_over_https_github_skips_the_pre_flight(run_stage, url):
    report = TokenScopeReport("classic", "GITHUB_TOKEN", ("repo",))
    ctx, result, mocks, report_fn = run_stage(report, _touch_set(WORKFLOW), url=url)
    assert result.status == StageStatus.SUCCESS
    assert len(report_fn.calls) == 0
    assert mocks["_dispatch_role"].call_count == 1
    assert any("does not push over HTTPS" in line for line in ctx.logs)


@pytest.mark.parametrize(
    ("url", "https"),
    [
        ("https://github.com/o/r.git", True),
        ("https://x-access-token@GitHub.com/o/r", True),
        ("git@github.com:o/r.git", False),
        ("https://gitlab.com/o/r.git", False),
        ("", False),
    ],
)
def test_pushes_over_https_github(url, https):
    assert pushes_over_https_github(url) is https


def test_push_url_reads_the_remote_push_url(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "remote", "add", "origin", "git@github.com:o/r.git"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "remote", "set-url", "--push", "origin", HTTPS_ORIGIN], check=True)
    assert push_url(str(tmp_path)) == HTTPS_ORIGIN
    assert push_url(str(tmp_path), "missing") == ""


def test_declared_paths_tolerates_an_unreadable_touch_set(tmp_path, monkeypatch):
    ctx = stage3_context(tmp_path, intent_data={"slug": "x", "scope": ["a.py", 3]})

    def _fail_touch_set(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("no git")

    monkeypatch.setattr(token_scope_guard, "read_plan_touch_set", _fail_touch_set)
    assert declared_paths(ctx) == ["a.py"]


def test_declared_paths_read_the_root_scope_of_a_sub_intent(tmp_path, monkeypatch):
    monkeypatch.setattr(token_scope_guard, "read_plan_touch_set", lambda *_args: None)
    sub_intent = stage3_context(tmp_path, intent_data={"slug": "x", "root_scope": [".github/workflows/ci.yml"]})
    both = stage3_context(tmp_path, intent_data={"slug": "x", "scope": ["a.py"], "root_scope": ["r.py"]})

    assert declared_paths(sub_intent) == [".github/workflows/ci.yml"]
    assert declared_paths(both) == ["a.py"]


def test_a_rejected_push_names_the_recovery_ref_in_the_stage_error(tmp_path, monkeypatch):
    kept = RecoveredExecution(EXEC_BRANCH, f"refs/holon/recovery/{EXEC_ID}", "a" * 40, None)
    ctx = stage3_context(tmp_path)
    keep = _CallStub([kept])
    monkeypatch.setattr(token_scope_guard, "read_plan_touch_set", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(execution_recovery, "keep_rejected_executions", keep)
    result, _ = run_stage3(ctx, publish_new_child_branches={"side_effect": workflow_refusal})
    assert result.status == StageStatus.FAILED
    assert "refs/holon/recovery/" in str(result.error) and REFRESH_COMMAND in str(result.error)
    assert result.payload["recovery_refs"] == [f"refs/holon/recovery/{EXEC_ID}"]
    assert result.payload["recovery_pushed"] is False
    assert len(keep.calls) == 1
