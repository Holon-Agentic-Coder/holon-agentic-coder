from __future__ import annotations

import json
import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest
from sandbox_executor.cli.commands.watch_slots_card_mover import PROJECT_NUMBER, GhProjectCardMover
from sandbox_executor.orchestration import GitHubRequestBudget, LaunchLedger
from sandbox_executor.orchestration.card_moves import CAUSE_MOVE_FAILED, EVENT_PARK, CardMoveError, column_for_event
from sandbox_executor.orchestration.slot_card_moves import SlotCardMoves

PARK_COLUMN = column_for_event(EVENT_PARK)
REPO_VIEW = "repo view"
BOARD_READ = "board read"
MUTATION = "mutation"


def board(
    items: Sequence[tuple[str, int]] = (("ITEM_1", PROJECT_NUMBER),),
    status_options: Sequence[tuple[str, str]] = (("OPT_PROGRESS", "In progress"), ("OPT_READY", PARK_COLUMN)),
    field_present: bool = True,
) -> dict[str, object]:
    field = (
        {"id": "FIELD_STATUS", "options": [{"id": option_id, "name": name} for option_id, name in status_options]}
        if field_present
        else None
    )
    return {
        "data": {
            "repository": {
                "issue": {
                    "projectItems": {"nodes": [{"id": item_id, "project": {"number": n}} for item_id, n in items]}
                },
                "owner": {"projectV2": {"id": "PROJECT_2", "field": field}},
            }
        }
    }


class FakeGh:
    def __init__(
        self, board_payload: dict[str, object] | None = None, overrides: dict[str, tuple[int, str]] | None = None
    ) -> None:
        self.calls: list[list[str]] = []
        self.answers = {
            REPO_VIEW: (0, json.dumps({"owner": {"login": "acme"}, "name": "holon"})),
            BOARD_READ: (0, json.dumps(board() if board_payload is None else board_payload)),
            MUTATION: (0, json.dumps({"data": {"updateProjectV2ItemFieldValue": {"projectV2Item": {"id": "ITEM_1"}}}})),
        }
        self.answers.update(overrides or {})

    def __call__(self, args: Sequence[str]) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(args))
        returncode, stdout = self.answers[kind_of(args)]
        return subprocess.CompletedProcess(list(args), returncode, stdout, "" if returncode == 0 else "gh: boom\n")

    def mutations(self) -> list[list[str]]:
        return [call for call in self.calls if kind_of(call) == MUTATION]


def kind_of(args: Sequence[str]) -> str:
    if list(args[:2]) == ["repo", "view"]:
        return REPO_VIEW
    assert list(args[:2]) == ["api", "graphql"]
    return MUTATION if "updateProjectV2ItemFieldValue" in args[3] else BOARD_READ


def card_moves(gh: FakeGh, tmp_path: Path) -> SlotCardMoves:
    budget = GitHubRequestBudget(read_json=lambda key: None, remaining_calls=lambda: 10_000)
    return SlotCardMoves(
        mover=GhProjectCardMover(gh), budget=budget, ledger=LaunchLedger(tmp_path / "launch-ledger.jsonl")
    )


def test_a_move_reads_the_repository_and_board_then_sets_the_named_option_once() -> None:
    gh = FakeGh()
    GhProjectCardMover(gh).move("17", PARK_COLUMN)
    assert [kind_of(call) for call in gh.calls] == [REPO_VIEW, BOARD_READ, MUTATION]
    assert {tuple(call[:2]) for call in gh.calls} <= {("repo", "view"), ("api", "graphql")}
    read = gh.calls[1]
    assert {"owner=acme", "name=holon", "number=17", f"project={PROJECT_NUMBER}", "status=Status"} <= set(read)
    mutation = gh.calls[2]
    assert {"project=PROJECT_2", "item=ITEM_1", "field=FIELD_STATUS", "option=OPT_READY"} <= set(mutation)
    assert not any(token in {"-X", "--method"} for call in gh.calls for token in call)


def test_numbers_go_through_typed_fields_and_names_stay_strings() -> None:
    gh = FakeGh()
    GhProjectCardMover(gh).move("17", PARK_COLUMN)
    read = gh.calls[1]
    assert read[read.index("number=17") - 1] == "-F"
    assert read[read.index(f"project={PROJECT_NUMBER}") - 1] == "-F"
    assert read[read.index("name=holon") - 1] == "-f"


@pytest.mark.parametrize(
    ("gh", "card_id", "column"),
    [
        pytest.param(FakeGh(), "17", "Shipped", id="unknown-column"),
        pytest.param(FakeGh(board(items=[("ITEM_9", 7)])), "17", PARK_COLUMN, id="card-only-on-another-project"),
        pytest.param(FakeGh(board(items=[])), "17", PARK_COLUMN, id="card-missing-from-project"),
        pytest.param(FakeGh(board(field_present=False)), "17", PARK_COLUMN, id="missing-status-field"),
        pytest.param(FakeGh({"data": {"repository": {"owner": {}}}}), "17", PARK_COLUMN, id="owner-not-organization"),
        pytest.param(FakeGh(overrides={REPO_VIEW: (1, "")}), "17", PARK_COLUMN, id="failing-repo-view"),
        pytest.param(FakeGh(overrides={BOARD_READ: (1, "")}), "17", PARK_COLUMN, id="failing-board-read"),
        pytest.param(FakeGh(overrides={REPO_VIEW: (0, "not json")}), "17", PARK_COLUMN, id="invalid-json-repo"),
        pytest.param(FakeGh(overrides={BOARD_READ: (0, "{")}), "17", PARK_COLUMN, id="invalid-json-board"),
        pytest.param(
            FakeGh(overrides={BOARD_READ: (0, json.dumps({"errors": [{"message": "nope"}]}))}),
            "17",
            PARK_COLUMN,
            id="graphql-errors",
        ),
        pytest.param(FakeGh(overrides={REPO_VIEW: (0, json.dumps([]))}), "17", PARK_COLUMN, id="repo-without-owner"),
    ],
)
def test_an_unresolved_move_raises_without_a_mutation(gh: FakeGh, card_id: str, column: str) -> None:
    with pytest.raises(CardMoveError):
        GhProjectCardMover(gh).move(card_id, column)
    assert gh.mutations() == []


@pytest.mark.parametrize("card_id", ["pr-5", "", "\u0661\u0667", "-17"])
def test_a_card_id_that_is_not_an_issue_number_makes_no_gh_call(card_id: str) -> None:
    gh = FakeGh()
    with pytest.raises(CardMoveError, match="not an issue number"):
        GhProjectCardMover(gh).move(card_id, PARK_COLUMN)
    assert gh.calls == []


def test_a_failing_mutation_raises() -> None:
    gh = FakeGh(overrides={MUTATION: (1, "")})
    with pytest.raises(CardMoveError, match="gh: boom"):
        GhProjectCardMover(gh).move("17", PARK_COLUMN)
    assert len(gh.mutations()) == 1


def test_a_park_through_slot_card_moves_moves_the_card_and_records_it(tmp_path: Path) -> None:
    gh = FakeGh()
    moves = card_moves(gh, tmp_path)
    result = moves.record(EVENT_PARK, "17", "slot-a", 5.0)
    assert result is not None
    assert result.moved is True
    rows = moves.ledger.card_move_rows()
    assert [(row["card_id"], row["column"], row["moved"]) for row in rows] == [("17", PARK_COLUMN, True)]
    assert len(gh.mutations()) == 1


def test_a_failing_gh_records_the_park_as_not_moved(tmp_path: Path) -> None:
    gh = FakeGh(overrides={REPO_VIEW: (1, "")})
    moves = card_moves(gh, tmp_path)
    result = moves.record(EVENT_PARK, "17", "slot-a", 5.0)
    assert result is not None
    assert result.moved is False
    rows = moves.ledger.card_move_rows()
    assert [(row["moved"], row["cause"]) for row in rows] == [(False, CAUSE_MOVE_FAILED)]
    assert gh.mutations() == []
