from __future__ import annotations

import logging
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sandbox_executor.flow.github import ci_reverify
from sandbox_executor.flow.github.ci_head_reruns import gh_run_rerunner
from sandbox_executor.flow.github.ci_timing_rerun import _dispatch_rerun
from sandbox_executor.flow.review import verdict as verdict_module
from sandbox_executor.flow.review.ci_noise_rerun import _dispatch
from sandbox_executor.knowledge.records import _expired_unknown_action_id, _parse_created_at

SENTINEL = "SENTINEL-CREDENTIAL-SHOULD-NEVER-BE-LOGGED"


class _RaisingGithub:
    def rerun_run(self, run_id: str) -> bool:
        raise RuntimeError(f"rerun exploded with {SENTINEL}")

    def rerun_failed(self, run_id: str, timeout: float = 0.0) -> bool:
        raise RuntimeError(f"rerun exploded with {SENTINEL}")


@pytest.mark.parametrize(
    ("logger_name", "exercise"),
    [
        (
            "sandbox_executor.flow.github.ci_head_reruns",
            lambda caplog: gh_run_rerunner(".", github=_RaisingGithub())("777"),
        ),
        ("sandbox_executor.flow.github.ci_timing_rerun", lambda caplog: _dispatch_rerun(_RaisingGithub(), "888")),
        (
            "sandbox_executor.flow.review.ci_noise_rerun",
            lambda caplog: _dispatch(SimpleNamespace(rerun_failed=None, github=_RaisingGithub()), "999", True),
        ),
    ],
)
def test_rerun_and_lookup_handlers_log_class_not_text(
    logger_name: str, exercise, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger=logger_name)
    result = exercise(caplog)
    records = [record for record in caplog.records if record.name == logger_name]
    assert records, "handler logged nothing through its module logger"
    assert result is False or result is None
    assert any("RuntimeError" in record.getMessage() for record in records)
    assert SENTINEL not in caplog.text


def test_published_head_lookup_keeps_none_and_logs_class(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def _raising_git(args: list[str], **kwargs) -> object:
        raise RuntimeError(f"git exploded with {SENTINEL}")

    monkeypatch.setattr(ci_reverify, "run_git", _raising_git)
    caplog.set_level(logging.WARNING, logger="sandbox_executor.flow.github.ci_reverify")
    assert ci_reverify.published_head_of("repo-under-test") is None
    messages = [record.getMessage() for record in caplog.records]
    assert any("RuntimeError" in message and "repo-under-test" in message for message in messages)
    assert SENTINEL not in caplog.text


def test_unreadable_role_table_still_counts_as_objection(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def _raising_parse(result: object) -> object:
        raise ValueError(f"detail exploded with {SENTINEL}")

    monkeypatch.setattr(verdict_module, "parse_reviewer_detail", _raising_parse)
    caplog.set_level(logging.WARNING, logger="sandbox_executor.flow.review.verdict")
    objections = verdict_module.role_objections([SimpleNamespace(index=3)])
    assert objections == ["reviewer 3 role table unreadable"]
    messages = [record.getMessage() for record in caplog.records]
    assert any("ValueError" in message for message in messages)
    assert SENTINEL not in caplog.text


def test_invalid_created_at_falls_back_to_none_and_logs_class(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="sandbox_executor.knowledge.records")
    assert _parse_created_at("not-a-timestamp") is None
    messages = [record.getMessage() for record in caplog.records]
    assert any("ValueError" in message and "not-a-timestamp" in message for message in messages)
    assert "Invalid isoformat string" not in caplog.text


def test_expired_unknown_action_with_invalid_created_at_stays_alive(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="sandbox_executor.knowledge.records")
    record = {"action_id": "A-1", "verdict": "unknown", "created_at": "not-a-timestamp"}
    assert _expired_unknown_action_id(record, datetime.now(UTC)) is None
    messages = [record.getMessage() for record in caplog.records]
    assert any("ValueError" in message for message in messages)
    assert "Invalid isoformat string" not in caplog.text
