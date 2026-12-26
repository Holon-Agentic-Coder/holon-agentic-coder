from __future__ import annotations

import pytest
from sandbox_executor.review_test_selection import addopts_arguments, narrows_tests, positive_selection


@pytest.mark.parametrize(
    ("arguments", "narrows"),
    [
        (["-k", "a", "-k", ""], False),
        (["-k", "", "-k", "a"], True),
        (["-ka", "-k="], False),
        (["-k=", "-ka"], True),
        (["-k", "a", "-k", "not b"], False),
        (["-k", "not b", "-k", "a"], True),
        (["-m", "smoke", "-m", "not slow"], False),
        (["-m", "not slow", "-m", "smoke"], True),
        (["--keyword=a"], False),
        (["tests/test_a.py", "-k", ""], True),
        (["tests/test_a.py::test_x"], True),
        (["--deselect", "tests/test_a.py::t"], False),
        (["--deselect=tests/test_a.py::t"], False),
        (["-n", "auto", "--dist", "worksteal"], False),
        (["--collect-only"], True),
        (["--lf", "-k", "a"], True),
        (["tests/"], False),
        (["-k"], False),
    ],
)
def test_narrows_tests_keeps_only_the_last_value_of_each_selection(arguments: list[str], narrows: bool) -> None:
    assert narrows_tests(arguments) is narrows


@pytest.mark.parametrize(
    ("expression", "positive"), [("a", True), ("not a", False), ("a and not b", True), ("", False)]
)
def test_positive_selection_needs_a_name_that_must_match(expression: str, positive: bool) -> None:
    assert positive_selection(expression) is positive


def test_addopts_arguments_split_a_literal_value_and_ignore_broken_quoting() -> None:
    assert addopts_arguments("PYTEST_ADDOPTS=-k 'a b'") == ["-k", "a b"]
    assert addopts_arguments("PYTEST_ADDOPTS=-k 'a") == []
