from typing import Any

import pytest
from sandbox_executor.flow.test_evidence import (
    TEST_MEASUREMENT_KEYS,
    _effective_exit_code,
    _recorded_test_fields,
    _test_results_package,
    recorded_test_pass_rate,
)

PRE_EXISTING_ID = "tests/test_base_red.py::test_known_red"
OTHER_PRE_EXISTING_ID = "tests/test_base_red.py::test_also_red"
_ABSENT = object()


def _failing_summary_row(**marker_fields: Any) -> dict[str, Any]:
    return {
        "test_pass_rate": 0.75,
        "tests_passed": 3,
        "tests_failed": 1,
        "tests_errored": 0,
        "test_exit_code": 1,
        "test_source": "stage_3",
        **marker_fields,
    }


def _marked_failing_payload() -> dict[str, Any]:
    marked_row = _failing_summary_row(
        test_failure_classification="pre-existing", test_pre_existing_failures=[PRE_EXISTING_ID]
    )
    return {"exit_code": 0, **_recorded_test_fields(marked_row)}


def test_the_measurement_keys_name_the_classification_and_the_pre_existing_failures() -> None:
    assert "test_failure_classification" in TEST_MEASUREMENT_KEYS
    assert "test_pre_existing_failures" in TEST_MEASUREMENT_KEYS
    assert set(_recorded_test_fields({})) | {"test_failed_names"} == set(TEST_MEASUREMENT_KEYS)


def test_recorded_fields_carry_a_valid_marker_from_the_summary_row() -> None:
    carried = _recorded_test_fields(
        _failing_summary_row(
            test_failure_classification="pre-existing",
            test_pre_existing_failures=[PRE_EXISTING_ID, OTHER_PRE_EXISTING_ID],
        )
    )

    assert carried["test_failure_classification"] == "pre-existing"
    assert carried["test_pre_existing_failures"] == [PRE_EXISTING_ID, OTHER_PRE_EXISTING_ID]
    assert (carried["test_pass_rate"], carried["tests_failed"], carried["test_exit_code"]) == (0.75, 1, 1)


def test_recorded_fields_copy_the_failure_list_of_the_summary_row() -> None:
    summary_row = _failing_summary_row(test_pre_existing_failures=[PRE_EXISTING_ID])

    carried = _recorded_test_fields(summary_row)

    assert carried["test_pre_existing_failures"] is not summary_row["test_pre_existing_failures"]


@pytest.mark.parametrize(
    "classification",
    ["", 7, True, None, ["pre-existing"], {"class": "pre-existing"}, pytest.param(_ABSENT, id="absent")],
)
def test_a_malformed_classification_is_recorded_as_none(classification: Any) -> None:
    marker = {} if classification is _ABSENT else {"test_failure_classification": classification}

    assert _recorded_test_fields(_failing_summary_row(**marker))["test_failure_classification"] is None


@pytest.mark.parametrize(
    "failures",
    [
        PRE_EXISTING_ID,
        (PRE_EXISTING_ID,),
        {PRE_EXISTING_ID: True},
        [PRE_EXISTING_ID, ""],
        [PRE_EXISTING_ID, 3],
        [PRE_EXISTING_ID, None],
        [[PRE_EXISTING_ID]],
        None,
        1,
        pytest.param(_ABSENT, id="absent"),
    ],
)
def test_a_malformed_failure_list_is_recorded_as_empty(failures: Any) -> None:
    marker = {} if failures is _ABSENT else {"test_pre_existing_failures": failures}

    assert _recorded_test_fields(_failing_summary_row(**marker))["test_pre_existing_failures"] == []


def test_the_review_package_names_the_pre_existing_failures_of_a_run_that_still_failed() -> None:
    payload = _marked_failing_payload()

    package = _test_results_package(payload, 0.75, 1)

    assert package["failure_classification"] == "pre-existing"
    assert package["pre_existing_failures"] == [PRE_EXISTING_ID]
    assert package["passed"] is False
    assert (package["exit_code"], package["pass_rate"], package["measured"]) == (1, 0.75, True)
    assert (package["passed_count"], package["failed_count"], package["errored_count"]) == (3, 1, 0)
    assert (package["source"], package["run_error"]) == ("stage_3", None)


def test_the_review_package_of_an_unmarked_payload_has_no_classification_and_no_pre_existing_failures() -> None:
    package = _test_results_package({"exit_code": 0, **_recorded_test_fields(_failing_summary_row())}, 0.75, 1)

    assert package["failure_classification"] is None
    assert package["pre_existing_failures"] == []
    assert package["passed"] is False


def test_the_review_package_drops_a_malformed_failure_list_of_a_restored_payload() -> None:
    payload = {**_marked_failing_payload(), "test_pre_existing_failures": PRE_EXISTING_ID}

    assert _test_results_package(payload, 0.75, 1)["pre_existing_failures"] == []


def test_a_marked_failing_payload_keeps_its_real_exit_code_and_pass_rate() -> None:
    payload = _marked_failing_payload()

    assert _effective_exit_code(payload) == 1
    assert recorded_test_pass_rate(payload["test_pass_rate"]) == 0.75


FAILED_NAMES = {"names": ["tests/test_a.py::test_x"], "omitted": 2}


def test_a_failing_row_carries_its_failed_test_names_into_the_payload_and_the_review_package() -> None:
    payload = {"exit_code": 0, **_recorded_test_fields(_failing_summary_row(test_failed_names=FAILED_NAMES))}

    assert payload["test_failed_names"] == FAILED_NAMES
    assert _test_results_package(payload, 0.75, 1)["failed_names"] == FAILED_NAMES


def test_a_row_written_before_failed_test_names_existed_yields_the_fields_and_package_it_always_did() -> None:
    payload = {"exit_code": 0, **_recorded_test_fields(_failing_summary_row())}

    assert "test_failed_names" not in payload
    assert "failed_names" not in _test_results_package(payload, 0.75, 1)


@pytest.mark.parametrize(
    "failed_names",
    [
        ["tests/test_a.py::test_x"],
        {"names": "tests/test_a.py::test_x", "omitted": 0},
        {"names": [""], "omitted": 0},
        {"names": ["tests/test_a.py::test_x"], "omitted": -1},
        {"names": [], "omitted": True},
    ],
)
def test_a_malformed_failed_test_names_value_is_dropped(failed_names: Any) -> None:
    assert "test_failed_names" not in _recorded_test_fields(_failing_summary_row(test_failed_names=failed_names))


def test_failed_test_names_of_a_run_naming_no_test_say_so() -> None:
    carried = _recorded_test_fields(_failing_summary_row(test_failed_names={"names": [], "omitted": 0}))

    assert carried["test_failed_names"] == {"names": [], "omitted": 0, "no_test_name_found": True}
