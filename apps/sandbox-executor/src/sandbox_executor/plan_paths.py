from __future__ import annotations

import posixpath
import re
from collections.abc import Iterable

from sandbox_executor.naming import parse_stage_id

PLANS_DIR = "plans"
LEGACY_DIR = f"{PLANS_DIR}/legacy"
CALIBRATION_REPORT_SUFFIX = "_calibration.md"
PLAN_FILE_SUFFIX = ".md"
HISTORICAL_PLANS_VIOLATION = "historical_plans_violation"

REFRESH_MERGE_PREFIX = "execute: refresh plan "
# why: every merge the sync starts carries this message, so a resume adopts only merges the flow itself started
SYNC_MERGE_PREFIX = "sync: merge target "
PLAN_FILE_PATTERN = r"plans/(?:(?:legacy|[IPE]-[^/]+)/)*P-[^/]+\.md"

# why: a child intent id also starts with P- and carries a --<digits>- marker
PLAN_SEGMENT = re.compile(r"(?s)(?!.*--\d+-)P-")
_REF_PREFIXES = ("refs/remotes/origin/", "refs/heads/", "origin/")
_BRANCH_SUFFIXES = ("/calibrated", "/_")


def bare_branch(branch: str) -> str:
    bare = branch.strip()
    for prefix in _REF_PREFIXES:
        if bare.startswith(prefix):
            bare = bare[len(prefix) :]
            break
    for suffix in _BRANCH_SUFFIXES:
        bare = bare.removesuffix(suffix)
    return bare.strip("/")


def split_plan_branch(branch: str) -> tuple[str, str]:
    segments = bare_branch(branch).split("/")
    for index in range(len(segments) - 1, -1, -1):
        if PLAN_SEGMENT.match(segments[index]):
            return "/".join(segments[:index]), segments[index]
    return "", ""


def plan_branch_of(branch: str) -> str:
    parent, plan_id = split_plan_branch(branch)
    return f"{parent}/{plan_id}" if parent else plan_id


def _is_plan_or_execution_id(segment: str) -> bool:
    parsed = parse_stage_id(segment)
    return parsed is not None and (parsed.kind == "E" or PLAN_SEGMENT.match(segment) is not None)


def is_child_plan_branch(branch: str) -> bool:
    segments = bare_branch(branch).split("/")
    if len(segments) < 2 or not PLAN_SEGMENT.match(segments[-1]):
        return False
    return all(_is_plan_or_execution_id(segment) for segment in segments[-2:])


def plan_file_rel(parent: str, plan_id: str) -> str:
    parent_bare = bare_branch(parent)
    return f"{PLANS_DIR}/{parent_bare}/{plan_id}{PLAN_FILE_SUFFIX}" if parent_bare else legacy_plan_file_rel(plan_id)


def calibration_report_rel(parent: str, plan_id: str) -> str:
    return plan_file_rel(parent, plan_id).removesuffix(PLAN_FILE_SUFFIX) + CALIBRATION_REPORT_SUFFIX


def plan_file_for_branch(branch: str) -> str:
    parent, plan_id = split_plan_branch(branch)
    return plan_file_rel(parent, plan_id) if plan_id else ""


def calibration_report_for_branch(branch: str) -> str:
    parent, plan_id = split_plan_branch(branch)
    return calibration_report_rel(parent, plan_id) if plan_id else ""


def legacy_plan_file_rel(plan_id: str) -> str:
    return f"{PLANS_DIR}/{plan_id}{PLAN_FILE_SUFFIX}"


def legacy_calibration_report_rel(plan_id: str) -> str:
    return f"{PLANS_DIR}/{plan_id}{CALIBRATION_REPORT_SUFFIX}"


def plan_file_candidates(parent: str, plan_id: str) -> list[str]:
    candidates = [plan_file_rel(parent, plan_id), legacy_plan_file_rel(plan_id)]
    return list(dict.fromkeys(candidates))


def calibration_report_candidates(parent: str, plan_id: str) -> list[str]:
    candidates = [calibration_report_rel(parent, plan_id), legacy_calibration_report_rel(plan_id)]
    return list(dict.fromkeys(candidates))


def plan_branch_from_path(path: str) -> str:
    if not path.startswith(f"{PLANS_DIR}/") or not path.endswith(PLAN_FILE_SUFFIX):
        return ""
    inner = path[len(PLANS_DIR) + 1 :].removesuffix(CALIBRATION_REPORT_SUFFIX).removesuffix(PLAN_FILE_SUFFIX)
    inner = inner.removeprefix("legacy/")
    return inner if inner.rsplit("/", 1)[-1].startswith("P-") else ""


def is_calibration_report_path(path: str) -> bool:
    if not path.endswith(CALIBRATION_REPORT_SUFFIX) or path.startswith(f"{LEGACY_DIR}/"):
        return False
    segments = plan_branch_from_path(path).split("/")
    parent_segments = segments[:-1]
    starts_with_intent = not parent_segments or parent_segments[0].startswith("I-")
    return bool(segments[-1]) and starts_with_intent and all(s.startswith(("I-", "P-", "E-")) for s in parent_segments)


def recorded_plan_file(recorded: object, plan_branch: str) -> str:
    value = str(recorded or "")
    return value if re.fullmatch(PLAN_FILE_PATTERN, value) else plan_file_for_branch(plan_branch)


def is_row_of_plan(row: dict, plan_branch: str) -> bool:
    parent, plan_id = split_plan_branch(plan_branch)
    if not plan_id or row.get("plan_id") != plan_id:
        return False
    return bare_branch(str(row.get("intent_branch") or "")) == parent


def is_row_of_execution(row: dict, execution_id: str, branch: str = "") -> bool:
    if not execution_id or row.get("execution_id") != execution_id:
        return False
    wanted_plan_branch = plan_branch_of(branch)
    recorded_plan_branch = plan_branch_of(str(row.get("plan_branch") or ""))
    return not (wanted_plan_branch and recorded_plan_branch) or wanted_plan_branch == recorded_plan_branch


def active_intent_plan_prefix(branch: str) -> str:
    intent_path, _plan_id = split_plan_branch(branch)
    if not intent_path:
        bare_segments = [segment for segment in bare_branch(branch).split("/") if segment]
        while bare_segments and bare_segments[-1].startswith("E-"):
            bare_segments.pop()
        intent_path = "/".join(bare_segments)
    segments = [segment for segment in intent_path.split("/") if segment]
    if not segments or not segments[0].startswith("I-") or ".." in segments:
        return ""
    return f"{PLANS_DIR}/{intent_path}/"


def _normalise_plan_candidate(path: str) -> tuple[str, str, bool]:
    cleaned = path.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    segments = [segment for segment in cleaned.split("/") if segment]
    normalised = posixpath.normpath(cleaned) if cleaned else ""
    return cleaned, normalised, ".." in segments


def disallowed_historical_plan_paths(paths: Iterable[str], branch: str) -> list[str]:
    prefix = active_intent_plan_prefix(branch)
    disallowed: list[str] = []
    for path in paths:
        cleaned, normalised, has_traversal = _normalise_plan_candidate(path)
        if not any(
            candidate == PLANS_DIR or candidate.startswith(f"{PLANS_DIR}/") for candidate in (cleaned, normalised)
        ):
            continue
        if has_traversal or not prefix or not normalised.startswith(prefix):
            disallowed.append(cleaned)
    return list(dict.fromkeys(disallowed))


def historical_plan_refusal(paths: Iterable[str], branch: str) -> str | None:
    disallowed = disallowed_historical_plan_paths(paths, branch)
    if not disallowed:
        return None
    prefix = active_intent_plan_prefix(branch)
    listed = ", ".join(disallowed)
    if prefix:
        return f"{HISTORICAL_PLANS_VIOLATION}: refusing edits to historical plans outside '{prefix}': {listed}"
    return (
        f"{HISTORICAL_PLANS_VIOLATION}: refusing edits to historical plans because no active intent "
        f"plans/<intent>/ prefix could be resolved from branch {branch!r}: {listed}"
    )
