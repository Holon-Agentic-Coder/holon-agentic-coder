from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from sandbox_executor.cli import main
from sandbox_executor.flow import FlowContext
from sandbox_executor.intent_refresh import SELF_EXPLAINING_MARKER
from sandbox_executor.ledger import read_merged_rows

_INTENT_BRANCH = "I-1797263586-amend-resume/_"
_AMENDED_GOAL = f"Resume an amended intent file with a recorded amendment; {SELF_EXPLAINING_MARKER}."


@pytest.fixture(autouse=True)
def _default_holon_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOLON_AGENT", "antigravity-agent")
    monkeypatch.setenv("HOLON_MODEL", "gemini-3.8-flash-medium")


@pytest.fixture
def worktree(tmp_path: Path) -> Path:
    path = tmp_path / "worktree"
    subprocess.run(["git", "init", "-q", "-b", "feature-x", str(path)], check=True, capture_output=True)
    return path


def _write_json(path: Path, payload: dict[str, object]) -> str:
    path.write_text(json.dumps(payload), encoding="utf-8")
    return str(path)


def _user_fields(goal: str | None = None) -> dict[str, object]:
    return {
        "slug": "amend-resume",
        "title": "Amend resume",
        "goal": goal or f"Resume with an amended intent file; {SELF_EXPLAINING_MARKER}.",
        "target_branch": "main",
    }


def _checkpoint_intent() -> dict[str, object]:
    return {
        **_user_fields(),
        "status": "created",
        "created_at": "2026-12-14T15:53:20Z",
        "intent_id": "I-1797263586-amend-resume",
        "branch": "I-1797263586-amend-resume-1765000000",
        "id": 1,
        "work_item_context": {},
        "consulted_knowledge_ids": [],
    }


def _child_checkpoint_intent() -> dict[str, object]:
    return {
        **_checkpoint_intent(),
        "parent_intent_id": "I-1797263586-plan-branch",
        "sub_intent_depth": 1,
        "repairs_base": True,
    }


def _checkpoint_file(tmp_path: Path, intent: dict[str, object] | None = None) -> str:
    context = FlowContext(target_worktree=str(tmp_path / "worktree"), intent_data=intent or _checkpoint_intent())
    context.intent_branch = _INTENT_BRANCH
    return _write_json(
        tmp_path / "checkpoint.json",
        {"context": context.to_dict(), "current_stage": "execute"},
    )


def _stub_pipeline(monkeypatch: pytest.MonkeyPatch, captured: list[dict[str, object]]) -> None:
    def fake_pipeline(**kwargs: object) -> dict[str, str]:
        captured.append(kwargs)
        return {"status": "ok"}

    monkeypatch.setattr("sandbox_executor.cli.run_flow_pipeline", fake_pipeline)
    monkeypatch.setattr("sandbox_executor.cli.preflight_gate", lambda *args, **kwargs: None)


def _run_flow(monkeypatch: pytest.MonkeyPatch, argv: list[str]) -> int:
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit) as exc_info:
        main()
    return int(exc_info.value.code)


def test_identical_intent_file_resumes_without_amendment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, worktree: Path
) -> None:
    checkpoint_path = _checkpoint_file(tmp_path)
    intent_file = _write_json(tmp_path / "intent.json", _checkpoint_intent())
    captured: list[dict[str, object]] = []
    _stub_pipeline(monkeypatch, captured)

    code = _run_flow(monkeypatch, ["holon", "flow", intent_file, "--checkpoint", checkpoint_path, "--dry-run"])

    assert code == 0
    assert len(captured) == 1
    assert captured[0]["from_stage"] == "execute"
    assert captured[0]["context"].intent_data["goal"] == _user_fields()["goal"]
    assert not (worktree / "holon-knowledge").exists()


def test_amended_intent_file_without_flag_is_refused_naming_fields(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str], worktree: Path
) -> None:
    checkpoint_path = _checkpoint_file(tmp_path)
    intent_file = _write_json(tmp_path / "intent.json", {**_user_fields(), "title": "Amended title"})
    captured: list[dict[str, object]] = []
    _stub_pipeline(monkeypatch, captured)

    code = _run_flow(monkeypatch, ["holon", "flow", intent_file, "--checkpoint", checkpoint_path, "--dry-run"])

    assert code == 1
    stderr = capsys.readouterr().err
    assert "title" in stderr
    assert "--amend-intent" in stderr
    assert "fresh flow" in stderr
    assert not captured
    assert not (worktree / "holon-knowledge").exists()


def test_refresh_field_change_without_flag_still_resumes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, worktree: Path
) -> None:
    checkpoint_path = _checkpoint_file(tmp_path)
    intent_file = _write_json(tmp_path / "intent.json", {**_user_fields(), "goal": _AMENDED_GOAL})
    captured: list[dict[str, object]] = []
    _stub_pipeline(monkeypatch, captured)

    code = _run_flow(monkeypatch, ["holon", "flow", intent_file, "--checkpoint", checkpoint_path, "--dry-run"])

    assert code == 0
    assert len(captured) == 1
    assert captured[0]["from_stage"] == "execute"
    assert captured[0]["context"].intent_data["goal"] == _AMENDED_GOAL
    assert not (worktree / "holon-knowledge").exists()


def test_amend_intent_on_an_identical_file_is_a_no_op(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, worktree: Path
) -> None:
    checkpoint_path = _checkpoint_file(tmp_path)
    intent_file = _write_json(tmp_path / "intent.json", _checkpoint_intent())
    captured: list[dict[str, object]] = []
    _stub_pipeline(monkeypatch, captured)

    code = _run_flow(
        monkeypatch, ["holon", "flow", intent_file, "--checkpoint", checkpoint_path, "--amend-intent", "--dry-run"]
    )

    assert code == 0
    assert len(captured) == 1
    assert captured[0]["from_stage"] == "execute"
    assert not (worktree / "holon-knowledge").exists()


def test_amend_intent_without_checkpoint_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    intent_file = _write_json(tmp_path / "intent.json", _user_fields())
    captured: list[dict[str, object]] = []
    _stub_pipeline(monkeypatch, captured)

    code = _run_flow(monkeypatch, ["holon", "flow", intent_file, "--amend-intent", "--dry-run"])

    assert code == 1
    assert "--amend-intent" in capsys.readouterr().err
    assert not captured


def test_amend_intent_without_intent_file_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    checkpoint_path = _checkpoint_file(tmp_path)
    captured: list[dict[str, object]] = []
    _stub_pipeline(monkeypatch, captured)

    code = _run_flow(monkeypatch, ["holon", "flow", "--checkpoint", checkpoint_path, "--amend-intent"])

    assert code == 1
    assert "intent file" in capsys.readouterr().err
    assert not captured


@pytest.mark.parametrize("field", ["slug", "target_branch"])
def test_amend_intent_refuses_immutable_lineage_changes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str], field: str
) -> None:
    checkpoint_path = _checkpoint_file(tmp_path)
    intent_file = _write_json(tmp_path / "intent.json", {**_user_fields(), field: "elsewhere"})
    captured: list[dict[str, object]] = []
    _stub_pipeline(monkeypatch, captured)

    code = _run_flow(
        monkeypatch,
        ["holon", "flow", intent_file, "--checkpoint", checkpoint_path, "--amend-intent", "--dry-run"],
    )

    assert code == 1
    stderr = capsys.readouterr().err
    assert "immutable lineage" in stderr
    assert field in stderr
    assert not captured


def _seed_intent_ledger(worktree: Path) -> Path:
    ledger_dir = worktree / "holon-knowledge" / "ledger"
    ledger_dir.mkdir(parents=True)
    canonical = ledger_dir / "intents.jsonl"
    original = {
        "intent_id": "I-1797263586-amend-resume",
        "branch": "I-1797263586-amend-resume-1765000000/_",
        "status": "created",
        "created_at": "2026-12-14T15:53:20Z",
    }
    canonical.write_text(json.dumps(original) + "\n", encoding="utf-8")
    return canonical


def test_amend_intent_appends_ledger_row_saves_checkpoint_and_rewinds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, worktree: Path
) -> None:
    checkpoint_path = _checkpoint_file(tmp_path)
    canonical = _seed_intent_ledger(worktree)
    before = canonical.read_bytes()
    intent_file = _write_json(tmp_path / "intent.json", {**_user_fields(), "goal": _AMENDED_GOAL})
    captured: list[dict[str, object]] = []
    _stub_pipeline(monkeypatch, captured)

    code = _run_flow(monkeypatch, ["holon", "flow", intent_file, "--checkpoint", checkpoint_path, "--amend-intent"])

    assert code == 0
    assert len(captured) == 1
    assert captured[0]["from_stage"] == "plan"
    context = captured[0]["context"]
    assert context.intent_data["goal"] == _AMENDED_GOAL
    assert context.intent_data["consulted_knowledge_ids"] == []
    assert context.intent_data["branch"] == "I-1797263586-amend-resume-1765000000"
    assert canonical.read_bytes() == before
    rows = read_merged_rows(str(canonical))
    amended_rows = [row for row in rows if row.get("status") == "amended"]
    assert len(amended_rows) == 1
    amended_row = amended_rows[0]
    assert amended_row["goal"] == _AMENDED_GOAL
    assert amended_row["branch"] == _INTENT_BRANCH
    assert amended_row["amended_at"].endswith("Z")
    saved = json.loads(Path(checkpoint_path).read_text(encoding="utf-8"))
    assert saved["context"]["intent_data"]["goal"] == _AMENDED_GOAL


def test_amend_intent_dry_run_does_not_touch_the_ledger(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, worktree: Path
) -> None:
    checkpoint_path = _checkpoint_file(tmp_path)
    canonical = _seed_intent_ledger(worktree)
    before = canonical.read_bytes()
    checkpoint_before = Path(checkpoint_path).read_bytes()
    intent_file = _write_json(tmp_path / "intent.json", {**_user_fields(), "goal": _AMENDED_GOAL})
    captured: list[dict[str, object]] = []
    _stub_pipeline(monkeypatch, captured)

    code = _run_flow(
        monkeypatch,
        ["holon", "flow", intent_file, "--checkpoint", checkpoint_path, "--amend-intent", "--dry-run"],
    )

    assert code == 0
    assert captured[0]["context"].intent_data["goal"] == _AMENDED_GOAL
    assert canonical.read_bytes() == before
    assert len(read_merged_rows(str(canonical))) == 1
    assert not (worktree / "holon-knowledge" / "ledger" / "pending").exists()
    assert Path(checkpoint_path).read_bytes() == checkpoint_before


@pytest.mark.parametrize("dropped_field", ["title", "slug", "target_branch"])
def test_intent_file_dropping_a_field_is_refused_naming_the_field(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    worktree: Path,
    dropped_field: str,
) -> None:
    checkpoint_path = _checkpoint_file(tmp_path)
    payload = _user_fields()
    payload.pop(dropped_field)
    intent_file = _write_json(tmp_path / "intent.json", payload)
    captured: list[dict[str, object]] = []
    _stub_pipeline(monkeypatch, captured)

    code = _run_flow(monkeypatch, ["holon", "flow", intent_file, "--checkpoint", checkpoint_path, "--dry-run"])

    assert code == 1
    stderr = capsys.readouterr().err
    assert dropped_field in stderr
    assert "--amend-intent" in stderr
    assert not captured


def test_resume_of_dry_run_checkpoint_without_the_flag_records_the_amendment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, worktree: Path
) -> None:
    context = FlowContext(target_worktree=str(tmp_path / "worktree"), intent_data=_checkpoint_intent(), dry_run=True)
    context.intent_branch = _INTENT_BRANCH
    checkpoint_path = _write_json(
        tmp_path / "checkpoint.json",
        {"context": context.to_dict(), "current_stage": "execute"},
    )
    canonical = _seed_intent_ledger(worktree)
    intent_file = _write_json(tmp_path / "intent.json", {**_user_fields(), "goal": _AMENDED_GOAL})
    captured: list[dict[str, object]] = []
    _stub_pipeline(monkeypatch, captured)

    code = _run_flow(monkeypatch, ["holon", "flow", intent_file, "--checkpoint", checkpoint_path, "--amend-intent"])

    assert code == 0
    assert len(captured) == 1
    rows = read_merged_rows(str(canonical))
    amended_rows = [row for row in rows if row.get("status") == "amended"]
    assert len(amended_rows) == 1
    assert amended_rows[0]["goal"] == _AMENDED_GOAL
    saved = json.loads(Path(checkpoint_path).read_text(encoding="utf-8"))
    assert saved["context"]["intent_data"]["goal"] == _AMENDED_GOAL


def test_resume_over_engine_metadata_the_intent_file_omits_is_not_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, worktree: Path
) -> None:
    checkpoint_path = _checkpoint_file(tmp_path, intent=_child_checkpoint_intent())
    intent_file = _write_json(tmp_path / "intent.json", {**_user_fields(), "goal": _AMENDED_GOAL})
    captured: list[dict[str, object]] = []
    _stub_pipeline(monkeypatch, captured)

    code = _run_flow(monkeypatch, ["holon", "flow", intent_file, "--checkpoint", checkpoint_path, "--dry-run"])

    assert code == 0
    assert len(captured) == 1
    intent_data = captured[0]["context"].intent_data
    assert intent_data["goal"] == _AMENDED_GOAL
    assert intent_data["parent_intent_id"] == "I-1797263586-plan-branch"
    assert intent_data["sub_intent_depth"] == 1
    assert intent_data["repairs_base"] is True


def test_amend_intent_refuses_a_dropped_field_naming_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str], worktree: Path
) -> None:
    checkpoint_path = _checkpoint_file(tmp_path)
    payload = _user_fields()
    payload.pop("title")
    intent_file = _write_json(tmp_path / "intent.json", payload)
    captured: list[dict[str, object]] = []
    _stub_pipeline(monkeypatch, captured)

    code = _run_flow(
        monkeypatch,
        ["holon", "flow", intent_file, "--checkpoint", checkpoint_path, "--amend-intent", "--dry-run"],
    )

    assert code == 1
    stderr = capsys.readouterr().err
    assert "title" in stderr
    assert "drops" in stderr
    assert not captured
    assert not (worktree / "holon-knowledge").exists()


@pytest.mark.parametrize("explicit_stage", ["plan", "execute"])
def test_amend_intent_preserves_explicit_from_stage(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, worktree: Path, explicit_stage: str
) -> None:
    checkpoint_path = _checkpoint_file(tmp_path)
    intent_file = _write_json(tmp_path / "intent.json", {**_user_fields(), "goal": _AMENDED_GOAL})
    captured: list[dict[str, object]] = []
    _stub_pipeline(monkeypatch, captured)

    code = _run_flow(
        monkeypatch,
        [
            "holon",
            "flow",
            intent_file,
            "--checkpoint",
            checkpoint_path,
            "--amend-intent",
            "--from-stage",
            explicit_stage,
            "--dry-run",
        ],
    )

    assert code == 0
    assert captured[0]["from_stage"] == explicit_stage
    assert captured[0]["context"].intent_data["goal"] == _AMENDED_GOAL
