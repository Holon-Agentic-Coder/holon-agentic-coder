from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest
from sandbox_executor.config_env_parse import parse_env_text
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.setup_env_file import update_user_env_file


def test_creates_new_env_with_0600_and_parent_0700(tmp_path: Path) -> None:
    target = tmp_path / "nested" / ".holon" / ".env"

    result = update_user_env_file({"HOLON_AGENT": "codex", "GITHUB_TOKEN": "ghp_test_token"}, path=target)

    assert result == target
    assert stat.S_IMODE(target.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    parsed = parse_env_text(target.read_text(encoding="utf-8"), str(target))
    assert parsed.warnings == []
    assert parsed.values == {"HOLON_AGENT": "codex", "GITHUB_TOKEN": "ghp_test_token"}


def test_tightens_loose_permissions_and_preserves_comments_blank_lines_and_order(tmp_path: Path) -> None:
    target = tmp_path / ".holon" / ".env"
    target.parent.mkdir(mode=0o755)
    original = (
        "# User configuration\n\nHOLON_AGENT=codex\n# Keep this comment\nHOLON_EXTRA=keep-me\nHOLON_MODEL=old-model\n"
    )
    target.write_text(original, encoding="utf-8")
    os.chmod(target, 0o644)

    update_user_env_file({"HOLON_MODEL": "gpt-5.4", "GITHUB_TOKEN": "ghp_added"}, path=target)

    assert stat.S_IMODE(target.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert target.read_text(encoding="utf-8") == (
        "# User configuration\n"
        "\n"
        "HOLON_AGENT=codex\n"
        "# Keep this comment\n"
        "HOLON_EXTRA=keep-me\n"
        "HOLON_MODEL=gpt-5.4\n"
        "GITHUB_TOKEN=ghp_added\n"
    )


def test_duplicate_key_updates_at_last_occurrence_and_round_trips(tmp_path: Path) -> None:
    target = tmp_path / ".holon" / ".env"
    target.parent.mkdir()
    target.write_text("HOLON_MODEL=first\n# middle\nHOLON_MODEL=second\n", encoding="utf-8")

    update_user_env_file({"HOLON_MODEL": "third"}, path=target)

    text = target.read_text(encoding="utf-8")
    assert text == "HOLON_MODEL=first\n# middle\nHOLON_MODEL=third\n"
    parsed = parse_env_text(text, str(target))
    assert parsed.values["HOLON_MODEL"] == "third"


@pytest.mark.parametrize(
    "value",
    [
        "plain-value",
        "value with spaces",
        "  padded value  ",
        "contains # hash",
        "has 'single' quotes",
        'has "double" quotes',
        "",
    ],
)
def test_values_round_trip_through_parse_env_text(tmp_path: Path, value: str) -> None:
    target = tmp_path / ".holon" / ".env"

    update_user_env_file({"HOLON_TEST_VALUE": value}, path=target)

    parsed = parse_env_text(target.read_text(encoding="utf-8"), str(target))
    assert parsed.warnings == []
    assert parsed.values == {"HOLON_TEST_VALUE": value}


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("ANTHROPIC_API_KEY", "sk-secret-never-leak"),
        ("CLAUDE_CODE_OAUTH_TOKEN", "oauth-secret-never-leak"),
        ("HOLON_ROLE", "executor"),
        ("INVALID_KEY", "secret-never-leak"),
        ("HOLON_AGENT_KEY", "line1\nline2-secret"),
        ("HOLON_AGENT_KEY", "line1\rline2-secret"),
        ("HOLON_AGENT_KEY", "line1\x0bline2-secret"),
        ("HOLON_AGENT_KEY", "line1\u2028line2-secret"),
        ("HOLON_AGENT_KEY", "trailing-secret\n"),
        ("HOLON_AGENT_KEY", "null\x00secret"),
        ("HOLON_AGENT_KEY", """both 'single' and "double" secret"""),
    ],
)
def test_rejects_disallowed_keys_and_unquotable_values_without_touching_disk_or_leaking(
    tmp_path: Path, key: str, value: str
) -> None:
    target = tmp_path / ".holon" / ".env"

    with pytest.raises(CliRefusal) as exc_info:
        update_user_env_file({key: value}, path=target)

    assert not target.exists()
    assert not target.parent.exists()
    assert value not in exc_info.value.message
    assert "secret" not in exc_info.value.message


def test_empty_updates_does_not_create_missing_env(tmp_path: Path) -> None:
    target = tmp_path / ".holon" / ".env"

    result = update_user_env_file({}, path=target)

    assert result == target
    assert not target.exists()
    assert not target.parent.exists()


def test_empty_updates_preserves_existing_bytes_and_mtime(tmp_path: Path) -> None:
    target = tmp_path / ".holon" / ".env"
    target.parent.mkdir()
    target.write_text("# unchanged\nHOLON_AGENT=codex\n", encoding="utf-8")
    before_bytes = target.read_bytes()
    before_mtime_ns = target.stat().st_mtime_ns

    update_user_env_file({}, path=target)

    assert target.read_bytes() == before_bytes
    assert target.stat().st_mtime_ns == before_mtime_ns


def test_replace_failure_cleans_up_tempfile_and_preserves_original(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / ".holon" / ".env"
    target.parent.mkdir()
    target.write_text("HOLON_AGENT=codex\n", encoding="utf-8")
    original = target.read_bytes()

    def failing_replace(_src: Path, _dst: Path) -> None:
        raise OSError("simulated replace failure")

    monkeypatch.setattr(os, "replace", failing_replace)

    with pytest.raises(CliRefusal):
        update_user_env_file({"HOLON_MODEL": "gpt-5.4"}, path=target)

    assert target.read_bytes() == original
    assert [entry.name for entry in target.parent.iterdir()] == [".env"]
