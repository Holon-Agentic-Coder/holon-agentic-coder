from __future__ import annotations

import ast
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow import FlowContext, conflict_resolver_role
from sandbox_executor.flow.calibrate_retry import call_with_retries
from sandbox_executor.flow.conflict_resolver_attempt import MergeSnapshot
from sandbox_executor.flow.conflict_resolver_role import _ConflictCodeResolver, _Try
from sandbox_executor.flow.github.ci_final_head import _commit_probe
from sandbox_executor.flow.github.ci_final_head_seams import FinalHeadSeams, _FinalHeadCheck
from sandbox_executor.flow.github.ci_wait import CiWaitPolicy
from sandbox_executor.flow.github.review_policy import ReviewAttempt
from sandbox_executor.flow.github.review_post import _GhCall, _submit_review, _submit_self_approval_fallback
from sandbox_executor.flow.review.ensemble import _dispatch_ensemble
from sandbox_executor.flow.review.merged_head_gate import MergedHeadSeams, gate_merged_head_ci
from sandbox_executor.flow.target_probe import TargetProbe

from tests.flow.sleep_patch import scoped_sleep_patch

PACKAGE_DIR = Path(__file__).resolve().parents[1] / "src" / "sandbox_executor"

SCOPED_MODULES = (
    "e2e_retry.py",
    "flow/calibrate_retry.py",
    "flow/conflict_resolver_role.py",
    "flow/github/ci_final_head.py",
    "flow/github/review_post.py",
    "flow/pipeline.py",
    "flow/review/ensemble.py",
    "flow/review/merged_head_gate.py",
)

BROAD_TYPE_NAMES = frozenset({"Exception", "BaseException"})
VISIBLE_CALL_MARKERS = ("log", "warn", "print", "report", "error", "write", "debug", "info")

SENTINEL = "SENTINEL-CREDENTIAL-SHOULD-NEVER-BE-LOGGED"
BRANCH = "I-1-x/P-1-A/E-1-A/_"
HEAD_SHA = "b" * 40
MODEL = "claude-haiku-4-5"
ENSEMBLE_ERROR_PREFIX = "The reviewer ensemble could not run"

NESTED_HANDLER_SOURCE = (
    "try:\n    pass\nexcept Exception:\n    try:\n        pass\n    except OSError:\n        warn('x')\n"
)

SILENT_HANDLER_SOURCES = (
    "try:\n    pass\nexcept Exception:\n    pass\n",
    "try:\n    pass\nexcept BaseException as exc:\n    store(exc)\n",
    "try:\n    pass\nexcept:\n    pass\n",
    "try:\n    pass\nexcept (ValueError, Exception):\n    continue\n",
    "try:\n    pass\nexcept builtins.BaseException:\n    pass\n",
    "try:\n    pass\nexcept Exception as exc:\n    if exc:\n        pass\n",
    NESTED_HANDLER_SOURCE,
)

HANDLED_HANDLER_SOURCES = (
    "try:\n    pass\nexcept Exception:\n    raise\n",
    "try:\n    pass\nexcept BaseException as exc:\n    logger.warning('attempt failed (%s)', type(exc).__name__)\n",
    "try:\n    pass\nexcept Exception:\n    print('step failed')\n",
    "try:\n    pass\nexcept ValueError:\n    pass\n",
    "try:\n    pass\nexcept Exception as exc:\n    self.report_failure(exc)\n",
)


def _handler_own_nodes(handler: ast.ExceptHandler) -> list[ast.AST]:
    nodes: list[ast.AST] = []

    def descend(node: ast.AST) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ExceptHandler):
                continue
            nodes.append(child)
            descend(child)

    for statement in handler.body:
        nodes.append(statement)
        descend(statement)
    return nodes


def _is_broad_handler_type(expr: ast.expr | None) -> bool:
    if expr is None:
        return True
    if isinstance(expr, ast.Name):
        return expr.id in BROAD_TYPE_NAMES
    if isinstance(expr, ast.Attribute):
        return isinstance(expr.value, ast.Name) and expr.value.id == "builtins" and expr.attr in BROAD_TYPE_NAMES
    if isinstance(expr, ast.Tuple):
        return any(_is_broad_handler_type(elt) for elt in expr.elts)
    return False


def _call_marks_failure_visible(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    called = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""
    return any(marker in called for marker in VISIBLE_CALL_MARKERS)


def _handler_body_reports_failure(handler: ast.ExceptHandler) -> bool:
    nodes = _handler_own_nodes(handler)
    return any(isinstance(node, ast.Raise) for node in nodes) or any(
        _call_marks_failure_visible(node) for node in nodes
    )


def unlogged_cause_line_numbers(source: str) -> list[int]:
    tree = ast.parse(source)
    return [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.ExceptHandler)
        and _is_broad_handler_type(node.type)
        and not _handler_body_reports_failure(node)
    ]


@pytest.mark.parametrize("module", SCOPED_MODULES)
def test_scoped_module_logs_the_cause_of_every_broad_handler(module: str) -> None:
    source = (PACKAGE_DIR / module).read_text(encoding="utf-8")
    offenders = unlogged_cause_line_numbers(source)
    assert offenders == [], f"{module}: {offenders}"


def test_scoped_module_list_is_the_full_sweep_set() -> None:
    assert len(SCOPED_MODULES) == 8
    assert all((PACKAGE_DIR / module).is_file() for module in SCOPED_MODULES)


@pytest.mark.parametrize("source", SILENT_HANDLER_SOURCES)
def test_detector_flags_a_handler_that_hides_its_cause(source: str) -> None:
    assert unlogged_cause_line_numbers(source) == [3]


@pytest.mark.parametrize("source", HANDLED_HANDLER_SOURCES)
def test_detector_passes_a_raising_logging_or_narrow_handler(source: str) -> None:
    assert unlogged_cause_line_numbers(source) == []


class _RaisingGhForge:
    def gh(self, argv: list[str], repo_dir: str) -> Any:
        raise RuntimeError(f"gh exploded with {SENTINEL}")

    def post_review(self, target: str, flag: str, body: str) -> Any:
        raise RuntimeError(f"gh review exploded with {SENTINEL}")


def _raising_head_probe(sha: str) -> list[dict[str, Any]]:
    raise RuntimeError(f"head probe exploded with {SENTINEL}")


def _raising_ensemble(*args: Any, **kwargs: Any) -> list[Any]:
    raise RuntimeError(f"ensemble exploded with {SENTINEL}")


def _raising_role_dispatch(*args: Any, **kwargs: Any) -> int:
    raise RuntimeError(f"dispatch exploded with {SENTINEL}")


def _resolver_attempt(repo_dir: Path) -> _Try:
    probe = TargetProbe(
        target_ref="origin/main", target_sha="a" * 40, head_sha=HEAD_SHA, merge_base="a" * 40, moved=True
    )
    return _Try(
        worktree=str(repo_dir),
        paths=["src/app.py"],
        probe=probe,
        tier="claude-haiku-4-5",
        number=1,
        before=MergeSnapshot(index="", untracked=frozenset(), head="", merge_head=""),
    )


def _assert_class_only_warning(caplog: pytest.LogCaptureFixture, logger_name: str, exc_name: str) -> None:
    records = [record for record in caplog.records if record.name == logger_name]
    assert records, "handler logged nothing through its module logger"
    assert any(exc_name in record.getMessage() for record in records)


def test_merged_head_gate_logs_the_probe_class_and_keeps_the_unknown_record(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="sandbox_executor.flow.review.merged_head_gate")
    seams = MergedHeadSeams(
        policy=CiWaitPolicy(60.0, clock=lambda: 0.0, sleep=lambda seconds: None), probe=_raising_head_probe
    )
    record = gate_merged_head_ci(
        FlowContext(repo_dir=str(tmp_path), execution_branch=BRANCH, agent=MODEL, model=MODEL),
        str(tmp_path),
        HEAD_SHA,
        seams,
    )
    assert record["state"] == "unknown"
    assert record["head_sha"] == HEAD_SHA
    assert record["runs"] == []
    _assert_class_only_warning(caplog, "sandbox_executor.flow.review.merged_head_gate", "RuntimeError")
    assert SENTINEL not in caplog.text


def test_ensemble_run_logs_the_dispatch_class_and_keeps_the_error_string(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="sandbox_executor.flow.review.ensemble")
    results, error = _dispatch_ensemble(
        FlowContext(repo_dir=str(tmp_path), execution_branch=BRANCH, agent=MODEL, model=MODEL),
        None,
        _raising_ensemble,
        3,
    )
    assert results == []
    assert error is not None and error.startswith(ENSEMBLE_ERROR_PREFIX)
    _assert_class_only_warning(caplog, "sandbox_executor.flow.review.ensemble", "RuntimeError")
    assert SENTINEL not in caplog.text


def test_final_head_probe_lookup_logs_the_class_and_keeps_the_lookup_failure(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="sandbox_executor.flow.github.ci_final_head")
    check = _FinalHeadCheck(
        FlowContext(repo_dir=str(tmp_path), execution_branch=BRANCH, agent=MODEL, model=MODEL),
        str(tmp_path),
        BRANCH,
        FinalHeadSeams(),
        _RaisingGhForge(),
    )
    status = _commit_probe(check, HEAD_SHA)()
    assert status["source"] == "unregistered"
    assert status["unknown_reason"]
    _assert_class_only_warning(caplog, "sandbox_executor.flow.github.ci_final_head", "RuntimeError")
    assert SENTINEL not in caplog.text


def test_conflict_resolver_dispatch_logs_the_class_and_keeps_the_failure_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="sandbox_executor.flow.conflict_resolver_role")
    monkeypatch.setattr(conflict_resolver_role, "_dispatch_role", _raising_role_dispatch)
    verdict = _ConflictCodeResolver(
        FlowContext(repo_dir=str(tmp_path), execution_branch=BRANCH, agent=MODEL, model=MODEL)
    )._dispatch(_resolver_attempt(tmp_path))
    assert verdict["verdict"] == "agent_failed"
    assert verdict["reason"].startswith("dispatch failed: ")
    _assert_class_only_warning(caplog, "sandbox_executor.flow.conflict_resolver_role", "RuntimeError")
    assert SENTINEL not in caplog.text


def test_calibrate_retry_logs_the_class_and_still_returns_the_second_attempt(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger="sandbox_executor.flow.calibrate_retry")
    attempts = 0

    def flaky_calibrate(**kwargs: Any) -> dict[str, Any]:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise TimeoutError(f"calibrate exploded with {SENTINEL}")
        return {"ok": True}

    wrapped = call_with_retries(
        flaky_calibrate,
        log_fn=lambda message: None,
        retry_safe=lambda: True,
        before_retry=lambda count: None,
    )
    with scoped_sleep_patch("sandbox_executor.flow.calibrate_retry"):
        assert wrapped() == {"ok": True}
    assert attempts == 2
    _assert_class_only_warning(caplog, "sandbox_executor.flow.calibrate_retry", "TimeoutError")
    assert SENTINEL not in caplog.text


@pytest.mark.parametrize(
    ("exercise", "expected_message", "expected_self_approval_fallback"),
    [
        (
            lambda: _submit_review(_GhCall(_RaisingGhForge(), "12", "report"), "--approve"),
            "review submission failed (RuntimeError)",
            False,
        ),
        (
            lambda: _submit_self_approval_fallback(_GhCall(_RaisingGhForge(), "12", "report")),
            "self-approval fallback review failed (RuntimeError)",
            True,
        ),
    ],
)
def test_review_post_logs_the_class_beside_its_existing_message(
    caplog: pytest.LogCaptureFixture,
    exercise: Callable[[], ReviewAttempt],
    expected_message: str,
    expected_self_approval_fallback: bool,
) -> None:
    caplog.set_level(logging.WARNING, logger="sandbox_executor.flow.github.review_post")
    attempt = exercise()
    assert attempt.attempted is True
    assert attempt.success is False
    assert attempt.self_approval_fallback is expected_self_approval_fallback
    # why: the pre-existing _review_exception helper still logs the exception text itself.
    assert any(record.getMessage() == expected_message for record in caplog.records)
