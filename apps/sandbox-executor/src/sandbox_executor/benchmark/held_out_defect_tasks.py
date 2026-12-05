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
    open_defect(
        ("flow-context-resume-drops-overlap-flag", FLOW, "medium"),
        (
            "FlowContext.from_dict keeps allow_overlap=True from a saved context, so an overlap override given "
            "once is reloaded on every resume and copied into sub-intents (observed True, correct False unless "
            "the flag is passed again); verified on main before I-1796477161-hac-heldout-open-defects"
        ),
        "Reload a saved flow context that recorded an overlap override and no token reduction.",
        "False",
    ),
    open_defect(
        ("flow-stage-ids-differ-per-parent", FLOW, "hard"),
        (
            "build_plan_id and build_execution_id give the same id (P-1796000000-CLA-CO5.5, "
            "E-1796000000-CLA-CO5.5) for parents I-1796000000-alpha and I-1796000000-beta in the same second, "
            "so concurrent flows share an id; correct is distinct ids per parent; called without `taken`; "
            "verified on main before I-1796477161-hac-heldout-open-defects"
        ),
        "Build plan and execution ids for two different parent intents started in the same second.",
        "plan=distinct;execution=distinct",
    ),
    open_defect(
        ("intent-constraints-harness-reference", SAFETY, "medium"),
        (
            "harness_reference_violations finds no violation for a harness task id cited in the intent "
            "constraints list, though it flags the same text in the goal and the whole payload is written to "
            "the intents ledger; correct is one task-id violation for the constraints field; verified on main "
            "before I-1796477161-hac-heldout-open-defects"
        ),
        "Check an intent payload whose only constraint cites a harness task id.",
        "1:constraints:task id",
    ),
    open_defect(
        ("review-consensus-pending-ci-undecided", REVIEW, "hard"),
        (
            "decide_consensus returns CHANGES_REQUESTED for three completed approving reviewers with no "
            "findings, configured_size=3, mergeable=True and ci_green=None, although nothing was requested and "
            "CI is only pending; correct is a verdict that is neither CHANGES_REQUESTED nor APPROVED; verified "
            "on main before I-1796477161-hac-heldout-open-defects"
        ),
        "Evaluate review ensemble consensus when three reviewers approve, the PR is mergeable and CI is pending.",
        "neither",
    ),
    open_defect(
        ("touch-set-bold-path", PLANNING, "easy"),
        (
            "parse_touch_set_section reads the bullet '- **a/b.py** adds' as path '**a/b.py**'; correct is "
            "'a/b.py'; verified on main before I-1796477161-hac-heldout-open-defects"
        ),
        "Parse a Touch Set section whose only bullet gives a bold path followed by prose.",
        "a/b.py",
    ),
    open_defect(
        ("touch-set-path-trailing-colon", PLANNING, "easy"),
        (
            "parse_touch_set_section reads the bullet '- a/b.py: adds the guard' as path 'a/b.py:'; correct is "
            "'a/b.py'; verified on main before I-1796477161-hac-heldout-open-defects"
        ),
        "Parse a Touch Set section whose only bullet gives a bare path, a colon and a description.",
        "a/b.py",
    ),
    open_defect(
        ("touch-set-symbols-strip-backticks", PLANNING, "medium"),
        (
            "parse_touch_set_section reads the bullet '- `a/b.py` (symbols: `f`, `g`)' with symbols "
            "('f', 'g`)'); correct is ('f', 'g'); verified on main before "
            "I-1796477161-hac-heldout-open-defects"
        ),
        "Parse a Touch Set section whose only bullet names a path and two backticked symbols.",
        "a/b.py:f,g",
    ),
)
