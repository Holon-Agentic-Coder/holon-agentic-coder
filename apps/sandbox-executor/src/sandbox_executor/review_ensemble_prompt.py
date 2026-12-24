from __future__ import annotations

import os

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
from sandbox_executor.review_request import ReviewRequest
from sandbox_executor.scaffold import REVIEW_LOOP_TEMPLATE

FULL_SUITE_RULE = (
    "A test run counts as the full test suite unless it names a test file or a `::` node id, or selects tests with a "
    "`-k` or `-m` expression that is not only exclusions (`not ...`). A run with no test path, a directory path, "
    "`--deselect`, `--lf` or an exclusion-only `-k` or `-m` expression still counts, and so does any wrapped form of "
    "it (`uv run`, `uvx`, `npx`, `python -m`, `make test`, `task test`, `bash -c`, `env`, `timeout`, `xargs` and the "
    "like). A command whose `-c` script or test target cannot be determined (built from a `$` expansion or a "
    "backtick), or a shell or `python` reading its script from a pipe, is refused; a heredoc script is checked."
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
    "diff. Never run the full test suite (`uv run task test`, or `uv run pytest` without a test path). "
    f"{FULL_SUITE_RULE} A scoped review whose recorded commands break this rule is refused. Run a single named test "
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
