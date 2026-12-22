from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest
from sandbox_executor import cli
from sandbox_executor.cli.commands import _issue_intent_cli, admission_check, flow, launch_check
from sandbox_executor.cli.commands._launch_check_gates import BLOCKED, OK, LaunchGate
from sandbox_executor.flow import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.admission_decision import AdmissionConflict, AdmissionDecision
from sandbox_executor.flow.github.pr_links import parse_issue_reference
from sandbox_executor.flow.in_flight_liveness import FOUND_ON_REMOTE, BlockerProvenance
from sandbox_executor.orchestration import StaticLaunchReport

from tests.shallow_wrapper_helpers import checked_git

_ORIGIN_URL = "https://github.com/acme/demo.git"
_ISSUE_BODY = "Update `src/pkg/core.py`.\n\n## Acceptance\n- [ ] `src/pkg/core.py` reports readiness\n"
_ISSUE_CONTEXT = {"number": 42, "title": "Issue-only pre-launch checks", "body": _ISSUE_BODY}
_NO_SCOPE_ISSUE = {
    "number": 43,
    "title": "Abstract task without file paths",
    "body": "## Acceptance\n- [ ] works as expected\n",
}
_ADMITTED = AdmissionDecision(admitted=True)
_REFUSED = AdmissionDecision(
    admitted=False,
    conflicts=(
        AdmissionConflict(
            label="pull request #99 (branch other/flow)",
            files=("src/pkg/core.py",),
            direct_files=("src/pkg/core.py",),
            provenance=BlockerProvenance(
                ref="other/flow",
                found=FOUND_ON_REMOTE,
                pull_request_number=99,
                pull_request_state="OPEN",
            ),
        ),
    ),
)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    checked_git(path, "init", "-b", "main", "-q")
    checked_git(path, "remote", "add", "origin", _ORIGIN_URL)
    target = path / "src/pkg/core.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("VALUE = 1\n", encoding="utf-8")
    checked_git(path, "add", "src/pkg/core.py")
    checked_git(path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init")
    return path


def _launch_args(
    repo: Path,
    *,
    intent_file: str | None = None,
    issue: str | None = None,
    coverage: str | None = None,
    as_json: bool = False,
) -> argparse.Namespace:
    return argparse.Namespace(
        intent_file=intent_file,
        target_worktree=str(repo),
        json=as_json,
        issue=issue,
        coverage=coverage,
        full_suite="required",
        agent=None,
        model=None,
    )


def _admission_args(
    repo: Path,
    *,
    intent_file: str | None = None,
    issue: str | None = None,
    as_json: bool = False,
) -> argparse.Namespace:
    return argparse.Namespace(
        intent_file=intent_file,
        issue=issue,
        target_worktree=str(repo),
        json=as_json,
    )


def test_launch_check_issue_only_reports_ready_human_and_json(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(_issue_intent_cli, "load_open_issue", lambda *_args: (_ISSUE_CONTEXT, None))
    monkeypatch.setattr(
        launch_check,
        "run_static_launch_check",
        lambda path, _root: StaticLaunchReport(
            intent_path=str(path), ok=True, errors=(), warnings=(), overlapping_files=()
        ),
    )
    monkeypatch.setattr(
        launch_check,
        "evaluate_launch_gates",
        lambda *_args: (LaunchGate("overlap", OK, ""), LaunchGate("base_ci", OK, "")),
    )

    assert launch_check.run(_launch_args(repo, issue="#42")) == 0
    assert "launch-check acme/demo#42: ok" in capsys.readouterr().out

    assert launch_check.run(_launch_args(repo, issue="acme/demo#42", as_json=True)) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["intent_path"] == "acme/demo#42"
    assert [gate["name"] for gate in payload["gates"]] == ["overlap", "base_ci"]


def test_launch_check_issue_only_reports_blocked_gate(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(_issue_intent_cli, "load_open_issue", lambda *_args: (_ISSUE_CONTEXT, None))
    monkeypatch.setattr(
        launch_check,
        "run_static_launch_check",
        lambda path, _root: StaticLaunchReport(
            intent_path=str(path), ok=True, errors=(), warnings=(), overlapping_files=()
        ),
    )
    monkeypatch.setattr(
        launch_check,
        "evaluate_launch_gates",
        lambda *_args: (LaunchGate("base_ci", BLOCKED, "main CI failing"),),
    )

    assert launch_check.run(_launch_args(repo, issue="#42")) == 1
    out = capsys.readouterr().out
    assert "launch-check acme/demo#42: blocked" in out
    assert "gate base_ci blocked: main CI failing" in out


def test_launch_check_missing_intent_and_issue_exits_two(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert launch_check.run(_launch_args(repo)) == 2
    assert "provide an intent_file or --issue <ref>" in capsys.readouterr().err


def test_launch_check_unreadable_issue_exits_two(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(_issue_intent_cli, "load_open_issue", lambda *_args: (None, "issue #42 is closed"))
    assert launch_check.run(_launch_args(repo, issue="#42")) == 2
    assert "issue #42 is closed" in capsys.readouterr().err


def test_launch_check_intent_file_with_issue_still_requires_coverage(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    intent_path = tmp_path / "intent.json"
    intent_path.write_text(
        json.dumps({"slug": "demo", "target_branch": "main", "scope": ["src/pkg/core.py"]}),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        launch_check,
        "run_static_launch_check",
        lambda path, _root: StaticLaunchReport(
            intent_path=str(path), ok=True, errors=(), warnings=(), overlapping_files=()
        ),
    )
    monkeypatch.setattr(launch_check, "evaluate_launch_gates", lambda *_args: ())

    assert launch_check.run(_launch_args(repo, intent_file=str(intent_path), issue="#42")) == 1
    assert "launch-check --issue needs --coverage <record>" in capsys.readouterr().out


def test_admission_check_issue_only_admitted_human_and_json(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(_issue_intent_cli, "load_open_issue", lambda *_args: (_ISSUE_CONTEXT, None))
    monkeypatch.setattr(admission_check, "decide_admission", lambda *_args, **_kwargs: _ADMITTED)

    assert admission_check.run(_admission_args(repo, issue="#42")) == 0
    assert capsys.readouterr().out.startswith("admitted:")

    assert admission_check.run(_admission_args(repo, issue="#42", as_json=True)) == 0
    assert json.loads(capsys.readouterr().out) == _ADMITTED.to_payload()


def test_admission_check_issue_only_refused_names_overlap_blocker(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(_issue_intent_cli, "load_open_issue", lambda *_args: (_ISSUE_CONTEXT, None))
    monkeypatch.setattr(admission_check, "decide_admission", lambda *_args, **_kwargs: _REFUSED)

    assert admission_check.run(_admission_args(repo, issue="#42")) == 1
    out = capsys.readouterr().out
    assert "pull request #99" in out
    assert "src/pkg/core.py" in out

    assert admission_check.run(_admission_args(repo, issue="#42", as_json=True)) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload == _REFUSED.to_payload()
    assert payload["conflicts"][0]["flow"] == "pull request #99 (branch other/flow)"


def test_admission_check_missing_intent_and_issue_exits_two(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert admission_check.run(_admission_args(repo)) == 2
    assert "provide an intent_file or --issue <ref>" in capsys.readouterr().err


def test_admission_check_issue_without_inferred_scope_exits_two(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(_issue_intent_cli, "load_open_issue", lambda *_args: (_NO_SCOPE_ISSUE, None))
    assert admission_check.run(_admission_args(repo, issue="#43")) == 2
    assert "no 'scope' list" in capsys.readouterr().err


def _flow_context_with_stage1(
    repo: Path, *, slug: str, plan_failed: bool = False, closing_issue: str | None = None
) -> FlowContext:
    context = FlowContext(
        target_worktree=str(repo),
        intent_data={"slug": slug, "goal": "demo"},
        dry_run=True,
        closing_issue=closing_issue,
    )
    context.stage_results["intent"] = StageResult(
        stage=FlowStage.INTENT,
        status=StageStatus.SUCCESS,
        payload={"slug": slug},
    )
    if plan_failed:
        context.stage_results["plan"] = StageResult(
            stage=FlowStage.PLAN,
            status=StageStatus.FAILED,
            error="plan boom",
        )
    return context


def _flow_args(*, issue: str | None, as_json: bool = False) -> argparse.Namespace:
    return argparse.Namespace(
        from_stage=None,
        checkpoint=None,
        dry_run=True,
        json=as_json,
        issue=parse_issue_reference(issue) if issue else None,
        no_fallback=False,
        max_transient_retries=0,
    )


def test_flow_issue_emits_stage1_slug_line_even_when_later_stage_fails(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    context = _flow_context_with_stage1(repo, slug="hac-issue-42", plan_failed=True, closing_issue="acme/demo#42")
    monkeypatch.setattr(cli, "run_flow_pipeline", lambda **_kwargs: {"status": "failed"})

    exit_code = flow._run_pipeline_and_report(_flow_args(issue="#42"), context)
    assert exit_code == 1
    assert "STAGE1_SLUG: hac-issue-42" in capsys.readouterr().out.splitlines()


def test_flow_issue_json_includes_stage1_slug_without_plain_text_line(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    context = _flow_context_with_stage1(repo, slug="hac-issue-42", closing_issue="acme/demo#42")
    monkeypatch.setattr(cli, "run_flow_pipeline", lambda **_kwargs: {"status": "completed"})

    exit_code = flow._run_pipeline_and_report(_flow_args(issue="#42", as_json=True), context)
    assert exit_code == 0
    out = capsys.readouterr().out
    assert "STAGE1_SLUG:" not in out
    payload = json.loads(out)
    assert payload["slug"] == "hac-issue-42"


def test_flow_without_issue_does_not_emit_stage1_slug(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    context = _flow_context_with_stage1(repo, slug="regular-intent")
    monkeypatch.setattr(cli, "run_flow_pipeline", lambda **_kwargs: {"status": "completed"})

    exit_code = flow._run_pipeline_and_report(_flow_args(issue=None), context)
    assert exit_code == 0
    assert "STAGE1_SLUG:" not in capsys.readouterr().out

    exit_code = flow._run_pipeline_and_report(_flow_args(issue=None, as_json=True), context)
    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    assert "slug" not in payload
