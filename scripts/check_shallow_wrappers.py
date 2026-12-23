#!/usr/bin/env python3
from __future__ import annotations

import argparse
import ast
import json
import sys
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SCAN_ROOT = REPO_ROOT / "apps" / "sandbox-executor" / "src" / "sandbox_executor"
DEFAULT_SCAN_ROOTS = (
    REPO_ROOT / "apps" / "sandbox-executor" / "src",
    REPO_ROOT / "scripts",
    REPO_ROOT / "integration_test",
)
MAX_WRAPPER_LINES = 5
DEFAULT_MAX_WRAPPER_COUNT = 0
DEFAULT_MAX_WRAPPER_RATIO = 0.0

_EXCLUDED_DECORATORS = frozenset({"property", "overload", "typing.overload", "abstractmethod", "abc.abstractmethod"})

# why: the wrapper rule matches these functions and the zero count leaves them out, so every run reports how many
JUSTIFIED_SEAMS = {
    f"apps/sandbox-executor/src/sandbox_executor/{seam}": reason
    for seam, reason in {
        "agent_id.py::normalise_agent_id": "agent name rule; inlining would copy it to each caller",
        "agent_runner_base.py::AgentRunner.build_command": "polymorphic default that runner variants override",
        "agent_runner_variants.py::AntigravityAgentRunner.build_command": "override that adds stream-json output",
        "budgets_timer.py::StageTimer.summary": "formats private timer state for every stage",
        "flow/lazy_exports.py::__dir__": "PEP 562 hook called by dir()",
        "flow_run_log.py::_TeeStream.__getattr__": "attribute hook called by the interpreter",
        "ledger/order.py::utc_now_z": "ledger clock and format; inlining would copy them to each caller",
        "ref_names.py::from_branch_ref": "branch ref rule; inlining would copy it to each caller",
        "review_target_pr.py::ReviewTargetError.__init__": "constructor that redacts secrets for every raise",
    }.items()
}


@dataclass(frozen=True)
class WrapperFinding:
    path: str
    lineno: int
    end_lineno: int
    name: str
    line_count: int


@dataclass(frozen=True)
class RatchetReport:
    files_scanned: int
    total_functions: int
    wrappers: tuple[WrapperFinding, ...]
    max_count: int
    max_ratio: float
    exempted: tuple[str, ...] = ()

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
            "exempted": list(self.exempted),
            "wrappers": [asdict(finding) for finding in self.wrappers],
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


def _is_expr_call_statement(stmt: ast.Expr) -> bool:
    value = stmt.value
    if isinstance(value, ast.Call):
        return True
    return isinstance(value, ast.Await) and isinstance(value.value, ast.Call)


def _is_shallow_wrapper(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    if node.end_lineno is None or any(
        _dotted_name(decorator) in _EXCLUDED_DECORATORS for decorator in node.decorator_list
    ):
        return False
    line_count = node.end_lineno - node.lineno + 1
    if not 1 <= line_count <= MAX_WRAPPER_LINES:
        return False
    statements = _strip_docstring(node.body)
    if len(statements) != 1 or _is_stub_statement(statements[0]):
        return False
    stmt = statements[0]
    if isinstance(stmt, ast.Return):
        return stmt.value is not None and _is_forwarding_expr(stmt.value)
    if isinstance(stmt, ast.Expr):
        return _is_expr_call_statement(stmt)
    return False


def scan_file(path: Path, root: Path) -> tuple[int, list[WrapperFinding]]:
    try:
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
    except (OSError, UnicodeDecodeError, SyntaxError):
        return 0, []
    rel_path = path.relative_to(root).as_posix()
    resolved = path.resolve()
    seam_path = resolved.relative_to(REPO_ROOT).as_posix() if resolved.is_relative_to(REPO_ROOT) else rel_path
    methods = {
        member: f"{owner.name}.{member.name}"
        for owner in ast.walk(tree)
        if isinstance(owner, ast.ClassDef)
        for member in owner.body
        if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    total_functions = 0
    findings: list[WrapperFinding] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        total_functions += 1
        if f"{seam_path}::{methods.get(node, node.name)}" in JUSTIFIED_SEAMS:
            continue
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


def scan_directory(root: Path) -> tuple[int, int, tuple[WrapperFinding, ...]]:
    _validate_root(root, skip_missing=False)
    files = sorted(path for path in root.rglob("*.py") if path.is_file())
    total_functions = 0
    all_findings: list[WrapperFinding] = []
    for path in files:
        file_functions, file_findings = scan_file(path, root)
        total_functions += file_functions
        all_findings.extend(file_findings)
    return len(files), total_functions, tuple(all_findings)


def _validate_root(root: Path, *, skip_missing: bool) -> bool:
    if not root.exists():
        if skip_missing:
            return False
        raise FileNotFoundError(f"Scan root does not exist: {root}")
    if not root.is_dir():
        raise NotADirectoryError(f"Scan root is not a directory: {root}")
    return True


def scan_directories(
    roots: Sequence[Path],
    *,
    base_root: Path | None = None,
    skip_missing: bool = False,
) -> tuple[int, int, tuple[WrapperFinding, ...]]:
    seen_files: set[Path] = set()
    files_scanned = 0
    total_functions = 0
    all_findings: list[WrapperFinding] = []
    for root in roots:
        if not _validate_root(root, skip_missing=skip_missing):
            continue
        for path in sorted(candidate for candidate in root.rglob("*.py") if candidate.is_file()):
            resolved = path.resolve()
            if resolved in seen_files:
                continue
            seen_files.add(resolved)
            rel_base = base_root if base_root is not None and path.is_relative_to(base_root) else root
            file_functions, file_findings = scan_file(path, rel_base)
            files_scanned += 1
            total_functions += file_functions
            all_findings.extend(file_findings)
    return files_scanned, total_functions, tuple(all_findings)


def evaluate_ratchet(
    root: Path | Sequence[Path],
    max_count: int = DEFAULT_MAX_WRAPPER_COUNT,
    max_ratio: float = DEFAULT_MAX_WRAPPER_RATIO,
    *,
    base_root: Path | None = None,
    skip_missing: bool = False,
) -> RatchetReport:
    if isinstance(root, Path):
        files_scanned, total_functions, wrappers = scan_directory(root)
    else:
        files_scanned, total_functions, wrappers = scan_directories(
            root, base_root=base_root, skip_missing=skip_missing
        )
    scanned_roots = [path.resolve() for path in ((root,) if isinstance(root, Path) else root)]
    exempted = tuple(
        seam
        for seam in JUSTIFIED_SEAMS
        if any((REPO_ROOT / seam.partition("::")[0]).is_relative_to(scanned) for scanned in scanned_roots)
    )
    return RatchetReport(
        files_scanned=files_scanned,
        total_functions=total_functions,
        wrappers=wrappers,
        max_count=max_count,
        max_ratio=max_ratio,
        exempted=exempted,
    )


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Enforce the shallow pass-through wrapper ratchet.")
    parser.add_argument("--root", action="append", type=Path, default=None)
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
    exempted = f"{len(report.exempted)} exempted"
    print(f"Shallow wrapper ratchet failed ({', '.join(breaches)}; {exempted}):", file=sys.stderr)
    for finding in report.wrappers:
        print(
            f"  {finding.path}:{finding.lineno} {finding.name} ({finding.line_count} lines)",
            file=sys.stderr,
        )


def _resolve_cli_target(
    roots: list[Path] | None,
) -> tuple[Path | Sequence[Path], Path | None, bool] | None:
    candidates = [root for root in DEFAULT_SCAN_ROOTS if root.exists()] if roots is None else roots
    if roots is None and not candidates:
        print(
            f"Shallow wrapper ratchet error: no default scan roots exist: {DEFAULT_SCAN_ROOTS}",
            file=sys.stderr,
        )
        return None
    invalid = next((root for root in candidates if not root.is_dir()), None)
    if invalid is not None:
        print(
            f"Shallow wrapper ratchet error: scan root does not exist or is not a directory: {invalid}",
            file=sys.stderr,
        )
        return None
    if roots is None:
        return DEFAULT_SCAN_ROOTS, REPO_ROOT, True
    return roots[0] if len(roots) == 1 else tuple(roots), None, False


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    resolved = _resolve_cli_target(args.root)
    if resolved is None:
        return 1
    target, base_root, skip_missing = resolved
    report = evaluate_ratchet(
        target,
        max_count=args.max_count,
        max_ratio=args.max_ratio,
        base_root=base_root,
        skip_missing=skip_missing,
    )
    if args.as_json:
        print(json.dumps(report.to_dict(), indent=2))
        return 0 if report.passed else 1
    if report.passed:
        print(
            f"Shallow wrapper ratchet passed: {report.wrapper_count}/{report.max_count} wrappers "
            f"+ {len(report.exempted)} exempted, {report.total_functions} functions in {report.files_scanned} files "
            f"(ratio {report.wrapper_ratio:.4f} <= {report.max_ratio:.4f})"
        )
        return 0
    _emit_failure(report)
    return 1


if __name__ == "__main__":
    sys.exit(main())
