from __future__ import annotations

import argparse
from collections.abc import Sequence
from pathlib import Path

from sandbox_executor.benchmark.held_out_suite import run_held_out_suite
from sandbox_executor.benchmark.pass_at_1 import Clock, utc_clock, write_report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sandbox_executor.benchmark")
    parser.add_argument("--commit-sha", type=str, required=True)
    parser.add_argument("--out", type=Path, required=True)
    return parser


def main(argv: Sequence[str] | None = None, *, clock: Clock = utc_clock) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = run_held_out_suite(args.commit_sha, clock=clock)
    except ValueError as exc:
        parser.error(str(exc))
    write_report(report, args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
