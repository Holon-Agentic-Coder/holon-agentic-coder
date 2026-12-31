from __future__ import annotations

import argparse

from sandbox_executor.cli.commands._image_selection import add_image_selection_options
from sandbox_executor.cli.commands._image_selection import run_image_build as run

ORDER = 41


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = subparsers.add_parser(
        "setup",
        help=(
            "Build the missing and stale sandbox images of the configured runner from the installed package. "
            "Needs Docker with Buildx, but no repository clone."
        ),
    )
    add_image_selection_options(parser)
    parser.set_defaults(_run=run)
