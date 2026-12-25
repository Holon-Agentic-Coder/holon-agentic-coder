from __future__ import annotations

import os
from collections.abc import Iterable

from sandbox_executor.artefacts import ArtefactSection, ArtefactSpec
from sandbox_executor.review_command_words import LAUNCHERS, SCRIPT_RUNNERS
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
from sandbox_executor.review_full_suite_command import (
    PLAIN_FORM,
    READ_ONLY_GIT,
    READ_ONLY_PREFIXES,
    READ_ONLY_PROGRAMS,
    TEST_RUNNERS,
)
from sandbox_executor.review_request import ReviewRequest
from sandbox_executor.review_test_selection import ADDOPTS, PLAIN_FLAGS, PLAIN_VALUE_FLAGS
from sandbox_executor.scaffold import REVIEW_LOOP_TEMPLATE


def _listed(items: Iterable[str]) -> str:
    names = sorted(items)
    return ", ".join(f"`{name}`" for name in names)


FULL_SUITE_RULE = (
    "One allow rule decides every command you run. A read-only command passes: "
    f"{_listed(READ_ONLY_PROGRAMS)} (`rg` without `--pre`) or `git` with {_listed(READ_ONLY_GIT)}, also written "
    f"directly after {_listed(' '.join(prefix) for prefix in READ_ONLY_PREFIXES)}, unless it holds a command "
    "substitution or is piped into a command that is not read-only. A command that mentions no test runner or test "
    f"task passes. Any other command that mentions a test runner or test task ({_listed(TEST_RUNNERS)}, a `make` or "
    "`task` target starting with `test`, `npm`, `pnpm`, `yarn` or `bun test`) passes only in "
    f"the plain form `{PLAIN_FORM}`, with flags only from {_listed(PLAIN_FLAGS | PLAIN_VALUE_FLAGS)} (a redirection "
    "is not an argument); it must name a test file or node id, or a `-k` or `-m` selection that is not only "
    "exclusions (`not ...`), or be a help, version or collect-only call. Directories, globs and every other flag are "
    "not allowed. Everything else that mentions a test runner or task is refused, whatever the wrapper, and so is "
    "every other spelling of pytest (`py.test`, `python -m pytest`, a path to it, its `uvx` or `uv tool run` form) "
    "even with a selection. Of repeated `-k` or `-m` options only the last counts, and an empty one selects nothing. "
    f"A literal `{ADDOPTS}` given before the plain form, through `env` or by `export` earlier in the same command is "
    "read first, with the same flags; one that no later plain form in that command reads is refused. A shell, "
    "`eval` or `-c` script built from an expansion or read from a pipe is refused. A command whose program word, "
    f"also the word after {_listed(LAUNCHERS)}, is not written literally (a variable, a substitution or a glob) "
    f"cannot be judged and is refused, and so is running a script this turn wrote or edited, by "
    f"{_listed(SCRIPT_RUNNERS)} or by its own path. A refused command is handed back to you once with the reason "
    "and what to do about it; a second refusal rejects your turn."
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
    f"{FULL_SUITE_RULE} A scoped review whose recorded commands break this rule, or whose commands were not "
    "measured, is refused. Run a single named test only to confirm a suspected defect."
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
