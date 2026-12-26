from __future__ import annotations

from sandbox_executor.entrypoint.failure_comparison import (
    failures_match_base,
    has_setup_or_collection_error,
    normalise_failure_text,
    parsed_failure_entries,
    suite_failures_explained,
)
from sandbox_executor.entrypoint.test_failure_classify import Diagnosis, FailureClass, RerunResult


def _pytest_output(failures: list[tuple[str, str, list[str]]], footer: str | None = None) -> str:
    sections: list[str] = ["=== FAILURES ==="]
    summary: list[str] = ["=== short test summary info ==="]
    for node_id, short_reason, body_lines in failures:
        qualname = ".".join(node_id.split("::")[1:])
        sections.append(f"___ {qualname} ___")
        sections.extend(body_lines)
        summary.append(f"FAILED {node_id} - {short_reason}")
    tail = footer if footer is not None else f"=== {len(failures)} failed in 0.12s ==="
    return "\n".join([*sections, *summary, tail])


def _diagnosis(
    same_out: str, base_out: str, ids: tuple[str, ...], same_cwd: str = "", base_root: str = ""
) -> Diagnosis:
    same = RerunResult(passed=False, failing_ids=ids, exit_code=1, output=same_out, cwd=same_cwd)
    base = RerunResult(passed=False, failing_ids=ids, exit_code=1, output=base_out, root=base_root)
    return Diagnosis(FailureClass.PRE_EXISTING, same_env=same, base=base)


def test_digits_only_message_difference_blocks() -> None:
    node_id = "tests/test_a.py::test_count"
    same = _pytest_output(
        [
            (
                node_id,
                "AssertionError: expected 1, got 2",
                ["tests/test_a.py:10: in test_count", "E   AssertionError: expected 1, got 2"],
            )
        ]
    )
    base = _pytest_output(
        [
            (
                node_id,
                "AssertionError: expected 1, got 3",
                ["tests/test_a.py:10: in test_count", "E   AssertionError: expected 1, got 3"],
            )
        ]
    )

    assert not failures_match_base((node_id,), _diagnosis(same, base, (node_id,)))


def test_constant_first_line_with_extra_violation_on_later_line_blocks() -> None:
    node_id = "tests/test_scan.py::test_hygiene"
    base = _pytest_output(
        [
            (
                node_id,
                "AssertionError: hygiene violations found",
                [
                    "tests/test_scan.py:15: in test_hygiene",
                    "E   AssertionError: hygiene violations found",
                    "E     - docs/existing.md: broken link",
                ],
            )
        ]
    )
    same = _pytest_output(
        [
            (
                node_id,
                "AssertionError: hygiene violations found",
                [
                    "tests/test_scan.py:15: in test_hygiene",
                    "E   AssertionError: hygiene violations found",
                    "E     - docs/existing.md: broken link",
                    "E     - docs/new.md: broken link",
                ],
            )
        ]
    )

    assert not failures_match_base((node_id,), _diagnosis(same, base, (node_id,)))


def test_over_fifty_base_failures_plus_new_last_sorting_failure_blocks() -> None:
    base_items = [
        (
            f"tests/test_many.py::test_{i:03d}",
            "AssertionError: old",
            [f"tests/test_many.py:{i + 1}: in test_{i:03d}", "E   AssertionError: old"],
        )
        for i in range(55)
    ]
    new_item = (
        "tests/test_many.py::test_999_new",
        "AssertionError: new regression",
        ["tests/test_many.py:999: in test_999_new", "E   AssertionError: new regression"],
    )
    first_output = _pytest_output([*base_items, new_item])
    capped_ids = tuple(item[0] for item in base_items[:50])
    rerun_output = _pytest_output(base_items[:50])

    assert len(parsed_failure_entries(first_output)) == 56
    assert not failures_match_base(
        capped_ids, _diagnosis(rerun_output, rerun_output, capped_ids), first_output=first_output
    )


def test_deep_traceback_and_long_test_id_with_changed_exception_type_blocks() -> None:
    long_id = "tests/test_deep.py::test_" + ("very_long_identifier_" * 8) + "end"
    frames = [f"src/pkg/layer_{i}.py:{10 + i}: in frame_{i}" for i in range(25)]
    base = _pytest_output([(long_id, "ValueError: boom", [*frames, "E   ValueError: boom"])])
    same = _pytest_output([(long_id, "RuntimeError: boom", [*frames, "E   RuntimeError: boom"])])

    assert not failures_match_base((long_id,), _diagnosis(same, base, (long_id,)))


def test_unexplained_session_level_failure_and_cut_report_block() -> None:
    node_id = "tests/test_a.py::test_alpha"
    normal = _pytest_output(
        [(node_id, "AssertionError: old", ["tests/test_a.py:5: in test_alpha", "E   AssertionError: old"])]
    )
    unexplained_session = _pytest_output(
        [(node_id, "AssertionError: old", ["tests/test_a.py:5: in test_alpha", "E   AssertionError: old"])],
        footer="=== 1 failed, 1 error in 0.25s ===",
    )
    cut_report = (
        "___ test_alpha ___\nE   AssertionError: old\nFAILED tests/test_a.py::test_alpha - AssertionError: old\n"
    )

    assert not suite_failures_explained(unexplained_session)
    assert not suite_failures_explained(cut_report)
    assert not suite_failures_explained("")
    assert not failures_match_base((node_id,), _diagnosis(normal, normal, (node_id,)), first_output=unexplained_session)
    assert not failures_match_base((node_id,), _diagnosis(cut_report, cut_report, (node_id,)))


def test_setup_and_collection_errors_on_base_block() -> None:
    node_id = "tests/test_a.py::test_alpha"
    same = _pytest_output(
        [(node_id, "AssertionError: real bug", ["tests/test_a.py:5: in test_alpha", "E   AssertionError: real bug"])]
    )
    base_setup = (
        "=== ERRORS ===\n"
        "___ ERROR at setup of test_alpha ___\n"
        "E   subprocess.CalledProcessError: git rev-parse failed\n"
        "=== short test summary info ===\n"
        f"ERROR {node_id} - subprocess.CalledProcessError: git rev-parse failed\n"
        "=== 1 error in 0.10s ==="
    )
    base_collect = (
        "=== ERRORS ===\n"
        "___ ERROR collecting tests/test_a.py ___\n"
        "E   ImportError: missing\n"
        "ERROR collecting tests/test_a.py\n"
        "=== 1 error in 0.05s ==="
    )

    assert has_setup_or_collection_error(base_setup)
    assert has_setup_or_collection_error(base_collect)
    assert not failures_match_base((node_id,), _diagnosis(same, base_setup, (node_id,)))
    assert not failures_match_base((node_id,), _diagnosis(same, base_collect, (node_id,)))


def test_parallel_only_regression_blocks_when_serial_matches_base() -> None:
    pre_id = "tests/test_a.py::test_pre"
    parallel_only_id = "tests/test_b.py::test_race"
    serial = _pytest_output(
        [(pre_id, "AssertionError: pre", ["tests/test_a.py:5: in test_pre", "E   AssertionError: pre"])]
    )
    first_extra = _pytest_output(
        [
            (pre_id, "AssertionError: pre", ["tests/test_a.py:5: in test_pre", "E   AssertionError: pre"]),
            (parallel_only_id, "AssertionError: race", ["tests/test_b.py:9: in test_race", "E   AssertionError: race"]),
        ]
    )
    first_diff_msg = _pytest_output(
        [
            (
                pre_id,
                "AssertionError: parallel race",
                ["tests/test_a.py:5: in test_pre", "E   AssertionError: parallel race"],
            )
        ]
    )

    assert not failures_match_base((pre_id,), _diagnosis(serial, serial, (pre_id,)), first_output=first_extra)
    assert not failures_match_base((pre_id,), _diagnosis(serial, serial, (pre_id,)), first_output=first_diff_msg)


def test_tree_dependent_paths_addresses_traceback_lines_and_shortened_locations_match() -> None:
    node_id = "tests/test_a.py::test_tree"
    same = _pytest_output(
        [
            (
                node_id,
                "AssertionError: missing /work/repo/apps/sandbox-executor/src/mod.py at 0x1111",
                [
                    "tests/test_a.py:12: in test_tree",
                    "E   AssertionError: missing /work/repo/apps/sandbox-executor/src/mod.py at 0x1111",
                    "E   temp file /tmp/pytest-1/run.json",
                ],
            )
        ]
    )
    base = _pytest_output(
        [
            (
                node_id,
                "AssertionError: missing .../sandbox-executor/src/mod.py at 0xabcd",
                [
                    "tests/test_a.py:29: in test_tree",
                    "E   AssertionError: missing .../sandbox-executor/src/mod.py at 0xabcd",
                    "E   temp file /tmp/pytest-9/run.json",
                ],
            )
        ]
    )

    assert failures_match_base(
        (node_id,),
        _diagnosis(same, base, (node_id,), same_cwd="/work/repo", base_root="/tmp/holon-test-base-xyz"),
    )


def test_differing_footer_durations_after_short_summary_banner_still_match() -> None:
    node_id = "tests/test_a.py::test_alpha"
    same = _pytest_output(
        [(node_id, "AssertionError: boom", ["tests/test_a.py:5: in test_alpha", "E   AssertionError: boom"])],
        footer="1 failed in 0.09s",
    )
    base = _pytest_output(
        [(node_id, "AssertionError: boom", ["tests/test_a.py:5: in test_alpha", "E   AssertionError: boom"])],
        footer="1 failed in 0.14s",
    )

    assert failures_match_base((node_id,), _diagnosis(same, base, (node_id,)))


def test_renamed_or_differently_parametrised_test_blocks() -> None:
    same_id = "tests/test_a.py::test_case[2]"
    base_id = "tests/test_a.py::test_case[1]"
    same = _pytest_output(
        [(same_id, "AssertionError: bad", ["tests/test_a.py:5: in test_case", "E   AssertionError: bad"])]
    )
    base = _pytest_output(
        [(base_id, "AssertionError: bad", ["tests/test_a.py:5: in test_case", "E   AssertionError: bad"])]
    )

    assert not failures_match_base((same_id,), _diagnosis(same, base, (same_id,)))


def test_normalise_and_parse_helpers_handle_xdist_and_ansi() -> None:
    raw = "\x1b[31m[gw0] FAILED tests/test_a.py::test_one - AssertionError: boom\x1b[0m\n"
    assert parsed_failure_entries(raw) == [("FAILED", "tests/test_a.py::test_one")]
    assert "0x" in normalise_failure_text("obj at 0xdeadbeef in /work/a.py", roots=("/work",))


def test_dual_shortened_and_middle_shortened_paths_match() -> None:
    node_id = "tests/test_a.py::test_short"
    dual_same = _pytest_output(
        [
            (
                node_id,
                "AssertionError: missing .../src/mod.py",
                ["tests/test_a.py:10: in test_short", "E   AssertionError: missing .../src/mod.py"],
            )
        ]
    )
    dual_base = _pytest_output(
        [
            (
                node_id,
                "AssertionError: missing .../sandbox-executor/src/mod.py",
                ["tests/test_a.py:10: in test_short", "E   AssertionError: missing .../sandbox-executor/src/mod.py"],
            )
        ]
    )
    mid_same = _pytest_output(
        [
            (
                node_id,
                "AssertionError: missing /work/repo/apps/.../src/mod.py",
                ["tests/test_a.py:10: in test_short", "E   AssertionError: missing /work/repo/apps/.../src/mod.py"],
            )
        ]
    )
    mid_base = _pytest_output(
        [
            (
                node_id,
                "AssertionError: missing /tmp/holon-test-base-xyz/apps/sandbox-executor/src/mod.py",
                [
                    "tests/test_a.py:10: in test_short",
                    "E   AssertionError: missing /tmp/holon-test-base-xyz/apps/sandbox-executor/src/mod.py",
                ],
            )
        ]
    )

    assert failures_match_base((node_id,), _diagnosis(dual_same, dual_base, (node_id,)))
    assert failures_match_base(
        (node_id,),
        _diagnosis(mid_same, mid_base, (node_id,), same_cwd="/work/repo", base_root="/tmp/holon-test-base-xyz"),
    )


def test_duplicate_test_function_names_across_modules_disambiguate_sections() -> None:
    first_id = "tests/test_a.py::test_shared"
    second_id = "tests/test_b.py::test_shared"
    ids = (first_id, second_id)
    base = _pytest_output(
        [
            (
                first_id,
                "AssertionError: same",
                ["tests/test_a.py:10: in test_shared", "E   AssertionError: same"],
            ),
            (
                second_id,
                "AssertionError: same",
                ["tests/test_b.py:20: in test_shared", "E   AssertionError: same", "E   detail: old"],
            ),
        ]
    )
    same_changed = _pytest_output(
        [
            (
                first_id,
                "AssertionError: same",
                ["tests/test_a.py:10: in test_shared", "E   AssertionError: same"],
            ),
            (
                second_id,
                "AssertionError: same",
                ["tests/test_b.py:20: in test_shared", "E   AssertionError: same", "E   detail: new"],
            ),
        ]
    )

    assert failures_match_base(ids, _diagnosis(base, base, ids))
    assert not failures_match_base(ids, _diagnosis(same_changed, base, ids))
