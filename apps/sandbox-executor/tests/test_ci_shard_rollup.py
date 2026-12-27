from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from scripts.ci_shard_rollup import ShardSummary, main, verify_rollup, write_summary


def _write_junit(path: Path, passed: int = 0, failures: int = 0, errors: int = 0, skipped: int = 0) -> None:
    cases: list[str] = []
    for idx in range(passed):
        cases.append(f'<testcase classname="tests.m" name="test_pass_{idx}" time="0.1"/>')
    for idx in range(failures):
        cases.append(f'<testcase classname="tests.m" name="test_fail_{idx}" time="0.1"><failure/></testcase>')
    for idx in range(errors):
        cases.append(f'<testcase classname="tests.m" name="test_err_{idx}" time="0.1"><error/></testcase>')
    for idx in range(skipped):
        cases.append(f'<testcase classname="tests.m" name="test_skip_{idx}" time="0.0"><skipped/></testcase>')
    path.write_text(f'<testsuites><testsuite name="pytest">{"".join(cases)}</testsuite></testsuites>', encoding="utf-8")


def _write_valid_three_shard_dir(root: Path, *, skipped: bool = False) -> None:
    for shard in (1, 2, 3):
        subdir = root / f"shard-summary-{shard}"
        if skipped:
            summary = ShardSummary(
                shard=shard,
                shards=3,
                skipped=True,
                collected_total=0,
                shard_files=(),
                tests_run=0,
                failures=0,
                errors=0,
                skipped_tests=0,
                collection_error=False,
            )
        else:
            summary = ShardSummary(
                shard=shard,
                shards=3,
                skipped=False,
                collected_total=6,
                shard_files=(f"apps/sandbox-executor/tests/test_s{shard}.py",),
                tests_run=2,
                failures=0,
                errors=0,
                skipped_tests=0,
                collection_error=False,
            )
        write_summary(summary, subdir / "summary.json")


def test_write_summary_normal_run(tmp_path: Path) -> None:
    collection = tmp_path / "collection.txt"
    collection.write_text(
        "apps/sandbox-executor/tests/test_a.py::test_1\n"
        "apps/sandbox-executor/tests/test_a.py::test_2\n"
        "apps/sandbox-executor/tests/test_b.py::test_3\n",
        encoding="utf-8",
    )
    files = tmp_path / "shard-files.txt"
    files.write_text("./apps/sandbox-executor/tests/test_a.py\n", encoding="utf-8")
    junit = tmp_path / "report.xml"
    _write_junit(junit, passed=1, skipped=1)
    output = tmp_path / "out" / "summary.json"

    stdout = io.StringIO()
    stderr = io.StringIO()
    code = main(
        [
            "write-summary",
            "--shard",
            "1",
            "--shards",
            "3",
            "--collection",
            str(collection),
            "--files",
            str(files),
            "--junit",
            str(junit),
            "--output",
            str(output),
        ],
        stdout=stdout,
        stderr=stderr,
    )
    assert code == 0, stderr.getvalue()
    loaded = ShardSummary.from_json(json.loads(output.read_text(encoding="utf-8")))
    assert loaded == ShardSummary(
        shard=1,
        shards=3,
        skipped=False,
        collected_total=3,
        shard_files=("apps/sandbox-executor/tests/test_a.py",),
        tests_run=2,
        failures=0,
        errors=0,
        skipped_tests=1,
        collection_error=False,
    )


def test_write_summary_bookkeeping_skipped(tmp_path: Path) -> None:
    output = tmp_path / "summary.json"
    code = main(["write-summary", "--shard", "2", "--shards", "3", "--skipped", "--output", str(output)])
    assert code == 0
    loaded = ShardSummary.from_json(json.loads(output.read_text(encoding="utf-8")))
    assert loaded.skipped is True
    assert loaded.shard_files == ()
    assert loaded.tests_run == 0
    assert loaded.collection_error is False


def test_write_summary_missing_junit_fails_closed(tmp_path: Path) -> None:
    collection = tmp_path / "collection.txt"
    collection.write_text("apps/sandbox-executor/tests/test_a.py::test_1\n", encoding="utf-8")
    files = tmp_path / "files.txt"
    files.write_text("apps/sandbox-executor/tests/test_a.py\n", encoding="utf-8")
    output = tmp_path / "summary.json"

    code = main(
        [
            "write-summary",
            "--shard",
            "1",
            "--shards",
            "3",
            "--collection",
            str(collection),
            "--files",
            str(files),
            "--junit",
            str(tmp_path / "missing.xml"),
            "--output",
            str(output),
        ]
    )
    assert code == 0
    loaded = ShardSummary.from_json(json.loads(output.read_text(encoding="utf-8")))
    assert loaded.tests_run == 0
    assert loaded.collection_error is True


def test_verify_passes_for_three_disjoint_complete_shards(tmp_path: Path) -> None:
    _write_valid_three_shard_dir(tmp_path)
    stdout = io.StringIO()
    stderr = io.StringIO()
    code = main(
        ["verify", "--shards-result", "success", "--expected-shards", "3", "--summary-dir", str(tmp_path)],
        stdout=stdout,
        stderr=stderr,
    )
    assert code == 0, stderr.getvalue()
    assert "3 shards, 3 files, 6 tests run" in stdout.getvalue()


def test_verify_passes_when_all_shards_bookkeeping_skipped(tmp_path: Path) -> None:
    _write_valid_three_shard_dir(tmp_path, skipped=True)
    message = verify_rollup("success", 3, tmp_path)
    assert "bookkeeping-skipped" in message


@pytest.mark.parametrize("shards_result", ["failure", "cancelled", "skipped", "timed_out", ""])
def test_verify_fails_when_shards_result_is_not_success(tmp_path: Path, shards_result: str) -> None:
    _write_valid_three_shard_dir(tmp_path)
    stderr = io.StringIO()
    code = main(
        ["verify", "--shards-result", shards_result, "--expected-shards", "3", "--summary-dir", str(tmp_path)],
        stdout=io.StringIO(),
        stderr=stderr,
    )
    assert code == 1
    assert "did not succeed" in stderr.getvalue()


def test_verify_fails_on_missing_shard_summary(tmp_path: Path) -> None:
    _write_valid_three_shard_dir(tmp_path)
    (tmp_path / "shard-summary-2" / "summary.json").unlink()
    with pytest.raises(ValueError, match="missing=\\[2\\]"):
        verify_rollup("success", 3, tmp_path)


def test_verify_fails_on_duplicate_shard_index(tmp_path: Path) -> None:
    _write_valid_three_shard_dir(tmp_path)
    duplicate = json.loads((tmp_path / "shard-summary-1" / "summary.json").read_text(encoding="utf-8"))
    (tmp_path / "shard-summary-extra").mkdir()
    (tmp_path / "shard-summary-extra" / "summary.json").write_text(json.dumps(duplicate), encoding="utf-8")
    with pytest.raises(ValueError, match="Duplicate summary for shard 1"):
        verify_rollup("success", 3, tmp_path)


def test_verify_fails_on_mixed_skipped_and_executed_shards(tmp_path: Path) -> None:
    _write_valid_three_shard_dir(tmp_path)
    write_summary(
        ShardSummary(2, 3, True, 0, (), 0, 0, 0, 0, False),
        tmp_path / "shard-summary-2" / "summary.json",
    )
    with pytest.raises(ValueError, match="Mixed skipped"):
        verify_rollup("success", 3, tmp_path)


def test_verify_fails_on_empty_shard_files(tmp_path: Path) -> None:
    _write_valid_three_shard_dir(tmp_path)
    write_summary(
        ShardSummary(2, 3, False, 6, (), 2, 0, 0, 0, False),
        tmp_path / "shard-summary-2" / "summary.json",
    )
    with pytest.raises(ValueError, match="empty file list"):
        verify_rollup("success", 3, tmp_path)


def test_verify_fails_on_collection_error(tmp_path: Path) -> None:
    _write_valid_three_shard_dir(tmp_path)
    write_summary(
        ShardSummary(3, 3, False, 6, ("apps/sandbox-executor/tests/test_s3.py",), 2, 0, 0, 0, True),
        tmp_path / "shard-summary-3" / "summary.json",
    )
    with pytest.raises(ValueError, match="collection or reporting error"):
        verify_rollup("success", 3, tmp_path)


def test_verify_fails_on_overlapping_files_between_shards(tmp_path: Path) -> None:
    _write_valid_three_shard_dir(tmp_path)
    write_summary(
        ShardSummary(2, 3, False, 6, ("apps/sandbox-executor/tests/test_s1.py",), 2, 0, 0, 0, False),
        tmp_path / "shard-summary-2" / "summary.json",
    )
    with pytest.raises(ValueError, match="overlaps files"):
        verify_rollup("success", 3, tmp_path)


def test_verify_fails_on_disagreeing_collected_total(tmp_path: Path) -> None:
    _write_valid_three_shard_dir(tmp_path)
    write_summary(
        ShardSummary(2, 3, False, 7, ("apps/sandbox-executor/tests/test_s2.py",), 2, 0, 0, 0, False),
        tmp_path / "shard-summary-2" / "summary.json",
    )
    with pytest.raises(ValueError, match="disagreed on collected_total"):
        verify_rollup("success", 3, tmp_path)


def test_verify_fails_on_short_test_count(tmp_path: Path) -> None:
    _write_valid_three_shard_dir(tmp_path)
    write_summary(
        ShardSummary(2, 3, False, 6, ("apps/sandbox-executor/tests/test_s2.py",), 1, 0, 0, 0, False),
        tmp_path / "shard-summary-2" / "summary.json",
    )
    with pytest.raises(ValueError, match="Total tests run \\(5\\) does not match collected_total \\(6\\)"):
        verify_rollup("success", 3, tmp_path)


@pytest.mark.parametrize(("failures", "errors"), [(1, 0), (0, 1)])
def test_verify_fails_on_nonzero_failures_or_errors(tmp_path: Path, failures: int, errors: int) -> None:
    _write_valid_three_shard_dir(tmp_path)
    write_summary(
        ShardSummary(1, 3, False, 6, ("apps/sandbox-executor/tests/test_s1.py",), 2, failures, errors, 0, False),
        tmp_path / "shard-summary-1" / "summary.json",
    )
    with pytest.raises(ValueError, match="failures="):
        verify_rollup("success", 3, tmp_path)
