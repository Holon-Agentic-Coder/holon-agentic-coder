from __future__ import annotations

import argparse
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from sandbox_executor.flow.github.issues import GitHubIssues, load_open_issue
from sandbox_executor.issue_assumptions import issue_assumption_fields
from sandbox_executor.issue_blockers import load_open_blockers
from sandbox_executor.issue_intent import IssueIntentError, intent_from_issue
from sandbox_executor.issue_scope import infer_scope, scope_fields, tracked_paths
from sandbox_executor.issue_test_scope import scoped_test_files
from sandbox_executor.orchestration.issue_coverage import _FENCE_RE, _LIST_ITEM_RE, _closes_fence
from sandbox_executor.orchestration.slot_model_jobs import JOB_DRAFT_INTENT, JOB_VERIFY_ACCEPTANCE
from sandbox_executor.slot_acceptance_verify import AcceptanceVerificationError, verify_and_promote_acceptance
from sandbox_executor.slot_coverage_record import coverage_record

SELF_EXPLAINING_SENTENCE = (
    "Code must be self-explaining: no docstrings, no explanatory comments; "
    "the only allowed comment is a # why: comment recording a reason the code cannot show."
)
DRAFT_TARGET_BRANCH = "main"
_SLUG_MAX_LENGTH = 32
_DRAFT_PATH_COUNT = 2
_TRAILING_ISSUE_NUMBER = re.compile(r"(\d+)$")
_CARD_ISSUE_NUMBER = re.compile(r"[1-9][0-9]*")
_PLUS_ITEM = re.compile(r"^\s*\+\s+\[(?P<mark>[ xX])\]\s*(?P<text>.*)$")
# why: a bare list marker takes its content from the next line, so a box can begin a line without a marker
_BARE_BOX = re.compile(r"^\[(?P<mark> )\](?P<text>(?:\s.*)?)$")
_OUTER_MARKERS = re.compile(r"^[\s>]*(?:(?:[-*+]|\d+[.)])\s[\s>]*(?=(?:[-*+]|\d+[.)])\s))*")
_LINE_ENDING = re.compile(r"\r\n|\r|\n")
_LIST_MARKER = re.compile(r"^ {0,3}(?:[-*+]|\d{1,9}[.)])(?: {1,4}(?! )| |$)")
_PARAGRAPH_TEXT_MARKER = re.compile(r"^ {0,3}(?:(?:[-*+]|\d+[.)])$|(?!0*1[.)])\d)")
_THEMATIC_BREAK = re.compile(r"^ {0,3}([-*_])(?: *\1){2,}$")
_HEADING_QUOTE_OR_HTML = re.compile(r"^ {0,3}(?:#{1,6}(?: |$)|[<>])")
_HTML_OR_AUTOLINK = re.compile(r"^ {0,3}<")
_SETEXT_UNDERLINE = re.compile(r"^ {0,3}(?:=+|-+)$")
_TABLE_DELIMITER = re.compile(r"^[\s|:]*-[\s|:-]*$")
_INDENTED_CODE = " " * 4
_TAB_WIDTH = 4
_UNTICKED_MARK = " "
_UNNAMED_CRITERION = "unnamed criterion"
_SLUG_WORD = re.compile(r"[a-z0-9]+")


class JobRefusal(ValueError):
    pass


@dataclass(frozen=True)
class WorkerResult:
    ok: bool
    detail: str
    written_paths: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class DraftTarget:
    worktree: str
    issues: GitHubIssues


def _draft_paths(job: Mapping[str, Any]) -> tuple[str, str]:
    payload = job.get("payload")
    paths = payload.get("writable_paths") if isinstance(payload, dict) else None
    if not isinstance(paths, list) or len(paths) != _DRAFT_PATH_COUNT or not all(isinstance(p, str) for p in paths):
        raise JobRefusal("draft job carries no two writable paths")
    return paths[0], paths[1]


def _issue_number(card_id: str) -> int:
    match = _TRAILING_ISSUE_NUMBER.search(card_id)
    if match is None:
        raise JobRefusal(f"card id {card_id} ends in no issue number")
    return int(match.group(1))


def _open_issue(issues: GitHubIssues, number: int) -> dict[str, Any]:
    context, failure = load_open_issue(issues, number)
    if failure is not None:
        raise JobRefusal(failure)
    if context is None:
        raise JobRefusal(f"GitHub issue #{number} could not be read")
    blockers = load_open_blockers(issues, number)
    if blockers:
        raise JobRefusal(f"GitHub issue #{number} is blocked by open {', '.join(blockers)}")
    return context


def card_slug(number: int, title: str) -> str:
    words = _SLUG_WORD.findall(title.lower())
    return "-".join([f"card-{number}", *words])[:_SLUG_MAX_LENGTH].rstrip("-")


def _intent_document(context: Mapping[str, Any], number: int, worktree: str) -> dict[str, Any]:
    try:
        intent = intent_from_issue(context)
    except IssueIntentError as exc:
        raise JobRefusal(f"GitHub issue #{number}: {exc}") from None
    tracked = tracked_paths(worktree)
    files = infer_scope(str(context.get("body") or ""), tracked)
    if not files:
        raise JobRefusal(f"GitHub issue #{number} names no tracked file")
    title, criteria = intent["goal"], intent["acceptance_criteria"]
    scoped_files = [*files, *scoped_test_files(files, criteria, tracked, worktree)]
    return {
        **intent,
        **scope_fields(scoped_files),
        **issue_assumption_fields(scoped_files, criteria),
        "slug": card_slug(number, title),
        "target_branch": DRAFT_TARGET_BRANCH,
        "description": title,
        "required_files": [file.path for file in files],
        "out_of_scope": [],
        "goal": " ".join([title, SELF_EXPLAINING_SENTENCE, "Acceptance criteria: " + "; ".join(criteria)]),
    }


def _write_json(path: str, document: Mapping[str, Any]) -> None:
    try:
        Path(path).write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    except OSError as exc:
        raise JobRefusal(f"could not write {path}: {exc}") from None


def draft_intent(job: Mapping[str, Any], target: DraftTarget) -> WorkerResult:
    intent_path, coverage_path = _draft_paths(job)
    number = _issue_number(str(job.get("card_id", "")))
    intent = _intent_document(_open_issue(target.issues, number), number, target.worktree)
    _write_json(intent_path, intent)
    _write_json(coverage_path, coverage_record(intent["acceptance_criteria"]))
    return WorkerResult(True, f"drafted on {job.get('agent')}/{job.get('model')}", [intent_path, coverage_path])


def _opened_fence(content: str) -> str | None:
    match = _FENCE_RE.match(content)
    if match is None:
        return None
    fence = match.group("fence")
    # why: a backtick after the opening run makes the line an inline code span, which opens no fence
    return None if fence[0] == "`" and "`" in content[match.end() :] else fence


def _indent(text: str, blank_line_indent: int) -> int:
    return len(text) - len(text.lstrip(" ")) if text else blank_line_indent


def _item_marker(content: str, in_paragraph: bool) -> re.Match[str] | None:
    # why: a bare marker or a number other than 1 cannot interrupt a paragraph, so there it opens no item
    if _THEMATIC_BREAK.match(content) or (in_paragraph and _PARAGRAPH_TEXT_MARKER.match(content)):
        return None
    return _LIST_MARKER.match(content)


def _enter_list_items(content: str, item_offsets: list[int], in_paragraph: bool) -> tuple[str, bool]:
    while (marker := _item_marker(content, in_paragraph)) is not None:
        # why: a marker that ends its line puts the item's content one column after it
        item_offsets.append(item_offsets[-1] + marker.end() + (marker.end() == len(content)))
        content, in_paragraph = content[marker.end() :], False
    return content, in_paragraph


def _end_empty_item(text: str, item_offsets: list[int], in_empty_item: bool) -> None:
    # why: a blank line right after a bare marker ends its item, so what follows is not in it
    if in_empty_item and not text:
        item_offsets.pop()


def _starts_block(content: str) -> bool:
    patterns = (_HEADING_QUOTE_OR_HTML, _THEMATIC_BREAK, _LIST_MARKER)
    return _opened_fence(content) is not None or any(pattern.match(content) for pattern in patterns)


def _leaves_paragraph_open(content: str, in_paragraph: bool) -> bool:
    if in_paragraph and _SETEXT_UNDERLINE.match(content):
        return False
    if in_paragraph and _PARAGRAPH_TEXT_MARKER.match(content):
        return True
    return bool(content) and not _starts_block(content) and (in_paragraph or not content.startswith(_INDENTED_CODE))


def _leaves_table_open(content: str, in_paragraph: bool, in_table: bool) -> bool:
    return in_paragraph and (in_table or _TABLE_DELIMITER.match(content) is not None)


def _may_be_misread(content: str, in_paragraph: bool, in_table: bool) -> bool:
    # why: a leading < may wrap a paragraph or open raw HTML
    if _HTML_OR_AUTOLINK.match(content):
        return True
    # why: a table is no paragraph, so there any list marker opens an item and a setext underline is one more row
    patterns = (_LIST_MARKER, _SETEXT_UNDERLINE) if in_paragraph and in_table else ()
    return not _THEMATIC_BREAK.match(content) and any(pattern.match(content) for pattern in patterns)


def _enclosing_offsets(item_offsets: list[int], indent: int) -> list[int]:
    return [offset for offset in item_offsets if offset <= indent]


def _lines_outside_fences(markdown: str) -> list[str]:
    lines: list[str] = []
    item_offsets = [0]
    open_fence: str | None = None
    fence_indent = 0
    in_paragraph = in_table = in_empty_item = False
    all_lines = _LINE_ENDING.split(markdown)
    for index, line in enumerate(all_lines):
        text = line.expandtabs(_TAB_WIDTH).rstrip(" ")
        _end_empty_item(text, item_offsets, in_empty_item)
        indent = _indent(text, item_offsets[-1])
        if indent < item_offsets[-1]:
            enclosing = _enclosing_offsets(item_offsets, indent)
            # why: a paragraph wrapped left of its list item's content still belongs to the item
            if in_paragraph and not _starts_block(text[enclosing[-1] :]):
                # why: a table row cannot wrap left of its item, so no fence after such a line is trusted
                if in_table:
                    return lines + all_lines[index:]
                lines.append(line)
                continue
            # why: any other line left of a list item's content ends the item and any fence still open in it
            item_offsets, open_fence, in_paragraph = enclosing, None, False
        content = text[item_offsets[-1] :]
        if open_fence is not None:
            # why: only spaces and tabs may follow a closing run, so any other blank keeps the fence open
            if content == content.rstrip() and _closes_fence(content, open_fence):
                open_fence = None
            elif text and indent < fence_indent:
                break
            continue
        content, in_paragraph = _enter_list_items(content, item_offsets, in_paragraph)
        in_empty_item = 0 < len(text) < item_offsets[-1]
        # why: no fence after a line that may be misread is trusted to hide a criterion
        if _may_be_misread(content, in_paragraph, in_table):
            return lines + all_lines[index:]
        open_fence, fence_indent = _opened_fence(content), indent
        in_table = _leaves_table_open(content, in_paragraph, in_table)
        in_paragraph = _leaves_paragraph_open(content, in_paragraph)
        if open_fence is None:
            lines.append(line)
    # why: a fence left open or holding a line left of it may be misread, so no fence is trusted to hide a criterion
    return lines if open_fence is None else all_lines


def unticked_criteria(markdown: str) -> list[str]:
    lines = [_OUTER_MARKERS.sub("", line) for line in _lines_outside_fences(markdown)]
    items = [_LIST_ITEM_RE.match(line) or _PLUS_ITEM.match(line) or _BARE_BOX.match(line) for line in lines]
    return [
        item.group("text").strip() or _UNNAMED_CRITERION
        for item in items
        if item is not None and item.group("mark") == _UNTICKED_MARK
    ]


def _ticked_criteria(markdown: str) -> list[str]:
    lines = [_OUTER_MARKERS.sub("", line) for line in _lines_outside_fences(markdown)]
    items = [_LIST_ITEM_RE.match(line) or _PLUS_ITEM.match(line) or _BARE_BOX.match(line) for line in lines]
    return [
        item.group("text").strip() or _UNNAMED_CRITERION
        for item in items
        if item is not None and item.group("mark") != _UNTICKED_MARK
    ]


def verify_acceptance(job: Mapping[str, Any], target: DraftTarget) -> WorkerResult:
    card_id = str(job.get("card_id", ""))
    # why: acceptance:<slot> and resume:<slot> end in digits that name a slot, not an issue
    if _CARD_ISSUE_NUMBER.fullmatch(card_id) is None:
        raise JobRefusal(f"card id {card_id!r} names no issue")
    issue_number = int(card_id)
    texts = target.issues.body_and_comments(issue_number)
    if texts is None:
        raise JobRefusal(f"GitHub issue #{card_id} could not be read")
    unticked = [criterion for text in texts for criterion in unticked_criteria(text)]
    if unticked:
        raise JobRefusal(f"GitHub issue #{card_id} has unticked acceptance criteria: {'; '.join(unticked)}")
    criteria = [criterion for text in texts for criterion in _ticked_criteria(text)]
    try:
        detail = verify_and_promote_acceptance(issue_number, criteria, job, target.issues)
    except AcceptanceVerificationError as exc:
        raise JobRefusal(str(exc)) from None
    return WorkerResult(True, detail)


_JOB_HANDLERS: Mapping[str, Callable[[Mapping[str, Any], DraftTarget], WorkerResult]] = {
    JOB_DRAFT_INTENT: draft_intent,
    JOB_VERIFY_ACCEPTANCE: verify_acceptance,
}


# why: an ok false result parks the card in the lifecycle instead of launching it unscoped
def run_job(job: Mapping[str, Any], target: DraftTarget) -> WorkerResult:
    kind = str(job.get("kind"))
    handler = _JOB_HANDLERS.get(kind)
    if handler is None:
        return WorkerResult(
            False, f"unsupported job kind {kind}: the built-in worker drafts intents and verifies acceptance"
        )
    try:
        return handler(job, target)
    except JobRefusal as exc:
        return WorkerResult(False, " ".join(str(exc).split()))


def _read_job(path: str) -> Mapping[str, Any]:
    try:
        job = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise JobRefusal(f"job file {path} could not be read: {exc}") from None
    if not isinstance(job, dict):
        raise JobRefusal(f"job file {path} holds no JSON object")
    return job


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m sandbox_executor.slot_job_worker")
    parser.add_argument("--target-worktree", required=True)
    parser.add_argument("job_file")
    parser.add_argument("result_file")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    target = DraftTarget(args.target_worktree, GitHubIssues(args.target_worktree))
    try:
        result = run_job(_read_job(args.job_file), target)
    except JobRefusal as exc:
        result = WorkerResult(False, " ".join(str(exc).split()))
    Path(args.result_file).write_text(json.dumps(asdict(result)), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
