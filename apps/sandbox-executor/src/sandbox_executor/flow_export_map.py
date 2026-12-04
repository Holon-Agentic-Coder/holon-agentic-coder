from __future__ import annotations

import argparse
import ast
import json
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

FLOW_PACKAGE = "sandbox_executor.flow"
FLOW_DIR = Path(__file__).with_name("flow")
ARTIFACT_NAME = "lazy_exports.json"
LOADER_MODULE = "lazy_exports"
WRITE_COMMAND = "uv run python -m sandbox_executor.flow_export_map --write"

# why: these names cannot be derived (underscored, imported by their owner, or defined in two modules) yet callers
# reach them through the package, so their owner is pinned here
EXTRA_EXPORTS: dict[str, str] = {
    "sandbox_executor.entrypoint.planner": "parse_metrics",
    "sandbox_executor.flow.calibrate_rebuild": "is_calibration_commit is_calibration_path",
    "sandbox_executor.flow.calibrate_sync": "CalibrationSyncError",
    "sandbox_executor.flow.checkpoint": "MigrationTransform _migrate_v0_to_v1",
    "sandbox_executor.flow.child_progress": "_child_intent_branch _sub_intent_depth",
    "sandbox_executor.flow.conflict_resolver_tiers": "next_tier tier_ladder",
    "sandbox_executor.flow.context": "StageStatus _SUMMARY_STATUS_WORDS _support_legacy_repo_dir",
    "sandbox_executor.flow.dispatch": (
        "_dispatch_role _get_dispatcher _stage_failure _test_evidence recorded_test_pass_rate"
    ),
    "sandbox_executor.flow.git_refs": (
        "EXECUTOR_GIT_ENV _append_ledger_row _append_superseding_execution_row _discover_child_branch "
        "_execution_effective_diff _execution_parent_plan_branch _fetch_branch_prefix _fetch_branch_prefix_error "
        "_fetch_refspecs_error _git_show_text _has_origin_remote _latest_execution_summary _list_child_branches "
        "_origin_has_branch _read_ledger_rows _resolve_branch_ref _resolve_review_commit _snapshot_child_branches "
        "_sync_local_execution_refs _track_local_branch"
    ),
    "sandbox_executor.flow.github.approval_invalidation": "MARKER_PREFIX MAX_COMMENT_CHARS",
    "sandbox_executor.flow.github.ci": "_wait_for_ci_registration",
    "sandbox_executor.flow.github.ci_final_head": "MAX_REASON_CHARS",
    "sandbox_executor.flow.github.ci_head_checks": "FAILED PENDING",
    "sandbox_executor.flow.github.ci_policy": "_ci_green _extract_failed_ci_check_names",
    "sandbox_executor.flow.github.pr": "_resolve_commit_ref",
    "sandbox_executor.flow.github.token_scopes": "resolve_github_token",
    "sandbox_executor.flow.ledger_interleave": "LEDGER_DIR_PREFIX",
    "sandbox_executor.flow.ledger_reconcile": (
        "ConflictResolutionError LEDGER_REL_PATHS PrefixSide _CONFLICT_MARKERS _SECTION_AFTER_MARKER "
        "_has_conflict_marker_lines _ledgers_with_conflict_markers _resolve_conflicting_ledger "
        "_resolve_ledger_under_lock _split_conflict_sides _write_resolved_ledger extract_valid_ledger_rows "
        "reconcile_jsonl_ledger_conflict reconcile_ledger_file resolve_append_only_conflict"
    ),
    "sandbox_executor.flow.ledger_warning": "_warn_ledger_failure",
    "sandbox_executor.flow.review.adjudication": "_augment_pr_text_with_rejected _filter_adjudicated_findings",
    "sandbox_executor.flow.review.ci_noise_rerun": "RERUN_START_POLL_SECONDS",
    "sandbox_executor.flow.review.ensemble": (
        "_ENGINE_PASSES_PER_DISPATCH _dispatch_review_ensemble _ensemble_iteration _resolve_reviewed_target "
        "_review_base_ref _semantic_pr_text"
    ),
    "sandbox_executor.flow.review.loop": "_loop_status _review_window _reviewers_objected _run_engine_review_loop",
    "sandbox_executor.flow.review.records": (
        "_SEVERITY_RANK _attach_transported_detail _bounded_error_context _posting_failure_context "
        "_record_infrastructure_findings _record_reviewer_rows _refused_review_result _review_row "
        "_reviewer_finding_ids _reviewer_summary _worst_severity"
    ),
    "sandbox_executor.flow.review.resolver": (
        "ResolverInput ResolverOutcome _dispatch_review_resolver _invoke_resolver_pass _lookup_introducing_action_id"
    ),
    "sandbox_executor.flow.stage_conflicts": "ConflictDetection",
    "sandbox_executor.flow.stages.calibrate": "_commit_stage5_promoted_artifacts _commit_stage5_reconciliation",
    "sandbox_executor.flow.stages.children": "_PR_URL_RE _child_context _child_review_pr",
    "sandbox_executor.flow.stages.decomposition": "_run_decomposed_plan _sub_intent_depth_error",
    "sandbox_executor.flow.stages.decomposition_summary": "_decomposition_child_lines",
    "sandbox_executor.flow.stages.execute": "_resumable_partial_branch",
    "sandbox_executor.flow.stages.intent": "_reused_intent_conflict",
    "sandbox_executor.flow.stages.plan": "_format_entropy",
    "sandbox_executor.flow.stages.plan_decision": "_backfill_plan_row _over_budget_failure _plan_budget_decision",
    "sandbox_executor.flow.stages.review": "_checkout_execution_branch",
    "sandbox_executor.flow_guard": "SKIP_PUSH_DISPATCH_ERROR",
    "sandbox_executor.git": "run_git",
    "sandbox_executor.redaction": "redact_agent_secrets",
    "sandbox_executor.review_report": "build_pr_review_consensus_report",
}


class ExportMapError(ValueError):
    pass


def module_name_of(path: Path, package_dir: Path, package_name: str) -> str:
    parts = path.relative_to(package_dir).with_suffix("").parts
    return ".".join((package_name, *parts))


def _is_public(name: str) -> bool:
    return not name.startswith("_")


def _defined_name(node: ast.stmt) -> str | None:
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return node.name
    return None


def _constant_names(node: ast.stmt) -> list[str]:
    if isinstance(node, ast.Assign):
        targets = node.targets
    elif isinstance(node, ast.AnnAssign):
        targets = [node.target]
    else:
        return []
    return [target.id for target in targets if isinstance(target, ast.Name) and target.id.isupper()]


def public_names_defined_in(tree: ast.Module) -> set[str]:
    names: set[str] = set()
    for node in tree.body:
        defined = _defined_name(node)
        names.update([defined] if defined else _constant_names(node))
    return {name for name in names if _is_public(name)}


def submodule_names(package_dir: Path) -> set[str]:
    modules = {path.stem for path in package_dir.glob("*.py")}
    packages = {path.name for path in package_dir.iterdir() if (path / "__init__.py").is_file()}
    return modules | packages


def _scanned_modules(package_dir: Path) -> list[Path]:
    loader = package_dir / f"{LOADER_MODULE}.py"
    return [path for path in sorted(package_dir.rglob("*.py")) if path.name != "__init__.py" and path != loader]


def _owners_by_name(package_dir: Path, package_name: str) -> dict[str, list[str]]:
    owners: dict[str, list[str]] = {}
    for path in _scanned_modules(package_dir):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        module = module_name_of(path, package_dir, package_name)
        for name in public_names_defined_in(tree):
            owners.setdefault(name, []).append(module)
    return owners


def _pinned_names(extras: Mapping[str, str]) -> set[str]:
    return {name for names in extras.values() for name in names.split()}


def _ambiguity_report(ambiguous: Mapping[str, list[str]]) -> str:
    lines = [f"{name} is defined in {' and '.join(sorted(modules))}" for name, modules in sorted(ambiguous.items())]
    return "; ".join(lines) + "; pin each owner in EXTRA_EXPORTS"


def derive_exports(package_dir: Path, package_name: str, extras: Mapping[str, str]) -> dict[str, list[str]]:
    excluded = _pinned_names(extras) | submodule_names(package_dir)
    owners = _owners_by_name(package_dir, package_name)
    candidates = {name: modules for name, modules in owners.items() if name not in excluded}
    ambiguous = {name: modules for name, modules in candidates.items() if len(modules) > 1}
    if ambiguous:
        raise ExportMapError(_ambiguity_report(ambiguous))
    derived: dict[str, list[str]] = {}
    for name, (module,) in candidates.items():
        derived.setdefault(module, []).append(name)
    return {module: sorted(names) for module, names in derived.items()}


def merge_exports(derived: Mapping[str, list[str]], extras: Mapping[str, str]) -> dict[str, list[str]]:
    merged = {module: set(names) for module, names in derived.items()}
    for module, names in extras.items():
        merged.setdefault(module, set()).update(names.split())
    return {module: sorted(names) for module, names in merged.items()}


def render_exports(mapping: Mapping[str, list[str]]) -> str:
    ordered = {module: sorted(names) for module, names in mapping.items()}
    return json.dumps(ordered, indent=2, sort_keys=True) + "\n"


def build_export_map(
    package_dir: Path = FLOW_DIR, package_name: str = FLOW_PACKAGE, extras: Mapping[str, str] = EXTRA_EXPORTS
) -> str:
    return render_exports(merge_exports(derive_exports(package_dir, package_name, extras), extras))


def _artifact_is_current(artifact: Path, rendered: str) -> bool:
    return artifact.is_file() and artifact.read_bytes() == rendered.encode("utf-8")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sandbox_executor.flow_export_map")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true")
    mode.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)
    artifact = FLOW_DIR / ARTIFACT_NAME
    rendered = build_export_map(FLOW_DIR)
    if args.write:
        artifact.write_text(rendered, encoding="utf-8")
        return 0
    if _artifact_is_current(artifact, rendered):
        return 0
    print(f"{artifact} is out of date with the flow modules; run: {WRITE_COMMAND}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
