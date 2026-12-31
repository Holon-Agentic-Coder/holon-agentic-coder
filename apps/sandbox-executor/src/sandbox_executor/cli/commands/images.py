from __future__ import annotations

import argparse

from sandbox_executor.cli.commands._image_selection import add_image_selection_options, run_image_build
from sandbox_executor.image_setup import read_image_statuses

ORDER = 42


def _run_status() -> int:
    for status in read_image_statuses():
        reason = f"  ({status.reason})" if status.reason else ""
        print(f"{status.image}  {status.state}{reason}")
    return 0


def run(args: argparse.Namespace) -> int:
    if args.images_action == "status":
        return _run_status()
    return run_image_build(args)


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = subparsers.add_parser("images", help="Build the sandbox images or show which are missing or stale.")
    parser.set_defaults(_run=run)
    actions = parser.add_subparsers(dest="images_action", required=True)
    build_parser = actions.add_parser("build", help="Build the missing and stale images, as 'holon setup' does.")
    add_image_selection_options(build_parser)
    actions.add_parser("status", help="List every image as present, missing or stale. Builds nothing.")
