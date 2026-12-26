from __future__ import annotations

import ast
import json
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import PurePosixPath
from typing import Any

from sandbox_executor.acceptance_contract import CriterionVerdict, normalised_criterion
from sandbox_executor.flow.issue_criteria import MET_ROW_RE, RESOLUTION_MARKER_PREFIX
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


def changed_paths_at_head(repo_dir: str, base_branch: str, head_sha: str) -> tuple[str, ...]:
    if not head_sha or head_sha.startswith("-") or not base_branch:
        return ()
    repo = GitRepository(repo_dir)
    for base_ref in (f"origin/{base_branch}", base_branch):
        try:
            proc = repo.run(["diff", "--name-only", f"{base_ref}...{head_sha}"], check=False)
        except (OSError, GitCommandError):
            return ()
        if proc.returncode == 0:
            paths = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
            return tuple(dict.fromkeys(paths))
    return ()


def deleted_or_renamed_at_head(repo_dir: str, base_branch: str, head_sha: str) -> tuple[str, ...]:
    if not head_sha or head_sha.startswith("-") or not base_branch:
        return ()
    repo = GitRepository(repo_dir)
    for base_ref in (f"origin/{base_branch}", base_branch):
        try:
            proc = repo.run(["diff", "--name-status", "--diff-filter=DR", f"{base_ref}...{head_sha}"], check=False)
        except (OSError, GitCommandError):
            return ()
        if proc.returncode == 0:
            paths: list[str] = []
            for line in proc.stdout.splitlines():
                parts = line.split("\t")
                if len(parts) >= 2:
                    paths.extend(p.strip() for p in parts[1:] if p.strip())
            return tuple(dict.fromkeys(paths))
    return ()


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


def _read_file_at_head(repo_dir: str, head_sha: str, path: str) -> str | None:
    if not is_plain_repository_path(path):
        return None
    try:
        proc = GitRepository(repo_dir).run(["show", f"{head_sha}:{path}"], check=False)
    except (OSError, GitCommandError):
        return None
    return proc.stdout if proc.returncode == 0 else None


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
    source = _read_file_at_head(repo_dir, head_sha, path)
    if source is None:
        return False
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return False
    return _symbol_exists_in_body(tree.body, symbols)


def _bare_test_defined_in_file(repo_dir: str, head_sha: str, path: str, symbols: Sequence[str]) -> bool:
    if len(symbols) > 1:
        return _file_defines_symbols(repo_dir, head_sha, path, symbols)
    source = _read_file_at_head(repo_dir, head_sha, path)
    if source is None:
        return False
    try:
        tree = ast.parse(source)
    except SyntaxError:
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
    if not verdict.evidence:
        return False, EMPTY_EVIDENCE_REASON
    for item in verdict.evidence:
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
    sections = ("met", "held") if with_held else ("met",)
    rows: dict[str, list[str]] = {}
    for section in sections:
        entries = payload.get(section)
        if not isinstance(entries, dict):
            continue
        for key, items in entries.items():
            if isinstance(key, str) and isinstance(items, list) and all(isinstance(item, str) for item in items):
                rows[key] = list(items)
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
