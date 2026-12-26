from __future__ import annotations

import inspect
import json
import os
import re
import shlex
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

_SCHEMA = "holon-background-run-record-v1"
_RECORD_FILENAME = "run-record.json"
_PLUGIN_PREFIX = "_holon_bg_record_"
_PYTHONPATH_VAR = "PYTHONPATH"
_ADDOPTS_VAR = "PYTEST_ADDOPTS"
_VALID_OUTCOMES = frozenset({"passed", "failed", "error", "skipped", "xfailed", "xpassed"})
_SUMMARY_LINE_RE = re.compile(r"^[=\s]*(?P<counts>(?:\d+ [A-Za-z]+(?:, | and )?)+)\s+in\s+[\d.]+s\b")
_COUNT_RE = re.compile(r"(\d+) (passed|failed|errors?)\b")


@dataclass(frozen=True)
class _RunRecord:
    collected: tuple[str, ...]
    outcomes: Mapping[str, str]
    session_status: int
    tampered: bool = False


def _outcome_for_report(when: str, outcome: str, wasxfail: bool, current: str | None) -> str | None:
    if when == "setup":
        return (
            "error"
            if outcome == "failed"
            else (("xfailed" if wasxfail else "skipped") if outcome == "skipped" else None)
        )
    if when == "call":
        mapped = {
            "passed": "xpassed" if wasxfail else "passed",
            "failed": "failed",
            "skipped": "xfailed" if wasxfail else "skipped",
        }
        return mapped.get(outcome)
    return "error" if when == "teardown" and outcome == "failed" and current != "failed" else None


def _strip_record_overlay(env: Any, record_dir: str, module_name: str) -> None:
    raw_path = env.get(_PYTHONPATH_VAR, "")
    if raw_path:
        kept_paths = [entry for entry in raw_path.split(os.pathsep) if entry and entry != record_dir]
        if kept_paths:
            env[_PYTHONPATH_VAR] = os.pathsep.join(kept_paths)
        else:
            env.pop(_PYTHONPATH_VAR, None)
    raw_opts = env.get(_ADDOPTS_VAR, "")
    if not raw_opts:
        return
    tokens = shlex.split(raw_opts)
    kept_opts: list[str] = []
    skip_next = False
    for idx, token in enumerate(tokens):
        if skip_next:
            skip_next = False
            continue
        if token == "-p" and idx + 1 < len(tokens) and tokens[idx + 1] == module_name:
            skip_next = True
            continue
        if token != f"-p{module_name}":
            kept_opts.append(token)
    if kept_opts:
        env[_ADDOPTS_VAR] = shlex.join(kept_opts)
    else:
        env.pop(_ADDOPTS_VAR, None)


class _RecordPlugin:
    def __init__(self, record_path: str, nonce: str) -> None:
        self._record_path = record_path
        self._nonce = nonce
        self._collected: list[str] = []
        self._outcomes: dict[str, str] = {}
        self._is_worker = False

    def pytest_configure(self, config: Any) -> None:
        self._is_worker = hasattr(config, "workerinput")

    def pytest_collection_finish(self, session: Any) -> None:
        if not self._is_worker and session.items:
            self._collected = [item.nodeid for item in session.items]

    def pytest_xdist_node_collection_finished(self, ids: list[str]) -> None:
        if not self._is_worker and not self._collected:
            self._collected = list(ids)

    def pytest_runtest_logreport(self, report: Any) -> None:
        if self._is_worker:
            return
        nodeid = report.nodeid
        # why: pytest sets wasxfail to the empty string for @pytest.mark.xfail without a reason.
        wasxfail = getattr(report, "wasxfail", None) is not None
        updated = _outcome_for_report(report.when, report.outcome, wasxfail, self._outcomes.get(nodeid))
        if updated is not None:
            self._outcomes[nodeid] = updated

    def pytest_sessionfinish(self, exitstatus: Any) -> None:
        if self._is_worker:
            return
        # why: if the record file already exists before sessionfinish, a measured test wrote to it.
        tampered = os.path.exists(self._record_path)
        status = int(exitstatus) if isinstance(exitstatus, int) and not isinstance(exitstatus, bool) else -1
        payload = {
            "schema": _SCHEMA,
            "nonce": self._nonce,
            "collected": self._collected,
            "outcomes": self._outcomes,
            "session_status": status,
            "tampered": tampered,
        }
        unfinished = f"{self._record_path}.unfinished"
        with open(unfinished, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        os.replace(unfinished, self._record_path)


def _prepare_run_record(record_dir: str, env: Mapping[str, str]) -> tuple[dict[str, str], str, str]:
    # why: PYTHONPATH/PYTEST_ADDOPTS affect uv, taskipy, pytest controller, xdist workers, and nested test subprocesses;
    # why: the controller strips both in pytest_configure so workers and nested test subprocesses never load the shim.
    resolved_dir = os.path.realpath(record_dir)
    nonce = uuid.uuid4().hex
    record_path = os.path.join(resolved_dir, _RECORD_FILENAME)
    module_name = f"{_PLUGIN_PREFIX}{nonce}"
    shim_path = os.path.join(resolved_dir, f"{module_name}.py")
    shim_source = (
        "from __future__ import annotations\n"
        "import json\n"
        "import os\n"
        "import shlex\n"
        "from typing import Any\n\n"
        f"_SCHEMA = {_SCHEMA!r}\n"
        f"_PYTHONPATH_VAR = {_PYTHONPATH_VAR!r}\n"
        f"_ADDOPTS_VAR = {_ADDOPTS_VAR!r}\n\n"
        f"{inspect.getsource(_outcome_for_report)}\n"
        f"{inspect.getsource(_strip_record_overlay)}\n"
        f"{inspect.getsource(_RecordPlugin)}\n"
        "def pytest_configure(config: Any) -> None:\n"
        "    if not hasattr(config, 'workerinput'):\n"
        f"        _strip_record_overlay(os.environ, {resolved_dir!r}, {module_name!r})\n"
        f"    plugin = _RecordPlugin({record_path!r}, {nonce!r})\n"
        f"    config.pluginmanager.register(plugin, name={f'{module_name}_plugin'!r})\n"
    )
    with open(shim_path, "w", encoding="utf-8") as handle:
        handle.write(shim_source)
    overlaid = dict(env)
    existing_path = overlaid.get(_PYTHONPATH_VAR, "")
    overlaid[_PYTHONPATH_VAR] = f"{resolved_dir}{os.pathsep}{existing_path}" if existing_path else resolved_dir
    existing_opts = overlaid.get(_ADDOPTS_VAR, "").strip()
    plugin_opt = f"-p {module_name}"
    overlaid[_ADDOPTS_VAR] = f"{existing_opts} {plugin_opt}".strip() if existing_opts else plugin_opt
    return overlaid, record_path, nonce


def _valid_collected(value: Any) -> bool:
    return (
        isinstance(value, list)
        and bool(value)
        and all(isinstance(item, str) and item for item in value)
        and len(set(value)) == len(value)
    )


def _valid_outcomes(value: Any) -> bool:
    if not isinstance(value, dict):
        return False
    return all(isinstance(k, str) and k and v in _VALID_OUTCOMES for k, v in value.items())


def _read_run_record(record_path: str, expected_nonce: str) -> _RunRecord | None:
    if not record_path or not expected_nonce:
        return None
    try:
        with open(record_path, encoding="utf-8") as handle:
            raw = json.load(handle)
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or raw.get("schema") != _SCHEMA or raw.get("nonce") != expected_nonce:
        return None
    tampered = raw.get("tampered")
    collected = raw.get("collected")
    outcomes = raw.get("outcomes")
    session_status = raw.get("session_status")
    if (
        not isinstance(tampered, bool)
        or not _valid_collected(collected)
        or not _valid_outcomes(outcomes)
        or type(session_status) is not int
    ):
        return None
    return _RunRecord(tuple(collected), dict(outcomes), session_status, tampered)


def _summary_lines_disagree(output: str) -> bool:
    seen: set[tuple[int, int, int]] = set()
    for line in output.splitlines():
        match = _SUMMARY_LINE_RE.match(line.strip())
        if not match:
            continue
        counts = {"passed": 0, "failed": 0, "error": 0}
        for number, label in _COUNT_RE.findall(match.group("counts")):
            counts[label.rstrip("s")] += int(number)
        seen.add((counts["passed"], counts["failed"], counts["error"]))
    return len(seen) > 1
