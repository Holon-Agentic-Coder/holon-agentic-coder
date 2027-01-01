from __future__ import annotations

import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from sandbox_executor import base_ci_settle, issue_overlap, runner_image_check
from sandbox_executor.agent_defaults import (
    AGENT_IMAGE_MAPPING,
    MissingAgentRunnerError,
    UnmappedAgentRunnerError,
    normalise_agent_id,
    resolve_agent_runner,
)
from sandbox_executor.base_ci_gate import BaseCiSeams, BaseCiVerdict, evaluate_base_ci
from sandbox_executor.flow.github import ci_head_checks
from sandbox_executor.intent_payload_rules import scope_path
from sandbox_executor.orchestration import StaticLaunchReport
from sandbox_executor.orchestration.static_launch_check import MAX_SLUG_LENGTH
from sandbox_executor.out_of_touch_set_evidence import excluded_intent_entries, exclusion_refusal
from sandbox_executor.runner_image_check import InstalledImageCheck, RunnerImageCheck, installed_stale_message
from sandbox_executor.touch_set import normalise_touch_path

OK = "ok"
WAITS = "waits"
REBUILDS = "rebuilds"
BLOCKED = "blocked"
UNKNOWN = "unknown"

PROBE_FAILURES = (OSError, subprocess.SubprocessError)
STATIC_CHECK_GATES = frozenset({"slug_length", "line_budget"})

OverlapProbe = Callable[[Mapping[str, Any], str], str | None]
BaseCiProbe = Callable[[str, Mapping[str, Any]], BaseCiVerdict]
ImageProbe = Callable[[str], RunnerImageCheck | None]


@dataclass(frozen=True)
class LaunchGate:
    name: str
    status: str
    detail: str

    def to_dict(self) -> dict[str, str]:
        return {"name": self.name, "status": self.status, "detail": self.detail}


@dataclass(frozen=True)
class GateProbes:
    overlap: OverlapProbe = lambda intent, repo_root: issue_overlap.overlap_refusal("launch-check", intent, repo_root)
    base_ci: BaseCiProbe = lambda repo_root, intent: evaluate_base_ci(
        repo_root, intent, ci_head_checks, BaseCiSeams(), wait=False
    )
    image: ImageProbe = runner_image_check.check_runner_image


def _overlap_gate(intent: Mapping[str, Any], repo_root: str, probe: OverlapProbe) -> LaunchGate:
    try:
        refusal = probe(intent, repo_root)
    except PROBE_FAILURES as exc:
        return LaunchGate("overlap", UNKNOWN, str(exc))
    if refusal is None:
        return LaunchGate("overlap", OK, "")
    return LaunchGate("overlap", WAITS, refusal)


def _base_ci_status(verdict: BaseCiVerdict) -> str:
    if verdict.proceed:
        return OK
    return WAITS if verdict.verdict == base_ci_settle.PENDING else BLOCKED


def _base_ci_gate(intent: Mapping[str, Any], repo_root: str, probe: BaseCiProbe) -> LaunchGate:
    try:
        verdict = probe(repo_root, intent)
    except PROBE_FAILURES as exc:
        return LaunchGate("base_ci", UNKNOWN, str(exc))
    return LaunchGate("base_ci", _base_ci_status(verdict), verdict.message(waited=False))


def _runner_image(agent: str | None) -> str | None:
    try:
        resolved = resolve_agent_runner(agent, log=False).value
    except (MissingAgentRunnerError, UnmappedAgentRunnerError):
        return None
    return AGENT_IMAGE_MAPPING.get(normalise_agent_id(resolved))


def _runner_image_gate(agent: str | None, probe: ImageProbe) -> LaunchGate:
    image = _runner_image(agent)
    if image is None:
        return LaunchGate("runner_image", UNKNOWN, "no runner image resolved for the agent")
    check = probe(image)
    if check is None:
        return LaunchGate("runner_image", UNKNOWN, f"image {image} could not be compared with the host engine")
    if not check.stale:
        return LaunchGate("runner_image", OK, check.describe())
    if isinstance(check, InstalledImageCheck):
        return LaunchGate("runner_image", BLOCKED, installed_stale_message(check))
    return LaunchGate("runner_image", REBUILDS, check.describe())


def _scope_paths(intent: Mapping[str, Any]) -> tuple[str, ...]:
    scope = intent.get("scope")
    raw_paths = scope if isinstance(scope, list) else []
    return tuple(normalise_touch_path(scope_path(raw)) for raw in raw_paths if isinstance(raw, str))


def _reserved_paths_gate(intent: Mapping[str, Any]) -> LaunchGate:
    excluded = excluded_intent_entries(intent)
    refusals = [refusal for path in _scope_paths(intent) if (refusal := exclusion_refusal(path, excluded))]
    if refusals:
        return LaunchGate("reserved_paths", BLOCKED, "; ".join(refusals))
    return LaunchGate("reserved_paths", OK, "")


def _slug_length_gate(intent: Mapping[str, Any]) -> LaunchGate:
    length = len(str(intent.get("slug") or ""))
    if length > MAX_SLUG_LENGTH:
        return LaunchGate("slug_length", BLOCKED, f"slug is {length} characters; the limit is {MAX_SLUG_LENGTH}")
    return LaunchGate("slug_length", OK, "")


def _line_budget_gate(static_report: StaticLaunchReport) -> LaunchGate:
    over_budget = [error for error in static_report.errors if error.endswith("module budget")]
    if over_budget:
        return LaunchGate("line_budget", BLOCKED, "; ".join(over_budget))
    headroom = [warning for warning in static_report.warnings if "headroom" in warning]
    return LaunchGate("line_budget", OK, "; ".join(headroom))


def evaluate_launch_gates(
    intent: Mapping[str, Any],
    static_report: StaticLaunchReport,
    repo_root: str,
    agent: str | None,
    probes: GateProbes | None = None,
) -> tuple[LaunchGate, ...]:
    chosen = probes or GateProbes()
    return (
        _overlap_gate(intent, repo_root, chosen.overlap),
        _base_ci_gate(intent, repo_root, chosen.base_ci),
        _runner_image_gate(agent, chosen.image),
        _reserved_paths_gate(intent),
        _slug_length_gate(intent),
        _line_budget_gate(static_report),
    )
