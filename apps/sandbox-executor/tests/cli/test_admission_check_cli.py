from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import cli
from sandbox_executor.cli.commands import admission_check, discover
from sandbox_executor.flow.admission import format_blocker_provenance, format_refusal
from sandbox_executor.flow.admission_decision import AdmissionConflict, AdmissionDecision
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.in_flight_liveness import FOUND_ON_REMOTE, BlockerProvenance
from sandbox_executor.touch_set import TouchSet, TouchSetEntry

from tests.shallow_wrapper_helpers import checked_git

_ADMITTED_LINE = "admitted: no overlap with open pull requests, flows in flight or whole-tree ratchet paths"
_FILES = {"src/pkg/__init__.py": "", "src/pkg/core.py": "VALUE = 1\n"}
_REFUSED = AdmissionDecision(
    admitted=False,
    conflicts=(
        AdmissionConflict(
            label="pull request #7 (branch other/flow)",
            files=("src/pkg/core.py",),
            direct_files=("src/pkg/core.py",),
            provenance=BlockerProvenance(
                ref="other/flow", found=FOUND_ON_REMOTE, pull_request_number=7, pull_request_state="OPEN"
            ),
        ),
    ),
)
_ADMITTED = AdmissionDecision(admitted=True)
_DEFERRED = AdmissionDecision(
    admitted=True,
    deferred_overlaps=(AdmissionConflict(label="pull request #7 (branch other/flow)", files=("docs/guide.md",)),),
)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    checked_git(path, "init", "-b", "main", "-q")
    for rel, text in _FILES.items():
        (path / rel).parent.mkdir(parents=True, exist_ok=True)
        (path / rel).write_text(text, encoding="utf-8")
        checked_git(path, "add", rel)
        checked_git(path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", f"add {rel}")
    return path


def _intent_file(tmp_path: Path, scope: list[str]) -> str:
    path = tmp_path / "intent.json"
    path.write_text(json.dumps({"target_branch": "main", "scope": scope}), encoding="utf-8")
    return str(path)


class _DecisionStub:
    def __init__(self, decision: AdmissionDecision) -> None:
        self.decision = decision
        self.calls: list[tuple[FlowContext, Any, Any, TouchSet | None]] = []

    def __call__(self, context: FlowContext, run_gh: Any, run_git: Any, *, own: TouchSet | None = None) -> Any:
        self.calls.append((context, run_gh, run_git, own))
        return self.decision


@pytest.fixture
def stub(monkeypatch: pytest.MonkeyPatch) -> _DecisionStub:
    decision_stub = _DecisionStub(_ADMITTED)
    monkeypatch.setattr("sandbox_executor.cli.commands.admission_check.decide_admission", decision_stub)
    return decision_stub


def _run(
    capsys: pytest.CaptureFixture[str], intent_file: str, target_worktree: str | None, *, as_json: bool = False
) -> tuple[int, pytest.CaptureResult[str]]:
    exit_code = admission_check.run(
        argparse.Namespace(intent_file=intent_file, target_worktree=target_worktree, json=as_json)
    )
    return exit_code, capsys.readouterr()


def test_admitted_scope_exits_zero_with_the_admitted_line(
    repo: Path, tmp_path: Path, stub: _DecisionStub, capsys: pytest.CaptureFixture[str]
) -> None:
    exit_code, captured = _run(capsys, _intent_file(tmp_path, ["src/pkg/core.py"]), str(repo))
    assert exit_code == 0
    assert captured.out == f"{_ADMITTED_LINE}\n"
    assert len(stub.calls) == 1


def test_deferred_overlaps_are_printed_under_the_admitted_line(
    repo: Path, tmp_path: Path, stub: _DecisionStub, capsys: pytest.CaptureFixture[str]
) -> None:
    stub.decision = _DEFERRED
    exit_code, captured = _run(capsys, _intent_file(tmp_path, ["src/pkg/core.py"]), str(repo))
    assert exit_code == 0
    assert captured.out.splitlines() == [
        _ADMITTED_LINE,
        "  deferred low-risk overlap with pull request #7 (branch other/flow) on docs/guide.md",
    ]


def test_json_carries_the_deferred_overlaps(
    repo: Path, tmp_path: Path, stub: _DecisionStub, capsys: pytest.CaptureFixture[str]
) -> None:
    stub.decision = _DEFERRED
    exit_code, captured = _run(capsys, _intent_file(tmp_path, ["src/pkg/core.py"]), str(repo), as_json=True)
    assert exit_code == 0
    assert json.loads(captured.out)["deferred_overlaps"] == [
        {"flow": "pull request #7 (branch other/flow)", "files": ["docs/guide.md"], "class": "low-risk"}
    ]


def test_refused_scope_exits_one_and_names_the_blocker(
    repo: Path, tmp_path: Path, stub: _DecisionStub, capsys: pytest.CaptureFixture[str]
) -> None:
    stub.decision = _REFUSED
    exit_code, captured = _run(capsys, _intent_file(tmp_path, ["src/pkg/core.py"]), str(repo))
    assert exit_code == 1
    expected = [format_refusal(_REFUSED), *format_blocker_provenance(_REFUSED)]
    assert captured.out.splitlines() == expected
    assert len(expected) == 2
    assert "pull request #7" in expected[0]
    assert "src/pkg/core.py" in expected[0]
    assert expected[0].endswith(" Overlap class: pull request #7 (branch other/flow) is strict.")


def test_refusal_without_conflict_prints_the_reason(
    repo: Path, tmp_path: Path, stub: _DecisionStub, capsys: pytest.CaptureFixture[str]
) -> None:
    stub.decision = AdmissionDecision(admitted=False, reason="the remote could not be fetched: offline")
    exit_code, captured = _run(capsys, _intent_file(tmp_path, ["src/pkg/core.py"]), str(repo))
    assert exit_code == 1
    assert "the remote could not be fetched: offline" in captured.out


@pytest.mark.parametrize("case", [(_REFUSED, 1), (_ADMITTED, 0)], ids=["refused", "admitted"])
def test_json_prints_the_decision_payload(
    repo: Path, stub: _DecisionStub, capsys: pytest.CaptureFixture[str], case: tuple[AdmissionDecision, int]
) -> None:
    decision, exit_code = case
    stub.decision = decision
    reported_code, captured = _run(capsys, _intent_file(repo.parent, ["src/pkg/core.py"]), str(repo), as_json=True)
    assert reported_code == exit_code
    assert json.loads(captured.out) == decision.to_payload()
    assert _ADMITTED_LINE not in captured.out


def _write_text(tmp_path: Path, text: str) -> str:
    path = tmp_path / "intent.json"
    path.write_text(text, encoding="utf-8")
    return str(path)


@pytest.mark.parametrize(
    "case",
    [
        (lambda tmp: str(tmp / "missing.json"), "", None),
        (lambda tmp: _write_text(tmp, "{not json"), "", None),
        (lambda tmp: _write_text(tmp, json.dumps({"goal": "x"})), "", None),
        (lambda tmp: _intent_file(tmp, []), "", None),
        (lambda tmp: _intent_file(tmp, ["  ", ""]), "", None),
        (lambda tmp: _intent_file(tmp, ["src/pkg/"]), "", "src/pkg/"),
        (lambda tmp: _intent_file(tmp, ["src/pkg"]), "", "src/pkg"),
        (lambda tmp: _intent_file(tmp, ["src/*.py"]), "", "src/*.py"),
        (lambda tmp: _intent_file(tmp, ["src/pkg/core.py"]), "/no-such-dir", None),
    ],
    ids=["missing", "not-json", "no-scope", "empty", "blank", "slash", "directory", "glob", "bad-worktree"],
)
def test_invalid_input_exits_two_without_a_decision(
    repo: Path, stub: _DecisionStub, capsys: pytest.CaptureFixture[str], case: tuple[Any, str, str | None]
) -> None:
    make_intent, worktree_suffix, named = case
    exit_code, captured = _run(capsys, make_intent(repo.parent), f"{repo}{worktree_suffix}")
    assert exit_code == 2
    assert captured.err.startswith("Error:")
    assert captured.out == ""
    assert stub.calls == []
    if named is not None:
        assert f"'{named}'" in captured.err


def test_new_file_markers_reach_the_decision_as_bare_paths(
    repo: Path, tmp_path: Path, stub: _DecisionStub, capsys: pytest.CaptureFixture[str]
) -> None:
    scope = ["src/pkg/core.py", "src/pkg/added.py (new)", "new: src/pkg/other.py"]
    exit_code, _ = _run(capsys, _intent_file(tmp_path, scope), str(repo))
    assert exit_code == 0
    assert stub.calls[0][3] == TouchSet(
        (TouchSetEntry("src/pkg/core.py"), TouchSetEntry("src/pkg/added.py"), TouchSetEntry("src/pkg/other.py"))
    )


def test_decision_gets_a_branch_less_dry_run_context_of_the_repository_root(
    repo: Path, tmp_path: Path, stub: _DecisionStub, capsys: pytest.CaptureFixture[str]
) -> None:
    intent_file = _intent_file(tmp_path, ["src/pkg/core.py"])
    exit_code, _ = _run(capsys, intent_file, str(repo / "src" / "pkg"))
    assert exit_code == 0
    context, run_gh, run_git, _ = stub.calls[0]
    assert Path(context.target_worktree).resolve() == repo.resolve()
    assert context.dry_run is True
    assert context.intent_data == json.loads(Path(intent_file).read_text(encoding="utf-8"))
    assert context.plan_branch is None
    assert context.intent_branch is None
    assert context.allow_overlap is False
    assert run_gh is None
    assert run_git is None


@pytest.mark.parametrize("decision", [_ADMITTED, _REFUSED])
def test_check_writes_nothing_under_the_worktree(
    repo: Path,
    tmp_path: Path,
    stub: _DecisionStub,
    capsys: pytest.CaptureFixture[str],
    decision: AdmissionDecision,
) -> None:
    stub.decision = decision
    intent_file = _intent_file(tmp_path, ["src/pkg/core.py"])
    before = {path: path.stat().st_size for path in repo.rglob("*") if path.is_file()}
    _run(capsys, intent_file, str(repo))
    after = {path: path.stat().st_size for path in repo.rglob("*") if path.is_file()}
    assert after == before
    names = [str(path.relative_to(repo)) for path in after]
    assert not [path for path in names if any(word in path for word in ("lock", "checkpoint", "ledger"))]


def test_command_is_discovered_after_intent_check() -> None:
    names = [module.__name__.rsplit(".", 1)[-1] for module in discover()]
    assert names[names.index("intent_check") + 1] == "admission_check"


def test_parser_wires_the_command_and_its_help(capsys: pytest.CaptureFixture[str]) -> None:
    namespace = cli.build_parser().parse_args(["admission-check", "intents/x.json", "--json"])
    assert namespace._run is admission_check.run
    assert namespace.target_worktree is None
    assert namespace.json is True
    with pytest.raises(SystemExit) as exc_info:
        cli.build_parser().parse_args(["admission-check", "--help"])
    assert exc_info.value.code == 0
    assert "the plan may widen the touch set" in " ".join(capsys.readouterr().out.split()).lower()
