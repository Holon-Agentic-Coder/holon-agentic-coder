from __future__ import annotations

from sandbox_executor.orchestration.superseded_prs import (
    OpenPullRequest,
    SupersedeRecord,
    open_pr_files_excluding_superseded,
    superseded_records,
)

SUPERSEDED_MARKER = "<!-- holon-pr-superseded-by:#7 -->"
ON_HOLD_MARKER = "<!-- holon-pr-on-hold:halted -->"


def test_marker_in_a_comment_records_the_replacement() -> None:
    records = superseded_records(
        [
            OpenPullRequest(number=4, card_id="card-4", comments=("held", SUPERSEDED_MARKER)),
            OpenPullRequest(number=7, card_id="card-7"),
        ]
    )
    assert records == (SupersedeRecord(card_id="card-4", superseded=4, replacement=7),)


def test_supersedes_line_in_a_replacement_body_records_the_old_pull_request() -> None:
    records = superseded_records(
        [
            OpenPullRequest(number=4, card_id="card-4"),
            OpenPullRequest(number=7, card_id="card-7", body="Rework of #4\n\nSupersedes #4\n"),
        ]
    )
    assert records == (SupersedeRecord(card_id="card-4", superseded=4, replacement=7),)


def test_free_comment_text_records_nothing() -> None:
    records = superseded_records(
        [
            OpenPullRequest(number=4, card_id="card-4", comments=("this is superseded by #5",)),
            OpenPullRequest(number=5, card_id="card-5"),
        ]
    )
    assert records == ()


def test_a_mid_line_supersedes_sentence_records_nothing() -> None:
    records = superseded_records(
        [
            OpenPullRequest(number=4, card_id="card-4"),
            OpenPullRequest(
                number=7,
                card_id="card-7",
                body="we supersede #4 in spirit\nnote: Supersedes #4 only partially here\n",
            ),
        ]
    )
    assert records == ()


def test_a_record_whose_superseded_pull_request_is_not_open_is_dropped() -> None:
    records = superseded_records(
        [
            OpenPullRequest(number=7, card_id="card-7", body="Supersedes #99\n"),
        ]
    )
    assert records == ()


def test_a_pull_request_never_supersedes_itself() -> None:
    records = superseded_records(
        [
            OpenPullRequest(
                number=4,
                card_id="card-4",
                body="Supersedes #4\n",
                comments=("<!-- holon-pr-superseded-by:#4 -->",),
            ),
        ]
    )
    assert records == ()


def test_duplicate_signals_collapse_and_records_are_sorted() -> None:
    records = superseded_records(
        [
            OpenPullRequest(number=2, card_id="card-2", comments=("<!-- holon-pr-superseded-by:#3 -->",)),
            OpenPullRequest(number=3, card_id="card-3", body="Supersedes #2\n"),
            OpenPullRequest(number=5, card_id="card-5", comments=("<!-- holon-pr-superseded-by:#6 -->",)),
            OpenPullRequest(number=6, card_id="card-6", body="Supersedes #5\n"),
        ]
    )
    assert records == (
        SupersedeRecord(card_id="card-2", superseded=2, replacement=3),
        SupersedeRecord(card_id="card-5", superseded=5, replacement=6),
    )
    assert list(records) == sorted(records, key=lambda record: (record.superseded, record.replacement))


def test_a_parked_draft_with_an_on_hold_marker_is_not_superseded() -> None:
    parked = OpenPullRequest(number=8, card_id="card-8", comments=(ON_HOLD_MARKER,), is_draft=True)
    assert superseded_records([parked]) == ()


def test_open_pr_files_exclude_only_superseded_pull_requests() -> None:
    files = open_pr_files_excluding_superseded(
        [
            OpenPullRequest(
                number=4,
                card_id="card-4",
                comments=(SUPERSEDED_MARKER,),
                files=("old.txt",),
                is_draft=True,
            ),
            OpenPullRequest(number=7, card_id="card-7", files=("new.txt",)),
            OpenPullRequest(
                number=8,
                card_id="card-8",
                comments=(ON_HOLD_MARKER,),
                files=("parked.txt",),
                is_draft=True,
            ),
        ]
    )
    assert files == frozenset({"new.txt", "parked.txt"})


def test_each_record_carries_its_card_id() -> None:
    records = superseded_records(
        [
            OpenPullRequest(number=4, card_id="card-4"),
            OpenPullRequest(number=7, card_id="card-7", body="Supersedes #4\n"),
        ]
    )
    assert records[0].card_id == "card-4"
    assert records[0].to_dict() == {"card_id": "card-4", "superseded": 4, "replacement": 7}
