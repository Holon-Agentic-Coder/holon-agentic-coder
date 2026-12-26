from __future__ import annotations

import argparse

_CI_GATE = "Merge-request CI stays the full-suite gate."


def add_targeted_test_options(parser: argparse.ArgumentParser, run_only: str) -> None:
    parser.add_argument(
        "--targeted-execute-tests",
        action="store_true",
        default=False,
        help=(
            "Limit the tests the execute stage runs (pre-check, measurement, failure loop, codemod fast path and "
            "merge-conflict verification) to the tests the plan names plus the tests that import the changed "
            f"modules; the executor prompt asks for the same tests only. {_CI_GATE} {run_only}"
        ),
    )
    parser.add_argument(
        "--targeted-review-tests",
        action="store_true",
        default=False,
        help=(
            "Limit the tests every review iteration runs (resolver verification, review test gate, consolidated "
            "verification and merge-conflict verification) to the tests the findings name plus the tests that "
            f"import the changed modules; the resolver prompt asks for the same tests only. {_CI_GATE} {run_only}"
        ),
    )
