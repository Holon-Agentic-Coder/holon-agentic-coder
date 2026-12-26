from __future__ import annotations

import argparse


def add_background_measurement_option(parser: argparse.ArgumentParser, run_only: str) -> None:
    parser.add_argument(
        "--background-test-measurement",
        action="store_true",
        default=False,
        help=(
            "Run the execute stage's full test suite in the background while the first reviewers work, on a "
            "temporary checkout of the tested commit; its result still gates the pull request. Ignored with a "
            f"targeted test switch, in a dry run and in a decomposed child flow. {run_only}"
        ),
    )
