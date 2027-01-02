from __future__ import annotations

import ast
import inspect
from typing import Any

import pytest
from sandbox_executor import criterion_owners
from sandbox_executor.criterion_owners import (
    DELIVERS_KEY,
    criteria_named_by_other_parts,
    description_without_recorded_owners,
    exclusive_owned_criteria,
    intent_acceptance_criteria,
    numbered_criteria_section,
    resolve_sub_intent_delivers,
)
from sandbox_executor.decomposition_rule import parse_sub_intent_list

CRITERIA = (
    "The command prints the report.",
    "The command prints the report as JSON.",
    "A test covers `--json`; it fails without the flag.",
)
PRINTS, AS_JSON, TESTED = CRITERIA


def _item(*detail_lines: str, slug: str = "add-the-parser") -> dict[str, Any]:
    goal = "Add the parser"
    return {"slug": slug, "description": "\n".join([goal, *detail_lines]), "goal": goal}


def _resolved(*detail_lines: str) -> tuple[dict[str, Any], list[str]]:
    (item,), warnings = resolve_sub_intent_delivers([_item(*detail_lines)], CRITERIA)
    return item, warnings


@pytest.mark.parametrize(
    "intent",
    [{}, {"acceptance_criteria": []}, {"acceptance_criteria": "one text"}, {"acceptance_criteria": ["a", 2]}],
    ids=["no-key", "empty-list", "no-list", "not-only-strings"],
)
def test_an_intent_without_a_list_of_criteria_gets_neither_list_nor_request(intent: dict[str, Any]) -> None:
    assert intent_acceptance_criteria(intent) == ()
    assert numbered_criteria_section(intent) == ""


def test_the_criteria_are_numbered_from_one_right_beside_the_request_for_the_split_case() -> None:
    section = numbered_criteria_section({"acceptance_criteria": [PRINTS, "Spans\ntwo lines.", TESTED]})

    numbered, request = section.split("\n\nOnly if this plan splits the work with a sub-intent list: ")
    assert numbered.endswith(f"\n\n1. {PRINTS}\n2. Spans two lines.\n3. {TESTED}")
    assert "one indented nested bullet `Delivers:` with the comma-separated numbers" in request
    assert "this part completes alone" in request
    assert "needs several parts, or that names a file another part changes, is named by no item" in request


@pytest.mark.parametrize(
    "bullet",
    [
        "- Delivers: 1, 3",
        "* delivers: 1,3",
        "+ **Delivers:** 1, 3.",
        "- **Delivers**: 3, 1",
        "- __Delivers:__ 1, 3",
        "- __DELIVERS__: 01, 3",
    ],
)
def test_the_row_stores_the_texts_of_the_numbered_criteria(bullet: str) -> None:
    item, warnings = _resolved(bullet)

    assert sorted(item[DELIVERS_KEY]) == sorted([PRINTS, TESTED]) and warnings == []
    assert (item["slug"], item["goal"]) == ("add-the-parser", "Add the parser")
    shown = item["description"].split("\n")
    assert shown[0] == "Add the parser" and len(shown) == 2
    assert shown[1].startswith("- Delivers: ") and PRINTS in shown[1] and TESTED in shown[1]


def test_a_delivers_line_wrapped_by_the_formatter_is_read_as_one() -> None:
    item, warnings = _resolved("with its tests", "- Delivers: 1,", "2,", "3", "- Touches `parser.py`")

    assert (item[DELIVERS_KEY], warnings) == (list(CRITERIA), [])
    kept = item["description"].split("\n")
    assert (kept[:2], kept[3:]) == (["Add the parser", "with its tests"], ["- Touches `parser.py`"])


def test_two_delivers_lines_of_an_item_are_read_together_and_shown_as_one() -> None:
    item, warnings = _resolved("- Delivers: 3.", "- Why: it owns the flag", "- Delivers: 1")

    assert (item[DELIVERS_KEY], warnings) == ([TESTED, PRINTS], [])
    assert item["description"].split("\n")[2:] == ["- Why: it owns the flag"]
    assert item["description"].count("Delivers:") == 1


@pytest.mark.parametrize(
    "entry",
    ["0", "4", "1-3", "1 and 3", "#1", "1 (needs 2 runs)", "none", "", "1.", "\uff11", "-1", "1.0", "9" * 5000],
    ids=lambda entry: entry[:16] or "blank",
)
def test_an_entry_that_is_no_listed_number_owns_nothing_and_is_named_while_the_valid_one_beside_it_counts(
    entry: str,
) -> None:
    item, warnings = _resolved(f"- Delivers: {entry}, 2")
    alone, warnings_alone = _resolved(f"- Delivers: {entry},")

    assert item[DELIVERS_KEY] == [AS_JSON]
    assert len(warnings) == 1 and repr(entry) in warnings[0] and "add-the-parser" in warnings[0]
    assert DELIVERS_KEY not in alone and alone == _item(f"- Delivers: {entry},")
    assert any("no nested Delivers bullet names a criterion" in warning for warning in warnings_alone)


def test_a_repeated_number_counts_once() -> None:
    item, warnings = _resolved("- Delivers: 2, 2, 02", "- Delivers: 2")

    assert (item[DELIVERS_KEY], warnings) == ([AS_JSON], [])


@pytest.mark.parametrize(
    "detail_lines",
    [
        (),
        ("with its tests",),
        ("Delivers: 1",),
        ("with its tests Delivers: 1, 2",),
        ("- Covers: 1",),
        ("-Delivers: 1",),
    ],
    ids=["no-detail", "wrapped-text", "line-without-a-bullet", "joined-to-the-text", "other-label", "no-bullet-space"],
)
def test_an_item_that_names_no_owner_keeps_its_description_and_is_named_in_a_warning(
    detail_lines: tuple[str, ...],
) -> None:
    item, warnings = _resolved(*detail_lines)

    assert item == _item(*detail_lines)
    (warning,) = warnings
    assert "sub-intent 'add-the-parser'" in warning and "no criterion is asked of this part" in warning


def test_an_item_that_resolves_to_nothing_loses_an_owner_list_it_was_given() -> None:
    given = {**_item("- Delivers: none"), DELIVERS_KEY: [PRINTS]}

    (item,), _warnings = resolve_sub_intent_delivers([given], CRITERIA)

    assert item == _item("- Delivers: none")


def test_a_parsed_list_resolves_item_by_item() -> None:
    plan = (
        "## Sub-intent list\n\n"
        "- Print the report\n  - Delivers: 1\n"
        "- Print the report as JSON\n  - **Delivers:** 2, 7.\n"
        "- Tidy the help text\n  Delivers: 3\n"
    )

    items, warnings = resolve_sub_intent_delivers(parse_sub_intent_list(plan), CRITERIA)

    assert [item.get(DELIVERS_KEY) for item in items] == [[PRINTS], [AS_JSON], None]
    assert [item["slug"] for item in items] == [item["slug"] for item in parse_sub_intent_list(plan)]
    assert items[2]["description"] == "Tidy the help text\nDelivers: 3"
    assert len(warnings) == 2 and "'7'" in warnings[0] and "tidy-the-help-text" in warnings[1]


def _parts(*delivers: Any) -> list[dict[str, Any]]:
    return [
        {**_item(slug=f"part-{position}"), **({} if owned is None else {DELIVERS_KEY: owned})}
        for position, owned in enumerate(delivers)
    ]


def test_a_part_owns_the_texts_it_alone_names() -> None:
    parts = _parts([PRINTS, TESTED], [AS_JSON], None)

    owned = [exclusive_owned_criteria(parts, position) for position in range(len(parts))]

    assert owned == [(PRINTS, TESTED), (AS_JSON,), ()]


def test_a_text_two_parts_name_is_owned_by_neither() -> None:
    shared_after_normalisation = "The command  prints the report"
    parts = _parts([PRINTS, AS_JSON], [shared_after_normalisation, TESTED])

    assert exclusive_owned_criteria(parts, 0) == (AS_JSON,)
    assert exclusive_owned_criteria(parts, 1) == (TESTED,)


def test_a_text_one_part_names_twice_is_still_its_own_and_listed_once() -> None:
    assert exclusive_owned_criteria(_parts([PRINTS, f"{PRINTS} "], [AS_JSON]), 0) == (PRINTS,)


def test_a_row_without_owner_lists_names_no_owner() -> None:
    parts = _parts(None, None)

    assert [exclusive_owned_criteria(parts, position) for position in range(2)] == [(), ()]
    assert [criteria_named_by_other_parts(parts, position) for position in range(2)] == [(), ()]


def test_the_texts_of_the_other_parts_hold_also_a_text_that_two_parts_name() -> None:
    parts = _parts([PRINTS, AS_JSON], [PRINTS, " "], None, [TESTED])

    named_by_others = [criteria_named_by_other_parts(parts, position) for position in range(len(parts))]

    assert named_by_others[0] == (PRINTS, TESTED)
    assert named_by_others[1] == (PRINTS, AS_JSON, TESTED)
    assert named_by_others[2] == (PRINTS, AS_JSON, PRINTS, TESTED)
    assert named_by_others[3] == (PRINTS, AS_JSON, PRINTS)


@pytest.mark.parametrize(
    "damaged",
    ["The command prints the report.", [PRINTS, 2], {"1": PRINTS}, None, 1, (PRINTS,)],
    ids=["text", "number-in-the-list", "mapping", "null", "number", "tuple"],
)
def test_one_damaged_owner_list_switches_off_the_owners_of_the_whole_row(damaged: Any) -> None:
    parts = [*_parts([AS_JSON]), {**_item(slug="damaged"), DELIVERS_KEY: damaged}]

    assert [exclusive_owned_criteria(parts, position) for position in range(2)] == [(), ()]
    assert [criteria_named_by_other_parts(parts, position) for position in range(2)] == [(), ()]


def test_a_text_about_a_part_with_recorded_owners_shows_its_description_without_the_owner_line() -> None:
    recorded, _warnings = _resolved("with its tests", "- Delivers: 1, 3", "- Touches `parser.py`")

    assert description_without_recorded_owners(recorded) == "Add the parser\nwith its tests\n- Touches `parser.py`"


@pytest.mark.parametrize("owners", [{}, {DELIVERS_KEY: PRINTS}], ids=["no-owner-list", "damaged-owner-list"])
def test_a_description_without_a_recorded_owner_list_is_shown_as_written(owners: dict[str, Any]) -> None:
    written = _item("- Delivers: the report", "- Touches `parser.py`")

    assert description_without_recorded_owners({**written, **owners}) == written["description"]


def test_the_module_imports_nothing_from_the_flow_package() -> None:
    tree = ast.parse(inspect.getsource(criterion_owners))
    modules = [node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)]
    modules += [alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names]

    assert not [name for name in modules if name.startswith("sandbox_executor.flow")]
