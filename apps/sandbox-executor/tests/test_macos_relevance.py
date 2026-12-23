from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path

import pytest

import scripts.macos_relevance as macos_relevance
from scripts.ci_bookkeeping_chain import Decision
from scripts.ci_bookkeeping_gate import RESULT_AFFECTING_LABELS
from scripts.macos_relevance import (
    FORCE_LABEL,
    RUN_RULES,
    SKIP_RULES,
    SKIP_SENTENCES,
    Judgement,
    RelevanceFacts,
    decide,
    facts_from,
    main,
    replay_range,
    verdict_line,
)
from scripts.macos_relevance_git import ChangedFile
from scripts.macos_relevance_rules import BY_CONTENT, Verdict
from tests.test_macos_relevance_git import NEUTRAL_MODULE, FixtureRepo, committed_fixture_repo

MERGE_QUEUE_ONLY_SENTENCE = SKIP_SENTENCES["merge-queue-only"]


repo = pytest.fixture(committed_fixture_repo)


class RecordingRunner:
    def __init__(self, error: Exception | None = None) -> None:
        self.calls: list[list[str]] = []
        self.error = error or AssertionError("git must not be called")

    def __call__(self, args: Sequence[str]) -> bytes:
        self.calls.append(list(args))
        raise self.error


@pytest.mark.parametrize(
    ("event_name", "labels", "expected"),
    [
        ("pull_request", (), Decision(True, "merge-queue-only", "pull_request")),
        ("pull_request", ("docs",), Decision(True, "merge-queue-only", "pull_request")),
        ("push", (), Decision(True, "merge-queue-only", "push")),
        ("push", (FORCE_LABEL,), Decision(True, "merge-queue-only", "push")),
        ("pull_request", ("docs", FORCE_LABEL), Decision(False, "force-label", FORCE_LABEL)),
        ("merge_group", (), Decision(False, "full-run-event", "merge_group")),
        ("schedule", (), Decision(False, "full-run-event", "schedule")),
        ("workflow_dispatch", (), Decision(False, "full-run-event", "workflow_dispatch")),
        ("", (), Decision(False, "full-run-event", "")),
    ],
)
def test_the_decision_depends_on_the_event_alone(event_name: str, labels: tuple[str, ...], expected: Decision) -> None:
    assert decide(RelevanceFacts(event_name, labels)) == Judgement(expected)


def test_deciding_never_reads_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def no_git(*args: object) -> object:
        raise AssertionError("git must not be called")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(macos_relevance, "commit_parents", no_git)
    monkeypatch.setattr(macos_relevance, "judge_commit", no_git)

    assert decide(RelevanceFacts("pull_request", ())).decision == Decision(True, "merge-queue-only", "pull_request")
    assert decide(RelevanceFacts("merge_group", ())).decision == Decision(False, "full-run-event", "merge_group")


@pytest.mark.parametrize("label", ["ci-macos", "CI-MacOS"])
def test_the_force_label_is_read_in_any_case(tmp_path: Path, label: str) -> None:
    payload = event_payload(labels=[{"name": "documentation"}, {"name": label}])

    assert facts_from(environ_for(tmp_path, payload), payload).labels == ("documentation", "ci-macos")


def test_the_force_label_is_result_affecting_for_the_bookkeeping_gate() -> None:
    assert FORCE_LABEL in RESULT_AFFECTING_LABELS


def test_run_and_skip_rules_are_disjoint() -> None:
    assert not set(RUN_RULES) & set(SKIP_RULES)
    assert len(set(RUN_RULES)) == len(RUN_RULES)
    assert SKIP_RULES == ("merge-queue-only", "all-neutral")


def test_every_skip_rule_has_its_sentence() -> None:
    assert tuple(SKIP_SENTENCES) == SKIP_RULES
    assert FORCE_LABEL in MERGE_QUEUE_ONLY_SENTENCE
    assert "re-run" not in " ".join(SKIP_SENTENCES.values())


def test_a_judged_path_cannot_inject_a_workflow_command() -> None:
    change = ChangedFile("A", "docs/a\n::error::injected.md")

    line = verdict_line(Verdict(change, False))

    assert line == "  neutral   A docs/a?::error::injected.md"


def test_a_sensitive_verdict_line_names_the_old_path_side_and_reason() -> None:
    change = ChangedFile("R", "pkg/plain.py", "pkg/runner.py")

    line = verdict_line(Verdict(change, True, BY_CONTENT, "old", "process `import subprocess`"))

    assert line == "  sensitive R pkg/plain.py <- pkg/runner.py  old:process `import subprocess`"


def event_payload(labels: list[object] | None = None) -> dict[str, object]:
    return {"action": "synchronize", "pull_request": {"labels": labels or []}}


def environ_for(tmp_path: Path, payload: object, **overrides: str) -> dict[str, str]:
    event_file = tmp_path / "event.json"
    event_file.write_text(json.dumps(payload), encoding="utf-8")
    environ = {
        "GITHUB_EVENT_NAME": "pull_request",
        "GITHUB_EVENT_PATH": str(event_file),
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_SHA": "c" * 40,
        "GITHUB_OUTPUT": str(tmp_path / "output.txt"),
    }
    return {**environ, **overrides}


def test_facts_are_read_from_the_event_name_and_labels_only(tmp_path: Path) -> None:
    payload = event_payload(labels=[{"name": "Docs"}, "not a label"])
    environ = environ_for(tmp_path, payload, GITHUB_RUN_ATTEMPT="3", GITHUB_SHA="")

    assert facts_from(environ, payload) == RelevanceFacts("pull_request", ("docs",))


def test_main_skips_a_pull_request_without_git(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    environ = environ_for(tmp_path, event_payload())
    summary = tmp_path / "summary.md"
    runner = RecordingRunner()

    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("GITHUB_STEP_SUMMARY", str(summary))
        assert main([], environ, runner) == 0

    out = capsys.readouterr().out
    assert out.splitlines() == [
        "macos-relevance-gate: skip (merge-queue-only): pull_request",
        MERGE_QUEUE_ONLY_SENTENCE,
    ]
    assert runner.calls == []
    assert Path(environ["GITHUB_OUTPUT"]).read_text(encoding="utf-8") == "skip=true\n"
    assert summary.read_text(encoding="utf-8") == out


@pytest.mark.parametrize("attempt", ["1", "2"])
def test_main_skips_a_push_to_main_on_every_attempt(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], attempt: str
) -> None:
    environ = environ_for(tmp_path, {}, GITHUB_EVENT_NAME="push", GITHUB_RUN_ATTEMPT=attempt)

    assert main([], environ, RecordingRunner()) == 0

    assert "macos-relevance-gate: skip (merge-queue-only): push" in capsys.readouterr().out
    assert Path(environ["GITHUB_OUTPUT"]).read_text(encoding="utf-8") == "skip=true\n"


@pytest.mark.parametrize("event_name", ["merge_group", "schedule", "workflow_dispatch"])
def test_main_runs_a_full_run_event(tmp_path: Path, capsys: pytest.CaptureFixture[str], event_name: str) -> None:
    environ = environ_for(tmp_path, {}, GITHUB_EVENT_NAME=event_name)

    assert main([], environ, RecordingRunner()) == 0

    assert capsys.readouterr().out.splitlines() == [f"macos-relevance-gate: run (full-run-event): {event_name}"]
    assert Path(environ["GITHUB_OUTPUT"]).read_text(encoding="utf-8") == "skip=false\n"


def test_main_runs_with_the_force_label_without_git(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    environ = environ_for(tmp_path, event_payload(labels=[{"name": "ci-macos"}]))
    runner = RecordingRunner()

    assert main([], environ, runner) == 0

    assert capsys.readouterr().out.splitlines() == ["macos-relevance-gate: run (force-label): ci-macos"]
    assert runner.calls == []
    assert Path(environ["GITHUB_OUTPUT"]).read_text(encoding="utf-8") == "skip=false\n"


def test_main_decides_from_the_event_name_when_the_event_file_is_missing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    environ = environ_for(tmp_path, {}, GITHUB_EVENT_PATH=str(tmp_path / "absent.json"), GITHUB_SHA="")

    assert main([], environ, RecordingRunner()) == 0

    assert "skip (merge-queue-only): pull_request" in capsys.readouterr().out
    assert Path(environ["GITHUB_OUTPUT"]).read_text(encoding="utf-8") == "skip=true\n"


def test_main_runs_on_a_bad_argument(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    environ = environ_for(tmp_path, event_payload())

    assert main(["--no-such-flag"], environ, RecordingRunner()) == 0

    assert "macos-relevance-gate: run (internal-error): SystemExit" in capsys.readouterr().out
    assert Path(environ["GITHUB_OUTPUT"]).read_text(encoding="utf-8") == "skip=false\n"


def test_main_runs_when_the_decision_raises(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(facts: RelevanceFacts) -> Judgement:
        raise RuntimeError("secret text")

    monkeypatch.setattr(macos_relevance, "decide", broken)
    environ = environ_for(tmp_path, event_payload())

    assert main([], environ, RecordingRunner()) == 0

    out = capsys.readouterr().out
    assert out.splitlines() == ["macos-relevance-gate: run (internal-error): RuntimeError"]
    assert Path(environ["GITHUB_OUTPUT"]).read_text(encoding="utf-8") == "skip=false\n"


def test_main_runs_when_the_judgement_cannot_be_written(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    environ = environ_for(tmp_path, event_payload(), GITHUB_OUTPUT=str(tmp_path / "absent" / "output.txt"))

    assert main([], environ, RecordingRunner()) == 0

    assert "run (internal-error): FileNotFoundError" in capsys.readouterr().out


def test_replay_commit_needs_no_github_environment(repo: FixtureRepo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.git("checkout", "-q", "main")
    repo.write({"pkg/calc.py": NEUTRAL_MODULE + "EXTRA = 1\n"})
    sha = repo.commit("feat: neutral (#12)")

    assert main(["--replay-commit", sha], {}, repo.run) == 0

    assert capsys.readouterr().out.splitlines() == [
        "macos-relevance-gate: skip (all-neutral): 1 changed files",
        "  neutral   M pkg/calc.py",
        SKIP_SENTENCES["all-neutral"],
    ]


def test_replay_commit_runs_a_root_commit(repo: FixtureRepo, capsys: pytest.CaptureFixture[str]) -> None:
    root = repo.git("rev-list", "--max-parents=0", "HEAD")

    assert main(["--replay-commit", root], {}, repo.run) == 0

    assert capsys.readouterr().out.splitlines() == [
        "macos-relevance-gate: run (changed-files-unreadable): a root commit has no parent"
    ]


def test_replay_range_prints_one_row_per_pull_request(repo: FixtureRepo) -> None:
    repo.git("checkout", "-q", "main")
    repo.write({"docs/a.md": "a\n"})
    first = repo.commit("docs: a (#5)")
    repo.write({"docs/b.md": "b\n"})
    repo.commit("chore: no pull request number")
    repo.write({"tools/x.sh": "echo | cat\n"})
    repo.commit("build: x (#6)")

    rows = replay_range(repo.run, f"{first}^..main")

    assert rows[2:] == [
        "| #5 | skip | all-neutral | - |",
        "| #6 | run | sensitive-path | tools/x.sh (new: shell-or-container) |",
    ]


def test_a_line_break_in_the_decision_detail_is_shown_as_a_question_mark() -> None:
    judgement = Judgement(Decision(False, "sensitive-path", "tools/x\n::error::y.sh (new: shell-or-container)"))

    assert judgement.lines() == [
        "macos-relevance-gate: run (sensitive-path): tools/x?::error::y.sh (new: shell-or-container)"
    ]


def test_replay_range_shows_a_line_break_in_a_changed_path_as_a_question_mark(repo: FixtureRepo) -> None:
    repo.git("checkout", "-q", "main")
    repo.write({"tools/x\ny.sh": "echo | cat\n"})
    sha = repo.commit("build: x (#6)")

    rows = replay_range(repo.run, f"{sha}^..main")

    assert rows[2:] == ["| #6 | run | sensitive-path | tools/x?y.sh (new: shell-or-container) |"]
