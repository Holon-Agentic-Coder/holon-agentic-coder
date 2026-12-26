from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.ci_shard_rollup import main, verify_rollup


def _write_junit(path: Path, count: int, *, failures: int = 0, errors: int = 0) -> None:
    cases = []
    for index in range(count):
        body = ""
        if index < failures:
            body = '<failure message="boom" />'
        elif index < failures + errors:
            body = '<error message="err" />'
        cases.append(f'<testcase classname="tests.test_s" name="test_{index}" time="0.1">{body}</testcase>')
    xml = f'<testsuite tests="{count}" failures="{failures}" errors="{errors}" skipped="0">{"".join(cases)}</testsuite>'
    path.write_text(xml, encoding="utf-8")


def _write_summary(
    path: Path,
    shard: int,
    shards: int,
    full: tuple[int, int],
    part: tuple[int, int],
) -> None:
    path.write_text(
        json.dumps(
            {
                "shard": shard,
                "shards": shards,
                "full_collection_files": full[0],
                "full_collection_tests": full[1],
                "shard_files": part[0],
                "shard_collected_tests": part[1],
            }
        ),
        encoding="utf-8",
    )


def _record_three_passing_shards(tmp_path: Path) -> Path:
    manifests_dir = tmp_path / "manifests"
    counts = [(1, 2, 10), (2, 2, 15), (3, 1, 5)]
    for shard, files_count, tests_count in counts:
        summary = tmp_path / f"summary-{shard}.json"
        junit = tmp_path / f"junit-{shard}.xml"
        _write_summary(summary, shard, 3, (5, 30), (files_count, tests_count))
        _write_junit(junit, tests_count)
        out = manifests_dir / f"shard-artifact-{shard}" / f"shard-{shard}.json"
        assert (
            main(
                [
                    "record-shard",
                    "--shard",
                    str(shard),
                    "--shards",
                    "3",
                    "--summary",
                    str(summary),
                    "--junit",
                    str(junit),
                    "--output",
                    str(out),
                ]
            )
            == 0
        )
    return manifests_dir


def test_verify_passes_when_all_three_shards_succeeded_and_sum_to_full_collection(tmp_path: Path) -> None:
    manifests_dir = _record_three_passing_shards(tmp_path)

    passed, message = verify_rollup("success", 3, manifests_dir)

    assert passed is True
    assert "30 tests" in message
    assert main(["verify", "--needs-result", "success", "--shards", "3", "--manifests-dir", str(manifests_dir)]) == 0


@pytest.mark.parametrize("needs_result", ["failure", "cancelled", "skipped", "timed_out", ""])
def test_verify_fails_for_every_non_success_matrix_result(tmp_path: Path, needs_result: str) -> None:
    manifests_dir = _record_three_passing_shards(tmp_path)

    passed, message = verify_rollup(needs_result, 3, manifests_dir)

    assert passed is False
    assert "did not succeed" in message
    assert main(["verify", "--needs-result", needs_result, "--shards", "3", "--manifests-dir", str(manifests_dir)]) == 1


def test_verify_fails_when_one_shard_manifest_is_missing(tmp_path: Path) -> None:
    manifests_dir = _record_three_passing_shards(tmp_path)
    (manifests_dir / "shard-artifact-2" / "shard-2.json").unlink()

    passed, message = verify_rollup("success", 3, manifests_dir)

    assert passed is False
    assert "missing manifests" in message


def test_verify_fails_when_a_shard_reports_short_executed_count(tmp_path: Path) -> None:
    manifests_dir = _record_three_passing_shards(tmp_path)
    manifest_path = manifests_dir / "shard-artifact-1" / "shard-1.json"
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    data["executed_tests"] = 9
    manifest_path.write_text(json.dumps(data), encoding="utf-8")

    passed, message = verify_rollup("success", 3, manifests_dir)

    assert passed is False
    assert "executed 9 < collected 10" in message


def test_verify_fails_when_total_tests_do_not_sum_to_full_collection(tmp_path: Path) -> None:
    manifests_dir = _record_three_passing_shards(tmp_path)
    manifest_path = manifests_dir / "shard-artifact-3" / "shard-3.json"
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    data["shard_collected_tests"] = 4
    data["executed_tests"] = 4
    manifest_path.write_text(json.dumps(data), encoding="utf-8")

    passed, message = verify_rollup("success", 3, manifests_dir)

    assert passed is False
    assert "full collection tests" in message


def test_verify_passes_when_all_shards_were_skipped_by_bookkeeping(tmp_path: Path) -> None:
    manifests_dir = tmp_path / "manifests"
    for shard in (1, 2, 3):
        out = manifests_dir / f"shard-artifact-{shard}" / f"shard-{shard}.json"
        assert (
            main(
                [
                    "record-shard",
                    "--shard",
                    str(shard),
                    "--shards",
                    "3",
                    "--skipped",
                    "true",
                    "--output",
                    str(out),
                ]
            )
            == 0
        )

    passed, message = verify_rollup("success", 3, manifests_dir)

    assert passed is True
    assert "skipped by the bookkeeping gate" in message


def test_verify_fails_on_partial_bookkeeping_skip(tmp_path: Path) -> None:
    manifests_dir = _record_three_passing_shards(tmp_path)
    out = manifests_dir / "shard-artifact-3" / "shard-3.json"
    assert main(["record-shard", "--shard", "3", "--shards", "3", "--skipped", "true", "--output", str(out)]) == 0

    passed, message = verify_rollup("success", 3, manifests_dir)

    assert passed is False
    assert "partial bookkeeping skip" in message


def test_record_shard_fails_on_empty_shard_missing_junit_or_short_count(tmp_path: Path) -> None:
    out = tmp_path / "shard-1.json"

    empty_summary = tmp_path / "empty.json"
    _write_summary(empty_summary, 1, 3, (5, 30), (0, 0))
    junit = tmp_path / "junit.xml"
    _write_junit(junit, 10)
    assert (
        main(
            [
                "record-shard",
                "--shard",
                "1",
                "--shards",
                "3",
                "--summary",
                str(empty_summary),
                "--junit",
                str(junit),
                "--output",
                str(out),
            ]
        )
        == 1
    )

    valid_summary = tmp_path / "valid.json"
    _write_summary(valid_summary, 1, 3, (5, 30), (2, 10))
    assert (
        main(
            [
                "record-shard",
                "--shard",
                "1",
                "--shards",
                "3",
                "--summary",
                str(valid_summary),
                "--junit",
                str(tmp_path / "missing.xml"),
                "--output",
                str(out),
            ]
        )
        == 1
    )

    short_junit = tmp_path / "short.xml"
    _write_junit(short_junit, 9)
    assert (
        main(
            [
                "record-shard",
                "--shard",
                "1",
                "--shards",
                "3",
                "--summary",
                str(valid_summary),
                "--junit",
                str(short_junit),
                "--output",
                str(out),
            ]
        )
        == 1
    )
