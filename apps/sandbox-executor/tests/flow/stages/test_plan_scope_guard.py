from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import sandbox_executor.flow.admission as admission
from sandbox_executor.flow import FlowStage, PipelineEngine, StageStatus, run_intent_stage, run_plan_stage
from sandbox_executor.flow.stages.plan_resume import _intent_scope_mismatch
from sandbox_executor.flow.stages.plan_scope_exclusion import _excluded_path_refusals
from sandbox_executor.flow.stages.plan_scope_guard import (
    _PLAN_SCOPE_MISMATCH,
    PLAN_SCOPE_VIOLATION,
    PLAN_TOUCH_SET_MISSING,
    _is_provenance_path,
    _missing_touch_set_failure_message,
    _missing_touch_set_reason,
    _out_of_scope_touch_set_paths,
    _plan_scope_failure_message,
    _scope_drift,
)
from sandbox_executor.intent_assumption_rules import default_assumptions_fields
from sandbox_executor.touch_set import TouchSet, TouchSetEntry, parse_touch_set_section
from sandbox_executor.touch_set_overlap import declared_overlap, expand_entry

from tests.flow.helpers import FakeRoleAgents, _dispatch_context, _git


class ScopedPlanRoleAgents(FakeRoleAgents):
    def __init__(
        self,
        root: Path,
        origin: Path,
        plan_extra_markdown: str = "",
        plan_row_extra: dict[str, Any] | None = None,
        omit_touch_set: bool = False,
    ):
        super().__init__(root, origin)
        self.plan_extra_markdown = plan_extra_markdown
        self.plan_row_extra = plan_row_extra or {}
        self.omit_touch_set = omit_touch_set

    def _plan_markdown(self, base_content: str) -> str:
        content = base_content
        if self.omit_touch_set or "## touch set" in self.plan_extra_markdown.lower():
            content = content.replace("\n## Touch Set\n\n- `src/app.py`\n", "\n")
        if self.plan_extra_markdown:
            content = content + "\n" + self.plan_extra_markdown
        return content

    def _plan(self, work: Path, args: list[str], kwargs: dict[str, Any]) -> int:
        exit_code = super()._plan(work, args, kwargs)
        if not self.plan_extra_markdown and not self.omit_touch_set:
            return exit_code
        plan_files = sorted((work / "plans").glob("P-*.md"))
        plan_path = plan_files[-1]
        plan_path.write_text(self._plan_markdown(plan_path.read_text(encoding="utf-8")), encoding="utf-8")
        self._commit(work, "plan: update touch set section")
        return exit_code

    def _recorded(self, work: Path, row: dict[str, Any], plan_content: str) -> dict[str, Any]:
        final_content = self._plan_markdown(plan_content)
        updated = super()._recorded(work, row, final_content)
        if self.omit_touch_set or self.plan_extra_markdown:
            parsed = parse_touch_set_section(final_content)
            updated["touch_set"] = parsed.to_row() if parsed is not None else None
        return {**updated, **self.plan_row_extra}


def _plan_with_touch_set(*paths: str, extra_section: str = "") -> str:
    bullets = "\n".join(f"- `{path}`" for path in paths)
    body = f"# Plan\n\n## Touch Set\n\n{bullets}\n"
    if extra_section:
        body += f"\n{extra_section}\n"
    return body


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("plans/P-1.md", True),
        ("executions/E-1.md", True),
        ("holon-knowledge/ledger/plans.jsonl", True),
        ("intents/I-1.json", True),
        ("intents", True),
        ("./plans/nested/P-2.md", True),
        ("src/app.py", False),
        ("intent_helpers.py", False),
    ],
)
def test_is_provenance_path_matches_only_provenance_prefixes(path: str, expected: bool):
    assert _is_provenance_path(path) is expected


def test_in_scope_exact_dot_slash_and_new_markers_pass():
    intent = {"scope": ["src/app.py", "new: src/helper.py", "tests/test_app.py (new)"]}
    plan = _plan_with_touch_set("./src/app.py", "src/helper.py", "tests/test_app.py")
    assert _out_of_scope_touch_set_paths(intent, plan) == []


def test_provenance_paths_pass_even_when_absent_from_intent_scope():
    intent = {"scope": ["src/app.py"]}
    plan = _plan_with_touch_set(
        "src/app.py",
        "plans/P-1.md",
        "executions/E-1.md",
        "holon-knowledge/ledger/plans.jsonl",
        "intents/I-1.json",
    )
    assert _out_of_scope_touch_set_paths(intent, plan) == []


@pytest.mark.parametrize("broad_entry", ["src/", "src/*.py", "src/**"])
def test_broad_touch_set_entries_fail_against_narrow_intent_scope(broad_entry: str):
    intent = {"scope": ["src/app.py"]}
    plan = _plan_with_touch_set("src/app.py", broad_entry)
    assert _out_of_scope_touch_set_paths(intent, plan) == [broad_entry]


@pytest.mark.parametrize("intent_data", [None, {}, {"scope": []}, {"scope": ["   "]}])
def test_missing_or_empty_intent_scope_is_unconstrained(intent_data: dict[str, Any] | None):
    plan = _plan_with_touch_set("src/app.py", "src/other.py")
    assert _out_of_scope_touch_set_paths(intent_data, plan) == []


@pytest.mark.parametrize("scope_value", ["src/app.py", ("src/app.py",)])
def test_string_and_tuple_intent_scope_are_enforced(scope_value: str | tuple[str, ...]):
    plan = _plan_with_touch_set("src/app.py", "src/other.py")
    assert _out_of_scope_touch_set_paths({"scope": scope_value}, plan) == ["src/other.py"]


def test_explicit_expansions_on_intent_data_plan_row_and_markdown_allow_expanded_paths():
    plan = _plan_with_touch_set(
        "src/app.py",
        "src/from_intent_single.py",
        "src/from_intent_list.py",
        "src/from_plan_row.py",
        "src/from_markdown.py",
        "src/unrecorded.py",
        extra_section=("## Scope Expansion\n\n- `src/from_markdown.py` — needed for shared helper\n- none\n"),
    )
    intent = {
        "scope": ["src/app.py"],
        "scope_expansion": "src/from_intent_single.py",
        "scope_expansions": [{"path": "src/from_intent_list.py"}],
    }
    plan_row = {"scope_expansion": [{"paths": ["src/from_plan_row.py"]}]}
    assert _out_of_scope_touch_set_paths(intent, plan, plan_row) == ["src/unrecorded.py"]


def test_placeholder_and_fenced_scope_expansion_sections_grant_no_expansion():
    extra = "```markdown\n## Scope Expansion\n\n- `src/fenced.py`\n```\n\n## Scope Expansions\n\n- none\n- N/A\n"
    plan = _plan_with_touch_set("src/app.py", "src/fenced.py", extra_section=extra)
    assert _out_of_scope_touch_set_paths({"scope": ["src/app.py"]}, plan) == ["src/fenced.py"]


def test_out_of_scope_paths_in_plan_row_touch_set_are_caught_even_when_omitted_from_markdown():
    intent = {"scope": ["src/app.py"]}
    plan_row = {"touch_set": [{"path": "src/app.py"}, {"path": "src/hub.py"}, {"path": "intents/I-1.json"}]}
    assert _out_of_scope_touch_set_paths(intent, "# Plan without touch set\n", plan_row) == ["src/hub.py"]


@pytest.mark.parametrize("list_name", ["out_of_scope", "reserved"])
def test_an_excluded_touch_set_path_is_refused_even_when_listed_as_a_scope_expansion(list_name: str):
    intent = {"scope": ["src/app.py"], list_name: ["lib/"], "scope_expansion": ["lib/helper.py"]}
    plan = _plan_with_touch_set(
        "src/app.py",
        "lib/helper.py",
        "docs/guide.md",
        extra_section="## Scope Expansion\n\n- `lib/helper.py` — the fix needs it\n- `docs/guide.md` — the guide\n",
    )
    assert _out_of_scope_touch_set_paths(intent, plan) == ["lib/helper.py"]


def test_an_excluded_touch_set_path_is_refused_on_a_re_plan_that_follows_a_touch_set_violation():
    recorded = [
        {"path": path, "reason": "execution changed the file outside the plan touch set", "stage": "execute"}
        for path in ("lib/helper.py", "docs/guide.md")
    ]
    intent = {"scope": ["src/app.py"], "reserved": ["lib/helper.py"], "scope_expansion": recorded}
    plan = _plan_with_touch_set("src/app.py", "lib/helper.py", "docs/guide.md")
    assert _out_of_scope_touch_set_paths(intent, plan) == ["lib/helper.py"]


def test_a_path_the_intent_scope_names_is_not_checked_for_exclusion():
    intent = {"scope": ["src/app.py"], "out_of_scope": ["src/"]}
    assert _out_of_scope_touch_set_paths(intent, _plan_with_touch_set("src/app.py")) == []


def test_an_intent_without_scope_still_refuses_an_excluded_touch_set_path():
    plan = _plan_with_touch_set("src/app.py", "lib/helper.py")
    assert _out_of_scope_touch_set_paths({"reserved": ["lib/"]}, plan) == ["lib/helper.py"]


def test_plan_scope_failure_message_names_branch_and_paths():
    msg = _plan_scope_failure_message("I-1/P-1/_", ["src/hub.py", "src/other.py"])
    assert "I-1/P-1/_" in msg
    assert "src/hub.py, src/other.py" in msg
    assert "scope expansion" in msg


def test_pipeline_fails_at_stage2_before_stage3_admission_on_unrecorded_out_of_scope_touch_set(
    flow_repos,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    host, origin = flow_repos
    agents = ScopedPlanRoleAgents(
        tmp_path,
        origin,
        plan_extra_markdown="## Touch Set\n\n- `src/app.py`\n- `src/unplanned_hub.py`\n",
    )
    ctx = _dispatch_context(
        host,
        agents,
        intent_data={
            **default_assumptions_fields(),
            "slug": "scope-guard-fail",
            "goal": "Update app only",
            "scope": ["src/app.py"],
            "labels": ["flow"],
        },
    )
    admission_calls: list[tuple[object, ...]] = []
    monkeypatch.setattr(admission, "check_admission", lambda *args, **_kwargs: admission_calls.append(args))
    results = PipelineEngine(ctx).run()

    plan_result = results["plan"]
    assert plan_result.status == StageStatus.FAILED
    assert plan_result.payload["failure_reason"] == PLAN_SCOPE_VIOLATION
    assert plan_result.payload["out_of_scope_touch_set"] == ["src/unplanned_hub.py"]
    assert ctx.plan_branch is None
    assert "execute" not in results
    assert agents.roles() == ["intent-creator", "planner"]
    assert admission_calls == []


def test_run_plan_stage_passes_with_in_scope_provenance_and_recorded_expansion(flow_repos, tmp_path):
    host, origin = flow_repos
    agents = ScopedPlanRoleAgents(
        tmp_path,
        origin,
        plan_extra_markdown=(
            "## Touch Set\n\n"
            "- `./src/app.py`\n"
            "- `src/new_helper.py`\n"
            "- `src/expanded.py`\n"
            "- `plans/P-1.md`\n"
            "- `executions/E-1.md`\n"
            "- `holon-knowledge/ledger/plans.jsonl`\n"
            "- `intents/I-1.json`\n\n"
            "## Scope Expansion\n\n"
            "- `src/expanded.py` — required by adapter\n"
        ),
    )
    ctx = _dispatch_context(
        host,
        agents,
        intent_data={
            **default_assumptions_fields(),
            "slug": "scope-guard-pass",
            "goal": "Update app and helper",
            "scope": ["src/app.py", "new: src/new_helper.py"],
            "labels": ["flow"],
        },
    )
    assert run_intent_stage(ctx).status == StageStatus.SUCCESS
    result = run_plan_stage(ctx)

    assert result.status == StageStatus.SUCCESS, result.error
    assert ctx.plan_branch is not None


def test_run_plan_stage_fails_when_plan_row_touch_set_exceeds_intent_scope(flow_repos, tmp_path):
    host, origin = flow_repos
    agents = ScopedPlanRoleAgents(
        tmp_path,
        origin,
        plan_row_extra={"touch_set": [{"path": "src/app.py"}, {"path": "src/rogue.py"}]},
    )
    ctx = _dispatch_context(
        host,
        agents,
        intent_data={
            **default_assumptions_fields(),
            "slug": "scope-guard-row-fail",
            "goal": "Update app only",
            "scope": ["src/app.py"],
            "labels": ["flow"],
        },
    )
    assert run_intent_stage(ctx).status == StageStatus.SUCCESS
    result = run_plan_stage(ctx)

    assert result.status == StageStatus.FAILED
    assert result.payload["failure_reason"] == PLAN_SCOPE_VIOLATION
    assert result.payload["out_of_scope_touch_set"] == ["src/rogue.py"]
    assert ctx.plan_branch is None


@pytest.mark.parametrize("recorded_expansion", [[], ["src/rogue.py"]], ids=["first-plan", "listed-expansion"])
def test_run_plan_stage_refuses_an_excluded_touch_set_path_with_the_exclusion_reason(
    flow_repos, tmp_path, recorded_expansion: list[str]
):
    host, origin = flow_repos
    agents = ScopedPlanRoleAgents(
        tmp_path,
        origin,
        plan_row_extra={"touch_set": [{"path": "src/app.py"}, {"path": "src/rogue.py"}]},
    )
    ctx = _dispatch_context(
        host,
        agents,
        intent_data={
            **default_assumptions_fields(),
            "slug": "scope-guard-excluded",
            "goal": "Update app only",
            "scope": ["src/app.py"],
            "reserved": ["src/rogue.py"],
            "scope_expansion": recorded_expansion,
            "labels": ["flow"],
        },
    )
    assert run_intent_stage(ctx).status == StageStatus.SUCCESS
    result = run_plan_stage(ctx)

    assert result.status == StageStatus.FAILED
    assert result.payload["failure_reason"] == PLAN_SCOPE_VIOLATION
    assert result.payload["out_of_scope_touch_set"] == ["src/rogue.py"]
    assert "src/rogue.py matched the intent's reserved list; excluded by the intent" in str(result.error)
    assert "scope_widening" not in result.payload and ctx.intent_data["scope_expansion"] == recorded_expansion


def test_missing_touch_set_reason_detects_missing_and_fenced_only_sections():
    assert _missing_touch_set_reason("# Partial salvaged plan\n") is not None
    fenced_only = "# Plan\n\n```markdown\n## Touch Set\n\n- `src/app.py`\n```\n"
    assert _missing_touch_set_reason(fenced_only) is not None


def test_missing_touch_set_reason_detects_null_plan_row_and_allows_empty_or_none_touch_set():
    valid_plan = _plan_with_touch_set("src/app.py")
    assert _missing_touch_set_reason(valid_plan, {"plan_id": "P-1", "touch_set": None}) is not None
    assert _missing_touch_set_reason(valid_plan, {"plan_id": "P-1"}) is not None
    assert _missing_touch_set_reason(valid_plan, {}) is None
    none_plan = "# Plan\n\n## Touch Set\n\n- none\n"
    assert _missing_touch_set_reason(none_plan, {"plan_id": "P-1", "touch_set": []}) is None


def test_missing_touch_set_failure_message_names_branch_reason_and_none_guidance():
    msg = _missing_touch_set_failure_message("I-1/P-1/_", "lacks a '## Touch Set' section in plan markdown")
    assert "I-1/P-1/_" in msg
    assert "## Touch Set" in msg
    assert "- none" in msg


def test_pipeline_fails_closed_at_stage2_before_stage3_on_missing_touch_set(
    flow_repos,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    host, origin = flow_repos
    agents = ScopedPlanRoleAgents(tmp_path, origin, omit_touch_set=True)
    ctx = _dispatch_context(
        host,
        agents,
        intent_data={
            **default_assumptions_fields(),
            "slug": "missing-touch-set-fail",
            "goal": "Update app only",
            "scope": ["src/app.py"],
            "labels": ["flow"],
        },
    )
    admission_calls: list[tuple[object, ...]] = []
    monkeypatch.setattr(admission, "check_admission", lambda *args, **_kwargs: admission_calls.append(args))
    results = PipelineEngine(ctx).run()

    plan_result = results["plan"]
    assert plan_result.status == StageStatus.FAILED
    assert plan_result.payload["failure_reason"] == PLAN_TOUCH_SET_MISSING
    assert ctx.plan_branch is None
    assert "execute" not in results
    assert agents.roles() == ["intent-creator", "planner"]
    assert admission_calls == []


def test_run_plan_stage_fails_closed_when_plan_row_touch_set_is_null(flow_repos, tmp_path):
    host, origin = flow_repos
    agents = ScopedPlanRoleAgents(tmp_path, origin, plan_row_extra={"touch_set": None})
    ctx = _dispatch_context(host, agents)
    assert run_intent_stage(ctx).status == StageStatus.SUCCESS
    result = run_plan_stage(ctx)

    assert result.status == StageStatus.FAILED
    assert result.payload["failure_reason"] == PLAN_TOUCH_SET_MISSING
    assert ctx.plan_branch is None


def test_run_plan_stage_passes_with_explicit_none_touch_set(flow_repos, tmp_path):
    host, origin = flow_repos
    agents = ScopedPlanRoleAgents(tmp_path, origin, plan_extra_markdown="## Touch Set\n\n- none\n")
    ctx = _dispatch_context(host, agents)
    assert run_intent_stage(ctx).status == StageStatus.SUCCESS
    result = run_plan_stage(ctx)

    assert result.status == StageStatus.SUCCESS, result.error
    assert ctx.plan_branch is not None


def test_scope_drift_canonicalises_order_prefixes_and_new_markers():
    first_raw = ["./src/app.py", "new: src/helper.py", "tests/test_app.py (new)"]
    second_raw = ["tests/test_app.py", "src/app.py", "src/helper.py"]
    canonical = frozenset({"src/app.py", "src/helper.py", "tests/test_app.py"})
    assert _scope_drift(first_raw, second_raw) is None
    assert _scope_drift(first_raw, []) == (canonical, frozenset())
    assert _scope_drift(second_raw, []) == (canonical, frozenset())


def test_intent_scope_mismatch_allows_equivalent_scope_with_scope_expansions(flow_repos, tmp_path):
    host, origin = flow_repos
    agents = FakeRoleAgents(tmp_path, origin)
    ctx = _dispatch_context(
        host,
        agents,
        intent_data={
            **default_assumptions_fields(),
            "slug": "scope-parity-equivalent",
            "goal": "Update app and helper",
            "scope": ["src/app.py", "new: src/helper.py"],
            "labels": ["flow"],
        },
    )
    assert run_intent_stage(ctx).status == StageStatus.SUCCESS
    assert ctx.intent_branch is not None
    intent_prefix = ctx.intent_branch.removesuffix("/_")

    ctx.intent_data["scope"] = ["src/helper.py (new)", "./src/app.py"]
    ctx.intent_data["scope_expansion"] = ["src/expanded.py"]

    assert _intent_scope_mismatch(ctx, intent_prefix) is None


def test_intent_scope_mismatch_reports_narrowed_and_altered_scopes(flow_repos, tmp_path):
    host, origin = flow_repos
    agents = FakeRoleAgents(tmp_path, origin)
    ctx = _dispatch_context(
        host,
        agents,
        intent_data={
            **default_assumptions_fields(),
            "slug": "scope-parity-diverged",
            "goal": "Update app and extra",
            "scope": ["src/app.py", "src/extra.py"],
            "labels": ["flow"],
        },
    )
    assert run_intent_stage(ctx).status == StageStatus.SUCCESS
    assert ctx.intent_branch is not None
    intent_prefix = ctx.intent_branch.removesuffix("/_")

    ctx.intent_data["scope"] = ["src/app.py", "src/added.py"]
    mismatch = _intent_scope_mismatch(ctx, intent_prefix)

    assert mismatch is not None
    message, payload = mismatch
    assert payload["failure_reason"] == _PLAN_SCOPE_MISMATCH
    assert payload["intent_scope"] == ["src/added.py", "src/app.py"]
    assert payload["recorded_intent_scope"] == ["src/app.py", "src/extra.py"]
    assert ctx.intent_branch in message
    assert "src/extra.py" in message
    assert "src/added.py" in message
    assert "--amend-intent" in message
    assert "fresh Stage 1" not in message


def test_from_stage_plan_refuses_narrowed_scope_before_planner_dispatch(flow_repos, tmp_path):
    host, origin = flow_repos
    cp_path = tmp_path / "checkpoint.json"
    agents = FakeRoleAgents(tmp_path, origin)
    ctx = _dispatch_context(
        host,
        agents,
        intent_data={
            **default_assumptions_fields(),
            "slug": "scope-narrowed-resume",
            "goal": "Update app and extra",
            "scope": ["src/app.py", "src/extra.py"],
            "labels": ["flow"],
        },
    )
    assert run_intent_stage(ctx).status == StageStatus.SUCCESS
    ctx.intent_data["scope"] = ["src/app.py"]

    results = PipelineEngine(ctx, from_stage=FlowStage.PLAN, checkpoint_path=str(cp_path)).run()

    plan_result = results["plan"]
    assert plan_result.status == StageStatus.FAILED
    assert plan_result.payload["failure_reason"] == _PLAN_SCOPE_MISMATCH
    assert plan_result.payload["intent_scope"] == ["src/app.py"]
    assert plan_result.payload["recorded_intent_scope"] == ["src/app.py", "src/extra.py"]
    assert "--amend-intent" in (plan_result.error or "")
    assert "src/extra.py" in (plan_result.error or "")
    assert ctx.plan_branch is None
    assert "planner" not in agents.roles()


def _seed_package_on_main(host: Path) -> None:
    package = host / "src" / "pkg"
    package.mkdir(parents=True, exist_ok=True)
    (package / "module.py").write_text("print('pkg')\n", encoding="utf-8")
    (package / "helper.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(host, "add", "-A")
    _git(host, "commit", "-q", "-m", "seed package")
    _git(host, "push", "-q", "origin", "main")


def test_directory_entry_is_refused_even_when_every_base_file_is_in_scope():
    # why: a directory touch-set entry prefix-matches files created after the base snapshot, which no scope check saw
    intent = {"scope": ["src/pkg/app.py", "src/pkg/util.py"]}
    plan = _plan_with_touch_set("src/pkg/")
    assert _out_of_scope_touch_set_paths(intent, plan) == ["src/pkg/"]


def test_directory_entry_is_accepted_when_a_recorded_entry_covers_the_directory_itself():
    intent = {"scope": ["src/pkg/app.py", "src/pkg/util.py"]}
    plan = _plan_with_touch_set(
        "src/pkg/", extra_section="## Scope Expansion\n\n- `src/pkg/` — the package is removed as a whole\n"
    )
    assert _out_of_scope_touch_set_paths(intent, plan) == []


@pytest.mark.parametrize("entry", ["src/pkg/*", "src"])
def test_glob_and_slashless_directory_entries_are_still_refused(entry: str):
    intent = {"scope": ["src/pkg/app.py"]}
    plan = _plan_with_touch_set(entry)
    assert _out_of_scope_touch_set_paths(intent, plan) == [entry]


def test_file_only_touch_set_is_unchanged():
    intent = {"scope": ["src/app.py"]}
    plan = _plan_with_touch_set("src/app.py", "src/other.py")
    assert _out_of_scope_touch_set_paths(intent, plan) == ["src/other.py"]


def test_directory_entry_expands_to_its_base_files_for_admission_overlap():
    parsed = parse_touch_set_section(_plan_with_touch_set("src/pkg/"))
    base_files = frozenset({"src/pkg/app.py", "src/pkg/util.py", "README.md"})
    assert parsed is not None
    assert expand_entry(TouchSetEntry("src/pkg/"), base_files) == frozenset({"src/pkg/app.py", "src/pkg/util.py"})
    other = TouchSet((TouchSetEntry("src/pkg/app.py"), TouchSetEntry("src/pkg/util.py"), TouchSetEntry("README.md")))
    assert declared_overlap(TouchSet(parsed.entries), other, base_files) == ["src/pkg/app.py", "src/pkg/util.py"]


def test_run_plan_stage_accepts_directory_entry_covered_by_recorded_expansion(flow_repos, tmp_path):
    host, origin = flow_repos
    _seed_package_on_main(host)
    agents = ScopedPlanRoleAgents(
        tmp_path,
        origin,
        plan_extra_markdown="## Touch Set\n\n- `src/pkg/`\n\n## Scope Expansion\n\n- `src/pkg/` — removed whole\n",
    )
    ctx = _dispatch_context(
        host,
        agents,
        intent_data={
            **default_assumptions_fields(),
            "slug": "scope-guard-dir-accept",
            "goal": "Delete the package",
            "scope": ["src/pkg/module.py", "src/pkg/helper.py"],
            "labels": ["flow"],
        },
    )
    assert run_intent_stage(ctx).status == StageStatus.SUCCESS
    first = run_plan_stage(ctx)
    assert first.status == StageStatus.SUCCESS, first.error
    assert ctx.plan_branch is not None

    planner_dispatches = agents.roles().count("planner")
    resume = run_plan_stage(ctx)

    assert resume.status == StageStatus.SUCCESS, resume.error
    assert agents.roles().count("planner") == planner_dispatches


def test_run_plan_stage_refuses_directory_entry_without_recorded_expansion(flow_repos, tmp_path):
    host, origin = flow_repos
    _seed_package_on_main(host)
    agents = ScopedPlanRoleAgents(
        tmp_path,
        origin,
        plan_extra_markdown="## Touch Set\n\n- `src/pkg/`\n",
    )
    ctx = _dispatch_context(
        host,
        agents,
        intent_data={
            **default_assumptions_fields(),
            "slug": "scope-guard-dir-refuse",
            "goal": "Delete half the package",
            "scope": ["src/pkg/helper.py"],
            "labels": ["flow"],
        },
    )
    assert run_intent_stage(ctx).status == StageStatus.SUCCESS
    result = run_plan_stage(ctx)

    assert result.status == StageStatus.FAILED
    assert result.payload["failure_reason"] == PLAN_SCOPE_VIOLATION
    assert result.payload["out_of_scope_touch_set"] == ["src/pkg/"]
    assert ctx.plan_branch is None


def test_excluded_path_refusals_skip_a_path_the_intent_scope_names() -> None:
    intent = {"scope": ["lib/extra.py"], "out_of_scope": ["lib/"], "reserved": ["lib/other.py"]}
    refusals = _excluded_path_refusals(intent, ["lib/extra.py", "lib/other.py"])
    assert refusals == {"lib/other.py": "lib/other.py matched the intent's out_of_scope list; excluded by the intent"}
