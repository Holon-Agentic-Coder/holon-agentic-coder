from __future__ import annotations

import ast
import json
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import PurePosixPath
from typing import Any

from sandbox_executor.acceptance_contract import normalised_criterion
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
EVIDENCE_MARKER_PREFIX = "<!-- holon-acceptance-evidence:"
EVIDENCE_SEPARATOR = ", "
REPORT_ORDER_KEY = "order"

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


def _git_output(repo_dir: str, args: list[str]) -> str | None:
    try:
        proc = GitRepository(repo_dir).run(args, check=False)
    except (OSError, GitCommandError):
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
    repo = GitRepository(repo_dir)
    for base_ref in (f"origin/{base_branch}", base_branch):
        try:
            proc = repo.run(args_for(base_ref), check=False)
        except (OSError, GitCommandError):
            return None
        if proc.returncode == 0:
            return proc.stdout
    return None


def changed_paths_at_head(repo_dir: str, base_branch: str, head_sha: str) -> tuple[str, ...] | None:
    stdout = _run_against_base(
        repo_dir, base_branch, head_sha, lambda base_ref: ["diff", "--name-only", f"{base_ref}...{head_sha}"]
    )
    if stdout is None:
        return None
    return tuple(dict.fromkeys(line.strip() for line in stdout.splitlines() if line.strip()))


def deleted_or_renamed_at_head(repo_dir: str, base_branch: str, head_sha: str) -> tuple[str, ...] | None:
    stdout = _run_against_base(
        repo_dir,
        base_branch,
        head_sha,
        lambda base_ref: ["diff", "--name-status", "--diff-filter=DR", f"{base_ref}...{head_sha}"],
    )
    if stdout is None:
        return None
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
    source = _git_output(repo_dir, ["show", f"{head_sha}:{path}"])
    if source is None:
        return None
    try:
        return ast.parse(source)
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
    listed = _git_output(repo_dir, ["grep", "-l", "-F", f"def {fn_name}(", head_sha, "--", "*.py"])
    prefix = f"{head_sha}:"
    for line in (listed or "").splitlines():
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


def cited_test_exists(repo_dir: str, base_branch: str, head_sha: str, item: str) -> bool:
    if test_exists_at_head(repo_dir, head_sha, item):
        return True
    fork = _run_against_base(repo_dir, base_branch, head_sha, lambda base_ref: ["merge-base", base_ref, head_sha])
    # why: a test at the merge base that is gone from the head was deleted or renamed by this change
    return fork is not None and test_exists_at_head(repo_dir, fork.strip(), item)


def is_test_identifier(plain: str) -> bool:
    return _PYTEST_NODE_RE.fullmatch(plain) is not None or _BARE_TEST_NAME_RE.fullmatch(plain) is not None


def normalised_evidence_item(item: str) -> str:
    plain = item.strip().removeprefix("./")
    suffix_re = _PARAM_SUFFIX_RE if is_test_identifier(plain) else _LINE_SUFFIX_RE
    unsuffixed = suffix_re.sub("", plain)
    return str(PurePosixPath(unsuffixed)) if unsuffixed else ""


def _is_same_evidence(item: str, other: str) -> bool:
    # why: a bare test name is the tail of its own node id, so both spellings name one test
    parts = (normalised_evidence_item(item).split("::"), normalised_evidence_item(other).split("::"))
    shorter, longer = sorted(parts, key=len)
    return longer[-len(shorter) :] == shorter


def resolution_marker(pr_number: str) -> str:
    return f"{RESOLUTION_MARKER_PREFIX}pr-{pr_number} -->"


def earlier_resolution_body(issue_data: Mapping[str, Any], pr_number: str) -> str:
    marker = resolution_marker(pr_number)
    bodies = (str(c.get("body") or "") for c in issue_data.get("comments") or [] if isinstance(c, dict))
    return next((body for body in bodies if marker in body), "")


def _evidence_payload(body: str) -> dict[str, Any] | None:
    match = _EVIDENCE_MARKER_RE.search(body)
    if match is None:
        return None
    try:
        payload = json.loads(match.group("payload"))
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


def report_order(body: str) -> int:
    order = (_evidence_payload(body) or {}).get(REPORT_ORDER_KEY)
    return order if isinstance(order, int) else 0


def structured_evidence_rows(body: str, sections: Iterable[str]) -> dict[str, list[str]] | None:
    payload = _evidence_payload(body)
    if payload is None:
        return None
    rows: dict[str, list[str]] = {}
    for section in sections:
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
    named_earlier = tuple(earlier_items)
    new_items = [item for item in cited if not any(_is_same_evidence(item, named) for named in named_earlier)]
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
