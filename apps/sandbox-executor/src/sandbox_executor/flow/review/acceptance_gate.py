from __future__ import annotations

import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from itertools import pairwise
from pathlib import Path

from sandbox_executor.execution_notes_format import own_execution_notes_for_branch
from sandbox_executor.flow.context import FlowContext

_SECTION_HEADING = re.compile(r"^\s*#{1,6}\s+(?=\S)(?=.*\b(?:acceptance|verification)\b)", re.IGNORECASE)
_UNCHECKED_BOX = re.compile(r"^\s*[-*]\s+\[\s\]\s*(.*)$")
_CHECKED_BOX = re.compile(r"^\s*[-*]\s+\[[xX]\]")
_UNMET_PHRASING = re.compile(
    r"\b(?:not met|unmet|missed|failed|did not meet|fell short of|not the required)\b", re.IGNORECASE
)
_CRITERION_CUE = re.compile(r"\b(?:acceptance|criteri\w*|require\w*|threshold|coverage|selection)\b", re.IGNORECASE)
# why: notes report failing tests as "9 failed", "12 tests failed" or "Tests failed: 5"; all three must count.
_FAILURE_COUNT = re.compile(r"\b(?:(\d+)\s+(?:tests?\s+)?failed\b|(?:tests?\s+)?failed:\s*(\d+)\b)", re.IGNORECASE)
_TEST_CUE = re.compile(r"\b(?:tests?|unit|selection|pass(?:es|ed)?)\b", re.IGNORECASE)
_COUNT_NUMBER = r"(\d{1,3}(?:,\d{3})+|\d+)"
_RUN_COUNT = re.compile(
    rf"\b(?:{_COUNT_NUMBER}\s+(?:tests?\s+)?(passed|failed|skipped|deselected|errors?)\b"
    rf"|(?:tests?\s+)?failed:\s*{_COUNT_NUMBER}\b)",
    re.IGNORECASE,
)
_FIRST_RESULT_COUNT = re.compile(rf"\b{_COUNT_NUMBER}\s+(?:tests?\s+)?(?:passed|failed|skipped)\b", re.IGNORECASE)
_NEUTRAL_COUNT_FORM = re.compile(rf"\b{_COUNT_NUMBER}\s+(?:tests?\s+)?(?:skipped|deselected)\b", re.IGNORECASE)
_RUN_LABEL = re.compile(r"\brun\s+(\d+)\b", re.IGNORECASE)
_COMPLETE_SUITE_COMMAND = re.compile(r"uv run task test(?![\w-])")
_PYTEST_COMMAND = re.compile(r"uv run pytest(?![\w-])")
_COMPLETE_SUITE_HEADINGS = frozenset({"complete suite", "full suite", "complete test suite", "full test suite"})
_GAP_WORDS = frozenset(
    {"run", "step", "exit", "code", "status", "on", "the", "fixed", "final", "commit", "tree", "full", "unit"}
    | {"complete", "suite", "once", "gives", "n", "auto", "dist", "worksteal"}
)
_COMMIT_HASH = re.compile(r"[0-9a-f]{7,40}")
_WORD = re.compile(r"\w+")
_NEGATION = re.compile(
    r"\b(?:not|never|no|none|nor|neither|without|skip|skips|skipped|skipping|instead|omit|omits|omitted|unable"
    r"|cannot|\w+n['\u2019]t)\b",
    re.IGNORECASE,
)
_TEST_MODULE = re.compile(r"test_\w*\.py")
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
_TARGET = re.compile(r"(?!-)(?:\S*\.py(?:::\S+)?|\S*/\S*)")
_FILTER_OPTIONS = ("-k", "-m", "--deselect", "--ignore")
# why: a failed-only or stepwise rerun passes a subset of a module, so it filters tests like -k does.
_FILTER_PREFIXES = (*_FILTER_OPTIONS, "--lf", "--last-failed", "--sw", "--stepwise")
_PATH_MENTION = re.compile(r"[\w./-]*(?:\.py\b|\btests?\w*/)[\w./-]*")
_VALUE_OPTIONS = frozenset({*_FILTER_OPTIONS, "--ignore-glob", "-n", "-p", "-c", "-o", "-W", "--tb", "--maxfail"})
# why: outside a code span the line goes on in prose, so only leading options and whole path tokens are the command.
_LEADING_ARGUMENTS = re.compile(
    r"((?:\s+(?:-[\w-]+(?:=\S+|\s+(?!-)[^\s/:,)]+(?![^\s:,)]))?|[^\s:,)]*(?:/|\.py)[^\s:,)]*))*).*"
)
_FENCE = "```"
REPORTED_FAILURE_PREFIX = "reported test failures: "
_LIST_ITEM_START = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")


@dataclass(frozen=True)
class AcceptanceGateResult:
    passed: bool
    blockers: tuple[str, ...]
    checked_criteria: int
    notes_path: str | None


def _acceptance_criteria_of(context: FlowContext) -> list[str]:
    criteria = (context.intent_data or {}).get("acceptance_criteria")
    return [str(item).strip() for item in criteria if str(item).strip()] if isinstance(criteria, list) else []


def resolve_execution_notes_path(context: FlowContext, repo_dir: str) -> str | None:
    branch = (context.execution_branch or "").strip()
    notes_rel = own_execution_notes_for_branch(branch) if branch else None
    if notes_rel is None:
        return None
    try:
        exists = (Path(repo_dir) / notes_rel).is_file()
    except OSError:
        # why: review fails open on unreadable paths so a notes IO error can never crash Stage 4.
        return None
    return notes_rel if exists else None


def _acceptance_section_lines(notes_text: str) -> list[str]:
    lines: list[str] = []
    inside = False
    for line in notes_text.splitlines():
        if line.lstrip().startswith("#"):
            inside = bool(_SECTION_HEADING.match(line))
        if inside:
            lines.append(line)
    return lines


def _line_reports_unmet(line: str) -> bool:
    # why: bare "N failed" counts belong to the test-criterion-gated form, so the phrasing scan ignores them
    without_failure_counts = _FAILURE_COUNT.sub("", line)
    return bool(_UNMET_PHRASING.search(without_failure_counts)) and bool(_CRITERION_CUE.search(line))


def _unchecked_box_blockers(notes_text: str) -> list[str]:
    blockers: list[str] = []
    for line in _acceptance_section_lines(notes_text):
        item = _UNCHECKED_BOX.match(line)
        if item:
            blockers.append(f"unchecked acceptance checklist item: {item.group(1).strip() or 'unnamed item'}")
    return blockers


def _unmet_phrasing_blockers(notes_text: str) -> list[str]:
    return [
        f"acceptance evidence of an unmet criterion: {line.strip()}"
        for line in notes_text.splitlines()
        if _line_reports_unmet(line)
    ]


@dataclass(frozen=True)
class _NoteBlock:
    text: str
    kind: str
    heading: str


@dataclass
class _NoteBlockReader:
    blocks: list[_NoteBlock] = field(default_factory=list)
    heading: str = ""
    open_lines: list[str] | None = None
    open_kind: str = ""
    inside_fence: bool = False

    def close_block(self) -> None:
        if self.open_lines:
            self.blocks.append(_NoteBlock("\n".join(self.open_lines), self.open_kind, self.heading))
        self.open_lines = None

    def read_fence_line(self, line: str) -> None:
        if self.open_lines is not None:
            self.open_lines.append(line)
        if line.strip().startswith(_FENCE):
            self.inside_fence = False
            self.close_block()

    def read(self, line: str) -> None:
        if self.inside_fence:
            self.read_fence_line(line)
            return
        kind = _block_kind_of(line, continues_open_block=self.open_lines is not None)
        if kind == "continuation" and self.open_lines is not None:
            self.open_lines.append(line)
            return
        self.close_block()
        if kind == "blank":
            return
        self.open_lines, self.open_kind = [line], kind
        self.inside_fence = kind == "fence"
        if kind in {"heading", "row"}:
            self.close_block()
        if kind == "heading":
            self.heading = line.strip().lstrip("#").strip()


def _block_kind_of(line: str, *, continues_open_block: bool) -> str:
    stripped = line.strip()
    if not stripped:
        return "blank"
    if stripped.startswith(_FENCE):
        return "fence"
    if stripped.startswith(("#", "|")):
        return "heading" if stripped.startswith("#") else "row"
    if _LIST_ITEM_START.match(line):
        return "item"
    return "continuation" if continues_open_block else "paragraph"


def _note_blocks(notes_text: str) -> list[_NoteBlock]:
    reader = _NoteBlockReader()
    for line in notes_text.splitlines():
        reader.read(line)
    reader.close_block()
    return reader.blocks


def _run_texts(block_text: str) -> list[str]:
    labels = list(_RUN_LABEL.finditer(block_text))
    numbers = [int(label.group(1)) for label in labels]
    if not any(number + 1 in numbers[index + 1 :] for index, number in enumerate(numbers)):
        return [block_text]
    cuts = [0, *(label.start() for label in labels[1:]), len(block_text)]
    return [block_text[start:end] for start, end in pairwise(cuts)]


def _count_totals(run_text: str) -> Counter[str]:
    totals: Counter[str] = Counter()
    for count in _RUN_COUNT.finditer(run_text):
        number, kind = (count.group(3), "failed") if count.group(3) else (count.group(1), count.group(2).lower())
        totals[kind.removesuffix("s")] += int(number.replace(",", ""))
    return totals


@dataclass(frozen=True)
class _Commands:
    complete_suite: bool
    pytest_arguments: tuple[tuple[str, ...], ...]

    @property
    def named(self) -> bool:
        return self.complete_suite or bool(self.pytest_arguments)


def _pytest_arguments_after(text: str, command_end: int) -> tuple[str, ...]:
    rest_of_line = text[command_end:].split("\n", 1)[0]
    inside_code_span = text[text.rfind("\n", 0, command_end) + 1 : command_end].count("`") % 2 == 1
    arguments = rest_of_line.split("`", 1)[0] if inside_code_span else _LEADING_ARGUMENTS.sub(r"\1", rest_of_line, 1)
    return tuple(arguments.split())


def _commands_in(run_text: str) -> _Commands:
    pytest_arguments = tuple(
        _pytest_arguments_after(run_text, command.end()) for command in _PYTEST_COMMAND.finditer(run_text)
    )
    return _Commands(bool(_COMPLETE_SUITE_COMMAND.search(run_text)), pytest_arguments)


def _complete_suite_result_follows_directly(run_text: str) -> bool:
    for command in _COMPLETE_SUITE_COMMAND.finditer(run_text):
        first_count = _FIRST_RESULT_COUNT.search(run_text, command.end())
        gap = run_text[command.end() : first_count.start()] if first_count else ""
        gap_words = [token.lower() for token in _WORD.findall(gap)]
        if first_count and all(w.isdigit() or w in _GAP_WORDS or _COMMIT_HASH.fullmatch(w) for w in gap_words):
            return True
    return False


def _reads_as_strict_complete_pass(run_text: str, block: _NoteBlock) -> bool:
    sentences = [sentence for sentence in _SENTENCE_END.split(run_text) if _COMPLETE_SUITE_COMMAND.search(sentence)]
    units = [block.text] if block.kind in {"item", "row", "heading"} else sentences
    negated = any(_NEGATION.search(_NEUTRAL_COUNT_FORM.sub("", unit)) or _TEST_MODULE.search(unit) for unit in units)
    alone = not _PYTEST_COMMAND.search(run_text)
    return bool(units) and not negated and alone and _complete_suite_result_follows_directly(run_text)


@dataclass(frozen=True)
class _Run:
    failed: int
    complete_suite: bool
    targets: frozenset[str] | None
    clears_covered_targets: bool
    clears_everything: bool


def _targets_of(commands: _Commands, run_text: str, *, failed: bool) -> frozenset[str] | None:
    pairs = [pair for argument_list in commands.pytest_arguments for pair in pairwise(["", *argument_list])]
    targets = frozenset(token for before, token in pairs if before not in _VALUE_OPTIONS and _TARGET.fullmatch(token))
    # why: a test path the command parser missed may have failed too, so the failure's scope becomes unknown.
    paths = {target.split("::", 1)[0].rstrip("/") for target in targets}
    mentions = {mention.rstrip("./") for mention in _PATH_MENTION.findall(run_text)} if failed else set()
    known = all(any(path == m or path.endswith(f"/{m}") for path in paths) for m in mentions if m)
    return targets if targets and known else None


def _filters_tests(commands: _Commands, totals: Counter[str]) -> bool:
    arguments = [argument for argument_list in commands.pytest_arguments for argument in argument_list]
    return totals["deselected"] > 0 or any(argument.startswith(_FILTER_PREFIXES) for argument in arguments)


def _run_of(run_text: str, block: _NoteBlock, commands: _Commands) -> _Run:
    totals = _count_totals(run_text)
    passing = totals["failed"] == 0 and totals["error"] == 0 and totals["passed"] > 0
    under_complete_heading = not commands.named and block.heading.lower() in _COMPLETE_SUITE_HEADINGS
    complete_suite = commands.complete_suite or under_complete_heading
    targets = _targets_of(commands, run_text, failed=totals["failed"] > 0)
    single_pytest = len(set(commands.pytest_arguments)) == 1
    unfiltered = not _filters_tests(commands, totals)
    return _Run(
        failed=totals["failed"],
        complete_suite=complete_suite,
        targets=targets,
        clears_covered_targets=passing and not complete_suite and bool(targets) and single_pytest and unfiltered,
        clears_everything=passing and _reads_as_strict_complete_pass(run_text, block),
    )


def _runs_of_block(block: _NoteBlock) -> list[_Run]:
    runs: list[_Run] = []
    inherited = _Commands(complete_suite=False, pytest_arguments=())
    for run_text in _run_texts(block.text):
        own = _commands_in(run_text)
        inherited = own if own.named else inherited
        runs.append(_run_of(run_text, block, inherited))
    return runs


def _covers(passing: _Run, failure: _Run) -> bool:
    if failure.complete_suite or failure.targets is None or passing.targets is None:
        return False
    return all(target.split("::", 1)[0] in passing.targets or target in passing.targets for target in failure.targets)


def _outstanding_failures(notes_text: str) -> list[_Run]:
    outstanding: list[_Run] = []
    # why: notes list runs in the order they ran, so only a later run can clear an earlier failure.
    for run in (run for block in _note_blocks(notes_text) for run in _runs_of_block(block)):
        if run.failed > 0:
            outstanding.append(run)
        elif run.clears_everything:
            outstanding = []
        elif run.clears_covered_targets:
            outstanding = [failure for failure in outstanding if not _covers(run, failure)]
    return outstanding


def _reported_failure_blockers(criteria: Sequence[str], notes_text: str) -> list[str]:
    if not any(_TEST_CUE.search(criterion) for criterion in criteria):
        return []
    return [f"{REPORTED_FAILURE_PREFIX}{failure.failed} failed" for failure in _outstanding_failures(notes_text)]


def evaluate_acceptance_notes(acceptance_criteria: Sequence[str], notes_text: str) -> AcceptanceGateResult:
    criteria = [str(text).strip() for text in acceptance_criteria if str(text).strip()]
    if not criteria:
        return AcceptanceGateResult(passed=True, blockers=(), checked_criteria=0, notes_path=None)
    blockers = [
        *_unchecked_box_blockers(notes_text),
        *_unmet_phrasing_blockers(notes_text),
        *_reported_failure_blockers(criteria, notes_text),
    ]
    unique = tuple(dict.fromkeys(blockers))
    checked = sum(1 for line in _acceptance_section_lines(notes_text) if _CHECKED_BOX.match(line))
    return AcceptanceGateResult(passed=not unique, blockers=unique, checked_criteria=checked, notes_path=None)


def acceptance_gate_blockers(context: FlowContext, repo_dir: str) -> tuple[str, ...]:
    criteria = _acceptance_criteria_of(context)
    notes_rel = resolve_execution_notes_path(context, repo_dir)
    if not criteria or notes_rel is None:
        return ()
    try:
        notes_text = (Path(repo_dir) / notes_rel).read_text(encoding="utf-8", errors="replace")
    except OSError:
        # why: notes that cannot be read are treated as not yet written, keeping review fail-open.
        return ()
    return evaluate_acceptance_notes(criteria, notes_text).blockers
