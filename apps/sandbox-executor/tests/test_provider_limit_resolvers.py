from __future__ import annotations

import ast
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import review_failure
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
# why: a pattern module is named here with its reason, so a new limit pattern anywhere else fails the proof.
MODULES_WITH_LIMIT_WORDED_PATTERNS = {
    "provider_limits.py": "the one shared rule for provider limit messages",
    "quota_park.py": "reads back the quota cause the shared rule rendered into a failure label",
    "github_rate_limit_wait.py": "GitHub API refusals, which no model provider sends",
    "orchestration/transient_recovery.py": "package download failures, which no model provider sends",
}
LIMIT_WORDING_STEMS = (
    "limit",
    "quota",
    "429",
    "too many requests",
    "resource exhausted",
    "credit",
    "throttl",
    "exhaust",
)
REGEX_FUNCTIONS = frozenset({"compile", "search", "match", "fullmatch", "findall", "finditer", "sub", "subn", "split"})
PATTERN_SPACING = re.compile(r"(?:\\s|\[[^\]]*\\s[^\]]*\]|[-_])[+*?]?")
FORMER_PRIVATE_PATTERNS = (
    r"session limit|usage limit|rate limit",
    r"usage[\s_-]+limit\s+reached",
    r"(?i)\bquota\b",
    r"RESOURCE_EXHAUSTED",
)
RESOLVER_MODULES = (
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


@pytest.mark.parametrize(("message", "_scope", "_reset_at"), SIX_MESSAGES)
def test_neither_resolver_recognises_a_limit_once_the_shared_rule_is_silenced(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    message: str,
    _scope: LimitScope,
    _reset_at: datetime | None,
) -> None:
    turn = TurnResult(returncode=1, stdout=f"{message}\n", stderr=f"{message}\n")
    dispositions_path = tmp_path / "iter-1" / "dispositions.json"
    monkeypatch.setattr(review_failure, "limit_stop_of_turn", lambda *_a, **_kw: None)
    monkeypatch.setattr(review_loop_resolver, "get_runner", lambda *_a, **_kw: _FakeRunner())
    monkeypatch.setattr(review_loop_resolver, "run_turn", lambda *_a, **_kw: turn)
    monkeypatch.setattr(conflict_resolver, "get_runner", lambda *_a, **_kw: _FakeRunner())
    monkeypatch.setattr(conflict_resolver, "run_turn", lambda *_a, **_kw: turn)

    with pytest.raises(ResolverTurnError) as caught:
        _run_resolver_agent(str(tmp_path), "claude-agent", FABLE, "prompt", str(dispositions_path))
    verdict = conflict_resolver.run_agent_turn(str(tmp_path), "claude-agent", FABLE, "prompt")

    assert caught.value.quota_stop is None
    assert read_quota_stop(str(caught.value)) is None
    assert verdict is not None
    assert read_quota_stop(verdict.reason) is None


def _is_regex_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
        return False
    module = node.func.value
    return isinstance(module, ast.Name) and module.id == "re" and node.func.attr in REGEX_FUNCTIONS


def _module_level_values(tree: ast.Module) -> dict[str, ast.expr]:
    values: dict[str, ast.expr] = {}
    for statement in tree.body:
        if isinstance(statement, ast.Assign):
            values.update({target.id: statement.value for target in statement.targets if isinstance(target, ast.Name)})
        elif isinstance(statement, ast.AnnAssign) and isinstance(statement.target, ast.Name) and statement.value:
            values[statement.target.id] = statement.value
    return values


def _regex_patterns(source: str) -> list[str]:
    tree = ast.parse(source)
    named = _module_level_values(tree)
    patterns: list[str] = []
    for call in (node for node in ast.walk(tree) if _is_regex_call(node)):
        for argument in call.args[:1]:
            parts = [named.get(part.id, part) if isinstance(part, ast.Name) else part for part in ast.walk(argument)]
            texts = (text for part in parts for text in ast.walk(part) if isinstance(text, ast.Constant))
            patterns.extend(text.value for text in texts if isinstance(text.value, str))
    return patterns


def _limit_worded(pattern: str) -> bool:
    wording = PATTERN_SPACING.sub(" ", pattern).lower()
    return any(stem in wording for stem in LIMIT_WORDING_STEMS)


def _imports_regex_module(source: str) -> bool:
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import) and any(alias.name in {"re", "regex"} for alias in node.names):
            return True
        if isinstance(node, ast.ImportFrom) and node.module in {"re", "regex"}:
            return True
    return False


@pytest.mark.parametrize("pattern", FORMER_PRIVATE_PATTERNS)
def test_the_proof_would_catch_a_private_limit_pattern_written_inline_or_as_a_constant(pattern: str) -> None:
    inline = f"import re\n\ndef hit(text):\n    return re.search({pattern!r}, text)\n"
    constant = f"import re\n\n_USAGE_LIMIT = re.compile({pattern!r})\n"
    named = f"import re\n\n_WORDING = {pattern!r}\n\ndef hit(text):\n    return re.search(_WORDING, text)\n"

    for source in (inline, constant, named):
        assert [found for found in _regex_patterns(source) if _limit_worded(found)] == [pattern]


def test_limit_worded_regex_calls_live_only_in_the_shared_rule_and_the_named_non_provider_modules() -> None:
    modules_with_limit_patterns = {
        path.relative_to(SRC_ROOT).as_posix()
        for path in sorted(SRC_ROOT.rglob("*.py"))
        if any(_limit_worded(pattern) for pattern in _regex_patterns(path.read_text(encoding="utf-8")))
    }

    assert modules_with_limit_patterns == set(MODULES_WITH_LIMIT_WORDED_PATTERNS)


@pytest.mark.parametrize("module", RESOLVER_MODULES)
def test_resolver_modules_match_no_text_themselves(module: str) -> None:
    source = (SRC_ROOT / module).read_text(encoding="utf-8")

    assert not _imports_regex_module(source)
    assert "_USAGE_LIMIT" not in source


@pytest.mark.parametrize("module", ["entrypoint/review_loop_resolver.py", "entrypoint/conflict_resolver.py"])
def test_resolver_entrypoints_ask_the_shared_classifier(module: str) -> None:
    tree = ast.parse((SRC_ROOT / module).read_text(encoding="utf-8"))
    imported = {
        (node.module, alias.name) for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) for alias in node.names
    }
    called = {node.func.id for node in ast.walk(tree) if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)}

    assert ("sandbox_executor.quota_park", "rendered_quota_cause") in imported
    assert "rendered_quota_cause" in called
