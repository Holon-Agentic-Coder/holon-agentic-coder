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
    setup: doctor_setup.SetupReport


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


def _environment_section(fetch: local_llm_health.Fetcher | None) -> tuple[int, list[str], dict[str, Any]]:
    env_out = io.StringIO()
    try:
        env_code = report_budgets_and_envelope(fetch=fetch, out=env_out)
    # why: last resort; each section already isolates its own failures, and the doctor must still print a report.
    except Exception as exc:
        print(_doctor_section_failed("environment", exc), file=env_out)
        env_code = 1
    env_lines = env_out.getvalue().splitlines()
    warnings = [line for line in env_lines if line.startswith("WARNING: ")]
    return env_code, env_lines, {"ok": env_code == 0, "lines": env_lines, "warnings": warnings}


def _local_opt_in_finding(args: argparse.Namespace, agent_id: str | None) -> str | None:
    if not agent_id:
        return None
    return missing_local_opt_in_hint(normalise_agent_id(agent_id), args.model or env_value("HOLON_MODEL", ""))


def _resolve_runner_and_model(
    args: argparse.Namespace,
) -> tuple[Resolution | None, Resolution | None, doctor_setup.ResolutionOutcome, Exception | None]:
    try:
        # why: the text report prints both decisions, so resolver INFO logs would duplicate them.
        agent_res = resolve_agent_runner(args.agent, log=False)
        # why: a runner without a ticker cannot name a branch; reject it before the probe.
        ticker_for(agent_res.value)
    except (UnmappedAgentRunnerError, MissingAgentRunnerError, MissingTickerError) as exc:
        invalid = isinstance(exc, (UnmappedAgentRunnerError, MissingTickerError))
        outcome = doctor_setup.ResolutionOutcome(runner_error=str(exc), runner_invalid=invalid)
        return None, None, outcome, exc
    try:
        model_res = resolve_model(agent_res.value, args.model, log=False, validate=True)
    except MissingModelError as exc:
        provided_model = bool((args.model or "").strip() or env_value("HOLON_MODEL", "").strip())
        outcome = doctor_setup.ResolutionOutcome(
            runner=agent_res.value,
            model_error=str(exc),
            model_invalid=provided_model,
        )
        return agent_res, None, outcome, exc
    outcome = doctor_setup.ResolutionOutcome(runner=agent_res.value, model=model_res.value)
    return agent_res, model_res, outcome, None


def _emit_resolution_error(
    args: argparse.Namespace,
    agent_id: str | None,
    exc: Exception,
    sections: _DoctorSections,
) -> int:
    finding = _local_opt_in_finding(args, agent_id)
    if args.json:
        error_payload: dict[str, Any] = {"error": redact_cli_error(exc)}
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
        error_payload["setup"] = sections.setup.to_dict()
        print(json.dumps(error_payload, indent=2))
    else:
        print_encodable(f"Error: {redact_cli_error(exc)}", file=sys.stderr)
        if finding is not None:
            print_encodable(f"Error: {finding}", file=sys.stderr)
        setup_lines = doctor_setup.format_setup_lines(sections.setup)
        print_encodable("\n".join([*sections.env_lines, *sections.config_lines, *setup_lines]))
    return 1


def run_doctor(args: argparse.Namespace, fetch: local_llm_health.Fetcher | None = None) -> int:
    target_worktree = getattr(args, "target_worktree", ".")
    # why: accepted for a future worktree-scoped probe; unused today.
    del target_worktree

    env_code, env_lines, environment = _environment_section(fetch)
    configuration, config_lines = _configuration_section(args)
    agent_res, model_res, outcome, resolution_error = _resolve_runner_and_model(args)
    fix_error = doctor_setup.run_image_fix(outcome.runner) if getattr(args, "fix", False) else None
    setup_report = doctor_setup.collect_setup_report(outcome, fix_error=fix_error)
    sections = _DoctorSections(env_code, env_lines, environment, configuration, config_lines, setup_report)

    if resolution_error is not None or agent_res is None or model_res is None:
        agent_id = getattr(args, "agent", None) or (agent_res.value if agent_res is not None else None)
        assert resolution_error is not None
        return _emit_resolution_error(args, agent_id, resolution_error, sections)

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
            "setup": sections.setup.to_dict(),
        }
        print(json.dumps(payload, indent=2))
    else:
        # why: a strict terminal encoding must not crash the report on configuration text.
        print_encodable(agent_res.describe("Agent runner"))
        print_encodable(model_res.describe("Model"))
        print_encodable("\n".join(credential_source.credential_source_lines(sources)))
        print_encodable(result.format_report())
        setup_lines = doctor_setup.format_setup_lines(sections.setup)
        print_encodable("\n".join([*sections.env_lines, *sections.config_lines, *setup_lines]))
    return 0 if result.ok and sections.env_code == 0 and sections.setup.ok and not sections.setup.fix_error else 1
