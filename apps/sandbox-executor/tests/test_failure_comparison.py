from __future__ import annotations

import subprocess
import sys
from dataclasses import dataclass, replace
from pathlib import Path

import pytest
from sandbox_executor.entrypoint.failure_comparison import (
    failure_records_match,
    has_runner_setup_or_collection_error,
    initial_session_clearable,
    replace_checkout_root,
)
from sandbox_executor.entrypoint.failure_records import (
    FULL_TEXT_RECORD,
    UNREADABLE_RECORDS,
    RunRecords,
    TestFailureRecord,
    extract_failing_ids,
    parse_junit_records,
    run_with_records,
)
from sandbox_executor.entrypoint.uv_lock import frozen_env


@dataclass(frozen=True)
class _FakeRerun:
    passed: bool
    exit_code: int = 1
    ran: bool = True
    output: str = ""
    cwd: str = ""
    records: RunRecords | None = None


def _record(node_id: str, **overrides: str) -> TestFailureRecord:
    return TestFailureRecord(
        node_id,
        overrides.get("outcome", "failed"),
        overrides.get("phase", "call"),
        overrides.get("message", "AssertionError: boom"),
        overrides.get("text", "assert False"),
        overrides.get("system_out", ""),
        overrides.get("system_err", ""),
    )


def _run_records(*records: TestFailureRecord, errors: int = 0, skipped: int = 0) -> RunRecords:
    failures = sum(1 for rec in records if rec.outcome == "failed")
    return RunRecords(
        tests=len(records),
        failures=failures,
        errors=errors,
        skipped=skipped,
        records=records,
    )


def _case_start(name: str) -> str:
    recorded_id = f'<property name="holon_node_id" value="tests/test_a.py::{name}"/>'
    return f'<testcase classname="tests.test_a" name="{name}"><properties>{recorded_id}</properties>'


def test_parse_junit_records_handles_xunit2_and_malformed_files(tmp_path: Path) -> None:
    xml_file = tmp_path / "results.xml"
    xml_file.write_text(
        '<?xml version="1.0" encoding="utf-8"?>'
        '<testsuites name="pytest tests">'
        '<testsuite name="pytest" errors="1" failures="1" skipped="1" tests="4">'
        f"{_case_start('test_pass')}</testcase>"
        f"{_case_start('test_fail')}"
        '<failure message="AssertionError: bad">full traceback\nline 2</failure>'
        "<system-out>out line</system-out><system-err>err line</system-err></testcase>"
        f"{_case_start('test_setup_err')}"
        '<error message="failed on setup with &quot;RuntimeError&quot;">setup tb</error></testcase>'
        f"{_case_start('test_skip')}"
        '<skipped message="skipped reason">skip text</skipped></testcase>'
        "</testsuite>"
        "</testsuites>",
        encoding="utf-8",
    )

    parsed = parse_junit_records(str(xml_file))
    assert parsed is not None
    assert (parsed.tests, parsed.failures, parsed.errors, parsed.skipped) == (4, 1, 1, 1)
    assert [(rec.node_id.split("::")[1], rec.outcome, rec.phase) for rec in parsed.records] == [
        ("test_pass", "passed", "call"),
        ("test_fail", "failed", "call"),
        ("test_setup_err", "error", "setup"),
        ("test_skip", "skipped", "call"),
    ]
    assert parsed.failing_ids == ("tests/test_a.py::test_fail", "tests/test_a.py::test_setup_err")
    assert parsed.records[1].text == "full traceback\nline 2"
    assert parsed.records[1].system_out == "out line"
    assert parsed.records[1].system_err == "err line"

    assert parse_junit_records(str(tmp_path / "missing.xml")) is None
    empty = tmp_path / "empty.xml"
    empty.write_text("", encoding="utf-8")
    assert parse_junit_records(str(empty)) is None
    malformed = tmp_path / "malformed.xml"
    malformed.write_text("<testsuite><unclosed>", encoding="utf-8")
    assert parse_junit_records(str(malformed)) is None


@pytest.mark.parametrize("no_entry", ["", "1"])
def test_a_real_runner_record_names_every_failure_by_the_id_that_was_asked_for(tmp_path: Path, no_entry: str) -> None:
    test_file = tmp_path / "tests" / "sub" / "test_keys.py"
    test_file.parent.mkdir(parents=True)
    test_file.write_text(
        "import pytest\n\n"
        "class TestGroup:\n"
        "    @pytest.mark.parametrize('arg', ['a/b.py', 'with space'])\n"
        "    def test_param(self, arg: str) -> None:\n"
        "        assert False, f'bad {arg}'\n",
        encoding="utf-8",
    )
    node_ids = (
        "tests/sub/test_keys.py::TestGroup::test_param[a/b.py]",
        "tests/sub/test_keys.py::TestGroup::test_param[with space]",
    )

    env = {**frozen_env(cwd=str(tmp_path)), "UV_PROJECT_ENVIRONMENT": sys.prefix}
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = no_entry
    result, records = run_with_records(
        node_ids,
        lambda argv, env: subprocess.run(argv, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30.0),
        env,
        FULL_TEXT_RECORD,
    )
    assert (result.returncode, records.tests, records.failing_ids) == (1, 2, node_ids)


def test_library_frames_match_only_when_both_runs_used_the_same_environment(tmp_path: Path) -> None:
    (tmp_path / "test_x.py").write_text(
        "from packaging.utils import parse_wheel_filename\ndef test_x(): parse_wheel_filename('bad')\n",
        encoding="utf-8",
    )

    def measured_in(environment: str) -> _FakeRerun:
        link = tmp_path / environment
        if not link.exists():
            link.symlink_to(sys.prefix)
        _, records = run_with_records(
            ("test_x.py::test_x",),
            lambda argv, env: subprocess.run(
                [str(link / "bin" / "python"), "-m", *argv[argv.index("pytest") :]],
                cwd=tmp_path,
                env=env,
                capture_output=True,
                text=True,
                timeout=60.0,
            ),
            frozen_env(cwd=str(tmp_path)),
            FULL_TEXT_RECORD,
        )
        return _FakeRerun(passed=False, cwd=str(tmp_path), records=records)

    one = measured_in("one")

    assert "<environment " in one.records.records[0].text
    assert failure_records_match(("test_x.py::test_x",), one, measured_in("one"))
    assert not failure_records_match(("test_x.py::test_x",), one, measured_in("other"))


def test_extract_failing_ids_ignores_error_log_lines_and_keeps_over_fifty() -> None:
    output = (
        "=== FAILURES ===\n"
        "___ test_logged ___\n"
        "--- Captured log call ---\n"
        "ERROR    root:test_logged.py:12 something bad happened\n"
        "ERROR    app.worker:handler.py:88 another log line\n"
        "=== short test summary info ===\n"
        "FAILED tests/test_logged.py::test_logged - AssertionError: boom\n"
        "=== 1 failed in 0.10s ===\n"
    )
    assert extract_failing_ids(output) == ("tests/test_logged.py::test_logged",)

    no_banner = (
        "--- Captured log call ---\n"
        "ERROR    root:test_logged.py:12 something bad happened\n"
        "=== FAILURES ===\n"
        "FAILED tests/test_logged.py::test_logged - AssertionError: boom\n"
    )
    assert extract_failing_ids(no_banner) == ("tests/test_logged.py::test_logged",)

    many = "\n".join(
        [
            "=== short test summary info ===",
            *(f"FAILED tests/test_many.py::test_{i:03d} - AssertionError" for i in range(56)),
            "=== 56 failed in 0.50s ===",
        ]
    )
    assert len(extract_failing_ids(many)) == 56


def test_extract_failing_ids_reads_the_runner_summary_and_not_a_banner_printed_by_a_failing_test() -> None:
    printed_banner = (
        "=== FAILURES ===\n"
        "___ test_new ___\n"
        "E   assert False\n"
        "--- Captured stdout call ---\n"
        "=== short test summary info ===\n"
        "FAILED tests/test_base.py::test_old - assert False\n"
        "=== 1 failed in 0.01s ===\n"
        "=== short test summary info ===\n"
        "FAILED tests/test_new.py::test_new - assert False\n"
        "=== 1 failed in 0.10s ===\n"
    )
    assert extract_failing_ids(printed_banner) == ("tests/test_new.py::test_new",)
    assert not initial_session_clearable(1, printed_banner, ("tests/test_base.py::test_old",))


@pytest.mark.parametrize(
    ("exit_code", "output", "ids", "expected"),
    [
        (
            1,
            "=== short test summary info ===\nFAILED tests/test_a.py::test_one - AssertionError\n"
            "=== 1 failed in 0.1s ===",
            ("tests/test_a.py::test_one",),
            True,
        ),
        (
            2,
            "=== short test summary info ===\nFAILED tests/test_a.py::test_one - AssertionError\n"
            "=== 1 failed in 0.1s ===",
            ("tests/test_a.py::test_one",),
            False,
        ),
        (
            1,
            "!!! Exit: stop !!!\n=== short test summary info ===\nFAILED tests/test_a.py::test_one\n"
            "=== 1 failed in 0.1s ===",
            ("tests/test_a.py::test_one",),
            False,
        ),
        (
            1,
            "_pytest.outcomes.Exit: stopped\nFAILED tests/test_a.py::test_one\n=== 1 failed in 0.1s ===",
            ("tests/test_a.py::test_one",),
            False,
        ),
        (
            1,
            "INTERNALERROR> crash\nFAILED tests/test_a.py::test_one\n=== 1 failed in 0.1s ===",
            ("tests/test_a.py::test_one",),
            False,
        ),
        (
            1,
            "=== short test summary info ===\nFAILED tests/test_a.py::test_one\n=== 1 failed, 1 error in 0.1s ===",
            ("tests/test_a.py::test_one",),
            False,
        ),
        (
            1,
            "=== short test summary info ===\nFAILED tests/test_a.py::test_one\n",
            ("tests/test_a.py::test_one",),
            False,
        ),
        (5, "=== no tests ran in 0.01s ===", (), False),
    ],
)
def test_initial_session_clearable(exit_code: int, output: str, ids: tuple[str, ...], expected: bool) -> None:
    assert initial_session_clearable(exit_code, output, ids) is expected


def test_replace_checkout_root_only_replaces_exact_checkout_prefix() -> None:
    text = "in /work/repo/a.py and /tmp/other/b.py at 0x1234"
    assert replace_checkout_root(text, "/work/repo") == "in <checkout>/a.py and /tmp/other/b.py at 0x1234"
    assert replace_checkout_root(text, "/") == text
    assert replace_checkout_root(text, "") == text


def test_failure_records_match_replaces_only_checkout_root_and_blocks_all_other_differences() -> None:
    node_id = "tests/test_a.py::test_alpha"
    same_rec = _record(
        node_id,
        message="AssertionError: missing /work/repo/docs/a.md",
        text="File /work/repo/tests/test_a.py\nAssertionError: missing /work/repo/docs/a.md",
        system_out="checked /work/repo/docs/a.md\n",
    )
    base_rec = _record(
        node_id,
        message="AssertionError: missing /tmp/holon-test-base-123/docs/a.md",
        text=(
            "File /tmp/holon-test-base-123/tests/test_a.py\nAssertionError: missing /tmp/holon-test-base-123/docs/a.md"
        ),
        system_out="checked /tmp/holon-test-base-123/docs/a.md\n",
    )
    same = _FakeRerun(passed=False, cwd="/work/repo", records=_run_records(same_rec))
    base = _FakeRerun(passed=False, cwd="/tmp/holon-test-base-123", records=_run_records(base_rec))
    assert failure_records_match((node_id,), same, base)

    differences = [
        _record(node_id, message="AssertionError: 0x1111"),
        _record(node_id, message="AssertionError: /tmp/run1/f.txt"),
        _record(node_id, message="AssertionError: count 1"),
        _record(node_id, text="items = " + str(list(range(200)))),
        _record(node_id, message="ValueError: boom"),
        _record(node_id, system_out="=====\ndiff line A\n"),
    ]
    counterparts = [
        _record(node_id, message="AssertionError: 0x2222"),
        _record(node_id, message="AssertionError: /tmp/run2/f.txt"),
        _record(node_id, message="AssertionError: count 2"),
        _record(node_id, text="items = " + str([*range(199), 999])),
        _record(node_id, message="RuntimeError: boom"),
        _record(node_id, system_out="=====\ndiff line B\n"),
    ]
    for left, right in zip(differences, counterparts, strict=True):
        assert not failure_records_match(
            (node_id,),
            _FakeRerun(passed=False, cwd="/work/repo", records=_run_records(left)),
            _FakeRerun(passed=False, cwd="/tmp/holon-test-base-123", records=_run_records(right)),
        )


_TEMP = "/var/T/pytest-of-ci/pytest-"


@pytest.mark.parametrize(
    ("changed", "base", "same"),
    [
        ("m = <a.MonkeyPatch object at 0x10a1>", "m = <a.MonkeyPatch object at 0x2bf0>", True),
        ("<bound method A.f of <a.A object at 0x10a1>>", "<bound method A.f of <a.A object at 0x2bf0>>", True),
        (f"PosixPath('{_TEMP}7/test_x0/a')", f"PosixPath('{_TEMP}12/test_x0/a')", True),
        (f"{_TEMP}7/popen-gw0/test_x0/a", f"{_TEMP}12/popen-gw1/test_x0/a", True),
        ("<function f.<locals>.g at 0x10a1>", "<function f.<locals>.g at 0x2bf0>", True),
        ("<function f.<locals>.<lambda> at 0x10a1>", "<function f.<locals>.<lambda> at 0x2bf0>", True),
        ("<a.A object at 0x10a1>", "<a.B object at 0x10a1>", False),
        ("assert 0x10a1 == 0", "assert 0x2bf0 == 0", False),
        ("/tmp/a/x", "/tmp/b/x", False),
        (f"{_TEMP}7/test_x0/a", f"{_TEMP}7/test_x1/a", False),
        (f"{_TEMP}7/test_x0/a", f"{_TEMP}7/test_x0/b", False),
        ("<a.A object at 0x10a1>\nassert 1 == 2", "<a.A object at 0x2bf0>\nassert 1 == 3", False),
        ("<a.A object at 0x10a1>\nValueError", "<a.A object at 0x2bf0>\nTypeError", False),
    ],
)
def test_only_addresses_and_temp_numbers_are_treated_as_equal(changed: str, base: str, same: bool) -> None:
    node_id = "tests/test_a.py::test_a"
    runs = [_FakeRerun(passed=False, records=_run_records(_record(node_id, text=text))) for text in (changed, base)]

    assert failure_records_match((node_id,), *runs) is same


def test_failure_records_match_blocks_errors_missing_records_non_one_exit_and_renamed_tests() -> None:
    node_id = "tests/test_a.py::test_alpha"
    ok_rec = _record(node_id)
    ok_run = _FakeRerun(passed=False, exit_code=1, cwd="/work/repo", records=_run_records(ok_rec))

    assert not failure_records_match((node_id,), ok_run, _FakeRerun(passed=False, exit_code=1, records=None))
    assert not failure_records_match(
        (node_id,), ok_run, _FakeRerun(passed=False, exit_code=2, records=_run_records(ok_rec))
    )
    assert not failure_records_match(
        (node_id,),
        ok_run,
        _FakeRerun(
            passed=False, exit_code=1, records=_run_records(_record(node_id, outcome="error", phase="setup"), errors=1)
        ),
    )
    assert not failure_records_match(
        (node_id,),
        ok_run,
        _FakeRerun(passed=False, exit_code=1, records=_run_records(_record("tests/test_a.py::test_beta"))),
    )


def test_a_record_run_that_wrote_no_readable_record_carries_the_unreadable_marker_and_blocks() -> None:
    node_id = "tests/test_a.py::test_alpha"
    session = subprocess.CompletedProcess([], 1, stdout="1 failed in 0.1s", stderr="")
    _result, records = run_with_records((node_id,), lambda _argv, _env: session, {}, FULL_TEXT_RECORD)
    unreadable = _FakeRerun(passed=False, records=records)
    readable = _FakeRerun(passed=False, records=_run_records(_record(node_id)))

    assert records is UNREADABLE_RECORDS and not records.readable
    assert has_runner_setup_or_collection_error(records, "")
    assert not failure_records_match((node_id,), readable, unreadable)
    assert not failure_records_match((node_id,), unreadable, unreadable)


def test_has_runner_setup_or_collection_error() -> None:
    node_id = "tests/test_a.py::test_alpha"
    setup_err = _run_records(_record(node_id, outcome="error", phase="setup"), errors=1)
    normal_fail = _run_records(_record(node_id))

    assert has_runner_setup_or_collection_error(setup_err, "")
    assert not has_runner_setup_or_collection_error(normal_fail, "")
    assert has_runner_setup_or_collection_error(None, "ERROR collecting tests/test_a.py\n")
    assert not has_runner_setup_or_collection_error(None, "FAILED tests/test_a.py::test_alpha\n")


def test_a_first_session_whose_record_or_banners_do_not_explain_the_footer_is_not_clearable() -> None:
    node_id = "tests/test_a.py::test_one"
    summary = f"=== short test summary info ===\nFAILED {node_id} - bad\n"
    footer = "=== 1 failed in 0.1s ==="
    recorded = _run_records(_record(node_id))
    other = _run_records(_record("tests/test_a.py::test_two"))
    two_failures = _run_records(_record(node_id), _record("tests/test_a.py::test_two"))

    assert initial_session_clearable(1, summary + footer, (node_id,), recorded)
    assert initial_session_clearable(1, summary + summary + footer, (node_id,), recorded)
    assert initial_session_clearable(1, f"INTERNALERROR> fake\n{summary}{footer}", (node_id,), recorded)
    assert initial_session_clearable(1, f"{summary}{footer}\nInstalled 21 packages in 1.05s", (node_id,), recorded)
    assert not initial_session_clearable(1, summary + footer, (node_id,), other)
    assert not initial_session_clearable(1, summary + footer, (node_id,), two_failures)
    assert not initial_session_clearable(1, summary + footer, (node_id,), replace(recorded, ended_early=True))
    assert not initial_session_clearable(1, summary + summary + footer, (node_id,))
