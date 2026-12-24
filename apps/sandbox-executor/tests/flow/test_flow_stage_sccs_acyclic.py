from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow import FlowContext, FlowStage, PipelineEngine, StageResult, StageStatus
from sandbox_executor.flow.child_progress import PENDING, PROGRESS_KEY
from sandbox_executor.flow.github.merge import MergeResult
from sandbox_executor.flow.stage_status import REVIEW_BOUNDARY_STATUSES
from sandbox_executor.flow.stages import (
    branch_checkout,
    calibrate,
    children,
    decomposition,
    decomposition_summary,
    review,
)

from tests.flow.decomposition_fakes import UNSYNCED_GATE

SRC_ROOT = Path(__file__).resolve().parents[2] / "src" / "sandbox_executor"

REVIEW_CALIBRATE_MODULES = {
    "sandbox_executor.flow.calibrate_rerun",
    "sandbox_executor.flow.review.loop",
    "sandbox_executor.flow.review.loop_finalize",
    "sandbox_executor.flow.stages.calibrate",
    "sandbox_executor.flow.stages.review",
    "sandbox_executor.flow.stages.branch_checkout",
}

PIPELINE_CHILDREN_MODULES = {
    "sandbox_executor.flow.pipeline",
    "sandbox_executor.flow.stages.children",
    "sandbox_executor.flow.stages.decomposition",
    "sandbox_executor.flow.stages.decomposition_summary",
    "sandbox_executor.flow.stages.execute",
}


def _module_path(module_name: str) -> Path:
    rel = module_name.removeprefix("sandbox_executor.").replace(".", "/")
    candidate = SRC_ROOT / f"{rel}.py"
    return candidate if candidate.exists() else SRC_ROOT / rel / "__init__.py"


def _resolve_import_from(module_name: str, node: ast.ImportFrom) -> set[str]:
    if node.level:
        parts = module_name.split(".")[: -node.level]
        base = ".".join([*parts, *([node.module] if node.module else [])])
    else:
        base = node.module or ""
    targets = {base} if base else set()
    for alias in node.names:
        if alias.name != "*":
            targets.add(f"{base}.{alias.name}" if base else alias.name)
    return targets


def _ast_imports(module_name: str) -> set[str]:
    tree = ast.parse(_module_path(module_name).read_text(encoding="utf-8"))
    imports: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imports.update(_resolve_import_from(module_name, node))
    return imports


def _postorder(node: str, graph: dict[str, set[str]], visited: set[str], order: list[str]) -> None:
    visited.add(node)
    for nxt in sorted(graph.get(node, ())):
        if nxt not in visited:
            _postorder(nxt, graph, visited, order)
    order.append(node)


def _collect_component(node: str, reverse: dict[str, set[str]], visited: set[str], comp: set[str]) -> None:
    visited.add(node)
    comp.add(node)
    for nxt in sorted(reverse.get(node, ())):
        if nxt not in visited:
            _collect_component(nxt, reverse, visited, comp)


def _non_trivial_sccs(modules: set[str]) -> list[set[str]]:
    graph = {mod: _ast_imports(mod) & modules for mod in modules}
    reverse: dict[str, set[str]] = {mod: set() for mod in modules}
    for src, targets in graph.items():
        for dst in targets:
            reverse[dst].add(src)
    visited: set[str] = set()
    order: list[str] = []
    for mod in sorted(modules):
        if mod not in visited:
            _postorder(mod, graph, visited, order)
    visited.clear()
    sccs: list[set[str]] = []
    for mod in reversed(order):
        if mod not in visited:
            comp: set[str] = set()
            _collect_component(mod, reverse, visited, comp)
            if len(comp) >= 2:
                sccs.append(comp)
    return sccs


def _child_success_results(child: FlowContext) -> dict[str, StageResult]:
    child.execution_branch = "I-child/P-child/E-child/_"
    return {
        FlowStage.REVIEW.value: StageResult(
            stage=FlowStage.REVIEW,
            status=next(iter(REVIEW_BOUNDARY_STATUSES)),
            payload={"consensus": {"approved": True}, "pr": {"pr_number": 42, "pr_url": "https://example/pull/42"}},
        ),
        FlowStage.CALIBRATE.value: StageResult(stage=FlowStage.CALIBRATE, status=StageStatus.SUCCESS),
    }


def _make_parent_payload() -> dict[str, Any]:
    return {
        "decomposed": True,
        "plan_branch": "I-parent/P-parent/_",
        "sub_intents": [{"slug": "child-one", "description": "Child one", "goal": "Goal one"}],
        "children": [],
        PROGRESS_KEY: [
            {
                "index": 1,
                "slug": "child-one",
                "intent_branch": "I-parent/P-parent--child-one/_",
                "status": PENDING,
            }
        ],
    }


def test_review_calibrate_module_set_is_acyclic() -> None:
    assert _non_trivial_sccs(REVIEW_CALIBRATE_MODULES) == []


def test_branch_checkout_is_leaf_and_reexported_on_review_and_calibrate() -> None:
    imports = _ast_imports("sandbox_executor.flow.stages.branch_checkout")
    assert "sandbox_executor.flow.stages.review" not in imports
    assert "sandbox_executor.flow.stages.calibrate" not in imports
    assert review._checkout_execution_branch is branch_checkout._checkout_execution_branch
    assert calibrate._checkout_execution_branch is branch_checkout._checkout_execution_branch


def test_pipeline_children_module_set_is_acyclic() -> None:
    assert _non_trivial_sccs(PIPELINE_CHILDREN_MODULES) == []


def test_children_has_no_pipeline_import() -> None:
    imports = _ast_imports("sandbox_executor.flow.stages.children")
    assert "sandbox_executor.flow.pipeline" not in imports


def test_decomposition_statically_exports_format_decomposition_summary() -> None:
    imports = _ast_imports("sandbox_executor.flow.stages.decomposition")
    assert "sandbox_executor.flow.stages.decomposition_summary" in imports
    assert "sandbox_executor.flow.stages.decomposition_summary.format_decomposition_summary" in imports
    assert "format_decomposition_summary" in decomposition.__all__
    assert decomposition.format_decomposition_summary is decomposition_summary.format_decomposition_summary


def test_run_children_and_resume_children_use_injected_runner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(children, "reconcile_with_origin", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(children, "_fetch_refspecs_error", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(children, "save_checkpoint", lambda *_args, **_kwargs: "")
    monkeypatch.setattr(children, "_sync_and_retest_child", lambda *_args: UNSYNCED_GATE)
    monkeypatch.setattr(
        children,
        "merge_child_pr",
        lambda *_args, **_kwargs: MergeResult(merged=True, merge_commit="abc1234", reason=""),
    )
    integrated = StageResult(stage=FlowStage.EXECUTE, status=StageStatus.SUCCESS, payload={"integrated": True})
    monkeypatch.setattr(children, "integrate_children", lambda *_args, **_kwargs: integrated)

    calls: list[tuple[FlowContext, FlowStage | None]] = []

    def fake_runner(child: FlowContext, from_stage: FlowStage | None) -> dict[str, StageResult]:
        calls.append((child, from_stage))
        return _child_success_results(child)

    def _fail_pipeline_run(_self: PipelineEngine) -> dict[str, StageResult]:
        raise AssertionError("PipelineEngine must not run")

    monkeypatch.setattr(PipelineEngine, "run", _fail_pipeline_run)

    context = FlowContext(repo_dir=str(tmp_path), intent_data={"slug": "parent", "target_branch": "main"})
    result = children.run_children(context, "2026-12-03T00:00:00Z", _make_parent_payload(), run_child=fake_runner)
    assert result is integrated
    assert len(calls) == 1
    assert calls[0][1] is None

    previous = StageResult(stage=FlowStage.EXECUTE, status=StageStatus.FAILED, payload=_make_parent_payload())
    resumed = children.resume_children(context, previous, run_child=fake_runner)
    assert resumed is integrated
    assert len(calls) == 2
    assert calls[1][1] is None


def test_resolve_child_pipeline_runner_raises_when_unregistered(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(children, "_default_child_pipeline_runner", None)
    with pytest.raises(RuntimeError, match="No ChildPipelineRunner configured"):
        children._resolve_child_pipeline_runner(None)


def test_pipeline_registers_default_runner_and_preserves_pipeline_engine_run_patch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert children._default_child_pipeline_runner is not None
    child = FlowContext(repo_dir=str(tmp_path), intent_data={"slug": "child", "target_branch": "main"})
    expected = {FlowStage.EXECUTE.value: StageResult(stage=FlowStage.EXECUTE, status=StageStatus.SUCCESS)}
    run_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def _fake_run(_self: PipelineEngine, *args: Any, **kwargs: Any) -> dict[str, StageResult]:
        run_calls.append((args, kwargs))
        return expected

    monkeypatch.setattr(PipelineEngine, "run", _fake_run)
    result = children._resolve_child_pipeline_runner(None)(child, FlowStage.EXECUTE)
    assert result is expected
    assert run_calls == [((), {})]
