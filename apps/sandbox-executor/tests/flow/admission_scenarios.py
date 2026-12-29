from __future__ import annotations

import functools
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow import FlowContext, StageResult, admission
from sandbox_executor.flow.admission import AdmissionDecision, check_admission
from sandbox_executor.flow.in_flight import GitRunner

from tests.flow.helpers import OTHER_HEAD, FakeGh, no_worktrees

OWN_PLAN = "I-100-own/P-101-cccccccc-claude-agent-claude-opus-5-5/_"
OTHER_PULL_REQUEST = {"number": 7, "headRefName": OTHER_HEAD, "baseRefName": "main"}

own_context = functools.partial(FlowContext, plan_branch=OWN_PLAN, intent_branch="I-100-own/_", token_reduce=False)


def decide_against_pull_request(
    host: Path, diff: list[str] | str, run_git: GitRunner | None = no_worktrees, **overrides: Any
) -> AdmissionDecision:
    context = own_context(target_worktree=str(host), **overrides)
    return check_admission(context, FakeGh([OTHER_PULL_REQUEST], {7: diff}), run_git)


def run_stage_admission(
    monkeypatch: pytest.MonkeyPatch, host: Path, gh: FakeGh, **overrides: Any
) -> tuple[FlowContext, StageResult | None]:
    real_check = functools.partial(check_admission, run_gh=gh, run_git=no_worktrees)
    monkeypatch.setattr(admission, "check_admission", real_check)
    context = own_context(target_worktree=str(host), **overrides)
    return context, admission.admission_stage_failure(context, "2026-11-14T00:00:00Z")
