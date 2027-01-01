from __future__ import annotations

import argparse
import io
import json
import sys
from dataclasses import dataclass
from typing import Any

from sandbox_executor import config_env, credential_source, doctor_setup, local_llm_health
from sandbox_executor.agent_defaults import (
    MissingAgentRunnerError,
    MissingModelError,
    Resolution,
    UnmappedAgentRunnerError,
    available_models_for,
    normalise_agent_id,
    resolve_agent_runner,
    resolve_model,
)
from sandbox_executor.cli.doctor_env import _doctor_section_failed, report_budgets_and_envelope
from sandbox_executor.env_resolve import env_value
from sandbox_executor.launcher.messages import print_encodable, redact_cli_error
from sandbox_executor.naming import MissingTickerError, ticker_for
from sandbox_executor.preflight import resolve_timeout, run_preflight_probe
from sandbox_executor.preflight_local_opt_in import missing_local_opt_in_hint


@dataclass(frozen=True)
class _DoctorSections:
    env_code: int
    env_lines: list[str]
    environment: dict[str, Any]
    configuration: dict[str, Any]
    config_lines: list[str]


@dataclass(frozen=True)
class _DoctorResolution:
    agent_res: Resolution | None
    model_res: Resolution | None
    error: Exception | None
    setup_state: doctor_setup.ResolutionState


def _configuration_section(args: argparse.Namespace) -> tuple[dict[str, Any], list[str]]:
    from sandbox_executor import config_env_report

    config = config_env.current() or config_env.load_effective_config()
    flags = {"HOLON_AGENT": getattr(args, "agent", None), "HOLON_MODEL": getattr(args, "model", None)}
    config = config_env.with_cli_overrides(config, {key: value for key, value in flags.items() if value})
    rows = config_env_report.setting_rows(config)
    return (
        config_env_report.configuration_payload(config, rows=rows),
        config_env_report.format_config_report(config, rows=rows),
    )


def _local_opt_in_finding(args: argparse.Namespace, agent_id: str | None) -> str | None:
    if not agent_id:
        return None
    return missing_local_opt_in_hint(normalise_agent_id(agent_id), args.model or env_value("HOLON_MODEL", ""))


def _collect_sections(args: argparse.Namespace, fetch: local_llm_health.Fetcher | None) -> _DoctorSections:
    env_out = io.StringIO()
    try:
        env_code = report_budgets_and_envelope(fetch=fetch, out=env_out)
    # why: last resort; each section already isolates its own failures, and the doctor must still print a report.
    except Exception as exc:
        print(_doctor_section_failed("environment", exc), file=env_out)
        env_code = 1
    env_lines = env_out.getvalue().splitlines()
    warnings = [line for line in env_lines if line.startswith("WARNING: ")]
    environment = {"ok": env_code == 0, "lines": env_lines, "warnings": warnings}
    configuration, config_lines = _configuration_section(args)
    return _DoctorSections(env_code, env_lines, environment, configuration, config_lines)


def _resolve_runner_and_model(args: argparse.Namespace) -> _DoctorResolution:
    try:
        # why: the text report prints both decisions, so resolver INFO logs would duplicate them.
        agent_res = resolve_agent_runner(args.agent, log=False)
        # why: a runner without a ticker cannot name a branch; reject it before the probe.
        ticker_for(agent_res.value)
    except (UnmappedAgentRunnerError, MissingAgentRunnerError, MissingTickerError) as exc:
        state = doctor_setup.ResolutionState(
            runner_error=str(exc),
            runner_invalid=not isinstance(exc, MissingAgentRunnerError),
        )
        return _DoctorResolution(None, None, exc, state)
    try:
        model_res = resolve_model(agent_res.value, args.model, log=False, validate=True)
    except MissingModelError as exc:
        model_provided = bool((args.model or "").strip() or (env_value("HOLON_MODEL", "") or "").strip())
        state = doctor_setup.ResolutionState(
            runner=agent_res.value,
            model_error=str(exc),
            model_invalid=model_provided,
        )
        return _DoctorResolution(agent_res, None, exc, state)
    state = doctor_setup.ResolutionState(runner=agent_res.value, model=model_res.value)
    return _DoctorResolution(agent_res, model_res, None, state)


def _emit_resolution_error(
    args: argparse.Namespace,
    resolution: _DoctorResolution,
    sections: _DoctorSections,
    setup_report: doctor_setup.SetupReport,
) -> int:
    agent_id = getattr(args, "agent", None) or (resolution.agent_res.value if resolution.agent_res else None)
    finding = _local_opt_in_finding(args, agent_id)
    if args.json:
        error_payload: dict[str, Any] = {"error": redact_cli_error(resolution.error)}
        if agent_id:
            norm_a = normalise_agent_id(agent_id)
            avail = available_models_for(norm_a)
            if avail:
                error_payload["available_models"] = avail
                error_payload["hint"] = (
                    f"Run 'holon models --agent {norm_a}' to inspect supported models and effort levels."
                )
        if finding is not None:
            error_payload["local_opt_in"] = finding
        error_payload["environment"] = sections.environment
        error_payload["configuration"] = sections.configuration
        error_payload["setup"] = setup_report.to_dict()
        print(json.dumps(error_payload, indent=2))
    else:
        print_encodable(f"Error: {redact_cli_error(resolution.error)}", file=sys.stderr)
        if finding is not None:
            print_encodable(f"Error: {finding}", file=sys.stderr)
        setup_lines = doctor_setup.format_setup_lines(setup_report)
        print_encodable("\n".join([*sections.env_lines, *sections.config_lines, *setup_lines]))
    return 1


def _emit_resolved_report(
    args: argparse.Namespace,
    resolution: _DoctorResolution,
    sections: _DoctorSections,
    setup_report: doctor_setup.SetupReport,
) -> int:
    assert resolution.agent_res is not None
    assert resolution.model_res is not None
    agent_res = resolution.agent_res
    model_res = resolution.model_res
    sources = credential_source.credential_sources(agent_res.value)
    result = run_preflight_probe(agent_res.value, model_res.value, timeout=resolve_timeout(args.timeout))
    if args.json:
        payload = {
            "agent": {"value": agent_res.value, "source": agent_res.source, "reason": agent_res.reason},
            "model": {"value": model_res.value, "source": model_res.source, "reason": model_res.reason},
            "credentials": sources,
            "preflight": result.to_dict(),
            "environment": sections.environment,
            "configuration": sections.configuration,
            "setup": setup_report.to_dict(),
        }
        print(json.dumps(payload, indent=2))
    else:
        # why: a strict terminal encoding must not crash the report on configuration text.
        print_encodable(agent_res.describe("Agent runner"))
        print_encodable(model_res.describe("Model"))
        print_encodable("\n".join(credential_source.credential_source_lines(sources)))
        print_encodable(result.format_report())
        setup_lines = doctor_setup.format_setup_lines(setup_report)
        print_encodable("\n".join([*sections.env_lines, *sections.config_lines, *setup_lines]))
    return 0 if result.ok and sections.env_code == 0 and setup_report.ok else 1


def run_doctor(args: argparse.Namespace, fetch: local_llm_health.Fetcher | None = None) -> int:
    target_worktree = getattr(args, "target_worktree", ".")
    # why: accepted for a future worktree-scoped probe; unused today.
    del target_worktree

    sections = _collect_sections(args, fetch)
    resolution = _resolve_runner_and_model(args)
    fix_error = doctor_setup.run_image_fix(resolution.setup_state.runner) if getattr(args, "fix", False) else None
    setup_report = doctor_setup.collect_setup_report(resolution.setup_state, fix_error=fix_error)
    if resolution.error is not None:
        return _emit_resolution_error(args, resolution, sections, setup_report)
    return _emit_resolved_report(args, resolution, sections, setup_report)
