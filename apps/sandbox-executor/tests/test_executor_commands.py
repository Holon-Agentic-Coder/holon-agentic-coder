import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from sandbox_executor import agent_runner
from sandbox_executor.agent_runner import (
    _check_forbidden_root,
    _clear_dir_contents,
    _handle_remove_readonly,
    cleanup_repo_dir,
)
from sandbox_executor.entrypoint import executor
from sandbox_executor.entrypoint.executor import seams

from tests.executor_fixtures import (
    GitRemoteHarness,
    # why: imported for their autouse fixtures
    _agent_turns_use_run_cmd,  # noqa: F401
    _workspace_is_mounted,  # noqa: F401
)


class _FakeRunner:
    def validate(self) -> None:
        return None

    def get_version(self) -> str:
        return "1.0.0"

    def build_cmd(self, *_args: object, **_kwargs: object) -> list[str]:
        return ["python3", "-c", "print('agent ran')"]


class TestExecutor(GitRemoteHarness):
    def test_redact_args(self) -> None:
        from sandbox_executor.entrypoint.executor import redact_args

        args = [
            "git",
            "clone",
            "https://token:secret@github.com/repo.git",
            "https://single_token@github.com/repo.git",
            "https://github.com/repo.git?token=secret123&password=mypass",
            "not-a-url",
            "--token",
            "secret_token_123",
            "--access-token",
            "access_123",
            "-p",
            "my_pass",
            "--secret",
            "top_secret",
            "--api-key",
            "key_abc",
            "--pattern",
            "*.py",
            "--author",
            "alice",
            "--path",
            "/tmp/test",
            "--auth_token",
            "at_123",
            "--client-secret",
            "cs_123",
            "--client_secret",
            "cs_456",
            "--github-token",
            "gh_token_123",
            "--private-key",
            "priv_key_456",
        ]
        redacted = redact_args(args)
        assert redacted[2] == "https://*******@github.com/repo.git"
        assert redacted[3] == "https://*******@github.com/repo.git"
        assert redacted[4] == "https://github.com/repo.git?token=*******&password=*******"
        assert redacted[5] == "not-a-url"
        assert redacted[6] == "--token"
        assert redacted[7] == "*******"
        assert redacted[8] == "--access-token"
        assert redacted[9] == "*******"
        assert redacted[10] == "-p"
        assert redacted[11] == "my_pass"
        assert redacted[12] == "--secret"
        assert redacted[13] == "*******"
        assert redacted[14] == "--api-key"
        assert redacted[15] == "*******"
        assert redacted[16] == "--pattern"
        assert redacted[17] == "*.py"
        assert redacted[18] == "--author"
        assert redacted[19] == "alice"
        assert redacted[20] == "--path"
        assert redacted[21] == "/tmp/test"
        assert redacted[22] == "--auth_token"
        assert redacted[23] == "*******"
        assert redacted[24] == "--client-secret"
        assert redacted[25] == "*******"
        assert redacted[26] == "--client_secret"
        assert redacted[27] == "*******"
        assert redacted[28] == "--github-token"
        assert redacted[29] == "*******"
        assert redacted[30] == "--private-key"
        assert redacted[31] == "*******"

        # why: a positional value after a chained flag is not masked (known limitation, by design)
        chained = redact_args(["--token", "--verbose", "secret"])
        assert chained == ["--token", "--verbose", "secret"]

        equal_fmt = redact_args(["--token=secret123", "--password=mypass", "--author=alice", "--github-token=gh123"])
        assert equal_fmt == ["--token=*******", "--password=*******", "--author=alice", "--github-token=*******"]

        trailing = redact_args(["git", "clone", "--token"])
        assert trailing == ["git", "clone", "--token"]

        secret_dash = redact_args(["--token", "-secret-value"])
        assert secret_dash == ["--token", "-secret-value"]

        single_char = redact_args(["cmd", "--password", "s"])
        assert single_char == ["cmd", "--password", "*******"]

    def test_redact_text(self) -> None:
        from sandbox_executor.entrypoint.executor import redact_text

        text = "This is a log with a secret URL: https://token:secret@github.com/repo.git and token=secret123 parameter"
        redacted = redact_text(text)
        expected = "This is a log with a secret URL: https://*******@github.com/repo.git and token=******* parameter"
        assert redacted == expected

        extended_text = (
            "api_key=secret_123 auth=abc bearer=def pat=ghi key=jkl Bearer my_jwt_token Authorization: Bearer token_xyz"
        )
        redacted_ext = redact_text(extended_text)
        expected_ext = (
            "api_key=******* auth=******* bearer=******* pat=******* "
            "key=******* Bearer ******* Authorization: Bearer *******"
        )
        assert redacted_ext == expected_ext

        quoted_text = 'token="secret" github_token=\'secret_abc\' {"api_key": "secret"} "auth_key": \'secret\''
        redacted_quoted = redact_text(quoted_text)
        expected_quoted = 'token="*******" github_token=\'*******\' {"api_key": "*******"} "auth_key": \'*******\''
        assert redacted_quoted == expected_quoted

        quoted_spaces = (
            'token="secret with spaces" api_key=\'my secret key\' {"auth_token": "bearer token with spaces"}'
        )
        redacted_spaces = redact_text(quoted_spaces)
        expected_spaces = 'token="*******" api_key=\'*******\' {"auth_token": "*******"}'
        assert redacted_spaces == expected_spaces

        diagnostic_text = "sort_key=xyz cache_key=xyz"
        assert redact_text(diagnostic_text) == diagnostic_text

        benign_text = (
            "--pattern=*.py --author=alice --path=/tmp/test git log -p "
            "monkey=banana donkey=kong compat=1.0.0 compact=true impact=high"
        )
        assert redact_text(benign_text) == benign_text

        assert redact_text("") == ""

    def test_witness_pattern_1_bare_keys_and_credentials(self) -> None:
        from sandbox_executor.entrypoint.executor import redact_text

        assert redact_text('key = "synthetic_val"') == 'key = "*******"'
        assert redact_text("key: synthetic_val") == "key: *******"
        assert redact_text("key=val") == "key=*******"

        assert redact_text('pwd = "my_pass"') == 'pwd = "*******"'
        assert redact_text('passwd = "secret"') == 'passwd = "*******"'
        assert redact_text('client_secret = "cs_xyz"') == 'client_secret = "*******"'
        assert redact_text('db_password = "db_pass"') == 'db_password = "*******"'
        assert redact_text('credential = "cred_abc"') == 'credential = "*******"'
        assert redact_text('credentials = "creds_123"') == 'credentials = "*******"'

    def test_witness_pattern_2_multiline_url_query_isolation(self) -> None:
        from sandbox_executor.entrypoint.executor import redact_text

        wp2_1 = "https://example.com/api?token=\nmode=debug\n"
        assert redact_text(wp2_1) == "https://example.com/api?token=\nmode=debug\n"

        wp2_2 = "https://example.com/api?key=\ncount=42\n"
        assert redact_text(wp2_2) == "https://example.com/api?key=\ncount=42\n"

        wp2_3 = "https://example.com/api?token=dummy_val\nmode=debug\n"
        assert redact_text(wp2_3) == "https://example.com/api?token=*******\nmode=debug\n"

        wp2_4 = "https://example.com/api?keyword=search_term&token=secret_val"
        assert redact_text(wp2_4) == "https://example.com/api?keyword=search_term&token=*******"

        wp2_5 = "https://example.com/api?key&other=123"
        assert redact_text(wp2_5) == "https://example.com/api?key&other=123"

    def test_witness_pattern_3_multiline_yaml_json_nested_keys(self) -> None:
        from sandbox_executor.entrypoint.executor import redact_text

        yaml_input = "cfg:\n  secret:\n    api_key: synthetic_secret_value\n"
        expected_yaml = "cfg:\n  secret:\n    api_key: *******\n"
        assert redact_text(yaml_input) == expected_yaml

        # why: a multiline match on parent secret: must mask only the quoted child value, not the child key name
        yaml_quoted = 'cfg:\n  secret:\n    "api_key": "secret_val"\n'
        expected_yaml_quoted = 'cfg:\n  secret:\n    "api_key": "*******"\n'
        assert redact_text(yaml_quoted) == expected_yaml_quoted

        json_input = '{\n  "secret": {\n    "api_key": "synthetic_secret_value"\n  }\n}'
        expected_json = '{\n  "secret": {\n    "api_key": "*******"\n  }\n}'
        assert redact_text(json_input) == expected_json

    def test_diagnostic_retention_invariants(self) -> None:
        from sandbox_executor.entrypoint.executor import redact_text

        # why: non-secret *_key and look-alike names must stay unmasked so redaction never destroys diagnostic output
        benign_text = (
            "sort_key=asc cache_key=123 primary_key=id foreign_key=user_id "
            "compat=1.0.0 compact=true impact=high monkey=banana donkey=kong"
        )
        assert redact_text(benign_text) == benign_text

        kebab_text = "sort-key=asc cache-key=123 --sort-key=val"
        assert redact_text(kebab_text) == kebab_text

    def test_delimiter_whitespace_preservation(self) -> None:
        from sandbox_executor.entrypoint.executor import redact_text

        assert redact_text('key = "val"') == 'key = "*******"'
        assert redact_text("key  :  val") == "key  :  *******"
        assert redact_text('api_key   =   "secret"') == 'api_key   =   "*******"'
        assert redact_text('token : "secret"') == 'token : "*******"'

    def test_redact_text_oversized_input(self) -> None:
        from sandbox_executor.entrypoint.executor import _MAX_REDACT_INPUT_LEN, redact_text

        big_text = "token=secret " + "x" * (_MAX_REDACT_INPUT_LEN) + " tail end"
        result = redact_text(big_text)

        half_len = _MAX_REDACT_INPUT_LEN // 2
        expected_head = "token=******* " + "x" * (half_len - len("token=secret "))
        expected_tail = "x" * (half_len - len(" tail end")) + " tail end"
        expected = expected_head + "\n... (truncated) ...\n" + expected_tail
        assert result == expected

    def test_safe_float(self) -> None:
        assert executor._safe_float(None, 5.0) == 5.0
        assert executor._safe_float(None) == 0.0
        assert executor._safe_float(3.14) == 3.14
        assert executor._safe_float("2.5") == 2.5
        assert executor._safe_float("invalid", 1.0) == 1.0

    def test_run_cmd_raises_called_process_error(self) -> None:
        with pytest.raises(subprocess.CalledProcessError) as ctx:
            executor.run_cmd(["false"], check=True)
        assert ctx.value.returncode == 1

    def test_clear_dir_contents(self, tmp_path: Path) -> None:
        sub_dir = tmp_path / "subdir"
        file_path = tmp_path / "test.txt"
        sub_dir.mkdir(exist_ok=True)
        file_path.write_text("hello")

        _clear_dir_contents(str(tmp_path))
        assert tmp_path.exists()
        assert os.listdir(tmp_path) == []

        file_path.write_text("hello")
        _clear_dir_contents(str(file_path))
        assert file_path.exists()

    @pytest.mark.parametrize("path", ("/etc", "/etc/apt", "/usr/bin", "/private/var/log"))
    def test_cleanup_repo_dir_forbidden_root(self, monkeypatch: pytest.MonkeyPatch, path: str) -> None:
        with monkeypatch.context() as mp:
            mp.setattr(agent_runner.os.path, "lexists", lambda _p: True)
            with pytest.raises(RuntimeError) as ctx:
                cleanup_repo_dir(path, raise_on_error=True)
        assert "Refusing to perform operation on system root-level directory" in str(ctx.value)

    def test_cleanup_repo_dir_regular_file(self, monkeypatch: pytest.MonkeyPatch) -> None:
        removed: list[str] = []
        with monkeypatch.context() as mp:
            mp.setattr(agent_runner.os.path, "lexists", lambda _p: True)
            mp.setattr(agent_runner.os.path, "ismount", lambda _p: False)
            mp.setattr(agent_runner.os.path, "islink", lambda _p: False)
            mp.setattr(agent_runner.os.path, "isdir", lambda _p: False)
            mp.setattr(agent_runner.os, "remove", lambda p: removed.append(p))
            cleanup_repo_dir("/tmp/repo_file.txt", raise_on_error=True)
        assert removed == ["/tmp/repo_file.txt"]

    @pytest.mark.parametrize("path", ("/etc", "/etc/apt", "/usr/bin", "/private/var/log"))
    def test_clear_dir_contents_forbidden_roots(self, monkeypatch: pytest.MonkeyPatch, path: str) -> None:
        with monkeypatch.context() as mp:
            mp.setattr(agent_runner.os.path, "isdir", lambda _p: True)
            with pytest.raises(RuntimeError) as ctx:
                _clear_dir_contents(path, raise_on_error=True)
        assert "Refusing to perform operation on system root-level directory" in str(ctx.value)

    @pytest.mark.parametrize("path", ("/var", "/etc/apt", "/opt/workspace"))
    def test_check_forbidden_root_blocked_paths(self, path: str) -> None:
        with pytest.raises(RuntimeError) as ctx:
            _check_forbidden_root(path)
        assert "Refusing to perform operation on system root-level directory" in str(ctx.value)

    @pytest.mark.parametrize(
        ("allowed", "forbidden"),
        [("/private/var/folders/xx/yyyy/T/workspace", "/private/var/log"), ("/var/tmp/workspace", "/var/log")],
        ids=["mac_var_folders", "linux_var"],
    )
    def test_check_forbidden_root_allows_scratch_space_under_var(self, allowed: str, forbidden: str) -> None:
        _check_forbidden_root(allowed)

        with pytest.raises(RuntimeError) as ctx:
            _check_forbidden_root(forbidden)
        assert "Refusing to perform operation on system root-level directory" in str(ctx.value)

    def test_check_forbidden_root_symlinks(self, monkeypatch: pytest.MonkeyPatch) -> None:
        with monkeypatch.context() as mp:
            mp.setattr(agent_runner.os.path, "abspath", lambda _p: "/var/folders/etc_symlink")
            mp.setattr(agent_runner.os.path, "realpath", lambda _p: "/private/etc")
            with pytest.raises(RuntimeError) as ctx:
                _check_forbidden_root("/var/folders/etc_symlink")
        assert "Refusing to perform operation on system root-level directory" in str(ctx.value)

    def test_clear_dir_contents_allowed_roots(self, monkeypatch: pytest.MonkeyPatch) -> None:
        listed: list[str] = []

        def fake_listdir(path: str) -> list[str]:
            listed.append(path)
            return []

        with monkeypatch.context() as mp:
            mp.setattr(agent_runner.os.path, "isdir", lambda _p: True)
            mp.setattr(agent_runner.os, "listdir", fake_listdir)
            _clear_dir_contents("/home/user/workspace/repo", raise_on_error=True)
        assert listed == ["/home/user/workspace/repo"]

    def test_clear_dir_contents_raise_on_error(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        (tmp_path / "test.txt").write_text("test")

        def fail_unlink(_path: str) -> None:
            raise PermissionError("Permission denied")

        with monkeypatch.context() as mp:
            mp.setattr(agent_runner.os, "unlink", fail_unlink)
            _clear_dir_contents(str(tmp_path), raise_on_error=False)
            with pytest.raises(PermissionError):
                _clear_dir_contents(str(tmp_path), raise_on_error=True)

    def test_clear_dir_contents_symlink_permission_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        chmod_calls: list[tuple[object, ...]] = []

        def fail_unlink(_path: str) -> None:
            raise PermissionError("Permission denied")

        with monkeypatch.context() as mp:
            mp.setattr(agent_runner.os.path, "isdir", lambda _p: True)
            mp.setattr(agent_runner.os, "listdir", lambda _p: ["symlink_item"])
            mp.setattr(agent_runner.os.path, "islink", lambda _p: True)
            mp.setattr(agent_runner.os, "unlink", fail_unlink)
            mp.setattr(agent_runner.os, "chmod", lambda *args, **kwargs: chmod_calls.append((args, kwargs)))
            _clear_dir_contents("/tmp/workspace_dir")
        assert chmod_calls == []

    def test_handle_remove_readonly(self, monkeypatch: pytest.MonkeyPatch) -> None:
        chmod_calls: list[tuple[tuple[object, ...], dict[str, object]]] = []
        func_calls: list[str] = []
        is_dir_flag = [True]

        with monkeypatch.context() as mp:
            mp.setattr(agent_runner.os.path, "isdir", lambda _p: is_dir_flag[0])
            mp.setattr(agent_runner.os, "chmod", lambda *args, **kwargs: chmod_calls.append((args, kwargs)))

            _handle_remove_readonly(func_calls.append, "/fake/dir", PermissionError("error"))
            assert chmod_calls == [
                (("/fake/dir", stat.S_IWUSR | stat.S_IRUSR | stat.S_IXUSR), {"follow_symlinks": False})
            ]
            assert func_calls == ["/fake/dir"]

            chmod_calls.clear()
            func_calls.clear()

            is_dir_flag[0] = False
            _handle_remove_readonly(func_calls.append, "/fake/file.txt", PermissionError("error"))
            assert chmod_calls == [(("/fake/file.txt", stat.S_IWUSR | stat.S_IRUSR), {"follow_symlinks": False})]
            assert func_calls == ["/fake/file.txt"]

    def test_leaked_git_dir_env_is_stripped_from_git_calls(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        plan_branch = "I-456/P-123/_"
        bare_dir, _ = self._create_bare_remote_with_plan(str(tmp_path), plan_branch)
        workspace_dir = self._clone_workspace(str(tmp_path), bare_dir, plan_branch)

        monkeypatch.setattr(seams, "get_runner", lambda *_args, **_kwargs: _FakeRunner())
        monkeypatch.setenv("HOLON_TARGET_WORKTREE", workspace_dir)
        monkeypatch.setenv("GIT_DIR", "/invalid/nonexistent/git/dir")
        monkeypatch.setattr(seams, "get_workspace_dir", lambda: workspace_dir)
        monkeypatch.setattr(sys, "argv", ["executor.py", plan_branch, "antigravity-agent", "gemini-3.5-flash"])

        executor.main()

        assert not os.path.exists(os.path.join(workspace_dir, "GIT_DIR"))
        assert [d for d in os.listdir(workspace_dir) if d.startswith(".git-unusable-")] == []
        assert executor._probe_git_repo(workspace_dir)[0]
