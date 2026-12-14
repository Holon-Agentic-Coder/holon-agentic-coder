from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review import local_tests
from sandbox_executor.flow.review.head_test_evidence import TEST_SOURCE_STAGE_3, TestMeasurement
from sandbox_executor.flow.stages.touch_set_guard import _resolve_effective_touch_set
from sandbox_executor.git import GitCommandError, run_git
from sandbox_executor.ledger import atomic_ledger_append, build_execution_id
from sandbox_executor.ledger.fragments import ledger_commit_paths
from sandbox_executor.ledger.order import utc_now_z
from sandbox_executor.plan_ev_calibration import EXECUTIONS_LEDGER_REL
from sandbox_executor.plan_ev_sync import restore_files, snapshot_files
from sandbox_executor.ref_names import INTENT_SUFFIX
from sandbox_executor.touch_set import TouchSet, entry_matches

GateRunner = Callable[[str, tuple[str, ...]], int]

VERIFICATION_GATES: tuple[tuple[str, ...], ...] = (
    ("uv", "run", "task", "lint"),
    ("uv", "run", "task", "test"),
)
RUFF_FORMAT_COMMAND: tuple[str, ...] = ("uv", "run", "ruff", "format")
_CODEMOD_IDENTITY = {
    "GIT_AUTHOR_NAME": "Holon Flow Codemod Path",
    "GIT_AUTHOR_EMAIL": "flow-codemod-path@holon-agentic-coder.com",
    "GIT_COMMITTER_NAME": "Holon Flow Codemod Path",
    "GIT_COMMITTER_EMAIL": "flow-codemod-path@holon-agentic-coder.com",
}
_REQUIRED_FIELDS: dict[str, tuple[str, ...]] = {
    "delete_file": ("path",),
    "replace_import": ("path", "old", "new"),
    "replace_text": ("path", "old", "new"),
    "ruff_format": ("path",),
}


@dataclass(frozen=True)
class _Codemod:
    op: str
    path: str
    old: str = ""
    new: str = ""


def run_command(repo_dir: str, argv: tuple[str, ...]) -> int:
    res = subprocess.run(argv, cwd=repo_dir, capture_output=True, text=True, check=False)
    return res.returncode


def declared_codemods(intent_data: Mapping[str, Any]) -> list[Any]:
    codemods = intent_data.get("codemods")
    if isinstance(codemods, list) and codemods:
        return codemods
    return []


def _parse_codemod(item: Any) -> tuple[_Codemod | None, str | None]:
    if not isinstance(item, dict):
        return None, "every codemod entry must be a JSON object"
    op = str(item.get("op") or "").strip()
    if op not in _REQUIRED_FIELDS:
        return None, f"unsupported codemod op: {item.get('op')!r}"
    required = _REQUIRED_FIELDS[op]
    if not all(isinstance(item.get(key), str) and str(item[key]).strip() for key in required):
        return None, f"codemod '{op}' needs string fields: {', '.join(required)}"
    path = str(item["path"]).strip()
    normalized = os.path.normpath(path)
    if os.path.isabs(normalized) or normalized == ".." or normalized.startswith(f"..{os.sep}"):
        return None, f"codemod target path escapes the target worktree: {path}"
    return (
        _Codemod(
            op=op,
            path=path,
            old=str(item.get("old") or "").strip(),
            new=str(item.get("new") or "").strip(),
        ),
        None,
    )


def _validated_codemods(items: list[Any]) -> tuple[list[_Codemod], str | None]:
    ops: list[_Codemod] = []
    for item in items:
        parsed, refusal = _parse_codemod(item)
        if parsed is None or refusal is not None:
            return [], refusal or "invalid codemod entry"
        ops.append(parsed)
    return ops, None


def _touch_set_refusal(touch_set: TouchSet | None, ops: list[_Codemod]) -> str | None:
    if touch_set is None:
        return None
    outside = sorted({op.path for op in ops if not any(entry_matches(entry, op.path) for entry in touch_set.entries)})
    if outside:
        return f"codemod target(s) outside the plan touch set: {', '.join(outside)}"
    return None


def _missing_target_refusal(repo_dir: str, ops: list[_Codemod]) -> str | None:
    missing = sorted(
        op.path for op in ops if op.op != "delete_file" and not os.path.isfile(os.path.join(repo_dir, op.path))
    )
    if missing:
        return f"codemod target file(s) do not exist: {', '.join(missing)}"
    return None


def _execution_branch_names(context: FlowContext) -> tuple[str, str]:
    plan_prefix = str(context.plan_branch or "").removesuffix(INTENT_SUFFIX).rstrip("/")
    exec_id = build_execution_id(int(time.time()), plan_prefix, str(context.agent), str(context.model))
    return exec_id, f"{plan_prefix}/{exec_id}{INTENT_SUFFIX}"


def _read_target(repo_dir: str, codemod: _Codemod) -> str:
    with open(os.path.join(repo_dir, codemod.path), encoding="utf-8") as handle:
        return handle.read()


def _write_target(repo_dir: str, codemod: _Codemod, content: str) -> None:
    with open(os.path.join(repo_dir, codemod.path), "w", encoding="utf-8") as handle:
        handle.write(content)


def _apply_delete_file(repo_dir: str, codemod: _Codemod) -> str | None:
    path = os.path.join(repo_dir, codemod.path)
    if os.path.isfile(path):
        os.remove(path)
    return None


def _apply_replace_text(repo_dir: str, codemod: _Codemod) -> str | None:
    content = _read_target(repo_dir, codemod)
    if codemod.old not in content:
        return f"replace_text found no occurrence of {codemod.old!r} in {codemod.path}"
    _write_target(repo_dir, codemod, content.replace(codemod.old, codemod.new))
    return None


def _replace_import_line(line: str, codemod: _Codemod) -> tuple[str, bool]:
    body = line.strip()
    head = re.match(r"(?:from|import)\s+", body)
    if head is None:
        return line, False
    clause = body[head.end() :].split(" import ", 1)[0].split("#", 1)[0]
    # why: the lambda replacement inserts codemod.new verbatim; a raw template would interpret backslash escapes
    replaced = re.sub(rf"\b{re.escape(codemod.old)}\b", lambda _m: codemod.new, clause)
    if replaced == clause:
        return line, False
    return line.replace(clause, replaced, 1), True


def _apply_replace_import(repo_dir: str, codemod: _Codemod) -> str | None:
    lines = _read_target(repo_dir, codemod).splitlines(keepends=True)
    rewritten = [_replace_import_line(line, codemod) for line in lines]
    if not any(changed for _line, changed in rewritten):
        return f"replace_import found no import of '{codemod.old}' in {codemod.path}"
    _write_target(repo_dir, codemod, "".join(line for line, _changed in rewritten))
    return None


def _apply_ruff_format(repo_dir: str, codemod: _Codemod) -> str | None:
    if run_command(repo_dir, (*RUFF_FORMAT_COMMAND, codemod.path)) != 0:
        return f"ruff format failed for {codemod.path}"
    return None


_APPLIERS: dict[str, Callable[[str, _Codemod], str | None]] = {
    "delete_file": _apply_delete_file,
    "replace_import": _apply_replace_import,
    "replace_text": _apply_replace_text,
    "ruff_format": _apply_ruff_format,
}


def _apply_codemods(repo_dir: str, ops: list[_Codemod]) -> str | None:
    for codemod in ops:
        if (failure := _APPLIERS[codemod.op](repo_dir, codemod)) is not None:
            return failure
    return None


def _verification_measurement(repo_dir: str, gate_runner: GateRunner) -> tuple[str | None, TestMeasurement | None]:
    if gate_runner(repo_dir, VERIFICATION_GATES[0]) != 0:
        return f"verification gate '{' '.join(VERIFICATION_GATES[0])}' failed", None
    # why: the local_tests seam runs the test gate once so the ledger row carries a real pass rate downstream
    measurement = local_tests.run_measurement(repo_dir)
    if measurement.exit_code != 0:
        return f"verification gate '{' '.join(VERIFICATION_GATES[1])}' failed", measurement
    return None, measurement


def _execution_notes_markdown(
    context: FlowContext, exec_id: str, exec_branch: str, ops: list[_Codemod], measurement: TestMeasurement
) -> str:
    steps = "\n".join(f"- `{op.op}` on `{op.path}`" for op in ops)
    detail = (
        "not measured"
        if measurement.rate is None
        else f"test_pass_rate {measurement.rate:.3f} "
        f"({measurement.passed} passed, {measurement.failed} failed, {measurement.errored} errored)"
    )
    return f"""# Execution Record: {exec_id}

## Summary

The deterministic Stage 3 codemod fast path applied {len(ops)} mechanical codemod operation(s) with 0 LLM calls on
execution branch `{exec_branch}` for plan `{context.plan_branch}`; the verification gates passed before the commit.

## Steps Executed

{steps}

## Tests Run

- `uv run task lint`: passed (verification gate run by the codemod fast path)
- `uv run task test`: passed, {detail} (verification gate run by the codemod fast path)

## Actual Metrics

| metric | value |
| ------ | ----- |
| success_actual | 1 |
| entropy_actual | 0 |
| impact_actual | {len(ops)} |
| cost_actual | 0 |
| learning_value_actual | 0 |
"""


def _summary_row(
    context: FlowContext, exec_id: str, ops: list[_Codemod], measurement: TestMeasurement
) -> dict[str, Any]:
    return {
        "entry_type": "summary",
        "execution_id": exec_id,
        "plan_branch": context.plan_branch,
        "agent": context.agent,
        "model": context.model,
        "status": "success",
        "summary": f"Codemod fast path applied {len(ops)} operation(s) with 0 LLM calls",
        "created_at": utc_now_z(),
        "ledger_revision": 1,
        "execution_notes": f"executions/{exec_id}.md",
        "execution_notes_valid": True,
        "test_pass_rate": measurement.rate,
        "tests_passed": measurement.passed,
        "tests_failed": measurement.failed,
        "tests_errored": measurement.errored,
        "test_exit_code": measurement.exit_code,
        "test_source": TEST_SOURCE_STAGE_3,
    }


def _commit_execution(
    context: FlowContext, exec_id: str, exec_branch: str, ops: list[_Codemod], measurement: TestMeasurement
) -> None:
    repo_dir = context.target_worktree
    notes_rel = f"executions/{exec_id}.md"
    os.makedirs(os.path.join(repo_dir, "executions"), exist_ok=True)
    with open(os.path.join(repo_dir, notes_rel), "w", encoding="utf-8") as handle:
        handle.write(_execution_notes_markdown(context, exec_id, exec_branch, ops, measurement))
    ledger_path = os.path.join(repo_dir, EXECUTIONS_LEDGER_REL)
    os.makedirs(os.path.dirname(ledger_path), exist_ok=True)
    with atomic_ledger_append(ledger_path) as handle:
        handle.write(json.dumps(_summary_row(context, exec_id, ops, measurement)) + "\n")
    changed = [op.path for op in ops if _is_present_or_tracked(repo_dir, op.path)]
    targets = list(dict.fromkeys([*changed, notes_rel, *ledger_commit_paths(repo_dir, "executions.jsonl")]))
    run_git(["add", "--", *targets], cwd=repo_dir)
    run_git(
        ["commit", "-m", f"execute: {exec_id} completed for plan {context.plan_branch}"],
        cwd=repo_dir,
        env={**os.environ, **_CODEMOD_IDENTITY},
    )


def _is_present_or_tracked(repo_dir: str, rel: str) -> bool:
    if os.path.isfile(os.path.join(repo_dir, rel)):
        return True
    probe = run_git(["ls-files", "--error-unmatch", "--", rel], cwd=repo_dir, check=False)
    return probe.returncode == 0


def _restore_execution_tree(
    repo_dir: str, exec_id: str, exec_branch: str, original_branch: str, before: dict[str, bytes | None]
) -> None:
    # why: mirror the plan fast path rollback so a failed run never strands the shared worktree on an E-* branch
    restore_files(before, list(before))
    with contextlib.suppress(FileNotFoundError):
        os.remove(os.path.join(repo_dir, f"executions/{exec_id}.md"))
    for args in (["checkout", "-q", original_branch], ["branch", "-D", exec_branch]):
        with contextlib.suppress(GitCommandError):
            run_git(args, cwd=repo_dir)


def _run_codemods(context: FlowContext, ops: list[_Codemod], gate_runner: GateRunner) -> tuple[int, str | None]:
    repo_dir = context.target_worktree
    exec_id, exec_branch = _execution_branch_names(context)
    original_branch = run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=repo_dir).stdout.strip()
    before = snapshot_files(
        [*ledger_commit_paths(repo_dir, "executions.jsonl"), *(os.path.join(repo_dir, op.path) for op in ops)]
    )
    run_git(["checkout", "-q", "-B", exec_branch], cwd=repo_dir)
    failure: str | None = None
    measurement: TestMeasurement | None = None
    try:
        failure = _apply_codemods(repo_dir, ops)
        if failure is None:
            failure, measurement = _verification_measurement(repo_dir, gate_runner)
        if failure is None and measurement is not None:
            _commit_execution(context, exec_id, exec_branch, ops, measurement)
    # why: a non-UTF-8 target raises UnicodeDecodeError (a ValueError), which must still reach the rollback branch
    except (GitCommandError, OSError, ValueError, subprocess.SubprocessError) as exc:
        failure = f"the codemod fast path could not finish: {exc}"
    if failure is not None:
        _restore_execution_tree(repo_dir, exec_id, exec_branch, original_branch, before)
    return (0, None) if failure is None else (1, failure)


def run_codemod_execution(context: FlowContext, codemods: list[Any], gate_runner: GateRunner = run_command) -> int:
    ops, refusal = _validated_codemods(codemods)
    refusal = (
        refusal
        or _touch_set_refusal(_resolve_effective_touch_set(context), ops)
        or _missing_target_refusal(context.target_worktree, ops)
    )
    if refusal is not None:
        context.log(f"Stage 3: codemod fast path refused; no file changed: {refusal}")
        return 1
    context.log(f"Stage 3: codemod fast path executing {len(ops)} operation(s) with 0 LLM calls.")
    try:
        exit_code, failure = _run_codemods(context, ops, gate_runner)
    # why: RefTooLongError from _execution_branch_names is a ValueError; it must be reported as a refusal, not raised
    except (GitCommandError, OSError, ValueError, subprocess.SubprocessError) as exc:
        context.log(f"Stage 3: codemod fast path refused; no file changed: {exc}")
        return 1
    if failure is not None:
        context.log(f"Stage 3: codemod fast path failed: {failure}")
    return exit_code
