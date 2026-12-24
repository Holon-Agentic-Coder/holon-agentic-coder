from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.cli import build_parser
from sandbox_executor.cli.commands import watch_slots
from sandbox_executor.orchestration import (
    SlotCapacity,
    SlotLease,
    SlotQueueItem,
    TokenTotals,
    active_leases,
    build_token_efficiency_report,
    claim_card_lease,
    classify_transient_failure,
    recover_transient_failure,
    release_card_lease,
    run_static_launch_check,
    schedule_ready_slots,
    slot_keeper,
    summarize_transcript_jsonl,
)
from tests.orchestration.test_watch_slots_table_mode import HubAbsentListener


class _FakeClock:
    def __init__(self, on_sleep: Callable[[int], None], launched: list[str]) -> None:
        self._on_sleep = on_sleep
        self._launched = launched
        self.sleeps = 0

    def launch(self, slot_id: str) -> int:
        self._launched.append(slot_id)
        return 0

    def sleep(self, seconds: float) -> None:
        self.sleeps += 1
        self._on_sleep(self.sleeps)


def _replace_launcher(monkeypatch: pytest.MonkeyPatch, launch: Callable[[str], int]) -> None:
    def run(command: list[str], check: bool) -> SimpleNamespace:
        assert command[:3] == ["holon", "flow", "--lease-dir"]
        return SimpleNamespace(returncode=launch(command[-1]))

    monkeypatch.setattr(watch_slots, "subprocess", SimpleNamespace(run=run))


def _write_intent(repo: Path, **overrides: Any) -> Path:
    intent = {
        "slug": "demo-flow",
        "title": "Demo flow",
        "scope": ["pkg/a.py"],
        "goal": "Rename helper so its behaviour is self-explaining",
    }
    intent.update(overrides)
    path = repo / "intent.json"
    path.write_text(json.dumps(intent), encoding="utf-8")
    return path


def _seed_repo(tmp_path: Path) -> Path:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "pkg" / "a.py").write_text("def compute_total(value):\n    return value * 2\n", encoding="utf-8")
    return tmp_path


class TestStaticLaunchCheck:
    def test_valid_intent_passes(self, tmp_path: Path) -> None:
        repo = _seed_repo(tmp_path)
        report = run_static_launch_check(_write_intent(repo), repo)
        assert report.ok
        assert report.errors == ()
        assert report.overlapping_files == ()

    def test_slug_longer_than_32_chars_blocks(self, tmp_path: Path) -> None:
        repo = _seed_repo(tmp_path)
        report = run_static_launch_check(_write_intent(repo, slug="s" * 33), repo)
        assert not report.ok
        assert any("slug exceeds 32" in error for error in report.errors)

    def test_missing_scope_blocks(self, tmp_path: Path) -> None:
        repo = _seed_repo(tmp_path)
        intent_path = _write_intent(repo)
        intent = json.loads(intent_path.read_text(encoding="utf-8"))
        del intent["scope"]
        intent_path.write_text(json.dumps(intent), encoding="utf-8")
        report = run_static_launch_check(intent_path, repo)
        assert not report.ok
        assert any("scope" in error for error in report.errors)

    def test_vague_goal_blocks(self, tmp_path: Path) -> None:
        repo = _seed_repo(tmp_path)
        report = run_static_launch_check(_write_intent(repo, goal="todo"), repo)
        assert not report.ok
        assert any("self-explaining code goal" in error for error in report.errors)

    def test_malformed_intent_json_blocks(self, tmp_path: Path) -> None:
        intent_path = tmp_path / "intent.json"
        intent_path.write_text("{not json", encoding="utf-8")
        report = run_static_launch_check(intent_path, tmp_path)
        assert not report.ok
        assert any("not valid JSON" in error for error in report.errors)

    def test_syntax_error_in_scoped_file_blocks(self, tmp_path: Path) -> None:
        repo = _seed_repo(tmp_path)
        (repo / "pkg" / "a.py").write_text("def broken(:\n    pass\n", encoding="utf-8")
        report = run_static_launch_check(_write_intent(repo), repo)
        assert not report.ok
        assert any("syntax error" in error for error in report.errors)

    def test_relative_import_of_missing_module_blocks(self, tmp_path: Path) -> None:
        repo = _seed_repo(tmp_path)
        (repo / "pkg" / "a.py").write_text("from .absent import thing\n", encoding="utf-8")
        report = run_static_launch_check(_write_intent(repo), repo)
        assert not report.ok
        assert any("imports missing module" in error for error in report.errors)

    def test_existing_relative_import_passes(self, tmp_path: Path) -> None:
        repo = _seed_repo(tmp_path)
        (repo / "pkg" / "helper.py").write_text("def compute_total(value):\n    return value * 2\n", encoding="utf-8")
        (repo / "pkg" / "a.py").write_text("from .helper import compute_total\n", encoding="utf-8")
        report = run_static_launch_check(_write_intent(repo), repo)
        assert report.ok

    def test_line_budget_headroom_warning_and_error(self, tmp_path: Path) -> None:
        repo = _seed_repo(tmp_path)
        (repo / "pkg" / "a.py").write_text("x = 1\n" * 320, encoding="utf-8")
        report = run_static_launch_check(_write_intent(repo), repo, max_module_lines=350)
        assert report.ok
        assert any("headroom" in warning for warning in report.warnings)
        (repo / "pkg" / "a.py").write_text("x = 1\n" * 351, encoding="utf-8")
        report = run_static_launch_check(_write_intent(repo), repo, max_module_lines=350)
        assert not report.ok
        assert any("exceeds the 350-line module budget" in error for error in report.errors)

    def test_overlap_with_open_pr_is_detected_deterministically(self, tmp_path: Path) -> None:
        repo = _seed_repo(tmp_path)
        intent_path = _write_intent(repo, scope=["pkg/b.py", "pkg/a.py"])
        report = run_static_launch_check(intent_path, repo, open_pr_files=["pkg/a.py", "other/z.py"])
        assert not report.ok
        assert report.overlapping_files == ("pkg/a.py",)
        assert any("overlap open PRs" in error for error in report.errors)

    def test_overlap_detection_normalises_equivalent_path_forms(self, tmp_path: Path) -> None:
        repo = _seed_repo(tmp_path)
        intent_path = _write_intent(repo, scope=["./pkg/a.py"])
        report = run_static_launch_check(intent_path, repo, open_pr_files=["pkg/a.py"])
        assert not report.ok
        assert report.overlapping_files == ("pkg/a.py",)


class TestSlotLeases:
    def test_claim_is_exclusive_until_released(self, tmp_path: Path) -> None:
        lease_dir = tmp_path / "leases"
        lease = claim_card_lease(lease_dir, SlotQueueItem("slot-1"), "host-a", ttl_seconds=60, now=100.0)
        assert lease is not None and lease.owner == "host-a"
        assert claim_card_lease(lease_dir, SlotQueueItem("slot-1"), "host-b", ttl_seconds=60, now=101.0) is None
        assert [entry.slot_id for entry in active_leases(lease_dir, now=150.0)] == ["slot-1"]
        assert release_card_lease(lease_dir, "slot-1")
        assert active_leases(lease_dir, now=150.0) == []
        assert not release_card_lease(lease_dir, "slot-1")

    def test_expired_lease_is_reclaimable(self, tmp_path: Path) -> None:
        lease_dir = tmp_path / "leases"
        claim_card_lease(lease_dir, SlotQueueItem("slot-1"), "host-a", ttl_seconds=10, now=100.0)
        reclaimed = claim_card_lease(lease_dir, SlotQueueItem("slot-1"), "host-b", ttl_seconds=10, now=111.0)
        assert reclaimed is not None and reclaimed.owner == "host-b" and reclaimed.acquired_at == 111.0
        assert [entry.owner for entry in active_leases(lease_dir, now=110.0)] == ["host-b"]

    def test_reclaim_refuses_when_the_lease_changed_since_it_was_observed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        lease_dir = tmp_path / "leases"
        claim_card_lease(lease_dir, SlotQueueItem("slot-1"), "host-a", ttl_seconds=10, now=100.0)
        lease_path = lease_dir / "slot-1.lease.json"
        real_read = slot_keeper._read_lease

        def read_then_replace(path: Path) -> SlotLease | None:
            lease = real_read(path)
            if lease is not None and lease.owner == "host-a":
                # why: simulate a second host reclaiming the expired lease between our read and our re-check
                rival = SlotLease(slot_id="slot-1", owner="host-c", acquired_at=105.0, expires_at=200.0)
                lease_path.write_text(json.dumps(rival.to_dict()), encoding="utf-8")
            return lease

        monkeypatch.setattr(slot_keeper, "_read_lease", read_then_replace)
        assert claim_card_lease(lease_dir, SlotQueueItem("slot-1"), "host-b", ttl_seconds=10, now=111.0) is None
        assert json.loads(lease_path.read_text(encoding="utf-8"))["owner"] == "host-c"

    def test_unreadable_lease_is_treated_as_held_not_reclaimed(self, tmp_path: Path) -> None:
        lease_dir = tmp_path / "leases"
        lease_dir.mkdir()
        (lease_dir / "slot-1.lease.json").write_text("{half written", encoding="utf-8")
        assert claim_card_lease(lease_dir, SlotQueueItem("slot-1"), "host-b", now=9999.0) is None
        assert (lease_dir / "slot-1.lease.json").read_text(encoding="utf-8") == "{half written"

    def test_a_valid_json_non_object_lease_counts_as_held(self, tmp_path: Path) -> None:
        lease_dir = tmp_path / "leases"
        lease_dir.mkdir()
        (lease_dir / "slot-1.lease.json").write_text('["slot-1"]', encoding="utf-8")
        assert claim_card_lease(lease_dir, SlotQueueItem("slot-1"), "host-b", now=9999.0) is None
        assert (lease_dir / "slot-1.lease.json").read_text(encoding="utf-8") == '["slot-1"]'
        assert active_leases(lease_dir, now=9999.0) == []

    def test_slot_ids_with_separators_are_rejected(self, tmp_path: Path) -> None:
        lease_dir = tmp_path / "leases"
        with pytest.raises(ValueError):
            claim_card_lease(lease_dir, SlotQueueItem("../../shared/x"), "host-a", now=100.0)
        assert not (tmp_path / "shared").exists()

    def test_claimed_files_travel_in_the_lease_payload(self, tmp_path: Path) -> None:
        lease_dir = tmp_path / "leases"
        claim_card_lease(lease_dir, SlotQueueItem("s1", ("a.py", "b.py")), "host-b", now=500.0)
        assert [entry.files for entry in active_leases(lease_dir, now=500.0)] == [("a.py", "b.py")]
        launched: list[SlotQueueItem] = []
        queue = [SlotQueueItem("s2", ("b.py",)), SlotQueueItem("s3", ("c.py",))]
        outcomes = schedule_ready_slots(
            queue, capacity=SlotCapacity(cap=4), lease_dir=lease_dir, launcher_fn=launched.append, now=501.0
        )
        assert [outcome.status for outcome in outcomes] == ["skipped_overlap", "launched"]
        assert [item.slot_id for item in launched] == ["s3"]

    def test_schedule_backfills_up_to_the_cap(self, tmp_path: Path) -> None:
        launched: list[SlotQueueItem] = []
        queue = [SlotQueueItem("s1", ("a.py",)), SlotQueueItem("s2", ("b.py",)), SlotQueueItem("s3", ("c.py",))]
        outcomes = schedule_ready_slots(
            queue, capacity=SlotCapacity(cap=2), lease_dir=tmp_path / "leases", launcher_fn=launched.append, now=500.0
        )
        assert [outcome.status for outcome in outcomes] == ["launched", "launched", "skipped_cap"]
        assert [item.slot_id for item in launched] == ["s1", "s2"]

    def test_schedule_honours_preexisting_active_count(self, tmp_path: Path) -> None:
        launched: list[SlotQueueItem] = []
        outcomes = schedule_ready_slots(
            [SlotQueueItem("s1", ())],
            capacity=SlotCapacity(cap=2, active_count=2),
            lease_dir=tmp_path / "leases",
            launcher_fn=launched.append,
            now=500.0,
        )
        assert [outcome.status for outcome in outcomes] == ["skipped_cap"]
        assert launched == []

    def test_schedule_skips_overlapping_and_leased_items(self, tmp_path: Path) -> None:
        lease_dir = tmp_path / "leases"
        claim_card_lease(lease_dir, SlotQueueItem("s1"), "host-b", now=500.0)
        launched: list[SlotQueueItem] = []
        queue = [SlotQueueItem("s1", ("a.py",)), SlotQueueItem("s2", ("a.py",)), SlotQueueItem("s3", ("b.py",))]
        outcomes = schedule_ready_slots(
            queue, capacity=SlotCapacity(cap=4), lease_dir=lease_dir, launcher_fn=launched.append, now=500.0
        )
        assert [outcome.status for outcome in outcomes] == ["skipped_leased", "skipped_overlap", "launched"]
        assert [item.slot_id for item in launched] == ["s3"]

    def test_schedule_records_launch_failure_without_dropping_the_slot(self, tmp_path: Path) -> None:
        lease_dir = tmp_path / "leases"

        def failing_launcher(item: SlotQueueItem) -> None:
            raise RuntimeError("container refused to start")

        outcomes = schedule_ready_slots(
            [SlotQueueItem("s1", ())],
            capacity=SlotCapacity(cap=1),
            lease_dir=lease_dir,
            launcher_fn=failing_launcher,
            now=500.0,
        )
        assert [outcome.status for outcome in outcomes] == ["failed"]
        assert "container refused to start" in outcomes[0].detail
        assert [lease.slot_id for lease in active_leases(lease_dir, now=500.0)] == ["s1"]

    def test_schedule_treats_a_non_zero_launcher_exit_code_as_a_failure(self, tmp_path: Path) -> None:
        def failing_launcher(item: SlotQueueItem) -> int:
            return 3

        outcomes = schedule_ready_slots(
            [SlotQueueItem("s1", ())],
            capacity=SlotCapacity(cap=1),
            lease_dir=tmp_path / "leases",
            launcher_fn=failing_launcher,
            now=500.0,
        )
        assert [outcome.status for outcome in outcomes] == ["failed"]
        assert outcomes[0].detail == "launcher exited with code 3"

    def test_schedule_treats_a_zero_launcher_exit_code_as_a_launch(self, tmp_path: Path) -> None:
        outcomes = schedule_ready_slots(
            [SlotQueueItem("s1", ())],
            capacity=SlotCapacity(cap=1),
            lease_dir=tmp_path / "leases",
            launcher_fn=lambda item: 0,
            now=500.0,
        )
        assert [outcome.status for outcome in outcomes] == ["launched"]


class TestTransientRecovery:
    @pytest.mark.parametrize(
        ("output_text", "expected_kind"),
        [
            ("Error: Failed to restore cache: not found for key refs/heads/main", "actions_cache_not_found"),
            ("pre-step: job canceled, macOS runner capacity unavailable", "runner_capacity_cancel"),
            ("apt-get update: HTTP 403 Forbidden from the mirror", "package_fetch_failure"),
            ("executor aborted: LLM api connection timed out after 30s", "llm_connection_error"),
            ("push failed: could not resolve host github.com", "network_blip"),
        ],
    )
    def test_known_transient_failures_are_classified(self, output_text: str, expected_kind: str) -> None:
        match = classify_transient_failure(output_text)
        assert match is not None and match.kind == expected_kind

    @pytest.mark.parametrize(
        "output_text",
        [
            "FAILED tests/test_flow.py::test_stage - AssertionError: assert 1 == 2",
            "ruff check . reported 3 errors",
            "TypeError: unsupported operand type(s) for +: 'int' and 'str'",
        ],
    )
    def test_real_code_and_test_failures_are_rejected(self, output_text: str) -> None:
        assert classify_transient_failure(output_text) is None

    def test_retry_cap_fails_closed_without_invoking_rerun(self) -> None:
        calls: list[str | None] = []
        decision = recover_transient_failure(
            "network is unreachable", attempts_used=2, retry_cap=2, run_id="42", rerun_fn=calls.append
        )
        assert decision.action == "retry_cap_reached"
        assert not decision.attempt_made and calls == []
        assert decision.rerun_command == "gh run rerun --failed 42"
        assert decision.retry_from_stage == "review"

    def test_transient_failure_below_the_cap_triggers_a_structured_retry(self) -> None:
        calls: list[str | None] = []
        decision = recover_transient_failure(
            "Error: Failed to restore cache: not found", attempts_used=0, run_id="7", rerun_fn=calls.append
        )
        assert decision.action == "retry" and decision.attempt_made
        assert decision.failure_kind == "actions_cache_not_found"
        assert decision.retry_from_stage == "review" and calls == ["7"]

    def test_non_transient_failure_refuses_to_rerun(self) -> None:
        calls: list[str | None] = []
        decision = recover_transient_failure(
            "FAILED tests/test_x.py::test_a - AssertionError", attempts_used=0, rerun_fn=calls.append
        )
        assert decision.action == "not_transient" and not decision.transient
        assert not decision.attempt_made and calls == []


class TestTokenTelemetry:
    def test_summarize_counts_planner_responses_by_category_and_model(self, tmp_path: Path) -> None:
        transcript = tmp_path / "transcript.jsonl"
        records = [
            {
                "type": "PLANNER_RESPONSE",
                "category": "plan",
                "model": "m1",
                "usage": {"input_tokens": 100, "cache_read_tokens": 50, "output_tokens": 25},
            },
            {"type": "PLANNER_RESPONSE", "category": "review", "model": "m2", "input_tokens": 10, "output_tokens": 5},
            {"type": "TOOL_CALL", "input_tokens": 999},
            "{broken json",
        ]
        transcript.write_text(
            "\n".join(json.dumps(record) if isinstance(record, dict) else record for record in records),
            encoding="utf-8",
        )
        totals = summarize_transcript_jsonl([transcript])
        assert (totals.input_tokens, totals.cache_read_tokens, totals.output_tokens) == (110, 50, 30)
        assert totals.by_category == {"plan": 175, "review": 15}
        assert totals.by_model == {"m1": 175, "m2": 15}
        assert totals.total_tokens == 190

    def test_efficiency_report_divides_by_verified_merges(self) -> None:
        orchestrator = TokenTotals(input_tokens=100, cache_read_tokens=50, output_tokens=25)
        flows = TokenTotals(input_tokens=1000, output_tokens=200)
        report = build_token_efficiency_report(orchestrator, flows, verified_merges=4)
        assert report.orchestrator_tokens_per_merged_pr == pytest.approx(43.75)
        assert report.tokens_per_verified_merge == pytest.approx(300.0)

    def test_summarize_skips_unreadable_transcripts(self, tmp_path: Path) -> None:
        transcript = tmp_path / "transcript.jsonl"
        transcript.write_text(
            json.dumps({"type": "PLANNER_RESPONSE", "model": "m1", "usage": {"input_tokens": 7}}), encoding="utf-8"
        )
        totals = summarize_transcript_jsonl([tmp_path / "absent.jsonl", transcript])
        assert totals.input_tokens == 7

    def test_efficiency_report_handles_zero_merges_safely(self) -> None:
        report = build_token_efficiency_report(
            TokenTotals(input_tokens=5), TokenTotals(output_tokens=7), verified_merges=0
        )
        assert report.orchestrator_tokens_per_merged_pr == 0.0
        assert report.tokens_per_verified_merge == 0.0


class TestZeroLlmCliDiscovery:
    def _run_cli(self, argv: list[str]) -> int:
        parser = build_parser()
        args = parser.parse_args(argv)
        return args._run(args)

    def test_launch_check_runs_and_emits_json(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        repo = _seed_repo(tmp_path)
        intent_path = _write_intent(repo)
        rc = self._run_cli(["launch-check", str(intent_path), "--json", "--target-worktree", str(repo)])
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["ok"] is True

    def test_launch_check_reports_blocked_intents_with_exit_1(self, tmp_path: Path) -> None:
        repo = _seed_repo(tmp_path)
        intent_path = _write_intent(repo, slug="x" * 33)
        rc = self._run_cli(["launch-check", str(intent_path), "--target-worktree", str(repo)])
        assert rc == 1

    def test_watch_slots_once_reports_skipped_leased_without_launching(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        lease_dir = tmp_path / "leases"
        claim_card_lease(lease_dir, SlotQueueItem("slot-1"), "host-b")
        queue_path = tmp_path / "queue.json"
        queue_path.write_text(json.dumps([{"slot_id": "slot-1", "files": ["a.py"]}]), encoding="utf-8")
        rc = self._run_cli(
            ["watch-slots", "--queue", str(queue_path), "--cap", "2", "--lease-dir", str(lease_dir), "--once", "--json"]
        )
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload == [{"slot_id": "slot-1", "status": "skipped_leased", "detail": ""}]

    def test_watch_slots_reports_a_non_zero_launch_as_a_failure_and_exits_1(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        queue_path = tmp_path / "queue.json"
        queue_path.write_text(json.dumps([{"slot_id": "slot-1", "files": ["a.py"]}]), encoding="utf-8")
        _replace_launcher(monkeypatch, lambda slot_id: 1)
        rc = self._run_cli(
            [
                "watch-slots",
                "--queue",
                str(queue_path),
                "--cap",
                "1",
                "--lease-dir",
                str(tmp_path / "leases"),
                "--once",
                "--json",
            ]
        )
        assert rc == 1
        payload = json.loads(capsys.readouterr().out)
        assert payload == [{"slot_id": "slot-1", "status": "failed", "detail": "launcher exited with code 1"}]

    def test_watch_slots_backfills_slots_freed_by_an_earlier_flow(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        lease_dir = tmp_path / "leases"
        queue_path = tmp_path / "queue.json"
        queue_path.write_text(
            json.dumps(
                [
                    {"slot_id": "slot-1", "files": ["a.py"]},
                    {"slot_id": "slot-2", "files": ["b.py"]},
                ]
            ),
            encoding="utf-8",
        )
        launched: list[str] = []
        clock = _FakeClock(
            on_sleep=lambda sleeps: release_card_lease(lease_dir, "slot-1"),
            launched=launched,
        )
        _replace_launcher(monkeypatch, clock.launch)
        monkeypatch.setattr(watch_slots, "time", clock)
        monkeypatch.setattr(watch_slots, "PushWakeListener", HubAbsentListener)
        rc = self._run_cli(
            ["watch-slots", "--queue", str(queue_path), "--cap", "1", "--lease-dir", str(lease_dir), "--json"]
        )
        assert rc == 0
        assert launched == ["slot-1", "slot-2"]
        assert clock.sleeps == 1
        payload = json.loads(capsys.readouterr().out)
        assert payload == [
            {"slot_id": "slot-1", "status": "launched", "detail": ""},
            {"slot_id": "slot-2", "status": "skipped_cap", "detail": ""},
            {"slot_id": "slot-2", "status": "launched", "detail": ""},
        ]

    def test_watch_slots_keeps_a_later_pass_failure_in_the_report(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        lease_dir = tmp_path / "leases"
        queue_path = tmp_path / "queue.json"
        queue_path.write_text(
            json.dumps([{"slot_id": "slot-1", "files": ["a.py"]}, {"slot_id": "slot-2", "files": ["b.py"]}]),
            encoding="utf-8",
        )

        clock = _FakeClock(on_sleep=lambda sleeps: release_card_lease(lease_dir, "slot-1"), launched=[])
        _replace_launcher(monkeypatch, lambda slot_id: 1 if slot_id == "slot-2" else 0)
        monkeypatch.setattr(watch_slots, "time", clock)
        monkeypatch.setattr(watch_slots, "PushWakeListener", HubAbsentListener)
        rc = self._run_cli(
            ["watch-slots", "--queue", str(queue_path), "--cap", "1", "--lease-dir", str(lease_dir), "--json"]
        )
        assert rc == 1
        payload = json.loads(capsys.readouterr().out)
        assert payload == [
            {"slot_id": "slot-1", "status": "launched", "detail": ""},
            {"slot_id": "slot-2", "status": "skipped_cap", "detail": ""},
            {"slot_id": "slot-2", "status": "failed", "detail": "launcher exited with code 1"},
        ]

    def test_watch_slots_stops_and_reports_a_failure_in_watch_mode(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        queue_path = tmp_path / "queue.json"
        queue_path.write_text(
            json.dumps([{"slot_id": "slot-1", "files": ["a.py"]}, {"slot_id": "slot-2", "files": ["b.py"]}]),
            encoding="utf-8",
        )

        _replace_launcher(monkeypatch, lambda slot_id: 1 if slot_id == "slot-1" else 0)
        rc = self._run_cli(
            [
                "watch-slots",
                "--queue",
                str(queue_path),
                "--cap",
                "2",
                "--lease-dir",
                str(tmp_path / "leases"),
                "--json",
            ]
        )
        assert rc == 1
        payload = json.loads(capsys.readouterr().out)
        assert payload == [
            {"slot_id": "slot-1", "status": "failed", "detail": "launcher exited with code 1"},
            {"slot_id": "slot-2", "status": "launched", "detail": ""},
        ]

    @pytest.mark.parametrize(
        ("payload", "expected_message"),
        [
            ('{"slot_id": "slot-1"}', "expected a JSON list of objects"),
            ('[{"files": ["a.py"]}]', "needs a non-empty string 'slot_id'"),
            ('["slot-1"]', "row 0 must be an object"),
            ('[{"slot_id": "slot-1", "files": "a.py"}]', "non-list 'files'"),
            ('[{"slot_id": "../../shared/x", "files": []}]', "unsafe 'slot_id' token"),
        ],
    )
    def test_watch_slots_rejects_a_malformed_queue_with_a_clear_message(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], payload: str, expected_message: str
    ) -> None:
        queue_path = tmp_path / "queue.json"
        queue_path.write_text(payload, encoding="utf-8")
        with pytest.raises(SystemExit) as exit_info:
            self._run_cli(
                ["watch-slots", "--queue", str(queue_path), "--cap", "1", "--lease-dir", str(tmp_path / "leases")]
            )
        assert expected_message in str(exit_info.value)
