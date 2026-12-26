from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Callable, Mapping
from dataclasses import dataclass

RECORD_RERUN_COMMAND = (
    "uv",
    "run",
    "--no-sync",
    "python",
    "-m",
    "pytest",
    "-p",
    "no:cacheprovider",
    "-vv",
    "--tb=long",
    "-o",
    "junit_family=xunit2",
    "-o",
    "junit_logging=all",
)

_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_SUMMARY_BANNER = re.compile(r"^={3,}\s+short test summary info\s+={3,}$")
_SECTION_BANNER = re.compile(r"^(?:={3,}|_{3,}\s)")
_CAPTURED_BANNER = re.compile(r"^-{3,}\s+Captured\s+")
_OUTCOME_LINE = re.compile(r"^(?:\[gw\d+\]\s*)?(?P<kind>FAILED|ERROR) (?P<id>.+?)(?:\s+-\s.*)?$")

SessionRun = Callable[[list[str], str, float, Mapping[str, str]], "subprocess.CompletedProcess[str]"]


@dataclass(frozen=True)
class TestFailureRecord:
    __test__ = False

    classname: str
    name: str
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


UNREADABLE_RECORDS = RunRecords(0, 0, 0, 0, (), readable=False)


def rerun_command_with_records(failing_ids: tuple[str, ...], record_path: str) -> list[str]:
    return [*RECORD_RERUN_COMMAND, f"--junitxml={record_path}", *failing_ids]


def _error_phase(message: str) -> str:
    lowered = message.lower()
    if "teardown" in lowered:
        return "teardown"
    if "setup" in lowered:
        return "setup"
    return "collect"


def _case_records(case: ET.Element) -> list[TestFailureRecord]:
    classname = case.attrib.get("classname", "")
    name = case.attrib.get("name", "")
    system_out = case.findtext("system-out") or ""
    system_err = case.findtext("system-err") or ""
    found: list[TestFailureRecord] = []
    for child in case:
        if child.tag == "failure":
            found.append(
                TestFailureRecord(
                    classname,
                    name,
                    "failed",
                    "call",
                    child.attrib.get("message", ""),
                    child.text or "",
                    system_out,
                    system_err,
                )
            )
        elif child.tag == "error":
            message = child.attrib.get("message", "")
            found.append(
                TestFailureRecord(
                    classname,
                    name,
                    "error",
                    _error_phase(message),
                    message,
                    child.text or "",
                    system_out,
                    system_err,
                )
            )
        elif child.tag == "skipped":
            found.append(
                TestFailureRecord(
                    classname,
                    name,
                    "skipped",
                    "call",
                    child.attrib.get("message", ""),
                    child.text or "",
                    system_out,
                    system_err,
                )
            )
    if not found:
        found.append(TestFailureRecord(classname, name, "passed", "call", "", "", system_out, system_err))
    return found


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
        return RunRecords(tests=tests, failures=failures, errors=errors, skipped=skipped, records=records)
    except (OSError, ET.ParseError, ValueError):
        return None


def run_with_records(
    failing_ids: tuple[str, ...],
    env: Mapping[str, str],
    cwd: str,
    session: SessionRun,
    timeout: float,
) -> tuple[subprocess.CompletedProcess[str], RunRecords]:
    record_dir = tempfile.mkdtemp(prefix="holon-junit-")
    record_path = os.path.join(record_dir, "results.xml")
    try:
        result = session(rerun_command_with_records(failing_ids, record_path), cwd, timeout, env)
        return result, parse_junit_records(record_path) or UNREADABLE_RECORDS
    finally:
        shutil.rmtree(record_dir, ignore_errors=True)


def expected_record_key(node_id: str) -> tuple[str, str]:
    normalised = node_id.strip().replace("\\", "/")
    while normalised.startswith("./"):
        normalised = normalised[2:]
    path, open_bracket, params = normalised.partition("[")
    names = path.split("::")
    names[0] = re.sub(r"\.py$", "", names[0]).replace("/", ".")
    names[-1] += open_bracket + params
    return ".".join(names[:-1]), names[-1]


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


def _last_summary_section_lines(lines: list[str]) -> list[str] | None:
    # why: a failing test can print a summary banner of its own; pytest writes the real one after every test's output.
    start = next((idx for idx in reversed(range(len(lines))) if _SUMMARY_BANNER.match(lines[idx].strip())), None)
    if start is None:
        return None
    end = next(
        (idx for idx in range(start + 1, len(lines)) if lines[idx].strip().startswith("===")),
        len(lines),
    )
    return lines[start + 1 : end]


def extract_failing_ids(output: str) -> tuple[str, ...]:
    reported = _lines_outside_captured_sections(_ANSI.sub("", output).splitlines())
    summary = _last_summary_section_lines(reported)
    ids: dict[str, None] = {}
    for line in reported if summary is None else summary:
        match = _OUTCOME_LINE.match(line.strip())
        if not match:
            continue
        candidate = match.group("id").rstrip(":")
        if _is_valid_node_id(candidate):
            ids.setdefault(candidate, None)
    return tuple(ids)
