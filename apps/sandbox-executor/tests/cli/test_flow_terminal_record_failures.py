from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.acceptance_contract import normalised_criterion
from sandbox_executor.cli.commands import _flow_terminal as terminal_mod
from sandbox_executor.cli.commands import _flow_terminal_acceptance as acceptance_mod
from sandbox_executor.cli.commands import _flow_terminal_record as record_mod
from sandbox_executor.cli.commands._flow_terminal import apply_terminal_gate

from tests.cli.acceptance_record_support import judged, recording_judge
from tests.cli.test_flow_terminal_card_move import (
    EARLIER_ALL_MET_ISSUE_BODY,
    EARLIER_READY_COMMENT,
    CardMoveFakeGh,
    _gate_once,
    _make_context,
    _wire_gate,
)

pytestmark = pytest.mark.usefixtures("asked_criteria_recorded_met")


@pytest.mark.parametrize(
    "unread_attestations",
    [frozenset(), frozenset({normalised_criterion("Add `src/missing.py`")})],
    ids=["judged", "unverified"],
)
@pytest.mark.parametrize(
    ("failing_command", "failure"),
    [
        (("api", "-X", "PATCH"), "a comment tick failed"),
        (("issue", "comment"), "the resolution comment failed"),
    ],
    ids=["comment-tick", "resolution-comment"],
)
def test_a_failed_comment_write_fails_a_draft_and_is_named(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failing_command: tuple[str, ...],
    failure: str,
    unread_attestations: frozenset[str],
) -> None:
    monkeypatch.setattr(acceptance_mod, "issue_attestations", lambda *_args: (frozenset(), unread_attestations))
    gh = CardMoveFakeGh(issue_body="- [x] Add `src/missing.py`\n")
    gh.issue_comments = [{"id": 555, "body": "- [ ] Update `src/feature.py`\n"}]
    gh.is_draft = True
    gh.failing_commands = (failing_command,)

    exit_code, state = _gate_once(tmp_path, monkeypatch, gh)

    assert (exit_code, state["status"]) == (1, "not_ready")
    assert failure in str(state.get("stale_tick_error", state["cause"]))


@pytest.mark.parametrize(
    ("recorded_verdicts", "unread_attestations"),
    [
        (record_mod.recorded_verdicts, frozenset()),
        (recording_judge(judged), frozenset({normalised_criterion("Add `src/missing.py`")})),
        (recording_judge(judged), frozenset()),
    ],
    ids=["no-record", "attestation-unread", "judged"],
)
def test_a_failed_section_write_is_not_dropped_by_any_way_of_recording(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recorded_verdicts: Any, unread_attestations: frozenset[str]
) -> None:
    monkeypatch.setattr(acceptance_mod, "recorded_verdicts", recorded_verdicts)
    monkeypatch.setattr(acceptance_mod, "issue_attestations", lambda *_args: (frozenset(), unread_attestations))
    gh = CardMoveFakeGh(issue_body=EARLIER_ALL_MET_ISSUE_BODY.format(second="Add `src/missing.py`"))
    gh.is_draft = True
    gh.failing_commands = (("issue", "edit"),)

    exit_code, state = _gate_once(tmp_path, monkeypatch, gh)

    assert (exit_code, state["status"]) == (1, "not_ready")
    assert "the issue body edit failed" in str(state.get("stale_tick_error", state["cause"]))


def test_a_failed_pull_request_url_read_is_named_on_the_unverified_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    unread = frozenset({normalised_criterion("Add `src/missing.py`")})
    monkeypatch.setattr(acceptance_mod, "issue_attestations", lambda *_args: (frozenset(), unread))
    gh = CardMoveFakeGh(issue_body=EARLIER_ALL_MET_ISSUE_BODY.format(second="Add `src/missing.py`"))
    gh.is_draft = True
    gh.failing_commands = (("pr", "view", "42", "--json", "url"),)

    exit_code, state = _gate_once(tmp_path, monkeypatch, gh)

    assert (exit_code, state["status"]) == (1, "not_ready")
    assert "the pull request URL read failed" in str(state.get("stale_tick_error", state["cause"]))


def test_a_crash_in_the_acceptance_step_leaves_a_not_ready_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = CardMoveFakeGh()
    gh.is_draft = True
    _wire_gate(monkeypatch, gh)

    def crash(*_args: Any) -> dict[str, Any]:
        raise RuntimeError("crashed")

    monkeypatch.setattr(terminal_mod, "verify_and_sync_acceptance", crash)
    result: dict[str, Any] = {}

    with pytest.raises(RuntimeError):
        apply_terminal_gate(_make_context(tmp_path), 0, result)

    assert json.loads(Path(result["state_file"]).read_text(encoding="utf-8"))["status"] == "not_ready"


def test_an_unparsed_card_names_a_ready_comment_it_could_not_withdraw(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = CardMoveFakeGh(issue_body="Notes only\n")
    gh.pr_comments = [dict(EARLIER_READY_COMMENT)]
    gh.is_draft = True
    gh.failing_commands = (("api", "-X", "PATCH"),)

    exit_code, state = _gate_once(tmp_path, monkeypatch, gh)

    assert (exit_code, state["status"]) == (4, "awaiting_independent_check")
    assert state["ready_withdrawal_error"]
