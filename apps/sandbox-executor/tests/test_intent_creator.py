import builtins
import io
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from sandbox_executor import git_object_retry
from sandbox_executor.entrypoint import intent_creator
from sandbox_executor.intent_assumption_rules import default_assumptions_fields

from tests.leak_assertions import assert_no_fragment, make_gh_probe

REMOTE_GIT_VERBS = ("clone", "fetch", "pull", "push", "ls-remote")


def remote_git_cmds(cmds):
    return [c for c in cmds if any(f"git {verb}" in c for verb in REMOTE_GIT_VERBS)]


class _CapturedFile:
    def __init__(self, read_data: str = "", *, binary: bool = False) -> None:
        self._read_data = read_data
        self._binary = binary
        self.writes: list[str] = []
        self.closed = False

    def read(self) -> str | bytes:
        if self._binary:
            return self._read_data.encode("utf-8")
        return self._read_data

    def write(self, data: str) -> int:
        self.writes.append(data)
        return len(data)

    def flush(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True

    def __enter__(self) -> "_CapturedFile":
        return self

    def __exit__(self, *_exc: object) -> bool:
        self.close()
        return False


def _run_intent_creator(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    intent_json_data: dict[str, object],
) -> tuple[list[list[str]], list[tuple[object, ...]], dict[str, _CapturedFile]]:
    file_contents: dict[str, _CapturedFile] = {}
    run_calls: list[list[str]] = []
    start_calls: list[tuple[object, ...]] = []

    def fake_open(file, mode="r", *_args, **_kwargs):
        file_str = str(file)
        if "/tmp/intent.json" in file_str:
            return _CapturedFile(json.dumps(intent_json_data), binary="b" in mode)
        captured = _CapturedFile(binary="b" in mode)
        # why: the ledger prefix guard re-opens the file in 'rb' mode, so keep only the write handle
        if "r" not in mode:
            file_contents[file_str] = captured
        return captured

    def fake_run(cmd, *_args, **_kwargs):
        run_calls.append(list(cmd))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    worktree = str(tmp_path)
    with monkeypatch.context() as mp:
        mp.setenv("HOLON_TARGET_WORKTREE", worktree)
        mp.setattr(os.path, "exists", lambda _path: True)
        mp.setattr(os, "makedirs", lambda *_args, **_kwargs: None)
        mp.setattr(subprocess, "run", fake_run)
        mp.setattr(intent_creator, "get_workspace_dir", lambda: worktree)
        mp.setattr(intent_creator, "start_branch_from_host_fetch", lambda *args, **_kwargs: start_calls.append(args))
        mp.setattr(builtins, "open", fake_open)
        intent_creator.main()
    return run_calls, start_calls, file_contents


class TestIntentCreator:
    def test_intent_creator_main(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        intent_json_data = {
            **default_assumptions_fields(),
            "branch": "I-12345",
            "description": "Test description",
            "goal": "Test goal",
            "slug": "test-slug",
        }
        run_calls, start_calls, file_contents = _run_intent_creator(monkeypatch, tmp_path, intent_json_data)

        assert len(start_calls) == 1
        assert len(run_calls) >= 5
        called_cmds = [" ".join(cmd) for cmd in run_calls]
        assert remote_git_cmds(called_cmds) == []
        identity = "git -c user.email=intent-agent@holon-agentic-coder.com -c user.name=Holon Intent Agent commit -m "
        assert any(cmd.startswith(identity) for cmd in called_cmds)
        assert not any(cmd.startswith("git config") for cmd in called_cmds)

        written_file_path = next(k for k in file_contents if "ledger/pending/intents/" in k)
        written_file = file_contents[written_file_path]
        assert written_file.writes
        written_data = json.loads(written_file.writes[-1].strip())
        assert written_data["branch"] == "I-12345"
        assert written_data["intent_id"] == "I-12345"
        assert written_data["intent_branch"] == "I-12345/_"
        assert written_data["status"] == "proposed"

    def test_intent_creator_generate_branch_on_the_fly(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        intent_json_data = {
            **default_assumptions_fields(),
            "description": "Test description",
            "goal": "Test goal",
            "slug": "test-slug",
        }
        _run_calls, start_calls, file_contents = _run_intent_creator(monkeypatch, tmp_path, intent_json_data)

        assert len(start_calls) == 1
        written_file_path = next(k for k in file_contents if "ledger/pending/intents/" in k)
        written_file = file_contents[written_file_path]
        assert written_file.writes
        written_data = json.loads(written_file.writes[-1].strip())
        assert written_data["branch"].startswith("I-")
        assert "test-slug" in written_data["branch"]
        assert written_data["status"] == "proposed"

    def test_intent_creator_generate_branch_carries_a_flow_sequence(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        intent_json_data = {
            **default_assumptions_fields(),
            "description": "Test description",
            "goal": "Test goal",
            "slug": "test-slug",
        }
        _calls, _starts, unpatched_files = _run_intent_creator(monkeypatch, tmp_path / "unpatched", intent_json_data)
        monkeypatch.setattr("sandbox_executor.entrypoint.intent_creator.time.time", lambda: 1794446836.0)
        _calls, _starts, patched_files = _run_intent_creator(monkeypatch, tmp_path / "patched", intent_json_data)

        unpatched_row, patched_row = (
            json.loads(files[next(k for k in files if "ledger/pending/intents/" in k)].writes[-1].strip())
            for files in (unpatched_files, patched_files)
        )
        assert re.fullmatch(r"I-1794446836\d{6}-test-slug", patched_row["branch"])
        assert list(patched_row.keys()) == list(unpatched_row.keys())
        assert {key: type(value) for key, value in patched_row.items()} == {
            key: type(value) for key, value in unpatched_row.items()
        }

    def test_intent_creator_with_target_branch(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        intent_json_data = {
            **default_assumptions_fields(),
            "branch": "I-12345",
            "description": "Test description",
            "goal": "Test goal",
            "slug": "test-slug",
            "target_branch": "develop",
        }
        run_calls, start_calls, _file_contents = _run_intent_creator(monkeypatch, tmp_path, intent_json_data)

        assert len(start_calls) == 1
        assert start_calls[0][2:] == ("develop", "I-12345/_")
        called_cmds = [" ".join(cmd) for cmd in run_calls]
        assert remote_git_cmds(called_cmds) == []

    def test_intent_creator_sanitize_slug_spaces(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        intent_json_data = {
            **default_assumptions_fields(),
            "description": "Test description",
            "goal": "Test goal",
            "slug": "bootstrap holon cli intent",
        }
        _run_calls, start_calls, file_contents = _run_intent_creator(monkeypatch, tmp_path, intent_json_data)

        assert len(start_calls) == 1
        written_file_path = next(k for k in file_contents if "ledger/pending/intents/" in k)
        written_file = file_contents[written_file_path]
        assert written_file.writes
        written_data = json.loads(written_file.writes[-1].strip())
        assert written_data["branch"].startswith("I-")
        assert "bootstrap-holon-cli-intent" in written_data["branch"]
        assert written_data["slug"] == "bootstrap-holon-cli-intent"
        assert written_data["status"] == "proposed"

    def test_unresolved_base_branch_exits_with_the_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        data = json.dumps({**default_assumptions_fields(), "branch": "I-1", "description": "d", "goal": "g"})
        err = RuntimeError(
            "branch 'main' does not resolve in the mounted workspace; the host fetches it before dispatch"
        )
        run_calls: list[object] = []

        def fail_start(*_args, **_kwargs):
            raise err

        with monkeypatch.context() as mp:
            mp.setattr(os.path, "exists", lambda _path: True)
            mp.setattr(builtins, "open", lambda *_args, **_kwargs: io.StringIO(data))
            mp.setattr(intent_creator, "get_workspace_dir", lambda: "/ws")
            mp.setattr(intent_creator, "start_branch_from_host_fetch", fail_start)
            mp.setattr(subprocess, "run", lambda *args, **_kwargs: run_calls.append(args))
            with pytest.raises(SystemExit) as exc_info:
                intent_creator.main()
        assert exc_info.value.code == 1
        assert run_calls == []

    def test_a_supplied_slug_over_the_limit_is_rejected_before_any_branch_exists(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        data = json.dumps({**default_assumptions_fields(), "slug": "s" * 33, "description": "d", "goal": "g"})
        start_calls: list[object] = []
        run_calls: list[object] = []

        with monkeypatch.context() as mp:
            mp.setattr(os.path, "exists", lambda _path: True)
            mp.setattr(builtins, "open", lambda *_args, **_kwargs: io.StringIO(data))
            mp.setattr(intent_creator, "get_workspace_dir", lambda: "/ws")
            mp.setattr(
                intent_creator, "start_branch_from_host_fetch", lambda *args, **_kwargs: start_calls.append(args)
            )
            mp.setattr(subprocess, "run", lambda *args, **_kwargs: run_calls.append(args))
            with pytest.raises(SystemExit) as exc_info:
                intent_creator.main()
        assert exc_info.value.code == 1
        assert start_calls == []
        assert run_calls == []
        captured = capsys.readouterr()
        message = captured.out + captured.err
        assert "33 characters" in message
        assert "at most 32 characters" in message

    def test_intent_creator_fails_fast_on_unresolved_questions(self, monkeypatch: pytest.MonkeyPatch) -> None:
        intent_json_data = {
            **default_assumptions_fields(),
            "branch": "I-12345",
            "description": "Test description",
            "goal": "Test goal",
            "open_questions": ["What database should we use?"],
        }
        stderr = io.StringIO()
        with monkeypatch.context() as mp:
            mp.setattr(os.path, "exists", lambda _path: True)
            mp.setattr(builtins, "open", lambda *_args, **_kwargs: io.StringIO(json.dumps(intent_json_data)))
            mp.setattr(sys, "stderr", stderr)
            with pytest.raises(SystemExit) as exc_info:
                intent_creator.main()
        assert exc_info.value.code == 1
        assert stderr.getvalue()

    def test_intent_creator_succeeds_with_resolved_questions(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        intent_json_data = {
            **default_assumptions_fields(),
            "branch": "I-12345",
            "description": "Test description",
            "goal": "Test goal",
            "slug": "test-slug",
            "questions": ["What database should we use?"],
            "answers": {"What database should we use?": "Postgres"},
        }
        run_calls, _start_calls, file_contents = _run_intent_creator(monkeypatch, tmp_path, intent_json_data)

        written_file_path = next(k for k in file_contents if "ledger/pending/intents/" in k)
        written_file = file_contents[written_file_path]
        assert written_file.writes
        written_data = json.loads(written_file.writes[-1].strip())
        assert written_data["questions"] == ["What database should we use?"]
        assert written_data["answers"] == {"What database should we use?": "Postgres"}

        commit_calls = [cmd for cmd in run_calls if "commit" in cmd]
        assert len(commit_calls) > 0
        commit_msg = commit_calls[0][commit_calls[0].index("-m") + 1]
        assert "Resolved Questions" in commit_msg
        assert "Postgres" in commit_msg


@pytest.fixture
def clone_leak_env(monkeypatch: pytest.MonkeyPatch):
    sample = make_gh_probe()
    for name in ("GH_TOKEN", "HOLON_AGENT_KEY", "HOLON_MITM_WEB_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GITHUB_TOKEN", sample)
    url = f"https://x-access-token:{sample}@github.com/myorg/myrepo.git"
    argv = ["git", "clone", "--branch", "I-1792762862-x/_", "--single-branch", "--depth", "1", url, "."]
    failed = SimpleNamespace(
        returncode=128,
        stdout=f"Cloning into '.' from {url}",
        stderr=f"fatal: unable to access '{url}/': The requested URL returned error: 403",
    )
    return sample, argv, failed


def test_run_cmd_clone_echo_and_failure_carry_no_token_fragment(
    clone_leak_env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sample, argv, failed = clone_leak_env
    monkeypatch.setattr(subprocess, "run", lambda *_args, **_kwargs: failed)
    with pytest.raises(SystemExit):
        intent_creator.run_cmd(argv, check=True)
    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert_no_fragment(output, sample)
    assert "Running: git clone --branch I-1792762862-x/_ --single-branch" in output
    assert "github.com/myorg/myrepo.git" in output
    assert "returned error: 403" in output


def _written_intent_row(file_contents: dict[str, _CapturedFile]) -> dict[str, object]:
    written_file_path = next(k for k in file_contents if "ledger/pending/intents/" in k)
    return json.loads(file_contents[written_file_path].writes[-1].strip())


def _commit_subject(run_calls: list[list[str]]) -> str:
    commit_call = next(cmd for cmd in run_calls if "commit" in cmd)
    return commit_call[commit_call.index("-m") + 1].splitlines()[0]


_BASE_INTENT = {**default_assumptions_fields(), "description": "Test description", "goal": "Test goal", "slug": "s"}
_ROW_NAMES_OF_I_12345 = {"intent_id": "I-12345", "intent_branch": "I-12345/_", "branch": "I-12345"}
_ROW_NAME_KEYS = tuple(_ROW_NAMES_OF_I_12345)


@pytest.mark.parametrize(
    "given_id",
    [
        {"branch": "I-12345"},
        {"intent_id": "I-12345"},
        {"intent_id": "I-12345/_"},
        {"branch": "I-12345/_"},
        {"intent_id": "I-12345", "branch": "I-99999-loses"},
        {"intent_id": "", "branch": "I-12345"},
    ],
)
def test_every_shape_of_the_input_id_writes_the_same_row_names_branch_and_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, given_id: dict[str, str]
) -> None:
    run_calls, start_calls, file_contents = _run_intent_creator(monkeypatch, tmp_path, {**_BASE_INTENT, **given_id})

    row = _written_intent_row(file_contents)
    assert {key: row[key] for key in _ROW_NAME_KEYS} == _ROW_NAMES_OF_I_12345
    assert start_calls[0][2:] == ("main", "I-12345/_")
    assert _commit_subject(run_calls) == "intent: created I-12345/_"


def test_a_minted_intent_records_the_three_row_names_of_its_new_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    intent_json_data = {**_BASE_INTENT, "slug": "test-slug"}
    _run_calls, start_calls, file_contents = _run_intent_creator(monkeypatch, tmp_path, intent_json_data)

    row = _written_intent_row(file_contents)
    minted_branch = str(start_calls[0][3])
    assert re.fullmatch(r"I-\d+-test-slug/_", minted_branch)
    assert row["intent_branch"] == minted_branch
    assert row["intent_id"] == row["branch"] == minted_branch.removesuffix("/_")


def test_an_input_without_id_and_without_slug_is_refused_with_the_accepted_names(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    data = json.dumps({**default_assumptions_fields(), "description": "d", "goal": "g"})
    start_calls: list[object] = []

    with monkeypatch.context() as mp:
        mp.setattr(os.path, "exists", lambda _path: True)
        mp.setattr(builtins, "open", lambda *_args, **_kwargs: io.StringIO(data))
        mp.setattr(intent_creator, "get_workspace_dir", lambda: "/ws")
        mp.setattr(intent_creator, "start_branch_from_host_fetch", lambda *args, **_kwargs: start_calls.append(args))
        with pytest.raises(SystemExit) as exc_info:
            intent_creator.main()
    assert exc_info.value.code == 1 and start_calls == []
    message = capsys.readouterr().out
    assert "'intent_id' (or its deprecated alias 'branch') or 'slug' must be provided" in message


def test_a_sub_intent_row_carries_its_lineage_names_unchanged_next_to_its_own_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    child_id = "I-1-parent/P-2-CLA-X/P-3-CLA-X"
    lineage = {
        "parent_intent_id": "I-1-parent",
        "parent_intent_branch": "I-1-parent/_",
        "deciding_branch": "I-1-parent/P-2-CLA-X/E-4-CLA-X/_",
        "parent_plan_id": "P-2-CLA-X",
        "parent_execution_id": "E-4-CLA-X",
        "target_branch": "I-1-parent/P-2-CLA-X/E-4-CLA-X/_",
    }
    intent_json_data = {**_BASE_INTENT, "branch": child_id, **lineage}
    _run_calls, start_calls, file_contents = _run_intent_creator(monkeypatch, tmp_path, intent_json_data)

    row = _written_intent_row(file_contents)
    assert {key: row[key] for key in lineage} == lineage
    assert {key: row[key] for key in _ROW_NAME_KEYS} == {
        "intent_id": child_id,
        "intent_branch": f"{child_id}/_",
        "branch": child_id,
    }
    assert start_calls[0][2:] == (lineage["target_branch"], f"{child_id}/_")


_UNREADABLE_OBJECT = "ce013625030ba8dba906f756967f9e9ca394464a"


def _scripted_git(monkeypatch: pytest.MonkeyPatch, *returncodes: int) -> list[list[str]]:
    calls: list[list[str]] = []
    remaining = list(returncodes)
    stderr = f"error: unable to open loose object {_UNREADABLE_OBJECT}: Permission denied\n"

    def run(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(list(args))
        returncode = remaining.pop(0) if len(remaining) > 1 else remaining[0]
        return subprocess.CompletedProcess(args, returncode, "", stderr if returncode else "")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(git_object_retry, "wait_before_retry", lambda _seconds: None)
    monkeypatch.setattr(git_object_retry, "retry_wait_budget", git_object_retry.WaitBudget())
    return calls


def test_run_cmd_retries_a_transient_unreadable_object(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _scripted_git(monkeypatch, 128, 128, 0)
    assert intent_creator.run_cmd(["git", "show", "HEAD:intent.json"]).returncode == 0
    assert len(calls) == 3


def test_run_cmd_lasting_failure_prints_the_note_and_exits(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = _scripted_git(monkeypatch, 128)
    with pytest.raises(SystemExit) as exc_info:
        intent_creator.run_cmd(["git", "show", "HEAD:intent.json"])
    assert exc_info.value.code == 128
    assert len(calls) == git_object_retry.MAX_ATTEMPTS
    stderr_block = capsys.readouterr().out.split("Stderr:\n", 1)[1]
    assert stderr_block.startswith(
        git_object_retry.lasting_failure_note(
            _UNREADABLE_OBJECT, git_object_retry.MAX_ATTEMPTS, sum(git_object_retry.RETRY_WAITS_SECONDS)
        )
    )
    assert "resumable" in stderr_block.splitlines()[0]


def test_run_cmd_does_not_retry_a_non_git_command(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _scripted_git(monkeypatch, 128)
    assert intent_creator.run_cmd(["gh", "issue", "view"], check=False).returncode == 128
    assert len(calls) == 1
