from __future__ import annotations

import json
import os
import re
import subprocess
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.stages.touch_set_guard import _resolve_effective_touch_set
from sandbox_executor.git import GitCommandError, run_git
from sandbox_executor.ledger import atomic_ledger_append, build_execution_id
from sandbox_executor.ledger.fragments import ledger_commit_paths
from sandbox_executor.ledger.order import utc_now_z
from sandbox_executor.plan_ev_calibration import EXECUTIONS_LEDGER_REL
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
    return (
        _Codemod(
            op=op,
            path=str(item["path"]).strip(),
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
    if "import" not in line:
        return line, False
    replaced = re.sub(rf"\b{re.escape(codemod.old)}\b", codemod.new, line)
    return replaced, replaced != line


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


def _verification_failure(repo_dir: str, gate_runner: GateRunner) -> str | None:
    for gate in VERIFICATION_GATES:
        if gate_runner(repo_dir, gate) != 0:
            return f"verification gate '{' '.join(gate)}' failed"
    return None


def _execution_notes_markdown(context: FlowContext, exec_id: str, exec_branch: str, ops: list[_Codemod]) -> str:
    steps = "\n".join(f"- `{op.op}` on `{op.path}`" for op in ops)
    return f"""# Execution Record: {exec_id}

## Summary

The deterministic Stage 3 codemod fast path applied {len(ops)} mechanical codemod operation(s) with 0 LLM calls on
execution branch `{exec_branch}` for plan `{context.plan_branch}`. Every target path was validated against the plan
touch set before any file changed, and the repository verification gates passed before the commit.

## Steps Executed

{steps}

## Tests Run

- `uv run task lint`: passed (verification gate run by the codemod fast path)
- `uv run task test`: passed (verification gate run by the codemod fast path)

## Actual Metrics

| metric | value |
| ------ | ----- |
| success_actual | 1 |
| entropy_actual | 0 |
| impact_actual | {len(ops)} |
| cost_actual | 0 |
| learning_value_actual | 0 |
"""


def _summary_row(context: FlowContext, exec_id: str, ops: list[_Codemod]) -> dict[str, Any]:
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
        "test_source": "codemod_fast_path",
        "test_exit_code": 0,
    }


def _append_summary_row(repo_dir: str, context: FlowContext, exec_id: str, ops: list[_Codemod]) -> None:
    ledger_path = os.path.join(repo_dir, EXECUTIONS_LEDGER_REL)
    os.makedirs(os.path.dirname(ledger_path), exist_ok=True)
    with atomic_ledger_append(ledger_path) as handle:
        handle.write(json.dumps(_summary_row(context, exec_id, ops)) + "\n")


def _is_present_or_tracked(repo_dir: str, rel: str) -> bool:
    if os.path.isfile(os.path.join(repo_dir, rel)):
        return True
    probe = run_git(["ls-files", "--error-unmatch", "--", rel], cwd=repo_dir, check=False)
    return probe.returncode == 0


def _commit_execution(repo_dir: str, context: FlowContext, exec_id: str, exec_branch: str, ops: list[_Codemod]) -> None:
    notes_rel = f"executions/{exec_id}.md"
    os.makedirs(os.path.join(repo_dir, "executions"), exist_ok=True)
    with open(os.path.join(repo_dir, notes_rel), "w", encoding="utf-8") as handle:
        handle.write(_execution_notes_markdown(context, exec_id, exec_branch, ops))
    _append_summary_row(repo_dir, context, exec_id, ops)
    changed = [op.path for op in ops if _is_present_or_tracked(repo_dir, op.path)]
    targets = list(dict.fromkeys([*changed, notes_rel, *ledger_commit_paths(repo_dir, "executions.jsonl")]))
    run_git(["add", "--", *targets], cwd=repo_dir)
    run_git(
        ["commit", "-m", f"execute: {exec_id} completed for plan {context.plan_branch}"],
        cwd=repo_dir,
        env={**os.environ, **_CODEMOD_IDENTITY},
    )


def _refuse(context: FlowContext, refusal: str) -> int:
    context.log(f"Stage 3: codemod fast path refused; no file changed: {refusal}")
    return 1


def _run_codemods(context: FlowContext, ops: list[_Codemod], gate_runner: GateRunner) -> tuple[int, str | None]:
    repo_dir = context.target_worktree
    exec_id, exec_branch = _execution_branch_names(context)
    run_git(["checkout", "-q", "-B", exec_branch], cwd=repo_dir)
    if (failure := _apply_codemods(repo_dir, ops)) is not None:
        return 1, failure
    if (failure := _verification_failure(repo_dir, gate_runner)) is not None:
        return 1, failure
    _commit_execution(repo_dir, context, exec_id, exec_branch, ops)
    return 0, None


def run_codemod_execution(context: FlowContext, codemods: list[Any], gate_runner: GateRunner = run_command) -> int:
    ops, refusal = _validated_codemods(codemods)
    if refusal is None:
        refusal = _touch_set_refusal(_resolve_effective_touch_set(context), ops) or _missing_target_refusal(
            context.target_worktree, ops
        )
    if refusal is not None:
        return _refuse(context, refusal)
    context.log(f"Stage 3: codemod fast path executing {len(ops)} operation(s) with 0 LLM calls.")
    try:
        exit_code, failure = _run_codemods(context, ops, gate_runner)
    except (GitCommandError, OSError, subprocess.SubprocessError) as exc:
        return _refuse(context, f"the codemod fast path could not finish: {exc}")
    if failure is not None:
        context.log(f"Stage 3: codemod fast path failed: {failure}")
    return exit_code
