from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from sandbox_executor.cli import main
from sandbox_executor.exit_errors import CliRefusal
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


def _checkpoint_file(tmp_path: Path, intent: dict[str, object] | None = None, stage: str = "execute") -> str:
    context = FlowContext(target_worktree=str(tmp_path / "worktree"), intent_data=intent or _checkpoint_intent())
    context.intent_branch = _INTENT_BRANCH
    return _write_json(
        tmp_path / "checkpoint.json",
        {"context": context.to_dict(), "current_stage": stage},
    )


@pytest.fixture
def recorded_rows(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    monkeypatch.setattr(
        "sandbox_executor.cli.commands._flow_amend.record_amendment_row", lambda context, row: rows.append(dict(row))
    )
    return rows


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
    assert captured[0]["context"].intent_amended is False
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


def test_amend_intent_records_row_saves_checkpoint_and_rewinds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, worktree: Path, recorded_rows: list[dict[str, object]]
) -> None:
    checkpoint_path = _checkpoint_file(tmp_path)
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
    assert context.intent_data["intent_id"] == "I-1797263586-amend-resume"
    assert context.intent_branch == _INTENT_BRANCH
    assert not (worktree / "holon-knowledge").exists()
    assert len(recorded_rows) == 1
    amended_row = recorded_rows[0]
    assert amended_row["status"] == "amended"
    assert amended_row["goal"] == _AMENDED_GOAL
    assert amended_row["branch"] == "I-1797263586-amend-resume-1765000000"
    assert amended_row["intent_id"] == "I-1797263586-amend-resume-1765000000"
    assert amended_row["intent_branch"] == "I-1797263586-amend-resume-1765000000/_"
    assert str(amended_row["amended_at"]).endswith("Z")
    assert "scope_widening" not in amended_row
    saved = json.loads(Path(checkpoint_path).read_text(encoding="utf-8"))
    assert saved["context"]["intent_data"]["goal"] == _AMENDED_GOAL


def _scoped_checkpoint_intent() -> dict[str, object]:
    return {**_checkpoint_intent(), "scope": ["src/app.py"], "out_of_scope": ["src/frozen.py"]}


def test_scope_only_amendment_keeps_the_review_stage(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, worktree: Path, recorded_rows: list[dict[str, object]]
) -> None:
    checkpoint_path = _checkpoint_file(tmp_path, intent=_scoped_checkpoint_intent(), stage="review")
    amended = {**_user_fields(), "scope": ["src/app.py", "src/extra.py"], "out_of_scope": []}
    intent_file = _write_json(tmp_path / "intent.json", amended)
    captured: list[dict[str, object]] = []
    _stub_pipeline(monkeypatch, captured)

    code = _run_flow(monkeypatch, ["holon", "flow", intent_file, "--checkpoint", checkpoint_path, "--amend-intent"])

    assert code == 0
    assert captured[0]["from_stage"] == "review"
    assert captured[0]["context"].intent_data["scope"] == ["src/app.py", "src/extra.py"]
    assert [(entry["path"], entry["stage"]) for entry in recorded_rows[0]["scope_widening"]] == [
        ("src/extra.py", "amendment"),
        ("src/frozen.py", "amendment"),
    ]


def test_goal_amendment_at_the_review_stage_rewinds_to_planning(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, worktree: Path, recorded_rows: list[dict[str, object]]
) -> None:
    checkpoint_path = _checkpoint_file(tmp_path, intent=_scoped_checkpoint_intent(), stage="review")
    amended = {**_user_fields(), "scope": ["src/app.py", "src/extra.py"], "out_of_scope": [], "goal": _AMENDED_GOAL}
    intent_file = _write_json(tmp_path / "intent.json", amended)
    captured: list[dict[str, object]] = []
    _stub_pipeline(monkeypatch, captured)

    code = _run_flow(monkeypatch, ["holon", "flow", intent_file, "--checkpoint", checkpoint_path, "--amend-intent"])

    assert code == 0
    assert captured[0]["from_stage"] == "plan"
    assert len(recorded_rows) == 1


def test_refused_amendment_record_stops_the_command_before_any_stage(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    checkpoint_path = _checkpoint_file(tmp_path, intent=_scoped_checkpoint_intent(), stage="review")
    checkpoint_before = Path(checkpoint_path).read_bytes()
    intent_file = _write_json(
        tmp_path / "intent.json", {**_user_fields(), "scope": ["src/extra.py"], "out_of_scope": []}
    )
    captured: list[dict[str, object]] = []
    _stub_pipeline(monkeypatch, captured)

    def refuse(context: object, row: object) -> None:
        raise CliRefusal("Error: could not commit and push the intent amendment row on 'I-x/_': push rejected.")

    monkeypatch.setattr("sandbox_executor.cli.commands._flow_amend.record_amendment_row", refuse)

    code = _run_flow(monkeypatch, ["holon", "flow", intent_file, "--checkpoint", checkpoint_path, "--amend-intent"])

    assert code == 1
    assert "push rejected" in capsys.readouterr().err
    assert not captured
    assert Path(checkpoint_path).read_bytes() == checkpoint_before


def test_unreachable_worktree_refuses_the_amendment_before_any_stage(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str], worktree: Path
) -> None:
    checkpoint_path = _checkpoint_file(tmp_path)
    checkpoint_before = Path(checkpoint_path).read_bytes()
    intent_file = _write_json(tmp_path / "intent.json", {**_user_fields(), "goal": _AMENDED_GOAL})
    captured: list[dict[str, object]] = []
    _stub_pipeline(monkeypatch, captured)

    code = _run_flow(monkeypatch, ["holon", "flow", intent_file, "--checkpoint", checkpoint_path, "--amend-intent"])

    assert code == 1
    assert "could not fetch" in capsys.readouterr().err
    assert not captured
    assert Path(checkpoint_path).read_bytes() == checkpoint_before
    assert not (worktree / "holon-knowledge").exists()


def _engine_recorded_expansion() -> dict[str, str]:
    return {"path": "src/widened.py", "reason": "execution changed the file", "stage": "execute"}


def test_engine_recorded_scope_expansion_is_not_a_dropped_field(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, worktree: Path, recorded_rows: list[dict[str, object]]
) -> None:
    checkpoint_intent = {**_scoped_checkpoint_intent(), "scope_expansion": [_engine_recorded_expansion()]}
    checkpoint_path = _checkpoint_file(tmp_path, intent=checkpoint_intent, stage="review")
    amended = {**_user_fields(), "scope": ["src/app.py", "src/extra.py"], "out_of_scope": ["src/frozen.py"]}
    intent_file = _write_json(tmp_path / "intent.json", amended)
    captured: list[dict[str, object]] = []
    _stub_pipeline(monkeypatch, captured)

    code = _run_flow(monkeypatch, ["holon", "flow", intent_file, "--checkpoint", checkpoint_path, "--amend-intent"])

    assert code == 0
    assert captured[0]["from_stage"] == "review"
    assert captured[0]["context"].intent_data["scope_expansion"] == [_engine_recorded_expansion()]
    assert "scope_expansion" not in recorded_rows[0]


def test_engine_recorded_scope_expansion_alone_is_no_amendment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, worktree: Path, recorded_rows: list[dict[str, object]]
) -> None:
    checkpoint_intent = {**_checkpoint_intent(), "scope_expansion": ["src/listed.py", _engine_recorded_expansion()]}
    checkpoint_path = _checkpoint_file(tmp_path, intent=checkpoint_intent, stage="review")
    checkpoint_before = Path(checkpoint_path).read_bytes()
    intent_file = _write_json(tmp_path / "intent.json", {**_user_fields(), "scope_expansion": ["src/listed.py"]})
    captured: list[dict[str, object]] = []
    _stub_pipeline(monkeypatch, captured)

    code = _run_flow(monkeypatch, ["holon", "flow", intent_file, "--checkpoint", checkpoint_path, "--amend-intent"])

    assert code == 0
    assert captured[0]["from_stage"] == "review"
    assert not recorded_rows
    assert Path(checkpoint_path).read_bytes() == checkpoint_before


def test_amended_scope_expansion_keeps_engine_recorded_items(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, worktree: Path, recorded_rows: list[dict[str, object]]
) -> None:
    checkpoint_intent = {**_checkpoint_intent(), "scope_expansion": ["src/listed.py", _engine_recorded_expansion()]}
    checkpoint_path = _checkpoint_file(tmp_path, intent=checkpoint_intent, stage="review")
    intent_file = _write_json(tmp_path / "intent.json", {**_user_fields(), "scope_expansion": ["src/other.py"]})
    captured: list[dict[str, object]] = []
    _stub_pipeline(monkeypatch, captured)

    code = _run_flow(monkeypatch, ["holon", "flow", intent_file, "--checkpoint", checkpoint_path, "--amend-intent"])

    assert code == 0
    assert captured[0]["from_stage"] == "review"
    assert captured[0]["context"].intent_data["scope_expansion"] == ["src/other.py", _engine_recorded_expansion()]
    assert recorded_rows[0]["scope_expansion"] == ["src/other.py"]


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
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, worktree: Path, recorded_rows: list[dict[str, object]]
) -> None:
    context = FlowContext(target_worktree=str(tmp_path / "worktree"), intent_data=_checkpoint_intent(), dry_run=True)
    context.intent_branch = _INTENT_BRANCH
    checkpoint_path = _write_json(
        tmp_path / "checkpoint.json",
        {"context": context.to_dict(), "current_stage": "execute"},
    )
    intent_file = _write_json(tmp_path / "intent.json", {**_user_fields(), "goal": _AMENDED_GOAL})
    captured: list[dict[str, object]] = []
    _stub_pipeline(monkeypatch, captured)

    code = _run_flow(monkeypatch, ["holon", "flow", intent_file, "--checkpoint", checkpoint_path, "--amend-intent"])

    assert code == 0
    assert len(captured) == 1
    assert len(recorded_rows) == 1
    assert recorded_rows[0]["status"] == "amended"
    assert recorded_rows[0]["goal"] == _AMENDED_GOAL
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


def test_resume_over_an_omitted_root_scope_is_not_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, worktree: Path
) -> None:
    root_scope = ["apps/a.py", "apps/b.py"]
    checkpoint_path = _checkpoint_file(tmp_path, intent={**_child_checkpoint_intent(), "root_scope": root_scope})
    intent_file = _write_json(tmp_path / "intent.json", {**_user_fields(), "goal": _AMENDED_GOAL})
    captured: list[dict[str, object]] = []
    _stub_pipeline(monkeypatch, captured)

    code = _run_flow(monkeypatch, ["holon", "flow", intent_file, "--checkpoint", checkpoint_path, "--dry-run"])

    assert code == 0
    assert len(captured) == 1
    assert captured[0]["context"].intent_data["root_scope"] == root_scope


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


def _sub_intent_lineage() -> dict[str, object]:
    return {
        "parent_intent_id": "I-1797263586-parent",
        "parent_intent_branch": "I-1797263586-parent/_",
        "deciding_branch": "I-1797263586-parent/P-1797263590-CLA-X/E-1797263600-CLA-X/_",
        "parent_plan_id": "P-1797263590-CLA-X",
        "parent_execution_id": "E-1797263600-CLA-X",
    }


def _sub_intent_checkpoint_intent() -> dict[str, object]:
    return {
        **_checkpoint_intent(),
        "intent_branch": "I-1797263586-amend-resume-1765000000/_",
        "scope": ["src/app.py"],
        "sub_intent_depth": 1,
        "repairs_base": True,
        **_sub_intent_lineage(),
    }


def test_amend_intent_row_names_follow_branch_over_intent_file_names(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, worktree: Path, recorded_rows: list[dict[str, object]]
) -> None:
    checkpoint_path = _checkpoint_file(tmp_path)
    payload = {**_user_fields(), "goal": _AMENDED_GOAL, "intent_id": "I-other", "intent_branch": "I-other/_"}
    intent_file = _write_json(tmp_path / "intent.json", payload)
    captured: list[dict[str, object]] = []
    _stub_pipeline(monkeypatch, captured)

    code = _run_flow(monkeypatch, ["holon", "flow", intent_file, "--checkpoint", checkpoint_path, "--amend-intent"])

    assert code == 0
    assert recorded_rows[0]["branch"] == "I-1797263586-amend-resume-1765000000"
    assert recorded_rows[0]["intent_id"] == "I-1797263586-amend-resume-1765000000"
    assert recorded_rows[0]["intent_branch"] == "I-1797263586-amend-resume-1765000000/_"


def test_amend_intent_without_checkpoint_intent_branch_succeeds_without_row(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, worktree: Path
) -> None:
    intent = {key: value for key, value in _checkpoint_intent().items() if key != "branch"}
    context = FlowContext(target_worktree=str(worktree), intent_data=intent)
    context.intent_branch = None
    checkpoint_path = _write_json(
        tmp_path / "checkpoint.json", {"context": context.to_dict(), "current_stage": "execute"}
    )
    intent_file = _write_json(tmp_path / "intent.json", {**_user_fields(), "goal": _AMENDED_GOAL})
    captured: list[dict[str, object]] = []
    _stub_pipeline(monkeypatch, captured)

    code = _run_flow(monkeypatch, ["holon", "flow", intent_file, "--checkpoint", checkpoint_path, "--amend-intent"])

    assert code == 0
    assert len(captured) == 1
    assert captured[0]["context"].intent_data["goal"] == _AMENDED_GOAL
    assert not (worktree / "holon-knowledge").exists()


@pytest.mark.parametrize("dry_run", [False, True], ids=["real", "dry-run"])
def test_sub_intent_amendment_omitting_lineage_fields_succeeds(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    worktree: Path,
    recorded_rows: list[dict[str, object]],
    dry_run: bool,
) -> None:
    checkpoint_path = _checkpoint_file(tmp_path, intent=_sub_intent_checkpoint_intent(), stage="review")
    intent_file = _write_json(tmp_path / "intent.json", {**_user_fields(), "scope": ["src/app.py", "src/extra.py"]})
    captured: list[dict[str, object]] = []
    _stub_pipeline(monkeypatch, captured)
    argv = ["holon", "flow", intent_file, "--checkpoint", checkpoint_path, "--amend-intent"]
    if dry_run:
        argv.append("--dry-run")

    code = _run_flow(monkeypatch, argv)

    assert code == 0
    assert len(captured) == 1
    lineage = _sub_intent_lineage()
    assert {key: captured[0]["context"].intent_data[key] for key in lineage} == lineage
    if not dry_run:
        saved = json.loads(Path(checkpoint_path).read_text(encoding="utf-8"))["context"]["intent_data"]
        assert {key: saved[key] for key in lineage} == lineage
        assert {key: recorded_rows[0][key] for key in lineage} == lineage


def test_sub_intent_amendment_dropping_title_refuses_naming_only_title(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str], worktree: Path
) -> None:
    checkpoint_path = _checkpoint_file(tmp_path, intent=_sub_intent_checkpoint_intent(), stage="review")
    payload = {**_user_fields(), "scope": ["src/app.py", "src/extra.py"]}
    payload.pop("title")
    intent_file = _write_json(tmp_path / "intent.json", payload)
    captured: list[dict[str, object]] = []
    _stub_pipeline(monkeypatch, captured)

    code = _run_flow(
        monkeypatch, ["holon", "flow", intent_file, "--checkpoint", checkpoint_path, "--amend-intent", "--dry-run"]
    )

    assert code == 1
    stderr = capsys.readouterr().err
    assert "title" in stderr
    assert "drops" in stderr
    for key in _sub_intent_lineage():
        assert key not in stderr
    assert not captured


def test_sub_intent_amendment_cannot_overwrite_recorded_lineage_fields(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, worktree: Path, recorded_rows: list[dict[str, object]]
) -> None:
    checkpoint_path = _checkpoint_file(tmp_path, intent=_sub_intent_checkpoint_intent(), stage="review")
    payload = {
        **_user_fields(),
        "scope": ["src/app.py", "src/extra.py"],
        "parent_intent_id": "I-other",
        "parent_intent_branch": "I-other/_",
        "deciding_branch": "I-other/P-other/_",
        "parent_plan_id": "P-other",
        "parent_execution_id": "E-other",
    }
    intent_file = _write_json(tmp_path / "intent.json", payload)
    captured: list[dict[str, object]] = []
    _stub_pipeline(monkeypatch, captured)

    code = _run_flow(monkeypatch, ["holon", "flow", intent_file, "--checkpoint", checkpoint_path, "--amend-intent"])

    assert code == 0
    lineage = _sub_intent_lineage()
    saved = json.loads(Path(checkpoint_path).read_text(encoding="utf-8"))["context"]["intent_data"]
    assert {key: saved[key] for key in lineage} == lineage
    assert {key: recorded_rows[0][key] for key in lineage} == lineage


def test_sub_intent_resume_without_flag_ignores_differing_lineage_fields(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, worktree: Path
) -> None:
    checkpoint_path = _checkpoint_file(tmp_path, intent=_sub_intent_checkpoint_intent(), stage="review")
    payload = {
        **_user_fields(),
        "scope": ["src/app.py"],
        "parent_intent_id": "I-other",
        "parent_intent_branch": "I-other/_",
        "deciding_branch": "I-other/P-other/_",
        "parent_plan_id": "P-other",
        "parent_execution_id": "E-other",
    }
    intent_file = _write_json(tmp_path / "intent.json", payload)
    captured: list[dict[str, object]] = []
    _stub_pipeline(monkeypatch, captured)

    code = _run_flow(monkeypatch, ["holon", "flow", intent_file, "--checkpoint", checkpoint_path, "--dry-run"])

    assert code == 0
    assert len(captured) == 1
    lineage = _sub_intent_lineage()
    assert {key: captured[0]["context"].intent_data[key] for key in lineage} == lineage
