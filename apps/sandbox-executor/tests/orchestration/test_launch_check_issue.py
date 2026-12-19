from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

import pytest
from sandbox_executor.cli.commands import launch_check
from sandbox_executor.cli.main import build_parser
from sandbox_executor.orchestration import StaticLaunchReport, issue_coverage
from sandbox_executor.orchestration.issue_coverage import NO_FULL_SUITE

ISSUE_MARKDOWN = "## Acceptance\n- [ ] Run the suite\n- [x] Docs updated\n"
PASSING_FULL_SUITE = {"base_sha": "abc1234", "exit_code": 0, "failed": 0, "passed": 12}
READY_REPORT = StaticLaunchReport(intent_path="intent.json", ok=True, errors=(), warnings=(), overlapping_files=())
BLOCKED_REPORT = StaticLaunchReport(
    intent_path="intent.json", ok=False, errors=("slug exceeds 32 characters: 33",), warnings=(), overlapping_files=()
)
LLM_MODULE_PREFIXES = (
    "sandbox_executor.agent_runner",
    "sandbox_executor.runners",
    "sandbox_executor.flow",
    "sandbox_executor.local_llm",
)


class _IssueFetchStub:
    def __init__(self) -> None:
        self.refs: list[str] = []

    def __call__(self, ref: str) -> str:
        self.refs.append(ref)
        return ISSUE_MARKDOWN


@pytest.fixture
def static_report(monkeypatch: pytest.MonkeyPatch) -> list[StaticLaunchReport]:
    reports = [READY_REPORT]
    monkeypatch.setattr(launch_check, "run_static_launch_check", lambda *_args, **_kwargs: reports[0])
    return reports


@pytest.fixture
def issue_fetch(monkeypatch: pytest.MonkeyPatch) -> _IssueFetchStub:
    stub = _IssueFetchStub()
    monkeypatch.setattr(issue_coverage, "fetch_issue_markdown", stub)
    return stub


def _run_cli(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, object]]:
    parser = build_parser()
    args = parser.parse_args(["launch-check", "intent.json", "--json", *argv])
    rc = args._run(args)
    return rc, json.loads(capsys.readouterr().out)


def _write_record(tmp_path: Path, record: Mapping[str, object]) -> str:
    path = tmp_path / "coverage.json"
    path.write_text(json.dumps(record), encoding="utf-8")
    return str(path)


@pytest.mark.usefixtures("static_report")
def test_issue_and_complete_record_exit_zero(
    tmp_path: Path, issue_fetch: _IssueFetchStub, capsys: pytest.CaptureFixture[str]
) -> None:
    record = {"Run the suite": "test_suite", "Docs updated": ["test_docs"], "full_suite": PASSING_FULL_SUITE}
    rc, payload = _run_cli(["--issue", "owner/repo#12", "--coverage", _write_record(tmp_path, record)], capsys)
    assert rc == 0
    assert payload["ok"] is True
    assert payload["errors"] == []
    assert issue_fetch.refs == ["owner/repo#12"]


@pytest.mark.usefixtures("static_report", "issue_fetch")
def test_uncovered_item_exits_one_and_is_named_in_the_json_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    record = {"Run the suite": "test_suite", "full_suite": PASSING_FULL_SUITE}
    rc, payload = _run_cli(["--issue", "#12", "--coverage", _write_record(tmp_path, record)], capsys)
    assert rc == 1
    assert payload["ok"] is False
    errors = payload["errors"]
    assert isinstance(errors, list)
    assert [error for error in errors if "Docs updated" in error] == errors
    assert len(errors) == 1


@pytest.mark.usefixtures("static_report", "issue_fetch")
def test_record_without_full_suite_exits_one(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    record = {"Run the suite": "test_suite", "Docs updated": "test_docs"}
    rc, payload = _run_cli(["--issue", "#12", "--coverage", _write_record(tmp_path, record)], capsys)
    assert rc == 1
    assert payload["errors"] == [NO_FULL_SUITE]


@pytest.mark.usefixtures("static_report")
def test_issue_without_coverage_option_exits_one_with_one_error(
    issue_fetch: _IssueFetchStub, capsys: pytest.CaptureFixture[str]
) -> None:
    rc, payload = _run_cli(["--issue", "#12"], capsys)
    assert rc == 1
    assert payload["errors"] == ["launch-check --issue needs --coverage <record>"]
    assert issue_fetch.refs == []


@pytest.mark.usefixtures("static_report")
def test_unreadable_record_exits_one(
    tmp_path: Path, issue_fetch: _IssueFetchStub, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / "absent.json"
    rc, payload = _run_cli(["--issue", "#12", "--coverage", str(missing)], capsys)
    assert rc == 1
    errors = payload["errors"]
    assert isinstance(errors, list)
    assert len(errors) == 1
    assert str(missing) in errors[0]
    assert issue_fetch.refs == []


def test_run_without_issue_is_unchanged(
    static_report: list[StaticLaunchReport], issue_fetch: _IssueFetchStub, capsys: pytest.CaptureFixture[str]
) -> None:
    for report, expected_rc in ((READY_REPORT, 0), (BLOCKED_REPORT, 1)):
        static_report[0] = report
        rc, payload = _run_cli([], capsys)
        assert rc == expected_rc
        assert list(payload) == ["intent_path", "ok", "errors", "warnings", "overlapping_files"]
        assert payload == report.to_dict()
    assert issue_fetch.refs == []


def test_no_llm_module_is_imported() -> None:
    source_root = Path(issue_coverage.__file__).parents[2]
    # why: the inherited PYTHONPATH may point at another sandbox_executor copy, so the probe pins this source tree.
    probe = (
        f"import sys; sys.path.insert(0, {str(source_root)!r}); "
        "import sandbox_executor.orchestration.issue_coverage; "
        f"print('\\n'.join(sorted(name for name in sys.modules if name.startswith({LLM_MODULE_PREFIXES!r}))))"
    )
    completed = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=True)
    assert completed.stdout.strip() == ""
