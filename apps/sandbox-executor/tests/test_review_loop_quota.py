from __future__ import annotations

import argparse
import json
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
from sandbox_executor.entrypoint import review_loop as review_loop_ep
from sandbox_executor.entrypoint import review_loop_resolver
from sandbox_executor.entrypoint.review_loop import _run_resolver_mode
from sandbox_executor.entrypoint.review_loop_resolver import ResolverTurnError, _run_resolver_agent
from sandbox_executor.quota_park import PARKED_QUOTA, REVIEW_STAGE, QuotaStop, read_quota_stop
from sandbox_executor.turns import TurnResult

pytestmark = pytest.mark.usefixtures("isolated_cooldown_and_discovery")

SESSION_LIMIT = "You've hit your session limit"
MODEL_LIMIT = "You've reached your Fable 5 limit"
UNRELATED_ERROR = "fatal: unexpected crash"


class _FakeRunner:
    def build_command(self, prompt: str, model: str) -> list[str]:
        return ["fake-runner", "--model", model, prompt]


def _run_agent_with_turn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    turn: TurnResult,
) -> list[dict[str, object]]:
    dispositions_path = tmp_path / "iter-1" / "dispositions.json"
    monkeypatch.setattr(review_loop_resolver, "get_runner", lambda *_a, **_kw: _FakeRunner())
    monkeypatch.setattr(review_loop_resolver, "run_turn", lambda *_a, **_kw: turn)
    return _run_resolver_agent(str(tmp_path), "antigravity-agent", "gemini-4-neon", "prompt", str(dispositions_path))


def test_resolver_agent_classifies_antigravity_account_wide_quota_with_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    turn = TurnResult(
        returncode=1,
        stderr="RESOURCE_EXHAUSTED (code 429): Individual quota reached. Resets in 2h 15m",
    )

    with pytest.raises(ResolverTurnError) as caught:
        _run_agent_with_turn(tmp_path, monkeypatch, turn)

    err = caught.value
    assert err.quota_stop is not None
    assert err.quota_stop.account_wide is True
    assert err.quota_stop.reset_at is not None
    assert err.quota_cause is not None
    assert "account-wide" in err.quota_cause
    assert read_quota_stop(str(err)) == err.quota_stop


def test_resolver_agent_classifies_model_scoped_rate_limit_with_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    turn = TurnResult(
        returncode=1,
        stderr="API Error: 429 rate limit reached for this model. Resets in 30m",
    )

    with pytest.raises(ResolverTurnError) as caught:
        _run_agent_with_turn(tmp_path, monkeypatch, turn)

    err = caught.value
    assert err.quota_stop is not None
    assert err.quota_stop.account_wide is False
    assert err.quota_stop.reset_at is not None
    assert err.quota_cause is not None
    assert read_quota_stop(str(err)) == err.quota_stop


def test_resolver_agent_takes_a_session_limit_in_the_error_text_for_an_account_limit_and_not_one_in_the_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stopped_turn = TurnResult(returncode=1, stderr=SESSION_LIMIT)

    with pytest.raises(ResolverTurnError) as stopped:
        _run_agent_with_turn(tmp_path, monkeypatch, stopped_turn)

    assert stopped.value.quota_stop == QuotaStop(account_wide=True)
    assert stopped.value.quota_cause == "quota: account-wide"
    assert "usage limit reached" in str(stopped.value)
    assert read_quota_stop(str(stopped.value)) == QuotaStop(account_wide=True)

    mentioning_turn = TurnResult(returncode=1, stdout=SESSION_LIMIT)

    with pytest.raises(ResolverTurnError) as mentioned:
        _run_agent_with_turn(tmp_path, monkeypatch, mentioning_turn)

    assert mentioned.value.quota_stop is None
    assert mentioned.value.quota_cause is None
    assert read_quota_stop(str(mentioned.value)) is None


@pytest.mark.parametrize("quoted", [SESSION_LIMIT, MODEL_LIMIT, "Claude usage limit reached", "429 rate limit reached"])
@pytest.mark.parametrize(
    "turn_of",
    [
        lambda quoted: TurnResult(returncode=1, stdout=f"{quoted}\nthe fix is half done", stderr=UNRELATED_ERROR),
        lambda quoted: TurnResult(returncode=1, stderr=f"E   {quoted}\n{UNRELATED_ERROR}"),
        lambda quoted: TurnResult(returncode=1, stdout=f"The finding says: {quoted}", stderr=UNRELATED_ERROR),
    ],
    ids=["earlier-reply-line", "earlier-error-line", "final-reply-line"],
)
def test_resolver_agent_that_quotes_a_limit_is_an_ordinary_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, turn_of: Callable[[str], TurnResult], quoted: str
) -> None:
    with pytest.raises(ResolverTurnError, match="exited with code 1 after") as caught:
        _run_agent_with_turn(tmp_path, monkeypatch, turn_of(quoted))

    err = caught.value
    assert err.quota_stop is None
    assert err.quota_cause is None
    assert read_quota_stop(str(err)) is None
    assert quoted in err.output_tail


def test_resolver_agent_leaves_non_quota_failure_unclassified(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    turn = TurnResult(returncode=2, stderr="fatal: unexpected crash")

    with pytest.raises(ResolverTurnError) as caught:
        _run_agent_with_turn(tmp_path, monkeypatch, turn)

    err = caught.value
    assert err.quota_stop is None
    assert err.quota_cause is None
    assert read_quota_stop(str(err)) is None


def _setup_resolver_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    turns_by_model: dict[str, TurnResult],
    seen_models: list[str],
) -> tuple[argparse.Namespace, Path]:
    findings_file = tmp_path / "findings.json"
    result_file = tmp_path / "result.json"
    findings = [{"id": "FIND-001", "severity": "important", "path": "foo.py", "line": 10, "summary": "bug"}]
    findings_file.write_text(json.dumps(findings), encoding="utf-8")
    args = argparse.Namespace(
        findings_file=str(findings_file),
        result_file=str(result_file),
        iteration=1,
        dry_run=False,
        target="feature",
        json=False,
    )
    dispositions_path = tmp_path / ".holon" / "review" / "iter-1" / "dispositions.json"

    def fake_run_turn(cmd: list[str], cwd: str | None = None, **kwargs: object) -> TurnResult:
        model = cmd[cmd.index("--model") + 1]
        seen_models.append(model)
        turn = turns_by_model[model]
        if turn.returncode == 0:
            dispositions_path.parent.mkdir(parents=True, exist_ok=True)
            dispositions_path.write_text(
                json.dumps([{"id": "FIND-001", "disposition": "applied", "rejection_reason": None}]),
                encoding="utf-8",
            )
        return turn

    monkeypatch.setattr(review_loop_resolver, "get_runner", lambda *_a, **_kw: _FakeRunner())
    monkeypatch.setattr(review_loop_resolver, "run_turn", fake_run_turn)
    monkeypatch.setattr(
        review_loop_ep,
        "_checked",
        lambda *_a, **_kw: subprocess.CompletedProcess([], 0, stdout="1111111111111111111111111111111111111111"),
    )
    monkeypatch.setattr(
        review_loop_ep,
        "_commit_resolution",
        lambda _r, _b, _i, disps, _o, **_kw: (disps, "2222222222222222222222222222222222222222", True, True, None),
    )
    monkeypatch.setattr(
        review_loop_ep,
        "run_cmd",
        lambda *_a, **_kw: subprocess.CompletedProcess([], 0, stdout="feature\n"),
    )
    return args, result_file


def test_resolver_mode_steps_down_to_fallback_tier_and_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen_models: list[str] = []
    args, result_file = _setup_resolver_mode(
        tmp_path,
        monkeypatch,
        {
            "claude-opus-5-5": TurnResult(
                returncode=1,
                stderr="API Error: 429 rate limit reached for this model. Resets in 30m",
            ),
            "claude-sonnet-4-6": TurnResult(returncode=0),
        },
        seen_models,
    )

    with pytest.raises(SystemExit) as exc_info:
        _run_resolver_mode(args, str(tmp_path), "feature", "claude-agent", "claude-opus-5-5")

    assert exc_info.value.code == 0
    assert seen_models == ["claude-opus-5-5", "claude-sonnet-4-6"]
    outcome = json.loads(result_file.read_text(encoding="utf-8"))
    assert outcome["error"] is None
    assert "quota_park" not in outcome
    step_downs = outcome["model_step_downs"]
    assert len(step_downs) == 1
    assert step_downs[0]["exhausted_agent"] == "claude-agent"
    assert step_downs[0]["exhausted_model"] == "claude-opus-5-5"
    assert step_downs[0]["replacement_model"] == "claude-sonnet-4-6"
    assert step_downs[0]["reset_at"] is not None
    assert step_downs[0]["resume_after"] is not None


def test_resolver_mode_halts_with_quota_park_when_all_tiers_are_exhausted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen_models: list[str] = []
    rate_limit = TurnResult(
        returncode=1,
        stderr="API Error: 429 rate limit reached for this model. Resets in 45m",
    )
    args, result_file = _setup_resolver_mode(
        tmp_path,
        monkeypatch,
        {
            "claude-opus-5-5": rate_limit,
            "claude-sonnet-4-6": rate_limit,
            "claude-haiku-4-5": rate_limit,
        },
        seen_models,
    )

    with pytest.raises(SystemExit) as exc_info:
        _run_resolver_mode(args, str(tmp_path), "feature", "claude-agent", "claude-opus-5-5")

    assert exc_info.value.code == 1
    assert seen_models == ["claude-opus-5-5", "claude-sonnet-4-6", "claude-haiku-4-5"]
    outcome = json.loads(result_file.read_text(encoding="utf-8"))
    assert len(outcome["model_step_downs"]) == 2
    park = outcome["quota_park"]
    assert park["status"] == PARKED_QUOTA
    assert park["stage"] == REVIEW_STAGE
    assert park["exhausted_agent"] == "claude-agent"
    assert park["exhausted_model"] == "claude-haiku-4-5"
    assert park["reset_at"] is not None
    assert park["resume_after"] is not None
    assert park["recorded_at"] is not None
    assert read_quota_stop(outcome["error"]) is not None


def test_resolver_mode_halts_without_step_down_on_account_wide_quota(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen_models: list[str] = []
    args, result_file = _setup_resolver_mode(
        tmp_path,
        monkeypatch,
        {
            "gemini-4-neon": TurnResult(
                returncode=1,
                stderr="RESOURCE_EXHAUSTED (code 429): Individual quota reached. Resets in 2h",
            ),
        },
        seen_models,
    )

    with pytest.raises(SystemExit) as exc_info:
        _run_resolver_mode(args, str(tmp_path), "feature", "antigravity-agent", "gemini-4-neon")

    assert exc_info.value.code == 1
    assert seen_models == ["gemini-4-neon"]
    outcome = json.loads(result_file.read_text(encoding="utf-8"))
    assert "model_step_downs" not in outcome
    park = outcome["quota_park"]
    assert park["status"] == PARKED_QUOTA
    assert park["stage"] == REVIEW_STAGE
    assert park["exhausted_agent"] == "antigravity-agent"
    assert park["exhausted_model"] == "gemini-4-neon"
    assert park["reset_at"] is not None
    assert park["resume_after"] is not None
    assert read_quota_stop(outcome["error"]) is not None


def test_resolver_mode_omits_quota_fields_on_generic_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen_models: list[str] = []
    args, result_file = _setup_resolver_mode(
        tmp_path,
        monkeypatch,
        {"claude-opus-5-5": TurnResult(returncode=1, stderr="SyntaxError: invalid syntax")},
        seen_models,
    )

    with pytest.raises(SystemExit) as exc_info:
        _run_resolver_mode(args, str(tmp_path), "feature", "claude-agent", "claude-opus-5-5")

    assert exc_info.value.code == 1
    assert seen_models == ["claude-opus-5-5"]
    outcome = json.loads(result_file.read_text(encoding="utf-8"))
    assert "quota_park" not in outcome
    assert "model_step_downs" not in outcome
    assert read_quota_stop(outcome["error"]) is None


def test_resolver_park_line_names_a_time_zone_that_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    session_limit = TurnResult(returncode=1, stderr=f"{SESSION_LIMIT} - resets 5:40pm (IST)")
    args, result_file = _setup_resolver_mode(tmp_path, monkeypatch, {"claude-opus-5-5": session_limit}, [])

    with pytest.raises(SystemExit):
        _run_resolver_mode(args, str(tmp_path), "feature", "claude-agent", "claude-opus-5-5")

    park_line = next(line for line in capsys.readouterr().err.splitlines() if PARKED_QUOTA in line)
    assert park_line.endswith("is out of quota; unknown timezone 'IST' (no reset time could be read).")
    assert json.loads(result_file.read_text(encoding="utf-8"))["quota_park"]["unknown_zone"] == "IST"


@pytest.mark.parametrize(
    ("limit", "line_start"),
    [
        pytest.param(MODEL_LIMIT, "Quota step-down:", id="model"),
        pytest.param(SESSION_LIMIT, "Account limit:", id="account"),
    ],
)
def test_resolver_step_down_line_names_a_time_zone_that_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], limit: str, line_start: str
) -> None:
    stopped = TurnResult(returncode=1, stderr=f"{limit} - resets 5:40pm (IST)")
    models = ("claude-opus-5-5", "claude-sonnet-4-6", "claude-haiku-4-5")
    args, _result_file = _setup_resolver_mode(tmp_path, monkeypatch, dict.fromkeys(models, stopped), [])

    with pytest.raises(SystemExit):
        _run_resolver_mode(args, str(tmp_path), "feature", "claude-agent", "claude-opus-5-5")

    stderr = capsys.readouterr().err
    step_down_line = next(line for line in stderr.splitlines() if line.startswith(line_start))
    assert "(unknown timezone 'IST' (no reset time could be read))" in step_down_line
    assert "no reset time was named" not in stderr
