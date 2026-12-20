import re
from pathlib import Path

import pytest

from tests.test_workflow_triggers import parse_triggers

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"

FULL_PULL_REQUEST_TYPES = ["opened", "synchronize", "reopened", "labeled", "unlabeled"]
PULL_REQUEST_TYPES = {
    "make.yml": FULL_PULL_REQUEST_TYPES,
    "test-unit.yml": FULL_PULL_REQUEST_TYPES,
    "test-hygiene.yml": FULL_PULL_REQUEST_TYPES,
    "test-integration.yml": FULL_PULL_REQUEST_TYPES,
    "test-stress.yml": FULL_PULL_REQUEST_TYPES,
    "docker-build.yml": FULL_PULL_REQUEST_TYPES,
    "test-commit-trailers.yml": [],
    "test-ledger-invariants.yml": ["opened", "synchronize", "reopened"],
    "test-no-harness-references.yml": [],
    "test-self-doc-behavior.yml": ["opened", "synchronize", "reopened", "edited", "labeled", "unlabeled"],
}
PULL_REQUEST_WORKFLOWS = sorted(PULL_REQUEST_TYPES)

SHA_EXPRESSION = re.compile(r"github\.event\.pull_request\.(base|head)\.sha(?P<rest>[^}]*)")
MERGE_GROUP_FALLBACK = "|| github.event.merge_group.{side}_sha"
HEAD_REF_GROUP = re.compile(r"github\.head_ref\s*}}")
STEP_START = re.compile(r"^\s*- name: ", re.MULTILINE)

LABEL_EXPRESSION = "contains(github.event.pull_request.labels.*.name, 'module-budget-change')"
MERGE_GROUP_EXPORT = 'if [ "$GITHUB_EVENT_NAME" = "merge_group" ]; then export HOLON_ALLOW_MODULE_BUDGET_CHANGE=1; fi'
MAKE_LINT_GRANT = (
    "${{ (contains(github.event.pull_request.labels.*.name, 'module-budget-change')"
    " || github.event_name == 'merge_group') && '1' || '0' }}"
)

per_workflow = pytest.mark.parametrize("workflow", PULL_REQUEST_WORKFLOWS)


def _text(workflow: str) -> str:
    return (WORKFLOWS / workflow).read_text(encoding="utf-8")


def _collapsed(workflow: str) -> str:
    return " ".join(_text(workflow).split())


def _unguarded_sha_expressions(text: str) -> list[str]:
    return [
        match.group(0)
        for match in SHA_EXPRESSION.finditer(text)
        if not match.group("rest").strip().startswith(MERGE_GROUP_FALLBACK.format(side=match.group(1)))
    ]


def _steps_running(text: str, command: str) -> list[str]:
    return [step for step in STEP_START.split(text)[1:] if command in step]


@per_workflow
def test_workflow_runs_on_merge_group_next_to_pull_request(workflow: str) -> None:
    triggers = parse_triggers(_text(workflow))
    assert "pull_request" in triggers
    assert "merge_group" in triggers
    assert triggers["merge_group"].get("types", []) in ([], ["checks_requested"])


@per_workflow
def test_workflow_keeps_its_pull_request_types(workflow: str) -> None:
    triggers = parse_triggers(_text(workflow))
    assert triggers["pull_request"].get("types", []) == PULL_REQUEST_TYPES[workflow]


@per_workflow
def test_every_pull_request_sha_falls_back_to_the_merge_group_sha(workflow: str) -> None:
    assert _unguarded_sha_expressions(_text(workflow)) == []


def test_merge_group_sha_fallback_is_present() -> None:
    texts = [_text(workflow) for workflow in PULL_REQUEST_WORKFLOWS]
    assert any("github.event.merge_group.base_sha" in text for text in texts)
    assert any("github.event.merge_group.head_sha" in text for text in texts)


def test_unguarded_sha_expression_is_reported() -> None:
    text = "ref: ${{ github.event.pull_request.head.sha }}\nbase: ${{ github.event.pull_request.base.sha || x }}\n"
    assert len(_unguarded_sha_expressions(text)) == 2


@per_workflow
def test_no_concurrency_group_is_keyed_on_head_ref_alone(workflow: str) -> None:
    assert HEAD_REF_GROUP.search(_text(workflow)) is None


def test_commit_trailer_check_runs_only_on_pull_requests() -> None:
    steps = _steps_running(_text("test-commit-trailers.yml"), "scripts/check_commit_trailers.py")
    assert len(steps) == 1
    assert "\n        if: github.event_name == 'pull_request'\n" in steps[0]


def test_hygiene_grants_the_module_budget_change_on_merge_group() -> None:
    hygiene = _collapsed("test-hygiene.yml")
    assert hygiene.count(MERGE_GROUP_EXPORT) == 1
    assert hygiene.count(MAKE_LINT_GRANT) == 1
    assert hygiene.count(LABEL_EXPRESSION) == 2


def test_hygiene_label_triggers_and_attempt_concurrency_guard() -> None:
    text = _text("test-hygiene.yml")
    triggers = parse_triggers(text)
    pr_types = triggers["pull_request"].get("types", [])
    assert "labeled" in pr_types
    assert "unlabeled" in pr_types
    assert (
        "cancel-in-progress: ${{ github.event_name == 'pull_request' && github.run_attempt == '1' }}"
        in _collapsed("test-hygiene.yml")
    )
