from __future__ import annotations

import argparse
import ast
import json
import subprocess
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.entrypoint import review_loop, review_loop_resolver, review_loop_test_repair
from sandbox_executor.entrypoint.contradicting_test_proof import weakenings
from sandbox_executor.entrypoint.test_run_entries import RESOLVER_PRE_PUSH_RUNS
from sandbox_executor.entrypoint.weakened_test_rules import CHECK_RULE, CONSTANT_RULE, STRUCTURE_RULE
from sandbox_executor.flow import (
    FlowContext,
    FlowStage,
    StageResult,
    StageStatus,
    in_flight,
    run_review_loop,
    serialize_open,
)
from sandbox_executor.flow.checkpoint import save_checkpoint
from sandbox_executor.flow.github import merge
from sandbox_executor.flow.in_flight import AdmissionUnavailable, InFlightFlow
from sandbox_executor.flow.review import handed_on_patch, out_of_touch_set_rounds
from sandbox_executor.flow.review.contradicting_test_widening import _pre_resolver_refusal, _recorded_files
from sandbox_executor.flow.review.resolver import ResolverInput, ResolverOutcome, _dispatch_review_resolver
from sandbox_executor.out_of_touch_set_evidence import (
    CONTRADICTING_TEST_PROOF_FILE,
    CONTRADICTING_TEST_PROOF_VERSION,
    CONTRADICTING_TEST_REASON,
)
from sandbox_executor.review_ensemble import (
    ParsedTrailer,
    ReviewCounts,
    ReviewerResult,
    ReviewerVerdict,
    ReviewFinding,
    reviewer_report_rel,
)
from sandbox_executor.review_report import FindingRow
from sandbox_executor.review_target import ReviewTarget
from sandbox_executor.saved_fix_handover import handover_waits
from sandbox_executor.touch_set import TouchSet, TouchSetEntry

from tests.flow.helpers import OTHER_HEAD, OTHER_PLAN, FakeGh, _git
from tests.flow.review.test_loop_out_of_touch_set import PLAN_ROW, _seed_plan_rows
from tests.review_fakes import FakeEnsemble, with_clean_peers
from tests.review_flow_repo import flow_worktree_copy, plan_rows_on_origin
from tests.review_loop_stubs import EXEC_TARGET, _ensemble_ctx, _LoopStubs
from tests.test_resolver_real_failures import _PYPROJECT, enable_real_resolver
from tests.test_widened_test_guard import Repair, _repaired

STORE = "src/store.py"
STORE_ON_MAIN = 'def title_of(row):\n    return row["name"]\n'
STORE_ON_BRANCH = 'def title_of(row):\n    return row["title"]\n'
STORE_RESOLVED = 'def title_of(row):\n    return str(row["title"])\n'
CONTRADICTING = "tests/test_store_rows.py"
CONTRADICTING_ON_MAIN = """\
import pytest

from src.store import title_of


@pytest.fixture
def row():
    return {"name": "first"}


def test_reads_the_title(row):
    assert title_of(row) == "first"
"""
CONTRADICTING_REPAIRED = CONTRADICTING_ON_MAIN.replace('"name"', '"title"')
CONTRADICTING_WEAKENED = CONTRADICTING_ON_MAIN.replace('assert title_of(row) == "first"', "assert row")
REVIEWED = ["src/app.py", STORE]
TOUCH_SET = [{"path": path} for path in REVIEWED]
INTENT = {"scope": REVIEWED}
NEEDS_CONTRADICTING = f"requires out-of-touch-set edit: {CONTRADICTING}"

HIDDEN_ON_MAIN = CONTRADICTING_ON_MAIN.replace(
    "from src.store import title_of", 'title_of = import_module(".".join(("src", "store"))).title_of'
).replace("import pytest", "from importlib import import_module\n\nimport pytest")
HIDDEN_REPAIRED = HIDDEN_ON_MAIN.replace('"name"', '"title"')
HELD = "tests/test_store_titles.py"
APP_RESOLVED = "x = 2\n"

REAL_DISCOVERY = in_flight.discover_in_flight_flows
REAL_REPAIR_TURNS = review_loop_test_repair.MAX_TEST_REPAIR_TURNS

AgentTurn = Callable[[Path], str | None]


def _write(work: Path, files: dict[str, str]) -> None:
    for name, content in files.items():
        (work / name).parent.mkdir(parents=True, exist_ok=True)
        (work / name).write_text(content, encoding="utf-8")


def _commit(work: Path, files: dict[str, str], message: str) -> None:
    _write(work, files)
    _git(work, "add", "--", *files)
    _git(work, "commit", "-q", "-m", message)


def _push_main(work: Path, files: dict[str, str]) -> None:
    _git(work, "checkout", "-q", "main")
    _commit(work, files, "main moves on")
    _git(work, "push", "-q", "origin", "main")
    _git(work, "checkout", "-q", EXEC_TARGET)


def _merge_main_with_contradicting_test(work: Path, files: dict[str, str] | None = None) -> None:
    ignored = "holon-knowledge/.index/\n.holon/\n__pycache__/\n"
    _push_main(work, {".gitignore": ignored, "pyproject.toml": _PYPROJECT, STORE: STORE_ON_MAIN})
    _git(work, "merge", "-q", "--no-edit", "main")
    _commit(work, {STORE: STORE_ON_BRANCH}, "read the title")
    _push_main(work, files or {CONTRADICTING: CONTRADICTING_ON_MAIN})
    _git(work, "merge", "-q", "--no-edit", "main")
    _seed_plan_rows(work, [{**PLAN_ROW, "touch_set": TOUCH_SET}])


def edits(files: dict[str, str], evidence: str | None = None) -> AgentTurn:
    def turn(work: Path) -> str | None:
        _write(work, files)
        return evidence

    return turn


LEAVES_THE_TEST = edits({STORE: STORE_RESOLVED})
ASKS_FOR_THE_TEST = edits({"src/app.py": APP_RESOLVED, STORE: STORE_RESOLVED}, NEEDS_CONTRADICTING)
ONLY_REPORTS = edits({STORE: STORE_RESOLVED}, NEEDS_CONTRADICTING)
WEAKENS_THE_TEST = edits({STORE: STORE_RESOLVED, CONTRADICTING: CONTRADICTING_WEAKENED})
REPAIRS_THE_TEST = edits({"src/app.py": APP_RESOLVED, STORE: STORE_RESOLVED, CONTRADICTING: CONTRADICTING_REPAIRED})


class _ContainerResolver:
    def __init__(self, work: Path, monkeypatch: pytest.MonkeyPatch, passes: list[AgentTurn]) -> None:
        self.work, self.passes = work, passes
        self.payloads: list[dict[str, Any]] = []
        self.outcomes: list[dict[str, Any]] = []
        self.prompts: list[list[str]] = []
        self.real_run = review_loop.run_cmd
        monkeypatch.setattr(review_loop, "run_cmd", self._run_without_lint)
        monkeypatch.setattr(review_loop_resolver, "run_budgeted_turn", self._agent_turn)

    def _run_without_lint(self, args: list[str], *positional: Any, **options: Any) -> Any:
        if args[-2:] == ["task", "lint"]:
            return subprocess.CompletedProcess(args, 0, "", "")
        return self.real_run(args, *positional, **options)

    def _agent_turn(self, _repo: str, _agent: str, _model: str, prompt: str, *_rest: Any) -> None:
        self.prompts[-1].append(prompt)
        evidence = self.passes[len(self.payloads) - 1](self.work)
        payload = self.payloads[-1]
        answers = [{**row, "disposition": "applied"} for row in payload["findings"]]
        if evidence:
            answers[0].update(disposition="open", evidence=evidence)
        target = self.work / ".holon" / "review" / f"iter-{payload['iteration']}" / "dispositions.json"
        target.write_text(json.dumps({"dispositions": answers}), encoding="utf-8")

    def __call__(self, _role: str, _runner: str, _model: str, positional: list[str], **options: Any) -> int:
        assert "--resolve" in positional
        result_file = Path(options["result_file"])
        self.payloads.append(json.loads(result_file.read_text(encoding="utf-8")))
        self.prompts.append([])
        args = argparse.Namespace(
            findings_file=str(result_file),
            result_file=str(result_file),
            iteration=self.payloads[-1]["iteration"],
            dry_run=False,
            target=EXEC_TARGET,
            json=False,
            targeted_review_tests=True,
        )
        with pytest.raises(SystemExit) as stopped:
            review_loop._run_resolver_mode(args, str(self.work), EXEC_TARGET, "fake-agent", "fake-model")
        self.outcomes.append(json.loads(result_file.read_text(encoding="utf-8")))
        return int(stopped.value.code or 0)

    def touch_sets(self) -> list[list[str]]:
        return [payload["touch_set"] for payload in self.payloads]


def _branch_worktree(tmp_path: Path, copies: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    enable_real_resolver(monkeypatch)
    # why: each repair turn runs the failing tests five more times, and only the repair itself depends on these turns.
    monkeypatch.setattr(review_loop_test_repair, "MAX_TEST_REPAIR_TURNS", 0)
    RESOLVER_PRE_PUSH_RUNS.clear()
    monkeypatch.setattr(in_flight, "discover_in_flight_flows", lambda *_args, **_options: [])
    _, worktree = flow_worktree_copy(copies, tmp_path)
    return worktree


@pytest.fixture
def work(tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    worktree = _branch_worktree(tmp_path, tmp_path_factory, monkeypatch)
    _merge_main_with_contradicting_test(worktree)
    return worktree


def _run_loop(
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    passes: list[AgentTurn],
    intent: dict[str, Any] | None = None,
    carried: tuple[FindingRow, ...] = (),
) -> tuple[dict[str, Any], FlowContext, _ContainerResolver]:
    def real_head(_repo_dir: str, review_target: str) -> tuple[ReviewTarget, None]:
        return ReviewTarget(review_target, review_target, _git(work, "rev-parse", "HEAD")), None

    resolver = _ContainerResolver(work, monkeypatch, passes)
    ctx = _ensemble_ctx(work, intent_data=intent or INTENT)
    ctx.dispatcher = resolver
    ctx.carried_review_findings = serialize_open(carried, {})

    def dispatch_container(
        target: ReviewTarget, iteration: int, findings: Any, action_ids: Any, rejected_findings: Any
    ) -> ResolverOutcome:
        resolver_input = ResolverInput(findings, action_ids, tuple(rejected_findings))
        return _dispatch_review_resolver(ctx, target, iteration, resolver_input)

    first_pass = with_clean_peers([] if carried else [_reviewer_of_both_files()])
    ensemble = FakeEnsemble(lambda _size: first_pass if not ensemble.calls[1:] else with_clean_peers([]))
    monkeypatch.setattr("sandbox_executor.flow.review.loop_iteration._resolve_reviewed_target", real_head)
    with _LoopStubs():
        res = run_review_loop(
            ctx,
            target=EXEC_TARGET,
            max_iterations=2,
            ensemble_size=3,
            run_ensemble_fn=ensemble,
            run_resolver_fn=dispatch_container,
        )
    return res, ctx, resolver


def _reviewer_of_both_files() -> ReviewerResult:
    findings = tuple(ReviewFinding("important", path, 1, f"the handler in {path} is wrong") for path in REVIEWED)
    parsed = ParsedTrailer(ReviewerVerdict.CHANGES_REQUESTED, ReviewCounts(important=2), findings)
    return ReviewerResult.completed(1, "fake-agent", "fake-model", reviewer_report_rel(1, 1), "report", parsed)


@pytest.mark.parametrize("first_pass", [LEAVES_THE_TEST, ONLY_REPORTS], ids=["leaves-it-alone", "only-reports-it"])
def test_a_test_from_main_that_contradicts_the_change_is_added_repaired_and_reviewed(
    first_pass: AgentTurn, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(review_loop_test_repair, "MAX_TEST_REPAIR_TURNS", REAL_REPAIR_TURNS)

    res, ctx, resolver = _run_loop(work, monkeypatch, [first_pass, REPAIRS_THE_TEST])

    halted = [line for line in ctx.logs if "resolver failed" in line]
    assert (halted, res["resolver_error"]) == ([], None)
    assert [payload["iteration"] for payload in resolver.payloads] == [1, 1]
    assert resolver.touch_sets() == [REVIEWED, [*REVIEWED, CONTRADICTING]]
    correction = plan_rows_on_origin(work)[-1]
    assert correction["touch_set"] == [*TOUCH_SET, {"path": CONTRADICTING}]
    assert _git(work, "show", f"refs/remotes/origin/{EXEC_TARGET}:{CONTRADICTING}") == CONTRADICTING_REPAIRED.strip()
    assert sum("Starting review iteration" in line for line in ctx.logs) == 2
    assert correction["scope_widening"] == [
        {"path": CONTRADICTING, "reason": f"finding R1-F1: {CONTRADICTING_TEST_REASON}", "stage": "review"}
    ]


def test_the_second_pass_gets_the_edits_that_the_failed_pass_left(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    handed_on: list[str] = []

    def repair(repo: Path) -> None:
        handed_on.append((repo / ".holon" / "review" / "rejected" / "saved-fix.patch").read_text(encoding="utf-8"))
        REPAIRS_THE_TEST(repo)

    _res, ctx, resolver = _run_loop(work, monkeypatch, [LEAVES_THE_TEST, repair])

    first, second = resolver.prompts[0][0], resolver.prompts[1][0]
    assert "Saved fix of the stopped resolver" in second and "Saved fix" not in first
    assert STORE_RESOLVED.splitlines()[1] in handed_on[0]
    assert "saved_resolver_fix" not in ctx.review_state
    assert not handover_waits(str(work))


def test_a_landed_pass_drops_the_saved_edits_that_could_not_be_handed_on(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(handed_on_patch, "write_handover", lambda *_args: False)

    res, ctx, resolver = _run_loop(work, monkeypatch, [LEAVES_THE_TEST, REPAIRS_THE_TEST])

    assert res["resolver_error"] is None and "Saved fix" not in resolver.prompts[1][0]
    assert any("could not be handed to the next resolver pass" in line for line in ctx.logs)
    assert "saved_resolver_fix" not in ctx.review_state


def _assert_halted(work: Path, run: tuple[dict[str, Any], FlowContext, _ContainerResolver], *named: str) -> None:
    res, ctx, _resolver = run
    halted = [line for line in ctx.logs if "resolver failed" in line]
    assert len(halted) == 1 and all(text in halted[0] and text in res["resolver_error"] for text in named)
    assert sum("Starting review iteration" in line for line in ctx.logs) == 1
    assert Path(ctx.review_state["saved_resolver_fix"]).is_file()
    assert not handover_waits(str(work))
    on_origin = _git(work, "show", f"refs/remotes/origin/{EXEC_TARGET}:{CONTRADICTING}")
    assert on_origin == CONTRADICTING_ON_MAIN.strip()


@pytest.mark.parametrize("second_pass", [LEAVES_THE_TEST, WEAKENS_THE_TEST], ids=["leaves-it-alone", "weakens-it"])
def test_a_second_pass_that_does_not_repair_the_added_test_halts(
    second_pass: AgentTurn, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = _run_loop(work, monkeypatch, [LEAVES_THE_TEST, second_pass])

    _assert_halted(work, run, "weakened_test_violation" if second_pass is WEAKENS_THE_TEST else CONTRADICTING)
    assert len(run[2].payloads) == 2 and len(plan_rows_on_origin(work)) == 2


PULL_REQUEST = InFlightFlow("pull request #7 (branch other)", "other", changed_files=(CONTRADICTING,), number=7)
LOCAL_FLOW = InFlightFlow("local flow on branch other", "other", declared=TouchSet((TouchSetEntry("tests/"),)))
UNREADABLE_FLOW = InFlightFlow("local flow on branch other", "other")


@pytest.mark.parametrize(
    ("found", "reason"),
    [
        ([PULL_REQUEST], f"it is held by {PULL_REQUEST.label}"),
        ([UNREADABLE_FLOW, LOCAL_FLOW], f"it is held by {LOCAL_FLOW.label}"),
        ([UNREADABLE_FLOW], f"the touch set of {UNREADABLE_FLOW.label} could not be read"),
        (AdmissionUnavailable("gh pr list failed"), "the files held by other flows could not be read: gh pr list"),
    ],
    ids=["pull-request", "local-flow", "unreadable-flow", "no-discovery"],
)
def test_a_test_that_another_flow_may_hold_is_not_added(
    found: list[InFlightFlow] | AdmissionUnavailable, reason: str, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(in_flight, "discover_in_flight_flows", lambda *_args, **_options: found)

    run = _run_loop(work, monkeypatch, [LEAVES_THE_TEST])

    _assert_halted(work, run, CONTRADICTING, reason)
    assert len(run[2].payloads) == len(plan_rows_on_origin(work)) == 1


def test_a_pull_request_of_the_own_flow_does_not_hold_the_test(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    listed = [{"number": 9, "headRefName": EXEC_TARGET, "baseRefName": "main"}]

    def run_gh(args: list[str], _cwd: str) -> subprocess.CompletedProcess[str]:
        assert args[:2] == ["pr", "list"]
        return subprocess.CompletedProcess(args, 0, json.dumps(listed), "")

    monkeypatch.setattr(in_flight, "discover_in_flight_flows", REAL_DISCOVERY)
    monkeypatch.setattr(merge, "gh_runner", lambda *_args: run_gh)

    res, _ctx, resolver = _run_loop(work, monkeypatch, [LEAVES_THE_TEST, REPAIRS_THE_TEST])

    assert res["resolver_error"] is None
    assert resolver.touch_sets()[1] == [*REVIEWED, CONTRADICTING]


def test_a_test_in_the_touch_set_of_a_local_flow_with_a_pull_request_is_not_added(
    work: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    intent, plan_id, _ = OTHER_PLAN.split("/")
    row = {"plan_id": plan_id, "intent_branch": f"{intent}/_", "touch_set": [{"path": "tests/"}]}
    _git(work, "checkout", "-q", "-b", OTHER_PLAN)
    _commit(work, {"holon-knowledge/ledger/plans.jsonl": f"{json.dumps(row)}\n"}, "other plan")
    _git(work, "checkout", "-q", EXEC_TARGET)
    other = tmp_path / "other-worktree"
    _git(work, "worktree", "add", "-q", "--detach", str(other))
    holder = FlowContext(target_worktree=str(other), intent_data={"slug": "other"}, plan_branch=OTHER_PLAN)
    for stage in (FlowStage.INTENT, FlowStage.PLAN):
        holder.stage_results[stage.value] = StageResult(stage=stage, status=StageStatus.SUCCESS)
    save_checkpoint(holder)
    gh = FakeGh([{"number": 7, "headRefName": OTHER_HEAD, "baseRefName": "main"}], {7: ["src/other.py"]})
    monkeypatch.setattr(in_flight, "discover_in_flight_flows", REAL_DISCOVERY)
    monkeypatch.setattr(merge, "gh_runner", lambda *_args: gh)

    run = _run_loop(work, monkeypatch, [LEAVES_THE_TEST])

    _assert_halted(work, run, CONTRADICTING, f"it is held by local flow on branch {OTHER_PLAN}")
    assert len(run[2].payloads) == len(plan_rows_on_origin(work)) == 1


def test_an_excluded_test_is_not_added(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    intent = {**INTENT, "out_of_scope": ["tests/"]}

    run = _run_loop(work, monkeypatch, [LEAVES_THE_TEST], intent)

    _assert_halted(work, run, CONTRADICTING, "excluded by the intent")
    assert len(run[2].payloads) == len(plan_rows_on_origin(work)) == 1


def test_a_test_that_was_added_once_is_not_added_again(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    added_before = {"path": CONTRADICTING, "reason": f"finding R0-F1: {CONTRADICTING_TEST_REASON}"}
    row = {**PLAN_ROW, "touch_set": TOUCH_SET, "ledger_revision": 2, "scope_expansion": [added_before]}
    _seed_plan_rows(work, [{**PLAN_ROW, "touch_set": TOUCH_SET}, row])

    run = _run_loop(work, monkeypatch, [LEAVES_THE_TEST])

    _assert_halted(work, run, f"widening already tried for {CONTRADICTING}")
    assert len(run[2].payloads) == 1 and len(plan_rows_on_origin(work)) == 2


def test_the_widening_counts_against_the_limit_of_the_round(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(out_of_touch_set_rounds, "_MAX_WIDENINGS_PER_ITERATION", 0)

    run = _run_loop(work, monkeypatch, [LEAVES_THE_TEST])

    _assert_halted(work, run, CONTRADICTING, "limit of 0 widenings per review iteration")


def test_a_free_test_is_added_while_a_held_one_is_refused(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    branch = _branch_worktree(tmp_path, tmp_path_factory, monkeypatch)
    _merge_main_with_contradicting_test(
        branch, {CONTRADICTING: CONTRADICTING_ON_MAIN, HELD: CONTRADICTING_ON_MAIN.replace("reads", "keeps")}
    )
    holder = InFlightFlow("pull request #8 (branch other)", "other", changed_files=(HELD,), number=8)
    monkeypatch.setattr(in_flight, "discover_in_flight_flows", lambda *_args, **_options: [holder])

    run = _run_loop(branch, monkeypatch, [LEAVES_THE_TEST, REPAIRS_THE_TEST])

    _assert_halted(branch, run, HELD, f"it is held by {holder.label}")
    assert run[2].touch_sets() == [REVIEWED, [*REVIEWED, CONTRADICTING]]


def test_a_sub_intent_adds_the_test_outside_its_root_scope(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    res, ctx, resolver = _run_loop(
        work, monkeypatch, [LEAVES_THE_TEST, REPAIRS_THE_TEST], {"root_scope": [*REVIEWED, "holon-knowledge/"]}
    )

    assert res["resolver_error"] is None and sum("Starting review iteration" in line for line in ctx.logs) == 2
    assert resolver.touch_sets() == [REVIEWED, [*REVIEWED, CONTRADICTING]]


@pytest.mark.parametrize(
    "first_pass",
    [ASKS_FOR_THE_TEST, edits({STORE: STORE_RESOLVED, CONTRADICTING: HIDDEN_REPAIRED})],
    ids=["names-it", "edits-it"],
)
def test_a_test_that_only_ci_runs_is_added_when_the_resolver_names_or_edits_it(
    first_pass: AgentTurn, tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    branch = _branch_worktree(tmp_path, tmp_path_factory, monkeypatch)
    _merge_main_with_contradicting_test(branch, {CONTRADICTING: HIDDEN_ON_MAIN})
    repair = edits({"src/app.py": "x = 3\n", CONTRADICTING: HIDDEN_REPAIRED})

    res, _ctx, resolver = _run_loop(branch, monkeypatch, [first_pass, repair])

    assert res["resolver_error"] is None and not res.get("blocked_on")
    assert resolver.outcomes[0]["failed_tests"] == []
    assert resolver.touch_sets() == [REVIEWED, [*REVIEWED, CONTRADICTING]]
    assert CONTRADICTING_TEST_REASON in plan_rows_on_origin(branch)[-1]["scope_widening"][0]["reason"]
    on_origin = _git(branch, "show", f"refs/remotes/origin/{EXEC_TARGET}:{CONTRADICTING}")
    assert on_origin == HIDDEN_REPAIRED.strip()


@pytest.mark.parametrize(
    ("intent", "path", "refusal"),
    [
        ({"root_scope": REVIEWED}, CONTRADICTING, None),
        ({"root_scope": REVIEWED}, "src/other.py", "outside the root scope"),
        ({"root_scope": REVIEWED, "reserved": ["tests/"]}, CONTRADICTING, "excluded by the intent"),
    ],
    ids=["test-file", "source-file", "excluded-test-file"],
)
def test_a_sub_intent_halts_before_the_pass_only_for_what_no_pass_can_prove(
    intent: dict[str, Any], path: str, refusal: str | None
) -> None:
    rt: Any = SimpleNamespace(context=SimpleNamespace(intent_data=intent))
    finding = FindingRow("R1-F1", "important", path, 1, (1,), "it contradicts the change", "repair it")

    refused = _pre_resolver_refusal(rt, [finding], TouchSet(tuple(TouchSetEntry(name) for name in REVIEWED)))

    assert (refused is None) if refusal is None else (refused is not None and refusal in refused[1])


def _record_proof(work: Path, **changes: Any) -> str:
    head = _git(work, "rev-parse", "HEAD")
    proof = {"version": CONTRADICTING_TEST_PROOF_VERSION, "iteration": 1, "head_sha": head, "files": [CONTRADICTING]}
    _write(work, {CONTRADICTING_TEST_PROOF_FILE: json.dumps({**proof, **changes})})
    return head


def test_a_proof_holds_when_only_ledger_rows_moved_the_head(work: Path) -> None:
    _record_proof(work)
    _commit(work, {"holon-knowledge/ledger/executions.jsonl": "{}\n"}, "ledger rows")

    assert _recorded_files(str(work), 1, _git(work, "rev-parse", "HEAD")) == (CONTRADICTING,)


@pytest.mark.parametrize(
    "changes",
    [
        {"version": 0},
        {"iteration": 2},
        {"head_sha": None},
        {"head_sha": "0" * 40},
        {"files": CONTRADICTING},
        {"files": [CONTRADICTING, STORE]},
        {"files": ["tests/../test_store_rows.py"]},
    ],
    ids=["version", "iteration", "no-head", "unknown-head", "shape", "no-test-file", "unsafe-path"],
)
def test_a_proof_that_does_not_fit_names_no_file(changes: dict[str, Any], work: Path) -> None:
    head = _record_proof(work, **changes)

    assert _recorded_files(str(work), 1, head) == ()


def test_a_missing_unreadable_or_older_proof_names_no_file(work: Path) -> None:
    head = _git(work, "rev-parse", "HEAD")
    assert _recorded_files(str(work), 1, head) == ()

    for content in ("{", "[]"):
        _write(work, {CONTRADICTING_TEST_PROOF_FILE: content})
        assert _recorded_files(str(work), 1, head) == ()

    _record_proof(work)
    _commit(work, {STORE: STORE_RESOLVED}, "newer code")
    assert _recorded_files(str(work), 1, _git(work, "rev-parse", "HEAD")) == ()


RECORDED = """\
import re
import time

from src.store import Store, load, run, save, title_of


def _check_sorted(found, expected):
    assert sorted(found) == sorted(expected)


def test_waits(monkeypatch):
    waits = []
    monkeypatch.setattr(time, "sleep", waits.append)
    run()
    assert waits == [5]
    assert len(waits) == 1


def test_seen():
    seen = None

    def read(path):
        nonlocal seen
        seen = path
        return seen

    load(read)
    assert seen == "a"


def test_wrapped(monkeypatch):
    in_order = ["in order"]
    assert sorted(title_of({"name": "a"})) == sorted(in_order)
    unique = ["unique"]
    assert set(title_of({"name": "b"})) == set(unique)
    counted = ["counted"]
    assert len(title_of({"name": "c"})) == len(counted)
    nested = ["nested"]
    assert title_of({"name": "d"}) == list(sorted(nested))
    joined = ["joined"]
    assert title_of({"name": "e"}) == ", ".join(joined)
    start = "start"
    assert title_of({"name": "f"}).startswith(start)
    pattern = "pattern"
    assert re.search(pattern, title_of({"name": "g"}))
    helped = ["helped"]
    _check_sorted(title_of({"name": "h"}), helped)


def test_input(row):
    name = "input"
    assert title_of({"name": name}) == name
    save(row)
    assert load() == row
    store = Store()
    store.add({"name": "i"})
    assert len(store) == 1
    rows = [{"name": "j"}]
    assert sorted(title_of(each) for each in rows) == ["j"]
    key = "key"
    assert store.get(key) == "k"
    found = load()
    assert found.title == "a"
"""
_WAITS_CHECK = "    assert waits == [5]\n"
_OVERWRITING = [
    *("waits = [5]", "waits = list((5,))", "waits = other = [5]", "waits, other = [5], 1", "waits: list = [5]"),
    *("waits[:] = [5]", "waits += [5]", "waits.append(5)", "waits.extend([5])", "waits.clear()", "del waits[:]"),
    *("waits = []", "for waits in [[5]]:\n        pass", "expected = [5]\n    waits = expected", "(waits := [5])"),
    *("waits = waits or [5]", "waits = waits[:1]", "waits = [each for each in waits if each == 5]"),
]
REFUSED_OVER_A_RESULT: dict[str, Repair] = {
    **{line: (_WAITS_CHECK, f"    {line}\n{_WAITS_CHECK}") for line in _OVERWRITING},
    "filled-from-the-start": ("waits = []", "waits = [5]"),
    "recorded-by-the-fake": ("seen = path", 'seen = "a"'),
    "set-from-the-start": ("seen = None", 'seen = "a"'),
    "input-replaced-before-its-check": ("    save(row)\n", '    save(row)\n    row = {"title": "a"}\n'),
}
REFUSED_IN_A_WRAPPED_CHECK = ["in order", "unique", "counted", "nested", "joined", "start", "pattern", "helped"]
ACCEPTED_NEXT_TO_A_RESULT: dict[str, Repair] = {
    "patched-name": ('"sleep"', '"wait"'),
    "recorder-of-another-form": ("waits.append)", "lambda seconds: waits.append(seconds))"),
    "value-that-is-also-an-input": ('name = "input"', 'name = "title"'),
    "item-of-a-fixture": ("    save(row)\n", '    row["title"] = "a"\n    save(row)\n'),
    "more-rows-in-an-object": ("    store = Store()\n", '    store = Store()\n    store.add({"title": "i"})\n'),
    "rows-of-a-wrapped-comprehension": ('{"name": "j"}', '{"title": "j"}'),
    "argument-of-a-method-named-like-a-builtin": ('key = "key"', 'key = "title"'),
    "attribute-of-another-object": (
        "    found = load()\n",
        '    given = Store()\n    given.title = "a"\n    save(given)\n    found = load()\n',
    ),
}


@pytest.mark.parametrize("repair", REFUSED_OVER_A_RESULT.values(), ids=REFUSED_OVER_A_RESULT)
def test_a_value_written_over_a_recorded_result_is_refused(repair: Repair) -> None:
    found = weakenings(ast.parse(RECORDED), ast.parse(_repaired(repair, RECORDED)))

    assert {weakening.rule for weakening in found} == {CONSTANT_RULE}


@pytest.mark.parametrize("expected", REFUSED_IN_A_WRAPPED_CHECK)
def test_a_changed_expected_value_inside_a_builtin_is_refused(expected: str) -> None:
    found = weakenings(ast.parse(RECORDED), ast.parse(_repaired((f'"{expected}"', '"other"'), RECORDED)))

    assert {weakening.rule for weakening in found} == {CONSTANT_RULE}


@pytest.mark.parametrize("repair", ACCEPTED_NEXT_TO_A_RESULT.values(), ids=ACCEPTED_NEXT_TO_A_RESULT)
def test_changed_set_up_next_to_a_recorded_result_breaks_no_rule(repair: Repair) -> None:
    assert weakenings(ast.parse(RECORDED), ast.parse(_repaired(repair, RECORDED))) == []


RECEIVED = """\
import json
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

from src.store import Store, load, make_store, open_store, run, save, title_of


class FakeSleep:
    def __init__(self):
        self.calls = []

    def __call__(self, seconds):
        self.calls.append(seconds)


def _new_store():
    return Store()


class TestStore:
    def setup_method(self):
        self.store = Store()
        self.seen = []

    def test_filled(self):
        self.store.add({"name": "attribute"})
        assert len(self.store) == 1

    def test_seen(self):
        run(self.seen.append)
        assert self.seen == [5]


def test_calls():
    sleep = FakeSleep()
    run(sleep)
    assert sleep.calls == [5]


def test_objects(tmp_path):
    with open_store(tmp_path) as opened:
        opened.add({"name": "opened"})
        assert len(opened) == 1
    made = make_store()
    made.add({"name": "made"})
    assert len(made) == 1
    local = _new_store()
    local.add({"name": "local"})
    assert len(local) == 1
    loaded = Store.from_path(tmp_path)
    loaded.add({"name": "loaded"})
    assert len(loaded) == 1
    typed: Store = Store()
    typed.add({"name": "typed"})
    assert len(typed) == 1


def test_received(row):
    save(row)
    assert row == {"title": "a"}


def test_local():
    row = {"name": "a"}
    save(row)
    assert load() == row


def test_fixture(given_row):
    save(given_row)
    assert load() == given_row


def test_found(tmp_path):
    found = load()
    assert found.title == "a"
    path = "path"
    assert title_of(found) == Path(path)
    counted = "counted"
    assert title_of(found) == Counter(counted)
    dumped = "dumped"
    assert title_of(found) == json.dumps(dumped)
    parsed = "parsed"
    assert title_of(found) == json.loads(parsed)
    missing = "missing"
    assert not set(title_of(found)).difference(missing)
    merged = "merged"
    assert set(title_of(found)).union(merged) == {"a"}
    common = "common"
    assert set(title_of(found)).intersection(common)
    times = "times"
    assert title_of(found).count(times) == 1
    position = "position"
    assert title_of(found).index(position) == 1
"""
_SAVED_ROW = '    save(row)\n    assert row == {"title": "a"}\n'
_CHANGED_AFTER_THE_CALL = [
    *('row["title"] = "a"', 'row.update({"title": "a"})', 'row.setdefault("title", "a")', 'row.add("a")'),
    *('row |= {"title": "a"}', 'row.pop("name")', 'row = {**row, "title": "a"}'),
]
_LOCAL_ROW = '    row = {"name": "a"}\n'
REFUSED_AFTER_THE_CALL: dict[str, Repair] = {
    **{line: (_SAVED_ROW, _SAVED_ROW.replace("\n", f"\n    {line}\n", 1)) for line in _CHANGED_AFTER_THE_CALL},
    "recorder-of-setup-method": ("self.seen = []", "self.seen = [5]"),
    "recorder-of-a-fake-class": ("self.calls = []", "self.calls = [5]"),
    "recorder-filled-by-the-fake": ("self.calls.append(seconds)", "self.calls.append(5)"),
    "recorder-set-from-outside": ("    run(sleep)\n", "    run(sleep)\n    sleep.calls = [5]\n"),
    "object-of-plain-values": ("    found = load()\n", '    found = load()\n    found = SimpleNamespace(title="a")\n'),
    "object-in-place-of-the-call": ("    found = load()\n", '    found = SimpleNamespace(title="a")\n'),
    "local-row-after-the-call": (
        "    save(row)\n    assert load() == row\n",
        '    save(row)\n    row["title"] = "a"\n    assert load() == row\n',
    ),
}
_WRAPPED = ["path", "counted", "dumped", "parsed", "missing", "merged", "common", "times", "position"]
_FILLED = ["attribute", "opened", "made", "local", "loaded", "typed"]
ACCEPTED_BEFORE_THE_CALL: dict[str, Repair] = {
    **{f"renamed-key-{name}": (f'"name": "{name}"', f'"title": "{name}"') for name in _FILLED},
    "item-of-a-local-row": (_LOCAL_ROW, f'{_LOCAL_ROW}    row["title"] = "a"\n'),
    "update-of-a-local-row": (_LOCAL_ROW, f'{_LOCAL_ROW}    row.update({{"title": "a"}})\n'),
    "renamed-key-of-a-local-row": (_LOCAL_ROW, '    row = {"title": "a"}\n'),
    "local-row-in-place-of-a-fixture": (
        "    save(given_row)\n",
        '    given_row = {"title": "a"}\n    save(given_row)\n',
    ),
}


@pytest.mark.parametrize("repair", REFUSED_AFTER_THE_CALL.values(), ids=REFUSED_AFTER_THE_CALL)
def test_a_result_that_is_replaced_after_the_call_or_outside_the_test_is_refused(repair: Repair) -> None:
    found = weakenings(ast.parse(RECEIVED), ast.parse(_repaired(repair, RECEIVED)))

    assert {weakening.rule for weakening in found} == {CONSTANT_RULE}


@pytest.mark.parametrize("expected", _WRAPPED)
def test_a_changed_expected_value_inside_a_building_call_is_refused(expected: str) -> None:
    found = weakenings(ast.parse(RECEIVED), ast.parse(_repaired((f'"{expected}"', '"other"'), RECEIVED)))

    assert {weakening.rule for weakening in found} == {CONSTANT_RULE}


@pytest.mark.parametrize("repair", ACCEPTED_BEFORE_THE_CALL.values(), ids=ACCEPTED_BEFORE_THE_CALL)
def test_changed_set_up_before_the_call_breaks_no_rule(repair: Repair) -> None:
    assert weakenings(ast.parse(RECEIVED), ast.parse(_repaired(repair, RECEIVED))) == []


GUARDED_CALLS = """\
import warnings
from unittest import mock

import pytest

from src.store import Store, load, title_of


def test_found(row):
    found = title_of(row)
    assert found == "a"


def test_direct():
    given = {"name": "direct"}
    assert title_of(given) == "a"


def test_missing():
    with pytest.raises(KeyError):
        title_of({"name": None})


def test_old():
    with pytest.warns(UserWarning):
        load("old")


def test_opened(tmp_path):
    store = Store.open(tmp_path)
    store.add({"name": "opened"})
    assert len(store) == 1
"""
_FOUND = "    found = title_of(row)\n"
_MISSING = '        title_of({"name": None})\n'
_FIRST_TEST = "def test_found(row):\n"
_REPLACING = [
    *("title_of(row) or 'a'", "title_of(row) and 'a'", "title_of(row) if row else 'a'", "str(title_of(row) or 'a')"),
    *("mock.ANY", "[mock.ANY]", "title_of(row) or mock.ANY", "title_of({**row, 'title': mock.ANY})"),
]
REFUSED_AROUND_A_CALL: dict[str, tuple[Repair, str]] = {
    **{value: ((_FOUND, f"    found = {value}\n"), CONSTANT_RULE) for value in _REPLACING},
    "imported-any": ((_FOUND, "    from unittest.mock import ANY\n\n    found = ANY\n"), CONSTANT_RULE),
    "any-in-the-input": (('{"name": "direct"}', '{"title": mock.ANY}'), CONSTANT_RULE),
    "shadowed-by-a-function": (
        (_FIRST_TEST, f'def title_of(row):\n    return row["title"]\n\n\n{_FIRST_TEST}'),
        STRUCTURE_RULE,
    ),
    "function-in-place-of-the-import": (
        ("load, title_of\n", 'load\n\n\ndef title_of(row):\n    return row["title"]\n'),
        STRUCTURE_RULE,
    ),
    "shadowed-by-a-lambda": ((_FIRST_TEST, f"title_of = lambda row: 'a'\n\n\n{_FIRST_TEST}"), STRUCTURE_RULE),
    "shadowed-in-a-test": ((_FOUND, f"    title_of = str\n{_FOUND}"), STRUCTURE_RULE),
    "shadowed-in-a-warns-block": (
        ("def test_old():\n", "def load(name):\n    warnings.warn(name, stacklevel=1)\n\n\ndef test_old():\n"),
        STRUCTURE_RULE,
    ),
    "statement-before-the-call": ((_MISSING, f"        {{}}['name']\n{_MISSING}"), CHECK_RULE),
    "set-up-moved-into-the-block": (
        (_MISSING, '        row = {"title": None}\n        title_of(row)\n'),
        CHECK_RULE,
    ),
    "statement-after-the-call": ((_MISSING, f"{_MISSING}        {{}}['name']\n"), CHECK_RULE),
    "subscript-in-an-argument": (('title_of({"name": None})', 'title_of({}["name"])'), CHECK_RULE),
    "call-in-an-argument": (('title_of({"name": None})', 'title_of({}.pop("name"))'), CHECK_RULE),
    "call-around-the-call": (('title_of({"name": None})', 'dict(title_of({"name": None}))'), CHECK_RULE),
    "call-in-a-warns-block": (('load("old")', 'load(warnings.warn("old", stacklevel=1))'), CHECK_RULE),
}
ACCEPTED_AROUND_A_CALL: dict[str, Repair] = {
    "object-of-a-method-named-like-a-builtin": ('{"name": "opened"}', '{"title": "opened"}'),
    "fallback-in-the-input": ("title_of(row)", 'title_of(row or {"title": "a"})'),
    "fallback-before-the-call": (_FOUND, f'    row = row or {{"title": "a"}}\n{_FOUND}'),
    "constant-of-another-class": ('{"name": "direct"}', '{"title": "direct", "kind": Kind.ANY}'),
    "method-of-a-fake-with-the-name-of-an-import": (
        _FIRST_TEST,
        f"class FakeStore:\n    def title_of(self):\n        return 'b'\n\n\n{_FIRST_TEST}",
    ),
    "built-value-in-a-raises-block": ('{"name": None}', "dict(title=None, store=Store())"),
    "set-up-before-a-raises-block": (
        f"    with pytest.raises(KeyError):\n{_MISSING}",
        '    row = {"titles": {"a": None}}["titles"]\n    with pytest.raises(KeyError):\n        title_of(row)\n',
    ),
    "added-raises-block": (
        "def test_old():\n",
        "def test_empty():\n    with pytest.raises(KeyError):\n        title_of({}['title'])\n\n\ndef test_old():\n",
    ),
}


@pytest.mark.parametrize(("repair", "rule"), REFUSED_AROUND_A_CALL.values(), ids=REFUSED_AROUND_A_CALL)
def test_a_repair_that_keeps_the_check_away_from_the_code_is_refused(repair: Repair, rule: str) -> None:
    found = weakenings(ast.parse(GUARDED_CALLS), ast.parse(_repaired(repair, GUARDED_CALLS)))

    assert {weakening.rule for weakening in found} == {rule}


@pytest.mark.parametrize("repair", ACCEPTED_AROUND_A_CALL.values(), ids=ACCEPTED_AROUND_A_CALL)
def test_changed_set_up_around_a_call_breaks_no_rule(repair: Repair) -> None:
    assert weakenings(ast.parse(GUARDED_CALLS), ast.parse(_repaired(repair, GUARDED_CALLS))) == []
