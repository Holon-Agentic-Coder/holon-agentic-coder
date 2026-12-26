from __future__ import annotations

import ast
import json
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import PurePosixPath
from typing import Any

from sandbox_executor.acceptance_contract import CriterionVerdict, normalised_criterion
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.adapter import parse_gh_json
from sandbox_executor.flow.github.forge import GitForge
from sandbox_executor.flow.issue_criteria import (
    MET_ROW_RE,
    RESOLUTION_MARKER_PREFIX,
    asked_criteria,
    collect_issue_boxes,
    intent_criteria,
    issue_attestations,
    pull_request_is_merged,
    resolve_issue_number,
)
from sandbox_executor.git_repository import GitCommandError, GitRepository

UNTICKED_WITHOUT_NEW_EVIDENCE_REASON = "unticked after an earlier met report and no new evidence was cited"
EMPTY_EVIDENCE_REASON = "met verdict cited no evidence"
MISSING_EVIDENCE_REASON = "cited evidence does not exist at head"
EVIDENCE_MARKER_PREFIX = "<!-- holon-acceptance-evidence:"
EVIDENCE_SEPARATOR = ", "

_SOURCE_GLOBS = ("*.py", "*.rs", "*.ts", "*.tsx", "*.js", "*.jsx", "*.go", "*.java", "*.kt", "*.c", "*.cpp", "*.h")
_HELD_ROW_RE = re.compile(
    rf"^- unmet: (?P<criterion>.+?) \({re.escape(UNTICKED_WITHOUT_NEW_EVIDENCE_REASON)}"
    r"(?:; evidence: (?P<evidence>.+))?\)$",
    re.MULTILINE,
)
_EVIDENCE_MARKER_RE = re.compile(rf"{re.escape(EVIDENCE_MARKER_PREFIX)}(?P<payload>.+?) -->")
_PYTEST_NODE_RE = re.compile(r"^[A-Za-z0-9_./-]+\.py(?:::[A-Za-z_][A-Za-z0-9_]*)+(?:\[[^\n\]]*\])?$")
_BARE_TEST_NAME_RE = re.compile(r"^(?:[A-Za-z_][A-Za-z0-9_]*::)?test_[A-Za-z0-9_]+(?:\[[^\n\]]*\])?$")
_PARAM_SUFFIX_RE = re.compile(r"\[[^\n\]]*\]$")
_LINE_SUFFIX_RE = re.compile(r":\d+(?:-\d+)?$")


def is_plain_repository_path(path: str) -> bool:
    if not path or path.startswith(("-", "/")) or "\\" in path:
        return False
    return ".." not in PurePosixPath(path).parts


def exists_at_head(repo_dir: str, head_sha: str, path: str) -> bool:
    if not head_sha or head_sha.startswith("-") or not is_plain_repository_path(path):
        return False
    try:
        listed = GitRepository(repo_dir).run(["cat-file", "-e", f"{head_sha}:{path}"], check=False)
    except (OSError, GitCommandError):
        return False
    return listed.returncode == 0


def _run_base_diff(repo_dir: str, base_branch: str, head_sha: str, diff_args: Sequence[str]) -> str | None:
    if not head_sha or head_sha.startswith("-") or not base_branch:
        return None
    repo = GitRepository(repo_dir)
    for base_ref in (f"origin/{base_branch}", base_branch):
        try:
            proc = repo.run(["diff", *diff_args, f"{base_ref}...{head_sha}"], check=False)
        except (OSError, GitCommandError):
            return None
        if proc.returncode == 0:
            return proc.stdout
    return None


def changed_paths_at_head(repo_dir: str, base_branch: str, head_sha: str) -> tuple[str, ...]:
    stdout = _run_base_diff(repo_dir, base_branch, head_sha, ("--name-only",))
    if stdout is None:
        return ()
    return tuple(dict.fromkeys(line.strip() for line in stdout.splitlines() if line.strip()))


def deleted_or_renamed_at_head(repo_dir: str, base_branch: str, head_sha: str) -> tuple[str, ...]:
    stdout = _run_base_diff(repo_dir, base_branch, head_sha, ("--name-status", "--diff-filter=DR"))
    if stdout is None:
        return ()
    paths = [p.strip() for line in stdout.splitlines() for p in line.split("\t")[1:] if p.strip()]
    return tuple(dict.fromkeys(paths))


def resolves_to_source_code_name(repo_dir: str, head_sha: str, token: str) -> bool:
    if not head_sha or head_sha.startswith("-"):
        return False
    left, dot, right = token.partition(".")
    if not dot or not left.isidentifier() or not right.isidentifier():
        return False
    try:
        proc = GitRepository(repo_dir).run(
            ["grep", "-F", "-h", token, head_sha, "--", *_SOURCE_GLOBS],
            check=False,
        )
    except (OSError, GitCommandError):
        return False
    if proc.returncode != 0:
        return False
    unquoted = re.compile(rf"(?<![\w\"'/`]){re.escape(left)}\.{re.escape(right)}(?![\w\"'/])")
    return any(unquoted.search(line) is not None for line in proc.stdout.splitlines())


def _parse_at_head(repo_dir: str, head_sha: str, path: str) -> ast.Module | None:
    if not is_plain_repository_path(path):
        return None
    try:
        proc = GitRepository(repo_dir).run(["show", f"{head_sha}:{path}"], check=False)
    except (OSError, GitCommandError):
        return None
    if proc.returncode != 0:
        return None
    try:
        return ast.parse(proc.stdout)
    except SyntaxError:
        return None


def _symbol_exists_in_body(body: Sequence[ast.stmt], symbols: Sequence[str]) -> bool:
    if not symbols:
        return True
    target, rest = symbols[0], symbols[1:]
    for node in body:
        if (
            isinstance(node, ast.ClassDef)
            and node.name == target
            and (not rest or _symbol_exists_in_body(node.body, rest))
        ):
            return True
        if not rest and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == target:
            return True
    return False


def _file_defines_symbols(repo_dir: str, head_sha: str, path: str, symbols: Sequence[str]) -> bool:
    tree = _parse_at_head(repo_dir, head_sha, path)
    return tree is not None and _symbol_exists_in_body(tree.body, symbols)


def _bare_test_defined_in_file(repo_dir: str, head_sha: str, path: str, symbols: Sequence[str]) -> bool:
    if len(symbols) > 1:
        return _file_defines_symbols(repo_dir, head_sha, path, symbols)
    tree = _parse_at_head(repo_dir, head_sha, path)
    if tree is None:
        return False
    target = symbols[0]
    return any(
        isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == target for node in ast.walk(tree)
    )


def _bare_test_exists_at_head(repo_dir: str, head_sha: str, symbols: Sequence[str]) -> bool:
    fn_name = symbols[-1]
    try:
        proc = GitRepository(repo_dir).run(
            ["grep", "-l", "-F", f"def {fn_name}(", head_sha, "--", "*.py"],
            check=False,
        )
    except (OSError, GitCommandError):
        return False
    if proc.returncode != 0:
        return False
    prefix = f"{head_sha}:"
    for line in proc.stdout.splitlines():
        rel_path = line.removeprefix(prefix).strip()
        if rel_path and _bare_test_defined_in_file(repo_dir, head_sha, rel_path, symbols):
            return True
    return False


def test_exists_at_head(repo_dir: str, head_sha: str, item: str) -> bool:
    plain = item.strip()
    if not head_sha or head_sha.startswith("-") or not plain or "\n" in plain or "\r" in plain:
        return False
    if _PYTEST_NODE_RE.fullmatch(plain) is not None:
        unparam = _PARAM_SUFFIX_RE.sub("", plain)
        parts = unparam.split("::")
        file_path = parts[0].removeprefix("./")
        return _file_defines_symbols(repo_dir, head_sha, file_path, parts[1:])
    if _BARE_TEST_NAME_RE.fullmatch(plain) is not None:
        unparam = _PARAM_SUFFIX_RE.sub("", plain)
        return _bare_test_exists_at_head(repo_dir, head_sha, unparam.split("::"))
    return False


def _is_test_identifier(plain: str) -> bool:
    return _PYTEST_NODE_RE.fullmatch(plain) is not None or _BARE_TEST_NAME_RE.fullmatch(plain) is not None


def evidence_item_exists_at_head(
    item: str,
    *,
    changed_paths: Iterable[str],
    deleted_or_renamed_paths: Iterable[str],
    path_exists_at_head: Callable[[str], bool],
    test_exists_at_head: Callable[[str], bool],
) -> bool:
    raw = item.strip()
    if not raw or "\n" in raw or "\r" in raw:
        return False
    plain = raw.removeprefix("./")
    if _is_test_identifier(plain):
        return bool(test_exists_at_head(plain))
    path = _LINE_SUFFIX_RE.sub("", plain)
    if not is_plain_repository_path(path):
        return False
    known_paths = {p.removeprefix("./") for p in (*changed_paths, *deleted_or_renamed_paths)}
    return path in known_paths or bool(path_exists_at_head(path))


def validate_met_evidence(
    verdict: CriterionVerdict,
    *,
    changed_paths: Iterable[str],
    deleted_or_renamed_paths: Iterable[str],
    path_exists_at_head: Callable[[str], bool],
    test_exists_at_head: Callable[[str], bool],
) -> tuple[bool, str]:
    items = tuple(dict.fromkeys((*verdict.evidence, *verdict.run_only_paths)))
    if not items:
        return False, EMPTY_EVIDENCE_REASON
    for item in items:
        if not evidence_item_exists_at_head(
            item,
            changed_paths=changed_paths,
            deleted_or_renamed_paths=deleted_or_renamed_paths,
            path_exists_at_head=path_exists_at_head,
            test_exists_at_head=test_exists_at_head,
        ):
            return False, f"{MISSING_EVIDENCE_REASON}: {item}"
    return True, ""


def resolution_marker(pr_number: str) -> str:
    return f"{RESOLUTION_MARKER_PREFIX}pr-{pr_number} -->"


def earlier_resolution_body(issue_data: Mapping[str, Any], pr_number: str) -> str:
    marker = resolution_marker(pr_number)
    bodies = (str(c.get("body") or "") for c in issue_data.get("comments") or [] if isinstance(c, dict))
    return next((body for body in bodies if marker in body), "")


def _structured_evidence_rows(body: str, *, with_held: bool) -> dict[str, list[str]] | None:
    match = _EVIDENCE_MARKER_RE.search(body)
    if match is None:
        return None
    try:
        payload = json.loads(match.group("payload"))
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    rows: dict[str, list[str]] = {}
    for section in ("met", "held") if with_held else ("met",):
        entries = payload.get(section)
        if isinstance(entries, dict):
            rows.update(
                {
                    key: list(items)
                    for key, items in entries.items()
                    if isinstance(key, str) and isinstance(items, list) and all(isinstance(i, str) for i in items)
                }
            )
    return rows


def earlier_met_rows(body: str, *, with_held: bool = False) -> dict[str, list[str]]:
    structured = _structured_evidence_rows(body, with_held=with_held)
    if structured is not None:
        return structured
    rows: dict[str, list[str]] = {}
    # why: legacy resolution comments predate the structured evidence marker and remain readable
    for row_re in (MET_ROW_RE, _HELD_ROW_RE) if with_held else (MET_ROW_RE,):
        for row in row_re.finditer(body):
            cited = row.group("evidence").split(EVIDENCE_SEPARATOR) if row.group("evidence") else []
            rows[normalised_criterion(row.group("criterion"))] = cited
    return rows


def repeats_earlier_met_report(
    text: str,
    cited: Iterable[str],
    earlier_met: Mapping[str, Iterable[str]],
    *,
    evidence_exists_at_head: Callable[[str], bool] | None = None,
) -> bool:
    earlier_items = earlier_met.get(normalised_criterion(text))
    if earlier_items is None:
        return False
    earlier_set = {item.strip() for item in earlier_items}
    new_items = [item for item in cited if item.strip() not in earlier_set]
    if evidence_exists_at_head is None:
        return True
    return not any(evidence_exists_at_head(item) for item in new_items)


@dataclass(frozen=True)
class AskedIssueState:
    boxes: tuple[dict[str, Any], ...]
    earlier_met: dict[str, list[str]]
    intent_criteria: tuple[str, ...]

    @property
    def criteria(self) -> list[str]:
        return [str(box["text"]) for box in self.boxes]


@dataclass(frozen=True)
class HeadEvalContext:
    repo_dir: str
    base_branch: str
    head_sha: str
    ci_green: bool


def ci_status_green(ci_status: Any, tests_failed: bool = False) -> bool:
    if tests_failed or not isinstance(ci_status, dict) or ci_status.get("measured") is False:
        return False
    if ci_status.get("all_passed") is True:
        return True
    return ci_status.get("failed") == 0 and ci_status.get("pending") == 0 and int(ci_status.get("total") or 0) > 0


def read_asked_issue_state(context: FlowContext, github: GitForge, pr_number: str = "") -> AskedIssueState | str | None:
    number = resolve_issue_number(context)
    if number is None:
        return None
    unreadable = f"linked issue #{number} could not be read"
    if not github.available:
        return f"{unreadable}: the GitHub CLI is unavailable"
    try:
        proc = github.gh(["issue", "view", str(number), "--json", "body,comments"])
    except (OSError, ValueError) as exc:
        return f"{unreadable}: {type(exc).__name__}"
    issue = parse_gh_json(proc.stdout) if proc.returncode == 0 else None
    if not isinstance(issue, dict):
        return f"{unreadable} (gh exit code {proc.returncode})"
    attested, _unconfirmed = issue_attestations(issue, pr_number, partial(pull_request_is_merged, github))
    listed_intent = intent_criteria(context)
    boxes = asked_criteria(collect_issue_boxes(issue), listed_intent, attested)
    earlier = earlier_met_rows(earlier_resolution_body(issue, pr_number), with_held=True) if pr_number else {}
    return AskedIssueState(boxes=tuple(boxes), earlier_met=earlier, intent_criteria=listed_intent)
