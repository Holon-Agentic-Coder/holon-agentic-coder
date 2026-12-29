from __future__ import annotations

import re

from tests.test_workflow_merge_group import WORKFLOWS

WORKFLOW_TEXT = (WORKFLOWS / "test-self-doc-behavior.yml").read_text(encoding="utf-8")
JOB_TEXT, *STEPS = re.split(r"^      - name: ", WORKFLOW_TEXT, flags=re.MULTILINE)
FIRST, SECOND, CHECK = STEPS


def _minutes(text: str) -> int:
    [limit] = re.findall(r"^ +timeout-minutes: (\d+)$", text, flags=re.MULTILINE)
    return int(limit)


def _checkout_inputs(step: str) -> list[str]:
    lines = [line.strip() for line in step.splitlines()]
    return [line for line in lines if line.startswith(("uses: ", "ref: ", "fetch-depth: "))]


def test_both_checkout_attempts_are_named_as_checkout_and_fetch_the_same() -> None:
    assert FIRST.startswith("Checkout repository\n")
    assert SECOND.startswith("Checkout repository (second attempt)\n")
    assert _checkout_inputs(FIRST) == _checkout_inputs(SECOND)
    assert len(_checkout_inputs(FIRST)) == 3


def test_both_limits_together_are_shorter_than_the_limit_of_the_job() -> None:
    assert _minutes(FIRST) + _minutes(SECOND) < _minutes(JOB_TEXT)


def test_only_the_first_attempt_may_fail_and_then_the_second_one_runs() -> None:
    assert "continue-on-error: true" in FIRST
    assert "continue-on-error" not in JOB_TEXT + SECOND + CHECK
    assert "id: first-checkout\n" in FIRST
    assert "if: steps.first-checkout.outcome != 'success'\n" in SECOND


def test_the_check_needs_a_good_checkout() -> None:
    assert "scripts/check_self_doc_behavior.py" in CHECK
    assert "if:" not in CHECK
