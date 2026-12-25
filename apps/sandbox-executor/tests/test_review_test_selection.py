from __future__ import annotations

import pytest
from sandbox_executor.review_command_words import CANNOT_BE_JUDGED
from sandbox_executor.review_full_suite_command import FULL_SUITE, command_refusal
from sandbox_executor.review_test_selection import selects_tests

REFUSED = [
    "uv run pytest -k a -k ''",
    "pytest -k a -k 'not b'",
    "uv run pytest -m smoke -m 'not slow'",
    "uv run pytest -ka -k=''",
    "uv run pytest -k a -k 'not b or not c'",
    "PYTEST_ADDOPTS='-k a' uv run pytest -k ''",
    "export PYTEST_ADDOPTS='-k a'",
    "uv run pytest",
    "PYTEST_ADDOPTS=--lf uv run pytest -k a",
    'PYTEST_ADDOPTS="$X" uv run pytest -k a',
    "export PYTEST_ADDOPTS=--lf; uv run pytest -k a",
    "PYTEST_ADDOPTS='-k a'; uv run pytest -k ''",
    "env PYTEST_ADDOPTS='-k a' uv run pytest -k ''",
    "PYTEST_ADDOPTS='-k a' CI=1 uv run pytest",
    'PYTEST_ADDOPTS="-k \'a" uv run pytest',
    "uv run pytest -k=",
    "uv run pytest -k",
]

ACCEPTED = [
    "uv run pytest -k 'not b' -k a",
    "uv run pytest -k '' -ka",
    "uv run pytest -m 'not slow' -m smoke",
    "PYTEST_ADDOPTS=\"-k ''\" uv run pytest -k a",
    "PYTEST_ADDOPTS='-k a' uv run pytest",
    "uv run pytest tests/test_a.py -k ''",
    "export PYTEST_ADDOPTS='-k a'; uv run pytest",
    "env PYTEST_ADDOPTS='-k a' uv run pytest",
    "uv run pytest -k=a",
    "uv run pytest --tb=short -m=smoke",
    "uv run pytest -k '' -m smoke",
]


@pytest.mark.parametrize("command", REFUSED)
def test_a_selection_read_as_pytest_reads_it_that_selects_nothing_is_refused(command: str) -> None:
    assert command_refusal(command) is not None


@pytest.mark.parametrize("command", ACCEPTED)
def test_a_selection_read_as_pytest_reads_it_that_selects_tests_is_accepted(command: str) -> None:
    assert command_refusal(command) is None


def test_an_export_that_no_later_plain_form_reads_cannot_be_judged() -> None:
    reason = command_refusal("export PYTEST_ADDOPTS='-k a'")
    assert reason is not None and reason.startswith(CANNOT_BE_JUDGED)


def test_a_last_empty_selection_is_named_a_full_suite_run() -> None:
    assert command_refusal("uv run pytest -k a -k ''") == FULL_SUITE


@pytest.mark.parametrize(
    ("arguments", "selects"),
    [
        (["-k", "a", "-k", ""], False),
        (["-k", "", "-k", "a"], True),
        (["-ka", "-k="], False),
        (["-k=", "-ka"], True),
        (["-m", "smoke", "-m", "not slow"], False),
        (["tests/test_a.py", "-k", ""], True),
        (["--collect-only"], True),
        (["--lf", "-k", "a"], False),
        (["-k"], False),
    ],
)
def test_selects_tests_keeps_only_the_last_value_of_each_selection(arguments: list[str], selects: bool) -> None:
    assert selects_tests(arguments) is selects
