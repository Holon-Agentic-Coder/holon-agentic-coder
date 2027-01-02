from __future__ import annotations

import ast
import re
import weakref
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from itertools import islice
from pathlib import PurePosixPath
from typing import Any

from sandbox_executor.acceptance_contract import normalised_criterion, report_order, structured_evidence_rows
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.adapter import parse_gh_json
from sandbox_executor.flow.github.forge import GitForge
from sandbox_executor.flow.issue_criteria import (
    MET_ROW_RE,
    RESOLUTION_MARKER_PREFIX,
    _unasked_criteria,
    asked_criteria,
    collect_issue_boxes,
    intent_criteria,
    is_among_intent_criteria,
    is_engine_comment,
    issue_attestations,
    pull_request_is_merged,
    resolve_issue_number,
)
from sandbox_executor.git_repository import GitCommandError, GitRepository

UNTICKED_WITHOUT_NEW_EVIDENCE_REASON = "unticked after an earlier met report and no new evidence was cited"
EVIDENCE_SEPARATOR = ", "
DELIVERY_PREFIX = "; to be delivered in "

_CLEARED_SECTION = ("cleared",)
_SOURCE_GLOBS = ("*.py", "*.rs", "*.ts", "*.tsx", "*.js", "*.jsx", "*.go", "*.java", "*.kt", "*.c", "*.cpp", "*.h")
_HELD_ROW_RE = re.compile(
    rf"^- unmet: (?P<criterion>.+?) \({re.escape(UNTICKED_WITHOUT_NEW_EVIDENCE_REASON)}"
    rf"(?:; evidence: (?P<evidence>.+?))?\)(?:{re.escape(DELIVERY_PREFIX)}.+)?$",
    re.MULTILINE,
)
_PYTEST_NODE_RE = re.compile(r"^[A-Za-z0-9_./-]+\.py(?:::[A-Za-z_][A-Za-z0-9_]*)+(?:\[[^\n\]]*\])?$")
_BARE_TEST_NAME_RE = re.compile(r"^(?:[A-Za-z_][A-Za-z0-9_]*::)?test_[A-Za-z0-9_]+(?:\[[^\n\]]*\])?$")
_PARAM_SUFFIX_RE = re.compile(r"\[[^\n\]]*\]$")
_LINE_SUFFIX_RE = re.compile(r":\d+(?:-\d+)?$")
_ISSUE_VIEW_CACHE: dict[int, dict[tuple[int, int], dict[str, Any]]] = {}


def _cache_issue_view(context: FlowContext, github: GitForge, number: int, issue: dict[str, Any] | None) -> None:
    run, key = id(context), (id(github), number)
    if issue is None:
        _ISSUE_VIEW_CACHE.get(run, {}).pop(key, None)
        return
    if run not in _ISSUE_VIEW_CACHE:
        _ISSUE_VIEW_CACHE[run] = {}
        weakref.finalize(context, _ISSUE_VIEW_CACHE.pop, run, None)
    _ISSUE_VIEW_CACHE[run][key] = issue


def _pop_cached_issue_view(context: FlowContext, github: GitForge, number: int) -> dict[str, Any] | None:
    return _ISSUE_VIEW_CACHE.get(id(context), {}).pop((id(github), number), None)


def is_plain_repository_path(path: str) -> bool:
    return bool(path) and not path.startswith(("-", "/")) and "\\" not in path and ".." not in PurePosixPath(path).parts


def _git_output(repo_dir: str, args: list[str]) -> str | None:
    try:
        proc = GitRepository(repo_dir).run(args, check=False)
    # why: git prints a file as it is stored, so a file that is not UTF-8 fails to decode
    except (OSError, GitCommandError, UnicodeDecodeError):
        return None
    return proc.stdout if proc.returncode == 0 else None


def _object_type_at_head(repo_dir: str, head_sha: str, path: str) -> str | None:
    if not head_sha or head_sha.startswith("-") or not is_plain_repository_path(path):
        return None
    typed = _git_output(repo_dir, ["cat-file", "-t", f"{head_sha}:{path}"])
    return None if typed is None else typed.strip()


def exists_at_head(repo_dir: str, head_sha: str, path: str) -> bool:
    return _object_type_at_head(repo_dir, head_sha, path) is not None


def file_exists_at_head(repo_dir: str, head_sha: str, path: str) -> bool:
    return _object_type_at_head(repo_dir, head_sha, path) == "blob"


def tracked_paths_at_head(repo_dir: str, head_sha: str) -> tuple[str, ...]:
    if not head_sha or head_sha.startswith("-"):
        return ()
    listed = _git_output(repo_dir, ["ls-tree", "-r", "-z", "--full-tree", "--name-only", head_sha])
    return tuple(path for path in (listed or "").split("\0") if path)


def _run_against_base(
    repo_dir: str, base_branch: str, head_sha: str, args_for: Callable[[str], list[str]]
) -> str | None:
    if not head_sha or head_sha.startswith("-") or not base_branch:
        return None
    outputs = (_git_output(repo_dir, args_for(base_ref)) for base_ref in (f"origin/{base_branch}", base_branch))
    return next((output for output in outputs if output is not None), None)


def changed_paths_at_head(repo_dir: str, base_branch: str, head_sha: str) -> tuple[str, ...] | None:
    stdout = _run_against_base(
        repo_dir, base_branch, head_sha, lambda base_ref: ["diff", "--name-only", "-z", f"{base_ref}...{head_sha}"]
    )
    return None if stdout is None else tuple(dict.fromkeys(path for path in stdout.split("\0") if path))


def deleted_or_renamed_at_head(repo_dir: str, base_branch: str, head_sha: str) -> tuple[str, ...] | None:
    args = ["diff", "--name-status", "-z", "--diff-filter=DR"]
    stdout = _run_against_base(repo_dir, base_branch, head_sha, lambda base_ref: [*args, f"{base_ref}...{head_sha}"])
    if stdout is None:
        return None
    fields = iter(stdout.split("\0"))
    # why: a rename record holds the old and the new path, a deletion record one path
    paths = [path for status in fields if status for path in islice(fields, 2 if status.startswith("R") else 1)]
    return tuple(dict.fromkeys(paths))


def resolves_to_source_code_name(repo_dir: str, head_sha: str, token: str) -> bool:
    if not head_sha or head_sha.startswith("-"):
        return False
    left, dot, right = token.partition(".")
    if not dot or not left.isidentifier() or not right.isidentifier():
        return False
    found = _git_output(repo_dir, ["grep", "-F", "-h", token, head_sha, "--", *_SOURCE_GLOBS])
    unquoted = re.compile(rf"(?<![\w\"'/`]){re.escape(left)}\.{re.escape(right)}(?![\w\"'/])")
    return any(unquoted.search(line) is not None for line in (found or "").splitlines())


def _parse_at_head(repo_dir: str, head_sha: str, path: str) -> ast.Module | None:
    source = _git_output(repo_dir, ["show", f"{head_sha}:{path}"]) if is_plain_repository_path(path) else None
    try:
        return None if source is None else ast.parse(source)
    except SyntaxError:
        return None


def _symbol_exists_in_body(body: Sequence[ast.stmt], symbols: Sequence[str]) -> bool:
    if not symbols:
        return True
    target, rest = symbols[0], symbols[1:]
    for node in body:
        if isinstance(node, ast.ClassDef) and node.name == target and _symbol_exists_in_body(node.body, rest):
            return True
        if not rest and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == target:
            return True
    return False


def _file_defines_symbols(repo_dir: str, head_sha: str, path: str, symbols: Sequence[str]) -> bool:
    tree = _parse_at_head(repo_dir, head_sha, path)
    return tree is not None and _symbol_exists_in_body(tree.body, symbols)


def _bare_test_nodes_in_file(repo_dir: str, head_sha: str, path: str, symbols: tuple[str, ...]) -> list[str]:
    tree = _parse_at_head(repo_dir, head_sha, path)
    pending: list[tuple[ast.AST, tuple[str, ...]]] = [] if tree is None else [(tree, ())]
    found: list[str] = []
    while pending:
        node, classes = pending.pop()
        if isinstance(node, ast.ClassDef):
            classes = (*classes, node.name)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            qualified = (*classes, node.name)
            if qualified[-len(symbols) :] == symbols:
                found.append("::".join((path, *qualified)))
        pending.extend((child, classes) for child in ast.iter_child_nodes(node))
    return found


def _bare_test_nodes_at_head(repo_dir: str, head_sha: str, item: str) -> tuple[str, ...]:
    plain = item.strip()
    if not head_sha or head_sha.startswith("-") or _BARE_TEST_NAME_RE.fullmatch(plain) is None:
        return ()
    symbols = tuple(_PARAM_SUFFIX_RE.sub("", plain).split("::"))
    listed = _git_output(repo_dir, ["grep", "-l", "-z", "-F", f"def {symbols[-1]}(", head_sha, "--", "*.py"])
    paths = [name.removeprefix(f"{head_sha}:") for name in (listed or "").split("\0") if name]
    return tuple(node for path in paths for node in _bare_test_nodes_in_file(repo_dir, head_sha, path, symbols))


def test_exists_at_head(repo_dir: str, head_sha: str, item: str) -> bool:
    plain = item.strip()
    if not head_sha or head_sha.startswith("-") or not plain or "\n" in plain or "\r" in plain:
        return False
    if _PYTEST_NODE_RE.fullmatch(plain) is not None:
        parts = _PARAM_SUFFIX_RE.sub("", plain).split("::")
        return _file_defines_symbols(repo_dir, head_sha, parts[0].removeprefix("./"), parts[1:])
    return bool(_bare_test_nodes_at_head(repo_dir, head_sha, plain))


def _fork_point(repo_dir: str, base_branch: str, head_sha: str) -> str:
    fork = _run_against_base(repo_dir, base_branch, head_sha, lambda base_ref: ["merge-base", base_ref, head_sha])
    return (fork or "").strip()


def cited_test_exists(repo_dir: str, base_branch: str, head_sha: str, item: str) -> bool:
    if test_exists_at_head(repo_dir, head_sha, item):
        return True
    # why: a test at the merge base that is gone from the head was deleted or renamed by this change
    return test_exists_at_head(repo_dir, _fork_point(repo_dir, base_branch, head_sha), item)


def bare_test_nodes(repo_dir: str, base_branch: str, head_sha: str, item: str) -> tuple[str, ...]:
    plain = item.strip().removeprefix("./")
    if _BARE_TEST_NAME_RE.fullmatch(plain) is None:
        return ()
    revisions = (head_sha, _fork_point(repo_dir, base_branch, head_sha))
    return tuple(dict.fromkeys(node for rev in revisions for node in _bare_test_nodes_at_head(repo_dir, rev, plain)))


def is_test_identifier(plain: str) -> bool:
    return _PYTEST_NODE_RE.fullmatch(plain) is not None or _BARE_TEST_NAME_RE.fullmatch(plain) is not None


def normalised_evidence_item(item: str) -> str:
    plain = item.strip().removeprefix("./")
    unsuffixed = (_PARAM_SUFFIX_RE if is_test_identifier(plain) else _LINE_SUFFIX_RE).sub("", plain)
    return str(PurePosixPath(unsuffixed)) if unsuffixed else ""


def resolution_marker(pr_number: str) -> str:
    return f"{RESOLUTION_MARKER_PREFIX}pr-{pr_number} -->"


def _engine_reports(issue_data: Mapping[str, Any]) -> list[str]:
    bodies = (str(c.get("body") or "") for c in issue_data.get("comments") or [] if isinstance(c, dict))
    return [body for body in bodies if is_engine_comment(body)]


def earlier_resolution_body(issue_data: Mapping[str, Any], pr_number: str) -> str:
    marker = resolution_marker(pr_number)
    return next((body for body in _engine_reports(issue_data) if marker in body), "")


def earlier_met_rows(body: str, *, with_held: bool = False) -> dict[str, list[str]]:
    structured = structured_evidence_rows(body, ("met", "held") if with_held else ("met",))
    if structured is not None:
        return structured
    rows: dict[str, list[str]] = {}
    # why: legacy resolution comments predate the structured evidence marker and remain readable
    for row_re in (MET_ROW_RE, _HELD_ROW_RE) if with_held else (MET_ROW_RE,):
        for row in row_re.finditer(body):
            cited = row.group("evidence").split(EVIDENCE_SEPARATOR) if row.group("evidence") else []
            rows[normalised_criterion(row.group("criterion"))] = cited
    return rows


@dataclass(frozen=True)
class EarlierReports:
    met: dict[str, list[str]]
    cleared: dict[str, list[str]]
    engine_ticks: dict[str, list[str]]
    next_order: int


def _next_report_order(own_body: str, other_bodies: Iterable[str]) -> int:
    own_order = report_order(own_body)
    newest_other = max(map(report_order, other_bodies), default=-1)
    return own_order if own_order > newest_other else newest_other + 1


def read_earlier_reports(
    issue_data: Mapping[str, Any], pr_number: str, intent_criteria: tuple[str, ...]
) -> EarlierReports:
    own_marker = resolution_marker(pr_number)
    reports = _engine_reports(issue_data)
    met: dict[str, list[str]] = {}
    cleared: dict[str, list[str]] = {}
    engine_ticks: dict[str, list[str]] = {}
    # why: a report is patched in place, so the place of its comment does not tell which report is the newest
    for body in sorted(reports, key=report_order):
        met_rows, judged_rows = earlier_met_rows(body), earlier_met_rows(body, with_held=True)
        cleared_rows = structured_evidence_rows(body, _CLEARED_SECTION) or {}
        for key in (*cleared_rows, *judged_rows):
            engine_ticks.pop(key, None)
            # why: this flow never judges a criterion of another intent, so it leaves the tick of that pull request
            if own_marker not in body and not is_among_intent_criteria(key, intent_criteria):
                continue
            section, named = (met, judged_rows[key]) if key in judged_rows else (cleared, cleared_rows[key])
            # why: evidence of every earlier met report stays known, so citing an older item is never new evidence
            section[key] = list(dict.fromkeys((*met.pop(key, ()), *cleared.pop(key, ()), *named)))
            if key in met_rows:
                engine_ticks[key] = met_rows[key]
    next_order = _next_report_order(
        earlier_resolution_body(issue_data, pr_number), (body for body in reports if own_marker not in body)
    )
    return EarlierReports(met=met, cleared=cleared, engine_ticks=engine_ticks, next_order=next_order)


@dataclass(frozen=True)
class AskedIssueState:
    boxes: tuple[dict[str, Any], ...]
    earlier_met: dict[str, list[str]]
    intent_criteria: tuple[str, ...]
    split_part: str = ""
    judged_at_root: tuple[str, ...] = ()
    unasked: tuple[dict[str, Any], ...] = ()

    @property
    def criteria(self) -> list[str]:
        return [str(box["text"]) for box in self.boxes]


@dataclass(frozen=True)
class HeadEvalContext:
    repo_dir: str
    base_branch: str
    head_sha: str
    ci_green: bool


def read_asked_issue_state(context: FlowContext, github: GitForge, pr_number: str = "") -> AskedIssueState | str | None:
    number = resolve_issue_number(context)
    if number is None:
        return None
    unreadable = f"linked issue #{number} could not be read"
    if not github.available:
        return f"{unreadable}: the GitHub CLI is unavailable"
    issue = _pop_cached_issue_view(context, github, number)
    if issue is None:
        try:
            proc = github.gh(["issue", "view", str(number), "--json", "body,comments"])
        except (OSError, ValueError) as exc:
            return f"{unreadable}: {type(exc).__name__}"
        issue = parse_gh_json(proc.stdout) if proc.returncode == 0 else None
        if not isinstance(issue, dict):
            return f"{unreadable} (gh exit code {proc.returncode})"
    attested, _unconfirmed = issue_attestations(issue, pr_number, partial(pull_request_is_merged, github))
    listed_intent, all_boxes = intent_criteria(context), collect_issue_boxes(issue)
    boxes = tuple(asked_criteria(all_boxes, listed_intent, attested))
    unasked = _unasked_criteria(all_boxes, listed_intent, attested)
    earlier = read_earlier_reports(issue, pr_number, listed_intent)
    return AskedIssueState(boxes, earlier.met, listed_intent, unasked=unasked)


def read_pull_request_base(github: GitForge, pr_number: str) -> str | None:
    try:
        proc = github.gh(["pr", "view", pr_number, "--json", "baseRefName"])
    except (OSError, ValueError):
        return None
    view = parse_gh_json(proc.stdout) if proc.returncode == 0 else None
    return str(view.get("baseRefName") or "").strip() if isinstance(view, dict) else None
