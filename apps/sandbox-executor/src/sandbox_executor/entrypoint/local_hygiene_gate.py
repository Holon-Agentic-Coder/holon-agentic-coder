import json
import re
import shutil
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from sandbox_executor.entrypoint import review_markdown_gate
from sandbox_executor.entrypoint.review_markdown_gate import RunCommand
from sandbox_executor.entrypoint.review_verification import MISSING_TOOL_EXIT_CODE, missing_tool_result
from sandbox_executor.git_object_retry import run_completed_with_object_retry
from sandbox_executor.git_retry_state import subprocess_probe

LARGE_FILE_LINE_THRESHOLD = 1000

_DOCKERFILE_REL = Path("apps/sandbox-executor/Dockerfile")
_CI_HYGIENE_REL = Path(".github/workflows/test-hygiene.yml")
_GLOBAL_PRETTIER_PIN = re.compile(r"npm[ \t]+install[ \t]+-g(?:[ \t]+\S+)*?[ \t]+prettier@(?P<version>\d+\.\d+\.\d+)")


@dataclass(frozen=True)
class LocalHygieneGateOutcome:
    ok: bool
    checked_python: tuple[str, ...] = ()
    checked_markdown: tuple[str, ...] = ()
    checked_json: tuple[str, ...] = ()
    checked_growth: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()


def _default_run(repo_dir: str) -> RunCommand:
    probe = subprocess_probe(repo_dir, None)

    def _run(args: list[str]) -> subprocess.CompletedProcess[str]:
        def attempt() -> subprocess.CompletedProcess[str]:
            try:
                return subprocess.run(
                    args,
                    cwd=repo_dir,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    check=False,
                )
            except OSError as exc:
                return missing_tool_result(args, exc)

        return run_completed_with_object_retry(args, attempt, probe)

    return _run


def _existing_relative_files(repo_dir: str, changed_paths: Sequence[str]) -> list[str]:
    root = Path(repo_dir).resolve()
    seen: set[str] = set()
    existing: list[str] = []
    for raw in changed_paths:
        candidate = Path(raw)
        full = candidate.resolve() if candidate.is_absolute() else (root / candidate).resolve()
        if not full.is_file():
            continue
        try:
            rel = full.relative_to(root).as_posix()
        except ValueError:
            continue
        if rel not in seen:
            seen.add(rel)
            existing.append(rel)
    return existing


def _ruff_command() -> list[str]:
    return ["ruff"] if shutil.which("ruff") is not None else ["uv", "run", "ruff"]


def _check_python_files(py_files: list[str], run: RunCommand) -> list[str]:
    if not py_files:
        return []
    ruff_cmd = _ruff_command()
    errors: list[str] = []
    checks = (
        ("ruff check", [*ruff_cmd, "check", "--", *py_files]),
        ("ruff format --check", [*ruff_cmd, "format", "--check", "--", *py_files]),
    )
    for label, cmd in checks:
        result = run(cmd)
        if result.returncode != 0:
            detail = "\n".join(part for part in (result.stderr, result.stdout) if part).strip() or f"{label} failed"
            errors.append(f"{label} failed (exit code {result.returncode}): {detail}")
    return errors


def _check_markdown_files(repo_dir: str, md_files: list[str], run: RunCommand) -> list[str]:
    if not md_files:
        return []
    prettier_cmd = review_markdown_gate._prettier_command(repo_dir)
    if prettier_cmd is None:
        return [review_markdown_gate.MISSING_PRETTIER_ERROR]
    result = run([*prettier_cmd, "--check", "--", *md_files])
    if result.returncode != 0:
        return [review_markdown_gate._failure("check", result, md_files)]
    return []


def _validate_json_with_stdlib(repo_dir: str, rel_path: str) -> str | None:
    try:
        text = (Path(repo_dir) / rel_path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return f"Failed to read {rel_path}: {exc}"
    if rel_path.endswith(".jsonl"):
        for line_no, line in enumerate(text.splitlines(), start=1):
            if not line.strip():
                continue
            try:
                json.loads(line)
            except json.JSONDecodeError as exc:
                return f"Invalid JSONL in {rel_path}:{line_no}: {exc.msg}"
        return None
    try:
        json.loads(text)
    except json.JSONDecodeError as exc:
        return f"Invalid JSON in {rel_path}: {exc.msg}"
    return None


def _check_single_json_file(repo_dir: str, rel_path: str, has_jq: bool, run: RunCommand) -> str | None:
    if not has_jq:
        return _validate_json_with_stdlib(repo_dir, rel_path)
    result = run(["jq", "empty", "--", rel_path])
    if result.returncode == 0:
        return None
    if result.returncode == MISSING_TOOL_EXIT_CODE:
        return _validate_json_with_stdlib(repo_dir, rel_path)
    detail = "\n".join(part for part in (result.stderr, result.stdout) if part).strip() or "invalid JSON"
    return f"jq validation failed for {rel_path} (exit code {result.returncode}): {detail}"


def _check_json_files(repo_dir: str, json_files: list[str], run: RunCommand) -> list[str]:
    if not json_files:
        return []
    has_jq = shutil.which("jq") is not None
    errors: list[str] = []
    for rel_path in json_files:
        error = _check_single_json_file(repo_dir, rel_path, has_jq, run)
        if error is not None:
            errors.append(error)
    return errors


def _check_large_file_growth(repo_dir: str, existing_files: list[str], base_ref: str, run: RunCommand) -> list[str]:
    errors: list[str] = []
    for rel_path in existing_files:
        try:
            current_text = (Path(repo_dir) / rel_path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        current_lines = len(current_text.splitlines())
        if current_lines <= LARGE_FILE_LINE_THRESHOLD:
            continue
        base = run(["git", "show", f"{base_ref}:{rel_path}"])
        if base.returncode != 0:
            continue
        base_lines = len(base.stdout.splitlines())
        if base_lines <= LARGE_FILE_LINE_THRESHOLD:
            continue
        if current_lines > base_lines:
            errors.append(
                f"Large file growth blocked for {rel_path}: grew from {base_lines} to {current_lines} lines "
                f"(limit {LARGE_FILE_LINE_THRESHOLD})"
            )
    return errors


def run_local_hygiene_gate(
    repo_dir: str,
    changed_paths: Sequence[str],
    base_ref: str = "HEAD",
    *,
    run: RunCommand | None = None,
) -> LocalHygieneGateOutcome:
    runner = run if run is not None else _default_run(repo_dir)
    existing = _existing_relative_files(repo_dir, changed_paths)
    py_files = [path for path in existing if path.endswith(".py")]
    md_files = [path for path in existing if path.endswith(".md")]
    json_files = [path for path in existing if path.endswith((".json", ".jsonl"))]
    errors = [
        *_check_python_files(py_files, runner),
        *_check_markdown_files(repo_dir, md_files, runner),
        *_check_json_files(repo_dir, json_files, runner),
        *_check_large_file_growth(repo_dir, existing, base_ref, runner),
    ]
    return LocalHygieneGateOutcome(
        ok=not errors,
        checked_python=tuple(py_files),
        checked_markdown=tuple(md_files),
        checked_json=tuple(json_files),
        checked_growth=tuple(existing),
        errors=tuple(errors),
    )


def _extract_global_prettier_pin(path: Path) -> str | None:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    match = _GLOBAL_PRETTIER_PIN.search(text)
    return None if match is None else match.group("version")


def check_prettier_version_parity(repo_dir: str) -> tuple[str | None, str | None, bool]:
    root = Path(repo_dir)
    dockerfile_version = _extract_global_prettier_pin(root / _DOCKERFILE_REL)
    ci_version = _extract_global_prettier_pin(root / _CI_HYGIENE_REL)
    matches = dockerfile_version is not None and dockerfile_version == ci_version
    return dockerfile_version, ci_version, matches
