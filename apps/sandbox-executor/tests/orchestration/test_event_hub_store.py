from __future__ import annotations

import threading
import time
from dataclasses import asdict

import pytest
from sandbox_executor.orchestration.event_hub_store import (
    EventHubStore,
    EventInput,
    PrSnapshot,
    WaitQuery,
    matches_wait_condition,
)


def test_ring_buffer_monotonic_seq_and_eviction() -> None:
    store = EventHubStore(max_events=3)
    records = [
        store.append_event(
            EventInput(
                source="pr_stream",
                event_type="com.github.pull_request.head.changed.v1",
                repo="org/repo",
                pr_number=i,
                summary={"head": f"sha-{i}"},
            )
        )
        for i in range(1, 6)
    ]

    assert [r.seq for r in records] == [1, 2, 3, 4, 5]
    remaining = store.events_since(0)
    assert [r.seq for r in remaining] == [3, 4, 5]
    assert store.latest_seq() == 5


def test_events_since_filters_by_seq_repo_and_pr() -> None:
    store = EventHubStore()
    store.append_event(EventInput(source="webhook", event_type="issues", repo="org/a", pr_number=None))
    store.append_event(EventInput(source="pr_stream", event_type="review", repo="org/a", pr_number=10))
    store.append_event(EventInput(source="pr_stream", event_type="review", repo="org/b", pr_number=10))
    store.append_event(EventInput(source="pr_stream", event_type="head", repo="org/a", pr_number=11))

    assert [e.seq for e in store.events_since(1, repo="org/a")] == [2, 4]
    assert [e.seq for e in store.events_since(0, repo="org/a", pr_number=10)] == [2]
    assert [e.seq for e in store.events_since(2, pr_number=10)] == [3]


def test_snapshots_open_prs_files_and_board() -> None:
    store = EventHubStore()
    store.update_pr_snapshot(
        PrSnapshot(
            repo="org/repo",
            pr_number=42,
            pr={"number": 42, "state": "open"},
            checks=[{"name": "ci", "status": "in_progress"}],
            reviews=[],
            files=[{"filename": "a.py"}],
        )
    )
    store.update_open_prs("org/repo", [{"number": 42}], files_by_pr={42: [{"filename": "a.py"}]})
    store.update_pr_files("org/repo", 42, [{"filename": "a.py"}, {"filename": "b.py"}])
    store.update_board_snapshot("org/repo", {"items": [{"id": "PVTI_1"}]})

    pr_snap = store.get_pr_snapshot(42, repo="org/repo")
    assert pr_snap is not None
    assert len(pr_snap.files) == 2
    assert store.get_pr_snapshot(42) == pr_snap

    open_snap = store.get_open_prs("org/repo")
    assert open_snap is not None
    assert len(open_snap.files_by_pr[42]) == 2
    assert store.get_open_prs() == open_snap

    board_snap = store.get_board_snapshot("org/repo")
    assert board_snap is not None
    assert board_snap.snapshot["items"][0]["id"] == "PVTI_1"
    assert store.get_board_snapshot() == board_snap

    assert store.remove_pr_snapshot("org/repo", 42) is True
    assert store.get_pr_snapshot(42, repo="org/repo") is None


def test_concurrent_updates_and_reads() -> None:
    store = EventHubStore(max_events=200)
    errors: list[Exception] = []

    def _writer(worker_id: int) -> None:
        try:
            for idx in range(25):
                store.append_event(
                    EventInput(
                        source="pr_stream",
                        event_type="head",
                        repo="org/repo",
                        pr_number=worker_id,
                        summary={"idx": idx},
                    )
                )
                store.update_pr_snapshot(
                    PrSnapshot(repo="org/repo", pr_number=worker_id, pr={"number": worker_id, "idx": idx})
                )
        except RuntimeError as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_writer, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    assert not errors
    assert store.latest_seq() == 100
    assert len(store.events_since(0)) == 100


@pytest.mark.parametrize(
    ("condition", "trigger"),
    [
        (
            "ci-settled",
            lambda s: s.update_pr_snapshot(
                PrSnapshot(
                    repo="org/repo",
                    pr_number=7,
                    pr={"number": 7, "state": "open"},
                    checks=[{"name": "lint", "status": "completed", "conclusion": "success"}],
                )
            ),
        ),
        (
            "review-updated",
            lambda s: s.append_event(
                EventInput(
                    source="pr_stream",
                    event_type="com.github.pull_request.review.submitted.v1",
                    repo="org/repo",
                    pr_number=7,
                )
            ),
        ),
        (
            "head-changed",
            lambda s: s.append_event(
                EventInput(
                    source="pr_stream",
                    event_type="com.github.pull_request.head.changed.v1",
                    repo="org/repo",
                    pr_number=7,
                )
            ),
        ),
        (
            "state-changed",
            lambda s: s.update_pr_snapshot(
                PrSnapshot(repo="org/repo", pr_number=7, pr={"number": 7, "state": "closed", "merged": True})
            ),
        ),
        (
            "merge-conflict",
            lambda s: s.update_pr_snapshot(
                PrSnapshot(repo="org/repo", pr_number=7, pr={"number": 7, "mergeable": False})
            ),
        ),
        (
            "any",
            lambda s: s.append_event(
                EventInput(source="pr_stream", event_type="comment", repo="org/repo", pr_number=7)
            ),
        ),
    ],
)
def test_wait_for_condition_wakes_on_trigger(condition: str, trigger: object) -> None:
    store = EventHubStore()
    store.update_pr_snapshot(
        PrSnapshot(
            repo="org/repo",
            pr_number=7,
            pr={"number": 7, "state": "open", "mergeable": True},
            checks=[{"name": "lint", "status": "in_progress"}],
        )
    )

    def _fire() -> None:
        time.sleep(0.03)
        assert callable(trigger)
        trigger(store)

    thread = threading.Thread(target=_fire)
    thread.start()
    result = store.wait_for_condition(WaitQuery(pr_number=7, condition=condition, timeout=2.0, repo="org/repo"))
    thread.join(timeout=2.0)

    assert result["matched"] is True
    assert result["condition"] == condition


def test_wait_for_timeout_and_mark_closed() -> None:
    store = EventHubStore()
    res = store.wait_for_condition(WaitQuery(pr_number=99, condition="any", timeout=0.05))
    assert res["matched"] is False

    def _close_soon() -> None:
        time.sleep(0.03)
        store.mark_closed()

    thread = threading.Thread(target=_close_soon)
    thread.start()
    start = time.monotonic()
    res_closed = store.wait_for_condition(WaitQuery(pr_number=99, condition="any", timeout=5.0))
    elapsed = time.monotonic() - start
    thread.join(timeout=2.0)

    assert res_closed["matched"] is False
    assert elapsed < 1.0
    assert store.is_closed() is True


def test_invalid_wait_condition_and_health_summary() -> None:
    store = EventHubStore(max_events=50)
    with pytest.raises(ValueError, match="unsupported wait condition"):
        matches_wait_condition("unknown-cond", None, [])
    with pytest.raises(ValueError, match="unsupported wait condition"):
        store.wait_for_condition(WaitQuery(pr_number=1, condition="unknown-cond", timeout=0.1))

    record = store.append_event(
        EventInput(
            source="webhook",
            event_type="issues",
            repo="org/repo",
            pr_number=None,
            summary={"action": "opened", "number": 12},
        )
    )
    payload = asdict(record)
    assert set(payload) == {"seq", "source", "event_type", "repo", "pr_number", "summary", "occurred_at"}
    health = store.health_summary({"watched_prs": 1})
    assert health["ok"] is True
    assert health["buffered_events"] == 1
    assert health["latest_seq"] == 1
    assert health["watched_prs"] == 1
