from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.check_ledger_rows_append_only import (
    check_append_only,
    compare_rows,
    duplicate_intent_rows,
    main,
    out_of_order_rows,
    rows,
)
from tests.process_helpers import checked_git

LEDGER = "holon-knowledge/ledger"
FRAGMENT = f"{LEDGER}/pending/plans/I-1795000001-alpha.jsonl"
INTENT_FRAGMENT = f"{LEDGER}/pending/intents/I-1795000009-dup.jsonl"
BASE_FILES = {
    f"{LEDGER}/executions.jsonl": '{"id": "E-1"}\n{"id": "E-2"}\n',
    f"{LEDGER}/intents.jsonl": '{"id": "I-1"}\n{"id": "I-2"}\n',
    f"{LEDGER}/plans.jsonl": '{"id": "P-1"}\n{"id": "P-2"}\n{"id": "P-3"}\n',
    FRAGMENT: '{"id": "P-4"}\n{"id": "P-5"}\n',
}


def _commit(repo: Path, files: dict[str, str | None]) -> str:
    for rel, text in files.items():
        if text is None:
            (repo / rel).unlink()
        else:
            (repo / rel).parent.mkdir(parents=True, exist_ok=True)
            (repo / rel).write_text(text, encoding="utf-8")
    checked_git(repo, "add", "-A")
    checked_git(repo, "commit", "-q", "--allow-empty", "-m", "change")
    return checked_git(repo, "rev-parse", "HEAD")


@pytest.fixture
def base(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    checked_git(tmp_path, "init", "-q", str(repo))
    return repo, _commit(repo, BASE_FILES)


def _problems(base: tuple[Path, str], files: dict[str, str | None]) -> list[str]:
    repo, base_sha = base
    return check_append_only(repo, base_sha, _commit(repo, files))[0]


PASSING_EDITS = {
    "appended rows": {
        f"{LEDGER}/plans.jsonl": BASE_FILES[f"{LEDGER}/plans.jsonl"] + '{"id": "P-9"}\n',
        FRAGMENT: BASE_FILES[FRAGMENT] + '{"id": "P-6"}\n',
    },
    "new fragments": {
        f"{LEDGER}/pending/intents/I-1795000002-beta.jsonl": '{"id": "I-3"}\n',
        f"{LEDGER}/pending/executions/_unscoped.jsonl": '{"id": "E-3"}\n',
    },
    "rows inserted between base rows": {
        f"{LEDGER}/plans.jsonl": '{"id": "P-0"}\n{"id": "P-1"}\n{"id": "P-1b"}\n{"id": "P-2"}\n{"id": "P-3"}\n',
    },
    "promotion": {
        f"{LEDGER}/plans.jsonl": BASE_FILES[f"{LEDGER}/plans.jsonl"] + BASE_FILES[FRAGMENT],
        FRAGMENT: None,
    },
}


@pytest.mark.parametrize("edit", sorted(PASSING_EDITS))
def test_additions_new_fragments_and_promotion_pass(base: tuple[Path, str], edit: str) -> None:
    assert _problems(base, PASSING_EDITS[edit]) == []


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        (
            {f"{LEDGER}/intents.jsonl": '{"id": "I-1"}\n{"id": "I-X"}\n'},
            [f"{LEDGER}/intents.jsonl:2: changed"],
        ),
        (
            {f"{LEDGER}/plans.jsonl": '{"id": "P-1"}\n{"id": "P-2"}\n'},
            [f"{LEDGER}/plans.jsonl:3: deleted"],
        ),
        (
            {f"{LEDGER}/plans.jsonl": '{"id": "P-1"}\n{"id": "P-3"}\n'},
            [f"{LEDGER}/plans.jsonl:2: deleted"],
        ),
        (
            {f"{LEDGER}/plans.jsonl": '{"id": "P-2"}\n{"id": "P-3"}\n'},
            [f"{LEDGER}/plans.jsonl:1: deleted"],
        ),
        (
            {f"{LEDGER}/executions.jsonl": '{"id": "E-2"}\n{"id": "E-1"}\n'},
            [f"{LEDGER}/executions.jsonl:2: moved"],
        ),
        ({f"{LEDGER}/intents.jsonl": None}, [f"{LEDGER}/intents.jsonl: deleted"]),
        ({FRAGMENT: None}, [f"{FRAGMENT}: fragment removed"]),
        (
            {FRAGMENT: None, f"{LEDGER}/plans.jsonl": BASE_FILES[f"{LEDGER}/plans.jsonl"] + '{"id": "P-4"}\n'},
            [f"{FRAGMENT}: fragment removed"],
        ),
        (
            {FRAGMENT: None, f"{LEDGER}/intents.jsonl": BASE_FILES[f"{LEDGER}/intents.jsonl"] + BASE_FILES[FRAGMENT]},
            [f"{FRAGMENT}: fragment removed"],
        ),
        (
            {
                FRAGMENT: None,
                f"{LEDGER}/plans.jsonl": BASE_FILES[f"{LEDGER}/plans.jsonl"] + '{"id":"P-4"}\n{"id":"P-5"}\n',
            },
            [f"{FRAGMENT}: fragment removed"],
        ),
        (
            {f"{LEDGER}/executions.jsonl": '{"id": "E-1"}\n{"id": "E-2"} \n{"id": "E-3"}\n'},
            [f"{LEDGER}/executions.jsonl:2: changed"],
        ),
    ],
    ids=[
        "edited",
        "deleted",
        "middle-deleted",
        "first-deleted",
        "swapped",
        "ledger-removed",
        "fragment-removed",
        "half-promoted",
        "promoted-into-another-ledger",
        "promoted-re-serialised",
        "trailing-space",
    ],
)
def test_a_base_row_edit_fails(base: tuple[Path, str], files: dict[str, str | None], expected: list[str]) -> None:
    assert _problems(base, files) == expected


def test_main_reports_a_violation_with_exit_1(base: tuple[Path, str], capsys: pytest.CaptureFixture[str]) -> None:
    repo, base_sha = base
    head = _commit(repo, {f"{LEDGER}/intents.jsonl": '{"id": "I-1"}\n'})

    assert main(["--repo", str(repo), "--base", base_sha, "--head", head]) == 1
    assert f"{LEDGER}/intents.jsonl:2: deleted" in capsys.readouterr().err


def test_main_passes_and_counts_the_files(base: tuple[Path, str], capsys: pytest.CaptureFixture[str]) -> None:
    repo, base_sha = base

    assert main(["--repo", str(repo), "--base", base_sha, "--head", "HEAD"]) == 0
    assert "ledger rows append-only: 4 files checked" in capsys.readouterr().out


def test_rows_added_on_the_base_after_the_branch_point_are_not_edits(base: tuple[Path, str]) -> None:
    repo, branch_point = base
    checked_git(repo, "checkout", "-q", "-b", "flow")
    head = _commit(repo, {f"{LEDGER}/pending/intents/I-1795000003-gamma.jsonl": '{"id": "I-5"}\n'})
    checked_git(repo, "checkout", "-q", branch_point)
    later_base = _commit(repo, {f"{LEDGER}/intents.jsonl": BASE_FILES[f"{LEDGER}/intents.jsonl"] + '{"id": "I-4"}\n'})

    assert check_append_only(repo, later_base, head) == ([], 4)


def test_an_unknown_base_fails_closed(base: tuple[Path, str], capsys: pytest.CaptureFixture[str]) -> None:
    repo, _ = base

    assert main(["--repo", str(repo), "--base", "0" * 40, "--head", "HEAD"]) == 2
    assert "cannot read the ledgers" in capsys.readouterr().err


def test_a_base_without_common_history_fails_closed(base: tuple[Path, str]) -> None:
    repo, base_sha = base
    checked_git(repo, "checkout", "-q", "--orphan", "unrelated")
    orphan = _commit(repo, {"README.md": "unrelated\n"})

    assert main(["--repo", str(repo), "--base", orphan, "--head", base_sha]) == 2


def test_an_unterminated_last_row_equals_its_terminated_form() -> None:
    assert rows(b'{"a": 1}\n{"b": 2}') == rows(b'{"a": 1}\n{"b": 2}\n') == [b'{"a": 1}', b'{"b": 2}']
    assert rows(b"") == []


def test_compare_rows_caps_the_report_of_a_mass_rewrite() -> None:
    problems = compare_rows("x.jsonl", [str(n).encode() for n in range(30)], [])

    assert problems[:2] == ["x.jsonl:1: deleted", "x.jsonl:2: deleted"]
    assert problems[-1] == "x.jsonl: ... and 10 more"
    assert len(problems) == 21


def test_a_row_appended_before_its_predecessor_fails_with_its_row_number(base: tuple[Path, str]) -> None:
    files = {
        f"{LEDGER}/plans.jsonl": BASE_FILES[f"{LEDGER}/plans.jsonl"]
        + '{"id": "P-8", "created_at": "2026-12-17T11:00:00Z"}\n{"id": "P-9", "created_at": "2026-12-17T10:00:00Z"}\n',
    }

    assert _problems(base, files) == [f"{LEDGER}/plans.jsonl:5: out of created_at order"]


def test_rows_in_increasing_instants_with_mixed_spellings_and_untimed_rows_pass(base: tuple[Path, str]) -> None:
    files = {
        f"{LEDGER}/plans.jsonl": BASE_FILES[f"{LEDGER}/plans.jsonl"]
        + '{"id": "P-8", "created_at": "2026-12-17T11:00:00Z"}\n'
        + '{"id": "P-9", "created_at": "2026-12-17T13:30:00+02:00"}\n'
        + '{"id": "P-10", "created_at": "2026-12-17T11:45:00.500Z"}\n'
        + '{"id": "P-11"}\n'
        + '{"id": "P-12", "created_at": "not-a-time"}\n',
    }

    assert _problems(base, files) == []


def test_out_of_order_rows_caps_the_report_of_a_reversed_ledger() -> None:
    head_rows = [f'{{"created_at": "2026-12-17T{23 - n // 60:02}:{59 - n % 60:02}:00Z"}}'.encode() for n in range(31)]

    problems = out_of_order_rows("x.jsonl", head_rows)

    assert problems[:2] == ["x.jsonl:2: out of created_at order", "x.jsonl:3: out of created_at order"]
    assert problems[-1] == "x.jsonl: ... and 10 more"
    assert len(problems) == 21


def _intent_row(created_at: str, **extra: object) -> str:
    return json.dumps({"id": "I-9", "goal": "ship", "created_at": created_at, **extra}) + "\n"


def test_canonical_intent_duplicate_differing_only_in_created_at_fails(base: tuple[Path, str]) -> None:
    repo, _ = base
    row_a = _intent_row("2026-12-17T10:00:00Z")
    row_b = _intent_row("2026-12-17T11:00:00Z")
    intents_path = f"{LEDGER}/intents.jsonl"
    base_content = BASE_FILES[intents_path] + row_a
    seeded = _commit(repo, {intents_path: base_content})
    head = _commit(repo, {intents_path: base_content + row_b})

    assert check_append_only(repo, seeded, head)[0] == [
        f"{intents_path}:4: duplicate intent row differing only in created_at"
    ]


def test_canonical_intent_duplicate_inserted_before_base_row_fails(base: tuple[Path, str]) -> None:
    repo, _ = base
    earlier_dup = _intent_row("2026-12-17T09:00:00Z")
    base_row = _intent_row("2026-12-17T10:00:00Z")
    intents_path = f"{LEDGER}/intents.jsonl"
    seeded = _commit(repo, {intents_path: BASE_FILES[intents_path] + base_row})
    head = _commit(repo, {intents_path: BASE_FILES[intents_path] + earlier_dup + base_row})

    assert check_append_only(repo, seeded, head)[0] == [
        f"{intents_path}:3: duplicate intent row differing only in created_at"
    ]


def test_new_intent_fragment_with_created_at_only_duplicate_fails_on_row_2(base: tuple[Path, str]) -> None:
    files = {INTENT_FRAGMENT: _intent_row("2026-12-17T10:00:00Z") + _intent_row("2026-12-17T11:00:00Z")}

    assert _problems(base, files) == [f"{INTENT_FRAGMENT}:2: duplicate intent row differing only in created_at"]


def test_intent_fragment_duplicating_canonical_row_only_in_created_at_fails(base: tuple[Path, str]) -> None:
    repo, _ = base
    intents_path = f"{LEDGER}/intents.jsonl"
    seeded = _commit(repo, {intents_path: BASE_FILES[intents_path] + _intent_row("2026-12-17T10:00:00Z")})
    head = _commit(repo, {INTENT_FRAGMENT: _intent_row("2026-12-17T11:00:00Z")})

    assert check_append_only(repo, seeded, head)[0] == [
        f"{INTENT_FRAGMENT}:1: duplicate intent row differing only in created_at"
    ]


@pytest.mark.parametrize(
    "amendment",
    [
        {"ledger_revision": 2},
        {"amended_at": "2026-12-17T11:00:00Z"},
        {"goal": "refined"},
        {"status": "approved"},
    ],
)
def test_genuinely_amended_intent_row_passes(base: tuple[Path, str], amendment: dict[str, object]) -> None:
    repo, _ = base
    intents_path = f"{LEDGER}/intents.jsonl"
    base_content = BASE_FILES[intents_path] + _intent_row("2026-12-17T10:00:00Z")
    seeded = _commit(repo, {intents_path: base_content})
    head = _commit(repo, {intents_path: base_content + _intent_row("2026-12-17T11:00:00Z", **amendment)})

    assert check_append_only(repo, seeded, head)[0] == []


def test_untouched_preexisting_duplicate_intent_fragment_passes(base: tuple[Path, str]) -> None:
    repo, _ = base
    seeded = _commit(repo, {INTENT_FRAGMENT: _intent_row("2026-12-17T10:00:00Z") + _intent_row("2026-12-17T11:00:00Z")})
    head = _commit(repo, {"README.md": "unrelated\n"})

    assert check_append_only(repo, seeded, head)[0] == []


def test_verbatim_intent_fragment_promotion_passes(base: tuple[Path, str]) -> None:
    repo, _ = base
    intents_path = f"{LEDGER}/intents.jsonl"
    row = _intent_row("2026-12-17T10:00:00Z")
    seeded = _commit(repo, {INTENT_FRAGMENT: row})
    head = _commit(repo, {INTENT_FRAGMENT: None, intents_path: BASE_FILES[intents_path] + row})

    assert check_append_only(repo, seeded, head)[0] == []


@pytest.mark.parametrize("ledger_file", ["plans.jsonl", "executions.jsonl"])
def test_plans_and_executions_created_at_only_duplicates_pass(base: tuple[Path, str], ledger_file: str) -> None:
    path = f"{LEDGER}/{ledger_file}"
    row_a = '{"id": "X-9", "created_at": "2026-12-17T10:00:00Z"}\n'
    row_b = '{"id": "X-9", "created_at": "2026-12-17T11:00:00Z"}\n'

    assert _problems(base, {path: BASE_FILES[path] + row_a + row_b}) == []


def test_duplicate_intent_rows_caps_output() -> None:
    base_row = _intent_row("2026-12-17T09:00:00Z").strip().encode()
    dups = [_intent_row(f"2026-12-17T10:{n // 60:02}:{n % 60:02}Z").strip().encode() for n in range(30)]

    problems = duplicate_intent_rows("x.jsonl", [base_row], [base_row, *dups])

    assert problems[:2] == [
        "x.jsonl:2: duplicate intent row differing only in created_at",
        "x.jsonl:3: duplicate intent row differing only in created_at",
    ]
    assert problems[-1] == "x.jsonl: ... and 10 more"
    assert len(problems) == 21


INTENTS = f"{LEDGER}/intents.jsonl"
FIRST_MOVED = _intent_row("2026-12-17T10:00:00Z")
SECOND_MOVED = _intent_row("2026-12-17T11:00:00Z")
DUPLICATE = "duplicate intent row differing only in created_at"
OTHER_INTENT_FRAGMENT = f"{LEDGER}/pending/intents/I-1795000010-moved.jsonl"


@pytest.fixture
def seeded_fragment(base: tuple[Path, str]) -> tuple[Path, str]:
    repo, _ = base
    return repo, _commit(repo, {INTENT_FRAGMENT: FIRST_MOVED + SECOND_MOVED})


def _seeded_problems(seeded_fragment: tuple[Path, str], files: dict[str, str | None]) -> list[str]:
    repo, seeded = seeded_fragment
    return check_append_only(repo, seeded, _commit(repo, files))[0]


@pytest.mark.parametrize(
    "files",
    [
        {INTENT_FRAGMENT: None, INTENTS: BASE_FILES[INTENTS] + FIRST_MOVED + SECOND_MOVED},
        {INTENTS: BASE_FILES[INTENTS] + FIRST_MOVED},
    ],
    ids=["both-rows-moved-fragment-removed", "one-row-copied-fragment-stays"],
)
def test_verbatim_move_of_a_base_intent_fragment_passes(
    seeded_fragment: tuple[Path, str], files: dict[str, str | None]
) -> None:
    assert _seeded_problems(seeded_fragment, files) == []


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        (
            {
                INTENT_FRAGMENT: None,
                INTENTS: BASE_FILES[INTENTS] + FIRST_MOVED + SECOND_MOVED + _intent_row("2026-12-17T12:00:00Z"),
            },
            [f"{INTENTS}:5: {DUPLICATE}"],
        ),
        (
            {
                INTENT_FRAGMENT: None,
                INTENTS: BASE_FILES[INTENTS] + _intent_row("2026-12-17T09:00:00Z") + FIRST_MOVED + SECOND_MOVED,
            },
            [f"{INTENTS}:3: {DUPLICATE}"],
        ),
        (
            {
                INTENT_FRAGMENT: None,
                INTENTS: BASE_FILES[INTENTS]
                + FIRST_MOVED
                + json.dumps(json.loads(SECOND_MOVED), separators=(",", ":"))
                + "\n",
            },
            [f"{INTENT_FRAGMENT}: fragment removed", f"{INTENTS}:4: {DUPLICATE}"],
        ),
        (
            {INTENTS: BASE_FILES[INTENTS] + FIRST_MOVED + SECOND_MOVED},
            [f"{INTENTS}:4: {DUPLICATE}"],
        ),
        ({INTENT_FRAGMENT: None}, [f"{INTENT_FRAGMENT}: fragment removed"]),
        (
            {INTENT_FRAGMENT: None, INTENTS: BASE_FILES[INTENTS] + FIRST_MOVED},
            [f"{INTENT_FRAGMENT}: fragment removed"],
        ),
        (
            {INTENT_FRAGMENT: None, INTENTS: BASE_FILES[INTENTS] + (FIRST_MOVED + SECOND_MOVED) * 2},
            [f"{INTENTS}:5: out of created_at order", f"{INTENTS}:5: {DUPLICATE}", f"{INTENTS}:6: {DUPLICATE}"],
        ),
        (
            {INTENT_FRAGMENT: None, OTHER_INTENT_FRAGMENT: FIRST_MOVED + SECOND_MOVED},
            [f"{INTENT_FRAGMENT}: fragment removed", f"{OTHER_INTENT_FRAGMENT}:2: {DUPLICATE}"],
        ),
    ],
    ids=[
        "new-duplicate-after-move",
        "new-duplicate-before-move",
        "re-serialised-move",
        "moved-while-fragment-stays",
        "fragment-removed-without-rows",
        "only-one-row-moved",
        "rows-moved-twice",
        "moved-into-another-intent-fragment",
    ],
)
def test_a_move_beyond_the_removed_base_intent_fragment_fails(
    seeded_fragment: tuple[Path, str], files: dict[str, str | None], expected: list[str]
) -> None:
    assert _seeded_problems(seeded_fragment, files) == expected
