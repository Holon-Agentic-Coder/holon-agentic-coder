from __future__ import annotations

import ast
import json
from datetime import UTC, datetime, tzinfo
from pathlib import Path

import pytest
from sandbox_executor import review_failure
from sandbox_executor.entrypoint import conflict_resolver, review_loop_resolver
from sandbox_executor.entrypoint.conflict_resolver_verify import AGENT_FAILED
from sandbox_executor.entrypoint.review_loop import _run_resolver_mode
from sandbox_executor.entrypoint.review_loop_resolver import ResolverTurnError, _run_resolver_agent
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
    DAILY_LIMIT,
    FABLE_LIMIT,
    MELBOURNE,
    MONTHLY_SPEND_LIMIT,
    ORDINARY_OUTPUT,
    ORG_SPEND_LIMIT,
    SESSION_LIMIT,
    UNRELATED_ERROR,
    WEEKLY_LIMIT,
)
from tests.test_review_loop_quota import _FakeRunner, _setup_resolver_mode

pytestmark = pytest.mark.usefixtures("isolated_cooldown_and_discovery")

FABLE = "claude-fable-5-2"
OPUS_5_6 = "claude-opus-5-6"
ONE_MODEL = False
WHOLE_ACCOUNT = True
NamedReset = tuple[tzinfo, str, str]
NO_RESET_NAMED = None
# why: both entrypoints read the real clock, so a reset is stated as the wall-clock time its message names.
SIX_MESSAGES_IN_A_RESOLVER = [
    pytest.param(FABLE_LIMIT, ONE_MODEL, NO_RESET_NAMED, id="fable"),
    pytest.param(SESSION_LIMIT, WHOLE_ACCOUNT, (MELBOURNE, "%H:%M", "17:40"), id="session"),
    pytest.param(DAILY_LIMIT, WHOLE_ACCOUNT, (MELBOURNE, "%H:%M", "09:05"), id="daily"),
    pytest.param(WEEKLY_LIMIT, WHOLE_ACCOUNT, (MELBOURNE, "%H:%M", "09:05"), id="weekly"),
    pytest.param(MONTHLY_SPEND_LIMIT, ONE_MODEL, NO_RESET_NAMED, id="monthly-switch"),
    pytest.param(ORG_SPEND_LIMIT, WHOLE_ACCOUNT, (UTC, "%m-%d %H:%M", "12-07 19:00"), id="org"),
]
MODEL_LIMIT_MESSAGES = [
    pytest.param(row.values[0], id=row.id) for row in SIX_MESSAGES_IN_A_RESOLVER if not row.values[1]
]
ACCOUNT_LIMIT_MESSAGES = [
    pytest.param(row.values[0], row.values[2], id=row.id) for row in SIX_MESSAGES_IN_A_RESOLVER if row.values[1]
]

SRC_ROOT = Path(__file__).resolve().parents[1] / "src" / "sandbox_executor"
RESOLVER_ENTRYPOINTS = ("entrypoint/review_loop_resolver.py", "entrypoint/conflict_resolver.py")
RESOLVER_HOST_MODULES = ("flow/conflict_resolver_role.py", "flow/conflict_resolver_limit.py")
REMOVED_PRIVATE_PATTERN = "session limit|usage limit|rate limit"
LIMIT_WORDS = ("limit", "quota", "429")
RE_FUNCTIONS_TAKING_A_PATTERN = frozenset(
    {"compile", "search", "match", "fullmatch", "findall", "finditer", "sub", "subn", "split"}
)
MODULES_WITH_A_LIMIT_WORDED_PATTERN = {
    "provider_limits.py": "the shared rule, the one place that recognises a provider limit message",
    "quota_park.py": "reads back the cause the shared classification rendered and judges no provider output",
    "github_rate_limit_wait.py": "the request quota of the GitHub API, which no provider turn reports",
    "orchestration/transient_recovery.py": "a 429 from a package index in a CI log, which is a transient CI failure",
}


def _fake_the_turn_of_both_resolvers(monkeypatch: pytest.MonkeyPatch, turn: TurnResult) -> None:
    for entrypoint in (review_loop_resolver, conflict_resolver):
        monkeypatch.setattr(entrypoint, "get_runner", lambda *_a, **_kw: _FakeRunner())
        monkeypatch.setattr(entrypoint, "run_turn", lambda *_a, **_kw: turn)


def _stopped_on_the_error_text(message: str) -> TurnResult:
    return TurnResult(returncode=1, stdout="partial reply\n", stderr=f"warning: retrying\n{message}\n")


def _dispositions_path(tmp_path: Path) -> Path:
    return tmp_path / "iter-1" / "dispositions.json"


def _review_resolver_error(tmp_path: Path) -> ResolverTurnError:
    with pytest.raises(ResolverTurnError) as caught:
        _run_resolver_agent(str(tmp_path), "claude-agent", FABLE, "prompt", str(_dispositions_path(tmp_path)))
    return caught.value


def _conflict_resolver_stop(tmp_path: Path) -> QuotaStop | None:
    verdict = conflict_resolver.run_agent_turn(str(tmp_path), "claude-agent", FABLE, "prompt")
    assert verdict is not None
    assert verdict.verdict == AGENT_FAILED
    return read_quota_stop(verdict.reason)


def _assert_resets_at_the_named_wall_clock(reset_at: datetime | None, named_reset: NamedReset | None) -> None:
    if named_reset is NO_RESET_NAMED:
        assert reset_at is None
        return
    zone, wall_clock_format, wall_clock = named_reset
    assert reset_at is not None
    assert reset_at.astimezone(zone).strftime(wall_clock_format) == wall_clock


def _assert_is_the_limit(stop: QuotaStop | None, account_wide: bool, named_reset: NamedReset | None) -> None:
    assert stop is not None
    assert stop.account_wide is account_wide
    _assert_resets_at_the_named_wall_clock(stop.reset_at, named_reset)


@pytest.mark.parametrize(("message", "account_wide", "named_reset"), SIX_MESSAGES_IN_A_RESOLVER)
def test_both_resolvers_read_each_real_limit_message_with_its_scope_and_its_named_reset(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    message: str,
    account_wide: bool,
    named_reset: NamedReset | None,
) -> None:
    _fake_the_turn_of_both_resolvers(monkeypatch, _stopped_on_the_error_text(message))

    review_error = _review_resolver_error(tmp_path)
    conflict_stop = _conflict_resolver_stop(tmp_path)

    _assert_is_the_limit(review_error.quota_stop, account_wide, named_reset)
    assert read_quota_stop(str(review_error)) == review_error.quota_stop
    _assert_is_the_limit(conflict_stop, account_wide, named_reset)


@pytest.mark.parametrize("message", MODEL_LIMIT_MESSAGES)
def test_review_resolver_stopped_by_a_model_limit_on_fable_runs_again_on_opus_5_6_and_logs_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], message: str
) -> None:
    seen_models: list[str] = []
    args, result_file = _setup_resolver_mode(
        tmp_path,
        monkeypatch,
        {FABLE: _stopped_on_the_error_text(message), OPUS_5_6: TurnResult(returncode=0)},
        seen_models,
    )

    with pytest.raises(SystemExit) as exited:
        _run_resolver_mode(args, str(tmp_path), "feature", "claude-agent", FABLE)

    assert exited.value.code == 0
    assert seen_models == [FABLE, OPUS_5_6]
    assert (
        f"Quota step-down: claude-agent / {FABLE} is out of quota (no reset time was named); continuing on {OPUS_5_6}."
    ) in capsys.readouterr().err
    outcome = json.loads(result_file.read_text(encoding="utf-8"))
    assert outcome["error"] is None
    assert "quota_park" not in outcome
    [step_down] = outcome["model_step_downs"]
    assert (step_down["exhausted_model"], step_down["replacement_model"]) == (FABLE, OPUS_5_6)


@pytest.mark.parametrize(("message", "named_reset"), ACCOUNT_LIMIT_MESSAGES)
def test_review_resolver_stopped_by_an_account_limit_tries_no_other_model_and_parks_with_the_reset(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    message: str,
    named_reset: NamedReset,
) -> None:
    seen_models: list[str] = []
    args, result_file = _setup_resolver_mode(
        tmp_path, monkeypatch, {FABLE: _stopped_on_the_error_text(message)}, seen_models
    )

    with pytest.raises(SystemExit) as exited:
        _run_resolver_mode(args, str(tmp_path), "feature", "claude-agent", FABLE)

    assert exited.value.code == 1
    assert seen_models == [FABLE]
    assert "Quota step-down:" not in capsys.readouterr().err
    outcome = json.loads(result_file.read_text(encoding="utf-8"))
    assert "model_step_downs" not in outcome
    park = outcome["quota_park"]
    assert (park["status"], park["stage"], park["exhausted_model"]) == (PARKED_QUOTA, REVIEW_STAGE, FABLE)
    reset_at, resume_after = (
        datetime.strptime(park[moment], RECORD_TIME_FORMAT).replace(tzinfo=UTC)
        for moment in ("reset_at", "resume_after")
    )
    _assert_resets_at_the_named_wall_clock(reset_at, named_reset)
    assert resume_after - reset_at == RESUME_MARGIN
    _assert_is_the_limit(read_quota_stop(outcome["error"]), WHOLE_ACCOUNT, named_reset)


@pytest.mark.parametrize(("message", "_account_wide", "_named_reset"), SIX_MESSAGES_IN_A_RESOLVER)
def test_a_turn_that_exited_zero_is_no_quota_stop_in_either_resolver_whatever_its_output_says(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    message: str,
    _account_wide: bool,
    _named_reset: NamedReset | None,
) -> None:
    applied = [{"id": "FIND-001", "disposition": "applied"}]
    _dispositions_path(tmp_path).parent.mkdir(parents=True)
    _dispositions_path(tmp_path).write_text(json.dumps(applied), encoding="utf-8")
    _fake_the_turn_of_both_resolvers(monkeypatch, TurnResult(returncode=0, stdout=f"{message}\n", stderr=message))

    dispositions = _run_resolver_agent(
        str(tmp_path), "claude-agent", FABLE, "prompt", str(_dispositions_path(tmp_path))
    )
    verdict = conflict_resolver.run_agent_turn(str(tmp_path), "claude-agent", FABLE, "prompt")

    assert dispositions == applied
    assert verdict is None


@pytest.mark.parametrize("ordinary_line", ORDINARY_OUTPUT)
def test_a_failed_turn_whose_reply_only_mentions_a_limit_is_no_quota_stop_in_either_resolver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ordinary_line: str
) -> None:
    mentioning_turn = TurnResult(returncode=1, stdout=f"checking the change\n{ordinary_line}\n", stderr=UNRELATED_ERROR)
    _fake_the_turn_of_both_resolvers(monkeypatch, mentioning_turn)

    review_error = _review_resolver_error(tmp_path)
    conflict_stop = _conflict_resolver_stop(tmp_path)

    assert review_error.quota_stop is None
    assert review_error.quota_cause is None
    assert read_quota_stop(str(review_error)) is None
    assert conflict_stop is None


@pytest.mark.parametrize(("message", "_account_wide", "_named_reset"), SIX_MESSAGES_IN_A_RESOLVER)
def test_neither_resolver_finds_a_quota_stop_once_the_shared_rule_answers_none(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    message: str,
    _account_wide: bool,
    _named_reset: NamedReset | None,
) -> None:
    monkeypatch.setattr(review_failure, "limit_stop_of_turn", lambda *_a, **_kw: None)
    _fake_the_turn_of_both_resolvers(monkeypatch, _stopped_on_the_error_text(message))

    review_error = _review_resolver_error(tmp_path)
    conflict_stop = _conflict_resolver_stop(tmp_path)

    assert review_error.quota_stop is None
    assert review_error.quota_cause is None
    assert read_quota_stop(str(review_error)) is None
    assert conflict_stop is None


def _module_tree(module: str) -> ast.Module:
    return ast.parse((SRC_ROOT / module).read_text(encoding="utf-8"))


def _imports_re(tree: ast.Module) -> bool:
    imported = [alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names]
    imported += [node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module]
    return any(name == "re" or name.startswith("re.") for name in imported)


def _called_names(tree: ast.Module) -> set[str]:
    return {node.func.id for node in ast.walk(tree) if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)}


@pytest.mark.parametrize("module", RESOLVER_ENTRYPOINTS + RESOLVER_HOST_MODULES)
def test_no_resolver_module_imports_re(module: str) -> None:
    assert not _imports_re(_module_tree(module))


@pytest.mark.parametrize("module", RESOLVER_ENTRYPOINTS)
def test_both_resolver_entrypoints_ask_the_shared_classification_for_the_quota_cause(module: str) -> None:
    assert "rendered_quota_cause" in _called_names(_module_tree(module))


def _string_constants(node: ast.AST) -> list[str]:
    return [part.value for part in ast.walk(node) if isinstance(part, ast.Constant) and isinstance(part.value, str)]


def _module_level_strings(tree: ast.Module) -> dict[str, list[str]]:
    named: dict[str, list[str]] = {}
    for statement in tree.body:
        if isinstance(statement, ast.Assign):
            targets, value = statement.targets, statement.value
        elif isinstance(statement, ast.AnnAssign) and statement.value is not None:
            targets, value = [statement.target], statement.value
        else:
            continue
        for target in targets:
            if isinstance(target, ast.Name):
                named[target.id] = _string_constants(value)
    return named


def _patterns_passed_to_re(tree: ast.Module) -> list[str]:
    named = _module_level_strings(tree)
    patterns: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        function = node.func
        if not (isinstance(function, ast.Attribute) and isinstance(function.value, ast.Name)):
            continue
        if function.value.id != "re" or function.attr not in RE_FUNCTIONS_TAKING_A_PATTERN:
            continue
        pattern = node.args[0]
        patterns += _string_constants(pattern)
        patterns += [
            text for part in ast.walk(pattern) if isinstance(part, ast.Name) for text in named.get(part.id, [])
        ]
    return patterns


def _limit_worded_patterns(source: str) -> list[str]:
    patterns = _patterns_passed_to_re(ast.parse(source))
    return [pattern for pattern in patterns if any(word in pattern.lower() for word in LIMIT_WORDS)]


@pytest.mark.parametrize(
    "source",
    [
        pytest.param(
            f'import re\n\n_USAGE_LIMIT = re.compile(r"{REMOVED_PRIVATE_PATTERN}", re.IGNORECASE)\n',
            id="inline-as-both-resolvers-held-it",
        ),
        pytest.param(
            f'import re\n\n_WORDING = "{REMOVED_PRIVATE_PATTERN}"\n\n\n'
            "def stopped(output):\n    return re.search(_WORDING, output)\n",
            id="through-a-module-level-name",
        ),
    ],
)
def test_the_source_scan_flags_the_pattern_both_resolvers_used_to_hold(source: str) -> None:
    assert _limit_worded_patterns(source) == [REMOVED_PRIVATE_PATTERN]


def test_the_source_scan_passes_a_pattern_without_limit_wording() -> None:
    assert _limit_worded_patterns('import re\n\n_TOKEN = re.compile(r"sk-ant-[A-Za-z0-9_]*")\n') == []


def test_only_the_listed_modules_pass_a_limit_worded_pattern_to_re() -> None:
    # why: the scan follows no loop variable, so it misses the table in orchestration/slot_idle_causes.py, which
    # why: labels why a launch slot idled from text the engine wrote and classifies no provider turn.
    found = {
        module.relative_to(SRC_ROOT).as_posix()
        for module in SRC_ROOT.rglob("*.py")
        if _limit_worded_patterns(module.read_text(encoding="utf-8"))
    }

    assert found == set(MODULES_WITH_A_LIMIT_WORDED_PATTERN)
