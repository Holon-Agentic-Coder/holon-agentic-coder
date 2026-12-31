from pathlib import Path

import pytest

from tests.test_workflow_merge_group import WORKFLOWS
from tests.test_workflow_triggers import parse_triggers

SELF_DOC_BEHAVIOR_WORKFLOW = "test-self-doc-behavior.yml"
SELF_DOC_PULL_REQUEST_TYPES = ["opened", "synchronize", "reopened", "edited", "labeled", "unlabeled"]
_EDITED_SKIP_TOKENS = ("github.event.action", "github.event.changes")

_JOB_ACTION_SKIP_SAMPLE = """\
name: Sample
on:
  pull_request:
    types: [opened, edited]
jobs:
  build:
    if: ${{ github.event.action != 'edited' }}
    runs-on: ubuntu-latest
"""

_JOB_CHANGES_SKIP_SAMPLE = """\
name: Sample
on:
  pull_request:
    types: [opened, edited]
jobs:
  build:
    if:
      ${{ github.event.changes.title != null || github.event.changes.base != null }}
    runs-on: ubuntu-latest
"""

_STEP_ACTION_SKIP_SAMPLE = """\
name: Sample
on:
  pull_request:
    types: [opened, edited]
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - name: Check
        if: ${{ github.event.action != 'edited' }}
        run: python3 scripts/check_self_doc_behavior.py
"""

_STEP_CHANGES_SKIP_SAMPLE = """\
name: Sample
on:
  pull_request:
    types: [opened, edited]
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - name: Check
        if: ${{ github.event.changes.title != null }}
        run: python3 scripts/check_self_doc_behavior.py
"""


def _guard_values(text: str) -> list[tuple[int, str]]:
    # why: Prettier folds a long `if:` value across lines, so operands may sit below the key.
    lines = text.splitlines()
    values: list[tuple[int, str]] = []
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("- if:"):
            indent = len(line) - len(line.lstrip()) + 2
            first_part = stripped[len("- if:") :].strip()
        elif stripped.startswith("if:"):
            indent = len(line) - len(line.lstrip())
            first_part = stripped[len("if:") :].strip()
        else:
            continue
        parts = [first_part]
        for continuation in lines[index + 1 :]:
            if not continuation.strip():
                break
            if len(continuation) - len(continuation.lstrip()) <= indent:
                break
            parts.append(continuation.strip())
        values.append((index, " ".join(part for part in parts if part)))
    return values


def workflow_skips_edited(text: str) -> bool:
    lists_edited = "edited" in parse_triggers(text).get("pull_request", {}).get("types", [])
    skips_on_event = any(
        token in value for _, value in _guard_values(text) for token in _EDITED_SKIP_TOKENS
    )
    return lists_edited and skips_on_event


def test_self_doc_behavior_runs_on_every_edited_event_and_keeps_its_contract() -> None:
    text = (WORKFLOWS / SELF_DOC_BEHAVIOR_WORKFLOW).read_text(encoding="utf-8")
    triggers = parse_triggers(text)
    assert "name: Test - Self-Doc Behavior" in text
    assert triggers["pull_request"]["types"] == SELF_DOC_PULL_REQUEST_TYPES
    assert triggers["merge_group"]["types"] == ["checks_requested"]
    assert "group: ${{ github.workflow }}-${{ github.head_ref || github.ref }}" in text
    assert "cancel-in-progress: true" in text
    assert "  self-doc-behavior:" in text
    assert "scripts/check_self_doc_behavior.py" in text
    assert not workflow_skips_edited(text)


@pytest.mark.parametrize("path", sorted(WORKFLOWS.glob("*.yml")), ids=lambda path: path.name)
def test_no_workflow_listing_edited_skips_for_it(path: Path) -> None:
    assert not workflow_skips_edited(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    "sample",
    [
        _JOB_ACTION_SKIP_SAMPLE,
        _JOB_CHANGES_SKIP_SAMPLE,
        _STEP_ACTION_SKIP_SAMPLE,
        _STEP_CHANGES_SKIP_SAMPLE,
    ],
    ids=["job-event-action", "job-event-changes", "step-event-action", "step-event-changes"],
)
def test_an_edited_skip_condition_is_detected(sample: str) -> None:
    assert workflow_skips_edited(sample)
