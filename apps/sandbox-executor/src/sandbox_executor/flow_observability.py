from __future__ import annotations

import contextlib
import json
import logging
import os
import re
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from sandbox_executor import agy_tool_arguments as _agy_args
from sandbox_executor.agy_event_shapes import (
    UNMASKED_CHECK,
    add_step_tool_call,
    agy_step_key,
    call_commands,
    carries_arguments,
    check_of_unmasked_words,
    collect_agy_event_shapes,
    extract_argument_keys,
    extract_tool_files,
)
from sandbox_executor.flow_observability_summary import NOT_MEASURED, TOKEN_FIELDS, _as_float, _as_int, _map
from sandbox_executor.flow_observability_summary import summarise_flow_observability as summarise_flow_observability
from sandbox_executor.recorded_command_text import recorded_command
from sandbox_executor.runner_dispatch_tables import RECOGNISED_RUNNER_COMMANDS

DEFAULT_LOG_RELPATH = Path(".holon") / "observability" / "turns.jsonl"
TOOL_KINDS, TEST_SCOPES = ("read", "search", "edit", "shell", "test_run"), ("targeted", "full_suite")
_READ_TOOLS = frozenset({"read", "read_file", "view_file", "cat", "head", "tail", "open_file"})
_SEARCH_TOOLS = frozenset({"grep", "glob", "find", "search", "ripgrep", "rg", "list_dir", "grep_search"})
_EDIT_TOOLS = frozenset({"edit", "write", "edit_file", "write_file", "apply_patch", "patch", "file_change"})
_EDIT_EXTRA = frozenset({"str_replace_editor", "replace_file_content", "multi_replace_file_content", "write_to_file"})
_CLAUDE_RES = {"tool_result", "mcp_tool_result"}
_CODEX_TOOLS = frozenset({"command_execution", "mcp_tool_call", "function_call", "tool_call", "file_change"})
_AGY_TOOLS = frozenset({"tool", "tool_call", "tool_use", "function_call", "mcp_tool_use", "command_execution"})
_STATUS_OK, _STATUS_BAD = {"DONE", "COMPLETED", "PASSED", "OK", "SUCCESS"}, {"ERROR", "FAILED", "FAILURE"}
_TEST_CMD_RE = re.compile(
    r"(?:^|[;&|]\s*|\s)(?:uv\s+run\s+(?:task\s+test|pytest)|pytest|python3?\s+-m\s+pytest"
    r"|jest|vitest|cargo\s+test|go\s+test|npm\s+test|make\s+test)\b"
)
_TARGETED_RE = re.compile(r"(?:\btest_[\w./-]+\.py\b|::|\btests/[\w./-]+\.py\b|\s-k\s|\s--filter(?:=|\s)|\s-m\s)")
_WAIT_KEYS = ("model_wait_seconds", "model_duration_seconds", "duration_api_ms", "api_duration_ms", "model_wait_ms")
_TOKEN_USAGE_ATTRIBUTES = ("input_tokens", "output_tokens", "cached_tokens", "cache_write_tokens")
_MODEL_USAGE_KEYS = ("inputTokens", "outputTokens", "cacheReadInputTokens", "cacheCreationInputTokens")
_EVENT_TYPES = frozenset({"tool", "tool_call", "tool_use", "function_call", "mcp_tool_use", "server_tool_use"})
_TOOL_ROW = {
    "kind": list(TOOL_KINDS),
    "tool": "str",
    "duration_seconds": "float|not_measured",
    "command": "str",
    "files": ["str"],
    "argument_keys": ["str"],
}
_TEST_ROW = {"command": "str", "duration_seconds": "float|not_measured", "passed": "bool|not_measured"}
TURN_OBSERVABILITY_SCHEMA: dict[str, Any] = {
    "version": 1,
    "not_measured_sentinel": NOT_MEASURED,
    "fields": {
        "timestamp_utc": "ISO-8601 UTC timestamp",
        "stage": "Stage name",
        "runner": "Runner or not_measured",
        "model": "Model or not_measured",
        "model_wait_seconds": "float|not_measured",
        **dict.fromkeys(TOKEN_FIELDS, "int|not_measured"),
        "tool_calls": [_TOOL_ROW],
        "edits": [{"path": "str|not_measured", "lines_changed": "int|not_measured"}],
        "test_runs": [{**_TEST_ROW, "scope": list(TEST_SCOPES)}],
        "idle_seconds": "float|not_measured",
        "wall_seconds": "Engine wall-clock seconds",
    },
    "optional_fields": {"tokens_by_model": {"<model>": dict.fromkeys(TOKEN_FIELDS, "int|not_measured")}},
}


def default_observability_log_path(cwd: str | Path | None) -> Path:
    return (Path(cwd) if cwd else Path.cwd()) / DEFAULT_LOG_RELPATH


def classify_tool_kind(tool_name: str, command: str = "") -> str:
    name = tool_name.strip().lower()
    for kind, tools in (("read", _READ_TOOLS), ("search", _SEARCH_TOOLS), ("edit", _EDIT_TOOLS | _EDIT_EXTRA)):
        if name in tools:
            return kind
    return "test_run" if (command and _TEST_CMD_RE.search(command)) or ("test" in name and "run" in name) else "shell"


def _call_kind(tool_name: str, commands: Sequence[str]) -> str:
    kinds = [classify_tool_kind(tool_name, command) for command in commands] or [classify_tool_kind(tool_name)]
    return "test_run" if "test_run" in kinds else kinds[0]


def classify_test_scope(command: str) -> str:
    return "targeted" if _TARGETED_RE.search(command) else "full_suite"


def _duration(m: Mapping[str, Any]) -> float | None:
    for key, scale in (("duration_seconds", 1.0), ("elapsed_seconds", 1.0), ("duration_ms", 0.001)):
        if (val := _as_float(m.get(key))) is not None:
            return round(val * scale, 6)
    vals: list[float] = []
    for raw in (m.get("started_at") or m.get("start_time"), m.get("ended_at") or m.get("end_time")):
        if (num := _as_float(raw)) is not None:
            vals.append(num)
        elif isinstance(raw, str) and raw.strip():
            with contextlib.suppress(ValueError):
                vals.append(datetime.fromisoformat(raw.strip().replace("Z", "+00:00")).timestamp())
    return round(vals[1] - vals[0], 6) if len(vals) == 2 and vals[1] >= vals[0] else None


def _seq(val: Any) -> Sequence[Any]:
    return val if isinstance(val, Sequence) and not isinstance(val, (str, bytes, bytearray)) else ()


def _lines_changed(m: Mapping[str, Any]) -> int | str:
    if (explicit := _as_int(m.get("lines_changed"))) is not None:
        return explicit
    if isinstance(diff := m.get("diff") or m.get("patch"), str) and diff:
        return sum(1 for ln in diff.splitlines() if ln[:1] in {"+", "-"} and ln[:3] not in {"+++", "---"})
    if isinstance(old := m.get("old_string"), str) and isinstance(new := m.get("new_string"), str):
        return max(len(old.splitlines()), len(new.splitlines()))
    return len(content.splitlines()) if isinstance(content := m.get("content"), str) else NOT_MEASURED


def _passed(m: Mapping[str, Any]) -> bool | str:
    if isinstance(passed := m.get("passed"), bool):
        return passed
    for key in ("exit_code", "returncode"):
        if not isinstance(code := m.get(key), bool) and isinstance(code, int):
            return code == 0
    if isinstance(is_error := m.get("is_error"), bool):
        return not is_error
    label = str(m.get("state") or m.get("status") or "").upper()
    return True if label in _STATUS_OK else (False if label in _STATUS_BAD else NOT_MEASURED)


def _parse_jsonl(lines: Iterable[str]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for line in lines:
        if (s := line.strip()).startswith("{"):
            with contextlib.suppress(json.JSONDecodeError):
                if isinstance(obj := json.loads(s), dict):
                    out.append(obj)
    return out


def _infer_from_cmd(cmd: Sequence[str] | None, runner: str, model: str) -> tuple[str, str]:
    for idx, tok in enumerate(tokens := list(cmd or ())):
        if runner == NOT_MEASURED and (base := os.path.basename(tok).lower()) in RECOGNISED_RUNNER_COMMANDS:
            runner = base
        if model == NOT_MEASURED and tok in {"--model", "-m"} and idx + 1 < len(tokens):
            model = tokens[idx + 1]
        elif model == NOT_MEASURED and tok.startswith("--model="):
            model = tok.split("=", 1)[1]
    return runner, model


def _infer_runner_and_model(cmd: Sequence[str] | None, events: Sequence[Mapping[str, Any]]) -> tuple[str, str]:
    runner, model = NOT_MEASURED, NOT_MEASURED
    for ev in events:
        if runner == NOT_MEASURED and isinstance(v := ev.get("runner") or ev.get("provider"), str) and v:
            runner = v
        cand = ev.get("model") or _map(ev.get("message")).get("model")
        if model == NOT_MEASURED and isinstance(cand, str) and cand:
            model = cand
    return _infer_from_cmd(cmd, runner, model)


def _model_wait(events: Sequence[Mapping[str, Any]]) -> float | str:
    measured: list[float] = []
    pairs = [(k, 0.001 if k.endswith("_ms") else 1.0) for k in _WAIT_KEYS]
    for ev in events:
        if (hit := next((v * s for k, s in pairs if (v := _as_float(ev.get(k))) is not None), None)) is not None:
            measured.append(hit)
            continue
        step = _map(ev.get("step_update"))
        is_m = ev.get("type") in {"model", "model_response"} or step.get("step_type") in {"model", "thinking"}
        if is_m and (dur := _duration(step or ev)) is not None:
            measured.append(dur)
    return round(sum(measured), 6) if measured else NOT_MEASURED


# why: a nameless event is kept nameless, so the scoped check treats it as a command tool and never as harmless;
# why: the name is read from the event itself, never from its arguments, which a caller controls.
def _tool_call_fields(raw: Mapping[str, Any], commands: Sequence[str | list[str]]) -> dict[str, Any]:
    tool_info, function = _map(raw.get("tool_info")), _map(raw.get("function"))
    named = (
        raw.get("tool_name")
        or raw.get("name")
        or tool_info.get("tool_name")
        or tool_info.get("name")
        or function.get("name")
    )
    event_type = raw.get("type")
    tool = named or ("" if event_type in _EVENT_TYPES else event_type) or ""
    # why: a line continuation alone is recorded as blank text, and as the first command it would hide the further ones.
    first, *further = dict.fromkeys(filter(str.strip, recorded := list(map(recorded_command, commands)))) or ("",)
    check = check_of_unmasked_words(commands, recorded)
    optional = {"further_commands": further, UNMASKED_CHECK: check}
    return {"tool": str(tool), "command": first, **{key: value for key, value in optional.items() if value}}


def _normalize_tool(raw: Mapping[str, Any], extra: Mapping[str, Any] | None = None) -> dict[str, Any]:
    comb = _agy_args.merged_tool_fields(raw, extra)
    name = str(comb.get("tool_name") or comb.get("name") or comb.get("type") or "shell")
    fields, dur = _tool_call_fields(raw, _agy_args.extract_tool_commands(raw, extra)), _duration(comb)
    return {
        "kind": _call_kind(name, call_commands(fields)),
        "duration_seconds": dur if dur is not None else NOT_MEASURED,
        **fields,
        "files": extract_tool_files(raw, extra),
        "argument_keys": sorted(set(map(recorded_command, extract_argument_keys(raw)))),
        "_lines": _lines_changed(comb),
        "_passed": _passed(comb),
        "_carries_arguments": carries_arguments(raw),
    }


def _collect_claude(ev: Mapping[str, Any], calls: dict[str, dict[str, Any]], out: list[dict[str, Any]]) -> None:
    if (etype := ev.get("type")) not in {"assistant", "user"}:
        return
    for raw_blk in _seq(_map(ev.get("message")).get("content")):
        blk, btype = _map(raw_blk), _map(raw_blk).get("type")
        if etype == "assistant" and btype in {"tool_use", "mcp_tool_use", "server_tool_use"}:
            if (cid := str(blk.get("id") or f"anon-{len(out)}")) not in calls:
                calls[cid] = _normalize_tool(blk, start := {"started_at": ev.get("timestamp")}) | {"_start": start}
                out.append(calls[cid])
        elif etype == "user" and btype in _CLAUDE_RES and (e := calls.get(str(blk.get("tool_use_id") or ""))):
            span = {**e["_start"], "ended_at": ev.get("timestamp")}
            if durations := [d for timed in (blk, ev, span) if (d := _duration(timed)) is not None]:
                e["duration_seconds"] = durations[0]
            if (p := _passed(blk)) != NOT_MEASURED:
                e["_passed"] = p


def _collect_stream_tools(events: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    claude_calls: dict[str, dict[str, Any]] = {}
    agy_calls: dict[str, list[dict[str, Any]]] = {}
    ordered: list[dict[str, Any]] = []
    for ev in events:
        if ev.get("type") == "tool_call" or ev.get("event") == "tool_call":
            ordered.append(_normalize_tool(ev))
            continue
        if ev.get("type") == "item.completed" and (it := _map(ev.get("item"))).get("type") in _CODEX_TOOLS:
            ordered.append(_normalize_tool(it))
            continue
        if ev.get("event") == "step_update":
            step = _map(ev.get("step_update"))
            if step.get("step_type") in _AGY_TOOLS or step.get("tool_name") or step.get("tool_info"):
                key = agy_step_key(step, len(agy_calls))
                add_step_tool_call(agy_calls.setdefault(key, []), _normalize_tool(step), _call_kind)
            continue
        _collect_claude(ev, claude_calls, ordered)
    return [*ordered, *(call for calls in agy_calls.values() for call in calls)]


def _test_run_rows(item: Mapping[str, Any]) -> list[dict[str, Any]]:
    commands = call_commands(item)
    # why: a tool named after its test run can report a command that names no test runner, or none at all.
    tests = [c for c in commands if classify_tool_kind("", c) == "test_run"] or [str(item["command"])]
    # why: the call was timed once, so only one row carries its duration and a sum over the rows stays right.
    return [
        {
            "command": command,
            "duration_seconds": NOT_MEASURED if position else item["duration_seconds"],
            "passed": item["_passed"],
            "scope": classify_test_scope(command),
        }
        for position, command in enumerate(tests)
    ]


def _split_tool_items(items: Sequence[Mapping[str, Any]]) -> tuple[list[dict[str, Any]], ...]:
    tool_calls, edits, test_runs = [], [], []
    for it in items:
        tool_calls.append({k: it[k] for k in (*_TOOL_ROW, "further_commands", UNMASKED_CHECK) if k in it})
        if it["kind"] == "edit":
            edits.extend({"path": p, "lines_changed": it["_lines"]} for p in (it["files"] or [NOT_MEASURED]))
        elif it["kind"] == "test_run":
            test_runs.extend(_test_run_rows(it))
    return tool_calls, edits, test_runs


def _token_counts(reported: Iterable[Any]) -> dict[str, int | str]:
    counts = zip(TOKEN_FIELDS, map(_as_int, reported), strict=True)
    return {field: NOT_MEASURED if count is None else count for field, count in counts}


def _token_counts_by_reported_model(
    events: Sequence[Mapping[str, Any]], row_model: str
) -> dict[str, dict[str, int | str]]:
    last_result = next((ev for ev in reversed(events) if ev.get("type") == "result"), {})
    usages = {m: u for m, u in _map(last_result.get("modelUsage")).items() if isinstance(u, Mapping)}
    # why: the row's counts cover the whole turn under the model named at its start; only a split says who used them.
    split = {model: _token_counts(usage.get(key) for key in _MODEL_USAGE_KEYS) for model, usage in usages.items()}
    if len(split) > 1:
        return split
    # why: a lone model without any count would hide the counts that the usage block of the result reports.
    return {m: counts for m, counts in split.items() if m != row_model and set(counts.values()) != {NOT_MEASURED}}


def build_turn_record(
    cfg: Any, result: Any, raw_stdout: str, started_utc: str, *, cmd: Sequence[str] | None = None
) -> dict[str, Any]:
    events = _parse_jsonl((raw_stdout or "").split("\n"))
    (runner, model), model_wait = _infer_runner_and_model(cmd, events), _model_wait(events)
    tool_calls, edits, test_runs = _split_tool_items(_collect_stream_tools(events))
    wall, u = round(max(0.0, float(getattr(result, "elapsed_seconds", 0.0))), 6), getattr(result, "token_usage", None)
    ok = isinstance(model_wait, float) and all(isinstance(tc["duration_seconds"], float) for tc in tool_calls)
    tool_sum = sum(float(tc["duration_seconds"]) for tc in tool_calls) if ok else 0.0
    return {
        "timestamp_utc": started_utc,
        "stage": getattr(cfg, "stage", "turn") or "turn",
        "runner": runner,
        "model": model,
        "model_wait_seconds": model_wait,
        **_token_counts(getattr(u, attribute, None) for attribute in _TOKEN_USAGE_ATTRIBUTES),
        **({"tokens_by_model": split} if (split := _token_counts_by_reported_model(events, model)) else {}),
        "tool_calls": tool_calls,
        "edits": edits,
        "test_runs": test_runs,
        "idle_seconds": round(max(0.0, wall - float(model_wait) - tool_sum), 6) if ok else NOT_MEASURED,
        "wall_seconds": wall,
        **({"event_shapes": shapes} if (shapes := collect_agy_event_shapes(events)) else {}),
    }


def record_turn_observability(
    cfg: Any, result: Any, raw_stdout: str, started_utc: str, *, cmd: Sequence[str] | None = None
) -> dict[str, Any]:
    record = build_turn_record(cfg, result, raw_stdout, started_utc, cmd=cmd)
    raw, cwd = getattr(cfg, "observability_log_path", None), getattr(cfg, "cwd", None)
    if (target := Path(raw) if raw else (default_observability_log_path(cwd) if cwd else None)) is None:
        return record
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, separators=(",", ":")) + "\n")
    except OSError as exc:
        logging.getLogger(__name__).debug("Unable to write turn observability record to %s: %s", target, exc)
    return record


def read_observability_rows(log_path: str | Path) -> list[dict[str, Any]]:
    return _parse_jsonl(p.read_text(encoding="utf-8").splitlines()) if (p := Path(log_path)).is_file() else []
