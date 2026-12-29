from __future__ import annotations

import argparse

from sandbox_executor.agent_defaults import MissingAgentRunnerError, UnmappedAgentRunnerError, resolve_agent_runner
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.image_setup import EVERY_IMAGE, ImageSelection, build_selected_images

_AGENT_HELP = (
    "Agent runner whose image is built beside the base and orchestrator images "
    "(default: HOLON_AGENT, then the detected harness agent)."
)
_ALL_HELP = "Build the images of every runner. Needs no configured runner."


def add_image_selection_options(parser: argparse.ArgumentParser) -> None:
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--agent", default=None, help=_AGENT_HELP)
    selection.add_argument("--all", dest="all_images", action="store_true", help=_ALL_HELP)


def _selected_images(args: argparse.Namespace) -> ImageSelection:
    if args.all_images:
        return EVERY_IMAGE
    try:
        return ImageSelection(resolve_agent_runner(args.agent, log=False).value)
    except (MissingAgentRunnerError, UnmappedAgentRunnerError) as exc:
        raise CliRefusal(
            f"Error: {exc}\nName a supported runner with --agent or HOLON_AGENT, "
            "or build the images of every runner with --all."
        ) from exc


def run_image_build(args: argparse.Namespace) -> int:
    build_selected_images(_selected_images(args))
    return 0
