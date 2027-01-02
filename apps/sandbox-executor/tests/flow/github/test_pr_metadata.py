from __future__ import annotations

import json
import re
import subprocess
from typing import Any

import pytest
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult
from sandbox_executor.flow.github import pr_metadata
from sandbox_executor.flow.github.adapter import GitHubAdapter
from sandbox_executor.flow.github.pr import create_or_update_pr
from sandbox_executor.flow.github.pr_links import pull_request_links
from sandbox_executor.flow.github.pr_metadata import generate_semantic_pr_metadata
from sandbox_executor.flow.github.watch_merges import MergeWatchError
from sandbox_executor.flow.review import ensemble


@pytest.mark.parametrize(
    ("category", "prefix"),
    [
        ("Feature", "feat"),
        ("bugfix", "fix"),
        ("refactoring", "refactor"),
        ("doc", "docs"),
        ("tests", "test"),
        ("perf", "perf"),
        ("unknown", "feat"),
        (None, "feat"),
    ],
)
def test_category_maps_to_a_conventional_prefix(category, prefix):
    assert generate_semantic_pr_metadata({"category": category, "title": "T"})[0] == f"{prefix}(core): T"


@pytest.mark.parametrize(
    ("intent", "scope"),
    [
        ({"labels": ["GitHub", "x"]}, "github"),
        ({"labels": "Review, ci"}, "review"),
        ({"labels": [], "slug": "adapter-pr-review"}, "adapter"),
        ({"labels": [" "], "slug": "ci-x"}, "ci"),
        ({"labels": "  "}, "core"),
        ({"labels": ["Core Lib!"]}, "corelib"),
        ({"labels": ["!!!"]}, "core"),
        ({}, "core"),
    ],
)
def test_scope_from_labels_slug_or_core(intent, scope):
    assert generate_semantic_pr_metadata({**intent, "title": "T"})[0] == f"feat({scope}): T"


def test_title_strips_an_existing_prefix_and_extra_lines():
    assert (
        generate_semantic_pr_metadata({"category": "fix", "title": "FEAT(x): Do it\nsecond line"})[0]
        == "fix(core): Do it"
    )
    assert generate_semantic_pr_metadata({"description": "fix: From description"})[0] == "feat(core): From description"
    assert generate_semantic_pr_metadata({})[0] == "feat(core): Update components"


def test_a_subject_without_spaces_is_cut_at_seventy_two_characters():
    title, _ = generate_semantic_pr_metadata({"title": "a" * 200})
    assert len(title) == 72
    assert title == "feat(core): " + "a" * 57 + "..."


def test_a_long_title_is_cut_at_a_word_boundary_without_trailing_punctuation():
    subject = "Make each flow pull request title name a slice and scope, so the merge list reads well"
    title, _ = generate_semantic_pr_metadata({"title": subject})
    assert title == "feat(core): Make each flow pull request title name a slice and scope..."
    assert len(title) == 71


def test_the_word_boundary_cut_skips_a_word_that_would_pass_the_limit():
    subject = "Make each flow pull request title name its slice and scope, so the merge list reads well"
    title, _ = generate_semantic_pr_metadata({"title": subject})
    assert title == "feat(core): Make each flow pull request title name its slice and..."
    assert len(title) <= 72


def test_the_slug_names_the_subject_without_repeating_the_scope():
    assert (
        generate_semantic_pr_metadata({"slug": "hac-first-push-survives-prune"})[0]
        == "feat(hac): first push survives prune"
    )
    assert generate_semantic_pr_metadata({"labels": ["github"], "slug": "hac-x-y"})[0] == "feat(github): hac x y"


def test_two_slices_of_one_description_get_different_titles():
    description = "The resolver's Markdown gate rejects every file the self-doc slices touch."
    first, _ = generate_semantic_pr_metadata({"slug": "self-doc-src-21", "description": description})
    second, _ = generate_semantic_pr_metadata({"slug": "self-doc-src-22", "description": description})
    assert (first, second) == ("feat(self): doc src 21", "feat(self): doc src 22")


def test_an_explicit_title_wins_over_the_slug():
    assert (
        generate_semantic_pr_metadata({"slug": "hac-some-slug", "title": "Name the slice"})[0]
        == "feat(hac): Name the slice"
    )


def test_a_slug_holding_only_the_scope_falls_back_to_the_description():
    assert generate_semantic_pr_metadata({"slug": "ci", "labels": [], "description": "Fix it"})[0] == "feat(ci): Fix it"


@pytest.mark.parametrize("slug", ["agy-4-c2356", "slot-1-c42", "live1763-c1906"])
def test_slot_shaped_slug_derives_title_from_description_with_core_scope(slug):
    title, _ = generate_semantic_pr_metadata({"slug": slug, "description": "Derive PR titles from intent"})
    assert title == "feat(core): Derive PR titles from intent"
    assert "c2356" not in title and "c42" not in title and "c1906" not in title


def test_slot_shaped_slug_with_labels_uses_label_scope_and_description_subject():
    title, _ = generate_semantic_pr_metadata(
        {"slug": "agy-4-c2356", "labels": ["orchestration"], "description": "Skip slot slug in PR title"}
    )
    assert title == "feat(orchestration): Skip slot slug in PR title"


def test_slot_shaped_slug_preserves_explicit_title_unchanged():
    title, _ = generate_semantic_pr_metadata(
        {
            "slug": "agy-4-c2356",
            "title": "Keep Explicit Title",
            "description": "Ignored when title is present",
        }
    )
    assert title == "feat(core): Keep Explicit Title"


@pytest.mark.parametrize(
    ("intent", "expected"),
    [
        ({"slug": "agy-4-c2356", "description": "", "goal": "Fallback to goal"}, "feat(core): Fallback to goal"),
        (
            {"slug": "agy-4-c2356", "title": "   \n\t ", "description": "   \n\t ", "goal": "Fallback to goal"},
            "feat(core): Fallback to goal",
        ),
        ({"slug": "slot-1-c42", "description": ""}, "feat(core): Update components"),
        ({"slug": "slot-1-c42", "title": "  ", "description": "   \n\t "}, "feat(core): Update components"),
        ({"slug": "live1763-c1906"}, "feat(core): Update components"),
        ({"slug": "live1763-c1906", "description": "   ", "goal": "  \t "}, "feat(core): Update components"),
    ],
)
def test_slot_shaped_slug_with_blank_description_falls_back_safely(intent, expected):
    assert generate_semantic_pr_metadata(intent)[0] == expected


def test_the_body_subject_ignores_the_slug():
    assert (
        "## Key Changes\n- Implement Update components\n\n"
        in generate_semantic_pr_metadata({"slug": "hac-first-push-survives-prune"})[1]
    )


def test_body_for_an_empty_intent():
    assert generate_semantic_pr_metadata({})[1] == (
        "## Summary\nNo description provided.\n\n"
        "## Key Changes\n- Implement Update components\n\n"
        "## References\nNone\n\n"
        "## Plan & Validation Metadata\n"
        "- **Plan ID:** `N/A`\n- **Expected Value (EV):** `N/A`\n- **Agent:** `N/A`\n- **Model:** `N/A`\n"
    )


def test_summary_with_description_and_distinct_goal():
    _, body = generate_semantic_pr_metadata({"description": "Desc", "goal": "Goal text"})
    assert body.startswith("## Summary\nDesc\n\n**Goal:**\nGoal text\n\n## Key Changes\n- Implement Desc\n\n")


def test_summary_omits_a_goal_equal_to_the_description():
    assert generate_semantic_pr_metadata({"description": "Same", "goal": "Same"})[1].startswith(
        "## Summary\nSame\n\n## Key Changes\n"
    )


def test_key_changes_from_numbered_and_bulleted_goal_lines():
    _, body = generate_semantic_pr_metadata({"title": "T", "goal": "- one\n* two\n3) three\n10. ten\nplain"})
    assert "## Key Changes\n- one\n- two\n- three\n- ten\n\n" in body


def test_key_changes_with_only_empty_bullets_lists_nothing():
    assert "## Key Changes\n\n## References" in generate_semantic_pr_metadata({"title": "T", "goal": "-\n1."})[1]


@pytest.mark.parametrize(
    ("references", "line"),
    [
        (["a", " ", "b"], "References: a, b"),
        ("x, ,y", "References: x, y"),
        ([], "None"),
        ("", "None"),
        ([" "], "None"),
        (5, "None"),
    ],
)
def test_references(references, line):
    assert f"## References\n{line}\n\n" in generate_semantic_pr_metadata({"references": references})[1]


@pytest.mark.parametrize(
    ("plan", "ev"),
    [
        ({"ev": 3}, "3.00"),
        ({"metrics": {"ev": 2.345}}, "2.35"),
        ({"ev": None, "metrics": {"ev": 1}}, "1.00"),
        ({"ev": "high"}, "high"),
        ({"ev": 0}, "0.00"),
        ({"metrics": "x"}, "N/A"),
        (None, "N/A"),
    ],
)
def test_expected_value_formatting(plan, ev):
    assert f"- **Expected Value (EV):** `{ev}`\n" in generate_semantic_pr_metadata({}, plan)[1]


def test_plan_metadata_prefers_plan_agent_and_model_over_intent():
    _, body = generate_semantic_pr_metadata({"agent": "ia", "model": "im"}, {"plan_id": "P-1", "model": "pm"})
    assert body.endswith(
        "- **Plan ID:** `P-1`\n- **Expected Value (EV):** `N/A`\n- **Agent:** `ia`\n- **Model:** `pm`\n"
    )


def _agent_and_model_lines(body: str) -> tuple[str, str]:
    lines = body.splitlines()
    agent_line = next(line for line in lines if line.startswith("- **Agent:**"))
    model_line = next(line for line in lines if line.startswith("- **Model:**"))
    return agent_line, model_line


def test_plan_metadata_names_the_supplied_runner():
    _, body = generate_semantic_pr_metadata(
        {},
        {"plan_id": "P-1795696276-CLA-CO5.5", "ev": 76.51},
        runner={"agent": "claude-agent", "model": "claude-opus-5-5"},
    )
    agent_line, model_line = _agent_and_model_lines(body)
    assert agent_line == "- **Agent:** `claude-agent`"
    assert model_line == "- **Model:** `claude-opus-5-5`"
    assert "N/A" not in agent_line
    assert "N/A" not in model_line
    assert "- **Plan ID:** `P-1795696276-CLA-CO5.5`" in body
    assert "- **Expected Value (EV):** `76.51`" in body


def test_plan_payload_agent_and_model_win_over_the_supplied_runner():
    _, body = generate_semantic_pr_metadata(
        {"agent": "ia", "model": "im"},
        {"plan_id": "P-1", "agent": "pa", "model": "pm"},
        runner={"agent": "ra", "model": "rm"},
    )
    assert _agent_and_model_lines(body) == ("- **Agent:** `pa`", "- **Model:** `pm`")


@pytest.mark.parametrize(
    ("intent", "plan", "runner", "agent", "model"),
    [
        ({}, None, {"agent": "ra", "model": "rm"}, "ra", "rm"),
        ({"agent": "ia", "model": "im"}, None, None, "ia", "im"),
        ({"agent": "ia", "model": "im"}, {"agent": None, "model": ""}, {"agent": "ra", "model": "rm"}, "ra", "rm"),
        ({}, {"agent": " ", "model": None}, {"agent": "", "model": None}, "N/A", "N/A"),
        ({}, None, None, "N/A", "N/A"),
    ],
)
def test_agent_and_model_fall_back_through_runner_then_intent_then_na(intent, plan, runner, agent, model):
    _, body = generate_semantic_pr_metadata(intent, plan, runner=runner)
    assert _agent_and_model_lines(body) == (f"- **Agent:** `{agent}`", f"- **Model:** `{model}`")


LINK_INTENT = {
    "slug": "hac-pr-closing-refs",
    "description": "Link issues.",
    "goal": "- Add --issue\n- Render links",
    "work_item": 42,
    "scope": ["src/a.py", "tests/test_a.py (new)"],
    "references": ["docs/x.md"],
}
LINK_PLAN = {"plan_id": "P-1", "ev": 8.5, "agent": "claude-agent", "model": "opus"}
HAC_ISSUE = "Holon-Agentic-Coder/holon-agentic-coder#42"
NO_LINK_BODY = (
    "## Summary\nLink issues.\n\n**Goal:**\n- Add --issue\n- Render links\n\n## Linked Issue\n\nCloses #42\n\n"
    "## Key Changes\n- Add --issue\n- Render links\n\n## Files in Scope\n- `src/a.py`\n- `tests/test_a.py`\n\n"
    "<details>\n<summary>Bookkeeping files</summary>\n\nChanges under `plans/`, `executions/` and `holon-knowledge/`"
    " are the flow's own plan, execution notes and ledger rows; review the files above first.\n\n</details>\n\n"
    "## References\nReferences: docs/x.md\n\n## Plan & Validation Metadata\n- **Plan ID:** `P-1`\n"
    "- **Expected Value (EV):** `8.50`\n- **Agent:** `claude-agent`\n- **Model:** `opus`\n"
)


def linked_body(intent: dict, closing_issue: str | None, superseded: list) -> str:
    links = pull_request_links(closing_issue, superseded)
    return generate_semantic_pr_metadata(intent, LINK_PLAN, links=links)[1]


@pytest.mark.parametrize("links", [None, pull_request_links(None, []), pull_request_links("#5", [0, -1])])
def test_no_links_keep_the_body_byte_for_byte(links):
    assert generate_semantic_pr_metadata(LINK_INTENT, LINK_PLAN)[1] == NO_LINK_BODY
    assert generate_semantic_pr_metadata(LINK_INTENT, LINK_PLAN, links=links)[1] == NO_LINK_BODY


def test_create_body_ends_with_the_closing_line():
    body = linked_body(LINK_INTENT, HAC_ISSUE, [])
    assert body == f"{NO_LINK_BODY}\nCloses {HAC_ISSUE}"
    assert body.splitlines()[-1] == f"Closes {HAC_ISSUE}"


def test_rewrite_from_one_context_renders_the_same_body(monkeypatch):
    monkeypatch.setattr(ensemble, "repo_from_remote", lambda _worktree=None: "octo/widgets")
    context = FlowContext(token_reduce=False, intent_data=LINK_INTENT, closing_issue=HAC_ISSUE)
    context.superseded_pull_requests = [12, 5]
    first_title, first_body = ensemble._semantic_pr_text(context)
    second_title, second_body = ensemble._semantic_pr_text(context)
    assert (first_title, first_body) == (second_title, second_body)
    assert first_body.splitlines()[-3:] == ["Supersedes widgets#5", "Supersedes widgets#12", f"Closes {HAC_ISSUE}"]


def superseding_context(superseded: list[int]) -> FlowContext:
    context = FlowContext(token_reduce=False, intent_data=LINK_INTENT)
    context.superseded_pull_requests = superseded
    context.stage_results["plan"] = StageResult(stage=FlowStage.PLAN, payload=LINK_PLAN)
    return context


def test_supersedes_without_issue_uses_the_origin_short_name(monkeypatch):
    monkeypatch.setattr(ensemble, "repo_from_remote", lambda _worktree=None: "octo/widgets")
    body = ensemble._semantic_pr_text(superseding_context([9, 3]))[1]
    assert body.splitlines()[-2:] == ["Supersedes widgets#3", "Supersedes widgets#9"]


def test_each_supersedes_line_appears_once_and_is_unchanged_on_rewrite(monkeypatch):
    monkeypatch.setattr(ensemble, "repo_from_remote", lambda _worktree=None: "octo/widgets")
    context = superseding_context([9, 3])
    body = ensemble._semantic_pr_text(context)[1]
    assert ensemble._semantic_pr_text(context)[1] == body
    assert re.findall(r"^Supersedes \S+#(\d+)$", body, re.M) == ["3", "9"]


def test_supersedes_falls_back_to_the_bare_form_without_an_origin(monkeypatch):
    def missing_origin(_worktree=None):
        raise MergeWatchError("no origin")

    monkeypatch.setattr(ensemble, "repo_from_remote", missing_origin)
    body = ensemble._semantic_pr_text(superseding_context([9]))[1]
    assert body.splitlines()[-1] == "Supersedes #9"


def test_supersedes_lines_are_sorted_deduplicated_and_positive_before_the_closing_line():
    body = linked_body(LINK_INTENT, HAC_ISSUE, [12, 5, 5, 0, -1])
    assert body.endswith(f"{NO_LINK_BODY}\nSupersedes #5\nSupersedes #12\nCloses {HAC_ISSUE}")
    assert re.findall(r"^Supersedes #(\d+)$", body, re.M) == ["5", "12"]


def test_supersedes_without_issue_ends_with_the_last_supersedes_line():
    assert linked_body(LINK_INTENT, None, [9]).splitlines()[-1] == "Supersedes #9"


def test_an_identical_closing_line_in_the_intent_is_not_written_twice():
    intent = {**LINK_INTENT, "description": f"Link issues.\nCloses {HAC_ISSUE}"}
    assert linked_body(intent, HAC_ISSUE, []).count(f"Closes {HAC_ISSUE}") == 1


def test_a_work_item_and_another_issue_are_both_listed():
    body = linked_body(LINK_INTENT, "octo/widgets#7", [])
    assert body.splitlines().count("Closes #42") == 1
    assert body.splitlines()[-1] == "Closes octo/widgets#7"


def test_the_work_item_issue_in_the_origin_is_not_written_twice():
    links = pull_request_links(HAC_ISSUE, [], "Holon-Agentic-Coder/holon-agentic-coder")
    assert generate_semantic_pr_metadata(LINK_INTENT, LINK_PLAN, links=links)[1] == NO_LINK_BODY


CHILD_ISSUE = "Holon-Agentic-Coder/holon-agentic-coder#99"


def test_a_child_launch_closes_the_launched_issue_and_only_refs_the_parent_work_item():
    links = pull_request_links(CHILD_ISSUE, [], "Holon-Agentic-Coder/holon-agentic-coder")
    body = generate_semantic_pr_metadata(LINK_INTENT, LINK_PLAN, links=links)[1]
    lines = body.splitlines()
    assert "Refs #42" in lines
    assert lines[-1] == f"Closes {CHILD_ISSUE}"
    assert "Closes #42" not in lines


def test_a_legacy_single_card_intent_keeps_its_closing_line():
    links = pull_request_links(HAC_ISSUE, [], "Holon-Agentic-Coder/holon-agentic-coder")
    assert generate_semantic_pr_metadata(LINK_INTENT, LINK_PLAN, links=links)[1] == NO_LINK_BODY
    assert generate_semantic_pr_metadata(LINK_INTENT, LINK_PLAN)[1] == NO_LINK_BODY


def test_an_unknown_origin_keeps_the_work_item_closing_line():
    links = pull_request_links("octo/widgets#7", [], None)
    body = generate_semantic_pr_metadata(LINK_INTENT, LINK_PLAN, links=links)[1]
    assert body == f"{NO_LINK_BODY}\nCloses octo/widgets#7"


def test_a_case_different_origin_slug_is_the_same_issue():
    links = pull_request_links(
        "HOLON-AGENTIC-CODER/holon-agentic-coder#42", [], "Holon-Agentic-Coder/holon-agentic-coder"
    )
    assert generate_semantic_pr_metadata(LINK_INTENT, LINK_PLAN, links=links)[1] == NO_LINK_BODY


def test_a_referenced_work_item_still_gets_the_closing_line():
    intent = {**LINK_INTENT, "work_item_close": False}
    links = pull_request_links(HAC_ISSUE, [], "Holon-Agentic-Coder/holon-agentic-coder")
    assert generate_semantic_pr_metadata(intent, LINK_PLAN, links=links)[1].splitlines()[-1] == f"Closes {HAC_ISSUE}"


def test_the_review_loop_skips_the_work_item_issue_of_the_origin(monkeypatch):
    monkeypatch.setattr(ensemble, "repo_from_remote", lambda _worktree=None: "octo/widgets")
    context = FlowContext(token_reduce=False, intent_data=LINK_INTENT, closing_issue="octo/widgets#42")
    context.stage_results["plan"] = StageResult(stage=FlowStage.PLAN, payload=LINK_PLAN)
    assert ensemble._semantic_pr_text(context)[1] == NO_LINK_BODY


def test_a_link_rendering_failure_falls_back_to_the_no_link_body(monkeypatch):
    def broken_link_lines(*_args, **_kwargs):
        raise RuntimeError("link rendering failed")

    monkeypatch.setattr(pr_metadata, "link_lines", broken_link_lines)
    context = FlowContext(token_reduce=False, intent_data=LINK_INTENT, closing_issue=HAC_ISSUE)
    context.stage_results["plan"] = StageResult(stage=FlowStage.PLAN, payload=LINK_PLAN)
    assert ensemble._semantic_pr_text(context)[1] == NO_LINK_BODY


def test_a_malformed_checkpoint_value_renders_the_no_link_body():
    context = FlowContext(token_reduce=False, intent_data=LINK_INTENT)
    context.stage_results["plan"] = StageResult(stage=FlowStage.PLAN, payload=LINK_PLAN)
    context.closing_issue = 42  # type: ignore[assignment]
    context.superseded_pull_requests = 7  # type: ignore[assignment]
    assert ensemble._semantic_pr_text(context)[1] == NO_LINK_BODY


def test_a_failing_body_edit_returns_a_failure_without_raising():
    calls: list[list[str]] = []
    scripted = [(0, json.dumps({"number": 5, "state": "OPEN"}), ""), (1, "", "gh pr edit failed")]

    def run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, *scripted.pop(0))

    title, body = generate_semantic_pr_metadata(LINK_INTENT, LINK_PLAN, links=pull_request_links(HAC_ISSUE, [3]))
    adapter = GitHubAdapter("/repo", run=run, which=lambda _: "/x/gh")
    result = create_or_update_pr("/repo", "feat", "main", title, body, github=adapter)
    assert result["success"] is False
    assert calls[-1][:3] == ["gh", "pr", "edit"]
    assert calls[-1][calls[-1].index("--body") + 1].splitlines()[-1] == f"Closes {HAC_ISSUE}"


def test_the_pull_request_edit_carries_the_short_supersedes_line_once():
    calls: list[list[str]] = []
    scripted = [(0, json.dumps({"number": 5, "state": "OPEN"}), ""), (0, "", "")]

    def run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, *(scripted.pop(0) if scripted else (0, "", "")))

    links = pull_request_links(None, [5], "Holon-Agentic-Coder/holon-agentic-coder")
    title, body = generate_semantic_pr_metadata(LINK_INTENT, LINK_PLAN, links=links)
    adapter = GitHubAdapter("/repo", run=run, which=lambda _: "/x/gh")
    result = create_or_update_pr("/repo", "feat", "main", title, body, github=adapter)
    assert result["success"] is True
    edit = [call for call in calls if call[:3] == ["gh", "pr", "edit"]][-1]
    assert edit[edit.index("--body") + 1].splitlines().count("Supersedes hac#5") == 1
