from pathlib import Path

import pytest

from tests.test_workflow_merge_group import WORKFLOWS
from tests.test_workflow_triggers import parse_triggers

SELF_DOC_BEHAVIOR_WORKFLOW = "test-self-doc-behavior.yml"
SELF_DOC_PULL_REQUEST_TYPES = ["opened", "synchronize", "reopened", "edited", "labeled", "unlabeled"]
GUARD_OPERANDS = (
    "github.event.action != 'edited'",
    "github.event.changes.title != null",
    "github.event.changes.base != null",
)
UNGUARDED_SAMPLE = """\
name: Sample
on:
  pull_request:
    types: [opened, edited]
jobs:
  build:
    runs-on: ubuntu-latest
"""


def _guard_values(text: str) -> list[tuple[int, str]]:
    # why: Prettier folds a long job-level `if:` value across lines, so operands may sit below the key.
    lines = text.splitlines()
    values: list[tuple[int, str]] = []
    for index, line in enumerate(lines):
        stripped = line.strip()
        if not stripped.startswith("if:"):
            continue
        indent = len(line) - len(line.lstrip())
        parts = [stripped[len("if:") :].strip()]
        for continuation in lines[index + 1 :]:
            if not continuation.strip():
                break
            if len(continuation) - len(continuation.lstrip()) <= indent:
                break
            parts.append(continuation.strip())
        values.append((index, " ".join(part for part in parts if part)))
    return values


def workflow_lists_edited_without_guard(text: str) -> bool:
    lists_edited = "edited" in parse_triggers(text).get("pull_request", {}).get("types", [])
    guards_event_changes = any("github.event.changes" in value for _, value in _guard_values(text))
    return lists_edited and not guards_event_changes


def _read_self_doc_behavior() -> str:
    return (WORKFLOWS / SELF_DOC_BEHAVIOR_WORKFLOW).read_text(encoding="utf-8")


def _job_guard_value(text: str) -> str:
    lines = text.splitlines()
    job_line = lines.index("  self-doc-behavior:")
    for index, line in enumerate(lines[job_line + 1 :], start=job_line + 1):
        if line.startswith("    if:"):
            for guard_index, value in _guard_values(text):
                if guard_index == index:
                    return value
            break
        if line.startswith("    runs-on:"):
            break
    raise AssertionError("no job-level if guard between 'self-doc-behavior:' and 'runs-on:'")


def test_self_doc_behavior_skips_a_body_only_edit() -> None:
    guard = _job_guard_value(_read_self_doc_behavior())
    positions = [guard.index(operand) for operand in GUARD_OPERANDS]
    assert positions == sorted(positions)


def test_self_doc_behavior_still_runs_for_title_base_and_label_changes() -> None:
    triggers = parse_triggers(_read_self_doc_behavior())
    assert triggers["pull_request"]["types"] == SELF_DOC_PULL_REQUEST_TYPES
    guard = _job_guard_value(_read_self_doc_behavior())
    assert "github.event.changes.title" in guard
    assert "github.event.changes.base" in guard


@pytest.mark.parametrize("path", sorted(WORKFLOWS.glob("*.yml")), ids=lambda path: path.name)
def test_every_workflow_listing_edited_guards_it_on_event_changes(path: Path) -> None:
    assert not workflow_lists_edited_without_guard(path.read_text(encoding="utf-8"))


def test_an_unguarded_edited_workflow_is_detected() -> None:
    assert workflow_lists_edited_without_guard(UNGUARDED_SAMPLE)
