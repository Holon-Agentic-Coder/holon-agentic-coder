import shutil
import subprocess
from pathlib import Path

import pytest
from sandbox_executor import git_object_retry
from sandbox_executor.entrypoint import local_hygiene_gate, review_markdown_gate
from sandbox_executor.entrypoint.local_hygiene_gate import (
    check_prettier_version_parity,
    run_local_hygiene_gate,
)
from sandbox_executor.entrypoint.review_verification import MISSING_TOOL_EXIT_CODE

from tests.process_helpers import ProcessResult


def _lines(count: int) -> str:
    return "\n".join(f"line_{idx}" for idx in range(count)) + "\n"


def test_ruff_check_failure_reports_changed_python_file(tmp_path: Path) -> None:
    (tmp_path / "mod.py").write_text("import os\n", encoding="utf-8")
    calls: list[list[str]] = []

    def fake_run(cmd: list[str]) -> ProcessResult:
        calls.append(cmd)
        if "check" in cmd and "format" not in cmd:
            return ProcessResult(1, stdout="mod.py:1:8: F401 `os` imported but unused")
        return ProcessResult()

    outcome = run_local_hygiene_gate(str(tmp_path), ["mod.py"], run=fake_run)

    assert not outcome.ok
    assert outcome.checked_python == ("mod.py",)
    assert any("ruff check" in err and "F401" in err for err in outcome.errors)
    assert any("--" in cmd and "mod.py" in cmd for cmd in calls)


def test_ruff_format_failure_reports_changed_python_file(tmp_path: Path) -> None:
    (tmp_path / "mod.py").write_text("x=1\n", encoding="utf-8")

    def fake_run(cmd: list[str]) -> ProcessResult:
        if "format" in cmd and "--check" in cmd:
            return ProcessResult(1, stdout="Would reformat: mod.py")
        return ProcessResult()

    outcome = run_local_hygiene_gate(str(tmp_path), ["mod.py"], run=fake_run)

    assert not outcome.ok
    assert outcome.checked_python == ("mod.py",)
    assert any("ruff format --check" in err and "mod.py" in err for err in outcome.errors)


def test_markdown_prettier_failure_reuses_review_markdown_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    md_file = tmp_path / "docs" / "guide.md"
    md_file.parent.mkdir(parents=True)
    md_file.write_text("#   Messy\n", encoding="utf-8")
    monkeypatch.setattr(review_markdown_gate, "_prettier_command", lambda _repo: ["prettier"])
    calls: list[list[str]] = []

    def fake_run(cmd: list[str]) -> ProcessResult:
        calls.append(cmd)
        if cmd[:2] == ["prettier", "--check"]:
            return ProcessResult(1, stderr="[warn] docs/guide.md\n[warn] Code style issues found.")
        return ProcessResult()

    outcome = run_local_hygiene_gate(str(tmp_path), ["docs/guide.md"], run=fake_run)

    assert not outcome.ok
    assert outcome.checked_markdown == ("docs/guide.md",)
    assert any("docs/guide.md" in err for err in outcome.errors)
    assert all("--write" not in cmd for cmd in calls)


def test_json_validation_failure_with_jq_and_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "broken.json").write_text("{not valid json}\n", encoding="utf-8")
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/jq" if name == "jq" else None)
    jq_calls: list[list[str]] = []

    def fake_run_jq(cmd: list[str]) -> ProcessResult:
        jq_calls.append(cmd)
        if cmd[:3] == ["jq", "empty", "--"]:
            return ProcessResult(4, stderr="parse error: Invalid numeric literal")
        return ProcessResult()

    jq_outcome = run_local_hygiene_gate(str(tmp_path), ["broken.json"], run=fake_run_jq)
    assert not jq_outcome.ok
    assert jq_outcome.checked_json == ("broken.json",)
    assert any("broken.json" in err for err in jq_outcome.errors)
    assert ["jq", "empty", "--", "broken.json"] in jq_calls

    monkeypatch.setattr(shutil, "which", lambda _name: None)
    fallback_outcome = run_local_hygiene_gate(str(tmp_path), ["broken.json"], run=lambda cmd: ProcessResult())
    assert not fallback_outcome.ok
    assert any("broken.json" in err for err in fallback_outcome.errors)

    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/jq" if name == "jq" else None)

    def missing_jq_run(cmd: list[str]) -> ProcessResult:
        if cmd[0] == "jq":
            return ProcessResult(MISSING_TOOL_EXIT_CODE, stderr="jq not found")
        return ProcessResult()

    missing_outcome = run_local_hygiene_gate(str(tmp_path), ["broken.json"], run=missing_jq_run)
    assert not missing_outcome.ok
    assert any("broken.json" in err for err in missing_outcome.errors)


def test_jsonl_validation_failure_reports_bad_line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "events.jsonl").write_text('{"ok": true}\n{"bad": }\n', encoding="utf-8")
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/jq" if name == "jq" else None)

    def fake_run_jq(cmd: list[str]) -> ProcessResult:
        if cmd[:3] == ["jq", "empty", "--"]:
            return ProcessResult(4, stderr="parse error: Unexpected '}'")
        return ProcessResult()

    jq_outcome = run_local_hygiene_gate(str(tmp_path), ["events.jsonl"], run=fake_run_jq)
    assert not jq_outcome.ok
    assert any("events.jsonl" in err for err in jq_outcome.errors)

    monkeypatch.setattr(shutil, "which", lambda _name: None)
    fallback_outcome = run_local_hygiene_gate(str(tmp_path), ["events.jsonl"], run=lambda cmd: ProcessResult())
    assert not fallback_outcome.ok
    assert any("events.jsonl:2" in err for err in fallback_outcome.errors)


def test_large_file_growth_over_1000_lines_fails_naming_file(tmp_path: Path) -> None:
    (tmp_path / "grew.txt").write_text(_lines(1002), encoding="utf-8")
    (tmp_path / "shrunk.txt").write_text(_lines(1000), encoding="utf-8")
    (tmp_path / "same.txt").write_text(_lines(1001), encoding="utf-8")
    (tmp_path / "at_limit.txt").write_text(_lines(1001), encoding="utf-8")
    (tmp_path / "brand_new.txt").write_text(_lines(1005), encoding="utf-8")

    base_contents = {
        "HEAD:grew.txt": _lines(1001),
        "HEAD:shrunk.txt": _lines(1001),
        "HEAD:same.txt": _lines(1001),
        "HEAD:at_limit.txt": _lines(1000),
    }

    def fake_run(cmd: list[str]) -> ProcessResult:
        if cmd[:2] == ["git", "show"]:
            spec = cmd[2]
            if spec in base_contents:
                return ProcessResult(stdout=base_contents[spec])
            return ProcessResult(128, stderr="path does not exist")
        return ProcessResult()

    outcome = run_local_hygiene_gate(
        str(tmp_path),
        ["grew.txt", "shrunk.txt", "same.txt", "at_limit.txt", "brand_new.txt"],
        run=fake_run,
    )

    assert not outcome.ok
    assert len(outcome.errors) == 1
    assert "grew.txt" in outcome.errors[0]
    assert "1001" in outcome.errors[0]
    assert "1002" in outcome.errors[0]


def test_prettier_version_parity_mismatch_returns_both_versions(tmp_path: Path) -> None:
    dockerfile = tmp_path / "apps" / "sandbox-executor" / "Dockerfile"
    dockerfile.parent.mkdir(parents=True)
    dockerfile.write_text(
        "RUN npm install -g --no-audit --no-fund prettier@3.10.2\nRUN npx --yes prettier@3.8.4 --version\n",
        encoding="utf-8",
    )
    ci_workflow = tmp_path / ".github" / "workflows" / "test-hygiene.yml"
    ci_workflow.parent.mkdir(parents=True)
    ci_workflow.write_text(
        "run: npm install -g --no-audit --no-fund prettier@3.9.0\n",
        encoding="utf-8",
    )

    assert check_prettier_version_parity(str(tmp_path)) == ("3.10.2", "3.9.0", False)

    ci_workflow.write_text("run: echo no prettier pin\n", encoding="utf-8")
    assert check_prettier_version_parity(str(tmp_path)) == ("3.10.2", None, False)


def test_repo_prettier_version_parity_matches() -> None:
    repo_root = Path(__file__).resolve().parents[3]
    dockerfile_ver, ci_ver, ok = check_prettier_version_parity(str(repo_root))

    assert ok is True
    assert dockerfile_ver is not None
    assert dockerfile_ver == ci_ver


def test_clean_pass_across_all_file_types(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "good.py").write_text("VALUE = 1\n", encoding="utf-8")
    (tmp_path / "readme.md").write_text("# Title\n", encoding="utf-8")
    (tmp_path / "data.json").write_text("false\n", encoding="utf-8")
    (tmp_path / "log.jsonl").write_text('{"a": 1}\n{"b": 2}\n', encoding="utf-8")
    (tmp_path / "untouched_bad.py").write_text("def broken(:\n", encoding="utf-8")
    (tmp_path / "untouched_bad.json").write_text("{broken\n", encoding="utf-8")

    monkeypatch.setattr(review_markdown_gate, "_prettier_command", lambda _repo: ["prettier"])
    monkeypatch.setattr(local_hygiene_gate.shutil, "which", lambda name: f"/usr/bin/{name}")
    calls: list[list[str]] = []

    def fake_run(cmd: list[str]) -> ProcessResult:
        calls.append(cmd)
        return ProcessResult()

    outcome = run_local_hygiene_gate(
        str(tmp_path),
        ["good.py", "readme.md", "data.json", "log.jsonl"],
        run=fake_run,
    )

    assert outcome.ok is True
    assert outcome.errors == ()
    assert outcome.checked_python == ("good.py",)
    assert outcome.checked_markdown == ("readme.md",)
    assert outcome.checked_json == ("data.json", "log.jsonl")
    flattened = [arg for cmd in calls for arg in cmd]
    assert "untouched_bad.py" not in flattened
    assert "untouched_bad.json" not in flattened


def test_empty_or_deleted_changed_paths_pass_without_invoking_tools(tmp_path: Path) -> None:
    calls: list[list[str]] = []

    def fake_run(cmd: list[str]) -> ProcessResult:
        calls.append(cmd)
        return ProcessResult()

    empty_outcome = run_local_hygiene_gate(str(tmp_path), [], run=fake_run)
    deleted_outcome = run_local_hygiene_gate(str(tmp_path), ["deleted.py", "gone.md", "removed.json"], run=fake_run)

    assert empty_outcome.ok is True
    assert deleted_outcome.ok is True
    assert calls == []


@pytest.mark.skipif(shutil.which("jq") is None, reason="jq is not installed")
def test_real_jq_validates_json_and_jsonl(tmp_path: Path) -> None:
    (tmp_path / "obj.json").write_text('{"ok": true}\n', encoding="utf-8")
    (tmp_path / "false.json").write_text("false\n", encoding="utf-8")
    (tmp_path / "null.json").write_text("null\n", encoding="utf-8")
    (tmp_path / "events.jsonl").write_text('{"a": 1}\n{"b": false}\nnull\n', encoding="utf-8")
    (tmp_path / "broken.json").write_text("{not valid}\n", encoding="utf-8")
    (tmp_path / "broken.jsonl").write_text('{"ok": true}\n{"bad": }\n', encoding="utf-8")

    valid_outcome = run_local_hygiene_gate(
        str(tmp_path),
        ["obj.json", "false.json", "null.json", "events.jsonl"],
    )
    assert valid_outcome.ok is True
    assert valid_outcome.errors == ()
    assert valid_outcome.checked_json == ("obj.json", "false.json", "null.json", "events.jsonl")

    invalid_outcome = run_local_hygiene_gate(
        str(tmp_path),
        ["broken.json", "broken.jsonl"],
    )
    assert not invalid_outcome.ok
    assert any("broken.json" in err for err in invalid_outcome.errors)
    assert any("broken.jsonl" in err for err in invalid_outcome.errors)


def test_binary_files_do_not_crash_default_runner_or_growth_check(tmp_path: Path) -> None:
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True, capture_output=True)

    binary_payload = b"\x89PNG\r\n\x1a\n\xff\xfe\x00\x80" * 16
    (tmp_path / "blob.bin").write_bytes(binary_payload)
    (tmp_path / "replaced.bin").write_bytes(binary_payload)
    subprocess.run(["git", "add", "blob.bin", "replaced.bin"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "add binary fixtures"], cwd=tmp_path, check=True, capture_output=True)

    (tmp_path / "blob.bin").write_bytes(binary_payload + b"\xff\x00")
    (tmp_path / "replaced.bin").write_text(_lines(1005), encoding="utf-8")

    outcome = run_local_hygiene_gate(str(tmp_path), ["blob.bin", "replaced.bin"])

    assert outcome.ok is True
    assert outcome.errors == ()


UNREADABLE_OBJECT = "ce013625030ba8dba906f756967f9e9ca394464a"
UNREADABLE_STDERR = f"error: unable to open loose object {UNREADABLE_OBJECT}: Permission denied\n"


@pytest.fixture
def scripted_run(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    calls: list[list[str]] = []
    monkeypatch.setattr(git_object_retry, "wait_before_retry", lambda _seconds: None)
    monkeypatch.setattr(git_object_retry, "retry_wait_budget", git_object_retry.WaitBudget())

    def run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(list(command))
        returncode = 0 if len(calls) > 1 and command[-1] == "HEAD:transient.py" else 128
        return subprocess.CompletedProcess(command, returncode, "base\n", "" if returncode == 0 else UNREADABLE_STDERR)

    monkeypatch.setattr(subprocess, "run", run)
    return calls


def test_default_runner_retries_a_transient_unreadable_object(tmp_path: Path, scripted_run: list[list[str]]) -> None:
    result = local_hygiene_gate._default_run(str(tmp_path))(["git", "show", "HEAD:transient.py"])
    assert result.returncode == 0
    assert len(scripted_run) == 2


def test_default_runner_lasting_unreadable_object_puts_the_note_first(
    tmp_path: Path, scripted_run: list[list[str]]
) -> None:
    result = local_hygiene_gate._default_run(str(tmp_path))(["git", "show", "HEAD:lasting.py"])
    assert result.returncode == 128
    assert len(scripted_run) == git_object_retry.MAX_ATTEMPTS
    assert result.stderr.startswith(
        git_object_retry.lasting_failure_note(
            UNREADABLE_OBJECT, git_object_retry.MAX_ATTEMPTS, sum(git_object_retry.RETRY_WAITS_SECONDS)
        )
    )


def test_default_runner_runs_a_tool_that_is_not_git_once(tmp_path: Path, scripted_run: list[list[str]]) -> None:
    result = local_hygiene_gate._default_run(str(tmp_path))(["ruff", "check", "lasting.py"])
    assert result.stderr == UNREADABLE_STDERR
    assert len(scripted_run) == 1
