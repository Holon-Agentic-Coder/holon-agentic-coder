from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

import pytest
from sandbox_executor.cli.commands import launch_check
from sandbox_executor.cli.main import build_parser
from sandbox_executor.orchestration import StaticLaunchReport, issue_coverage
from sandbox_executor.orchestration.issue_coverage import (
    FULL_SUITE_DECLARED_DEFERRED,
    FULL_SUITE_DEFERRED,
    NO_FULL_SUITE,
)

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
FULL_SUITE_OPTION_CASES = [pytest.param([], id="required"), pytest.param(["--full-suite", "deferred"], id="deferred")]
FULL_SUITE_HELP_RULE = (
    "deferred excuses a record with no full_suite run and leaves the run to Stage 3",
    "A record that declares full_suite as deferred is accepted with either value",
    "a recorded failing run is always refused",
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
    rc, out = _run_cli_human(["--json", *argv], capsys)
    return rc, json.loads(out)


def _run_cli_human(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, str]:
    args = build_parser().parse_args(["launch-check", "intent.json", *argv])
    rc = args._run(args)
    return rc, capsys.readouterr().out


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
    record = {"Docs updated": "test_docs", "full_suite": PASSING_FULL_SUITE}
    rc, payload = _run_cli(["--issue", "#12", "--coverage", _write_record(tmp_path, record)], capsys)
    assert rc == 1
    assert payload["ok"] is False
    errors = payload["errors"]
    assert isinstance(errors, list)
    assert len(errors) == 1
    assert "Run the suite" in errors[0]


@pytest.mark.usefixtures("static_report", "issue_fetch")
def test_ticked_item_missing_from_the_record_exits_zero(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    record = {"Run the suite": "test_suite", "full_suite": PASSING_FULL_SUITE}
    rc, payload = _run_cli(["--issue", "#12", "--coverage", _write_record(tmp_path, record)], capsys)
    assert rc == 0
    assert payload["ok"] is True
    assert payload["errors"] == []


@pytest.mark.usefixtures("static_report", "issue_fetch")
def test_deferred_full_suite_exits_zero_and_reports_the_deferral_warning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    argv = ["--issue", "#12", "--coverage", _write_record(tmp_path, {"Run the suite": "test_suite"})]
    rc, payload = _run_cli([*argv, "--full-suite", "deferred"], capsys)
    assert rc == 0
    assert payload["ok"] is True
    assert payload["errors"] == []
    assert payload["warnings"] == [FULL_SUITE_DEFERRED]
    rc, out = _run_cli_human([*argv, "--full-suite", "deferred"], capsys)
    assert rc == 0
    assert out.splitlines()[0] == "launch-check intent.json: ok"
    assert "  warning: full suite deferred to Stage 3" in out.splitlines()


@pytest.mark.usefixtures("static_report", "issue_fetch")
def test_deferred_full_suite_still_refuses_an_uncovered_unticked_item(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    record_path = _write_record(tmp_path, {"Docs updated": "test_docs"})
    rc, payload = _run_cli(["--issue", "#12", "--coverage", record_path, "--full-suite", "deferred"], capsys)
    assert rc == 1
    errors = payload["errors"]
    assert isinstance(errors, list)
    assert len(errors) == 1
    assert "Run the suite" in errors[0]
    assert FULL_SUITE_DEFERRED in payload["warnings"]


@pytest.mark.usefixtures("static_report", "issue_fetch")
@pytest.mark.parametrize("full_suite_option", FULL_SUITE_OPTION_CASES)
def test_a_record_declaring_the_deferral_exits_zero_with_or_without_the_option(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], full_suite_option: list[str]
) -> None:
    record = {"Run the suite": "test_suite", "full_suite": FULL_SUITE_DECLARED_DEFERRED}
    argv = ["--issue", "#12", "--coverage", _write_record(tmp_path, record), *full_suite_option]
    rc, payload = _run_cli(argv, capsys)
    assert rc == 0
    assert payload["ok"] is True
    assert payload["errors"] == []
    assert payload["warnings"] == ([FULL_SUITE_DEFERRED] if full_suite_option else [])


@pytest.mark.usefixtures("static_report", "issue_fetch")
@pytest.mark.parametrize("full_suite_option", FULL_SUITE_OPTION_CASES)
def test_a_recorded_failing_run_exits_one_with_or_without_the_option(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], full_suite_option: list[str]
) -> None:
    record = {"Run the suite": "test_suite", "full_suite": {**PASSING_FULL_SUITE, "exit_code": 1}}
    argv = ["--issue", "#12", "--coverage", _write_record(tmp_path, record), *full_suite_option]
    rc, payload = _run_cli(argv, capsys)
    assert rc == 1
    assert payload["ok"] is False
    assert payload["errors"] == ["full_suite.exit_code must be 0, got 1"]


@pytest.mark.usefixtures("static_report", "issue_fetch")
@pytest.mark.parametrize("full_suite_option", FULL_SUITE_OPTION_CASES)
def test_a_near_miss_of_the_declared_deferral_exits_one_with_or_without_the_option(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], full_suite_option: list[str]
) -> None:
    record = {"Run the suite": "test_suite", "full_suite": FULL_SUITE_DECLARED_DEFERRED.upper()}
    argv = ["--issue", "#12", "--coverage", _write_record(tmp_path, record), *full_suite_option]
    rc, payload = _run_cli(argv, capsys)
    assert rc == 1
    assert payload["errors"] == ["full_suite is not an object"]


def test_the_help_of_the_full_suite_option_states_the_rule(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        build_parser().parse_args(["launch-check", "--help"])
    assert exit_info.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    for part in FULL_SUITE_HELP_RULE:
        assert part in help_text


def test_full_suite_option_defaults_to_required_and_rejects_other_values() -> None:
    parser = build_parser()
    assert parser.parse_args(["launch-check", "intent.json"]).full_suite == "required"
    with pytest.raises(SystemExit) as exit_info:
        parser.parse_args(["launch-check", "intent.json", "--full-suite", "skip"])
    assert exit_info.value.code == 2


@pytest.mark.usefixtures("static_report", "issue_fetch")
def test_namespace_without_the_option_keeps_the_required_behaviour(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    record_path = _write_record(tmp_path, {"Run the suite": "test_suite", "Docs updated": "test_docs"})
    namespace = argparse.Namespace(
        intent_file="intent.json", target_worktree=None, json=True, issue="#12", coverage=record_path
    )
    rc = launch_check.run(namespace)
    payload = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert payload["errors"] == [NO_FULL_SUITE]
    assert payload["warnings"] == []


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
