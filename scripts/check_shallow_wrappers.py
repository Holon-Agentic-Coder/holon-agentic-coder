#!/usr/bin/env python3
from __future__ import annotations

import argparse
import ast
import json
import os
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SCAN_ROOT = REPO_ROOT / "apps" / "sandbox-executor" / "src"
DEFAULT_SCAN_ROOTS: tuple[Path, ...] = (
    REPO_ROOT / "apps" / "sandbox-executor" / "src",
    REPO_ROOT / "scripts",
    REPO_ROOT / "integration_test",
)
MAX_WRAPPER_LINES = 5
DEFAULT_MAX_WRAPPER_COUNT = 332
DEFAULT_MAX_WRAPPER_RATIO = 0.0845

_EXCLUDED_DECORATORS = frozenset(
    {
        "property",
        "overload",
        "typing.overload",
        "abstractmethod",
        "abc.abstractmethod",
    }
)


@dataclass(frozen=True)
class WrapperFinding:
    path: str
    lineno: int
    end_lineno: int
    name: str
    line_count: int

    def to_dict(self) -> dict[str, object]:
        return {
            "path": self.path,
            "lineno": self.lineno,
            "end_lineno": self.end_lineno,
            "name": self.name,
            "line_count": self.line_count,
        }


@dataclass(frozen=True)
class RatchetReport:
    files_scanned: int
    total_functions: int
    wrappers: tuple[WrapperFinding, ...]
    max_count: int
    max_ratio: float

    @property
    def wrapper_count(self) -> int:
        return len(self.wrappers)

    @property
    def wrapper_ratio(self) -> float:
        if self.total_functions == 0:
            return 0.0
        return self.wrapper_count / self.total_functions

    @property
    def count_exceeded(self) -> bool:
        return self.wrapper_count > self.max_count

    @property
    def ratio_exceeded(self) -> bool:
        return self.wrapper_ratio > self.max_ratio

    @property
    def passed(self) -> bool:
        return not self.count_exceeded and not self.ratio_exceeded

    def to_dict(self) -> dict[str, object]:
        return {
            "files_scanned": self.files_scanned,
            "total_functions": self.total_functions,
            "wrapper_count": self.wrapper_count,
            "wrapper_ratio": round(self.wrapper_ratio, 6),
            "max_count": self.max_count,
            "max_ratio": self.max_ratio,
            "passed": self.passed,
            "wrappers": [finding.to_dict() for finding in self.wrappers],
        }


def _dotted_name(expr: ast.expr) -> str:
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute):
        prefix = _dotted_name(expr.value)
        return f"{prefix}.{expr.attr}" if prefix else expr.attr
    if isinstance(expr, ast.Call):
        return _dotted_name(expr.func)
    return ""


def _strip_docstring(body: list[ast.stmt]) -> list[ast.stmt]:
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        return body[1:]
    return body


def _is_stub_statement(stmt: ast.stmt) -> bool:
    if isinstance(stmt, ast.Pass):
        return True
    return isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and stmt.value.value is Ellipsis


def _is_forwarding_expr(expr: ast.expr) -> bool:
    if isinstance(expr, ast.Call):
        return True
    if isinstance(expr, (ast.Await, ast.Subscript, ast.Attribute)):
        return _is_forwarding_expr(expr.value)
    if isinstance(expr, ast.BoolOp):
        return any(_is_forwarding_expr(value) for value in expr.values)
    return False


def _is_shallow_wrapper(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    if node.end_lineno is None or any(
        _dotted_name(decorator) in _EXCLUDED_DECORATORS for decorator in node.decorator_list
    ):
        return False
    if not 1 <= node.end_lineno - node.lineno + 1 <= MAX_WRAPPER_LINES:
        return False
    statements = _strip_docstring(node.body)
    if len(statements) != 1 or _is_stub_statement(statements[0]):
        return False
    stmt = statements[0]
    if isinstance(stmt, ast.Return):
        return stmt.value is not None and _is_forwarding_expr(stmt.value)
    if isinstance(stmt, ast.Expr):
        value = stmt.value
        return isinstance(value, ast.Call) or (isinstance(value, ast.Await) and isinstance(value.value, ast.Call))
    return False


def _display_path(path: Path, root: Path, base_root: Path | None) -> str:
    if base_root is not None:
        try:
            return path.resolve().relative_to(base_root.resolve()).as_posix()
        except ValueError:
            pass
    return path.relative_to(root).as_posix()


def _resolve_display_base(roots: Sequence[Path], base_root: Path | None) -> Path | None:
    if base_root is not None:
        return base_root
    if len(roots) <= 1:
        return roots[0] if roots else None
    try:
        return Path(os.path.commonpath([root.resolve() for root in roots]))
    except ValueError:
        return None


def resolve_default_scan_roots(roots: Sequence[Path] = DEFAULT_SCAN_ROOTS) -> tuple[Path, ...]:
    existing = tuple(root for root in roots if root.is_dir())
    if not existing:
        joined = ", ".join(str(root) for root in roots)
        raise FileNotFoundError(f"No default scan roots exist as directories: {joined}")
    return existing


def scan_file(path: Path, root: Path, base_root: Path | None = None) -> tuple[int, list[WrapperFinding]]:
    try:
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
    except (OSError, UnicodeDecodeError, SyntaxError):
        return 0, []
    rel_path = _display_path(path, root, base_root)
    total_functions = 0
    findings: list[WrapperFinding] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        total_functions += 1
        if _is_shallow_wrapper(node) and node.end_lineno is not None:
            findings.append(
                WrapperFinding(
                    path=rel_path,
                    lineno=node.lineno,
                    end_lineno=node.end_lineno,
                    name=node.name,
                    line_count=node.end_lineno - node.lineno + 1,
                )
            )
    findings.sort(key=lambda item: (item.lineno, item.name))
    return total_functions, findings


def scan_directories(
    roots: Sequence[Path], base_root: Path | None = None
) -> tuple[int, int, tuple[WrapperFinding, ...]]:
    for root in roots:
        if not root.exists():
            raise FileNotFoundError(f"Scan root does not exist: {root}")
        if not root.is_dir():
            raise NotADirectoryError(f"Scan root is not a directory: {root}")
    display_base = _resolve_display_base(roots, base_root)
    seen: set[Path] = set()
    entries: list[tuple[str, Path, Path]] = []
    for root in roots:
        for path in root.rglob("*.py"):
            if not path.is_file():
                continue
            resolved = path.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            entries.append((_display_path(path, root, display_base), path, root))
    entries.sort(key=lambda item: item[0])
    total_functions = 0
    all_findings: list[WrapperFinding] = []
    for _, path, root in entries:
        file_functions, file_findings = scan_file(path, root, display_base)
        total_functions += file_functions
        all_findings.extend(file_findings)
    return len(entries), total_functions, tuple(all_findings)


def scan_directory(root: Path) -> tuple[int, int, tuple[WrapperFinding, ...]]:
    if not root.exists():
        raise FileNotFoundError(f"Scan root does not exist: {root}")
    if not root.is_dir():
        raise NotADirectoryError(f"Scan root is not a directory: {root}")
    return scan_directories((root,), base_root=root)


def evaluate_ratchet(
    root: Path | Sequence[Path],
    max_count: int = DEFAULT_MAX_WRAPPER_COUNT,
    max_ratio: float = DEFAULT_MAX_WRAPPER_RATIO,
    *,
    base_root: Path | None = None,
) -> RatchetReport:
    if isinstance(root, Path):
        files_scanned, total_functions, wrappers = scan_directory(root)
    else:
        files_scanned, total_functions, wrappers = scan_directories(root, base_root=base_root)
    return RatchetReport(
        files_scanned=files_scanned,
        total_functions=total_functions,
        wrappers=wrappers,
        max_count=max_count,
        max_ratio=max_ratio,
    )


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Enforce the shallow pass-through wrapper ratchet.")
    parser.add_argument("--root", action="append", type=Path, dest="roots", default=None)
    parser.add_argument("--max-count", type=int, default=DEFAULT_MAX_WRAPPER_COUNT)
    parser.add_argument("--max-ratio", type=float, default=DEFAULT_MAX_WRAPPER_RATIO)
    parser.add_argument("--json", action="store_true", dest="as_json")
    return parser.parse_args(argv)


def _emit_failure(report: RatchetReport) -> None:
    breaches: list[str] = []
    if report.count_exceeded:
        breaches.append(f"count {report.wrapper_count} > max {report.max_count}")
    if report.ratio_exceeded:
        breaches.append(f"ratio {report.wrapper_ratio:.4f} > max {report.max_ratio:.4f}")
    print(f"Shallow wrapper ratchet failed ({', '.join(breaches)}):", file=sys.stderr)
    for finding in report.wrappers:
        print(
            f"  {finding.path}:{finding.lineno} {finding.name} ({finding.line_count} lines)",
            file=sys.stderr,
        )


def _resolve_cli_roots(explicit_roots: list[Path] | None) -> tuple[Path | Sequence[Path], Path | None] | None:
    if explicit_roots is None:
        try:
            return resolve_default_scan_roots(), REPO_ROOT
        except FileNotFoundError as exc:
            print(f"Shallow wrapper ratchet error: {exc}", file=sys.stderr)
            return None
    for root in explicit_roots:
        if not root.is_dir():
            print(
                f"Shallow wrapper ratchet error: scan root does not exist or is not a directory: {root}",
                file=sys.stderr,
            )
            return None
    if len(explicit_roots) == 1:
        return explicit_roots[0], None
    return explicit_roots, None


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    resolved = _resolve_cli_roots(args.roots)
    if resolved is None:
        return 1
    target, base_root = resolved
    report = evaluate_ratchet(target, max_count=args.max_count, max_ratio=args.max_ratio, base_root=base_root)
    if args.as_json:
        print(json.dumps(report.to_dict(), indent=2))
        return 0 if report.passed else 1
    if report.passed:
        print(
            f"Shallow wrapper ratchet passed: {report.wrapper_count}/{report.max_count} wrappers "
            f"across {report.total_functions} functions in {report.files_scanned} files "
            f"(ratio {report.wrapper_ratio:.4f} <= {report.max_ratio:.4f})"
        )
        return 0
    _emit_failure(report)
    return 1


if __name__ == "__main__":
    sys.exit(main())
