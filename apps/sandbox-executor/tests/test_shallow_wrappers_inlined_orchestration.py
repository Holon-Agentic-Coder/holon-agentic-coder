from __future__ import annotations

import ast
from pathlib import Path

import pytest

from scripts import check_shallow_wrappers

REPO_ROOT = Path(__file__).resolve().parents[3]
ORCHESTRATION = REPO_ROOT / "apps" / "sandbox-executor" / "src" / "sandbox_executor" / "orchestration"

REMOVED_WRAPPERS_BY_MODULE: dict[str, frozenset[str]] = {
    "event_hub.py": frozenset({"_is_int", "request_stop", "wait_until_stopped"}),
    "event_hub_client.py": frozenset(
        {"_hub", "_is_int", "get_board", "get_health", "shutdown", "unwatch", "update_board", "watch"}
    ),
    "event_hub_store.py": frozenset({"_checks_are_settled", "utc_now_iso"}),
    "event_hub_webhook.py": frozenset({"_first_int", "_first_str", "_forwarder", "_reject_method"}),
    "flow_exit.py": frozenset({"classify_finished_flow"}),
    "flow_supervision.py": frozenset({"to_dict"}),
    "issue_coverage.py": frozenset({"_is_strict_int"}),
    "launch_ledger.py": frozenset(
        {"record_busy", "record_card_move", "record_idle", "record_launch", "record_park_notification"}
    ),
    "metrics_summary.py": frozenset({"_card_key", "_int_counter_sum", "_slot_key", "_within_window"}),
    "slot_card_launcher.py": frozenset({"_spawn_flow", "launches_card"}),
    "slot_card_parking.py": frozenset({"state_for"}),
    "slot_gate.py": frozenset({"closed_slot_ids", "is_all_closed", "reopen_all_slots"}),
    "slot_job_queue.py": frozenset({"_spawn_child", "safe_token"}),
    "slot_keeper.py": frozenset({"_outcome"}),
    "slot_lifecycle.py": frozenset({"diagnose_halt"}),
    "slot_orchestrator.py": frozenset({"_grace_wait"}),
    "slot_post_merge.py": frozenset({"_record"}),
    "slot_readiness_check.py": frozenset({"_one_line", "run_command"}),
    "slot_stage_budgets.py": frozenset({"_card_id_of", "_iso_utc", "is_parked", "resume"}),
    "slot_stage_runner.py": frozenset(
        {
            "_intent_unchanged_since",
            "_refusal_still_fresh",
            "card_stages_for",
            "diagnose",
            "intent_files",
            "rows",
            "verified_exit",
            "verify",
        }
    ),
    "slot_superseded.py": frozenset({"notify", "park_card", "run"}),
    "slot_table.py": frozenset({"enabled_rows"}),
    "stage_metrics.py": frozenset({"_int_counter_sum"}),
    "static_launch_check.py": frozenset({"_is_self_explaining_code_goal", "_normalise_path"}),
    "superseded_pr_gh.py": frozenset({"_close", "_comment_on", "run_gh", "run_git"}),
    "token_telemetry.py": frozenset({"_first_int"}),
    "work_queue.py": frozenset({"_has_open_pr_overlap", "_pick_rank", "order_entries"}),
}

_FLOW_HUB_PROTOCOL = (
    "structural protocol called by flow/, which must not import the orchestration HubEndpoint constants"
)

JUSTIFIED_SEAMS_BY_MODULE: dict[str, dict[str, str]] = {
    "event_hub_client.py": {"get_pr": _FLOW_HUB_PROTOCOL, "list_open_prs": _FLOW_HUB_PROTOCOL},
}


def defined_function_names(module_file: Path) -> set[str]:
    tree = ast.parse(module_file.read_text(encoding="utf-8"), filename=str(module_file))
    return {node.name for node in ast.walk(tree) if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)}


@pytest.mark.parametrize("module_name", sorted(REMOVED_WRAPPERS_BY_MODULE))
def test_inlined_wrapper_is_not_redefined(module_name: str) -> None:
    names = defined_function_names(ORCHESTRATION / module_name)
    assert names.isdisjoint(REMOVED_WRAPPERS_BY_MODULE[module_name])


def test_orchestration_shallow_wrappers_are_exactly_the_justified_seams() -> None:
    module_files = sorted(ORCHESTRATION.glob("*.py"))
    assert module_files
    found = {
        (path.name, finding.name)
        for path in module_files
        for finding in check_shallow_wrappers.scan_file(path, ORCHESTRATION)[1]
    }
    justified = {(module, name) for module, names in JUSTIFIED_SEAMS_BY_MODULE.items() for name in names}
    assert found == justified


def test_guard_detects_a_reintroduced_shallow_wrapper(tmp_path: Path) -> None:
    module = tmp_path / "reintroduced.py"
    module.write_text("def forward(value):\n    return delegate(value)\n", encoding="utf-8")
    _, findings = check_shallow_wrappers.scan_file(module, tmp_path)
    assert [finding.name for finding in findings] == ["forward"]
