from __future__ import annotations

from sandbox_executor.intent_assumption_rules import assumption_violations, default_assumptions_fields
from sandbox_executor.issue_assumptions import issue_assumption_fields
from sandbox_executor.issue_scope import InferredFile

WIDGET = InferredFile("src/widget.py", "named in the issue text as src/widget.py")
HELPER = InferredFile(
    "src/util/helper.py", "named in the issue text as helper.py, the only tracked file with that name"
)
ACCEPTANCE_ITEMS = ["first box", "second box"]
DEFAULT_WHEN = "Stage 1 admission and Stage 3 targeted test run"
FILE_WHEN = "Stage 1 for existence, Stage 3 for the tests"
ACCEPTANCE_WHEN = "Stage 2 plan, confirmed at Stage 4 review"
FIELDS = issue_assumption_fields([WIDGET, HELPER], ACCEPTANCE_ITEMS)


def test_a1_is_first_and_keeps_the_default_statement_and_method():
    default = default_assumptions_fields()
    first = FIELDS["assumptions"][0]
    assert first["id"] == "A1"
    assert first["statement"] == default["assumptions"][0]["statement"]
    assert first["impact"] == default["assumptions"][0]["impact"]
    assert FIELDS["assumption_validation"][0]["method"] == default["assumption_validation"][0]["method"]
    assert FIELDS["assumption_risk"][0] == default["assumption_risk"][0]


def test_each_scope_file_gets_an_assumption_naming_its_path_and_reason():
    assert FIELDS["assumptions"][1:3] == [
        {"id": "A2", "statement": "src/widget.py is a file this change belongs in: " + WIDGET.reason},
        {"id": "A3", "statement": "src/util/helper.py is a file this change belongs in: " + HELPER.reason},
    ]
    assert [entry["method"] for entry in FIELDS["assumption_validation"][1:3]] == [
        "git ls-files lists src/widget.py on the target branch and the targeted tests that import it pass",
        "git ls-files lists src/util/helper.py on the target branch and the targeted tests that import it pass",
    ]
    for identifier, risk in zip(["A2", "A3"], FIELDS["assumption_risk"][1:3], strict=True):
        assert risk == {
            "assumption_id": identifier,
            "likelihood": "medium",
            "testability": "testable",
            "score": 3,
            "response": "amend the intent scope and resume",
        }


def test_each_acceptance_item_gets_a_numbered_assumption():
    assert FIELDS["assumptions"][3:] == [
        {"id": "A4", "statement": "Acceptance item 1 can be met by changes inside the inferred scope"},
        {"id": "A5", "statement": "Acceptance item 2 can be met by changes inside the inferred scope"},
    ]
    assert [entry["method"] for entry in FIELDS["assumption_validation"][3:]] == [
        "a test or check named in the Stage 2 plan covers it"
    ] * 2
    for identifier, risk in zip(["A4", "A5"], FIELDS["assumption_risk"][3:], strict=True):
        assert risk == {
            "assumption_id": identifier,
            "likelihood": "low",
            "testability": "testable",
            "score": 2,
            "response": "amend the intent and resume",
        }


def test_every_validation_entry_names_a_method_and_a_when():
    validations = FIELDS["assumption_validation"]
    assert all(entry["method"].strip() and entry["when"].strip() for entry in validations)
    assert [entry["when"] for entry in validations] == [
        DEFAULT_WHEN,
        FILE_WHEN,
        FILE_WHEN,
        ACCEPTANCE_WHEN,
        ACCEPTANCE_WHEN,
    ]


def test_the_three_lists_share_ids_and_length():
    identifiers = [entry["id"] for entry in FIELDS["assumptions"]]
    assert [entry["assumption_id"] for entry in FIELDS["assumption_validation"]] == identifiers
    assert [entry["assumption_id"] for entry in FIELDS["assumption_risk"]] == identifiers
    assert list(FIELDS) == ["assumptions", "assumption_validation", "assumption_risk"]


def test_the_result_passes_assumption_violations():
    assert assumption_violations(FIELDS) == []


def test_no_files_and_no_items_return_only_a1():
    fields = issue_assumption_fields([], [])
    assert [entry["id"] for entry in fields["assumptions"]] == ["A1"]
    assert [entry["assumption_id"] for entry in fields["assumption_validation"]] == ["A1"]
    assert [entry["assumption_id"] for entry in fields["assumption_risk"]] == ["A1"]


def test_ids_follow_list_order_without_gaps():
    third = InferredFile("docs/guide.md", "named in the issue text as docs/guide.md")
    fields = issue_assumption_fields([WIDGET, HELPER, third], ["only box"])
    assert [entry["id"] for entry in fields["assumptions"]] == ["A1", "A2", "A3", "A4", "A5"]
    assert fields["assumptions"][3]["statement"].startswith("docs/guide.md ")
    assert fields["assumptions"][4]["statement"].startswith("Acceptance item 1 ")


def test_a_new_file_gets_an_assumption_that_checks_its_absence_on_the_target_branch():
    new_test = InferredFile("tests/test_widget.py", "new test file for widget", marked_new=True)
    fields = issue_assumption_fields([WIDGET, new_test, HELPER], ["only box"])
    assert fields["assumptions"][2] == {
        "id": "A3",
        "statement": "tests/test_widget.py is a new file this change adds: new test file for widget",
    }
    assert fields["assumption_validation"][2] == {
        "assumption_id": "A3",
        "method": "git ls-files lists no tests/test_widget.py on the target branch and the tests added in it pass",
        "when": "Stage 1 for absence, Stage 3 for the tests",
    }
    assert fields["assumption_risk"][2] == {**FIELDS["assumption_risk"][1], "assumption_id": "A3"}
    assert fields["assumption_validation"][1]["when"] == FILE_WHEN
    assert fields["assumption_validation"][3]["when"] == FILE_WHEN


def test_no_text_of_a_new_file_claims_the_file_exists_or_holds_the_marker():
    new_test = InferredFile("tests/test_widget.py", "new test file for widget", marked_new=True)
    fields = issue_assumption_fields([WIDGET, new_test, HELPER], ["only box"])
    texts = [str(value) for entries in fields.values() for entry in entries for value in entry.values()]
    assert not any("lists tests/test_widget.py" in text for text in texts)
    assert not any("(new)" in text for text in texts)
    assert [entry["id"] for entry in fields["assumptions"]] == ["A1", "A2", "A3", "A4", "A5"]
    assert assumption_violations(fields) == []
