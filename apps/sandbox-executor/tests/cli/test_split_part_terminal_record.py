from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.acceptance_contract import acceptance_record
from sandbox_executor.flow.criterion_evidence import AskedIssueState
from sandbox_executor.flow.review.split_acceptance import JUDGED_AT_ROOT_KEY, SPLIT_PART_KEY, evaluated_asked_record

from tests.cli import test_flow_terminal_record as terminal_record
from tests.cli.acceptance_record_support import judged, with_review_record
from tests.cli.test_flow_terminal_card_move import _make_context
from tests.cli.test_flow_terminal_record import FEATURE, HeadFakeGh, _gate

repository = terminal_record.repository

PART = "update-the-feature"
OPEN_CARD = f"- [ ] {FEATURE}\n"


def _asked_on_the_card(split_part: str = "") -> AskedIssueState:
    box = {"source": "body", "comment_id": None, "line_index": 0, "checked": False, "text": FEATURE}
    return AskedIssueState(boxes=(box,), earlier_met={}, intent_criteria=(), split_part=split_part)


def _record_of_the_part_that_owns_every_criterion(head_sha: str) -> dict[str, Any]:
    met = acceptance_record(head_sha, [FEATURE], judged([FEATURE]))
    return evaluated_asked_record(met, _asked_on_the_card(PART), head_sha, [])


def test_the_record_of_a_part_that_owns_every_criterion_answers_no_terminal_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repository: tuple[Path, dict[str, str]]
) -> None:
    repo, commits = repository
    gh = HeadFakeGh(commits["base"], issue_body=OPEN_CARD)
    record = _record_of_the_part_that_owns_every_criterion(commits["base"])

    exit_code, state = _gate(monkeypatch, repo, gh, with_review_record(_make_context(tmp_path), record))

    assert (record[SPLIT_PART_KEY], record[JUDGED_AT_ROOT_KEY]) == (PART, [])
    assert exit_code == 1 and state["status"] == "not_ready" and "card_move" not in state
    assert f"the one of split part '{PART}', which answers no terminal gate" in state["cause"]
    assert state["acceptance_verification"]["unverified_boxes"] == [FEATURE]
    assert gh.mutations == [] and gh.issue_body == OPEN_CARD and gh.issue_comments == []


def test_the_record_reused_for_a_retargeted_pull_request_holds_no_mark_of_a_part_and_the_gate_accepts_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repository: tuple[Path, dict[str, str]]
) -> None:
    repo, commits = repository
    gh = HeadFakeGh(commits["base"], issue_body=OPEN_CARD)
    of_the_part = _record_of_the_part_that_owns_every_criterion(commits["base"])

    reused = evaluated_asked_record(of_the_part, _asked_on_the_card(), commits["base"], [])
    exit_code, state = _gate(monkeypatch, repo, gh, with_review_record(_make_context(tmp_path), reused))

    assert not {SPLIT_PART_KEY, JUDGED_AT_ROOT_KEY} & set(reused)
    assert exit_code == 0 and state["acceptance_verification"]["all_met"] is True
    assert f"- [x] {FEATURE}" in gh.issue_body
