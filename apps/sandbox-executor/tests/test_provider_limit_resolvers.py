from __future__ import annotations

import ast
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.entrypoint import conflict_resolver, review_loop_resolver
from sandbox_executor.entrypoint.review_loop import _run_resolver_mode
from sandbox_executor.entrypoint.review_loop_resolver import ResolverTurnError, _run_resolver_agent
from sandbox_executor.provider_limits import LimitScope
from sandbox_executor.quota_park import (
    PARKED_QUOTA,
    RECORD_TIME_FORMAT,
    RESUME_MARGIN,
    REVIEW_STAGE,
    QuotaStop,
    read_quota_stop,
)
from sandbox_executor.turns import TurnResult

from tests.test_provider_limits import (
    FABLE_LIMIT,
    MONTHLY_SPEND_LIMIT,
    NOW,
    ORDINARY_OUTPUT,
    SIX_MESSAGES,
    UNRELATED_ERROR,
)
from tests.test_review_loop_quota import _FakeRunner, _setup_resolver_mode

pytestmark = pytest.mark.usefixtures("isolated_cooldown_and_discovery")

FABLE = "claude-fable-5-2"
OPUS_5_6 = "claude-opus-5-6"
SRC_ROOT = Path(__file__).resolve().parents[1] / "src" / "sandbox_executor"
NON_PROVIDER_LIMIT_REGEX_MODULES = frozenset(
    {
        "provider_limits.py",
        "github_rate_limit_wait.py",
    }
)
PROVIDER_LIMIT_REGEX_TOKENS = (
    "session limit",
    "daily limit",
    "weekly limit",
    "fable limit",
    "usage limit",
    "usage-limit",
    "spend limit",
    "quota exceeded",
    "rate limit",
    "resource_exhausted",
)
RESOLVER_MODULES_WITHOUT_LIMIT_REGEX = (
    "entrypoint/review_loop_resolver.py",
    "entrypoint/conflict_resolver.py",
    "flow/conflict_resolver_role.py",
    "flow/conflict_resolver_limit.py",
)
MODEL_LIMIT_MESSAGES = [
    pytest.param(FABLE_LIMIT, id="fable"),
    pytest.param(MONTHLY_SPEND_LIMIT, id="monthly-switch"),
]
ACCOUNT_LIMIT_CASES = [row for row in SIX_MESSAGES if row.values[1] is LimitScope.ACCOUNT]


class _FixedDatetime(datetime):
    @classmethod
    def now(cls, tz: Any = None) -> datetime:
        return NOW if tz is None else NOW.astimezone(tz)


def _freeze_resolver_clocks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(review_loop_resolver, "datetime", _FixedDatetime)
    monkeypatch.setattr(conflict_resolver, "datetime", _FixedDatetime)


def _expected_stop(scope: LimitScope, reset_at: datetime | None) -> QuotaStop:
    return QuotaStop(
        reset_at=reset_at.astimezone(UTC) if reset_at is not None else None,
        account_wide=scope is LimitScope.ACCOUNT,
    )


@pytest.mark.parametrize(("message", "scope", "reset_at"), SIX_MESSAGES)
def test_review_resolver_recognises_each_real_limit_message_with_scope_and_zone(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    message: str,
    scope: LimitScope,
    reset_at: datetime | None,
) -> None:
    _freeze_resolver_clocks(monkeypatch)
    dispositions_path = tmp_path / "iter-1" / "dispositions.json"
    turn = TurnResult(returncode=1, stdout="partial reply\n", stderr=f"warning: retrying\n{message}\n")
    monkeypatch.setattr(review_loop_resolver, "get_runner", lambda *_a, **_kw: _FakeRunner())
    monkeypatch.setattr(review_loop_resolver, "run_turn", lambda *_a, **_kw: turn)

    with pytest.raises(ResolverTurnError) as caught:
        _run_resolver_agent(str(tmp_path), "claude-agent", FABLE, "prompt", str(dispositions_path))

    err = caught.value
    expected = _expected_stop(scope, reset_at)
    assert err.quota_stop == expected
    assert read_quota_stop(str(err)) == expected
    if err.quota_stop is not None and err.quota_stop.reset_at is not None:
        assert err.quota_stop.reset_at.utcoffset() == timedelta(0)


@pytest.mark.parametrize(("message", "scope", "reset_at"), SIX_MESSAGES)
def test_conflict_resolver_recognises_each_real_limit_message_with_scope_and_zone(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    message: str,
    scope: LimitScope,
    reset_at: datetime | None,
) -> None:
    _freeze_resolver_clocks(monkeypatch)
    turn = TurnResult(returncode=1, stdout="partial reply\n", stderr=f"warning: retrying\n{message}\n")
    monkeypatch.setattr(conflict_resolver, "get_runner", lambda *_a, **_kw: _FakeRunner())
    monkeypatch.setattr(conflict_resolver, "run_turn", lambda *_a, **_kw: turn)

    verdict = conflict_resolver.run_agent_turn(str(tmp_path), "claude-agent", FABLE, "prompt")

    assert verdict is not None
    assert verdict.verdict == "agent_failed"
    stop = read_quota_stop(verdict.reason)
    expected = _expected_stop(scope, reset_at)
    assert stop == expected
    if stop is not None and stop.reset_at is not None:
        assert stop.reset_at.utcoffset() == timedelta(0)


@pytest.mark.parametrize("message", MODEL_LIMIT_MESSAGES)
def test_review_resolver_on_fable_steps_down_to_opus_5_6_and_logs_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    message: str,
) -> None:
    _freeze_resolver_clocks(monkeypatch)
    seen_models: list[str] = []
    args, result_file = _setup_resolver_mode(
        tmp_path,
        monkeypatch,
        {
            FABLE: TurnResult(returncode=1, stderr=message),
            OPUS_5_6: TurnResult(returncode=0),
        },
        seen_models,
    )

    with pytest.raises(SystemExit) as exc_info:
        _run_resolver_mode(args, str(tmp_path), "feature", "claude-agent", FABLE)

    assert exc_info.value.code == 0
    assert seen_models == [FABLE, OPUS_5_6]
    stderr = capsys.readouterr().err
    assert f"Quota step-down: claude-agent / {FABLE} is out of quota" in stderr
    assert f"continuing on {OPUS_5_6}." in stderr
    outcome = json.loads(result_file.read_text(encoding="utf-8"))
    assert outcome["error"] is None
    assert "quota_park" not in outcome
    assert outcome["model_step_downs"][0]["replacement_model"] == OPUS_5_6


@pytest.mark.parametrize(("message", "_scope", "reset_at"), ACCOUNT_LIMIT_CASES)
def test_review_resolver_account_limit_tries_no_other_model_and_records_reset(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    message: str,
    _scope: LimitScope,
    reset_at: datetime,
) -> None:
    _freeze_resolver_clocks(monkeypatch)
    seen_models: list[str] = []
    args, result_file = _setup_resolver_mode(
        tmp_path,
        monkeypatch,
        {FABLE: TurnResult(returncode=1, stderr=message)},
        seen_models,
    )

    with pytest.raises(SystemExit) as exc_info:
        _run_resolver_mode(args, str(tmp_path), "feature", "claude-agent", FABLE)

    assert exc_info.value.code == 1
    assert seen_models == [FABLE]
    outcome = json.loads(result_file.read_text(encoding="utf-8"))
    assert "model_step_downs" not in outcome
    park = outcome["quota_park"]
    expected_reset = reset_at.astimezone(UTC)
    assert park["status"] == PARKED_QUOTA
    assert park["stage"] == REVIEW_STAGE
    assert park["exhausted_model"] == FABLE
    assert park["reset_at"] == expected_reset.strftime(RECORD_TIME_FORMAT)
    assert park["resume_after"] == (expected_reset + RESUME_MARGIN).strftime(RECORD_TIME_FORMAT)


@pytest.mark.parametrize(("message", "_scope", "_reset_at"), SIX_MESSAGES)
def test_exit_zero_turn_is_never_a_quota_stop_in_either_resolver(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    message: str,
    _scope: LimitScope,
    _reset_at: datetime | None,
) -> None:
    turn = TurnResult(returncode=0, stdout=message, stderr=message)
    dispositions_path = tmp_path / "iter-1" / "dispositions.json"
    dispositions_path.parent.mkdir(parents=True, exist_ok=True)
    dispositions_path.write_text(json.dumps([{"id": "FIND-001", "disposition": "applied"}]), encoding="utf-8")
    monkeypatch.setattr(review_loop_resolver, "get_runner", lambda *_a, **_kw: _FakeRunner())
    monkeypatch.setattr(review_loop_resolver, "run_turn", lambda *_a, **_kw: turn)
    monkeypatch.setattr(conflict_resolver, "get_runner", lambda *_a, **_kw: _FakeRunner())
    monkeypatch.setattr(conflict_resolver, "run_turn", lambda *_a, **_kw: turn)

    dispositions = _run_resolver_agent(str(tmp_path), "claude-agent", FABLE, "prompt", str(dispositions_path))
    verdict = conflict_resolver.run_agent_turn(str(tmp_path), "claude-agent", FABLE, "prompt")

    assert dispositions == [{"id": "FIND-001", "disposition": "applied"}]
    assert verdict is None


@pytest.mark.parametrize("ordinary_line", ORDINARY_OUTPUT)
def test_ordinary_output_mentioning_a_limit_is_not_a_quota_stop_in_either_resolver(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    ordinary_line: str,
) -> None:
    turn = TurnResult(returncode=1, stdout=f"checking\n{ordinary_line}\n", stderr=UNRELATED_ERROR)
    dispositions_path = tmp_path / "iter-1" / "dispositions.json"
    monkeypatch.setattr(review_loop_resolver, "get_runner", lambda *_a, **_kw: _FakeRunner())
    monkeypatch.setattr(review_loop_resolver, "run_turn", lambda *_a, **_kw: turn)
    monkeypatch.setattr(conflict_resolver, "get_runner", lambda *_a, **_kw: _FakeRunner())
    monkeypatch.setattr(conflict_resolver, "run_turn", lambda *_a, **_kw: turn)

    with pytest.raises(ResolverTurnError) as caught:
        _run_resolver_agent(str(tmp_path), "claude-agent", FABLE, "prompt", str(dispositions_path))
    verdict = conflict_resolver.run_agent_turn(str(tmp_path), "claude-agent", FABLE, "prompt")

    assert caught.value.quota_stop is None
    assert caught.value.quota_cause is None
    assert read_quota_stop(str(caught.value)) is None
    assert verdict is not None
    assert verdict.verdict == "agent_failed"
    assert read_quota_stop(verdict.reason) is None


def _regex_call_literals(tree: ast.AST) -> list[str]:
    literals: list[str] = []
    regex_funcs = {"compile", "search", "match", "fullmatch", "findall", "finditer"}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        is_re_call = isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id == "re"
        if not (is_re_call and func.attr in regex_funcs):
            continue
        for arg in node.args[:1]:
            for sub in ast.walk(arg):
                if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                    literals.append(sub.value)
    return literals


def test_only_provider_limits_defines_provider_limit_regexes() -> None:
    offenders: list[tuple[str, str]] = []
    for path in sorted(SRC_ROOT.rglob("*.py")):
        rel = path.relative_to(SRC_ROOT).as_posix()
        if rel in NON_PROVIDER_LIMIT_REGEX_MODULES:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for pattern in _regex_call_literals(tree):
            lowered = pattern.lower()
            if any(token in lowered for token in PROVIDER_LIMIT_REGEX_TOKENS):
                offenders.append((rel, pattern))

    assert offenders == []


def test_resolver_modules_have_no_private_limit_regex_and_use_shared_classifier() -> None:
    for rel in RESOLVER_MODULES_WITHOUT_LIMIT_REGEX:
        source = (SRC_ROOT / rel).read_text(encoding="utf-8")
        assert "_USAGE_LIMIT" not in source
        tree = ast.parse(source)
        assert _regex_call_literals(tree) == []

    for rel in ("entrypoint/review_loop_resolver.py", "entrypoint/conflict_resolver.py"):
        source = (SRC_ROOT / rel).read_text(encoding="utf-8")
        assert "rendered_quota_cause" in source
