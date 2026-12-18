from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from sandbox_executor.intent_payload_rules import scope_path
from sandbox_executor.out_of_touch_set_evidence import OutOfTouchSetRequest
from sandbox_executor.review_report_dispositions import FindingRow
from sandbox_executor.touch_set import TouchSet, entry_matches, normalise_touch_path

BLOCKING_SEVERITIES = frozenset({"critical", "important"})
BOUNDARY_HEADING = "## Allowed Touch Set Boundary"
_UNSAFE_PREFIXES = ("/", "\\", "~")
_GLOB_CHARACTERS = frozenset("*?[]{}")


def allowed_paths(touch_set: TouchSet | None, intent_scope: Sequence[Any] | None) -> tuple[str, ...]:
    found: dict[str, None] = {}
    for entry in touch_set.entries if touch_set is not None else ():
        found.setdefault(entry.path, None)
    for raw in intent_scope or ():
        path = normalise_touch_path(scope_path(raw)) if isinstance(raw, str) else ""
        if path:
            found.setdefault(path, None)
    return tuple(found)


def render_touch_set_prompt_section(touch_set: TouchSet | None, intent_scope: Sequence[Any] | None) -> str | None:
    paths = allowed_paths(touch_set, intent_scope)
    if not paths:
        return None
    bullets = "\n".join(f"- `{path}`" for path in paths)
    return "\n".join(
        (
            BOUNDARY_HEADING,
            "",
            "Review changes files inside the allowed boundary below, which lists the plan touch set together "
            "with the intent-scope paths. The touch set is widened to a file outside this list only when the "
            "fix for a genuine correctness bug proves that file is needed:",
            bullets,
            "",
            "Report blocking findings only for defects inside the boundary. Classify cleanup or refactoring "
            "suggestions that would require editing files outside the boundary as non-blocking deferred notes "
            "instead of blocking findings. Still report genuine correctness bugs whose fix needs files outside "
            "the boundary, and name every out-of-boundary path the fix requires.",
        )
    )


def _repository_relative_path(raw: str) -> str:
    path = normalise_touch_path(raw)
    if not path or path.startswith("(") or path.startswith(_UNSAFE_PREFIXES):
        return ""
    if any(char in path for char in _GLOB_CHARACTERS):
        return ""
    return "" if ".." in path.split("/") else path


def _blocking_finding_path(finding: FindingRow) -> str:
    if finding.severity not in BLOCKING_SEVERITIES:
        return ""
    return _repository_relative_path(finding.path or "")


def pre_resolver_out_of_scope_request(
    findings: Sequence[FindingRow], touch_set: TouchSet | None
) -> OutOfTouchSetRequest | None:
    if touch_set is None or not touch_set.entries:
        return None
    outside_ids: dict[str, None] = {}
    outside_paths: dict[str, str] = {}
    for finding in findings:
        path = _blocking_finding_path(finding)
        if not path or any(entry_matches(entry, path) for entry in touch_set.entries):
            continue
        outside_ids.setdefault(finding.id, None)
        outside_paths.setdefault(path, finding.id)
    if not outside_ids:
        return None
    return OutOfTouchSetRequest(tuple(outside_paths), tuple(outside_ids), tuple(outside_paths.items()), ())
