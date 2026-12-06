from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
import sandbox_executor.flow.stages.plan as plan_stage
from sandbox_executor.flow import StageStatus, run_intent_stage, run_plan_stage
from sandbox_executor.flow.in_flight import AdmissionUnavailable
from sandbox_executor.flow.stages.plan_scope_guard import (
    PLAN_SCOPE_VIOLATION,
    PLAN_TOUCH_SET_MALFORMED,
    PLAN_TOUCH_SET_MISSING,
    _malformed_touch_set_bullets,
    _short_touch_set_paths,
    _touch_set_format_failure_message,
)
from sandbox_executor.intent_assumption_rules import default_assumptions_fields

from tests.flow.helpers import _dispatch_context
from tests.flow.stages.test_plan_scope_guard import ScopedPlanRoleAgents

PROSE_BULLET = "- Verified unchanged: `ab_testing/__init__.py`"


def _touch_set_plan(*bullets: str) -> str:
    return "# Plan\n\n## Touch Set\n\n" + "\n".join(bullets) + "\n"


def test_prose_bullet_is_reported_with_its_line_and_text():
    plan = _touch_set_plan("- `src/app.py`", PROSE_BULLET)
    assert _malformed_touch_set_bullets(plan) == [(6, PROSE_BULLET)]


@pytest.mark.parametrize(
    "bullet",
    [
        "- `src/app.py` — the entrypoint being changed",
        "- `src/app.py` symbols: run, main",
        "- src/app.py",
        "- none",
        "- N/A — no other files",
        "1. `src/app.py`",
    ],
)
def test_well_formed_bullets_are_not_malformed(bullet: str):
    assert _malformed_touch_set_bullets(_touch_set_plan(bullet)) == []


def test_nested_prose_sub_bullet_belongs_to_its_backticked_parent():
    plan = _touch_set_plan("- `src/app.py`", "  - checked the callers, left unchanged")
    assert _malformed_touch_set_bullets(plan) == []


def test_continuation_line_is_joined_into_the_reported_bullet_text():
    plan = _touch_set_plan("- Touches the app", "  entrypoint as well")
    assert _malformed_touch_set_bullets(plan) == [(5, "- Touches the app entrypoint as well")]


def test_fenced_bullets_and_fenced_touch_set_examples_are_ignored():
    plan = (
        "# Plan\n\n```markdown\n## Touch Set\n\n- an example prose bullet\n```\n\n"
        "## Touch Set\n\n- `src/app.py`\n\n```text\n- prose inside a fence\n```\n"
    )
    assert _malformed_touch_set_bullets(plan) == []


def test_bullets_after_the_next_section_are_not_inspected():
    plan = _touch_set_plan("- `src/app.py`") + "\n## Step 1: Change it\n\n- Verified unchanged: `src/other.py`\n"
    assert _malformed_touch_set_bullets(plan) == []


def test_plan_without_touch_set_section_has_no_malformed_bullets():
    assert _malformed_touch_set_bullets("# Plan\n\n- Verified unchanged: `src/app.py`\n") == []


def test_short_path_is_resolved_against_the_base_file_list():
    plan = _touch_set_plan("- `src/other.py`", "- `app.py`")
    assert _short_touch_set_paths(plan, ["app.py"], {"src/app.py", "README.md"}) == [(6, "app.py", ["src/app.py"])]


def test_short_path_only_in_plan_row_has_no_line():
    assert _short_touch_set_paths("# Plan\n", ["app.py"], {"src/app.py"}) == [(None, "app.py", ["src/app.py"])]


@pytest.mark.parametrize("path", ["src/app.py", "*.py", "lib/missing.py", "src/"])
def test_base_files_globs_folders_and_unmatched_paths_are_not_short(path: str):
    plan = _touch_set_plan(f"- `{path}`")
    assert _short_touch_set_paths(plan, [path], {"src/app.py", "src/lib/other.py"}) == []


def test_format_failure_message_names_lines_full_paths_and_rule():
    message = _touch_set_format_failure_message(
        "I-1/P-1/_", [(6, PROSE_BULLET)], [(7, "app.py", ["src/app.py"]), (None, "util.py", ["lib/util.py"])]
    )
    assert "I-1/P-1/_" in message
    assert f"line 6: {PROSE_BULLET}" in message
    assert "line 7: app.py (full repository-relative path: src/app.py)" in message
    assert "plan row touch_set: util.py" in message
    assert "backticked full repository-relative path" in message
    assert "step text" in message
    assert "scope expansion" in message


def _run_plan_stage(
    flow_repos: tuple[Path, Path],
    tmp_path: Path,
    touch_set_markdown: str,
    scope: list[str],
    plan_row_extra: dict[str, Any] | None = None,
):
    host, origin = flow_repos
    agents = ScopedPlanRoleAgents(tmp_path, origin, touch_set_markdown, plan_row_extra)
    ctx = _dispatch_context(
        host,
        agents,
        intent_data={
            **default_assumptions_fields(),
            "slug": "touch-set-format",
            "goal": "Update app only",
            "scope": scope,
            "labels": ["flow"],
        },
    )
    assert run_intent_stage(ctx).status == StageStatus.SUCCESS
    return ctx, run_plan_stage(ctx)


def _committed_plan_lines(host: Path, plan_branch: str, plan_file: str) -> list[str]:
    shown = subprocess.run(
        ["git", "show", f"refs/remotes/origin/{plan_branch}:{plan_file}"],
        cwd=host,
        capture_output=True,
        text=True,
        check=True,
    )
    return shown.stdout.splitlines()


def test_run_plan_stage_reports_prose_bullet_as_malformed_not_out_of_scope(flow_repos, tmp_path):
    ctx, result = _run_plan_stage(
        flow_repos,
        tmp_path,
        f"## Touch Set\n\n- `src/app.py`\n{PROSE_BULLET}\n",
        ["src/app.py"],
        {"touch_set": [{"path": "src/app.py"}, {"path": "ab_testing/__init__.py"}]},
    )

    assert result.status == StageStatus.FAILED
    assert result.payload["failure_reason"] == PLAN_TOUCH_SET_MALFORMED
    assert "out_of_scope_touch_set" not in result.payload
    plan_lines = _committed_plan_lines(flow_repos[0], result.payload["plan_branch"], result.payload["plan_file"])
    expected_line = plan_lines.index(PROSE_BULLET) + 1
    assert result.payload["malformed_touch_set"] == [{"line": expected_line, "text": PROSE_BULLET}]
    assert f"line {expected_line}: {PROSE_BULLET}" in result.error
    assert ctx.plan_branch is None


def test_run_plan_stage_reports_short_path_with_its_full_path(flow_repos, tmp_path):
    ctx, result = _run_plan_stage(flow_repos, tmp_path, "## Touch Set\n\n- `app.py`\n", ["src/other.py"])

    assert result.status == StageStatus.FAILED
    assert result.payload["failure_reason"] == PLAN_TOUCH_SET_MALFORMED
    [entry] = result.payload["malformed_touch_set"]
    assert entry["text"] == "app.py"
    assert entry["full_paths"] == ["src/app.py"]
    assert "src/app.py" in result.error
    assert ctx.plan_branch is None


def test_run_plan_stage_falls_back_to_scope_violation_without_base_files(
    flow_repos, tmp_path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(plan_stage, "list_base_files", lambda *_args, **_kwargs: AdmissionUnavailable("test"))
    _ctx, result = _run_plan_stage(flow_repos, tmp_path, "## Touch Set\n\n- `app.py`\n", ["src/other.py"])

    assert result.status == StageStatus.FAILED
    assert result.payload["failure_reason"] == PLAN_SCOPE_VIOLATION
    assert result.payload["out_of_scope_touch_set"] == ["app.py"]


def test_run_plan_stage_keeps_scope_violation_for_well_formed_out_of_scope_plan(flow_repos, tmp_path):
    _ctx, result = _run_plan_stage(
        flow_repos, tmp_path, "## Touch Set\n\n- `src/app.py`\n- `src/rogue.py`\n", ["src/app.py"]
    )

    assert result.status == StageStatus.FAILED
    assert result.payload["failure_reason"] == PLAN_SCOPE_VIOLATION
    assert result.payload["out_of_scope_touch_set"] == ["src/rogue.py"]
    assert "malformed_touch_set" not in result.payload


def test_run_plan_stage_accepts_explicit_none_and_rejects_missing_touch_set(flow_repos, tmp_path):
    ctx, pass_result = _run_plan_stage(flow_repos, tmp_path, "## Touch Set\n\n- none\n", ["src/app.py"])
    assert pass_result.status == StageStatus.SUCCESS, pass_result.error
    assert ctx.plan_branch is not None

    host, origin = flow_repos
    missing_agents = ScopedPlanRoleAgents(tmp_path, origin, omit_touch_set=True)
    missing_ctx = _dispatch_context(host, missing_agents)
    assert run_intent_stage(missing_ctx).status == StageStatus.SUCCESS
    fail_result = run_plan_stage(missing_ctx)

    assert fail_result.status == StageStatus.FAILED
    assert fail_result.payload["failure_reason"] == PLAN_TOUCH_SET_MISSING
    assert missing_ctx.plan_branch is None
