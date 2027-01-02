from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from sandbox_executor.review_test_selection import ADDOPTS

RECORD_RERUN_COMMAND = ("uv", "run", "--no-sync", "python", "-m", "pytest", "-p", "no:cacheprovider")
RECORD_OPTIONS = ("-o", "junit_family=xunit2", "-o", "junit_logging=all")
FULL_TEXT_OPTIONS = ("-vvv", "--tb=long")
_RECORD_PLUGIN = "holon_session_record"
_NODE_ID_PROPERTY = "holon_node_id"
_ENDED_EARLY_PROPERTY = "holon_ended_early"
_AUTOLOAD_OFF = "PYTEST_DISABLE_PLUGIN_AUTOLOAD"
# why: the runner finds the plugin as an entry point of the record folder; a plugin named in the options would end every
# why: later session that still holds this environment, because the folder is gone after the run.
_RECORD_PLUGIN_METADATA = {
    "METADATA": f"Metadata-Version: 2.1\nName: {_RECORD_PLUGIN}\nVersion: 1\n",
    "entry_points.txt": f"[pytest11]\n{_RECORD_PLUGIN} = {_RECORD_PLUGIN}\n",
}
# why: the measured project never installs this package, so its runner loads the plugin from the record folder. The
# why: runner's own record gives every test its whole id, and no verbosity lifts the runner's limits on list entries.
_RECORD_PLUGIN_SOURCE = """\
import doctest
import json
import os
import sys
import traceback
import zlib
from pathlib import Path

import pytest
from _pytest.junitxml import xml_key

try:
    from _pytest.nodeid import NodeId as _NodeId
except ImportError:
    _NodeId = None

SETTINGS = json.loads(Path(__file__).with_name("settings.json").read_text(encoding="utf-8"))


class NodeIds:
    def __init__(self, config, xml):
        self.config, self.xml = config, xml

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_logreport(self, report):
        if report.when not in ("setup", "call", "teardown"):
            report.when = "call"
        reporter = self.xml.node_reporter(report)
        if not reporter.properties:
            raw = report.nodeid
            parsed = _NodeId.parse(raw) if _NodeId and isinstance(raw, str) else raw
            reporter.add_property("holon_node_id", str(self.config.cwd_relative_nodeid(parsed)))

    def pytest_keyboard_interrupt(self):
        self.xml.add_global_property("holon_ended_early", "interrupt")

    def pytest_internalerror(self):
        self.xml.add_global_property("holon_ended_early", "internal error")


@pytest.hookimpl(trylast=True)
def pytest_configure(config):
    xml = config.stash.get(xml_key, None)
    if xml is not None:
        config.pluginmanager.register(NodeIds(config, xml))
    if hasattr(config, "workerinput") or getattr(config.option, "dist", "no") == "no":
        sys.path[:] = [entry for entry in sys.path if entry != str(Path(__file__).parent)]
        for name, value in SETTINGS["environment"].items():
            os.environ.pop(name, None)
            if value is not None:
                os.environ[name] = value


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config, items):
    only, left_out = set(SETTINGS["only"]), set(SETTINGS["left_out"])
    kept, dropped = [], []
    for item in items:
        raw = item.nodeid
        node_id = str(config.cwd_relative_nodeid(_NodeId.parse(raw) if (_NodeId and isinstance(raw, str)) else raw))
        (dropped if node_id in left_out or (only and node_id not in only) else kept).append(item)
    if dropped:
        config.hook.pytest_deselected(items=dropped)
        items[:] = kept


def whole_path(_formatter, path):
    text = str(path)
    in_environment = text.startswith(sys.prefix + os.sep)
    return f"<environment {zlib.crc32(sys.prefix.encode())}>{text[len(sys.prefix) :]}" if in_environment else text


def show_whole_values():
    from _pytest._code import code
    from _pytest._io.saferepr import SafeRepr

    limited_init = SafeRepr.__init__

    def unlimited_init(self, maxsize, use_ascii=False):
        limited_init(self, None, use_ascii)
        for name, value in vars(self).items():
            if name.startswith("max") and value is not None:
                setattr(self, name, sys.maxsize)

    SafeRepr.__init__ = unlimited_init
    formatter = getattr(code, "ExceptionInfoFormatter", None) or code.FormattedExcinfo
    formatter._makepath = whole_path
    pytest.Config.get_verbosity = lambda _config, _kind=None: 3
    # why: a test case class of the standard library cuts its own messages; doctest builds on that same class.
    library_case = doctest.DocTestCase.__base__
    library_case.maxDiff = None
    sys.modules[library_case.__module__].safe_repr.__globals__["_MAX_LENGTH"] = sys.maxsize
    group_limits = traceback.TracebackException.__init__.__kwdefaults__
    group_limits.update(max_group_width=sys.maxsize, max_group_depth=sys.maxsize)


if SETTINGS["full_text"]:
    show_whole_values()
"""

_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_SUMMARY_BANNER = re.compile(r"^={3,}\s+short test summary info\s+={3,}$")
_SECTION_BANNER = re.compile(r"^(?:={3,}|_{3,}\s)")
_CAPTURED_BANNER = re.compile(r"^-{3,}\s+Captured\s+")
_OUTCOME_LINE = re.compile(r"^(?:\[gw\d+\]\s*)?(?P<kind>FAILED|ERROR) (?P<id>.+?)(?:\s+-\s.*)?$")

SessionRun = Callable[[list[str], str, float, Mapping[str, str]], "subprocess.CompletedProcess[str]"]


@dataclass(frozen=True)
class TestFailureRecord:
    __test__ = False

    node_id: str
    outcome: str
    phase: str
    message: str
    text: str
    system_out: str
    system_err: str


@dataclass(frozen=True)
class RunRecords:
    tests: int
    failures: int
    errors: int
    skipped: int
    records: tuple[TestFailureRecord, ...]
    readable: bool = True
    # why: pytest.exit can end a session with the exit code of failed tests, so the code alone does not show it.
    ended_early: bool = False

    @property
    def failing_ids(self) -> tuple[str, ...]:
        failing = (record.node_id for record in self.records if record.outcome in ("failed", "error"))
        return tuple(dict.fromkeys(node_id for node_id in failing if node_id))


UNREADABLE_RECORDS = RunRecords(0, 0, 0, 0, (), readable=False)


@dataclass(frozen=True)
class RecordRequest:
    full_text: bool = False
    only: tuple[str, ...] = ()
    left_out: tuple[str, ...] = ()


FULL_TEXT_RECORD = RecordRequest(full_text=True)


def _error_phase(message: str) -> str:
    lowered = message.lower()
    if "teardown" in lowered:
        return "teardown"
    if "setup" in lowered:
        return "setup"
    return "collect"


def _recorded_node_id(case: ET.Element) -> str:
    # why: a test can record properties of its own; the plugin adds the real id before any of them.
    first = next(iter(case.iterfind("properties/property")), None)
    if first is None or first.attrib.get("name") != _NODE_ID_PROPERTY:
        return ""
    return first.attrib.get("value", "")


def _case_records(case: ET.Element) -> list[TestFailureRecord]:
    node_id = _recorded_node_id(case)
    captured = (case.findtext("system-out") or "", case.findtext("system-err") or "")
    found: list[TestFailureRecord] = []
    for child in case:
        if child.tag not in ("failure", "error", "skipped"):
            continue
        message = child.attrib.get("message", "")
        outcome = "failed" if child.tag == "failure" else child.tag
        phase = _error_phase(message) if child.tag == "error" else "call"
        found.append(TestFailureRecord(node_id, outcome, phase, message, child.text or "", *captured))
    return found or [TestFailureRecord(node_id, "passed", "call", "", "", *captured)]


def parse_junit_records(xml_path: str) -> RunRecords | None:
    try:
        root = ET.parse(xml_path).getroot()
        suites = (
            list(root.findall("testsuite")) if root.tag == "testsuites" else [root] if root.tag == "testsuite" else []
        )
        if not suites:
            return None
        tests = sum(int(suite.attrib.get("tests", "0")) for suite in suites)
        failures = sum(int(suite.attrib.get("failures", "0")) for suite in suites)
        errors = sum(int(suite.attrib.get("errors", "0")) for suite in suites)
        skipped = sum(int(suite.attrib.get("skipped", "0")) for suite in suites)
        records = tuple(
            record for suite in suites for case in suite.findall("testcase") for record in _case_records(case)
        )
        ended_early = any(
            suite.find(f"properties/property[@name='{_ENDED_EARLY_PROPERTY}']") is not None for suite in suites
        )
        return RunRecords(tests, failures, errors, skipped, records, ended_early=ended_early)
    except (OSError, ET.ParseError, ValueError):
        return None


def _record_session(
    env: Mapping[str, str],
    request: RecordRequest,
    launch: Callable[[tuple[str, ...], dict[str, str]], subprocess.CompletedProcess[str]],
) -> tuple[subprocess.CompletedProcess[str], RunRecords]:
    folder = tempfile.mkdtemp(prefix="holon-junit-")
    record_path = os.path.join(folder, "results.xml")
    settings = {
        "full_text": request.full_text,
        "only": request.only,
        "left_out": request.left_out,
        # why: a pytest session started by a test must not inherit the record options and overwrite this record.
        "environment": {name: env.get(name) for name in (ADDOPTS, "PYTHONPATH")},
    }
    try:
        Path(folder, f"{_RECORD_PLUGIN}.py").write_text(_RECORD_PLUGIN_SOURCE, encoding="utf-8")
        metadata_folder = Path(folder, f"{_RECORD_PLUGIN}-1.dist-info")
        metadata_folder.mkdir()
        for name, content in _RECORD_PLUGIN_METADATA.items():
            (metadata_folder / name).write_text(content, encoding="utf-8")
        Path(folder, "settings.json").write_text(json.dumps(settings), encoding="utf-8")
        # why: PYTHONPATH here and PYTEST_ADDOPTS in the launch reach every child: uv, the project task and its shell,
        # why: the pytest controller, its xdist workers and the processes that tests start. The plugin puts both values
        # why: back in the process that runs the tests, so a process started by a test sees the caller's own values.
        python_path = os.pathsep.join(part for part in (folder, env.get("PYTHONPATH")) if part)
        style = FULL_TEXT_OPTIONS if request.full_text else ()
        # why: a runner that loads no entry points still loads a plugin that its options name.
        named = ("-p", _RECORD_PLUGIN) if env.get(_AUTOLOAD_OFF) else ()
        options = (*named, *RECORD_OPTIONS, *style, f"--junitxml={record_path}")
        result = launch(options, {**env, "PYTHONPATH": python_path})
        return result, parse_junit_records(record_path) or UNREADABLE_RECORDS
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def run_with_records(
    failing_ids: tuple[str, ...],
    run: Callable[[list[str], dict[str, str]], subprocess.CompletedProcess[str]],
    env: Mapping[str, str],
    request: RecordRequest,
) -> tuple[subprocess.CompletedProcess[str], RunRecords]:
    return _record_session(
        env, request, lambda options, session_env: run([*RECORD_RERUN_COMMAND, *options, *failing_ids], session_env)
    )


def run_command_with_records(
    run: Callable[[dict[str, str]], subprocess.CompletedProcess[str]],
    env: Mapping[str, str],
    request: RecordRequest,
) -> tuple[subprocess.CompletedProcess[str], RunRecords]:
    def launch(options: tuple[str, ...], session_env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        # why: the command can be a project task that takes no runner option, and the runner reads this variable.
        kept = env.get(ADDOPTS, "")
        return run({**session_env, ADDOPTS: f"{kept} {shlex.join(options)}".strip()})

    return _record_session(env, request, launch)


def _is_valid_node_id(candidate: str) -> bool:
    if "::" in candidate:
        file_part = candidate.split("::", 1)[0]
        return bool(file_part) and not file_part.startswith(":") and ".py" in file_part and " " not in file_part
    return candidate.endswith(".py") and ":" not in candidate and " " not in candidate


def _lines_outside_captured_sections(lines: list[str]) -> list[str]:
    kept: list[str] = []
    in_captured = False
    for line in lines:
        stripped = line.strip()
        if _CAPTURED_BANNER.match(stripped):
            in_captured = True
            continue
        if in_captured and _SECTION_BANNER.match(stripped):
            in_captured = False
        if not in_captured:
            kept.append(line)
    return kept


def reported_and_summary_lines(output: str) -> tuple[list[str], list[list[str]]]:
    reported = _lines_outside_captured_sections(_ANSI.sub("", output).splitlines())
    sections: list[list[str]] = []
    in_section = False
    for line in reported:
        stripped = line.strip()
        if _SUMMARY_BANNER.match(stripped):
            sections.append([])
            in_section = True
        elif stripped.startswith("==="):
            in_section = False
        elif in_section:
            sections[-1].append(stripped)
    return reported, sections


def extract_failing_ids(output: str, *, every_session: bool = False) -> tuple[str, ...]:
    reported, sections = reported_and_summary_lines(output)
    # why: a failing test can print a summary banner of its own; pytest writes the real one after every test's output.
    summaries = sections if every_session else sections[-1:]
    ids: dict[str, None] = {}
    for line in [line for section in summaries for line in section] if summaries else reported:
        match = _OUTCOME_LINE.match(line.strip())
        if not match:
            continue
        candidate = match.group("id").rstrip(":")
        if _is_valid_node_id(candidate):
            ids.setdefault(candidate, None)
    return tuple(ids)
