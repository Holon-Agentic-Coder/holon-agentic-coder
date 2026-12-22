import json
import re
from pathlib import Path

import pytest
from sandbox_executor.calibration.run import record_calibration_action
from sandbox_executor.calibration_record import calibration_action_row
from sandbox_executor.calibration_rows import row_stage
from sandbox_executor.entrypoint import intent_creator
from sandbox_executor.flow.review.ids import build_review_id
from sandbox_executor.flow.review.iteration_ids import build_iteration_execution_id
from sandbox_executor.ledger import (
    _describe_id_owner,
    _extract_parent_ref,
    build_execution_id,
    build_plan_id,
    build_stage_disambiguator,
    read_merged_rows,
    validate_ledger_file_unique_ids,
    validate_ledger_unique_ids,
    validate_stage_ledger,
)
from sandbox_executor.plan_paths import PLAN_FILE_PATTERN, plan_file_rel
from sandbox_executor.ref_names import ensure_stage_segment_fits, resolve_root_intent_branch

from tests.review_flow_repo import LEDGER


class TestSameSecondIds:
    def test_plan_ids_and_file_names_differ_within_one_second(self) -> None:
        first = build_plan_id(1794446836, "I-1/ids", "claude-agent", "claude-sonnet-5-5")
        second = build_plan_id(1794446836, "I-1/ids", "claude-agent", "claude-sonnet-5-5", taken={first})
        assert first != second
        assert second == f"{first}-2"
        assert plan_file_rel("I-1/ids", first) != plan_file_rel("I-1/ids", second)
        assert plan_file_rel("I-1/ids", first) == f"plans/I-1/ids/{first}.md"
        assert re.search(PLAN_FILE_PATTERN, plan_file_rel("I-1-ids", first))
        assert re.search(PLAN_FILE_PATTERN, plan_file_rel("I-1-ids", second))

    def test_same_second_twin_intents_get_distinct_plan_files(self) -> None:
        first = build_plan_id(1794446836, "I-1-alpha", "claude-agent", "claude-sonnet-5-5")
        twin = build_plan_id(1794446836, "I-1-beta", "claude-agent", "claude-sonnet-5-5")
        assert first == twin
        assert plan_file_rel("I-1-alpha", first) != plan_file_rel("I-1-beta", twin)

    def test_execution_ids_differ_within_one_second(self) -> None:
        first = build_execution_id(1794446836, "I-1/ids/P-1-CLA-CS5.5", "claude-agent", "claude-sonnet-5-5")
        second = build_execution_id(
            1794446836, "I-1/ids/P-1-CLA-CS5.5", "claude-agent", "claude-sonnet-5-5", taken={first}
        )
        assert first == "E-1794446836-CLA-CS5.5"
        assert second == f"{first}-2"

    def test_hexless_plan_file_name_still_matches_plan_pattern(self) -> None:
        assert re.search(PLAN_FILE_PATTERN, "plans/P-1794446836-claude-agent-sonnet.md")

    def test_review_loop_records_its_summary_under_the_hex_qualified_review_id(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from tests.review_fakes import FakeEnsemble
        from tests.test_review_loop import _loop

        calls: list[str] = []

        def fake_build_review_id(agent: str) -> str:
            calls.append(agent)
            return "REV-1-deadbeef-fake-agent"

        monkeypatch.setattr("sandbox_executor.flow.review.loop_finalize.build_review_id", fake_build_review_id)
        _loop(tmp_path, FakeEnsemble())
        assert calls == ["fake-agent"]
        assert "REV-1-deadbeef-fake-agent" in [r.get("execution_id") for r in read_merged_rows(str(tmp_path / LEDGER))]

    def test_describe_id_owner_fallbacks(self) -> None:
        assert (
            _describe_id_owner("I-1", {"agent_name": "gamma", "timestamp": "t9"})
            == "'I-1' (agent gamma, created_at t9)"
        )
        assert _describe_id_owner("I-2", {}) == "'I-2' (agent unknown-agent, created_at unknown-time)"

    def test_review_ids_differ_within_one_second(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("sandbox_executor.flow.review.ids.time.time", lambda: 1794446836.0)
        first, second = build_review_id("claude-agent"), build_review_id("claude-agent")
        assert first != second
        assert re.search(r"REV-1794446836-[0-9a-f]{8}-claude-agent", first)

    def test_iteration_execution_ids_differ_within_one_second(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("sandbox_executor.flow.review.iteration_ids.time.time", lambda: 1794446836.0)
        first, second = build_iteration_execution_id(2), build_iteration_execution_id(2)
        assert first != second
        assert re.search(r"^REV-ITR-2-1794446836-[0-9a-f]{8}$", first)
        assert re.search(r"^REV-ITR-2-1794446836-[0-9a-f]{8}$", second)

    def test_review_loop_writes_hex_qualified_iteration_ids(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from tests.review_fakes import FakeEnsemble, install_fake_reviewers
        from tests.test_review_loop import _loop

        install_fake_reviewers(monkeypatch)
        monkeypatch.setattr("sandbox_executor.flow.review.iteration_ids.time.time", lambda: 1794446836.0)
        first_dir, second_dir = tmp_path / "first", tmp_path / "second"
        first_dir.mkdir()
        second_dir.mkdir()
        _loop(first_dir, FakeEnsemble())
        _loop(second_dir, FakeEnsemble())

        def iteration_ids(ledger_dir: Path, run_name: str) -> list[str]:
            ids = [
                str(row["execution_id"])
                for row in read_merged_rows(str(ledger_dir / LEDGER))
                if str(row.get("action_id", "")).startswith("ACT-REV") and "review-loop" in (row.get("labels") or [])
            ]
            assert ids, f"no review-loop ACT-REV rows found in the {run_name} run"
            return ids

        first_ids = iteration_ids(first_dir, "first")
        second_ids = iteration_ids(second_dir, "second")
        for execution_id in first_ids:
            assert re.search(r"^REV-ITR-\d+-\d+-[0-9a-f]{8}$", execution_id), f"first run id {execution_id}"
        for execution_id in second_ids:
            assert re.search(r"^REV-ITR-\d+-\d+-[0-9a-f]{8}$", execution_id), f"second run id {execution_id}"
        assert not set(first_ids) & set(second_ids), "iteration ids collide across the two runs"

    def test_old_and_new_review_ids_validate_together(self) -> None:
        records = [
            {"execution_id": "REV-1794446836-claude-agent", "plan_branch": "I-1/P-1/_"},
            {"execution_id": build_review_id("claude-agent"), "plan_branch": "I-2/P-2/_"},
        ]
        validate_ledger_unique_ids(records, id_key="execution_id", parent_key="plan_branch")

    def test_duplicate_error_names_both_owners(self) -> None:
        records = [
            {"plan_id": "P-x", "intent_branch": "I-100/_", "agent": "alpha", "created_at": "t1"},
            {"plan_id": "P-x", "intent_branch": "I-100/_", "agent": "beta", "created_at": "t2"},
        ]
        with pytest.raises(ValueError) as ctx:
            validate_ledger_unique_ids(records)
        message = str(ctx.value)
        for expected in ("I-100", "alpha", "t1", "beta", "t2"):
            assert expected in message

    def test_calibration_action_row_ids_differ_within_one_second_across_flows(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        plan_id = "P-1794446836-CLA-CS5.5"
        expected_keys = [
            "action_id",
            "execution_id",
            "action",
            "category",
            "target",
            "outcome",
            "entry_type",
            "action_origin",
            "labels",
            "error_context",
            "plan_branch",
            "execution_branch",
            "evaluated_commit_sha",
            "predicted_metrics",
            "actual_metrics",
            "calibration_deltas",
            "calibration_report_path",
            "created_at",
            "touch_set_accuracy",
            "calibration_agent",
            "calibration_model",
            "plan_agent",
            "plan_model",
        ]
        first_data = {
            "plan_id": plan_id,
            "intent_branch": "I-100-alpha/_",
            "plan_branch": f"I-100-alpha/{plan_id}/_",
            "execution_branch": f"I-100-alpha/{plan_id}/E-1794446836-CLA-CS5.5/_",
            "calibrated_branch": f"I-100-alpha/{plan_id}/E-1794446836-CLA-CS5.5/calibrated",
        }
        second_data = {
            "plan_id": plan_id,
            "intent_branch": "I-200-beta/_",
            "plan_branch": f"I-200-beta/{plan_id}/_",
            "execution_branch": f"I-200-beta/{plan_id}/E-1794446836-CLA-CS5.5/_",
            "calibrated_branch": f"I-200-beta/{plan_id}/E-1794446836-CLA-CS5.5/calibrated",
        }
        monkeypatch.setattr("sandbox_executor.calibration_record.time.time", lambda: 1794446836.0)
        first = calibration_action_row(first_data, f"plans/I-100-alpha/{plan_id}_calibration.md", "success", None)
        second = calibration_action_row(second_data, f"plans/I-200-beta/{plan_id}_calibration.md", "success", None)

        pattern = rf"^CAL-{re.escape(plan_id)}-1794446836-[0-9a-f]{{8}}$"
        assert first["execution_id"] != second["execution_id"]
        for row in (first, second):
            assert re.search(pattern, row["execution_id"])
            assert list(row.keys()) == expected_keys
            assert row_stage(row) == "calibrate"
        validate_ledger_unique_ids([first, second], id_key="execution_id", parent_key="plan_branch")

    def test_record_calibration_action_appends_distinct_same_second_ids(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        plan_id = "P-1794446836-CLA-CS5.5"
        first_report = {
            "plan_id": plan_id,
            "plan_branch": f"I-100-alpha/{plan_id}/_",
            "execution_branch": f"I-100-alpha/{plan_id}/E-1794446836-CLA-CS5.5/_",
            "calibrated_branch": f"I-100-alpha/{plan_id}/E-1794446836-CLA-CS5.5/calibrated",
        }
        second_report = {
            "plan_id": plan_id,
            "plan_branch": f"I-200-beta/{plan_id}/_",
            "execution_branch": f"I-200-beta/{plan_id}/E-1794446836-CLA-CS5.5/_",
            "calibrated_branch": f"I-200-beta/{plan_id}/E-1794446836-CLA-CS5.5/calibrated",
        }
        monkeypatch.setattr("sandbox_executor.calibration_record.time.time", lambda: 1794446836.0)
        first = record_calibration_action(first_report, str(tmp_path), f"plans/I-100-alpha/{plan_id}_calibration.md")
        second = record_calibration_action(second_report, str(tmp_path), f"plans/I-200-beta/{plan_id}_calibration.md")

        assert first is not None
        assert second is not None
        assert first["execution_id"] != second["execution_id"]
        pattern = rf"^CAL-{re.escape(plan_id)}-1794446836-[0-9a-f]{{8}}$"
        assert re.search(pattern, first["execution_id"])
        assert re.search(pattern, second["execution_id"])
        assert first["target"] == first_report["calibrated_branch"]
        assert second["target"] == second_report["calibrated_branch"]

        ledger_path = tmp_path / "holon-knowledge" / "ledger" / "executions.jsonl"
        rows = read_merged_rows(str(ledger_path))
        assert len(rows) == 2
        assert {r["execution_id"] for r in rows} == {first["execution_id"], second["execution_id"]}
        validate_ledger_unique_ids(rows, id_key="execution_id", parent_key="plan_branch")

    def test_calibration_disambiguator_preserves_ensure_stage_segment_fits(self) -> None:
        intent_branch = "I-1795816829-hac-unique-calibrate-id/_"
        plan_id = build_plan_id(1794446836, intent_branch, "antigravity-agent", "gemini-4-neon")
        plan_branch = f"I-1795816829-hac-unique-calibrate-id/{plan_id}/_"
        exec_id = build_execution_id(1794446836, plan_branch, "antigravity-agent", "gemini-4-neon")
        ensure_stage_segment_fits(intent_branch, plan_id)
        ensure_stage_segment_fits(plan_branch, exec_id)

        exec_branch = f"I-1795816829-hac-unique-calibrate-id/{plan_id}/{exec_id}/_"
        cal_branch = f"I-1795816829-hac-unique-calibrate-id/{plan_id}/{exec_id}/calibrated"
        row = calibration_action_row(
            {
                "plan_id": plan_id,
                "plan_branch": plan_branch,
                "execution_branch": exec_branch,
                "calibrated_branch": cal_branch,
            },
            f"plans/I-1795816829-hac-unique-calibrate-id/{plan_id}_calibration.md",
            "success",
            None,
        )
        assert re.search(rf"^CAL-{re.escape(plan_id)}-\d+-[0-9a-f]{{8}}$", row["execution_id"])
        assert row["target"] == cal_branch


def _same_second_root_branch(slug: str) -> str:
    return resolve_root_intent_branch({}, slug, intent_creator._flow_sequence(1794446836, slug), "", "")


def _same_second_flow_ids(slug: str) -> dict[str, str]:
    root = _same_second_root_branch(slug)
    plan_id = build_plan_id(1794446836, f"{root}/_", "claude-agent", "claude-sonnet-5-5")
    plan_branch = f"{root}/{plan_id}/_"
    exec_id = build_execution_id(1794446836, plan_branch, "claude-agent", "claude-sonnet-5-5")
    exec_branch = f"{root}/{plan_id}/{exec_id}/_"
    calibration = calibration_action_row(
        {
            "plan_id": plan_id,
            "plan_branch": plan_branch,
            "execution_branch": exec_branch,
            "calibrated_branch": f"{root}/{plan_id}/{exec_id}/calibrated",
        },
        f"plans/{root}/{plan_id}_calibration.md",
        "success",
        None,
    )
    return {
        "intent_id": root,
        "plan_id": plan_id,
        "plan_branch": plan_branch,
        "execution_branch": exec_branch,
        "review_iteration_id": build_iteration_execution_id(1),
        "calibration_id": calibration["execution_id"],
    }


class TestRootIntentIds:
    def test_same_second_different_slugs_get_distinct_intent_prefixes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("sandbox_executor.entrypoint.intent_creator.time.time", lambda: 1794446836.0)
        epoch = int(intent_creator.time.time())
        alpha = intent_creator._flow_sequence(epoch, "alpha")
        beta = intent_creator._flow_sequence(epoch, "beta")

        assert alpha != beta
        for value in (alpha, beta):
            assert re.search(r"^1794446836\d{6}$", str(value))
        alpha_branch = resolve_root_intent_branch({}, "alpha", alpha, "", "")
        beta_branch = resolve_root_intent_branch({}, "beta", beta, "", "")
        assert alpha_branch != beta_branch
        assert alpha_branch.split("-", 2)[:2] != beta_branch.split("-", 2)[:2]
        for branch in (alpha_branch, beta_branch):
            assert branch.startswith("I-1794446836")

    def test_same_slug_same_second_is_idempotent(self) -> None:
        first = intent_creator._flow_sequence(1794446836, "alpha")
        again = intent_creator._flow_sequence(1794446836, "alpha")

        assert first == again
        assert _same_second_root_branch("alpha") == _same_second_root_branch("alpha")

    def test_root_intent_ids_stay_distinct_from_plan_execution_review_and_calibration_ids(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("sandbox_executor.flow.review.iteration_ids.time.time", lambda: 1794446836.0)
        monkeypatch.setattr("sandbox_executor.calibration_record.time.time", lambda: 1794446836.0)
        alpha = _same_second_flow_ids("alpha")
        beta = _same_second_flow_ids("beta")

        # why: the bare plan id is the same in one second by design; it is unique per intent path
        assert alpha["plan_id"] == beta["plan_id"]
        for kind in ("intent_id", "plan_branch", "execution_branch", "review_iteration_id", "calibration_id"):
            assert alpha[kind] != beta[kind]
        all_ids = [flow[kind] for flow in (alpha, beta) for kind in flow if kind != "plan_id"]
        assert len(all_ids) == len(set(all_ids))
        for flow in (alpha, beta):
            assert re.search(r"^REV-ITR-1-1794446836-[0-9a-f]{8}$", flow["review_iteration_id"])
            pattern = rf"^CAL-{re.escape(flow['plan_id'])}-1794446836-[0-9a-f]{{8}}$"
            assert re.search(pattern, flow["calibration_id"])
        calibration_rows = [
            {"execution_id": flow["calibration_id"], "plan_branch": flow["plan_branch"]} for flow in (alpha, beta)
        ]
        validate_ledger_unique_ids(calibration_rows, id_key="execution_id", parent_key="plan_branch")

    def test_disambiguated_root_branch_keeps_stage_segments_within_the_ref_limit(self) -> None:
        slug = "hac-root-intent-id-disambiguator"
        seq = intent_creator._flow_sequence(1794446836, slug)
        branch = resolve_root_intent_branch({}, slug, seq, "claude-agent", "claude-sonnet-5-5")

        assert len(slug) == 32
        assert branch == f"I-{seq}-{slug}"
        intent_branch = f"{branch}/_"
        plan_id = build_plan_id(1794446836, intent_branch, "claude-agent", "claude-sonnet-5-5")
        ensure_stage_segment_fits(intent_branch, plan_id)
        plan_branch = f"{branch}/{plan_id}/_"
        exec_id = build_execution_id(1794446836, plan_branch, "claude-agent", "claude-sonnet-5-5")
        ensure_stage_segment_fits(plan_branch, exec_id)


class TestUniqueStageIDs:
    def test_disambiguator_uniqueness_across_rapid_invocations(self) -> None:
        parent_branch = "I-1794182541-unique-plan-and-execution-ids/_"
        count = 100
        disambiguators = [build_stage_disambiguator(parent_branch) for _ in range(count)]

        assert len(set(disambiguators)) == count
        for dis in disambiguators:
            assert re.fullmatch(r"^[0-9a-f]{8}$", dis), f"Invalid disambiguator format: {dis}"

    def test_disambiguator_uniqueness_across_different_branches(self) -> None:
        dis1 = build_stage_disambiguator("I-100-alpha/_")
        dis2 = build_stage_disambiguator("I-200-beta/_")
        assert dis1 != dis2

    def test_stage_id_builders_structure(self) -> None:
        plan_id = build_plan_id(
            1794182557,
            "I-1794182541-unique-plan-and-execution-ids/_",
            "antigravity-agent",
            "gemini-3.8-flash-medium",
        )
        assert plan_id == "P-1794182557-ANA-G3.8FM"

        exec_id = build_execution_id(
            1794182857,
            "I-1794182541-unique-plan-and-execution-ids/P-1794182557-ANA-G3.8FM/_",
            "antigravity-agent",
            "gemini-3.8-flash-medium",
        )
        assert exec_id == "E-1794182857-ANA-G3.8FM"

    def test_flow_branch_discovery_suffix_matching(self) -> None:
        agent = "antigravity-agent"
        model = "gemini-3.8-flash-medium"
        preferred_suffix = "-ANA-G3.8FM"

        plan_id = build_plan_id(1234567890, "I-123/_", agent, model)
        branch = f"I-123/{plan_id}/_"
        assert branch.removesuffix("/_").endswith(preferred_suffix)

        other_branch = "I-123/P-1234567890-CLA-CO5.5/_"
        assert not other_branch.removesuffix("/_").endswith(preferred_suffix)

    def test_partial_branch_regex_matching(self) -> None:
        branch = "I-123/P-456-dis1-agent-model/E-1794182857-12345678-antigravity-agent-gemini-3.8-flash-medium/_"
        match = re.search(r"/E-(\d+)-[^/]+/_$", branch)
        assert match is not None
        assert match.group(1) == "1794182857"

    def test_ledger_unique_ids_validation_success(self) -> None:
        records = [
            {"plan_id": "P-1", "intent_branch": "I-100/_"},
            {"plan_id": "P-2", "intent_branch": "I-200/_"},
            {"plan_id": "P-3", "intent_branch": "I-100/_"},
        ]
        validate_ledger_unique_ids(records, id_key="plan_id", parent_key="intent_branch")

    def test_ledger_unique_ids_validation_repeated_intent_and_plan_pair_rejected(self) -> None:
        records = [
            {"plan_id": "P-duplicate", "intent_branch": "I-100/_", "status": "proposed"},
            {"plan_id": "P-duplicate", "intent_branch": "I-100/_", "status": "approved"},
        ]
        with pytest.raises(ValueError) as ctx:
            validate_ledger_unique_ids(records, id_key="plan_id", parent_key="intent_branch")
        assert "Duplicate plan_id 'P-duplicate' recorded twice for the same intent" in str(ctx.value)

    def test_ledger_unique_ids_same_plan_id_under_two_intents_permitted(self) -> None:
        records = [
            {"plan_id": "P-1794567531-CLA-CS5.5", "intent_branch": "I-1794567515-alpha/_"},
            {"plan_id": "P-1794567531-CLA-CS5.5", "intent_branch": "I-1794567515-beta/_"},
            {"plan_id": "P-1794567531-CLA-CS5.5", "intent_branch": "I-1794567515-alpha--1-child/_"},
        ]
        validate_ledger_unique_ids(records, id_key="plan_id", parent_key="intent_branch")

    def test_ledger_unique_ids_validation_superseding_row_permitted(self) -> None:
        records = [
            {"plan_id": "P-1", "intent_branch": "I-100/_", "status": "proposed"},
            {"plan_id": "P-1", "intent_branch": "I-100/_", "status": "approved", "ledger_revision": 2},
        ]
        validate_ledger_unique_ids(records, id_key="plan_id", parent_key="intent_branch")

    def test_extract_parent_ref_plan_branch_collision_detection(self) -> None:
        rec1 = {
            "execution_id": "E-colliding",
            "plan_branch": "I-100/P-plan-1/_",
        }
        rec2 = {
            "execution_id": "E-colliding",
            "plan_branch": "I-100/P-plan-2/_",
        }

        ref1 = _extract_parent_ref(rec1, "plan_branch")
        ref2 = _extract_parent_ref(rec2, "plan_branch")
        assert ref1 != ref2
        assert ref1 == "I-100/P-plan-1"
        assert ref2 == "I-100/P-plan-2"
        assert _extract_parent_ref({"plan_branch": "I-100/P-plan-1/E-colliding/_"}, "plan_branch") == ref1
        assert _extract_parent_ref({"intent_branch": "I-1-a/P-2-b--1-child/_"}, "intent_branch") == (
            "I-1-a/P-2-b--1-child"
        )

        validate_ledger_unique_ids([rec1, rec2], id_key="execution_id", parent_key="plan_branch")

    def test_extract_parent_ref_falls_back_to_plan_id_and_intent_id(self) -> None:
        rec_plan = {"plan_id": "P-12345"}
        assert _extract_parent_ref(rec_plan, "plan_branch") == "P-12345"

        rec_intent = {"intent_id": "I-67890"}
        assert _extract_parent_ref(rec_intent, "intent_branch") == "I-67890"

    def test_validate_ledger_file_unique_ids_checks_contents_and_ignores_missing_files(self, tmp_path: Path) -> None:
        validate_ledger_file_unique_ids("/non/existent/path/ledger.jsonl")

        ledger_file = tmp_path / "test_ledger.jsonl"
        ledger_file.write_text(
            json.dumps({"plan_id": "P-1", "intent_branch": "I-100/_"})
            + "\n"
            + json.dumps({"plan_id": "P-1", "intent_branch": "I-100/_"})
            + "\n"
        )
        with pytest.raises(ValueError):
            validate_ledger_file_unique_ids(str(ledger_file), id_key="plan_id", parent_key="intent_branch")

    def test_validate_stage_ledger_success_and_collision(self, tmp_path: Path) -> None:
        validate_stage_ledger("/non/existent/path", "plan")
        validate_stage_ledger("/non/existent/path", "execute")

        ledger_dir = tmp_path / "holon-knowledge" / "ledger"
        ledger_dir.mkdir(parents=True, exist_ok=True)

        plans_file = ledger_dir / "plans.jsonl"
        plans_file.write_text(
            json.dumps({"plan_id": "P-1", "intent_branch": "I-100/_"})
            + "\n"
            + json.dumps({"plan_id": "P-2", "intent_branch": "I-200/_"})
            + "\n"
        )
        validate_stage_ledger(str(tmp_path), "plan")

        plans_file.write_text(
            json.dumps({"plan_id": "P-dup", "intent_branch": "I-100/_"})
            + "\n"
            + json.dumps({"plan_id": "P-dup", "intent_branch": "I-100/_"})
            + "\n"
        )
        with pytest.raises(ValueError):
            validate_stage_ledger(str(tmp_path), "plan")

        execs_file = ledger_dir / "executions.jsonl"
        execs_file.write_text(
            json.dumps({"execution_id": "E-1", "plan_branch": "I-100/P-1/_"})
            + "\n"
            + json.dumps({"execution_id": "E-2", "plan_branch": "I-100/P-2/_"})
            + "\n"
        )
        validate_stage_ledger(str(tmp_path), "execute")

        execs_file.write_text(
            json.dumps({"execution_id": "E-dup", "plan_branch": "I-100/P-1/_"})
            + "\n"
            + json.dumps({"execution_id": "E-dup", "plan_branch": "I-100/P-2/_"})
            + "\n"
        )
        validate_stage_ledger(str(tmp_path), "execute")
