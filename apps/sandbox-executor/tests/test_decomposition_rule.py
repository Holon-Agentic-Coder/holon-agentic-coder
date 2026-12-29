import ast
import inspect
from typing import Any

import pytest
from sandbox_executor import decomposition_rule
from sandbox_executor.criterion_owners import DELIVERS_KEY, resolve_sub_intent_delivers
from sandbox_executor.decomposition_rule import (
    DECISION_DECOMPOSED,
    DECISION_EXECUTE,
    DECISION_OVER_BUDGET,
    DecompositionDecision,
    InvalidPlanDecisionError,
    parse_sub_intent_list,
    should_decompose,
)
from sandbox_executor.entrypoint import executor

_LISTED_PLAN = "# Plan\n\n## Sub-intent list\n\n- Add the parser\n  with its tests\n- Wire the parser into Stage 3\n"


@pytest.mark.parametrize(
    ("plan_row", "plan_content", "expected"),
    [
        ({"entropy": 4.0, "entropy_budget": 10.0}, "# Plan\n", DECISION_EXECUTE),
        ({"entropy": 12.5, "entropy_budget": 10.0}, "# Plan\n", DECISION_OVER_BUDGET),
        ({"entropy": 12.5, "entropy_budget": 10.0}, _LISTED_PLAN, DECISION_DECOMPOSED),
        ({"entropy": 2.0}, _LISTED_PLAN, DECISION_DECOMPOSED),
        ({}, "# Plan\n", DECISION_EXECUTE),
    ],
)
def test_plan_fields_round_trip_every_decision(plan_row, plan_content, expected):
    decision = should_decompose(plan_row, plan_content, None)
    assert decision.decision == expected
    fields = decision.to_plan_fields()
    assert fields["decomposition_decision"] == expected
    assert ("sub_intents" in fields) == (expected == DECISION_DECOMPOSED)
    assert DecompositionDecision.from_plan_row(fields) == decision
    assert DecompositionDecision.from_plan_row({"plan_id": "P-1", **plan_row, **fields}) == decision


def test_to_plan_fields_copies_only_the_recorded_sub_intent_keys():
    decision = should_decompose({"entropy": 1.0}, _LISTED_PLAN, None)
    fields = decision.to_plan_fields()
    assert fields["sub_intents"] == decision.sub_intents
    assert fields["sub_intents"][0] is not decision.sub_intents[0]
    assert all(set(item) == {"slug", "description", "goal"} for item in fields["sub_intents"])
    assert fields["sub_intents"][0]["description"] == "Add the parser\nwith its tests"


def test_from_plan_row_returns_none_for_an_older_planner_row():
    assert DecompositionDecision.from_plan_row({"plan_id": "P-1", "entropy": 30.0}) is None


@pytest.mark.parametrize(
    "row",
    [
        {"decomposition_decision": "split"},
        {"decomposition_decision": None},
        {"decomposition_decision": ["execute"]},
        {"decomposition_decision": DECISION_DECOMPOSED},
        {"decomposition_decision": DECISION_DECOMPOSED, "sub_intents": []},
        {"decomposition_decision": DECISION_DECOMPOSED, "sub_intents": "add the parser"},
        {"decomposition_decision": DECISION_DECOMPOSED, "sub_intents": ["add the parser"]},
        {"decomposition_decision": DECISION_DECOMPOSED, "sub_intents": [{"slug": "a", "description": "A"}]},
        {"decomposition_decision": DECISION_DECOMPOSED, "sub_intents": [{"slug": "a", "description": "A", "goal": 1}]},
        {"decomposition_decision": DECISION_EXECUTE, "sub_intents": [{"slug": "a", "description": "A", "goal": "A"}]},
        {"decomposition_decision": DECISION_OVER_BUDGET, "sub_intents": []},
    ],
)
def test_from_plan_row_rejects_a_corrupt_record(row):
    with pytest.raises(InvalidPlanDecisionError):
        DecompositionDecision.from_plan_row(row)


def test_invalid_plan_decision_error_is_a_value_error():
    assert issubclass(InvalidPlanDecisionError, ValueError)


def test_rule_module_imports_nothing_from_the_entrypoints():
    tree = ast.parse(inspect.getsource(decomposition_rule))
    modules = [node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)]
    modules += [alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names]
    assert not [name for name in modules if name.startswith("sandbox_executor.entrypoint")]


def test_executor_re_exports_the_rule():
    assert executor.should_decompose is decomposition_rule.should_decompose
    assert executor.parse_sub_intent_list is decomposition_rule.parse_sub_intent_list
    assert executor.is_placeholder_item is decomposition_rule.is_placeholder_item
    assert executor.DecompositionDecision is decomposition_rule.DecompositionDecision
    assert (executor.DECISION_EXECUTE, executor.DECISION_DECOMPOSED, executor.DECISION_OVER_BUDGET) == (
        DECISION_EXECUTE,
        DECISION_DECOMPOSED,
        DECISION_OVER_BUDGET,
    )


def test_parse_sub_intent_list_keeps_a_duplicate_suffix_within_the_slug_limit():
    text = "Add the parser for every ledger row"
    first, second = executor.parse_sub_intent_list(f"# Plan\n\n## Sub-intent list\n\n- {text}\n- {text}\n")

    assert (first["slug"], second["slug"]) == ("add-the-parser-for-every-ledger", "add-the-parser-for-every-2")
    assert max(len(first["slug"]), len(second["slug"])) <= 32


_UNWRAPPED_DETAIL = (
    "    * Touches the stage module only, and no other module of the engine is changed by this part of the split "
    "work, which keeps the review of this part small"
)
_OWNED_LIST_AS_WRITTEN = f"""# Plan

## Sub-intent list

* Add the parser that reads every ledger row and reports the rows whose decision field is missing, together with the
  tests that prove a damaged row is named
    * **Delivers:** 1, 3
* Wire the parser into the stage that runs after the plan is written, so a plan with a damaged row stops before any
  execution agent starts and the operator is told which row to repair
{_UNWRAPPED_DETAIL}
    * Delivers: 2
"""
# why: the repository formatter needs a network install, so its output for the list above is kept here as written by it
_OWNED_LIST_AS_FORMATTED = """# Plan

## Sub-intent list

- Add the parser that reads every ledger row and reports the rows whose decision field is missing, together with the
  tests that prove a damaged row is named
  - **Delivers:** 1, 3
- Wire the parser into the stage that runs after the plan is written, so a plan with a damaged row stops before any
  execution agent starts and the operator is told which row to repair
  - Touches the stage module only, and no other module of the engine is changed by this part of the split work, which
    keeps the review of this part small
  - Delivers: 2
"""
_SLUGS_AND_GOALS = [
    (
        "add-the-parser-that-reads-every",
        "Add the parser that reads every ledger row and reports the rows whose decision field is missing, "
        "together with the",
    ),
    (
        "wire-the-parser-into-the-stage",
        "Wire the parser into the stage that runs after the plan is written, so a plan with a damaged row stops "
        "before any",
    ),
]
_CRITERIA = ("A damaged row is named.", "A damaged row stops the plan.", "A test covers the damaged row.")


def _slugs_and_goals(plan_content: str) -> list[tuple[str, str]]:
    return [(item["slug"], item["goal"]) for item in parse_sub_intent_list(plan_content)]


@pytest.mark.parametrize(
    "plan_content", [_OWNED_LIST_AS_WRITTEN, _OWNED_LIST_AS_FORMATTED], ids=["as-written", "as-formatted"]
)
def test_a_nested_delivers_bullet_is_a_detail_of_its_item_and_changes_neither_slug_nor_goal(plan_content):
    without_the_bullets = "\n".join(line for line in plan_content.split("\n") if "Delivers:" not in line)

    items = parse_sub_intent_list(plan_content)

    assert _slugs_and_goals(plan_content) == _SLUGS_AND_GOALS == _slugs_and_goals(without_the_bullets)
    assert [[line[2:] for line in item["description"].split("\n") if "Delivers:" in line] for item in items] == [
        ["**Delivers:** 1, 3"],
        ["Delivers: 2"],
    ]


def test_the_owners_read_from_a_list_are_the_same_before_and_after_formatting():
    written, written_warnings = resolve_sub_intent_delivers(parse_sub_intent_list(_OWNED_LIST_AS_WRITTEN), _CRITERIA)
    formatted, warnings = resolve_sub_intent_delivers(parse_sub_intent_list(_OWNED_LIST_AS_FORMATTED), _CRITERIA)

    assert [item[DELIVERS_KEY] for item in formatted] == [[_CRITERIA[0], _CRITERIA[2]], [_CRITERIA[1]]]
    assert [item[DELIVERS_KEY] for item in written] == [item[DELIVERS_KEY] for item in formatted]
    assert (written_warnings, warnings) == ([], [])


def _decomposed_row(*owner_lists: Any) -> dict[str, Any]:
    parts = [{"slug": f"part-{position}", "description": "Add it", "goal": "Add it"} for position in range(3)]
    owned = [{**part, DELIVERS_KEY: owners} for part, owners in zip(parts, owner_lists, strict=False)]
    return {"decomposition_decision": DECISION_DECOMPOSED, "sub_intents": [*owned, *parts[len(owned) :]]}


def test_plan_fields_round_trip_the_owners_of_each_part():
    row = _decomposed_row([_CRITERIA[0], _CRITERIA[2]], [])

    decision = DecompositionDecision.from_plan_row(row)
    fields = decision.to_plan_fields()

    assert fields["sub_intents"] == row["sub_intents"] == decision.sub_intents
    assert [set(item) - {"slug", "description", "goal"} for item in fields["sub_intents"]] == [
        {DELIVERS_KEY},
        {DELIVERS_KEY},
        set(),
    ]
    assert fields["sub_intents"][0][DELIVERS_KEY] is not decision.sub_intents[0][DELIVERS_KEY]
    assert decision.sub_intents[0][DELIVERS_KEY] is not row["sub_intents"][0][DELIVERS_KEY]
    assert DecompositionDecision.from_plan_row(fields) == decision


@pytest.mark.parametrize(
    "damaged",
    ["A damaged row is named.", None, 3, {"1": "A damaged row is named."}, ["A damaged row is named.", 2]],
    ids=["text", "null", "number", "mapping", "number-in-the-list"],
)
def test_a_damaged_owner_list_is_kept_as_written_and_does_not_reject_the_row(damaged):
    decision = DecompositionDecision.from_plan_row(_decomposed_row([_CRITERIA[1]], damaged))

    assert [item.get(DELIVERS_KEY, "absent") for item in decision.sub_intents] == [[_CRITERIA[1]], damaged, "absent"]
    assert decision.to_plan_fields()["sub_intents"][1][DELIVERS_KEY] == damaged


def test_the_rule_read_again_from_the_plan_file_names_no_owner():
    decision = should_decompose({"entropy": 1.0}, _OWNED_LIST_AS_FORMATTED, {"acceptance_criteria": list(_CRITERIA)})

    assert decision.decision == DECISION_DECOMPOSED
    assert all(set(item) == {"slug", "description", "goal"} for item in decision.sub_intents)
    assert all(set(item) == {"slug", "description", "goal"} for item in decision.to_plan_fields()["sub_intents"])
