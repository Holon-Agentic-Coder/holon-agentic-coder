from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import NamedTuple

from sandbox_executor.redaction import redact_agent_secrets

ACCEPTANCE_SECTIONS = ("acceptance", "check", "gaps to close", "next step", "done when")
RESERVED_RECORD_KEYS = frozenset({"excluded", "full_suite", "maintainer_instruction"})
GH_TIMEOUT_SECONDS = 30
NO_ACCEPTANCE_SECTION = "the issue has no acceptance section"
NO_FULL_SUITE = "the coverage record carries no passing full-suite run"
FULL_SUITE_DEFERRED = "full suite deferred to Stage 3"

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_LIST_ITEM_RE = re.compile(r"^\s*(?:[-*]|\d+[.)])\s+(?:\[(?P<mark>[ xX])\]\s*)?(?P<text>.*)$")
_LEADING_MARKER_RE = re.compile(r"^(?:(?:[-*]|\d+[.)])\s+)?(?:\[[ xX]\]\s*)?")
_FENCE_RE = re.compile(r"^ {0,3}(?P<fence>`{3,}|~{3,})")
_BASE_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
_ISSUE_REF_RE = re.compile(r"^(?:(?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+))?#(?P<number>[1-9][0-9]*)$")
_REGULAR_STEM = r"(?:add|adjust|bump|edit|extend|expand|grow|lower|relax|loosen|shrink|tighten|touch|widen)"
_E_STEM = r"(?:chang|creat|decreas|delet|doubl|halv|increas|introduc|prun|rais|reduc|regenerat|remov|replac|updat)"
_IRREGULAR_VERB = r"(?:modif(?:y|ie[sd]|ying)|(?:set|cut)(?:s|ting)?|rewr(?:ote|it\w+)|gr(?:ew|own)|shr[au]nk)"
_RESIZE_VERB = rf"(?:{_REGULAR_STEM}(?:e?s|ed|ing)?|{_E_STEM}(?:e[sd]?|ing)|{_IRREGULAR_VERB})"
_DROP_OR_RESET = r"(?:drop(?:s|ped|ping)?|reset(?:s|ting)?)"
_CHANGE_VERB = rf"(?:{_RESIZE_VERB}|{_DROP_OR_RESET})"
_NEGATED_VERB = r"(?:(?:edit|touch)(?:e?s|ed|ing)?|(?:chang|prun)(?:e[sd]?|ing)|modif(?:y|ies|ied|ying))"
_NEGATED_VERBS = rf"{_NEGATED_VERB}(?:(?:\s*,\s*{_NEGATED_VERB})*\s*,?\s+(?:or|nor)\s+{_NEGATED_VERB})*"
_BE_FORM = r"(?:is|are|be|been|being|was|were)"
_PATH_CHARACTERS = r"(?:[\w/'-]|\.(?=[\w/]))"
_MENTION_WORD = rf"{_PATH_CHARACTERS}*(?:ratchet|budget){_PATH_CHARACTERS}*"
_JOINING_WORD = r"(?:and|or|nor|but|when|while|if|unless|until|then|to|by|before|after|without|than)"
_EXCEPT_WORD = r"(?:except|outside|beyond|besides|aside|apart|save|excluding|only|just|instead|rather|not?)"
_STOP_WORD = rf"(?:{_CHANGE_VERB}|{_BE_FORM}|{_JOINING_WORD}|{_EXCEPT_WORD})\b"
_PLAIN_WORD = rf"(?!{_MENTION_WORD}|{_STOP_WORD}){_PATH_CHARACTERS}+"
_DETERMINER = r"(?:an?|any|the|this|that|these|those|its|their|all|every|each|both)"
_LINK_WORD = rf"(?:{_DETERMINER}|in|on|of|for|from|with|at|into|via|as|which|how|using)"
_QUALIFIERS = rf"(?:(?!{_LINK_WORD}\b){_PLAIN_WORD}\s+){{0,3}}"
_LEAD = rf"(?:(?:{_DETERMINER}|of|same|new|old|other|current|stale|frozen|files? in|module|line|whole-tree)\s+)"
_LEAD_WORDS = rf"{_LEAD}*{_QUALIFIERS}"
_MENTION_LEAD = rf"{_LEAD}*(?:{_DETERMINER}\s+{_QUALIFIERS})?"
_MENTION_TAIL = r"(?:\s+(?:baseline|ceiling|limit|file|config(?:uration)?|test|path|json|override|entry|entrie)s?\b)*"
_MENTION_OBJECT = rf"{_MENTION_LEAD}{_MENTION_WORD}{_MENTION_TAIL}"
_PLAIN_OBJECT = rf"{_PLAIN_WORD}(?:\s+{_PLAIN_WORD}){{0,5}}"
_OBJECT_SEPARATOR = r"(?:\s*,\s*(?:(?:and|or|nor)\s+)?|\s+(?:and|or|nor)\s+)"
_OBJECTS = rf"(?P<objects>(?:(?:{_MENTION_OBJECT}|{_PLAIN_OBJECT}){_OBJECT_SEPARATOR})*{_MENTION_OBJECT})"
_SCOPE = r"(?:pr|pull request|change|branch|flow|task|issue|commit|diff|plan|work|slice|step|fix)"
_SCOPE_PHRASE = rf"(?:\s+(?:at all|(?:as part of|in|for|during|within)\s+(?:this|the|any)\s+(?:same\s+)?{_SCOPE}))?"
_CLAUSE_END = r"(?=\s*(?:\.?$|\.\s|[;:()[\]]|,(?!\s*(?:unless|except|until|but)\b))|\s+(?:and|or|nor|when|while|so)\b)"
_NEGATED_EDIT = rf"\b(?P<negation>never|not|don't|without)\s+{_NEGATED_VERBS}\s+{_QUALIFIERS}{_OBJECTS}"
_NEGATED_EDIT_RE = re.compile(rf"{_NEGATED_EDIT}{_SCOPE_PHRASE}{_CLAUSE_END}")
_SENTENCE_END_RE = re.compile(r"[.;](?:\s|$)")
_EXCEPTION_RE = re.compile(r"\b(?:except|unless)\b")
_NEGATIVE_WORD_RE = re.compile(r"\b(?:never|not?|cannot|nothing|\w+n't|(?:fail|refus|reject|block)\w*|impossible)\b")
# why: "the budget has dropped to zero" and "until the budget resets" describe a runtime budget and change nothing
_IS_DROPPED = rf"(?:{_BE_FORM}|budgets?\s+gets?|budgets?(?!\s+dropped\s+to\s+(?:zero|0)\b))\s+dropped"
_MUST_DROP = r"budgets?\s+(?:must|should|shall|(?:has|have|needs?)\s+to)\s+drop"
_BUDGET_DROPPED = rf"(?:{_IS_DROPPED}|{_MUST_DROP})\b(?!\s+(?:below|under)\b)"
_NEXT_DROPPED = r"(?:\w+\s*,\s*(?:(?:and|or)\s+)?|(?:and|or|of|for|from)\s+)"
_DROP_LIST = rf"(?!(?:and|or)\b)(?:{_LEAD_WORDS}{_NEXT_DROPPED})*{_LEAD_WORDS}{_MENTION_WORD}"
_DROP_CHANGE = rf"{_DROP_OR_RESET}\s+(?:(?:by|from)\s+\d|to\s+(?!(?:zero|0)\b)|{_DROP_LIST})"
_BUDGET_CHANGE_RE = re.compile(rf"\b(?:{_RESIZE_VERB}\b|{_BUDGET_DROPPED}|{_DROP_CHANGE})")
_PASSIVE_CHANGE_RE = re.compile(rf"\b{_BE_FORM}\s+{_CHANGE_VERB}\b")
_NEGATION = r"(?:^\s*,?\s*(?:or|nor)|\b(?:never|not?|cannot|\w+n't|without|avoid|instead of|rather than))\b"
_VERB_LEAD = rf"(?:\s+{_PLAIN_WORD}){{0,3}}(?:\s+{_BE_FORM})?"
_VERBS = rf"\s+{_CHANGE_VERB}\b(?:\s*,\s*{_CHANGE_VERB}\b)*"
_NEXT_VERBS = rf"(?:\s+(?:{_PLAIN_WORD}|{_MENTION_WORD}|to|by)){{0,6}}\s*,?\s+(?:or|nor){_VERB_LEAD}{_VERBS}"
_NEGATED_CHANGE_RE = re.compile(rf"{_NEGATION}{_VERB_LEAD}(?:{_VERBS})?(?:{_NEXT_VERBS})*")
_RUNTIME_NOUN = r"(?:graphql|api|request|rate|retry|rerun|wait|stall|turn|token|time|runtime)"
_RUNTIME_USE = rf"(?:the\s+)?(?:{_RUNTIME_NOUN}|timeout|retrie)s?\b(?![./]\w|\s+(?:module|file)s?\b)"
_BOUND = r"(?:limit|ceiling|threshold|cap)s?"
_RUNTIME_BOUND_RE = re.compile(rf"\b{_RUNTIME_USE}[\s-]+{_BOUND}\b|\b{_BOUND}\s+(?:on|for)\s+{_RUNTIME_USE}")
_NOT_ITS_CHECK = r"\b(?!\s+(?:check|test|doc|helper|error|message|script)s?\b)"
_FILE_PART = rf"(?:baseline|ceiling|limit|override)s?{_NOT_ITS_CHECK}"
_FILE_ENTRY = r"entr(?:y|ies)\b(?!\s+(?:to|in|into|from)\s+(?!(?:it|them|the\s+(?:file|baseline))\b))"
_VAGUE_PART = rf"(?:(?<!\ba\s)(?:threshold|cap)s?{_NOT_ITS_CHECK}|{_FILE_ENTRY})"
_PART_OBJECT = rf"(?:(?:{_LEAD_WORDS}(?:and|or|of)\s+)?{_LEAD_WORDS}{_FILE_PART}|{_LEAD}*{_VAGUE_PART})"
_PART_PLACE = rf"(?:\s+(?:for|of|in)(?:\s+{_PLAIN_WORD}){{1,3}})?"
_PART_SUBJECT = rf"(?:\b{_FILE_PART}|(?:\b{_LEAD}+|(?:^|[^\w\s])\s*){_VAGUE_PART}){_PART_PLACE}"
_MODAL = r"(?:must|should|may|might|can|could|shall|will|then|now|also|needs?|has|have|gets?|to)"
_AUXILIARIES = rf"(?:(?:{_MODAL}|{_BE_FORM})\s+)+"
_CHANGED = rf"\s+(?:{_AUXILIARIES}|(?=\w*(?:ed|et|ut|en|wn|unk|ops|ows|nks)\b)){_CHANGE_VERB}\b"
_PART_CHANGE = rf"\b{_CHANGE_VERB}\s+(?:only\s+)?{_PART_OBJECT}|{_PART_SUBJECT}{_CHANGED}"
_STANDS_ALONE = r"(?=\s*(?:$|[^\w\s])|\s+(?:to|by|from|in|with|at|for|and|or|when|if|once|after|before|again)\b)"
_WHOLE_FILE = rf"(?:(?:the|this|that|same|both)\s+files?|both|this|that|these|those){_STANDS_ALONE}"
_PRONOUN_OBJECT = rf"\b{_CHANGE_VERB}\s+(?:(?:\w+\s+of\s+)?(?:it|them)\b|{_WHOLE_FILE})"
_PRONOUN_CHANGE = rf"(?:{_PRONOUN_OBJECT}|\b(?:it|they|both|the\s+file)\s+{_AUXILIARIES}{_CHANGE_VERB}\b)"
_CHANGE_INSIDE_IT = rf"\b{_CHANGE_VERB}\s+(?:[\w'/.-]+\s+){{1,5}}(?:to|from|in|into|of)\s+(?:it|them)\b"
# why: a pronoun before the clause means the file only when it opens the item or takes a number, as in "lower it to 3"
_EARLIER_CHANGE_RE = re.compile(rf"{_PART_CHANGE}|^\W*{_PRONOUN_CHANGE}|{_PRONOUN_CHANGE}\s+(?:to|by|from)\s+\d")
_LATER_CHANGE_RE = re.compile(rf"{_PART_CHANGE}|{_PRONOUN_CHANGE}|{_CHANGE_INSIDE_IT}")
_FILE_WORD_RE = re.compile(r"\b(?:module|line|file|json|ya?ml|toml|config\w*|override|entr[iy]e?|ceiling|baseline)s?\b")
_RUNTIME_BUDGET_RE = re.compile(rf"\b(?:{_RUNTIME_NOUN}|remaining|low)(?:\s+[a-z]+)?\s+[a-z]*budget")
_MIN_ACCEPTANCE_HEADING_LEVEL = 2
_MAX_ACCEPTANCE_HEADING_LEVEL = 4
_TICKED_MARKS = ("x", "X")
# why: gh joins the body and comments with NUL so each document is parsed with fresh section and fence state
ISSUE_DOCUMENT_SEPARATOR = "\x00"
_ISSUE_MARKDOWN_JQ = '[.body] + [.comments[].body] | join("\\u0000")'

IssueRunner = Callable[..., subprocess.CompletedProcess[str]]


class CoverageRecordError(ValueError):
    pass


class _AcceptanceItem(NamedTuple):
    text: str
    ticked: bool


def _heading_level_and_text(line: str) -> tuple[int, str] | None:
    match = _HEADING_RE.match(line)
    if match is None:
        return None
    return len(match.group(1)), match.group(2).strip()


def _is_acceptance_heading(level: int, text: str) -> bool:
    within_levels = _MIN_ACCEPTANCE_HEADING_LEVEL <= level <= _MAX_ACCEPTANCE_HEADING_LEVEL
    return within_levels and text.lower().startswith(ACCEPTANCE_SECTIONS)


class _AcceptanceItemCollector:
    def __init__(self) -> None:
        self.items: list[_AcceptanceItem] = []
        self._section_level: int | None = None
        self._current: list[str] | None = None
        self._current_ticked = False

    def flush(self) -> None:
        if self._current is not None:
            text = " ".join(" ".join(self._current).split())
            if text:
                self.items.append(_AcceptanceItem(text, self._current_ticked))
        self._current = None

    def on_heading(self, level: int, text: str) -> None:
        self.flush()
        open_level = self._section_level
        if _is_acceptance_heading(level, text) and (open_level is None or level <= open_level):
            self._section_level = level
        elif open_level is not None and level <= open_level:
            self._section_level = None

    def on_line(self, line: str) -> None:
        if self._section_level is None:
            return
        if (item := _LIST_ITEM_RE.match(line)) is not None:
            self.flush()
            self._current = [item.group("text")]
            self._current_ticked = item.group("mark") in _TICKED_MARKS
        elif not line.strip():
            self.flush()
        elif self._current is not None:
            self._current.append(line.strip())


def _closes_fence(line: str, fence: str) -> bool:
    match = _FENCE_RE.match(line)
    if match is None:
        return False
    marker = match.group("fence")
    return marker[0] == fence[0] and len(marker) >= len(fence) and not line[match.end() :].strip()


def _collect_document_items(markdown: str) -> list[_AcceptanceItem]:
    collector = _AcceptanceItemCollector()
    open_fence: str | None = None
    for line in markdown.splitlines():
        if open_fence is not None:
            if _closes_fence(line, open_fence):
                open_fence = None
            continue
        if (fence := _FENCE_RE.match(line)) is not None:
            collector.flush()
            open_fence = fence.group("fence")
            continue
        heading = _heading_level_and_text(line)
        if heading is None:
            collector.on_line(line)
        else:
            collector.on_heading(*heading)
    collector.flush()
    return collector.items


def _collect_acceptance_items(markdown: str) -> list[_AcceptanceItem]:
    return [item for document in markdown.split(ISSUE_DOCUMENT_SEPARATOR) for item in _collect_document_items(document)]


def parse_acceptance_items(markdown: str, *, include_ticked: bool = True) -> list[str]:
    return [item.text for item in _collect_acceptance_items(markdown) if include_ticked or not item.ticked]


def item_key(text: str) -> str:
    unmarked = _LEADING_MARKER_RE.sub("", text.replace("~~", "").strip())
    return " ".join(unmarked.split()).lower()


def load_coverage_record(path: Path) -> dict[str, object]:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise CoverageRecordError(f"coverage record {path} is not readable: {exc.strerror or exc}") from exc
    try:
        record = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise CoverageRecordError(f"coverage record {path} is not valid JSON: {exc.msg}") from exc
    if not isinstance(record, dict):
        raise CoverageRecordError(f"coverage record {path} is not a JSON object")
    return record


def _has_coverage(value: object) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    return isinstance(value, list) and bool(value)


def _has_exclusion_reason(value: object) -> bool:
    reason = value.get("reason") if isinstance(value, dict) else None
    return isinstance(reason, str) and bool(reason.strip())


def _covered_keys(record: Mapping[str, object]) -> set[str]:
    return {
        item_key(key)
        for key, value in record.items()
        if isinstance(key, str) and key not in RESERVED_RECORD_KEYS and _has_coverage(value)
    }


def _excluded_keys(record: Mapping[str, object]) -> set[str]:
    excluded = record.get("excluded")
    if not isinstance(excluded, dict):
        return set()
    return {item_key(key) for key, value in excluded.items() if isinstance(key, str) and _has_exclusion_reason(value)}


def coverage_errors(items: Sequence[str], record: Mapping[str, object]) -> list[str]:
    accounted_for = _covered_keys(record) | _excluded_keys(record)
    return [
        f"acceptance item is not covered or excluded with a reason: {item}"
        for item in items
        if item_key(item) not in accounted_for
    ]


_FULL_SUITE_FIELD_CHECKS: tuple[tuple[str, Callable[[object], bool], str], ...] = (
    ("base_sha", lambda v: isinstance(v, str) and _BASE_SHA_RE.fullmatch(v) is not None, "a 7 to 40 hex commit sha"),
    ("exit_code", lambda v: isinstance(v, int) and not isinstance(v, bool) and v == 0, "0"),
    ("failed", lambda v: isinstance(v, int) and not isinstance(v, bool) and v == 0, "0"),
    ("passed", lambda v: isinstance(v, int) and not isinstance(v, bool) and v > 0, "a positive integer"),
)


def full_suite_errors(record: Mapping[str, object]) -> list[str]:
    if "full_suite" not in record:
        return [NO_FULL_SUITE]
    full_suite = record["full_suite"]
    if not isinstance(full_suite, dict):
        return ["full_suite is not an object"]
    return [
        f"full_suite.{field} must be {expectation}, got {full_suite.get(field)!r}"
        for field, is_passing, expectation in _FULL_SUITE_FIELD_CHECKS
        if not is_passing(full_suite.get(field))
    ]


def _without_negated_edits(item: str) -> str:
    text = _RUNTIME_BOUND_RE.sub("runtime quota", item.lower().replace("\u2019", "'").replace("`", ""))

    def keep_unclear_clause(clause: re.Match[str]) -> str:
        sentence_before = _SENTENCE_END_RE.split(text[: clause.start()])[-1]
        sentence_after = _SENTENCE_END_RE.split(text[clause.end() :])[0]
        # why: "cannot pass without editing the ratchet" demands the edit
        demands_the_edit = clause["negation"] == "without" and _NEGATIVE_WORD_RE.search(sentence_before)
        has_exception = _EXCEPTION_RE.search(sentence_before) or _EXCEPTION_RE.search(sentence_after)
        list_opens_a_change = "," in clause["objects"] and _PASSIVE_CHANGE_RE.search(sentence_after)
        before = _NEGATED_CHANGE_RE.sub(" ; ", text[: clause.start()])
        after = _NEGATED_CHANGE_RE.sub(" ; ", text[clause.end() :])
        changes_it = _EARLIER_CHANGE_RE.search(before) or _LATER_CHANGE_RE.search(after)
        return clause.group() if demands_the_edit or has_exception or list_opens_a_change or changes_it else " "

    return _NEGATED_EDIT_RE.sub(keep_unclear_clause, text)


def _changes_ratchet_or_budget(item: str) -> bool:
    text = _without_negated_edits(item)
    if "ratchet" in text or "budget" not in text:
        return "ratchet" in text
    words = " ".join(re.findall(r"[a-z]+", text))
    if _BUDGET_CHANGE_RE.search(text) or _FILE_WORD_RE.search(words):
        return True
    # why: a budget that no runtime word qualifies may be a file budget, so unclear wording stays refused
    return "budget" in _RUNTIME_BUDGET_RE.sub(" ", words)


def ratchet_errors(items: Sequence[str], record: Mapping[str, object]) -> list[str]:
    instruction = record.get("maintainer_instruction")
    if isinstance(instruction, str) and instruction.strip():
        return []
    return [
        f"ratchet or budget acceptance item needs a recorded maintainer instruction: {item}"
        for item in items
        if _changes_ratchet_or_budget(item)
    ]


def _gh_issue_view_argv(ref: str) -> list[str]:
    match = _ISSUE_REF_RE.fullmatch(ref)
    if match is None:
        raise CoverageRecordError(f"issue reference {ref!r} is not <owner>/<repo>#<N> or #<N>")
    argv = ["gh", "issue", "view", match.group("number")]
    if (repo := match.group("repo")) is not None:
        argv.extend(["--repo", repo])
    argv.extend(["--json", "body,comments", "--jq", _ISSUE_MARKDOWN_JQ])
    return argv


def fetch_issue_markdown(ref: str, *, run: IssueRunner = subprocess.run) -> str:
    argv = _gh_issue_view_argv(ref)
    try:
        completed = run(argv, capture_output=True, text=True, timeout=GH_TIMEOUT_SECONDS, check=False)
    except FileNotFoundError as exc:
        raise CoverageRecordError(f"gh is not installed; cannot fetch issue {ref}") from exc
    except subprocess.TimeoutExpired as exc:
        raise CoverageRecordError(f"gh issue view {ref} timed out after {GH_TIMEOUT_SECONDS} seconds") from exc
    if completed.returncode != 0:
        gh_diagnostic = redact_agent_secrets((completed.stderr or "").strip())
        raise CoverageRecordError(f"gh issue view {ref} failed: {gh_diagnostic}")
    return completed.stdout


def issue_coverage_errors(
    issue_markdown: str, record: Mapping[str, object], *, defer_full_suite: bool = False
) -> list[str]:
    suite_errors = [] if defer_full_suite else full_suite_errors(record)
    items = _collect_acceptance_items(issue_markdown)
    if not items:
        return [NO_ACCEPTANCE_SECTION, *suite_errors]
    open_items = [item.text for item in items if not item.ticked]
    return [*coverage_errors(open_items, record), *suite_errors, *ratchet_errors(open_items, record)]
