from __future__ import annotations

import ast
import os
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

CommandRunner = Callable[[str, tuple[str, ...]], int]

UV_LOCK_COMMAND: tuple[str, ...] = ("uv", "lock")

_TOP_LEVEL_DEFINITION = ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef

_REQUIRED_FIELDS: dict[str, tuple[str, ...]] = {
    "delete_file": ("path",),
    "replace_import": ("path", "old", "new"),
    "replace_text": ("path", "old", "new"),
    "ruff_format": ("path",),
    "move_symbol": ("path", "target_path", "symbol"),
    "uv_lock": (),
}


@dataclass(frozen=True)
class _Codemod:
    op: str
    path: str
    old: str = ""
    new: str = ""
    target: str = ""
    symbol: str = ""
    reexport: bool = False


def _touched_paths(codemod: _Codemod) -> list[str]:
    return [path for path in (codemod.path, codemod.target) if path]


def _escapes_worktree(path: str) -> bool:
    normalized = os.path.normpath(path)
    return os.path.isabs(normalized) or normalized == ".." or normalized.startswith(f"..{os.sep}")


def _required_strings_refusal(op: str, item: dict[str, Any], required: tuple[str, ...]) -> str | None:
    if not all(isinstance(item.get(key), str) and str(item[key]).strip() for key in required):
        return f"codemod '{op}' needs string fields: {', '.join(required)}"
    return None


def _codemod_from_item(op: str, item: dict[str, Any], path: str, target: str) -> _Codemod:
    return _Codemod(
        op=op,
        path=path,
        old=str(item.get("old") or "").strip(),
        new=str(item.get("new") or "").strip(),
        target=target,
        symbol=str(item.get("symbol") or "").strip(),
        reexport=bool(item.get("reexport") or False),
    )


def _parse_codemod(item: Any) -> tuple[_Codemod | None, str | None]:
    if not isinstance(item, dict):
        return None, "every codemod entry must be a JSON object"
    op = str(item.get("op") or "").strip()
    if op not in _REQUIRED_FIELDS:
        return None, f"unsupported codemod op: {item.get('op')!r}"
    required = _REQUIRED_FIELDS[op]
    if (refusal := _required_strings_refusal(op, item, required)) is not None:
        return None, refusal
    path = "uv.lock" if op == "uv_lock" else str(item["path"]).strip()
    target = str(item.get("target_path") or "").strip()
    for candidate in (path, target):
        if candidate and _escapes_worktree(candidate):
            return None, f"codemod target path escapes the target worktree: {candidate}"
    return _codemod_from_item(op, item, path, target), None


def _validated_codemods(items: list[Any]) -> tuple[list[_Codemod], str | None]:
    ops: list[_Codemod] = []
    for item in items:
        parsed, refusal = _parse_codemod(item)
        if parsed is None or refusal is not None:
            return [], refusal or "invalid codemod entry"
        ops.append(parsed)
    return ops, None


def _is_blank(line: str) -> bool:
    return line.strip() == ""


def _definition_matches(lines: list[str], symbol_name: str) -> list[_TOP_LEVEL_DEFINITION]:
    tree = ast.parse("".join(lines))
    matches: list[_TOP_LEVEL_DEFINITION] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == symbol_name:
            matches.append(node)
    return matches


def _definition_span(node: _TOP_LEVEL_DEFINITION) -> range:
    end = node.end_lineno if node.end_lineno is not None else node.lineno
    first = min([node.lineno, *(decorator.lineno for decorator in node.decorator_list)])
    return range(first - 1, end)


def _collapse_blank_run_at(lines: list[str], at: int) -> list[str]:
    # why: only the blank run at the removal splice is collapsed; distant formatting is left to the ruff_format op
    start = min(at, len(lines))
    while start > 0 and _is_blank(lines[start - 1]):
        start -= 1
    end = max(start, at)
    while end < len(lines) and _is_blank(lines[end]):
        end += 1
    if end - start > 2:
        del lines[start + 2 : end]
    return lines


def _collapse_splice(source_lines: list[str], span: range) -> list[str]:
    remaining = [line for index, line in enumerate(source_lines) if index not in span]
    return _collapse_blank_run_at(remaining, span.start)


def _reexport_module(target_path: str) -> str:
    stem = target_path[: -len(".py")] if target_path.endswith(".py") else target_path
    return stem.replace(os.sep, ".").replace("/", ".")


def _with_reexport_line(lines: list[str], target_path: str, symbol_name: str) -> list[str]:
    import_line = f"from {_reexport_module(target_path)} import {symbol_name}\n"
    if import_line in lines:
        return lines
    import_positions = [index for index, line in enumerate(lines) if line.startswith(("from ", "import "))]
    insert_at = import_positions[-1] + 1 if import_positions else 0
    block = [*lines[:insert_at]]
    # why: the re-export gets its own blank-line section because ruff isort otherwise flags the block with I001
    if block and not _is_blank(block[-1]):
        block.append("\n")
    block.append(import_line)
    return [*block, *lines[insert_at:]]


def _trailing_content(lines: list[str]) -> list[str]:
    trimmed = list(lines)
    while trimmed and _is_blank(trimmed[-1]):
        trimmed.pop()
    return trimmed


def _append_definition(target_lines: list[str], block: list[str]) -> list[str]:
    result = _trailing_content(target_lines)
    if result:
        result += ["\n", "\n"]
    result += block
    if result and not result[-1].endswith("\n"):
        result[-1] += "\n"
    return result


def _read_lines(path: str) -> list[str]:
    if not os.path.isfile(path):
        return []
    with open(path, encoding="utf-8") as handle:
        return handle.read().splitlines(keepends=True)


def _write_lines(path: str, lines: list[str]) -> None:
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("".join(lines))


def _moved_symbol_refusal(matches: list[_TOP_LEVEL_DEFINITION], source_path: str, symbol_name: str) -> str | None:
    if not matches:
        return f"move_symbol found no top-level definition '{symbol_name}' in {source_path}"
    if len(matches) > 1:
        return f"move_symbol found {len(matches)} top-level definitions of '{symbol_name}' in {source_path}"
    return None


def _safe_definition_matches(
    lines: list[str], symbol_name: str, source_path: str
) -> tuple[list[_TOP_LEVEL_DEFINITION], str | None]:
    try:
        return _definition_matches(lines, symbol_name), None
    except SyntaxError as exc:
        # why: SyntaxError is not a ValueError, so without this refusal it would escape the executor rollback
        return [], f"move_symbol cannot parse {source_path}: line {exc.lineno}: {exc.msg}"


def _duplicate_target_refusal(
    target_path: str, target_matches: list[_TOP_LEVEL_DEFINITION], symbol_name: str
) -> str | None:
    if target_matches:
        return f"move_symbol found '{symbol_name}' already defined in {target_path}"
    return None


def _apply_move_symbol(
    repo_dir: str, source_path: str, target_path: str, symbol_name: str, reexport: bool = False
) -> str | None:
    source_abs = os.path.join(repo_dir, source_path)
    source_lines = _read_lines(source_abs)
    matches, parse_refusal = _safe_definition_matches(source_lines, symbol_name, source_path)
    if parse_refusal is not None:
        return parse_refusal
    if (refusal := _moved_symbol_refusal(matches, source_path, symbol_name)) is not None:
        return refusal
    target_abs = os.path.join(repo_dir, target_path)
    target_lines = _read_lines(target_abs)
    target_matches, parse_refusal = _safe_definition_matches(target_lines, symbol_name, target_path)
    if parse_refusal is not None:
        return parse_refusal
    if (refusal := _duplicate_target_refusal(target_path, target_matches, symbol_name)) is not None:
        return refusal
    node = matches[0]
    span = _definition_span(node)
    block = source_lines[span.start : span.stop]
    remaining = _trailing_content(_collapse_splice(source_lines, span))
    if reexport:
        remaining = _with_reexport_line(remaining, target_path, symbol_name)
    _write_lines(source_abs, remaining)
    os.makedirs(os.path.dirname(target_abs) or repo_dir, exist_ok=True)
    _write_lines(target_abs, _append_definition(target_lines, block))
    return None


def _subprocess_runner(repo_dir: str, argv: tuple[str, ...]) -> int:
    result = subprocess.run(argv, cwd=repo_dir, capture_output=True, text=True, check=False)
    return result.returncode


def _apply_uv_lock(repo_dir: str, runner: CommandRunner | None = None) -> str | None:
    exit_code = (runner or _subprocess_runner)(repo_dir, UV_LOCK_COMMAND)
    if exit_code != 0:
        return f"uv lock failed with exit code {exit_code}"
    return None
