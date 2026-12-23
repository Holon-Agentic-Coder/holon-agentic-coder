from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import statistics
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from sandbox_executor.redaction import redact_command, redact_command_args

NOT_MEASURED, DEFAULT_LOG_RELPATH = "not_measured", Path(".holon") / "observability" / "turns.jsonl"
TOOL_KINDS, TEST_SCOPES = ("read", "search", "edit", "shell", "test_run"), ("targeted", "full_suite")
_BUCKETS = ("model_wait", "read", "search", "edit", "shell", "test_run", "idle")
_RUNNERS = frozenset({"claude", "codex", "agy", "gemini", "opencode", "aider", "cursor", "antigravity"})
_READ_TOOLS = frozenset({"read", "read_file", "view_file", "cat", "head", "tail", "open_file"})
_SEARCH_TOOLS = frozenset({"grep", "glob", "find", "search", "ripgrep", "rg", "list_dir", "grep_search"})
_EDIT_TOOLS = frozenset({"edit", "write", "edit_file", "write_file", "apply_patch", "patch", "file_change"})
_EDIT_EXTRA = frozenset({"str_replace_editor", "replace_file_content", "multi_replace_file_content"})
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
_TOOL_ROW = {"kind": list(TOOL_KINDS), "duration_seconds": "float|not_measured", "command": "str", "files": ["str"]}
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
        "tokens_in": "int|not_measured",
        "tokens_out": "int|not_measured",
        "tool_calls": [_TOOL_ROW],
        "edits": [{"path": "str|not_measured", "lines_changed": "int|not_measured"}],
        "test_runs": [{**_TEST_ROW, "scope": list(TEST_SCOPES)}],
        "idle_seconds": "float|not_measured",
        "wall_seconds": "Engine wall-clock seconds",
    },
}


def default_observability_log_path(cwd: str | Path | None) -> Path:
    return (Path(cwd) if cwd else Path.cwd()) / DEFAULT_LOG_RELPATH


def classify_tool_kind(tool_name: str, command: str = "") -> str:
    name = tool_name.strip().lower()
    for kind, tools in (("read", _READ_TOOLS), ("search", _SEARCH_TOOLS), ("edit", _EDIT_TOOLS | _EDIT_EXTRA)):
        if name in tools:
            return kind
    return "test_run" if (command and _TEST_CMD_RE.search(command)) or ("test" in name and "run" in name) else "shell"


def classify_test_scope(command: str) -> str:
    return "targeted" if _TARGETED_RE.search(command) else "full_suite"


def _map(val: Any) -> Mapping[str, Any]:
    return val if isinstance(val, Mapping) else {}


def _as_float(val: Any) -> float | None:
    return float(val) if not isinstance(val, bool) and isinstance(val, (int, float)) and val >= 0 else None


def _as_int(val: Any) -> int | None:
    return val if not isinstance(val, bool) and isinstance(val, int) and val >= 0 else None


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


def _extract_files(m: Mapping[str, Any]) -> list[str]:
    items = [m.get(k) for k in ("path", "file_path", "target_file", "filename")]
    raw = m.get("files") or m.get("paths") or m.get("changes")
    seq = (raw,) if isinstance(raw, (str, Mapping)) else _seq(raw)
    items.extend(x.get("path") if isinstance(x, Mapping) else x for x in seq)
    return list(dict.fromkeys(c for c in items if isinstance(c, str) and c.strip()))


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
        if runner == NOT_MEASURED and (base := os.path.basename(tok).lower()) in _RUNNERS:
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


def _normalize_tool(raw: Mapping[str, Any], extra: Mapping[str, Any] | None = None) -> dict[str, Any]:
    comb = {**_map(raw.get("input")), **_map(raw.get("tool_info")), **raw, **(extra or {})}
    name = str(comb.get("tool_name") or comb.get("name") or comb.get("type") or "shell")
    cmd, dur = str(comb.get("command") or comb.get("cmd") or ""), _duration(comb)
    return {
        "kind": classify_tool_kind(name, cmd),
        "duration_seconds": dur if dur is not None else NOT_MEASURED,
        "command": redact_command(redact_command_args([cmd])[0].split(" ")),
        "files": _extract_files(comb),
        "_lines": _lines_changed(comb),
        "_passed": _passed(comb),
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


def _agy_key(step: Mapping[str, Any], fallback: int) -> str:
    if not isinstance(idx := step.get("step_index"), bool) and isinstance(idx, int):
        return str(idx)
    return str(next((v for k in ("step_id", "call_id") if (v := step.get(k)) is not None and v != ""), fallback))


def _collect_stream_tools(events: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    claude_calls, agy_calls, ordered = {}, {}, []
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
                agy_calls[_agy_key(step, len(agy_calls))] = _normalize_tool(step)
            continue
        _collect_claude(ev, claude_calls, ordered)
    return [*ordered, *agy_calls.values()]


def _split_tool_items(items: Sequence[Mapping[str, Any]]) -> tuple[list[dict[str, Any]], ...]:
    tool_calls, edits, test_runs = [], [], []
    for it in items:
        tool_calls.append({k: it[k] for k in ("kind", "duration_seconds", "command", "files")})
        if it["kind"] == "edit":
            edits.extend({"path": p, "lines_changed": it["_lines"]} for p in (it["files"] or [NOT_MEASURED]))
        elif it["kind"] == "test_run":
            c, d, p = str(it["command"]), it["duration_seconds"], it["_passed"]
            test_runs.append({"command": c, "duration_seconds": d, "passed": p, "scope": classify_test_scope(c)})
    return tool_calls, edits, test_runs


def build_turn_record(
    cfg: Any, result: Any, raw_stdout: str, started_utc: str, *, cmd: Sequence[str] | None = None
) -> dict[str, Any]:
    events = _parse_jsonl((raw_stdout or "").splitlines())
    (runner, model), model_wait = _infer_runner_and_model(cmd, events), _model_wait(events)
    tool_calls, edits, test_runs = _split_tool_items(_collect_stream_tools(events))
    wall, u = round(max(0.0, float(getattr(result, "elapsed_seconds", 0.0))), 6), getattr(result, "token_usage", None)
    ok = isinstance(model_wait, float) and all(isinstance(tc["duration_seconds"], float) for tc in tool_calls)
    tool_sum = sum(float(tc["duration_seconds"]) for tc in tool_calls) if ok else 0.0
    in_tok, out_tok = _as_int(getattr(u, "input_tokens", None)), _as_int(getattr(u, "output_tokens", None))
    return {
        "timestamp_utc": started_utc,
        "stage": getattr(cfg, "stage", "turn") or "turn",
        "runner": runner,
        "model": model,
        "model_wait_seconds": model_wait,
        "tokens_in": in_tok if in_tok is not None else NOT_MEASURED,
        "tokens_out": out_tok if out_tok is not None else NOT_MEASURED,
        "tool_calls": tool_calls,
        "edits": edits,
        "test_runs": test_runs,
        "idle_seconds": round(max(0.0, wall - float(model_wait) - tool_sum), 6) if ok else NOT_MEASURED,
        "wall_seconds": wall,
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


def _collect_stage_samples(stage_rows: Sequence[Mapping[str, Any]]) -> dict[str, list[float]]:
    samples: dict[str, list[float]] = {b: [] for b in _BUCKETS}
    for row in stage_rows:
        for b, key in (("model_wait", "model_wait_seconds"), ("idle", "idle_seconds")):
            if (val := _as_float(row.get(key))) is not None:
                samples[b].append(val)
        for tc in row.get("tool_calls") or ():
            m = _map(tc)
            if (k := m.get("kind")) in samples and (d := _as_float(m.get("duration_seconds"))) is not None:
                samples[str(k)].append(d)
    return samples


def _summarise_stage(stage_rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    wall = round(sum(v for r in stage_rows if (v := _as_float(r.get("wall_seconds"))) is not None), 6)
    totals = {b: round(sum(vs), 6) for b, vs in _collect_stage_samples(stage_rows).items() if vs}
    t_in = [v for r in stage_rows if (v := _as_int(r.get("tokens_in"))) is not None]
    t_out = [v for r in stage_rows if (v := _as_int(r.get("tokens_out"))) is not None]
    buckets: dict[str, Any] = {b: {"seconds": NOT_MEASURED, "percent": NOT_MEASURED} for b in _BUCKETS}
    for b, secs in totals.items():
        buckets[b] = {"seconds": secs, "percent": round(secs / wall * 100.0, 2) if wall > 0 else NOT_MEASURED}
    return {
        "turns": len(stage_rows),
        "wall_seconds": wall,
        "tokens_in": sum(t_in) if t_in else NOT_MEASURED,
        "tokens_out": sum(t_out) if t_out else NOT_MEASURED,
        "buckets": buckets,
        "largest_bucket": max(totals, key=lambda k: totals[k]) if totals else NOT_MEASURED,
    }


def _cycle_signals(row: Mapping[str, Any]) -> tuple[float, bool, list[Mapping[str, Any]]]:
    tool_kinds = [_map(tc).get("kind") for tc in (row.get("tool_calls") or ())]
    test_runs = [tr for tr in (row.get("test_runs") or ()) if isinstance(tr, Mapping)]
    return _as_float(row.get("wall_seconds")) or 0.0, bool(row.get("edits")) or "edit" in tool_kinds, test_runs


def _summarise_cycles(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    durations, first_green, elapsed, c_wall, active, saw_edit = [], None, 0.0, 0.0, False, False
    for row in rows:
        wall, has_edit, trs = _cycle_signals(row)
        elapsed += wall
        active, c_wall, saw_edit = (True, wall, has_edit) if not active else (True, c_wall + wall, saw_edit or has_edit)
        if saw_edit and trs:
            durations.append(round(c_wall, 6))
            active, c_wall, saw_edit = False, 0.0, False
        if first_green is None and any(tr.get("passed") is True for tr in trs):
            first_green = round(elapsed, 6)
    return {
        "cycle_count": len(durations),
        "median_cycle_seconds": round(statistics.median(durations), 6) if durations else NOT_MEASURED,
        "time_to_first_green_seconds": first_green if first_green is not None else NOT_MEASURED,
    }


def summarise_flow_observability(rows: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    grouped: dict[str, list[Mapping[str, Any]]] = {}
    for row in (row_list := list(rows)):
        grouped.setdefault(str(row.get("stage") or "turn"), []).append(row)
    return {"stages": {s: _summarise_stage(r) for s, r in grouped.items()}, "cycles": _summarise_cycles(row_list)}
