"""Unit tests for pre-commit credential and scratch file detection."""

import ast
import builtins
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

import scripts.pre_commit_credentials as pre_commit_credentials
from scripts.pre_commit_check import (
    check_file_credentials,
    check_spelling_orthography,
    find_github_credentials,
    is_scratch_file,
    normalise_path,
    run_checks,
)
from tests.leak_assertions import make_gh_probe
from tests.test_complexity_gate import (
    MAX_FUNCTION_COMPLEXITY,
    MAX_FUNCTION_NESTING,
    function_complexity,
    function_nesting_depth,
    iter_qualified_functions,
)

REPO_ROOT = Path(__file__).resolve().parents[3]


class TestPreCommitCheck:
    """Test suite for scripts/pre_commit_check.py."""

    def test_normalise_path_preserves_leading_dot(self):
        # Critical invariant: must preserve leading dot for hidden directories
        assert normalise_path("./.index/action_index.db") == ".index/action_index.db"
        assert normalise_path("./.agents/AGENTS.md") == ".agents/AGENTS.md"
        assert normalise_path(".agents/AGENTS.md") == ".agents/AGENTS.md"
        assert normalise_path("./tmp/scratch.diff") == "tmp/scratch.diff"
        assert normalise_path("./src/main.py") == "src/main.py"

    def test_scratch_file_detection(self):
        # Forbidden paths
        assert is_scratch_file("tmp/doc_improvements.md")[0] is True
        assert is_scratch_file("scratch/scratch_script.py")[0] is True
        assert is_scratch_file("foo.test_tmp.py")[0] is True
        assert is_scratch_file("data.bak")[0] is True
        assert is_scratch_file("file.tmp")[0] is True
        assert is_scratch_file("file.orig")[0] is True

    def test_whitelist_allows_legitimate_test_and_system_files(self):
        # Whitelisted test files
        assert is_scratch_file("tests/test_flow.py")[0] is False
        assert is_scratch_file("apps/sandbox-executor/tests/test_pre_commit_check.py")[0] is False
        assert is_scratch_file("apps/sandbox-executor/tests/test_review_loop.py")[0] is False

        # Legitimate hidden and system files
        assert is_scratch_file(".index/action_index.db")[0] is False
        assert is_scratch_file(".agents/AGENTS.md")[0] is False
        assert is_scratch_file("apps/sandbox-executor/src/sandbox_executor/flow.py")[0] is False

    def test_credential_detection(self, tmp_path: Path):
        # Create a temporary file with a hardcoded secret
        secret_file = tmp_path / "leaked_secret.py"
        secret_file.write_text(
            'API_KEY = "sk-proj-abcdef1234567890abcdef1234567890abcdef1234567890"\n',
            encoding="utf-8",
        )
        violations = check_file_credentials(str(secret_file))
        assert len(violations) > 0
        assert "OpenAI API Key" in violations[0]

    def test_credential_detection_ignores_placeholders(self, tmp_path: Path):
        placeholder_file = tmp_path / "mock_config.py"
        placeholder_file.write_text(
            'API_KEY = "***REDACTED***"\n'
            'TOKEN = "placeholder_token_value_here"\n'
            'TEST_SECRET = "example_secret_for_tests"\n',
            encoding="utf-8",
        )
        violations = check_file_credentials(str(placeholder_file))
        assert len(violations) == 0

    def test_run_checks_clean(self, tmp_path: Path):
        clean_file = tmp_path / "clean_code.py"
        clean_file.write_text("def hello():\n    return 'world'\n", encoding="utf-8")
        code = run_checks([str(clean_file)])
        assert code == 0

    def test_run_checks_scratch_detected(self):
        code = run_checks(["tmp/doc_improvements.md"])
        assert code == 1

    def test_spelling_orthography_detection(self, tmp_path: Path):
        bad_file = tmp_path / "bad_spelling.py"
        bad_file.write_text(
            "# Please initialize the worker and optimize performance.\n"
            "def worker():\n"
            "    # Behavior must be prioritized\n"
            "    pass\n",
            encoding="utf-8",
        )
        violations = check_spelling_orthography(str(bad_file))
        assert len(violations) >= 3
        assert any("initialize" in v for v in violations)
        assert any("optimize" in v for v in violations)
        assert any("Behavior" in v for v in violations)

    def test_spelling_orthography_preserves_license_invariants(self, tmp_path: Path):
        # Spelling-guard invariant: LICENSE files must NEVER be flagged or modified
        license_file = tmp_path / "LICENSE"
        license_file.write_text(
            "Apache License, Version 2.0\n"
            "You may not use this file except in compliance with the License.\n"
            'Licensed under the Apache License, Version 2.0 (the "License");\n'
            "Subject to the terms and conditions of this License, each Contributor hereby grants to You...\n"
            "including the right to optimize, serialize, or initialize code.\n",
            encoding="utf-8",
        )
        violations = check_spelling_orthography(str(license_file))
        assert len(violations) == 0

    def test_spelling_orthography_clean_australian_english(self, tmp_path: Path):
        clean_file = tmp_path / "au_code.py"
        clean_file.write_text(
            "# Please initialise the worker and optimise performance.\n"
            "def worker():\n"
            "    # Behaviour must be prioritised\n"
            "    pass\n",
            encoding="utf-8",
        )
        violations = check_spelling_orthography(str(clean_file))
        assert len(violations) == 0


class TestGitHubCredentialHygiene:
    """The URL-embedded credential pattern and the tracked-file scan for GitHub token shapes."""

    def test_url_embedded_credential_is_detected(self, tmp_path: Path):
        leaked = tmp_path / "clone.sh"
        body = make_gh_probe()[4:]  # token-shaped, but not a provider prefix
        leaked.write_text(f"git clone https://x-access-token:{body}@github.com/myorg/myrepo.git\n")

        violations = check_file_credentials(str(leaked))
        assert any("URL-embedded GitHub credential" in v for v in violations)
        assert find_github_credentials([str(leaked)]) == [(str(leaked), 1, "URL-embedded GitHub credential")]

    @pytest.mark.parametrize(
        "line",
        [
            "git clone https://x-access-token:*******@github.com/myorg/myrepo.git",
            "git clone https://x-access-token:***REDACTED***@github.com/myorg/myrepo.git",
            "git clone https://x-access-token:${GITHUB_TOKEN}@github.com/myorg/myrepo.git",
            "git clone https://github.com/myorg/myrepo.git",
        ],
        ids=["masked", "legacy-marker", "variable-reference", "credential-free"],
    )
    def test_masked_and_referenced_forms_are_not_flagged(self, tmp_path: Path, line: str):
        doc = tmp_path / "notes.md"
        doc.write_text(line + "\n")
        assert find_github_credentials([str(doc)]) == []
        assert not any("URL-embedded" in v for v in check_file_credentials(str(doc)))

    def test_bare_github_token_is_detected_without_path_exemptions(self, tmp_path: Path):
        # Test-directory and placeholder exemptions apply to the per-commit guard, not to this scan.
        fixture = tmp_path / "tests" / "test_example.py"
        fixture.parent.mkdir()
        fixture.write_text(f'EXAMPLE_TOKEN = "{make_gh_probe()}"\n')
        assert find_github_credentials([str(fixture)]) == [(str(fixture), 1, "GitHub Personal Access Token")]

    def test_tracked_files_contain_no_github_credentials(self, monkeypatch: pytest.MonkeyPatch):
        if shutil.which("git") is None or not (REPO_ROOT / ".git").exists():
            pytest.skip("the working tree is not a git checkout, so there is no tracked-file list to scan")
        listed = subprocess.run(["git", "ls-files"], cwd=REPO_ROOT, capture_output=True, text=True, check=True)
        monkeypatch.chdir(REPO_ROOT)

        findings = find_github_credentials(listed.stdout.splitlines())

        # Path, line and pattern name only: the matched value is never reported.
        assert findings == [], "GitHub credential shapes in tracked files: " + ", ".join(
            f"{path}:{line_no} ({name})" for path, line_no, name in findings
        )


def test_check_file_credentials_skips_docs_missing_and_oversized_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    docs_file = tmp_path / "docs" / "guide.md"
    docs_file.parent.mkdir()
    docs_file.write_text('API_KEY = "sk-proj-abcdef1234567890abcdef1234567890"\n', encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert check_file_credentials("docs/guide.md") == []

    missing_file = tmp_path / "does_not_exist.py"
    assert check_file_credentials(str(missing_file)) == []

    large_file = tmp_path / "large.py"
    large_file.write_text('API_KEY = "sk-proj-abcdef1234567890abcdef1234567890"\n', encoding="utf-8")
    monkeypatch.setattr(os.path, "getsize", lambda _p: 2 * 1024 * 1024 + 1)
    assert check_file_credentials(str(large_file)) == []


def test_check_file_credentials_masks_short_and_long_matches_in_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sample = tmp_path / "secrets.py"
    sample.write_text(
        "SHORT = 'tok_1234'\nLONG = 'sk-proj-abcdef1234567890abcdef'\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        pre_commit_credentials,
        "CREDENTIAL_PATTERNS",
        [
            ("Short Token", re.compile(r"tok_[0-9]{4}")),
            *pre_commit_credentials.CREDENTIAL_PATTERNS,
        ],
    )
    violations = check_file_credentials(str(sample))
    assert violations == [
        "Potential Short Token detected at line 1 (match: '***')",
        "Potential OpenAI API Key detected at line 2 (match: 'sk-p***cdef')",
    ]


def test_check_file_credentials_reports_read_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    unreadable = tmp_path / "unreadable.py"
    unreadable.write_text("x = 1\n", encoding="utf-8")

    def fail_open(*_args: object, **_kwargs: object) -> object:
        raise PermissionError("denied")

    monkeypatch.setattr(builtins, "open", fail_open)
    violations = check_file_credentials(str(unreadable))
    assert len(violations) == 1
    assert violations[0].startswith("Unable to read file for scanning:")
    assert "denied" in violations[0]


def test_pre_commit_credentials_functions_stay_within_complexity_and_nesting_limits() -> None:
    script = REPO_ROOT / "scripts" / "pre_commit_credentials.py"
    tree = ast.parse(script.read_text(encoding="utf-8"), filename=str(script))
    violations = [
        (name, cc, depth)
        for name, node in iter_qualified_functions(tree)
        if (cc := function_complexity(node)) > MAX_FUNCTION_COMPLEXITY
        or (depth := function_nesting_depth(node)) > MAX_FUNCTION_NESTING
    ]
    assert violations == []


def test_pre_commit_spelling_functions_stay_within_complexity_and_nesting_limits() -> None:
    script = REPO_ROOT / "scripts" / "pre_commit_spelling.py"
    tree = ast.parse(script.read_text(encoding="utf-8"), filename=str(script))
    metrics = [
        (name, function_complexity(node), function_nesting_depth(node)) for name, node in iter_qualified_functions(tree)
    ]
    violations = [
        (name, cc, depth) for name, cc, depth in metrics if cc > MAX_FUNCTION_COMPLEXITY or depth > MAX_FUNCTION_NESTING
    ]
    assert violations == []
