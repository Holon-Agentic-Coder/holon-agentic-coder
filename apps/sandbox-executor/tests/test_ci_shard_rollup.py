from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.ci_shard_rollup import main, verify_shards


def write_junit_xml(
    path: Path,
    cases: list[tuple[str, str]],
    *,
    errors: int = 0,
    failures: int = 0,
    error_case: bool = False,
) -> None:
    body = "".join(f'<testcase classname="{cls}" name="{name}" time="0.1"/>' for cls, name in cases)
    if error_case:
        body += '<testcase classname="" name="collection"><error message="collection error">boom</error></testcase>'
    path.write_text(
        f'<testsuites><testsuite name="pytest" tests="{len(cases)}" errors="{errors}" failures="{failures}">'
        f"{body}</testsuite></testsuites>",
        encoding="utf-8",
    )


def write_summary(directory: Path, name: str, payload: dict[str, object]) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / name).write_text(json.dumps(payload), encoding="utf-8")


def valid_summary(shard: int, files: list[str], expected: int, ran: int, total: int) -> dict[str, object]:
    return {
        "expected_tests": expected,
        "files": files,
        "gate_skipped": False,
        "ran_tests": ran,
        "shard": shard,
        "shards": 3,
        "total_collection": total,
    }


def test_record_shard_and_verify_pass_when_all_shards_sum_to_collection(tmp_path: Path) -> None:
    collection = tmp_path / "collection.txt"
    collection.write_text(
        "a/test_one.py::test_1\n"
        "a/test_one.py::test_2\n"
        "b/test_two.py::test_3\n"
        "c/test_three.py::test_4\n"
        "\n4 tests collected in 0.50s\n",
        encoding="utf-8",
    )
    summaries = tmp_path / "summaries"
    shard_specs = [
        (1, ["a/test_one.py"], [("a.test_one", "test_1"), ("a.test_one", "test_2")]),
        (2, ["b/test_two.py"], [("b.test_two", "test_3")]),
        (3, ["c/test_three.py"], [("c.test_three", "test_4")]),
    ]
    for shard, files, cases in shard_specs:
        files_path = tmp_path / f"shard-{shard}.txt"
        files_path.write_text("\n".join(files) + "\n", encoding="utf-8")
        junit_path = tmp_path / f"junit-{shard}.xml"
        write_junit_xml(junit_path, cases)
        out_path = summaries / f"shard-{shard}.json"
        code = main(
            [
                "record-shard",
                "--shard",
                str(shard),
                "--shards",
                "3",
                "--collection",
                str(collection),
                "--shard-files",
                str(files_path),
                "--junit",
                str(junit_path),
                "--output",
                str(out_path),
            ]
        )
        assert code == 0

    assert main(["verify", "--shards", "3", "--result", "success", "--dir", str(summaries)]) == 0


@pytest.mark.parametrize("result", ["failure", "cancelled", "skipped", "timed_out", ""])
def test_verify_fails_for_every_non_success_result(tmp_path: Path, result: str) -> None:
    summaries = tmp_path / "summaries"
    for shard, name in ((1, "a/test_1.py"), (2, "b/test_2.py"), (3, "c/test_3.py")):
        write_summary(summaries, f"shard-{shard}.json", valid_summary(shard, [name], 1, 1, 3))

    passed, message = verify_shards(3, result, summaries)
    assert not passed
    assert result in message or "expected 'success'" in message


def test_verify_passes_only_when_all_shards_are_gate_skipped(tmp_path: Path) -> None:
    summaries = tmp_path / "summaries"
    for shard in (1, 2, 3):
        code = main(
            [
                "record-shard",
                "--shard",
                str(shard),
                "--shards",
                "3",
                "--gate-skipped",
                "--output",
                str(summaries / f"shard-{shard}.json"),
            ]
        )
        assert code == 0
    assert verify_shards(3, "success", summaries)[0] is True

    write_summary(summaries, "shard-3.json", valid_summary(3, ["c/test_3.py"], 1, 1, 3))
    passed, message = verify_shards(3, "success", summaries)
    assert not passed
    assert "Mixed gate-skipped" in message


def test_verify_fails_on_missing_or_duplicate_shard(tmp_path: Path) -> None:
    summaries = tmp_path / "summaries"
    write_summary(summaries, "shard-1.json", valid_summary(1, ["a/test_1.py"], 1, 1, 3))
    write_summary(summaries, "shard-2.json", valid_summary(2, ["b/test_2.py"], 1, 1, 3))
    passed, message = verify_shards(3, "success", summaries)
    assert not passed
    assert "Missing shard" in message

    write_summary(summaries, "shard-2-dup.json", valid_summary(2, ["c/test_3.py"], 1, 1, 3))
    passed, message = verify_shards(3, "success", summaries)
    assert not passed
    assert "Duplicate shard" in message


def test_verify_fails_on_short_count_empty_shard_duplicate_file_or_total_mismatch(tmp_path: Path) -> None:
    short_dir = tmp_path / "short"
    write_summary(short_dir, "s1.json", valid_summary(1, ["a/test_1.py"], 2, 2, 5))
    write_summary(short_dir, "s2.json", valid_summary(2, ["b/test_2.py"], 1, 1, 5))
    write_summary(short_dir, "s3.json", valid_summary(3, ["c/test_3.py"], 1, 1, 5))
    assert not verify_shards(3, "success", short_dir)[0]

    empty_dir = tmp_path / "empty"
    write_summary(empty_dir, "s1.json", valid_summary(1, [], 1, 1, 3))
    write_summary(empty_dir, "s2.json", valid_summary(2, ["b/test_2.py"], 1, 1, 3))
    write_summary(empty_dir, "s3.json", valid_summary(3, ["c/test_3.py"], 1, 1, 3))
    assert not verify_shards(3, "success", empty_dir)[0]

    dup_file_dir = tmp_path / "dup-file"
    write_summary(dup_file_dir, "s1.json", valid_summary(1, ["a/test_1.py"], 1, 1, 3))
    write_summary(dup_file_dir, "s2.json", valid_summary(2, ["a/test_1.py"], 1, 1, 3))
    write_summary(dup_file_dir, "s3.json", valid_summary(3, ["c/test_3.py"], 1, 1, 3))
    assert not verify_shards(3, "success", dup_file_dir)[0]

    mismatch_dir = tmp_path / "mismatch"
    write_summary(mismatch_dir, "s1.json", valid_summary(1, ["a/test_1.py"], 1, 1, 3))
    write_summary(mismatch_dir, "s2.json", valid_summary(2, ["b/test_2.py"], 1, 1, 4))
    write_summary(mismatch_dir, "s3.json", valid_summary(3, ["c/test_3.py"], 1, 1, 3))
    assert not verify_shards(3, "success", mismatch_dir)[0]


def test_record_shard_fails_on_empty_files_collection_error_or_short_junit(tmp_path: Path) -> None:
    collection = tmp_path / "collection.txt"
    collection.write_text("a/test_1.py::test_a\na/test_1.py::test_b\n", encoding="utf-8")
    empty_files = tmp_path / "empty.txt"
    empty_files.write_text("", encoding="utf-8")
    valid_files = tmp_path / "valid.txt"
    valid_files.write_text("a/test_1.py\n", encoding="utf-8")
    good_junit = tmp_path / "good.xml"
    write_junit_xml(good_junit, [("a.test_1", "test_a"), ("a.test_1", "test_b")])
    short_junit = tmp_path / "short.xml"
    write_junit_xml(short_junit, [("a.test_1", "test_a")])
    err_junit = tmp_path / "err.xml"
    write_junit_xml(err_junit, [("a.test_1", "test_a"), ("a.test_1", "test_b")], errors=1, error_case=True)

    base = ["record-shard", "--shard", "1", "--shards", "3", "--collection", str(collection)]
    assert (
        main(
            [
                *base,
                "--shard-files",
                str(empty_files),
                "--junit",
                str(good_junit),
                "--output",
                str(tmp_path / "o1.json"),
            ]
        )
        == 1
    )
    assert (
        main(
            [
                *base,
                "--shard-files",
                str(valid_files),
                "--junit",
                str(short_junit),
                "--output",
                str(tmp_path / "o2.json"),
            ]
        )
        == 1
    )
    assert (
        main(
            [*base, "--shard-files", str(valid_files), "--junit", str(err_junit), "--output", str(tmp_path / "o3.json")]
        )
        == 1
    )
