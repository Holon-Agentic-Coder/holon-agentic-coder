from __future__ import annotations

import argparse

_CI_GATE = "Merge-request CI stays the full-suite gate."
_RESUME_KEEPS = "A resume keeps the checkpointed mode unless a switch overrides it."


def add_targeted_test_options(parser: argparse.ArgumentParser, _run_only: str = "") -> None:
    execute_group = parser.add_mutually_exclusive_group()
    execute_group.add_argument(
        "--targeted-execute-tests",
        action="store_true",
        default=None,
        dest="targeted_execute_tests",
        help=(
            "Run only the tests the plan names plus the tests that import the changed modules during the execute "
            f"stage (default). {_CI_GATE} {_RESUME_KEEPS}"
        ),
    )
    execute_group.add_argument(
        "--full-execute-tests",
        action="store_false",
        default=argparse.SUPPRESS,
        dest="targeted_execute_tests",
        help=(
            "Run the complete test suite during the execute stage instead of the default targeted selection. "
            f"{_RESUME_KEEPS}"
        ),
    )
    review_group = parser.add_mutually_exclusive_group()
    review_group.add_argument(
        "--targeted-review-tests",
        action="store_true",
        default=None,
        dest="targeted_review_tests",
        help=(
            "Run only the tests the findings name plus the tests that import the changed modules during the review "
            f"stage (default). {_CI_GATE} {_RESUME_KEEPS}"
        ),
    )
    review_group.add_argument(
        "--full-review-tests",
        action="store_false",
        default=argparse.SUPPRESS,
        dest="targeted_review_tests",
        help=(
            "Run the complete test suite during the review stage instead of the default targeted selection. "
            f"{_RESUME_KEEPS}"
        ),
    )
