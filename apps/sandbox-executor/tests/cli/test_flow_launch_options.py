from __future__ import annotations

import pytest
from sandbox_executor.cli import build_parser


def test_overlap_wait_is_the_default() -> None:
    args = build_parser().parse_args(["flow", "intent.json"])
    assert args.no_wait_on_overlap is False
    assert args.overlap_poll_seconds == 60


def test_no_wait_flag_is_parsed() -> None:
    args = build_parser().parse_args(["flow", "intent.json", "--no-wait-on-overlap", "--overlap-poll-seconds", "5"])
    assert args.no_wait_on_overlap is True
    assert args.overlap_poll_seconds == 5


@pytest.mark.parametrize("seconds", ["0", "-3", "x"])
def test_poll_seconds_must_be_a_positive_integer(seconds: str) -> None:
    with pytest.raises(SystemExit) as exited:
        build_parser().parse_args(["flow", "intent.json", f"--overlap-poll-seconds={seconds}"])
    assert exited.value.code == 2


def test_supersedes_still_collects_each_pull_request_number() -> None:
    args = build_parser().parse_args(["flow", "intent.json", "--supersedes", "7", "--supersedes", "9"])
    assert args.supersedes == [7, 9]
    for number in ("0", "x"):
        with pytest.raises(SystemExit) as exited:
            build_parser().parse_args(["flow", "intent.json", "--supersedes", number])
        assert exited.value.code == 2


def test_allow_overlap_flag_is_still_parsed() -> None:
    assert build_parser().parse_args(["flow", "intent.json", "--allow-overlap"]).allow_overlap is True
    assert build_parser().parse_args(["flow", "intent.json"]).allow_overlap is False
