from __future__ import annotations

import contextlib
import os
import re
from collections.abc import Generator, Iterable, Sequence
from dataclasses import dataclass, replace
from pathlib import PurePosixPath
from typing import Any

from sandbox_executor.entrypoint.executor_impacted_tests import (
    DEFAULT_IMPACTED_TEST_CAP,
    TARGETED_COMMAND_PREFIX,
    _is_test_module,
    impacted_test_files,
    touch_set_from_plan,
)
from sandbox_executor.entrypoint.test_measurement import (
    FULL_TEST_MODE,
    NO_TESTS_RAN_ERROR,
    Runner,
    TestMeasurement,
    configured_timeout,
    measure_command,
    run_in_process_group,
)

TEST_MODE_TARGETED = "targeted"
TEST_MODE_FULL = FULL_TEST_MODE
TEST_MODES = (TEST_MODE_TARGETED, TEST_MODE_FULL)
NO_TARGETED_TESTS_REASON = "no targeted tests selected; tests not measured"
PYTEST_NO_TESTS_COLLECTED_EXIT = 5
NOT_MEASURED = TestMeasurement(
    None, None, None, None, 0, NO_TARGETED_TESTS_REASON, "", mode=TEST_MODE_TARGETED, seconds=0.0
)

# why: `uv run task test` excludes these marks, so a targeted gate without the marker runs the slow suites too
UNIT_TEST_MARKER_SELECTION = ("-m", "not integration_test and not stress")
FOREGROUND_VERIFICATION_RULE = (
    "Run tests and lint in the foreground and wait for the result in the same turn; never background a command "
    "(`&`, `nohup` or a background tool option) and end the turn: a backgrounded command cannot report back in the "
    "container, and the turn supervisor stops the agent as stalled."
)

_BACKTICKED_PYTHON_PATH_RE = re.compile(r"`([A-Za-z0-9_./-]+\.py)`")
_LIST_ITEM_LEAD_RE = re.compile(r"[ \t]*(?:\d+\.|[-*])[ \t]+")
_FULL_SUITE_REQUEST_RE = re.compile(
    r"uv\s+run\s+task\s+test|\btask\s+test\b|\b(?:run|execute)\s+(?:all|every)\s+tests?\b"
    r"|(?:full|complete|entire|whole)\s+(?:unit\s+)?(?:test\s+)?suite|complete\s+test\s+(?:run|task)",
    re.IGNORECASE,
)
_BARE_PYTEST_RE = re.compile(r"(?P<tick>`?)\buv\s+run\s+pytest\b", re.IGNORECASE)
_PROHIBITION_RE = re.compile(
    r"\b(?:never|do\s+not|don't|cannot|can't|must\s+not|mustn't|should\s+not|shouldn't|not\s+run"
    r"|no\s+(?:longer|full|complete)|without|forbid\w*|avoid\w*|instead\s+of|skip(?:ped|ping|s)?|refus\w*|prevent\w*)\b",
    re.IGNORECASE,
)
_REQUEST_CUE_RE = re.compile(r"\b(?:run|execute|verify|invoke|start|then|plan|check|ensure|use)\b", re.IGNORECASE)
_CONJUNCTION_SPLIT_RE = re.compile(r"(?:;\s*(?:then\s+)?|,\s*(?:and\s+)?then\s+|\s+and\s+(?:then\s+)?)", re.IGNORECASE)
_TEST_INTRO_RE = re.compile(
    r"\b(?:verify\s+from\s+the\s+repository\s+root|affected\s+tests|uv\s+run\s+pytest|run\s+tests"
    r"|targeted\s+tests|when\s+the\s+work\s+is\s+done|otherwise\s+plan)\b",
    re.IGNORECASE,
)
_PYTEST_VALUE_FLAGS = frozenset({"-m", "-k", "-n", "--dist", "-c", "-o", "--rootdir", "--tb", "--maxfail"})
_ATX_HEADING_RE = re.compile(r"( {0,3})#{1,6}(?:\s|$)")
_CODE_FENCE_RE = re.compile(r"[ \t]*(`{3}|~{3})")
_TEMPLATE_PLACEHOLDER_RE = re.compile(r"\{[A-Za-z_][A-Za-z0-9_]*\}")


def targeted_impacted_command(files: Sequence[str]) -> tuple[str, ...]:
    return (*TARGETED_COMMAND_PREFIX, *UNIT_TEST_MARKER_SELECTION, *files)


def _repository_relative(paths: Iterable[str]) -> list[str]:
    kept: list[str] = []
    for path in paths:
        pure = PurePosixPath(str(path).strip().replace("\\", "/"))
        # why: a leading hyphen would reach pytest as an option, and a parent or absolute part leaves the repository.
        if pure.parts and not pure.is_absolute() and ".." not in pure.parts and not pure.parts[0].startswith("-"):
            kept.append(pure.as_posix())
    return kept


def named_test_modules(repo_dir: str, paths: Iterable[str]) -> list[str]:
    return sorted(
        {
            path
            for path in _repository_relative(paths)
            if _is_test_module(path) and os.path.isfile(os.path.join(repo_dir, path))
        }
    )


def plan_named_tests(repo_dir: str, plan_content: str) -> list[str]:
    backticked = _BACKTICKED_PYTHON_PATH_RE.findall(plan_content)
    return named_test_modules(repo_dir, [*touch_set_from_plan(plan_content), *backticked])


def select_targeted_tests(
    repo_dir: str,
    changed_paths: Iterable[str],
    named_paths: Iterable[str],
    cap: int = DEFAULT_IMPACTED_TEST_CAP,
) -> list[str]:
    named = _repository_relative(named_paths)
    touched = sorted({*_repository_relative(changed_paths), *named})
    # why: an empty or over-cap impacted set narrows to the named modules and never widens to the full suite.
    return impacted_test_files(repo_dir, touched, cap) or named_test_modules(repo_dir, named)


def ran_no_tests(measurement: TestMeasurement) -> bool:
    return measurement.rate is None and (
        measurement.run_error in (NO_TESTS_RAN_ERROR, NO_TARGETED_TESTS_REASON)
        or measurement.exit_code == PYTEST_NO_TESTS_COLLECTED_EXIT
    )


def run_targeted_selection(
    repo_dir: str, test_paths: Sequence[str], runner: Runner | None = None, timeout: float | None = None
) -> TestMeasurement:
    if not test_paths:
        return NOT_MEASURED
    limit = timeout if timeout is not None else configured_timeout()
    # why: the full-suite slot serialises full-suite runs only, so a targeted run takes none.
    measurement = measure_command(
        targeted_impacted_command(test_paths), repo_dir, limit, runner or run_in_process_group
    )
    if ran_no_tests(measurement):
        return replace(NOT_MEASURED, seconds=measurement.seconds or 0.0)
    return replace(measurement, mode=TEST_MODE_TARGETED)


def _line_ending(line: str) -> str:
    return line[len(line.rstrip("\r\n")) :]


def _indent(line: str) -> str:
    return line[: len(line) - len(line.lstrip(" \t"))]


def _tokenize_command_tail(tail: str) -> list[str]:
    tokens: list[str] = []
    i = 0
    while i < len(tail):
        while i < len(tail) and tail[i].isspace():
            i += 1
        if i >= len(tail):
            break
        if tail[i] in ("'", '"'):
            quote = tail[i]
            end = tail.find(quote, i + 1)
            tokens.append(tail[i : (end + 1 if end != -1 else len(tail))])
            i = (end + 1) if end != -1 else len(tail)
            continue
        start = i
        while i < len(tail) and not tail[i].isspace():
            i += 1
        tokens.append(tail[start:i])
    return tokens


def _tail_has_test_path(tail: str) -> bool:
    tokens = _tokenize_command_tail(tail)
    skip_next = False
    for raw in tokens:
        token = raw.rstrip(".,;:)")
        if skip_next:
            skip_next = False
            continue
        if token in _PYTEST_VALUE_FLAGS:
            skip_next = True
            continue
        if not token or token.startswith("-"):
            continue
        return any(marker in token for marker in ("/", "\\", ".py", "<", ">", "{", "}")) or "test" in token.lower()
    return False


def _has_bare_uv_run_pytest(sentence: str) -> bool:
    for match in _BARE_PYTEST_RE.finditer(sentence):
        after = sentence[match.end() :]
        if match.group("tick"):
            end = after.find("`")
            tail = after[:end] if end != -1 else after
        else:
            tail = re.split(r"[.,;)]|\b(?:and|then)\b", after, maxsplit=1)[0]
        if not _tail_has_test_path(tail):
            return True
    return False


def _is_full_suite_request(sentence: str) -> bool:
    flat = " ".join(sentence.split())
    if not flat or _PROHIBITION_RE.search(flat) is not None:
        return False
    if _FULL_SUITE_REQUEST_RE.search(flat) is not None:
        return True
    if not _has_bare_uv_run_pytest(flat):
        return False
    stripped = flat.strip("` .!?;:-")
    without_cmd = _BARE_PYTEST_RE.sub("", flat)
    return stripped.lower().startswith("uv run pytest") or _REQUEST_CUE_RE.search(without_cmd) is not None


def _split_sentences(body: str) -> list[tuple[str, str]]:
    parts: list[tuple[str, str]] = []
    start = 0
    in_backtick = False
    i = 0
    length = len(body)
    while i < length:
        ch = body[i]
        if ch == "`":
            in_backtick = not in_backtick
        elif not in_backtick and ch in ".!?" and (i + 1 == length or body[i + 1].isspace()):
            end = i + 1
            ws_end = end
            while ws_end < length and body[ws_end].isspace():
                ws_end += 1
            parts.append((body[start:end], body[end:ws_end]))
            start = ws_end
            i = ws_end
            continue
        i += 1
    if start < length:
        parts.append((body[start:], ""))
    return parts


def _rewrite_sentence(sentence: str, instruction: str) -> tuple[str, bool]:
    if not _is_full_suite_request(sentence):
        return sentence, False
    for match in _CONJUNCTION_SPLIT_RE.finditer(sentence):
        prefix = sentence[: match.start()].strip()
        tail = sentence[match.end() :].strip()
        if prefix and tail and not _is_full_suite_request(prefix) and _is_full_suite_request(tail):
            if _TEST_INTRO_RE.search(prefix) is None:
                punctuated = prefix if prefix[-1] in ".!?" else f"{prefix}."
                return f"{punctuated} {instruction}", True
    return instruction, True


def _targeted_block(block: list[str], instruction: str) -> str:
    text = "".join(block)
    ending = _line_ending(block[-1])
    item = _LIST_ITEM_LEAD_RE.match(block[0])
    lead = item.group(0) if item else _indent(block[0])
    body = text[len(lead) : len(text) - len(ending) if ending else len(text)]
    sentences = _split_sentences(body)
    rewritten_parts: list[tuple[str, str]] = []
    changed = False
    norm_instruction = " ".join(instruction.split())
    for sentence, spacing in sentences:
        new_sentence, did_replace = _rewrite_sentence(sentence, instruction)
        if did_replace:
            changed = True
        elif changed and " ".join(sentence.split()) in norm_instruction:
            continue
        rewritten_parts.append((new_sentence, spacing))
    if not changed:
        return text
    joined = "".join(f"{sent}{' ' if idx < len(rewritten_parts) - 1 else ''}" for idx, (sent, _) in enumerate(rewritten_parts))
    return f"{lead}{joined.rstrip()}{ending}"


def _is_heading(line: str, block: list[str], open_fence: str) -> bool:
    heading = _ATX_HEADING_RE.match(line)
    if heading is None or open_fence:
        return False
    # why: a `#` line indented deeper than the marker of an open list item is text of that item, not a heading.
    in_open_item = bool(block) and _LIST_ITEM_LEAD_RE.match(block[0]) is not None
    return not in_open_item or len(heading.group(1)) <= len(_indent(block[0]))


def _fence_after(line: str, open_fence: str) -> str:
    fence = _CODE_FENCE_RE.match(line)
    if fence is None or (open_fence and fence.group(1) != open_fence):
        return open_fence
    return "" if open_fence else fence.group(1)


def replace_full_suite_steps(text: str, instruction: str) -> str:
    rebuilt: list[str] = []
    block: list[str] = []
    open_fence = ""
    for line in [*text.splitlines(keepends=True), ""]:
        starts_item = _LIST_ITEM_LEAD_RE.match(line) is not None
        # why: a paragraph can ask for the full suite as a list item does, so it is a block too; a heading is not.
        # why: a placeholder line is never part of a block, because a replaced block would drop the plan it carries.
        between_blocks = (
            not line.strip()
            or _is_heading(line, block, open_fence)
            or _TEMPLATE_PLACEHOLDER_RE.search(line) is not None
        )
        open_fence = _fence_after(line, open_fence)
        if block and (starts_item or between_blocks):
            rebuilt.append(_targeted_block(block, instruction))
            block = []
        if between_blocks:
            rebuilt.append(line)
        else:
            block.append(line)
    return "".join(rebuilt)


@dataclass
class ReviewTestRun:
    targeted: bool = False
    named_paths: tuple[str, ...] = ()
    mode: str | None = None
    seconds: float | None = None
    run_error: str | None = None

    def record(self, mode: str, seconds: float | None) -> None:
        self.mode = mode
        if seconds is not None:
            self.seconds = (self.seconds or 0.0) + seconds

    def record_not_measured(self, seconds: float = 0.0) -> None:
        self.record(TEST_MODE_TARGETED, seconds)
        self.run_error = NO_TARGETED_TESTS_REASON

    @contextlib.contextmanager
    def scoped(self, targeted: bool, named_paths: Iterable[str]) -> Generator[ReviewTestRun]:
        self.targeted, self.named_paths = targeted, tuple(path for path in named_paths if path)
        self.mode, self.seconds, self.run_error = None, None, None
        try:
            yield self
        finally:
            # why: the mode outlives the scope for the outcome; the selection inputs must not reach a later run.
            self.mode = self.mode or (TEST_MODE_TARGETED if targeted else TEST_MODE_FULL)
            self.targeted, self.named_paths = False, ()

    def outcome_fields(self) -> dict[str, Any]:
        fields: dict[str, Any] = {"test_mode": self.mode or TEST_MODE_FULL}
        if self.seconds is not None:
            fields["test_seconds"] = round(self.seconds, 3)
        if self.run_error:
            fields["test_run_error"] = self.run_error
        return fields
