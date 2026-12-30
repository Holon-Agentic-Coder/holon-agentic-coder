from __future__ import annotations

import json
import stat
import sys
import threading
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.agent_runner import ClaudeAgentRunner
from sandbox_executor.flow import FlowContext, load_checkpoint, save_checkpoint
from sandbox_executor.flow.review.loop import _run_engine_review_loop
from sandbox_executor.flow.review.reviewer_concurrency import resolve_reviewer_concurrency
from sandbox_executor.flow_observability import DEFAULT_LOG_RELPATH, read_observability_rows
from sandbox_executor.git import run_git
from sandbox_executor.review_ensemble import (
    ConsensusVerdict,
    ParsedTrailer,
    ReviewCounts,
    ReviewerStatus,
    ReviewerVerdict,
    ReviewFinding,
    ReviewRequest,
    decide_consensus,
    render_review_trailer,
    run_ensemble,
)
from sandbox_executor.review_ensemble_isolation import unlistable_reviewer_root
from sandbox_executor.turns import TurnResult

from tests.review_fakes import commit_reviewed_repo

REVIEWERS = 3
SHARED_VENV = "/shared/venv"
LIST_REMOTE_REFS = ["for-each-ref", "--format=%(refname) %(objectname)", "refs/remotes"]
CLEAN_REPORT = (
    "# Review\n\nThe change does what its description says.\n\n"
    + render_review_trailer(ParsedTrailer(ReviewerVerdict.APPROVED, ReviewCounts()))
    + "\n"
)
NIT_REPORT = (
    "# Review\n\nOne name could be clearer.\n\n"
    + render_review_trailer(
        ParsedTrailer(
            ReviewerVerdict.CHANGES_REQUESTED, ReviewCounts(nit=1), (ReviewFinding("nit", "app.py", 1, "Rename x."),)
        )
    )
    + "\n"
)


@pytest.fixture
def request_on_git(tmp_path: Path) -> ReviewRequest:
    repo_dir = tmp_path / "repo"
    head_sha = commit_reviewed_repo(repo_dir)
    return ReviewRequest(str(repo_dir), head_sha, "origin/main", "Title", "Body", "diff --git a/app.py b/app.py\n", 1)


@dataclass
class _FakeRunner:
    agent: str

    def build_cmd(self, _model: str, _prompt_file: str, _intent_file: str | None, prompt: str) -> list[str]:
        return [self.agent, prompt]


@dataclass
class _HeldReviewers:
    everyone_wrote: threading.Barrier = field(default_factory=lambda: threading.Barrier(REVIEWERS))
    everyone_looked: threading.Barrier = field(default_factory=lambda: threading.Barrier(REVIEWERS))
    seen: list[dict[str, Any]] = field(default_factory=list)

    def __call__(self, cmd: list[str], *, cwd: str, watch_path: str, **_: Any) -> TurnResult:
        report = Path(watch_path)
        report.write_text(CLEAN_REPORT, encoding="utf-8")
        self.everyone_wrote.wait(timeout=30)
        private_dir = Path(cwd).parent
        self.seen.append(
            {
                "tree": cwd,
                "own_scratch": report.parent.name,
                "visible_scratch": sorted(path.name for path in report.parent.parent.iterdir()),
                "root_mode": stat.S_IMODE(private_dir.parent.stat().st_mode),
                "head": run_git(["rev-parse", "HEAD"], cwd=cwd).stdout.strip(),
                "remote_refs": run_git(LIST_REMOTE_REFS, cwd=cwd).stdout,
                "origin_url": run_git(["remote", "get-url", "origin"], cwd=cwd).stdout.strip(),
                "prompt": cmd[1].replace(report.parent.name, "reviewer-n"),
            }
        )
        self.everyone_looked.wait(timeout=30)
        return TurnResult(returncode=0)


def test_reviewers_in_flight_see_only_their_own_scratch(request_on_git: ReviewRequest) -> None:
    source = request_on_git.repo_dir
    run_git(["remote", "add", "origin", "https://example.invalid/holon.git"], cwd=source)
    held = _HeldReviewers()

    results = run_ensemble(
        request_on_git,
        agent="claude-agent",
        model="model-x",
        size=REVIEWERS,
        concurrency=REVIEWERS,
        turn_runner=held,
        runner_factory=_FakeRunner,
        template_text="Review inside `{repo_dir}`.",
    )

    assert [result.status for result in results] == [ReviewerStatus.COMPLETED] * REVIEWERS
    assert [look["visible_scratch"] for look in held.seen] == [[look["own_scratch"]] for look in held.seen]
    assert {look["own_scratch"] for look in held.seen} == {"reviewer-1", "reviewer-2", "reviewer-3"}
    trees = {look["tree"] for look in held.seen}
    assert len(trees) == REVIEWERS and source not in trees
    source_remote_refs = run_git(LIST_REMOTE_REFS, cwd=source).stdout
    assert "refs/remotes/origin/main " in source_remote_refs
    assert {look["remote_refs"] for look in held.seen} == {source_remote_refs}
    assert {look["head"] for look in held.seen} == {request_on_git.head_sha}
    assert {look["origin_url"] for look in held.seen} == {"https://example.invalid/holon.git"}
    assert {look["root_mode"] for look in held.seen} == {0o300}
    prompts = {look["prompt"] for look in held.seen}
    assert len(prompts) == 1 and "Review inside `.`." in prompts.pop()
    assert not any(Path(tree).exists() for tree in trees)
    assert not Path(source, "tmp", "review", "iter-1").exists()


def test_reviewer_root_cannot_be_listed_and_is_removed(tmp_path: Path) -> None:
    with unlistable_reviewer_root(str(tmp_path)) as root:
        assert stat.S_IMODE(Path(root).stat().st_mode) == 0o300
    assert not Path(root).exists()


CHILD_REVIEWER = """
import json, os, pathlib, subprocess, sys
prompt_file, probes, report = sys.argv[1:]
scratch = pathlib.Path(prompt_file).parent
git = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=True)
state = pathlib.Path(os.environ["CLAUDE_CONFIG_DIR"])
(state / "transcript.jsonl").write_text("private")
probe = {
    "cwd": os.getcwd(),
    "git": git.stdout.strip(),
    "venv": os.environ.get("UV_PROJECT_ENVIRONMENT"),
    "state": str(state),
    "temp": os.environ["CLAUDE_CODE_TMPDIR"],
}
pathlib.Path(probes, scratch.name + ".json").write_text(json.dumps(probe))
(scratch / "report.md").write_text(report)
"""


@pytest.mark.parametrize("shared_venv", [SHARED_VENV, None])
def test_concurrent_reviewer_children_run_in_their_own_tree_venv_and_agent_state(
    request_on_git: ReviewRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shared_venv: str | None
) -> None:
    if shared_venv is None:
        monkeypatch.delenv("UV_PROJECT_ENVIRONMENT", raising=False)
    else:
        monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", shared_venv)
    shared_state = tmp_path / "shared-state"
    shared_state.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(shared_state))
    probes = tmp_path / "probes"
    probes.mkdir()

    def child_runner(_agent: str) -> SimpleNamespace:
        return SimpleNamespace(
            build_cmd=lambda _model, prompt_file, _intent_file, _prompt: [
                sys.executable,
                "-c",
                CHILD_REVIEWER,
                prompt_file,
                str(probes),
                CLEAN_REPORT,
            ]
        )

    results = run_ensemble(
        request_on_git,
        agent="claude-agent",
        model="model-x",
        size=REVIEWERS,
        concurrency=REVIEWERS,
        runner_factory=child_runner,
    )

    assert [result.status for result in results] == [ReviewerStatus.COMPLETED] * REVIEWERS
    seen = [json.loads(path.read_text(encoding="utf-8")) for path in sorted(probes.iterdir())]
    assert len({probe["cwd"] for probe in seen}) == REVIEWERS
    assert all(probe["git"] == probe["cwd"] != request_on_git.repo_dir for probe in seen)
    if shared_venv is None:
        assert {probe["venv"] for probe in seen} == {None}
    else:
        assert len({probe["venv"] for probe in seen} | {SHARED_VENV}) == REVIEWERS + 1
    assert len({probe["state"] for probe in seen}) == len({probe["temp"] for probe in seen}) == REVIEWERS
    assert list(shared_state.iterdir()) == []
    turn_rows = read_observability_rows(Path(request_on_git.repo_dir) / DEFAULT_LOG_RELPATH)
    assert [row["stage"] for row in turn_rows] == ["review"] * REVIEWERS
    assert all({"tokens_cached_read", "tokens_cache_write"} <= row.keys() for row in turn_rows)


@pytest.mark.parametrize(
    ("agent", "layout"),
    [
        ("claude-agent", ("CLAUDE_CONFIG_DIR", ".claude", "settings.json", "projects")),
        ("codex", ("CODEX_HOME", ".codex", "auth.json", "sessions")),
        ("pi", ("PI_CODING_AGENT_DIR", ".pi/agent", "models.json", "sessions")),
        ("opencode", ("XDG_DATA_HOME", ".local/share", "opencode/auth.json", "opencode/storage")),
        ("antigravity", ("HOME", "", ".gemini/antigravity-cli/login", ".gemini/antigravity-cli/conversations")),
        ("antigravity", ("HOME", "", ".gitconfig", ".gemini/antigravity-cli/brain")),
    ],
)
def test_agent_state_holds_the_credentials_but_no_other_transcripts(
    request_on_git: ReviewRequest,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    agent: str,
    layout: tuple[str, str, str, str],
) -> None:
    variable, shared_dir, credentials, transcripts = layout
    monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    shared = tmp_path / "home" / shared_dir
    (shared / transcripts).mkdir(parents=True)
    (shared / credentials).write_text("secret", encoding="utf-8")
    states: list[Path] = []

    def look_at_state(_cmd: list[str], *, watch_path: str, env: dict[str, str], **_: Any) -> TurnResult:
        state = Path(env[variable])
        assert (state / credentials).read_text(encoding="utf-8") == "secret"
        assert not (state / transcripts).exists()
        states.append(state)
        Path(watch_path).write_text(CLEAN_REPORT, encoding="utf-8")
        return TurnResult(returncode=0)

    results = run_ensemble(
        request_on_git,
        agent=agent,
        model="model-x",
        size=REVIEWERS,
        concurrency=REVIEWERS,
        turn_runner=look_at_state,
        runner_factory=_FakeRunner,
    )

    assert [result.failure_reason for result in results] == [None] * REVIEWERS
    assert len(set(states)) == REVIEWERS
    assert (shared / credentials).read_text(encoding="utf-8") == "secret"


def test_a_runner_without_private_state_is_not_run_concurrently(request_on_git: ReviewRequest) -> None:
    dispatched: list[list[str]] = []

    results = run_ensemble(
        request_on_git,
        agent="unknown-runner",
        model="model-x",
        size=REVIEWERS,
        concurrency=REVIEWERS,
        turn_runner=lambda cmd, **_: dispatched.append(cmd),
        runner_factory=_FakeRunner,
    )

    assert dispatched == []
    assert all("use a reviewer concurrency of 1" in str(result.failure_reason) for result in results)


def test_bundled_credentials_outlive_the_first_reviewer_to_finish(
    request_on_git: ReviewRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path.resolve() / "home"
    home.mkdir()
    bundle = tmp_path / "bundle.json"
    bundle.write_text(json.dumps({"agent_id": "claude", "config_files": {"~/.claude/.credentials.json": "bundled"}}))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HOLON_SECRET_BUNDLE_PATH", str(bundle))
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat-fake")
    for name in ("CLAUDE_CONFIG_DIR", "CLAUDE_SECURESTORAGE_CONFIG_DIR"):
        monkeypatch.delenv(name, raising=False)
    credentials = home / ".claude" / ".credentials.json"
    second_started, third_started = threading.Event(), threading.Event()
    seen: dict[str, str] = {}

    # why: with two slots the third reviewer starts only after the first has finished and cleaned up after itself.
    def overlapping_turns(_cmd: list[str], *, watch_path: str, env: dict[str, str], **_: Any) -> TurnResult:
        reviewer = Path(watch_path).parent.name
        if reviewer == "reviewer-1":
            assert second_started.wait(timeout=30)
            refreshed = Path(env["CLAUDE_SECURESTORAGE_CONFIG_DIR"], "credentials.tmp")
            refreshed.write_text("refreshed", encoding="utf-8")
            refreshed.replace(refreshed.with_name(".credentials.json"))
            assert credentials.read_text(encoding="utf-8") == "refreshed"
        elif reviewer == "reviewer-2":
            second_started.set()
            assert third_started.wait(timeout=30)
        else:
            third_started.set()
        assert not Path(env["CLAUDE_CONFIG_DIR"], ".credentials.json").exists()
        seen[reviewer] = Path(env["CLAUDE_SECURESTORAGE_CONFIG_DIR"], ".credentials.json").read_text(encoding="utf-8")
        Path(watch_path).write_text(CLEAN_REPORT, encoding="utf-8")
        return TurnResult(returncode=0)

    shared_runner = ClaudeAgentRunner()
    results = run_ensemble(
        request_on_git,
        agent="claude-agent",
        model="model-x",
        size=REVIEWERS,
        concurrency=2,
        turn_runner=overlapping_turns,
        runner_factory=lambda _agent: shared_runner,
    )

    assert [result.failure_reason for result in results] == [None] * REVIEWERS
    assert seen == {"reviewer-1": "refreshed", "reviewer-2": "refreshed", "reviewer-3": "refreshed"}
    assert not credentials.exists()


def _nit_from_the_second_reviewer(_cmd: list[str], *, watch_path: str, **_: Any) -> TurnResult:
    report = Path(watch_path)
    report.write_text(NIT_REPORT if report.parent.name == "reviewer-2" else CLEAN_REPORT, encoding="utf-8")
    return TurnResult(returncode=0)


def test_concurrent_records_equal_the_serial_ones(request_on_git: ReviewRequest) -> None:
    serial, concurrent = (
        [
            replace(result, elapsed_seconds=None)
            for result in run_ensemble(
                request_on_git,
                agent="claude-agent",
                model="model-x",
                size=REVIEWERS,
                concurrency=concurrency,
                turn_runner=_nit_from_the_second_reviewer,
                runner_factory=_FakeRunner,
            )
        ]
        for concurrency in (1, REVIEWERS)
    )
    assert concurrent == serial
    assert [result.counts.nit for result in concurrent] == [0, 1, 0]


def test_a_reviewer_that_cannot_be_isolated_fails_closed(request_on_git: ReviewRequest) -> None:
    dispatched: list[list[str]] = []
    waits: list[float] = []

    results = run_ensemble(
        replace(request_on_git, head_sha="f" * 40),
        agent="claude-agent",
        model="model-x",
        size=REVIEWERS,
        concurrency=REVIEWERS,
        turn_runner=lambda cmd, **_: dispatched.append(cmd),
        runner_factory=_FakeRunner,
        sleep=waits.append,
    )

    assert dispatched == []
    assert sorted(waits) == [5.0] * REVIEWERS + [15.0] * REVIEWERS
    assert [result.status for result in results] == [ReviewerStatus.FAILED] * REVIEWERS
    assert all("isolation from concurrent reviewers" in str(result.failure_reason) for result in results)
    assert decide_consensus(results, REVIEWERS, True, True) is ConsensusVerdict.FAILED


@pytest.mark.parametrize("linked_worktree", [False, True])
def test_reviewers_are_isolated_when_another_uid_owns_the_workspace(
    request_on_git: ReviewRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, linked_worktree: bool
) -> None:
    source = request_on_git.repo_dir
    if linked_worktree:
        source = str(tmp_path / "linked")
        run_git(["worktree", "add", "--quiet", "--detach", source, "reviewed"], cwd=request_on_git.repo_dir)
    monkeypatch.setenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", "1")
    # why: git drops this setting for the upload-pack it starts, so only the check on the source stays in force.
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "safe.directory")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "*")

    results = run_ensemble(
        replace(request_on_git, repo_dir=source),
        agent="claude-agent",
        model="model-x",
        size=REVIEWERS,
        concurrency=REVIEWERS,
        turn_runner=_nit_from_the_second_reviewer,
        runner_factory=_FakeRunner,
    )

    assert [result.failure_reason for result in results] == [None] * REVIEWERS


@pytest.fixture
def hosted_runners(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    for name in ("HOLON_LOCAL_LLM", "HOLON_AGENT_OSS_MODE"):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def _flow_context(tmp_path: Path, agent: str, **intent_fields: Any) -> FlowContext:
    return FlowContext(
        repo_dir=str(tmp_path),
        execution_branch="I-100-intent/P-200-plan/E-300-exec/_",
        agent=agent,
        model="model-x",
        review_ensemble_size=REVIEWERS,
        intent_data={"id": "I-100-intent", **intent_fields},
    )


@pytest.mark.usefixtures("hosted_runners")
@pytest.mark.parametrize(
    ("agent", "expected"),
    [
        ("claude-agent", REVIEWERS),
        ("codex", REVIEWERS),
        ("pi", REVIEWERS),
        ("opencode", REVIEWERS),
        ("antigravity", REVIEWERS),
        ("local", 1),
        ("inherit", 1),
        ("unknown-runner", 1),
        ("", 1),
    ],
)
def test_the_runner_decides_the_default_concurrency(tmp_path: Path, agent: str, expected: int) -> None:
    assert resolve_reviewer_concurrency(_flow_context(tmp_path, agent)) == expected


@pytest.mark.parametrize(
    ("agent", "setting", "expected"),
    [
        ("pi", ("HOLON_LOCAL_LLM", "1"), 1),
        ("codex", ("HOLON_AGENT_OSS_MODE", "1"), 1),
        ("codex", ("HOLON_AGENT_OSS_MODE", "True"), 1),
        ("claude-agent", ("HOLON_LOCAL_LLM", "1"), REVIEWERS),
        ("claude-agent", ("HOLON_AGENT_OSS_MODE", "1"), REVIEWERS),
    ],
)
def test_only_a_runner_that_serves_a_local_model_turns_serial(
    tmp_path: Path, hosted_runners: pytest.MonkeyPatch, agent: str, setting: tuple[str, str], expected: int
) -> None:
    hosted_runners.setenv(*setting)

    assert resolve_reviewer_concurrency(_flow_context(tmp_path, agent)) == expected


@pytest.mark.usefixtures("hosted_runners")
@pytest.mark.parametrize(("agent", "requested"), [("claude-agent", 1), ("antigravity", 2), ("local", 2)])
def test_the_intent_field_overrides_the_runner_default(tmp_path: Path, agent: str, requested: int) -> None:
    context = _flow_context(tmp_path, agent, reviewer_concurrency=requested)

    assert resolve_reviewer_concurrency(context) == requested


@pytest.mark.parametrize("value", [None, "3", 0, -1, 2.5, True])
def test_an_invalid_intent_field_is_refused_by_name(tmp_path: Path, value: Any) -> None:
    context = _flow_context(tmp_path, "claude-agent", reviewer_concurrency=value)

    with pytest.raises(ValueError, match=r"intent field 'reviewer_concurrency' is invalid: .*positive integer"):
        resolve_reviewer_concurrency(context)


@pytest.mark.usefixtures("hosted_runners")
def test_the_intent_field_survives_a_checkpoint(tmp_path: Path) -> None:
    context = _flow_context(tmp_path, "claude-agent", reviewer_concurrency=2)
    saved = save_checkpoint(context, str(tmp_path / "checkpoint.json"))

    assert resolve_reviewer_concurrency(load_checkpoint(saved).context) == 2


@pytest.fixture
def loop_calls(hosted_runners: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    def record(**kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        return {"consensus": {"approved": True, "iterations": 1, "passes": 1}, "total_iterations": 1}

    hosted_runners.setattr("sandbox_executor.flow.review.loop.run_review_loop", record)
    return calls


@pytest.mark.parametrize(
    ("agent", "intent_fields", "expected"),
    [
        ("claude-agent", {}, REVIEWERS),
        ("local", {}, 1),
        ("claude-agent", {"reviewer_concurrency": 1}, 1),
        ("local", {"reviewer_concurrency": 2}, 2),
    ],
)
def test_the_engine_loop_receives_the_resolved_concurrency(
    tmp_path: Path, loop_calls: list[dict[str, Any]], agent: str, intent_fields: dict[str, Any], expected: int
) -> None:
    _run_engine_review_loop(_flow_context(tmp_path, agent, **intent_fields))

    assert [call["reviewer_concurrency"] for call in loop_calls] == [expected]


def test_the_engine_loop_never_starts_on_an_invalid_intent_field(
    tmp_path: Path, loop_calls: list[dict[str, Any]]
) -> None:
    with pytest.raises(ValueError, match="intent field 'reviewer_concurrency' is invalid"):
        _run_engine_review_loop(_flow_context(tmp_path, "claude-agent", reviewer_concurrency="3"))

    assert loop_calls == []
