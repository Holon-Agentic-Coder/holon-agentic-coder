from __future__ import annotations

import logging
from collections.abc import Iterator
from pathlib import Path

import pytest
from sandbox_executor.cli.commands import _flow_terminal as terminal
from sandbox_executor.cli.logging import PACKAGE_LOGGER_NAME, configure_cli_logging
from sandbox_executor.flow.context import FlowStage, StageResult, StageStatus
from sandbox_executor.flow.limit_wait import BEYOND_WINDOW, LIMIT_WAIT_KEY
from sandbox_executor.flow_completion_notice import ENV_NTFY_SERVER, ENV_NTFY_TOPIC, ENV_NTFY_TOPIC_FILE

from tests.cli.test_flow_terminal_gate import FakeGh, _view_payload
from tests.cli.test_flow_terminal_gate_cli import _STATE_KEYS, _gate_context, _parse, _pipeline_filling, _run, _state


class RecordingSender:
    def __init__(self, sent: bool = True) -> None:
        self.calls: list[tuple[str, int]] = []
        self.sent = sent

    def __call__(self, slug: str, pr_number: int) -> bool:
        self.calls.append((slug, pr_number))
        return self.sent


def _approved_review(pr_number: int) -> StageResult:
    return StageResult(
        stage=FlowStage.REVIEW,
        status=StageStatus.APPROVED,
        payload={"consensus": {"approved": True}, "pr": {"pr_number": pr_number}},
    )


def _record_notices(monkeypatch: pytest.MonkeyPatch, sent: bool = True) -> RecordingSender:
    sender = RecordingSender(sent)
    monkeypatch.setattr(terminal, "send_completion_notice", sender)
    return sender


def _clear_ntfy_topic(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (ENV_NTFY_TOPIC, ENV_NTFY_TOPIC_FILE, ENV_NTFY_SERVER):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def cli_stderr_logging(caplog: pytest.LogCaptureFixture) -> Iterator[None]:
    package_logger = logging.getLogger(PACKAGE_LOGGER_NAME)
    handlers_before = list(package_logger.handlers)
    caplog.set_level(logging.INFO, logger=PACKAGE_LOGGER_NAME)
    configure_cli_logging()
    yield
    for handler in set(package_logger.handlers) - set(handlers_before):
        package_logger.removeHandler(handler)


def _ready_run(monkeypatch: pytest.MonkeyPatch, worktree: Path) -> int:
    gh = FakeGh(view=(0, _view_payload(number=77)))
    return _run(monkeypatch, _parse(), _gate_context(worktree), gh, _pipeline_filling(review=_approved_review(77)))


def test_ready_flow_sends_one_notice_with_slug_and_pr_number(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    sender = _record_notices(monkeypatch)
    assert _ready_run(monkeypatch, tmp_path) == 0
    assert sender.calls == [("gate-cli", 77)]
    assert isinstance(sender.calls[0][1], int)


def test_a_flow_waiting_for_the_independent_check_still_sends_its_calibration_notice(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sender = _record_notices(monkeypatch)
    gh = FakeGh(view=(0, _view_payload(number=77, isDraft=True)))
    assert _run(monkeypatch, _parse(), _gate_context(tmp_path), gh, _pipeline_filling(review=_approved_review(77))) == 4
    assert sender.calls == [("gate-cli", 77)]


def test_not_ready_verdict_sends_none(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    sender = _record_notices(monkeypatch)
    gh = FakeGh(view=(0, _view_payload(mergeable="CONFLICTING", mergeStateStatus="DIRTY")))
    assert _run(monkeypatch, _parse(), _gate_context(tmp_path), gh) == 1
    assert sender.calls == []


def test_halted_pipeline_sends_none(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    sender = _record_notices(monkeypatch)
    context = _gate_context(
        tmp_path,
        StageResult(stage=FlowStage.EXECUTE, status=StageStatus.FAILED, payload={}, error="the executor halted"),
    )
    assert _run(monkeypatch, _parse(), context, FakeGh()) == 1
    assert sender.calls == []


def test_limit_parked_pipeline_sends_none(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    sender = _record_notices(monkeypatch)
    context = _gate_context(
        tmp_path,
        StageResult(
            stage=FlowStage.REVIEW,
            status=StageStatus.FAILED,
            payload={LIMIT_WAIT_KEY: {"status": BEYOND_WINDOW, "resume_after": "2025-01-01T00:00:00+00:00"}},
            error="out of quota",
        ),
    )
    assert _run(monkeypatch, _parse(), context, FakeGh()) == 3
    assert sender.calls == []


def test_notice_failure_leaves_exit_status_zero(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    sender = _record_notices(monkeypatch, sent=False)
    assert _ready_run(monkeypatch, tmp_path) == 0
    assert len(sender.calls) == 1
    state = _state(tmp_path)
    assert set(state) == _STATE_KEYS
    assert state["status"] == "ready"


@pytest.mark.usefixtures("cli_stderr_logging")
def test_missing_topic_leaves_output_and_exit_status_unchanged(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _clear_ntfy_topic(monkeypatch)
    assert _ready_run(monkeypatch, tmp_path / "real-sender") == 0
    with_real_sender = capsys.readouterr()
    _record_notices(monkeypatch, sent=False)
    assert _ready_run(monkeypatch, tmp_path / "no-notice") == 0
    without_notice = capsys.readouterr()
    assert with_real_sender.out.replace("real-sender", "no-notice") == without_notice.out
    assert with_real_sender.err.replace("real-sender", "no-notice") == without_notice.err
