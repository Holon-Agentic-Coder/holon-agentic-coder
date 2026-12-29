from __future__ import annotations

import ast
import json
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path

import pytest
from sandbox_executor import review_failure
from sandbox_executor.budgets import StageTimer
from sandbox_executor.calibration_rows import is_infrastructure_failure
from sandbox_executor.entrypoint import conflict_resolver, review_loop_resolver
from sandbox_executor.entrypoint.conflict_resolver_verify import AGENT_FAILED
from sandbox_executor.entrypoint.review_loop import _run_resolver_mode
from sandbox_executor.entrypoint.review_loop_resolver import ResolverTurnError, _run_resolver_agent
from sandbox_executor.flow import conflict_resolver_role
from sandbox_executor.flow.conflict_resolver_role import _ConflictCodeResolver
from sandbox_executor.flow.context import FlowStage
from sandbox_executor.flow.limit_wait import LimitClock
from sandbox_executor.flow.pipeline_stage_scope import _stage_scope
from sandbox_executor.flow_limits import LIMIT_WAIT_MAX_SECONDS_ENV, FlowLimits, flow_limits_scope
from sandbox_executor.preflight_cooldown import record_model_cooldown
from sandbox_executor.quota_park import (
    PARKED_QUOTA,
    RECORD_TIME_FORMAT,
    RESUME_MARGIN,
    REVIEW_STAGE,
    QuotaStop,
    read_quota_stop,
    rendered_quota_cause,
)
from sandbox_executor.turns import TurnResult

from tests.flow.test_conflict_resolver_role import (
    APP_CONFLICT,
    BASE_FILES,
    HAIKU,
    OPUS,
    SONNET,
    FakeDispatcher,
    ScriptedAttempt,
    _context,
    _resolve,
    _sync,
)
from tests.flow_repo_templates import flow_history_copy
from tests.test_provider_limits import (
    DAILY_LIMIT,
    FABLE_LIMIT,
    MELBOURNE,
    MONTHLY_SPEND_LIMIT,
    NOW,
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
FAILED_TURN = TurnResult(returncode=1, stdout="partial reply\n")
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
LAST_LINES_THAT_ONLY_MENTION_A_LIMIT = [
    "FAILED tests/test_x.py::test_wait[rate_limit]",
    "FAILED test_x[rate_limit]",
    "test_client_rate_limit",
    "429 # too many requests",
    "429 #too many requests",
    "status_code = 429  # too many requests",
    "if status == 429:  # too many requests",
    "a finding about a rate limit header",
    "The rate limit header is not checked",
    "Error: rate limit header missing",
    "missing rate limit response header",
    "the client ignores the account rate limit",
]
LAST_LINES_THAT_GO_ON_AS_A_SENTENCE_ABOUT_A_LIMIT = [
    "Quota exceeded branch is untested",
    "quota exceeded errors are swallowed in client.py",
    "Too many requests are sent by the poller",
    "Rate limit reached branch is untested",
    "Rate limit errors are swallowed in client.py",
    "Usage limit errors are swallowed in client.py",
    "HTTP 429 responses are swallowed in client.py",
    "Too many requests were made by the test client",
    "Error: quota exceeded branch is untested",
    "The quota exceeded branch is untested",
    "Session limit branch is untested",
    "Quota exceeded path is untested",
    "Quota exceeded case is untested",
    "quota exceeded responses are swallowed in server.py",
    "Quota exceeded edge case is untested",
    "Quota exceeded else branch is untested",
    "The quota exceeded client branch is untested",
    "Rate limit hit branch is untested",
    "Quota exceeded code cannot be reached",
    "Quota exceeded error cannot be reached",
    "Rate limit fallback is reached by no test",
    "Quota exceeded handlers are untested",
    "HTTP 429 warnings are swallowed in client.py",
    "Quota exceeded functionality is untested",
    "Rate limit config is ignored",
    "Quota exceeded telemetry is not covered",
    "Quota exceeded branch raised TypeError",
    "Quota exceeded branch never ran",
    "Rate limit errors crashed the worker",
    "Quota exceeded errors in 'client.py' are swallowed",
    "Quota exceeded errors in `client.py` are swallowed",
    'Quota exceeded errors in "client.py" are swallowed',
    "Too many requests are sent by 'poller.py'",
    "Too many requests are sent by `poller.py`",
    "quota exceeded errors (HTTP 429) are swallowed in client.py",
    "Too many requests to the API are sent by the poller",
    "Quota exceeded branch (client.py:12) is untested",
    "Rate limit and usage limit errors are swallowed in client.py",
]
QUOTA_OF_A_NAMED_MODEL = "gemini-4-neon quota exceeded"
LIMIT_THAT_RESETS_AT_NINE = "Rate limit reached. Resets 9am UTC"
REAL_MESSAGES_THAT_STATE_A_LIMIT = [
    "HTTP 429 curl 22",
    QUOTA_OF_A_NAMED_MODEL,
    "429 insufficient_quota",
    "Error: 429 insufficient_quota",
    "Error: 429 status code (no body)",
    "Quota exceeded for requests per day",
    "Quota exceeded. Please retry in 30s",
    "Too many requests, please try again later",
    "Too many requests are being sent, please slow down",
    "Too many requests have been sent. Try again in 20s",
    "Rate limit error: slow down",
    "Usage limit has been reached",
    LIMIT_THAT_RESETS_AT_NINE,
]
ERROR_RESULT = "error result"
CHANNELS_OF_A_LAST_LINE = ("stdout", "stderr", ERROR_RESULT)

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
    "provider_limit_mentions.py": "the part of the shared rule that tells a mention from a stated limit",
    "provider_reset_time.py": "ends a reset clause at the next limit or quota word and classifies no provider turn",
    "calibration_rows.py": "reads the limit stops that stored ledger rows recorded, older forms included",
    "quota_park.py": "reads back the cause the shared classification rendered and judges no provider output",
    "github_rate_limit_wait.py": "the request quota of the GitHub API, which no provider turn reports",
    "orchestration/transient_recovery.py": "a 429 from a package index in a CI log, which is a transient CI failure",
}


def _fake_the_turn_of_both_resolvers(monkeypatch: pytest.MonkeyPatch, turn: TurnResult) -> None:
    for entrypoint in (review_loop_resolver, conflict_resolver):
        monkeypatch.setattr(entrypoint, "get_runner", lambda *_a, **_kw: _FakeRunner())
        monkeypatch.setattr(entrypoint, "run_turn", lambda *_a, **_kw: turn)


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
    _fake_the_turn_of_both_resolvers(monkeypatch, replace(FAILED_TURN, stderr=message))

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
        {FABLE: replace(FAILED_TURN, stderr=message), OPUS_5_6: TurnResult(returncode=0)},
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
        tmp_path, monkeypatch, {FABLE: replace(FAILED_TURN, stderr=message)}, seen_models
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


@pytest.mark.parametrize("stream", ["stderr", "stdout"])
@pytest.mark.parametrize("mentioning_line", LAST_LINES_THAT_ONLY_MENTION_A_LIMIT)
def test_a_turn_that_failed_otherwise_and_ends_on_a_mention_of_a_limit_is_no_quota_stop_in_either_resolver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mentioning_line: str, stream: str
) -> None:
    mentioning_output = {stream: f"checking the change\n{mentioning_line}\n"}
    _fake_the_turn_of_both_resolvers(monkeypatch, replace(FAILED_TURN, **mentioning_output))

    review_error = _review_resolver_error(tmp_path)
    conflict_stop = _conflict_resolver_stop(tmp_path)

    assert review_error.quota_stop is None
    assert review_error.quota_cause is None
    assert read_quota_stop(str(review_error)) is None
    assert conflict_stop is None


@pytest.mark.parametrize("stream", ["stderr", "stdout"])
@pytest.mark.parametrize(
    "limit_line",
    [
        "API Error: 429 Too Many Requests",
        "429: rate limit reached",
        "Attempt # 3: 429 Too Many Requests",
        "429 Too Many Requests # 3",
    ],
)
def test_a_turn_that_ends_on_a_stated_429_stays_a_quota_stop_in_both_resolvers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit_line: str, stream: str
) -> None:
    stopping_output = {stream: f"checking the change\n{limit_line}\n"}
    _fake_the_turn_of_both_resolvers(monkeypatch, replace(FAILED_TURN, **stopping_output))

    review_error = _review_resolver_error(tmp_path)

    assert review_error.quota_stop is not None
    assert read_quota_stop(str(review_error)) == review_error.quota_stop
    assert _conflict_resolver_stop(tmp_path) is not None


def _failed_turn_ending_on(last_line: str, channel: str) -> TurnResult:
    if channel == ERROR_RESULT:
        return replace(FAILED_TURN, stdout=json.dumps({"type": "result", "is_error": True, "result": last_line}))
    return replace(FAILED_TURN, **{channel: f"checking the change\n{last_line}\n"})


def _assert_no_quota_stop_in_either_resolver(tmp_path: Path) -> None:
    review_error = _review_resolver_error(tmp_path)

    assert review_error.quota_stop is None
    assert review_error.quota_cause is None
    assert read_quota_stop(str(review_error)) is None
    assert _conflict_resolver_stop(tmp_path) is None


@pytest.mark.parametrize("channel", CHANNELS_OF_A_LAST_LINE)
@pytest.mark.parametrize("mentioning_line", LAST_LINES_THAT_GO_ON_AS_A_SENTENCE_ABOUT_A_LIMIT)
def test_a_last_line_that_goes_on_as_a_sentence_about_a_limit_is_no_quota_stop_in_either_resolver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mentioning_line: str, channel: str
) -> None:
    _fake_the_turn_of_both_resolvers(monkeypatch, _failed_turn_ending_on(mentioning_line, channel))

    _assert_no_quota_stop_in_either_resolver(tmp_path)


@pytest.mark.parametrize(
    ("message", "channel"),
    [
        (message, channel)
        for message in REAL_MESSAGES_THAT_STATE_A_LIMIT
        for channel in CHANNELS_OF_A_LAST_LINE
        if (message, channel) != (QUOTA_OF_A_NAMED_MODEL, "stdout")
    ],
)
def test_a_real_message_that_states_a_limit_is_a_quota_stop_in_both_resolvers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, message: str, channel: str
) -> None:
    _fake_the_turn_of_both_resolvers(monkeypatch, _failed_turn_ending_on(message, channel))

    review_error = _review_resolver_error(tmp_path)
    conflict_stop = _conflict_resolver_stop(tmp_path)

    assert review_error.quota_stop is not None
    assert read_quota_stop(str(review_error)) == review_error.quota_stop
    assert conflict_stop is not None
    if message == LIMIT_THAT_RESETS_AT_NINE:
        nine_utc = (UTC, "%H:%M", "09:00")
        _assert_resets_at_the_named_wall_clock(review_error.quota_stop.reset_at, nine_utc)
        _assert_resets_at_the_named_wall_clock(conflict_stop.reset_at, nine_utc)


@pytest.mark.parametrize(
    ("line", "channel"),
    [
        (QUOTA_OF_A_NAMED_MODEL, "stdout"),
        *(("Resets 9am UTC", channel) for channel in CHANNELS_OF_A_LAST_LINE),
    ],
)
def test_a_model_name_in_the_reply_and_a_reset_without_a_limit_are_no_quota_stop_in_either_resolver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, line: str, channel: str
) -> None:
    _fake_the_turn_of_both_resolvers(monkeypatch, _failed_turn_ending_on(line, channel))

    _assert_no_quota_stop_in_either_resolver(tmp_path)


@pytest.mark.parametrize(("message", "_account_wide", "_named_reset"), SIX_MESSAGES_IN_A_RESOLVER)
def test_neither_resolver_finds_a_quota_stop_once_the_shared_rule_answers_none(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    message: str,
    _account_wide: bool,
    _named_reset: NamedReset | None,
) -> None:
    monkeypatch.setattr(review_failure, "limit_stop_of_turn", lambda *_a, **_kw: None)
    _fake_the_turn_of_both_resolvers(monkeypatch, replace(FAILED_TURN, stderr=message))

    review_error = _review_resolver_error(tmp_path)
    conflict_stop = _conflict_resolver_stop(tmp_path)

    assert review_error.quota_stop is None
    assert review_error.quota_cause is None
    assert read_quota_stop(str(review_error)) is None
    assert conflict_stop is None


def _imports_re(tree: ast.Module) -> bool:
    imported = [alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names]
    imported += [node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module]
    return any(name == "re" or name.startswith("re.") for name in imported)


def _called_names(tree: ast.Module) -> set[str]:
    return {node.func.id for node in ast.walk(tree) if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)}


@pytest.mark.parametrize("module", RESOLVER_ENTRYPOINTS + RESOLVER_HOST_MODULES)
def test_no_resolver_module_imports_re(module: str) -> None:
    assert not _imports_re(ast.parse((SRC_ROOT / module).read_text(encoding="utf-8")))


@pytest.mark.parametrize("module", RESOLVER_ENTRYPOINTS)
def test_both_resolver_entrypoints_ask_the_shared_classification_for_the_quota_cause(module: str) -> None:
    tree = ast.parse((SRC_ROOT / module).read_text(encoding="utf-8"))

    assert "rendered_quota_cause" in _called_names(tree)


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


SESSION_RESET, SESSION_RESUME, SECONDS_UNTIL_SESSION_RESUME = "2026-12-01T06:40:00Z", "2026-12-01T06:41:00Z", 13260.0
ORG_RESET = "2026-12-07T19:00:00Z"
A_WINDOW_HOLDING_THE_SESSION_RESET = FlowLimits(limit_wait_max_seconds=6 * 3600)
RELATIVE_SESSION_LIMIT = "You've hit your session limit, try again in 10m"
NO_OTHER_MODEL_IS_TRIED = "no other model is tried"
NO_MODEL_IS_LEFT = (
    "the conflict resolver has no model left to continue on: each one it may use was tried or is cooling down"
)


@dataclass
class _WaitingClock:
    moment: datetime = NOW
    slept_seconds: list[float] = field(default_factory=list)

    def now(self) -> datetime:
        return self.moment

    def sleep(self, seconds: float) -> None:
        self.slept_seconds.append(seconds)
        self.moment += timedelta(seconds=seconds)


@dataclass(frozen=True)
class _LimitedSync:
    status: str
    tiers: list[str]
    slept_seconds: list[float]
    log_text: str
    test_result: str


SyncUnderLimits = Callable[..., _LimitedSync]


def _stopped_by(limit_message: str, now: datetime = NOW) -> dict[str, str]:
    cause = rendered_quota_cause(TurnResult(returncode=1, stderr=limit_message), now)
    assert cause is not None
    return {"verdict": AGENT_FAILED, "reason": f"agent turn exited with code 1 ({cause})"}


@pytest.fixture
def sync_under_limits(tmp_path_factory: pytest.TempPathFactory, tmp_path: Path) -> SyncUnderLimits:
    work = flow_history_copy(tmp_path_factory, tmp_path, BASE_FILES, APP_CONFLICT).work

    def sync(
        script: list[ScriptedAttempt] | FakeDispatcher,
        limits: FlowLimits | None = None,
        model: str = OPUS,
        clock: _WaitingClock | None = None,
    ) -> _LimitedSync:
        clock = clock or _WaitingClock()
        dispatcher = script if isinstance(script, FakeDispatcher) else FakeDispatcher(script)
        context = _context(work, dispatcher)
        context.model = model
        resolver = _ConflictCodeResolver(context, clock=LimitClock(now=clock.now, sleep=clock.sleep))
        with flow_limits_scope(limits or FlowLimits()):
            result = _sync(work, dispatcher, code_resolver=resolver)
        return _LimitedSync(
            result.status, dispatcher.tiers(), clock.slept_seconds, "\n".join(context.logs), result.test_result
        )

    return sync


@pytest.mark.parametrize("message", MODEL_LIMIT_MESSAGES)
def test_a_model_limit_on_fable_continues_the_conflict_resolver_on_opus_5_6_and_the_log_says_so(
    sync_under_limits: SyncUnderLimits, monkeypatch: pytest.MonkeyPatch, message: str
) -> None:
    # why: the real ladder reaches fable last, after opus 5.6 was tried, so fable is made the first tier dispatched.
    monkeypatch.setattr(conflict_resolver_role, "tier_ladder", lambda _agent, _model: (FABLE,))

    synced = sync_under_limits([(None, _stopped_by(message)), (_resolve, "resolved")], model=FABLE)

    assert (synced.status, synced.tiers, synced.slept_seconds) == ("merged", [FABLE, OPUS_5_6], [])
    assert (
        f"Quota step-down: claude-agent / {FABLE} is out of quota (no reset time was named); continuing on {OPUS_5_6}."
    ) in synced.log_text


def test_a_model_limit_continues_on_the_untried_model_the_shared_step_down_names(
    sync_under_limits: SyncUnderLimits,
) -> None:
    script = [(None, "cannot_decide"), (None, "lint_failed"), (None, _stopped_by(FABLE_LIMIT)), (_resolve, "resolved")]

    synced = sync_under_limits(script, model=FABLE)

    assert (synced.status, synced.tiers) == ("merged", [HAIKU, SONNET, OPUS_5_6, OPUS])
    assert (
        f"Quota step-down: claude-agent / {OPUS_5_6} is out of quota (no reset time was named); continuing on {OPUS}."
    ) in synced.log_text


def test_a_model_limit_on_the_lowest_model_continues_up_the_ladder_and_the_log_says_so(
    sync_under_limits: SyncUnderLimits,
) -> None:
    synced = sync_under_limits([(None, _stopped_by(MONTHLY_SPEND_LIMIT)), (_resolve, "resolved")])

    assert (synced.status, synced.tiers, synced.slept_seconds) == ("merged", [HAIKU, SONNET], [])
    assert (
        f"Model limit: claude-agent / {HAIKU} is out of quota (no reset time was named); continuing on {SONNET}."
    ) in synced.log_text


def test_a_model_limit_never_returns_to_a_tried_model_and_never_logs_that_it_does(
    sync_under_limits: SyncUnderLimits,
) -> None:
    script = [(None, "cannot_decide"), (None, _stopped_by(MONTHLY_SPEND_LIMIT)), (_resolve, "resolved")]

    synced = sync_under_limits(script)

    assert (synced.status, synced.tiers) == ("merged", [HAIKU, SONNET, OPUS])
    assert (
        f"Model limit: claude-agent / {SONNET} is out of quota (no reset time was named); continuing on {OPUS}."
    ) in synced.log_text
    assert f"continuing on {HAIKU}" not in synced.log_text


FABLE_STOPPED_AFTER_THREE_ORDINARY_FAILURES: list[ScriptedAttempt] = [
    (None, "cannot_decide"),
    (None, "lint_failed"),
    (None, "cannot_decide"),
    (None, _stopped_by(FABLE_LIMIT)),
]


def test_a_model_limit_passes_a_tried_fallback_model_and_continues_on_the_next_untried_one(
    sync_under_limits: SyncUnderLimits,
) -> None:
    script = [*FABLE_STOPPED_AFTER_THREE_ORDINARY_FAILURES, (_resolve, "resolved")]

    synced = sync_under_limits(script, model=FABLE)

    assert (synced.status, synced.tiers) == ("merged", [HAIKU, SONNET, OPUS_5_6, FABLE, OPUS])
    assert (
        f"Model limit: claude-agent / {FABLE} is out of quota (no reset time was named); continuing on {OPUS}."
    ) in synced.log_text
    assert f"continuing on {OPUS_5_6}" not in synced.log_text


def test_a_model_limit_halts_and_says_so_once_every_model_of_the_ladder_was_tried(
    sync_under_limits: SyncUnderLimits,
) -> None:
    script = [*FABLE_STOPPED_AFTER_THREE_ORDINARY_FAILURES, (None, _stopped_by(MONTHLY_SPEND_LIMIT))]

    synced = sync_under_limits(script, model=FABLE)

    assert (synced.status, synced.slept_seconds) == ("blocked", [])
    assert synced.tiers == [HAIKU, SONNET, OPUS_5_6, FABLE, OPUS]
    assert synced.test_result == (
        f"Model limit: claude-agent / {OPUS} is out of quota (no reset time was named); {NO_MODEL_IS_LEFT}."
    )
    assert synced.test_result in synced.log_text


def test_a_model_limit_halts_and_says_so_when_the_untried_fallback_model_is_cooling_down(
    sync_under_limits: SyncUnderLimits,
) -> None:
    record_model_cooldown("claude-agent", OPUS, "quota", now=NOW.timestamp())
    script = [(None, "cannot_decide"), (None, "lint_failed"), (None, _stopped_by(FABLE_LIMIT)), (_resolve, "resolved")]

    synced = sync_under_limits(script, model=OPUS_5_6)

    assert (synced.status, synced.tiers, synced.slept_seconds) == ("blocked", [HAIKU, SONNET, OPUS_5_6], [])
    assert synced.test_result == (
        f"Model limit: claude-agent / {OPUS_5_6} is out of quota (no reset time was named); {NO_MODEL_IS_LEFT}."
    )
    assert synced.test_result in synced.log_text


def test_a_model_limit_under_no_fallback_halts_on_the_first_model_and_says_so(
    sync_under_limits: SyncUnderLimits,
) -> None:
    script = [(None, _stopped_by(MONTHLY_SPEND_LIMIT)), (_resolve, "resolved")]

    synced = sync_under_limits(script, FlowLimits(no_fallback=True))

    assert (synced.status, synced.tiers, synced.slept_seconds) == ("blocked", [HAIKU], [])
    assert synced.test_result.endswith("quota step-down is disabled by --no-fallback.")
    assert synced.test_result in synced.log_text and "continuing on" not in synced.log_text


def test_an_account_limit_inside_the_wait_window_sleeps_until_the_reset_and_tries_the_same_model_again(
    sync_under_limits: SyncUnderLimits,
) -> None:
    script = [(None, _stopped_by(SESSION_LIMIT)), (_resolve, "resolved")]

    synced = sync_under_limits(script, A_WINDOW_HOLDING_THE_SESSION_RESET)

    assert (synced.status, synced.tiers) == ("merged", [HAIKU, HAIKU])
    assert synced.slept_seconds == [SECONDS_UNTIL_SESSION_RESUME]
    assert (
        f"Account limit: claude-agent / {HAIKU} is stopped by a limit that covers the whole account, which resets at "
        f"{SESSION_RESET}; waiting {SECONDS_UNTIL_SESSION_RESUME:.0f}s until {SESSION_RESUME} "
        f"({LIMIT_WAIT_MAX_SECONDS_ENV}=21600); {NO_OTHER_MODEL_IS_TRIED}."
    ) in synced.log_text


def test_an_account_limit_that_names_the_same_reset_after_the_wait_halts_instead_of_waiting_again(
    sync_under_limits: SyncUnderLimits,
) -> None:
    script = [(None, _stopped_by(SESSION_LIMIT)), (None, _stopped_by(SESSION_LIMIT)), (_resolve, "resolved")]

    synced = sync_under_limits(script, A_WINDOW_HOLDING_THE_SESSION_RESET)

    assert (synced.status, synced.tiers, len(synced.slept_seconds)) == ("blocked", [HAIKU, HAIKU], 1)
    assert f"still stopped after waiting until {SESSION_RESUME} (wait 1 of at most 3)" in synced.test_result
    assert NO_OTHER_MODEL_IS_TRIED in synced.test_result and synced.test_result in synced.log_text


class _AlwaysStoppedByARelativeReset(FakeDispatcher):
    def __init__(self, clock: _WaitingClock) -> None:
        super().__init__([])
        self.clock = clock

    def __call__(self, role, runner, model, positional_args, **kwargs) -> int:
        assert len(self.calls) < 10, "the conflict resolver is dispatched without a bound"
        self.clock.moment += timedelta(seconds=90)
        self.script = [(None, _stopped_by(RELATIVE_SESSION_LIMIT, self.clock.moment))]
        return super().__call__(role, runner, model, positional_args, **kwargs)


def test_an_account_limit_that_names_a_later_reset_after_every_wait_halts_after_three_waits(
    sync_under_limits: SyncUnderLimits,
) -> None:
    clock = _WaitingClock()

    synced = sync_under_limits(_AlwaysStoppedByARelativeReset(clock), clock=clock)

    assert (synced.status, synced.tiers, len(synced.slept_seconds)) == ("blocked", [HAIKU] * 4, 3)
    assert "(wait 3 of at most 3)" in synced.test_result
    assert synced.test_result.endswith(f"halting instead of waiting again; {NO_OTHER_MODEL_IS_TRIED}.")
    assert synced.test_result in synced.log_text


@pytest.mark.parametrize("stage", [FlowStage.PLAN, FlowStage.EXECUTE, FlowStage.REVIEW])
def test_an_account_limit_wait_longer_than_the_stage_budget_takes_no_time_from_the_stage(
    sync_under_limits: SyncUnderLimits, stage: FlowStage
) -> None:
    clock = _WaitingClock()
    timer = StageTimer(stage.value, 600.0, clock=lambda: clock.moment.timestamp())
    script = [(None, _stopped_by(SESSION_LIMIT)), (_resolve, "resolved")]

    with _stage_scope(stage, timer):
        synced = sync_under_limits(script, A_WINDOW_HOLDING_THE_SESSION_RESET, clock=clock)

    assert (synced.status, synced.slept_seconds) == ("merged", [SECONDS_UNTIL_SESSION_RESUME])
    assert timer.remaining() == 600.0 and not timer.breached()


def test_an_account_limit_beyond_the_wait_window_is_dispatched_once_never_waited_for_and_reported_with_its_reset(
    sync_under_limits: SyncUnderLimits,
) -> None:
    synced = sync_under_limits([(None, _stopped_by(ORG_SPEND_LIMIT)), (_resolve, "resolved")])

    assert (synced.status, synced.tiers, synced.slept_seconds) == ("blocked", [HAIKU], [])
    assert f"resets at {ORG_RESET}" in synced.test_result
    assert f"beyond {LIMIT_WAIT_MAX_SECONDS_ENV}=3600; {NO_OTHER_MODEL_IS_TRIED}." in synced.test_result
    assert synced.test_result in synced.log_text


def test_an_account_limit_that_names_no_reset_is_dispatched_once_never_waited_for_and_reported(
    sync_under_limits: SyncUnderLimits,
) -> None:
    synced = sync_under_limits([(None, _stopped_by("You've hit your weekly limit")), (_resolve, "resolved")])

    assert (synced.status, synced.tiers, synced.slept_seconds) == ("blocked", [HAIKU], [])
    assert synced.test_result.endswith(f"named no reset time; {NO_OTHER_MODEL_IS_TRIED}.")
    assert synced.test_result in synced.log_text


def test_an_account_limit_that_names_an_unreadable_zone_halts_and_says_the_zone_is_unknown(
    sync_under_limits: SyncUnderLimits,
) -> None:
    limit = "You've hit your session limit \u00b7 resets 5:40pm (IST)"

    synced = sync_under_limits([(None, _stopped_by(limit)), (_resolve, "resolved")])

    assert (synced.status, synced.tiers, synced.slept_seconds) == ("blocked", [HAIKU], [])
    assert synced.test_result == (
        f"Account limit: claude-agent / {HAIKU} is stopped by a limit that covers the whole account and named an "
        f"unknown timezone 'IST' (no reset time could be read); {NO_OTHER_MODEL_IS_TRIED}."
    )
    assert synced.test_result in synced.log_text
    assert is_infrastructure_failure({"summary": synced.test_result})


@pytest.mark.parametrize(
    ("limits", "status", "ending"),
    [
        pytest.param(FlowLimits(), "merged", f"continuing on {SONNET}.", id="continues"),
        pytest.param(
            FlowLimits(no_fallback=True), "blocked", "quota step-down is disabled by --no-fallback.", id="halts"
        ),
    ],
)
def test_a_model_limit_that_names_an_unreadable_zone_says_the_zone_is_unknown(
    sync_under_limits: SyncUnderLimits, limits: FlowLimits, status: str, ending: str
) -> None:
    limit = f"{MONTHLY_SPEND_LIMIT} \u00b7 resets 5:40pm (IST)"

    synced = sync_under_limits([(None, _stopped_by(limit)), (_resolve, "resolved")], limits)

    assert synced.status == status
    assert (
        f"Model limit: claude-agent / {HAIKU} is out of quota "
        f"(unknown timezone 'IST' (no reset time could be read)); {ending}"
    ) in synced.log_text
    assert "no reset time was named" not in synced.log_text


@pytest.mark.parametrize(
    "mentioning_verdict",
    [
        {"verdict": "cannot_decide", "reason": "both sides rewrite the session limit message"},
        {"verdict": "tests_failed", "reason": "agent turn exited with code 1 (quota): account-wide"},
        {"verdict": "agent_failed", "reason": "FAILED tests/test_quota_park.py::test_session_limit_parks_the_stage"},
    ],
)
def test_an_ordinary_failure_whose_reason_only_mentions_a_limit_escalates_up_the_ladder_as_before(
    sync_under_limits: SyncUnderLimits, mentioning_verdict: dict[str, str]
) -> None:
    synced = sync_under_limits([(None, mentioning_verdict), (_resolve, "resolved")])

    assert (synced.status, synced.tiers, synced.slept_seconds) == ("merged", [HAIKU, SONNET], [])
    assert "Model limit" not in synced.log_text and "Account limit" not in synced.log_text
