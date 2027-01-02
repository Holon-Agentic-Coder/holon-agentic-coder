from __future__ import annotations

import ast
import io
import json
import subprocess
import tokenize
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow import run_review_loop
from sandbox_executor.flow.criterion_evidence import AskedIssueState, _cache_issue_view, read_asked_issue_state
from sandbox_executor.flow.github.pr_links import pull_request_links
from sandbox_executor.flow.github.pr_metadata import generate_semantic_pr_metadata
from sandbox_executor.flow.review import acceptance_check, pr_closing_guard, pr_closing_keyword
from sandbox_executor.flow.review.pr_closing_guard import refusal_message
from sandbox_executor.split_part import SplitPart

from tests.review_fakes import install_fake_reviewers
from tests.review_loop_stubs import EXEC_TARGET, _ensemble_ctx, _LoopStubs, _pr_opens

_ORIGIN = "octo/hac"
_CRITERION_A = "Update `src/feature.py` with new handler"
_CRITERION_B = "Add `src/followup.py` for secondary path"


class _IssueResponder:
    def __init__(self, responses: dict[tuple[str | None, str], subprocess.CompletedProcess[str]]) -> None:
        self.responses = dict(responses)
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str], _cwd: str) -> subprocess.CompletedProcess[str]:
        if args[:2] == ["pr", "view"]:
            return subprocess.CompletedProcess(["gh"], 0, stdout=json.dumps({"baseRefName": ""}), stderr="")
        if args[:2] != ["issue", "view"]:
            raise AssertionError(f"unexpected gh call: {args}")
        self.calls.append(list(args))
        number = args[2]
        repo = args[args.index("--repo") + 1] if "--repo" in args else None
        key = (repo, number)
        if key not in self.responses:
            raise AssertionError(f"unscripted issue view call: {key} (args={args})")
        return self.responses[key]


def _ok_issue(body: str, comments: list[dict[str, Any]] | None = None) -> subprocess.CompletedProcess[str]:
    payload = {"body": body, "comments": list(comments or [])}
    return subprocess.CompletedProcess(["gh"], 0, stdout=json.dumps(payload), stderr="")


def _pin_origin(monkeypatch: pytest.MonkeyPatch, origin: str = _ORIGIN) -> None:
    monkeypatch.setattr(pr_closing_keyword, "_repo_from_remote", lambda *_a: origin)
    monkeypatch.setattr(pr_closing_guard, "repo_from_remote", lambda *_a: origin)
    monkeypatch.setattr("sandbox_executor.flow.review.ensemble.repo_from_remote", lambda *_a: origin)
    # why: keep the review loop focused on PR body creation rather than git-diff acceptance evaluation in tmp_path
    monkeypatch.setattr(
        acceptance_check,
        "check_approved_head",
        lambda *_a, **_kw: acceptance_check.AcceptanceOutcome(acceptance_check.NOT_APPLICABLE),
    )


def _intent_context(
    tmp_path: Path,
    intent_overrides: dict[str, Any] | None = None,
    *,
    closing_issue: str | None = None,
    dry_run: bool = False,
) -> Any:
    intent: dict[str, Any] = {
        "slug": "hac-refs-partial-intent",
        "description": "Deliver first slice.",
        "goal": "Implement the requested slice.",
        "work_item": 1958,
    }
    for key, value in (intent_overrides or {}).items():
        if value is None:
            intent.pop(key, None)
        else:
            intent[key] = value
    ctx = _ensemble_ctx(tmp_path, intent_data=intent, closing_issue=closing_issue, dry_run=dry_run)
    ctx.target_worktree = str(tmp_path)
    return ctx


def _expected_generated_body(ctx: Any, origin: str | None) -> str:
    links = pull_request_links(ctx.closing_issue, (), origin)
    _, body = generate_semantic_pr_metadata(
        ctx.intent_data,
        None,
        runner={"agent": ctx.agent, "model": ctx.model},
        links=None if links.is_empty else links,
    )
    return body


def test_partial_intent_via_work_item_writes_refs_never_closes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_reviewers(monkeypatch)
    _pin_origin(monkeypatch)
    responder = _IssueResponder({(None, "1958"): _ok_issue(f"- [ ] {_CRITERION_A}\n- [ ] {_CRITERION_B}\n")})
    stubs = _LoopStubs()
    stubs.github.cli = responder
    ctx = _intent_context(tmp_path, {"acceptance_criteria": [_CRITERION_A]})

    with stubs:
        res = run_review_loop(ctx, target=EXEC_TARGET, max_iterations=1)

    assert res["consensus"]["approved"] is True
    opens = _pr_opens(stubs.github)
    assert len(opens) == 1
    body = opens[0][3]
    assert "Refs #1958" in body
    assert "Closes #1958" not in body
    assert responder.calls == [["issue", "view", "1958", "--json", "body,comments"]]


def test_partial_intent_via_closing_issue_rewrites_owner_repo_closing_keyword(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_reviewers(monkeypatch)
    _pin_origin(monkeypatch)
    responder = _IssueResponder({(None, "77"): _ok_issue(f"- [ ] {_CRITERION_A}\n- [ ] {_CRITERION_B}\n")})
    stubs = _LoopStubs()
    stubs.github.cli = responder
    ctx = _intent_context(
        tmp_path,
        {"work_item": None, "acceptance_criteria": [_CRITERION_A]},
        closing_issue=f"{_ORIGIN}#77",
    )

    with stubs:
        res = run_review_loop(ctx, target=EXEC_TARGET, max_iterations=1)

    assert res["consensus"]["approved"] is True
    body = _pr_opens(stubs.github)[0][3]
    assert f"Refs {_ORIGIN}#77" in body
    assert f"Closes {_ORIGIN}#77" not in body
    assert "Closes #77" not in body


def test_partial_intent_rewrites_closing_keywords_inside_description(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_reviewers(monkeypatch)
    _pin_origin(monkeypatch)
    responder = _IssueResponder({(None, "1958"): _ok_issue(f"- [ ] {_CRITERION_A}\n- [ ] {_CRITERION_B}\n")})
    stubs = _LoopStubs()
    stubs.github.cli = responder
    ctx = _intent_context(
        tmp_path,
        {
            "acceptance_criteria": [_CRITERION_A],
            "description": "Fixes #1958 and Closes: #1958 as well as resolves GH-1958.",
        },
    )

    with stubs:
        res = run_review_loop(ctx, target=EXEC_TARGET, max_iterations=1)

    assert res["consensus"]["approved"] is True
    body = _pr_opens(stubs.github)[0][3]
    assert "Refs #1958" in body
    assert "Refs GH-1958" in body
    assert "Fixes #1958" not in body
    assert "Closes: #1958" not in body
    assert "Closes #1958" not in body
    assert "resolves GH-1958" not in body


def test_left_out_criterion_in_non_engine_comment_forces_refs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_reviewers(monkeypatch)
    _pin_origin(monkeypatch)
    comments = [
        {"id": 10, "body": f"Follow-up requirement:\n- [ ] {_CRITERION_B}\n"},
        {"id": 11, "body": "<!-- holon-acceptance-sync:pr-9 -->\n- [ ] Ignored engine comment box\n"},
    ]
    responder = _IssueResponder({(None, "1958"): _ok_issue(f"- [ ] {_CRITERION_A}\n", comments=comments)})
    stubs = _LoopStubs()
    stubs.github.cli = responder
    ctx = _intent_context(tmp_path, {"acceptance_criteria": [_CRITERION_A]})

    with stubs:
        res = run_review_loop(ctx, target=EXEC_TARGET, max_iterations=1)

    assert res["consensus"]["approved"] is True
    body = _pr_opens(stubs.github)[0][3]
    assert "Refs #1958" in body
    assert "Closes #1958" not in body


def test_ticked_non_superseded_criterion_omitted_from_intent_forces_refs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_reviewers(monkeypatch)
    _pin_origin(monkeypatch)
    responder = _IssueResponder({(None, "1958"): _ok_issue(f"- [ ] {_CRITERION_A}\n- [x] {_CRITERION_B}\n")})
    stubs = _LoopStubs()
    stubs.github.cli = responder
    ctx = _intent_context(tmp_path, {"acceptance_criteria": [_CRITERION_A]})

    with stubs:
        res = run_review_loop(ctx, target=EXEC_TARGET, max_iterations=1)

    assert res["consensus"]["approved"] is True
    body = _pr_opens(stubs.github)[0][3]
    assert "Refs #1958" in body
    assert "Closes #1958" not in body


def test_superseded_criterion_does_not_force_refs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_reviewers(monkeypatch)
    _pin_origin(monkeypatch)
    issue_body = f"- [ ] {_CRITERION_A}\n- [ ] ~~{_CRITERION_B}~~ (superseded by PR #401)\n"
    responder = _IssueResponder({(None, "1958"): _ok_issue(issue_body)})
    stubs = _LoopStubs()
    stubs.github.cli = responder
    ctx = _intent_context(tmp_path, {"acceptance_criteria": [_CRITERION_A]})

    with stubs:
        res = run_review_loop(ctx, target=EXEC_TARGET, max_iterations=1)

    assert res["consensus"]["approved"] is True
    body = _pr_opens(stubs.github)[0][3]
    assert body == _expected_generated_body(ctx, _ORIGIN)
    assert "Closes #1958" in body


@pytest.mark.parametrize(
    ("issue_body", "intent_list"),
    [
        (f"- [ ] {_CRITERION_A}\n- [ ] {_CRITERION_B}\n", [_CRITERION_A, _CRITERION_B]),
        ("Plain issue description without any checkboxes.", [_CRITERION_A]),
        (f"- [ ] {_CRITERION_A}\n- [ ] {_CRITERION_B}\n", None),
        (
            "- [ ] Update `src/feature.py`   with new handler.\n",
            ["Update src/feature.py with new handler"],
        ),
    ],
)
def test_full_intent_and_unchanged_edge_cases_keep_exact_closes_body(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    issue_body: str,
    intent_list: list[str] | None,
) -> None:
    install_fake_reviewers(monkeypatch)
    _pin_origin(monkeypatch)
    responder = _IssueResponder({(None, "1958"): _ok_issue(issue_body)})
    stubs = _LoopStubs()
    stubs.github.cli = responder
    ctx = _intent_context(tmp_path, {"acceptance_criteria": intent_list})

    with stubs:
        res = run_review_loop(ctx, target=EXEC_TARGET, max_iterations=1)

    assert res["consensus"]["approved"] is True
    body = _pr_opens(stubs.github)[0][3]
    assert body == _expected_generated_body(ctx, _ORIGIN)
    assert "Closes #1958" in body


@pytest.mark.parametrize(
    "bad_response",
    [
        subprocess.CompletedProcess(["gh"], 1, stdout="", stderr="HTTP 503: Service Unavailable"),
        subprocess.CompletedProcess(["gh"], 0, stdout="not-json", stderr=""),
    ],
)
def test_unreadable_issue_writes_refs_logs_once_and_recovers_when_readable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_response: subprocess.CompletedProcess[str]
) -> None:
    install_fake_reviewers(monkeypatch)
    _pin_origin(monkeypatch)
    failing_responder = _IssueResponder({(None, "1958"): bad_response})
    first_stubs = _LoopStubs()
    first_stubs.github.cli = failing_responder
    ctx = _intent_context(tmp_path, {"acceptance_criteria": [_CRITERION_A]})

    with first_stubs:
        first = run_review_loop(ctx, target=EXEC_TARGET, max_iterations=1)

    assert first["consensus"]["approved"] is True
    assert first["total_iterations"] == 1
    first_body = _pr_opens(first_stubs.github)[0][3]
    assert "Refs #1958" in first_body
    assert "Closes #1958" not in first_body
    failure_logs = [line for line in ctx.logs if "Could not read linked issue" in line]
    assert len(failure_logs) == 1

    recovered_responder = _IssueResponder({(None, "1958"): _ok_issue(f"- [ ] {_CRITERION_A}\n")})
    second_stubs = _LoopStubs()
    second_stubs.github.cli = recovered_responder
    second_stubs.github.prs[EXEC_TARGET] = 7

    with second_stubs:
        second = run_review_loop(ctx, target=EXEC_TARGET, max_iterations=1)

    assert second["consensus"]["approved"] is True
    second_body = _pr_opens(second_stubs.github)[0][3]
    assert second_body == _expected_generated_body(ctx, _ORIGIN)
    assert "Closes #1958" in second_body


def test_cross_repo_linked_issue_passes_repo_flag_to_gh_issue_view(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_reviewers(monkeypatch)
    _pin_origin(monkeypatch)
    responder = _IssueResponder(
        {("other-owner/other-repo", "88"): _ok_issue(f"- [ ] {_CRITERION_A}\n- [ ] {_CRITERION_B}\n")}
    )
    stubs = _LoopStubs()
    stubs.github.cli = responder
    ctx = _intent_context(
        tmp_path,
        {"work_item": None, "acceptance_criteria": [_CRITERION_A]},
        closing_issue="other-owner/other-repo#88",
    )

    with stubs:
        res = run_review_loop(ctx, target=EXEC_TARGET, max_iterations=1)

    assert res["consensus"]["approved"] is True
    assert responder.calls == [["issue", "view", "88", "--repo", "other-owner/other-repo", "--json", "body,comments"]]
    body = _pr_opens(stubs.github)[0][3]
    assert "Refs other-owner/other-repo#88" in body
    assert "Closes other-owner/other-repo#88" not in body


def test_dry_run_and_body_without_closing_keyword_never_call_github(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_reviewers(monkeypatch)
    _pin_origin(monkeypatch)
    responder = _IssueResponder({})

    dry_stubs = _LoopStubs()
    dry_stubs.github.cli = responder
    dry_ctx = _intent_context(tmp_path / "dry", {"acceptance_criteria": [_CRITERION_A]}, dry_run=True)
    with dry_stubs:
        run_review_loop(dry_ctx, target=EXEC_TARGET, max_iterations=1)
    assert responder.calls == []

    refs_stubs = _LoopStubs()
    refs_stubs.github.cli = responder
    refs_ctx = _intent_context(tmp_path / "refs", {"acceptance_criteria": [_CRITERION_A], "work_item_close": False})
    with refs_stubs:
        res = run_review_loop(refs_ctx, target=EXEC_TARGET, max_iterations=1)
    assert res["consensus"]["approved"] is True
    assert responder.calls == []
    body = _pr_opens(refs_stubs.github)[0][3]
    assert "Refs #1958" in body
    assert "Closes #1958" not in body


def test_second_review_loop_update_keeps_refs_for_partial_intent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_reviewers(monkeypatch)
    _pin_origin(monkeypatch)
    responder = _IssueResponder({(None, "1958"): _ok_issue(f"- [ ] {_CRITERION_A}\n- [ ] {_CRITERION_B}\n")})
    ctx = _intent_context(tmp_path, {"acceptance_criteria": [_CRITERION_A]})

    first_stubs = _LoopStubs()
    first_stubs.github.cli = responder
    with first_stubs:
        run_review_loop(ctx, target=EXEC_TARGET, max_iterations=1)

    second_stubs = _LoopStubs()
    second_stubs.github.cli = responder
    second_stubs.github.prs[EXEC_TARGET] = 1
    with second_stubs:
        res = run_review_loop(ctx, target=EXEC_TARGET, max_iterations=1)

    assert res["consensus"]["approved"] is True
    updated_body = _pr_opens(second_stubs.github)[0][3]
    assert "Refs #1958" in updated_body
    assert "Closes #1958" not in updated_body


def test_foreign_closing_keyword_is_not_rewritten_and_still_refused_by_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_reviewers(monkeypatch)
    _pin_origin(monkeypatch)
    responder = _IssueResponder({(None, "1958"): _ok_issue(f"- [ ] {_CRITERION_A}\n- [ ] {_CRITERION_B}\n")})
    stubs = _LoopStubs()
    stubs.github.cli = responder
    ctx = _intent_context(
        tmp_path,
        {
            "work_item": None,
            "acceptance_criteria": [_CRITERION_A],
            "description": "Also Closes #999 by mistake.",
        },
        closing_issue=f"{_ORIGIN}#1958",
    )

    with stubs:
        res = run_review_loop(ctx, target=EXEC_TARGET, max_iterations=1)

    assert res["consensus"]["approved"] is False
    assert res["total_iterations"] == 0
    assert res["error"] == f"PR create failed for '{EXEC_TARGET}': " + refusal_message(
        f"{_ORIGIN}#1958", [f"{_ORIGIN}#999"]
    )
    assert _pr_opens(stubs.github) == []


def test_disallowed_pr_never_calls_github(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_reviewers(monkeypatch)
    _pin_origin(monkeypatch)
    monkeypatch.setattr(
        "sandbox_executor.flow.review.loop_iteration._resolve_reviewed_target",
        lambda *_a: (None, "cannot resolve target"),
    )
    responder = _IssueResponder({})
    stubs = _LoopStubs()
    stubs.github.cli = responder
    ctx = _intent_context(tmp_path, {"acceptance_criteria": [_CRITERION_A]})

    with stubs:
        run_review_loop(ctx, target=EXEC_TARGET, max_iterations=1)

    assert responder.calls == []
    assert not any("Could not read linked issue" in line for line in ctx.logs)
    assert _pr_opens(stubs.github) == []


def test_split_part_plan_branch_pr_skips_partial_intent_refs_and_github_view(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_reviewers(monkeypatch)
    _pin_origin(monkeypatch)
    part = SplitPart(plan_branch="plan/demo", slug="part-1", description="Deliver part 1", earlier=(), later=())
    monkeypatch.setattr(pr_closing_keyword, "_split_part_of", lambda *_a: part)
    responder = _IssueResponder({})
    stubs = _LoopStubs()
    stubs.github.cli = responder
    ctx = _intent_context(tmp_path, {"acceptance_criteria": [_CRITERION_A], "target_branch": "origin/plan/demo"})

    with stubs:
        res = run_review_loop(ctx, target=EXEC_TARGET, max_iterations=1)

    assert res["consensus"]["approved"] is True
    assert responder.calls == []
    body = _pr_opens(stubs.github)[0][3]
    assert body == _expected_generated_body(ctx, _ORIGIN)
    assert "Closes #1958" in body


def test_same_repo_issue_view_payload_is_cached_once_for_read_asked_issue_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_reviewers(monkeypatch)
    _pin_origin(monkeypatch)
    responder = _IssueResponder({(None, "1958"): _ok_issue(f"- [ ] {_CRITERION_A}\n- [ ] {_CRITERION_B}\n")})
    stubs = _LoopStubs()
    stubs.github.cli = responder
    ctx = _intent_context(tmp_path, {"acceptance_criteria": [_CRITERION_A]})

    with stubs:
        res = run_review_loop(ctx, target=EXEC_TARGET, max_iterations=1)

    assert res["consensus"]["approved"] is True
    assert responder.calls == [["issue", "view", "1958", "--json", "body,comments"]]

    first_state = read_asked_issue_state(ctx, stubs.github, "1")
    assert isinstance(first_state, AskedIssueState)
    assert first_state.criteria == [_CRITERION_A]
    assert len(responder.calls) == 1

    second_state = read_asked_issue_state(ctx, stubs.github, "1")
    assert isinstance(second_state, AskedIssueState)
    assert second_state.criteria == [_CRITERION_A]
    assert len(responder.calls) == 2


def test_cross_repo_view_does_not_cache_same_repo_and_failed_view_clears_stale_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_reviewers(monkeypatch)
    _pin_origin(monkeypatch)
    cross_responder = _IssueResponder(
        {
            ("other-owner/other-repo", "88"): _ok_issue(f"- [ ] {_CRITERION_A}\n- [ ] {_CRITERION_B}\n"),
            (None, "88"): _ok_issue(f"- [ ] {_CRITERION_A}\n"),
        }
    )
    cross_stubs = _LoopStubs()
    cross_stubs.github.cli = cross_responder
    cross_ctx = _intent_context(
        tmp_path / "cross",
        {"work_item": 88, "acceptance_criteria": [_CRITERION_A]},
        closing_issue="other-owner/other-repo#88",
    )

    with cross_stubs:
        cross_res = run_review_loop(cross_ctx, target=EXEC_TARGET, max_iterations=1)

    assert cross_res["consensus"]["approved"] is True
    assert cross_responder.calls == [
        ["issue", "view", "88", "--repo", "other-owner/other-repo", "--json", "body,comments"]
    ]
    same_repo_state = read_asked_issue_state(cross_ctx, cross_stubs.github, "1")
    assert isinstance(same_repo_state, AskedIssueState)
    assert cross_responder.calls == [
        ["issue", "view", "88", "--repo", "other-owner/other-repo", "--json", "body,comments"],
        ["issue", "view", "88", "--json", "body,comments"],
    ]

    fail_responder = _IssueResponder(
        {(None, "1958"): subprocess.CompletedProcess(["gh"], 1, stdout="", stderr="HTTP 503")}
    )
    fail_stubs = _LoopStubs()
    fail_stubs.github.cli = fail_responder
    fail_ctx = _intent_context(tmp_path / "fail", {"acceptance_criteria": [_CRITERION_A]})
    _cache_issue_view(fail_ctx, fail_stubs.github, 1958, {"body": f"- [ ] {_CRITERION_A}\n", "comments": []})

    with fail_stubs:
        fail_res = run_review_loop(fail_ctx, target=EXEC_TARGET, max_iterations=1)

    assert fail_res["consensus"]["approved"] is True
    assert len(fail_responder.calls) == 1
    after_failure = read_asked_issue_state(fail_ctx, fail_stubs.github, "1")
    assert isinstance(after_failure, str)
    assert "could not be read" in after_failure
    assert len(fail_responder.calls) == 2


def test_partial_intent_files_have_no_docstrings_or_explanatory_comments() -> None:
    paths = (
        Path(pr_closing_keyword.__file__),
        Path(__file__).resolve(),
        Path(__file__).resolve().parents[2] / "cli" / "test_flow_partial_intent_closing.py",
    )
    for source_path in paths:
        source = source_path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(source_path))
        for node in ast.walk(tree):
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                assert ast.get_docstring(node) is None, f"docstring found in {source_path}"
        for tok in tokenize.generate_tokens(io.StringIO(source).readline):
            if tok.type == tokenize.COMMENT:
                assert tok.string.lstrip().startswith("# why:"), f"non-why comment in {source_path}:{tok.start[0]}"
