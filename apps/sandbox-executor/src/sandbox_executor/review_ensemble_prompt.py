from __future__ import annotations

import os
from collections.abc import Iterable

from sandbox_executor.artefacts import ArtefactSection, ArtefactSpec
from sandbox_executor.review_ensemble_parallel import reviewer_prompt_suffix, shared_prompt_prefix
from sandbox_executor.review_ensemble_support import REVIEW_ROOT_REL
from sandbox_executor.review_ensemble_trailer import render_review_trailer
from sandbox_executor.review_ensemble_types import (
    TRAILER_CLOSE,
    TRAILER_OPEN,
    ParsedTrailer,
    ReviewCounts,
    ReviewerVerdict,
    ReviewFinding,
)
from sandbox_executor.review_full_suite_command import PYTEST_SPELLINGS, TEST_TASKS
from sandbox_executor.review_request import ReviewRequest
from sandbox_executor.review_scoped_guard import GUARD_PLUGIN, GUARDED_VARIABLES, SCOPED_TEST_FILE_LIMIT
from sandbox_executor.scaffold import REVIEW_LOOP_TEMPLATE


def _listed(items: Iterable[str]) -> str:
    names = sorted(items)
    return ", ".join(f"`{name}`" for name in names)


FULL_SUITE_RULE = (
    f"At most {SCOPED_TEST_FILE_LIMIT} distinct test files of this repository may run in one review turn, counted "
    "over every pytest run of the turn. A pytest guard enforces this inside pytest: before any test runs, it refuses "
    "a run that would take the turn over the limit, however pytest was started. To narrow a run, name the test files, "
    "or select with `-k` or `-m`. A plain full-suite command is refused: a pytest spelling "
    f"({_listed(PYTEST_SPELLINGS)}, `python -m pytest`, directly or through `uv run`) with no test file, node id or "
    f"selection, or a test task ({_listed(TEST_TASKS)}). Leave {_listed(('PYTHONPATH', *GUARDED_VARIABLES))} alone "
    f"and never pass `-p no:{GUARD_PLUGIN}`; a turn that removes the guard is refused. A refused turn is handed back "
    "to you once with the reason and what to do about it; a second refusal rejects your turn."
)

TEMPLATE_REL = "holon-config/prompts/review_loop.template.md"

REVIEW_REPORT_SPEC = ArtefactSpec(
    name="review report",
    sections=(
        ArtefactSection(
            f"the closing review trailer block (`{TRAILER_OPEN}` ... `{TRAILER_CLOSE}`) as the final lines",
            r"^<!--\s*/holon-review-trailer\s*-->$",
        ),
    ),
    size_floor=80,
)


def load_review_template(repo_dir: str) -> str:
    path = os.path.join(repo_dir, TEMPLATE_REL)
    if not os.path.isfile(path):
        return REVIEW_LOOP_TEMPLATE
    with open(path, encoding="utf-8") as handle:
        return handle.read()


_SCOPED_REVIEW_BOUNDS = (
    "SCOPED REVIEW BOUNDS (mandatory): judge only the change diff above and whether each finding under "
    '"Addressed findings" is resolved. Report every defect the diff introduces, at its real severity, also when no '
    "addressed finding mentions it. Read code outside the diff only to confirm or rule out a suspected defect in the "
    "diff. Never run the full test suite. "
    f"{FULL_SUITE_RULE} A scoped review whose commands were not measured is refused too. Run a single named test "
    "only to confirm a suspected defect."
)


def build_reviewer_prompt(template_text: str, request: ReviewRequest, report_rel: str) -> str:
    contract = reviewer_contract()
    if request.scoped_inputs is not None:
        contract = f"{_SCOPED_REVIEW_BOUNDS}\n\n{contract}"
    prefix = shared_prompt_prefix(template_text, request, contract)
    return f"{prefix}\n\n{reviewer_prompt_suffix(report_rel)}"


_REVIEWER_PROHIBITIONS = (
    "Write no file other than the report path. Make no GitHub write of any kind: no `gh pr review`, "
    "`gh pr comment`, `gh pr edit` or `gh api` call, and no merge or auto-merge. Append to no ledger under "
    "`holon-knowledge/ledger/`. Spawn no subagents, and write nothing under `tmp/review/` except the report path."
)


def reviewer_contract() -> str:
    clean = ParsedTrailer(ReviewerVerdict.APPROVED, ReviewCounts())
    finding = ReviewFinding("nit", "path/to/file.py", 12, "Short description of the issue and the fix.")
    changes = ParsedTrailer(ReviewerVerdict.CHANGES_REQUESTED, ReviewCounts(nit=1), (finding,))
    return (
        "REVIEWER TURN CONTRACT (mandatory): review only the change diff and change description above. "
        "The report must end with the review trailer block as its final lines: one JSON object between the two "
        "marker lines, with exactly the keys verdict (APPROVED or CHANGES_REQUESTED), critical, important and nit "
        "(non-negative integers) and findings (a list of objects with exactly the keys severity (critical, "
        "important or nit), file, line (an integer or null) and summary). Each count must equal the number of "
        "findings with that severity, and APPROVED requires every count to be zero. No key may appear twice in any "
        "object. For this turn the block supersedes the line-based on-disk trailer described above. Do not modify "
        "code, commit, push, run `gh pr merge` or enable auto-merge, and do not read any other file under "
        f"`{REVIEW_ROOT_REL}/`. {_REVIEWER_PROHIBITIONS} "
        "Never run, watch or wait on `gh pr checks`, a CI run or the full test suite to decide your vote, never "
        "activate a CI role, and raise no finding only because CI is pending, red or unmeasured; the flow engine "
        "gates CI after the reviewers return. This contract overrides any conflicting instruction in "
        f"the loop template above.\n\nFinal lines of a clean report:\n\n{render_review_trailer(clean)}\n\n"
        f"Final lines of a report with one finding:\n\n{render_review_trailer(changes)}\n\n"
        "When the report is complete, reply with one short confirmation line."
    )
