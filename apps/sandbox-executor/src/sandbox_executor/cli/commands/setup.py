from __future__ import annotations

import argparse

from sandbox_executor.cli.commands._image_selection import add_image_selection_options, run_image_build
from sandbox_executor.setup_guided import run_guided_setup

ORDER = 41


def run(args: argparse.Namespace) -> int:
    if not args.all_images:
        run_guided_setup(explicit_agent=args.agent)
    return run_image_build(args)


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = subparsers.add_parser(
        "setup",
        help=(
            "Configure required credentials and build the missing and stale sandbox images of the configured runner "
            "from the installed package. Needs Docker with Buildx, but no repository clone."
        ),
    )
    add_image_selection_options(parser)
    parser.set_defaults(_run=run)
