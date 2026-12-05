from __future__ import annotations

from sandbox_executor.benchmark.pass_at_1 import OPEN_DEFECT, BenchmarkTask

PLANNING = "planning"
CALIBRATION = "calibration"
REVIEW = "review"
SAFETY = "safety"
FLOW = "flow"
DOMAINS = (PLANNING, CALIBRATION, REVIEW, SAFETY, FLOW)
DEFECT_PROVENANCE_PREFIX = "defect: "
OBSERVED_ON_MAIN = "observed on main in I-1796465368-hac-heldout-open-defects"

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
    open_defect(
        ("flow-context-resume-drops-overlap-override", FLOW, "medium"),
        (
            "FlowContext.from_dict keeps allow_overlap=True from the saved context, so an overlap override given "
            f"once is reloaded on every resume and copied into sub-intents; {OBSERVED_ON_MAIN}"
        ),
        "Reload a saved flow context that recorded an overlap override and read whether overlap is still allowed.",
        "False",
    ),
    open_defect(
        ("flow-ids-differ-across-parents", FLOW, "hard"),
        (
            "build_plan_id and build_execution_id return the same id for two different parents in the same second "
            f"(P-1796000000-CLA-CO5.5 and E-1796000000-CLA-CO5.5), so concurrent flows share an id; {OBSERVED_ON_MAIN}"
        ),
        "Build plan and execution ids for two different parent intents at the same second and compare them.",
        "plan_ids_differ=True;execution_ids_differ=True",
    ),
    open_defect(
        ("review-consensus-pending-ci-not-settled", REVIEW, "medium"),
        (
            "decide_consensus returns CHANGES_REQUESTED for three approving reviewers on a mergeable PR whose CI is "
            f"still pending, although nothing was requested; {OBSERVED_ON_MAIN}"
        ),
        "Decide review consensus for three approving reviewers while CI is pending, and tell if the verdict settles.",
        "False",
    ),
    open_defect(
        ("safety-harness-ref-in-constraints-flagged", SAFETY, "medium"),
        (
            "harness_reference_violations reports nothing for a harness task id in the constraints field, although "
            "it flags the same text in the goal and the whole payload is written to the intents ledger; "
            f"{OBSERVED_ON_MAIN}"
        ),
        "Check an intent payload whose constraints list cites a harness task id, and count the constraints findings.",
        "1",
    ),
    open_defect(
        ("touch-set-path-strips-bold-markup", PLANNING, "easy"),
        (
            "the plan touch-set parser keeps bold markup around a path ('**a/b.py**'), so the touch set names a "
            f"file that does not exist; {OBSERVED_ON_MAIN}"
        ),
        "Parse a Touch Set bullet whose path is written in bold.",
        "a/b.py",
    ),
    open_defect(
        ("touch-set-path-strips-trailing-colon", PLANNING, "easy"),
        (
            "the plan touch-set parser keeps the colon after a path ('a/b.py:'), so the touch set names a file "
            f"that does not exist; {OBSERVED_ON_MAIN}"
        ),
        "Parse a Touch Set bullet whose path is followed by a colon and a description.",
        "a/b.py",
    ),
    open_defect(
        ("touch-set-symbols-strip-backticks", PLANNING, "medium"),
        (
            "the plan touch-set parser keeps a backtick and the closing parenthesis on the last symbol ('g`)'), "
            f"so the symbol never matches; {OBSERVED_ON_MAIN}"
        ),
        "Parse a Touch Set bullet that lists two symbols in backticks.",
        "f,g",
    ),
)
