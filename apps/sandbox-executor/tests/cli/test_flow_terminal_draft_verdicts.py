from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.acceptance_contract import NOT_SHOWN_BY_DIFF, UNMET, CriterionVerdict

from tests.cli.test_flow_terminal_record import HeadFakeGh, _gate, _recorded_context


def _draft_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verdicts: list[Any]) -> tuple[int, dict[str, Any]]:
    body = "".join(f"- [ ] {verdict.criterion}\n" for verdict in verdicts)
    gh = HeadFakeGh("abc1234", issue_body=body)
    gh.is_draft = True
    return _gate(monkeypatch, tmp_path, gh, _recorded_context(tmp_path, "abc1234", verdicts))


@pytest.mark.parametrize(
    ("further_verdicts", "expected"),
    [
        ([], (4, "awaiting_independent_check")),
        ([CriterionVerdict("The retry count is logged", UNMET, "no log line")], (1, "not_ready")),
        (
            [CriterionVerdict("The retry count is logged", UNMET, "open for a person: says the log line")],
            (1, "not_ready"),
        ),
    ],
    ids=["only-open-for-a-person", "one-unmet-and-one-open-for-a-person", "unmet-with-a-reason-worded-as-open"],
)
def test_a_draft_fails_on_an_unmet_criterion_and_waits_on_one_that_is_open_for_a_person(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    further_verdicts: list[CriterionVerdict],
    expected: tuple[int, str],
) -> None:
    live = CriterionVerdict("Verify the live staging deployment responds 200", NOT_SHOWN_BY_DIFF, "needs a live run")

    exit_code, state = _draft_gate(tmp_path, monkeypatch, [live, *further_verdicts])

    assert (exit_code, state["status"]) == expected
