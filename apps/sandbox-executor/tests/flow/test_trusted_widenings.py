from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest
from sandbox_executor.flow import trusted_widenings
from sandbox_executor.flow.trusted_widenings import (
    _read_amended_intent,
    _read_origin_widened_paths,
    _read_origin_withdrawn_paths,
    _read_plan_record,
    _record_accepted,
    _record_amended_intent,
    _record_origin_widening,
    _record_widening,
    _refuse_mounted_location,
    _repository_key,
    _restore_plan_widenings,
    _snapshot_plan_widenings,
    _trusted_state_dir,
    _TrustedStateLocationError,
    _withdraw_widening,
)
from sandbox_executor.launcher.mounts import get_agent_session_mounts
from sandbox_executor.launcher.role_session_mounts import role_session_mounts

from tests.flow.helpers import _git


def _repo(root: Path, origin: str | None = "https://github.com/acme/widgets.git") -> Path:
    root.mkdir(parents=True)
    _git(root, "init", "-q", "-b", "main")
    if origin is not None:
        _git(root, "remote", "add", "origin", origin)
    return root


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    monkeypatch.setenv("HOME", str(home_dir))
    return home_dir


def _state_path(repo: Path) -> Path:
    return Path(_trusted_state_dir(str(repo))) / f"{_repository_key(str(repo))}.json"


def test_state_is_written_owner_only_under_the_home(home: Path, tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")
    _record_accepted(str(repo), "P-1", ["src/app.py"], "run-a")
    state_dir = home / ".holon" / "flow-trust"
    assert _trusted_state_dir(str(repo)) == str(state_dir)
    assert stat.S_IMODE(os.stat(state_dir).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(_state_path(repo)).st_mode) == 0o600


def test_a_loose_existing_state_dir_is_tightened(home: Path, tmp_path: Path) -> None:
    state_dir = home / ".holon" / "flow-trust"
    state_dir.mkdir(parents=True)
    state_dir.chmod(0o755)
    repo = _repo(tmp_path / "repo")
    _record_widening(str(repo), "P-1", ["tests/test_app.py"], "review", "run-a")
    assert stat.S_IMODE(os.stat(state_dir).st_mode) == 0o700


def test_accepted_set_and_widenings_record_the_run(home: Path, tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")
    _record_accepted(str(repo), "P-1", [{"path": "src/app.py"}], "run-a")
    _record_widening(str(repo), "P-1", ["tests/test_app.py"], "review widening", "run-b")
    _record_widening(str(repo), "P-1", ["tests/test_app.py"], "review widening", "run-c")
    record = _read_plan_record(str(repo), "P-1")
    assert record is not None
    assert record.accepted == ({"path": "src/app.py"},)
    assert record.widened == ("tests/test_app.py",)
    plan = json.loads(_state_path(repo).read_text())["plans"]["P-1"]
    assert plan["accepted"]["run_id"] == "run-a"
    assert [widening["run_id"] for widening in plan["widenings"]] == ["run-b"]


def test_repositories_and_plans_are_kept_apart(home: Path, tmp_path: Path) -> None:
    first = _repo(tmp_path / "first")
    second = _repo(tmp_path / "second", origin="https://github.com/acme/other.git")
    _record_widening(str(first), "P-1", ["a.py"], "r", "run")
    _record_widening(str(first), "P-2", ["b.py"], "r", "run")
    _record_widening(str(second), "P-1", ["c.py"], "r", "run")
    assert _read_plan_record(str(first), "P-1").widened == ("a.py",)
    assert _read_plan_record(str(first), "P-2").widened == ("b.py",)
    assert _read_plan_record(str(second), "P-1").widened == ("c.py",)
    assert _read_plan_record(str(second), "P-2") is None


def test_credentials_in_the_origin_url_do_not_change_the_key(tmp_path: Path) -> None:
    plain = _repo(tmp_path / "plain", origin="https://git.example.com/acme/widgets.git")
    secret = _repo(tmp_path / "secret", origin="https://deploy:first-secret@git.example.com/acme/widgets.git")
    other = _repo(tmp_path / "other", origin="https://deploy:second-secret@git.example.com/acme/widgets.git")
    assert _repository_key(str(secret)) == _repository_key(str(other)) == _repository_key(str(plain))


def test_a_repository_without_origin_is_keyed_by_its_git_common_dir(home: Path, tmp_path: Path) -> None:
    first = _repo(tmp_path / "first", origin=None)
    second = _repo(tmp_path / "second", origin=None)
    assert _repository_key(str(first)) != _repository_key(str(second))
    _record_widening(str(first), "P-1", ["a.py"], "r", "run")
    assert _read_plan_record(str(second), "P-1") is None


def test_a_failed_replace_keeps_the_old_state(home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _repo(tmp_path / "repo")
    _record_widening(str(repo), "P-1", ["a.py"], "r", "run")
    before = _state_path(repo).read_text()

    def crash(_source: str, _target: str) -> None:
        raise OSError("disk gone")

    monkeypatch.setattr(trusted_widenings.os, "replace", crash)
    with pytest.raises(OSError, match="disk gone"):
        _record_widening(str(repo), "P-1", ["b.py"], "r", "run")
    assert _state_path(repo).read_text() == before
    assert [name for name in os.listdir(_trusted_state_dir(str(repo))) if name.endswith(".tmp")] == []


def test_a_state_dir_inside_the_worktree_is_refused(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")
    with pytest.raises(_TrustedStateLocationError, match="mounted path"):
        _refuse_mounted_location(str(repo / ".holon" / "flow-trust"), trusted_widenings._mounted_roots(str(repo)))


def test_a_state_dir_inside_the_git_common_dir_is_refused(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")
    linked = tmp_path / "linked"
    _git(repo, "commit", "-q", "--allow-empty", "-m", "base")
    _git(repo, "worktree", "add", "-q", str(linked))
    with pytest.raises(_TrustedStateLocationError, match="mounted path"):
        _refuse_mounted_location(str(repo / ".git" / "trust"), trusted_widenings._mounted_roots(str(linked)))


def test_a_home_inside_a_mounted_holon_dir_refuses_every_write(home: Path, tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")
    with pytest.raises(_TrustedStateLocationError, match="mounted path"):
        _refuse_mounted_location(
            str(home / ".holon" / "sessions" / "trust"), trusted_widenings._mounted_roots(str(repo))
        )


def test_a_home_inside_the_worktree_is_refused_and_read_as_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path / "repo")
    monkeypatch.setenv("HOME", str(repo))
    with pytest.raises(_TrustedStateLocationError):
        _record_widening(str(repo), "P-1", ["a.py"], "r", "run")
    assert _read_plan_record(str(repo), "P-1") is None


def test_a_malformed_state_file_is_read_as_missing(home: Path, tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")
    _record_widening(str(repo), "P-1", ["a.py"], "r", "run")
    _state_path(repo).write_text("{not json")
    assert _read_plan_record(str(repo), "P-1") is None


def test_a_malformed_plan_record_is_read_as_missing(home: Path, tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")
    _record_widening(str(repo), "P-1", ["a.py"], "r", "run")
    state = json.loads(_state_path(repo).read_text())
    state["plans"]["P-1"]["widenings"] = [{"paths": "a.py"}]
    _state_path(repo).write_text(json.dumps(state))
    assert _read_plan_record(str(repo), "P-1") is None


def test_a_world_readable_state_file_is_read_as_missing(home: Path, tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")
    _record_widening(str(repo), "P-1", ["a.py"], "r", "run")
    _state_path(repo).chmod(0o644)
    assert _read_plan_record(str(repo), "P-1") is None


def test_a_group_writable_state_dir_is_read_as_missing(home: Path, tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")
    _record_widening(str(repo), "P-1", ["a.py"], "r", "run")
    Path(_trusted_state_dir(str(repo))).chmod(0o770)
    assert _read_plan_record(str(repo), "P-1") is None


@pytest.mark.parametrize("agent_id", ["claude", "codex", "antigravity", "pi"])
@pytest.mark.parametrize("role", ["planner", "executor", "review-loop", "conflict-resolver"])
def test_no_role_session_mount_covers_the_state_dir(home: Path, agent_id: str, role: str) -> None:
    for session_dir in (".codex", ".config/claude", ".claude", ".holon/sessions/antigravity", ".gemini"):
        (home / session_dir).mkdir(parents=True, exist_ok=True)
    state_dir = os.path.realpath(home / ".holon" / "flow-trust")
    mounts = [*get_agent_session_mounts(agent_id), *role_session_mounts(role, agent_id)]
    sources = [
        os.path.realpath(os.path.expanduser(part.split(":", 1)[0].split("source=", 1)[-1].split(",", 1)[0]))
        for part in mounts
        if not part.startswith("-")
    ]
    assert all(not (state_dir + os.sep).startswith(source.rstrip(os.sep) + os.sep) for source in sources)


def test_different_origins_with_same_paths_stay_separate_and_withdraw_only_matching_origin(
    home: Path, tmp_path: Path
) -> None:
    repo = _repo(tmp_path / "repo")
    _record_origin_widening(str(repo), "P-1", ["src/a.py"], "amendment", ("run-1", "amendment"))
    _record_widening(str(repo), "P-1", ["src/a.py"], "sub-intent takeover", "run-2")
    plan = json.loads(_state_path(repo).read_text())["plans"]["P-1"]
    assert len(plan["widenings"]) == 2
    _withdraw_widening(str(repo), "P-1", ["src/a.py"], "amendment")
    record = _read_plan_record(str(repo), "P-1")
    assert record is not None
    assert record.widened == ("src/a.py",)
    assert _read_origin_widened_paths(str(repo), "P-1", "amendment") == ()
    assert _read_origin_widened_paths(str(repo), "P-1", "amendment", other_origins=True) == ("src/a.py",)


def test_add_remove_and_add_again_for_same_origin(home: Path, tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")
    _record_origin_widening(str(repo), "P-1", ["src/a.py"], "amendment 1", ("run-1", "amendment"))
    assert _read_plan_record(str(repo), "P-1").widened == ("src/a.py",)
    _withdraw_widening(str(repo), "P-1", ["src/a.py"], "amendment")
    assert _read_plan_record(str(repo), "P-1").widened == ()
    assert _read_origin_withdrawn_paths(str(repo), "P-1", "amendment") == ("src/a.py",)
    assert _read_origin_withdrawn_paths(str(repo), "P-1", "review") == ()
    _record_origin_widening(str(repo), "P-1", ["src/a.py"], "amendment 2", ("run-2", "amendment"))
    assert _read_origin_withdrawn_paths(str(repo), "P-1", "amendment") == ()
    assert _read_plan_record(str(repo), "P-1").widened == ("src/a.py",)
    assert _read_origin_widened_paths(str(repo), "P-1", "amendment") == ("src/a.py",)


def test_legacy_record_without_origin_or_withdrawn_paths_survives_amendment_withdrawal(
    home: Path, tmp_path: Path
) -> None:
    repo = _repo(tmp_path / "repo")
    _record_widening(str(repo), "P-1", ["src/legacy.py"], "review widening", "run-legacy")
    state = json.loads(_state_path(repo).read_text())
    entry = state["plans"]["P-1"]["widenings"][0]
    assert "origin" not in entry and "withdrawn_paths" not in entry
    _withdraw_widening(str(repo), "P-1", ["src/legacy.py"], "amendment")
    assert _read_plan_record(str(repo), "P-1").widened == ("src/legacy.py",)


def test_malformed_withdrawn_paths_is_read_as_missing(home: Path, tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")
    _record_origin_widening(str(repo), "P-1", ["src/a.py"], "amendment", ("run-1", "amendment"))
    state = json.loads(_state_path(repo).read_text())
    state["plans"]["P-1"]["widenings"][0]["withdrawn_paths"] = "src/a.py"
    _state_path(repo).write_text(json.dumps(state))
    assert _read_plan_record(str(repo), "P-1") is None


def test_snapshot_and_restore_rolls_back_widenings(home: Path, tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")
    empty_snapshot = _snapshot_plan_widenings(str(repo), "P-new")
    assert empty_snapshot is None
    _record_origin_widening(str(repo), "P-new", ["src/a.py"], "amendment", ("run-1", "amendment"))
    assert _read_plan_record(str(repo), "P-new").widened == ("src/a.py",)
    _restore_plan_widenings(str(repo), "P-new", empty_snapshot)
    assert _read_plan_record(str(repo), "P-new") is None

    _record_widening(str(repo), "P-1", ["src/kept.py"], "review", "run-1")
    before = _snapshot_plan_widenings(str(repo), "P-1")
    _record_origin_widening(str(repo), "P-1", ["src/extra.py"], "amendment", ("run-2", "amendment"))
    assert _read_plan_record(str(repo), "P-1").widened == ("src/kept.py", "src/extra.py")
    _record_amended_intent(str(repo), "P-1", {"scope": ["src/extra.py"]})
    _restore_plan_widenings(str(repo), "P-1", before)
    assert _read_plan_record(str(repo), "P-1").widened == ("src/kept.py",)
    assert _read_amended_intent(str(repo), "P-1") is None

    _record_amended_intent(str(repo), "P-1", {"scope": ["src/kept.py"]})
    before = _snapshot_plan_widenings(str(repo), "P-1")
    _record_amended_intent(str(repo), "P-1", {"scope": ["src/extra.py"]})
    _restore_plan_widenings(str(repo), "P-1", before)
    assert _read_amended_intent(str(repo), "P-1")["scope"] == ["src/kept.py"]
