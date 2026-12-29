from __future__ import annotations

from collections.abc import Sequence
from typing import Any, NamedTuple

from sandbox_executor.intent_assumption_rules import default_assumptions_fields
from sandbox_executor.issue_scope import InferredFile


class _Assumption(NamedTuple):
    statement: dict[str, Any]
    validation: dict[str, Any]
    risk: dict[str, Any]


def _without_ids(entry: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in entry.items() if key not in ("id", "assumption_id")}


def _default_assumption() -> _Assumption:
    default = default_assumptions_fields()
    return _Assumption(
        statement=_without_ids(default["assumptions"][0]),
        validation={
            **_without_ids(default["assumption_validation"][0]),
            "when": "Stage 1 admission and Stage 3 targeted test run",
        },
        risk=_without_ids(default["assumption_risk"][0]),
    )


def _file_assumption(file: InferredFile) -> _Assumption:
    return _Assumption(
        statement={"statement": f"{file.path} is a file this change belongs in: {file.reason}"},
        validation={
            "method": f"git ls-files lists {file.path} on the target branch and the targeted tests that import it pass",
            "when": "Stage 1 for existence, Stage 3 for the tests",
        },
        risk={
            "likelihood": "medium",
            "testability": "testable",
            "score": 3,
            "response": "amend the intent scope and resume",
        },
    )


def _new_file_assumption(file: InferredFile) -> _Assumption:
    return _file_assumption(file)._replace(
        statement={"statement": f"{file.path} is a new file this change adds: {file.reason}"},
        validation={
            "method": f"git ls-files lists no {file.path} on the target branch and the tests added in it pass",
            "when": "Stage 1 for absence, Stage 3 for the tests",
        },
    )


def _acceptance_assumption(number: int) -> _Assumption:
    return _Assumption(
        statement={"statement": f"Acceptance item {number} can be met by changes inside the inferred scope"},
        validation={
            "method": "a test or check named in the Stage 2 plan covers it",
            "when": "Stage 2 plan, confirmed at Stage 4 review",
        },
        risk={"likelihood": "low", "testability": "testable", "score": 2, "response": "amend the intent and resume"},
    )


def issue_assumption_fields(scope_files: Sequence[InferredFile], acceptance_items: Sequence[str]) -> dict[str, Any]:
    ordered = [
        _default_assumption(),
        *(_new_file_assumption(file) if file.marked_new else _file_assumption(file) for file in scope_files),
        *(_acceptance_assumption(number) for number in range(1, len(acceptance_items) + 1)),
    ]
    identified = [(f"A{index}", assumption) for index, assumption in enumerate(ordered, start=1)]
    return {
        "assumptions": [{"id": identifier, **entry.statement} for identifier, entry in identified],
        "assumption_validation": [
            {"assumption_id": identifier, **entry.validation} for identifier, entry in identified
        ],
        "assumption_risk": [{"assumption_id": identifier, **entry.risk} for identifier, entry in identified],
    }
