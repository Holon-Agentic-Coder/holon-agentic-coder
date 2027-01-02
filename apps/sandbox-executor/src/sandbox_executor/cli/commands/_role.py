from __future__ import annotations

import argparse
from typing import Any

from sandbox_executor import cli
from sandbox_executor.cli.commands._installed_image_setup import ensure_installed_images
from sandbox_executor.exit_errors import CliRefusal


def prepare_role_execution(args: argparse.Namespace) -> dict[str, Any]:
    try:
        agent_res, model_res = cli.resolve_runner_and_model(args.agent, args.model)
    except (cli.UnmappedAgentRunnerError, cli.MissingAgentRunnerError, cli.MissingModelError) as exc:
        raise CliRefusal(f"Error: {cli.redact_cli_error(exc)}") from exc
    args.agent, args.model = agent_res.value, model_res.value
    ensure_installed_images(args.agent, skip=bool(getattr(args, "skip_preflight", False)))
    preflight = cli.preflight_gate(args.agent, args.model, skip=args.skip_preflight)
    if preflight is not None and not preflight.ok:
        raise CliRefusal()
    return {
        "target_worktree": getattr(args, "target_worktree", None),
        "token_reduce": bool(getattr(args, "token_reduce", False)),
        "mitm_web": bool(getattr(args, "mitm_web", False)),
    }
