from __future__ import annotations

import argparse
from collections.abc import Sequence
from pathlib import Path

from sandbox_executor.benchmark.held_out_suite import HELD_OUT_TASKS, evaluate_held_out_task
from sandbox_executor.benchmark.pass_at_1 import Clock, run_pass_at_1, utc_now, write_report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sandbox_executor.benchmark")
    parser.add_argument("--commit-sha", type=str, required=True)
    parser.add_argument("--out", type=Path, required=True)
    return parser


def main(argv: Sequence[str] | None = None, *, clock: Clock = utc_now) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = run_pass_at_1(HELD_OUT_TASKS, evaluate_held_out_task, args.commit_sha, clock=clock)
    except ValueError as exc:
        parser.error(str(exc))
    write_report(report, args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
