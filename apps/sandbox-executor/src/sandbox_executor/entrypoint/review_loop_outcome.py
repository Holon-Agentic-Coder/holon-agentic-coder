from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from sandbox_executor import workspace_mount
from sandbox_executor.entrypoint.review_loop_prepare import _print_review_summary, _write_json_result_file
from sandbox_executor.flow.review.verdict import review_loop_approved, review_summary_lines


def finish_review_loop(args: argparse.Namespace, loop_res: dict[str, Any]) -> None:
    _write_json_result_file(args.result_file, loop_res)
    _write_json_result_file(getattr(args, "host_result_file", None), loop_res)
    approved = review_loop_approved(loop_res)
    if args.json:
        print(json.dumps(loop_res, indent=2))
    else:
        approval_status = (
            ("awaiting_host_check" if workspace_mount.workspace_mounted() else "approved") if approved else None
        )
        _print_review_summary(
            args.target,
            args.max_iterations,
            loop_res,
            review_summary_lines(loop_res),
            approval_status=approval_status,
        )
    sys.exit(0 if approved else 1)
