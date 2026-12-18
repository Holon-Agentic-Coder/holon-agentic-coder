from __future__ import annotations

from pathlib import Path

import pytest
from sandbox_executor.flow import run_review_loop

from tests.review_fakes import FakeEnsemble
from tests.test_review_dispatch import EXEC_TARGET
from tests.test_review_loop import _ensemble_ctx, _LoopStubs

SELF_APPROVAL_REJECTION = (1, "", "HTTP 422: Can not approve your own pull request (addPullRequestReview)")
OLDER_HEAD = "stage3-head"


class RecordingFingerprint:
    def __init__(self) -> None:
        self.heads: list[str] = []

    def __call__(self, _repo_dir: str, head: str, _base_branch: str | None) -> str:
        self.heads.append(head)
        return self.of(head)

    @staticmethod
    def of(head: str) -> str:
        return f"v1:{head}"


def test_a_fallback_comment_approval_records_the_fingerprint_of_the_approved_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fingerprint = RecordingFingerprint()
    monkeypatch.setattr("sandbox_executor.flow.review.loop_finalize.approval_fingerprint_of", fingerprint)
    stubs = _LoopStubs()
    stubs.github.review_results = [SELF_APPROVAL_REJECTION]

    with stubs as active:
        res = run_review_loop(
            _ensemble_ctx(tmp_path),
            target=EXEC_TARGET,
            max_iterations=2,
            ensemble_size=3,
            run_ensemble_fn=FakeEnsemble(),
        )

    approve_rejected_then_fallback_comment_accepted = ["--approve", "--comment"]
    assert [flag for _target, flag, _body in active.posts()] == approve_rejected_then_fallback_comment_accepted
    assert res["posting"]["official_review"]["self_approval_fallback"] is True
    consensus = res["consensus"]
    approved_head = consensus["target_commit"]
    assert consensus["approved"] is True
    assert approved_head != OLDER_HEAD
    assert approved_head in fingerprint.heads
    assert consensus["approval_fingerprint"] == RecordingFingerprint.of(approved_head)
    assert consensus["approval_fingerprint"] != RecordingFingerprint.of(OLDER_HEAD)
