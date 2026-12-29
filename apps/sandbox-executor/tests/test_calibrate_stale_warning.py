from __future__ import annotations

from functools import partial
from pathlib import Path

import pytest
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.calibrate_stale_warning import (
    NO_PULL_REQUEST,
    STALE_MARKER,
    SUPERSEDED_MARKER_PREFIX,
    StaleRange,
    WarningSeams,
    resolve_stale,
    stale_body,
    warn_stale,
)
from sandbox_executor.flow.github.approval_invalidation import CommentRecord

EVALUATED, HEAD, NEWER_HEAD, FRESH = "a" * 40, "b" * 40, "d" * 40, "c" * 40
REASON = "1 commit(s) after the evaluated commit changed the pull request's own change"
STALE = StaleRange(EVALUATED, HEAD, REASON)
OLD_WORDING = (
    "## ⚠️ Calibration report is stale\n\n"
    "The calibration report covers `aaaaaaa` but the pull request head is `bbbbbbb` (2 non-calibration commit(s) "
    f"landed after the evaluated commit). Rerun Stage 5 first; do not merge on the stale report.\n\n{STALE_MARKER}"
)


class Thread:
    def __init__(self, tmp_path: Path, *bodies: str) -> None:
        self.records = [CommentRecord(f"IC_{n}", body) for n, body in enumerate(bodies)]
        self.listings = 0
        self.posted: list[str] = []
        self.edited: list[str] = []
        self.context = FlowContext(
            target_worktree=str(tmp_path), execution_branch="I-1-x/P-2-y/E-3-z/_", agent="a", model="m"
        )
        seams = WarningSeams(comments=self._comments, poster=self._post, editor=self._edit)
        self.warn = partial(warn_stale, self.context, "7", seams=seams)
        self.resolve = partial(resolve_stale, self.context, "7", seams=seams)

    def _comments(self, pr_number: str) -> list[CommentRecord]:
        self.listings += 1
        return list(self.records)

    def _post(self, pr_number: str, body: str) -> bool:
        self.posted.append(body)
        self.records.append(CommentRecord(f"IC_{len(self.records)}", body))
        return True

    def _edit(self, comment_id: str, body: str) -> bool:
        index = next(i for i, record in enumerate(self.records) if record.id == comment_id)
        self.edited.append(comment_id)
        self.records[index] = CommentRecord(comment_id, body)
        return True

    def bodies(self) -> list[str]:
        return [record.body for record in self.records]


def test_the_stale_text_says_the_flow_reruns_stage5_and_gives_the_reader_no_instruction() -> None:
    body = stale_body(STALE)
    assert body.startswith("## ⚠️ Calibration report is stale\n\n")
    assert "The calibration report covers `aaaaaaa` but the pull request head is `bbbbbbb`" in body
    assert f"({REASON})" in body
    assert "The flow reruns Stage 5 for this head on its next run" in body
    assert "marks this warning superseded when the fresh report is pushed" in body
    assert "do not merge" not in body.lower() and "must rerun" not in body.lower()
    assert body.endswith(STALE_MARKER) and SUPERSEDED_MARKER_PREFIX not in body


def test_warn_stale_posts_once_and_a_newer_head_edits_the_same_comment_in_place(tmp_path: Path) -> None:
    thread = Thread(tmp_path, "an unrelated review comment")
    first = thread.warn(STALE)
    again = thread.warn(STALE)
    newer = thread.warn(StaleRange(EVALUATED, NEWER_HEAD, REASON))

    assert first == {"posted": True, "edited": 0, "reason": "posted"}
    assert again == {"posted": False, "edited": 0, "reason": "already current"}
    assert newer == {"posted": False, "edited": 1, "reason": "updated in place"}
    assert (len(thread.posted), thread.edited) == (1, ["IC_1"])
    assert thread.bodies() == ["an unrelated review comment", stale_body(StaleRange(EVALUATED, NEWER_HEAD, REASON))]


def test_resolve_stale_supersedes_the_open_warning_naming_the_fresh_sha_and_never_posts(tmp_path: Path) -> None:
    thread = Thread(tmp_path)
    assert thread.resolve(FRESH) == {
        "posted": False,
        "edited": 0,
        "reason": "no open stale warning",
    }
    thread.warn(STALE)

    resolved = thread.resolve(FRESH)
    repeated = thread.resolve(FRESH)

    assert resolved == {"posted": False, "edited": 1, "reason": "superseded"}
    assert repeated == {"posted": False, "edited": 0, "reason": "no open stale warning"}
    (warning,) = thread.bodies()
    assert warning.startswith("## Stale calibration warning superseded")
    assert "superseded by the fresh calibration report, which evaluated `ccccccc`" in warning
    assert STALE_MARKER in warning and f"{SUPERSEDED_MARKER_PREFIX}{FRESH} -->" in warning
    assert "Calibration report is stale" not in warning
    assert (len(thread.posted), thread.edited) == (1, ["IC_0"])


def test_warn_stale_after_a_superseded_warning_reopens_the_same_comment(tmp_path: Path) -> None:
    thread = Thread(tmp_path)
    thread.warn(STALE)
    thread.resolve(FRESH)

    reopened = thread.warn(StaleRange(FRESH, NEWER_HEAD, REASON))

    assert reopened == {"posted": False, "edited": 1, "reason": "updated in place"}
    assert thread.bodies() == [stale_body(StaleRange(FRESH, NEWER_HEAD, REASON))]
    assert (len(thread.posted), thread.edited) == (1, ["IC_0", "IC_0"])


def test_a_comment_with_the_old_wording_is_adopted_and_edited_not_duplicated(tmp_path: Path) -> None:
    thread = Thread(tmp_path, OLD_WORDING)

    signal = thread.warn(StaleRange(EVALUATED, NEWER_HEAD, REASON))

    assert signal == {"posted": False, "edited": 1, "reason": "updated in place"}
    (warning,) = thread.bodies()
    assert "The flow reruns Stage 5" in warning and "do not merge" not in warning
    assert (thread.posted, thread.edited) == ([], ["IC_0"])

    adopted = Thread(tmp_path, OLD_WORDING)
    assert adopted.resolve(FRESH)["edited"] == 1
    assert f"{SUPERSEDED_MARKER_PREFIX}{FRESH} -->" in adopted.bodies()[0] and adopted.posted == []


@pytest.mark.parametrize("flag", ["dry_run", "skip_push"])
def test_a_dry_run_and_a_skipped_push_post_and_edit_nothing(tmp_path: Path, flag: str) -> None:
    thread = Thread(tmp_path, stale_body(STALE))
    setattr(thread.context, flag, True)

    assert thread.warn(StaleRange(EVALUATED, NEWER_HEAD, REASON)) == NO_PULL_REQUEST
    assert thread.resolve(FRESH) == NO_PULL_REQUEST
    assert (thread.listings, thread.posted, thread.edited) == (0, [], [])
    assert thread.bodies() == [stale_body(STALE)]
