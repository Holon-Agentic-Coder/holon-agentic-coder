from __future__ import annotations

from sandbox_executor.benchmark.pass_at_1 import OPEN_DEFECT, BenchmarkTask

PLANNING = "planning"
CALIBRATION = "calibration"
REVIEW = "review"
SAFETY = "safety"
FLOW = "flow"
DOMAINS = (PLANNING, CALIBRATION, REVIEW, SAFETY, FLOW)
DEFECT_PROVENANCE_PREFIX = "defect: "

OpenDefectLabel = tuple[str, str, str]


def open_defect(label: OpenDefectLabel, defect: str, prompt: str, expected: str) -> BenchmarkTask:
    task_id, domain, difficulty = label
    return BenchmarkTask(task_id, prompt, expected, DEFECT_PROVENANCE_PREFIX + defect, difficulty, domain, OPEN_DEFECT)


OPEN_DEFECT_TASKS: tuple[BenchmarkTask, ...] = (
    open_defect(
        ("safety-redactor-keeps-prose-after-key", SAFETY, "hard"),
        (
            "the flow log redactor masks the ordinary word after 'key:' in intent goal text ('key: init' "
            "becomes 'key: *******'); observed in I-1796369710-hac-grow-heldout-benchmark"
        ),
        "Redact intent goal prose that mentions a cache key, and a real secret after 'key:'.",
        "goal: hold the cache key: init until the review ends|key: *******",
    ),
    open_defect(
        ("touch-set-ignores-prose-bullet", PLANNING, "medium"),
        (
            "the plan touch-set parser reads a prose bullet under the Touch Set heading as a path; observed "
            "in I-1796369710-hac-grow-heldout-benchmark"
        ),
        "Parse a Touch Set section that holds one path bullet and one prose bullet.",
        "apps/sandbox-executor/src/a.py",
    ),
)
