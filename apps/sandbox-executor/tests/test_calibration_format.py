from __future__ import annotations

import json
import os
import shlex
import subprocess
from pathlib import Path

import pytest
from sandbox_executor import calibration_format
from sandbox_executor.calibration_format import (
    CI_MATCHING_PRETTIER,
    CalibrationFormatError,
    _resolve_prettier_cmd,
    _run_prettier,
    detect_pinned_prettier_version,
    format_calibration_report,
    prettier_npx_command,
    prettier_reproduce_command,
    repository_prettier_failure,
    resolve_installed_prettier,
)
from sandbox_executor.prettier_config_guard import NO_CONFIG_FLAG, NO_EDITORCONFIG_FLAG

_REPORT_REL = "calibration/report.md"
_PATH_PRETTIER = "/usr/local/bin/prettier"
_NPX = "/usr/bin/npx"
_FULLY_ISOLATED = (NO_CONFIG_FLAG, NO_EDITORCONFIG_FLAG)


def _write_stub(path: Path, *, executable: bool = True, mtime: int | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n", encoding="utf-8")
    os.chmod(path, 0o755 if executable else 0o644)
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def _cached_prettier(
    home: Path,
    cache_hash: str,
    *,
    manifest: dict | None = None,
    executable: bool = True,
    installed: int | None = None,
) -> Path:
    cache_dir = home / ".npm" / "_npx" / cache_hash
    cache_dir.mkdir(parents=True, exist_ok=True)
    package_json = cache_dir / "package.json"
    package_json.write_text(json.dumps(manifest or {"dependencies": {"prettier": "^3.6.2"}}), encoding="utf-8")
    if installed is not None:
        os.utime(package_json, (installed, installed))
    return _write_stub(cache_dir / "node_modules" / ".bin" / "prettier", executable=executable)


def _symlinked_cached_prettier(home: Path, cache_hash: str, *, manifest: dict, installed: int) -> Path:
    cache_dir = home / ".npm" / "_npx" / cache_hash
    target = _write_stub(cache_dir / "node_modules" / "prettier" / "bin" / "prettier.cjs", mtime=499_162_500)
    link = cache_dir / "node_modules" / ".bin" / "prettier"
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(target)
    package_json = cache_dir / "package.json"
    package_json.write_text(json.dumps(manifest), encoding="utf-8")
    os.utime(package_json, (installed, installed))
    return link


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    return fake_home


@pytest.fixture
def worktree(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    return repo


def test_repo_local_prettier_wins_over_every_other_source(home, worktree, monkeypatch):
    local_bin = _write_stub(worktree / "node_modules" / ".bin" / "prettier")
    _cached_prettier(home, "abc")
    monkeypatch.setattr(calibration_format.shutil, "which", {"prettier": _PATH_PRETTIER, "npx": _NPX}.get)

    assert _resolve_prettier_cmd(str(worktree)) == (str(local_bin),)


def test_non_executable_repo_local_prettier_is_skipped(home, worktree, monkeypatch):
    _write_stub(worktree / "node_modules" / ".bin" / "prettier", executable=False)
    monkeypatch.setattr(calibration_format.shutil, "which", {"prettier": _PATH_PRETTIER, "npx": _NPX}.get)

    assert _resolve_prettier_cmd(str(worktree)) == CI_MATCHING_PRETTIER


def test_path_prettier_is_never_trusted_over_npx(home, worktree, monkeypatch):
    monkeypatch.setattr(calibration_format.shutil, "which", {"prettier": _PATH_PRETTIER, "npx": _NPX}.get)

    assert _resolve_prettier_cmd(str(worktree)) == CI_MATCHING_PRETTIER


def test_cached_npx_prettier_wins_over_path_prettier(home, worktree, monkeypatch):
    cached = _cached_prettier(home, "abc")
    monkeypatch.setattr(calibration_format.shutil, "which", {"prettier": _PATH_PRETTIER, "npx": _NPX}.get)

    assert _resolve_prettier_cmd(str(worktree)) == (str(cached),)


def test_newest_executable_cached_npx_prettier_is_selected(home, worktree, monkeypatch):
    _cached_prettier(home, "older", installed=1_700_000_100)
    newest = _cached_prettier(home, "newer", installed=1_700_000_200)
    _cached_prettier(home, "newest-not-executable", executable=False, installed=1_700_000_300)
    monkeypatch.setattr(calibration_format.shutil, "which", {"npx": _NPX}.get)

    assert _resolve_prettier_cmd(str(worktree)) == (str(newest),)


@pytest.mark.parametrize(
    "manifest",
    [
        {"dependencies": {"prettier": "3.8.4"}},
        {"_npx": {"packages": ["prettier@3.8.4"]}, "dependencies": {"prettier": "^3.8.4"}},
        {"dependencies": {"prettier-plugin-x": "^1.0.0", "prettier": "^3.6.2"}},
        {"_npx": {"packages": ["markdownlint-cli2"]}, "dependencies": {"markdownlint-cli2": "^0.18.0"}},
    ],
    ids=["exact-pin", "npx-pinned-request", "extra-package", "transitive-copy"],
)
def test_newer_pinned_or_transitive_cache_entry_is_skipped(home, worktree, monkeypatch, manifest):
    unpinned = _cached_prettier(home, "unpinned", installed=1_700_000_100)
    _cached_prettier(home, "other", manifest=manifest, installed=1_700_000_900)
    monkeypatch.setattr(calibration_format.shutil, "which", {"npx": _NPX}.get)

    assert _resolve_prettier_cmd(str(worktree)) == (str(unpinned),)


def test_prettier_latest_npx_cache_entry_is_selected(home, worktree, monkeypatch):
    cached = _cached_prettier(home, "latest", manifest={"_npx": {"packages": ["prettier@latest"]}})
    monkeypatch.setattr(calibration_format.shutil, "which", {"npx": _NPX}.get)

    assert _resolve_prettier_cmd(str(worktree)) == (str(cached),)


def test_newer_prettier_latest_entry_wins_over_older_bare_prettier_entry(home, worktree, monkeypatch):
    _cached_prettier(home, "bare", manifest={"_npx": {"packages": ["prettier"]}}, installed=1_700_000_100)
    latest = _cached_prettier(
        home, "latest", manifest={"_npx": {"packages": ["prettier@latest"]}}, installed=1_700_000_200
    )
    monkeypatch.setattr(calibration_format.shutil, "which", {"npx": _NPX}.get)

    assert _resolve_prettier_cmd(str(worktree)) == (str(latest),)


def test_only_pinned_npx_cache_entry_falls_back_to_ci_matching_npx(home, worktree, monkeypatch):
    _cached_prettier(home, "pinned", manifest={"_npx": {"packages": ["prettier@3.8.4"]}})
    monkeypatch.setattr(calibration_format.shutil, "which", {"npx": _NPX}.get)

    assert _resolve_prettier_cmd(str(worktree)) == CI_MATCHING_PRETTIER


def test_cache_entries_are_ranked_by_install_time_not_symlink_target(home, worktree, monkeypatch):
    unpinned = {"_npx": {"packages": ["prettier"]}, "dependencies": {"prettier": "^3.6.2"}}
    _symlinked_cached_prettier(home, "ffff-older", manifest=unpinned, installed=1_700_000_100)
    newer = _symlinked_cached_prettier(home, "0000-newer", manifest=unpinned, installed=1_700_000_200)
    monkeypatch.setattr(calibration_format.shutil, "which", {"npx": _NPX}.get)

    assert _resolve_prettier_cmd(str(worktree)) == (str(newer),)


def test_cache_entry_without_package_json_is_skipped(home, worktree, monkeypatch):
    cached = _cached_prettier(home, "abc")
    (cached.parents[2] / "package.json").unlink()
    monkeypatch.setattr(calibration_format.shutil, "which", {"npx": _NPX}.get)

    assert _resolve_prettier_cmd(str(worktree)) == CI_MATCHING_PRETTIER


def test_missing_npx_cache_falls_back_to_npx(home, worktree, monkeypatch):
    monkeypatch.setattr(calibration_format.shutil, "which", {"npx": _NPX}.get)

    assert _resolve_prettier_cmd(str(worktree)) == CI_MATCHING_PRETTIER


def test_missing_prettier_and_npx_fails_closed_without_running_prettier(home, worktree, monkeypatch):
    def unexpected_run(*_args: object) -> subprocess.CompletedProcess[str]:
        raise AssertionError("prettier must not run when no command resolves")

    monkeypatch.setattr(calibration_format.shutil, "which", {}.get)
    monkeypatch.setattr(calibration_format, "_run_prettier", unexpected_run)

    assert _resolve_prettier_cmd(str(worktree)) is None
    assert repository_prettier_failure(_REPORT_REL, str(worktree)) == "no prettier binary found and npx is not on PATH"


def _record_subprocess_runs(monkeypatch: pytest.MonkeyPatch) -> list[tuple[list[str], dict]]:
    calls: list[tuple[list[str], dict]] = []

    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(calibration_format.subprocess, "run", fake_run)
    return calls


def test_run_prettier_executes_resolved_cached_binary(home, worktree, monkeypatch):
    cached = _cached_prettier(home, "abc")
    monkeypatch.setattr(calibration_format.shutil, "which", {"npx": _NPX}.get)
    calls = _record_subprocess_runs(monkeypatch)

    _run_prettier("--write", _REPORT_REL, str(worktree))

    assert calls[0][0] == [str(cached), *_FULLY_ISOLATED, "--write", _REPORT_REL]
    assert calls[0][1]["cwd"] == str(worktree)


def test_run_prettier_executes_repo_local_binary(home, worktree, monkeypatch):
    local_bin = _write_stub(worktree / "node_modules" / ".bin" / "prettier")
    monkeypatch.setattr(calibration_format.shutil, "which", {}.get)
    calls = _record_subprocess_runs(monkeypatch)

    _run_prettier("--write", _REPORT_REL, str(worktree))

    assert calls[0][0] == [str(local_bin), *_FULLY_ISOLATED, "--write", _REPORT_REL]
    assert calls[0][1]["cwd"] == str(worktree)


def test_run_prettier_falls_back_to_ci_matching_argv_when_nothing_resolves(home, worktree, monkeypatch):
    monkeypatch.setattr(calibration_format.shutil, "which", {}.get)
    calls = _record_subprocess_runs(monkeypatch)

    _run_prettier("--write", _REPORT_REL, str(worktree))

    assert calls[0][0] == [*CI_MATCHING_PRETTIER, *_FULLY_ISOLATED, "--write", _REPORT_REL]
    assert calls[0][1]["cwd"] == str(worktree)


def _write_workflow(worktree: Path, filename: str, content: str) -> Path:
    workflow = worktree / ".github" / "workflows" / filename
    workflow.parent.mkdir(parents=True, exist_ok=True)
    workflow.write_text(content, encoding="utf-8")
    return workflow


def _write_local_prettier(worktree: Path, version: str) -> Path:
    local_bin = _write_stub(worktree / "node_modules" / ".bin" / "prettier")
    pkg = worktree / "node_modules" / "prettier" / "package.json"
    pkg.parent.mkdir(parents=True, exist_ok=True)
    pkg.write_text(json.dumps({"name": "prettier", "version": version}), encoding="utf-8")
    return local_bin


@pytest.mark.parametrize("filename", ["ci.yml", "hygiene.yaml"])
def test_workflow_pin_resolves_to_pinned_npx_command(home, worktree, monkeypatch, filename):
    _write_workflow(worktree, filename, 'run: npx --yes prettier@3.8.4 --check "**/*.md"\n')
    monkeypatch.setattr(calibration_format.shutil, "which", {"npx": _NPX}.get)

    assert detect_pinned_prettier_version(str(worktree)) == "3.8.4"
    assert _resolve_prettier_cmd(str(worktree)) == ("npx", "--yes", "prettier@3.8.4")


def test_workflow_pin_selects_matching_cached_entry_over_newer_latest(home, worktree, monkeypatch):
    _write_workflow(worktree, "ci.yml", 'run: npx --yes prettier@3.8.4 --check "**/*.md"\n')
    pinned_cache = _cached_prettier(
        home, "pinned-384", manifest={"_npx": {"packages": ["prettier@3.8.4"]}}, installed=1_700_000_100
    )
    _cached_prettier(
        home, "newer-latest", manifest={"_npx": {"packages": ["prettier@latest"]}}, installed=1_700_000_900
    )
    monkeypatch.setattr(calibration_format.shutil, "which", {"npx": _NPX}.get)

    assert _resolve_prettier_cmd(str(worktree)) == (str(pinned_cache),)


def test_workflow_pin_skips_mismatched_local_binary_and_accepts_matching_version(home, worktree, monkeypatch):
    _write_workflow(worktree, "ci.yml", 'run: npx --yes prettier@3.8.4 --check "**/*.md"\n')
    _write_local_prettier(worktree, "3.6.2")
    monkeypatch.setattr(calibration_format.shutil, "which", {"npx": _NPX}.get)

    assert _resolve_prettier_cmd(str(worktree)) == ("npx", "--yes", "prettier@3.8.4")

    matching_local = _write_local_prettier(worktree, "3.8.4")
    assert _resolve_prettier_cmd(str(worktree)) == (str(matching_local),)


def test_run_prettier_executes_workflow_pinned_version(home, worktree, monkeypatch):
    _write_workflow(worktree, "ci.yml", 'run: npx --yes prettier@3.8.4 --check "**/*.md"\n')
    monkeypatch.setattr(calibration_format.shutil, "which", {"npx": _NPX}.get)
    calls = _record_subprocess_runs(monkeypatch)

    _run_prettier("--write", _REPORT_REL, str(worktree))

    assert calls[0][0] == ["npx", "--yes", "prettier@3.8.4", *_FULLY_ISOLATED, "--write", _REPORT_REL]
    assert calls[0][1]["cwd"] == str(worktree)


@pytest.mark.parametrize(
    ("manifest", "expected"),
    [
        ({"devDependencies": {"prettier": "3.8.4"}}, ("npx", "--yes", "prettier@3.8.4")),
        ({"dependencies": {"prettier": "=3.8.4"}}, ("npx", "--yes", "prettier@3.8.4")),
        ({"devDependencies": {"prettier": "^3.8.4"}}, CI_MATCHING_PRETTIER),
        ({"dependencies": {"prettier": "latest"}}, CI_MATCHING_PRETTIER),
    ],
)
def test_package_json_pin_vs_range(home, worktree, monkeypatch, manifest, expected):
    (worktree / "package.json").write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setattr(calibration_format.shutil, "which", {"npx": _NPX}.get)

    assert _resolve_prettier_cmd(str(worktree)) == expected


def test_workflow_pin_takes_precedence_over_package_json_pin(home, worktree, monkeypatch):
    _write_workflow(worktree, "ci.yml", 'run: npx --yes prettier@3.8.4 --check "**/*.md"\n')
    (worktree / "package.json").write_text(json.dumps({"devDependencies": {"prettier": "3.5.0"}}), encoding="utf-8")
    monkeypatch.setattr(calibration_format.shutil, "which", {"npx": _NPX}.get)

    assert detect_pinned_prettier_version(str(worktree)) == "3.8.4"
    assert _resolve_prettier_cmd(str(worktree)) == ("npx", "--yes", "prettier@3.8.4")


@pytest.mark.parametrize(
    "workflow_content",
    [
        "run: npx @scope/prettier@3.8.4 --check .\n",
        "uses: owner/prettier@3.8.4\n",
    ],
    ids=["scoped-package", "github-action"],
)
def test_workflow_pin_ignores_scoped_packages_and_owner_slash_references(home, worktree, monkeypatch, workflow_content):
    _write_workflow(worktree, "ci.yml", workflow_content)
    monkeypatch.setattr(calibration_format.shutil, "which", {"npx": _NPX}.get)

    assert detect_pinned_prettier_version(str(worktree)) is None
    assert _resolve_prettier_cmd(str(worktree)) == CI_MATCHING_PRETTIER


def _write_global_prettier(
    root: Path,
    *,
    version: str | None = "3.10.2",
    package_name: str = "prettier",
    raw_manifest: str | None = None,
) -> Path:
    pkg_dir = root / "lib" / "node_modules" / "prettier"
    target = _write_stub(pkg_dir / "bin" / "prettier.cjs")
    if raw_manifest is not None:
        (pkg_dir / "package.json").write_text(raw_manifest, encoding="utf-8")
    elif version is not None:
        manifest = {"name": package_name, "version": version}
        (pkg_dir / "package.json").write_text(json.dumps(manifest), encoding="utf-8")
    link = root / "bin" / "prettier"
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(target)
    return link


@pytest.mark.parametrize("npx_present", [True, False], ids=["with-npx", "without-npx"])
def test_workflow_pin_resolves_matching_path_prettier_offline(home, worktree, tmp_path, monkeypatch, npx_present):
    _write_workflow(worktree, "test-hygiene.yml", "run: npm install -g --no-audit --no-fund prettier@3.10.2\n")
    global_prettier = _write_global_prettier(tmp_path / "global", version="3.10.2")
    binaries = {"prettier": str(global_prettier)}
    if npx_present:
        binaries["npx"] = _NPX
    monkeypatch.setattr(calibration_format.shutil, "which", binaries.get)

    assert _resolve_prettier_cmd(str(worktree)) == (str(global_prettier),)


def test_pinned_resolution_precedence_local_beats_cache_beats_path_beats_npx(home, worktree, tmp_path, monkeypatch):
    _write_workflow(worktree, "test-hygiene.yml", "run: npm install -g --no-audit --no-fund prettier@3.10.2\n")
    global_prettier = _write_global_prettier(tmp_path / "global", version="3.10.2")
    monkeypatch.setattr(calibration_format.shutil, "which", {"prettier": str(global_prettier), "npx": _NPX}.get)

    assert _resolve_prettier_cmd(str(worktree)) == (str(global_prettier),)

    cached = _cached_prettier(home, "pinned-3102", manifest={"_npx": {"packages": ["prettier@3.10.2"]}})
    assert _resolve_prettier_cmd(str(worktree)) == (str(cached),)

    local_bin = _write_local_prettier(worktree, "3.10.2")
    assert _resolve_prettier_cmd(str(worktree)) == (str(local_bin),)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"version": "3.8.4"},
        {"version": "3.10.2", "package_name": "not-prettier"},
        {"raw_manifest": "{not-json"},
        {"version": None},
    ],
    ids=["version-mismatch", "wrong-package-name", "malformed-manifest", "missing-manifest"],
)
def test_workflow_pin_ignores_non_matching_or_unreadable_path_prettier(home, worktree, tmp_path, monkeypatch, kwargs):
    _write_workflow(worktree, "test-hygiene.yml", "run: npm install -g --no-audit --no-fund prettier@3.10.2\n")
    global_prettier = _write_global_prettier(tmp_path / "global", **kwargs)
    monkeypatch.setattr(calibration_format.shutil, "which", {"prettier": str(global_prettier), "npx": _NPX}.get)

    assert _resolve_prettier_cmd(str(worktree)) == ("npx", "--yes", "prettier@3.10.2")


def test_workflow_pin_ignores_broken_symlink_path_prettier(home, worktree, tmp_path, monkeypatch):
    _write_workflow(worktree, "test-hygiene.yml", "run: npm install -g --no-audit --no-fund prettier@3.10.2\n")
    broken = tmp_path / "global" / "bin" / "prettier"
    broken.parent.mkdir(parents=True, exist_ok=True)
    broken.symlink_to(tmp_path / "global" / "missing-prettier.cjs")
    monkeypatch.setattr(calibration_format.shutil, "which", {"prettier": str(broken), "npx": _NPX}.get)

    assert _resolve_prettier_cmd(str(worktree)) == ("npx", "--yes", "prettier@3.10.2")


def test_unpinned_repo_keeps_ignoring_valid_path_prettier(home, worktree, tmp_path, monkeypatch):
    global_prettier = _write_global_prettier(tmp_path / "global", version="3.10.2")
    monkeypatch.setattr(calibration_format.shutil, "which", {"prettier": str(global_prettier), "npx": _NPX}.get)

    assert _resolve_prettier_cmd(str(worktree)) == CI_MATCHING_PRETTIER


_HYGIENE_PIN_WORKFLOW = "run: npm install -g --no-audit --no-fund prettier@3.10.2\n"


def test_installed_prettier_prefers_repo_local_then_npx_cache_then_path(home, worktree, tmp_path, monkeypatch):
    _write_workflow(worktree, "test-hygiene.yml", _HYGIENE_PIN_WORKFLOW)
    global_prettier = _write_global_prettier(tmp_path / "global", version="3.10.2")
    monkeypatch.setattr(calibration_format.shutil, "which", {"prettier": str(global_prettier), "npx": _NPX}.get)

    assert resolve_installed_prettier(str(worktree)) == global_prettier

    cached = _cached_prettier(home, "pinned-3102", manifest={"_npx": {"packages": ["prettier@3.10.2"]}})
    assert resolve_installed_prettier(str(worktree)) == cached

    local_bin = _write_local_prettier(worktree, "3.10.2")
    assert resolve_installed_prettier(str(worktree)) == local_bin


@pytest.mark.parametrize("workflow", [_HYGIENE_PIN_WORKFLOW, None], ids=["pinned", "unpinned"])
def test_installed_prettier_is_none_when_only_npx_is_on_path(home, worktree, monkeypatch, workflow):
    if workflow is not None:
        _write_workflow(worktree, "test-hygiene.yml", workflow)
    monkeypatch.setattr(calibration_format.shutil, "which", {"npx": _NPX}.get)

    assert resolve_installed_prettier(str(worktree)) is None


def test_installed_prettier_is_none_when_every_install_misses_the_pin(home, worktree, tmp_path, monkeypatch):
    _write_workflow(worktree, "test-hygiene.yml", _HYGIENE_PIN_WORKFLOW)
    _write_local_prettier(worktree, "3.8.4")
    _cached_prettier(home, "pinned-384", manifest={"_npx": {"packages": ["prettier@3.8.4"]}})
    global_prettier = _write_global_prettier(tmp_path / "global", version="3.8.4")
    monkeypatch.setattr(calibration_format.shutil, "which", {"prettier": str(global_prettier), "npx": _NPX}.get)

    assert resolve_installed_prettier(str(worktree)) is None


def test_installed_prettier_is_none_for_unpinned_repo_with_only_a_path_binary(home, worktree, tmp_path, monkeypatch):
    global_prettier = _write_global_prettier(tmp_path / "global", version="3.10.2")
    monkeypatch.setattr(calibration_format.shutil, "which", {"prettier": str(global_prettier), "npx": _NPX}.get)

    assert resolve_installed_prettier(str(worktree)) is None


def test_reproduce_command_is_the_installed_binary_matching_the_pin(home, worktree, tmp_path, monkeypatch):
    _write_workflow(worktree, "test-hygiene.yml", _HYGIENE_PIN_WORKFLOW)
    global_prettier = _write_global_prettier(tmp_path / "global install", version="3.10.2")
    monkeypatch.setattr(calibration_format.shutil, "which", {"prettier": str(global_prettier), "npx": _NPX}.get)

    assert prettier_reproduce_command(str(worktree), _REPORT_REL) == (
        shlex.quote(str(global_prettier)) + " --no-config --no-editorconfig --check " + _REPORT_REL
    )
    assert shlex.split(prettier_reproduce_command(str(worktree), _REPORT_REL)) == [
        str(global_prettier),
        *_FULLY_ISOLATED,
        "--check",
        _REPORT_REL,
    ]


@pytest.mark.usefixtures("home")
@pytest.mark.parametrize(
    ("workflow", "pin", "binaries"),
    [
        (_HYGIENE_PIN_WORKFLOW, "3.10.2", {}),
        (_HYGIENE_PIN_WORKFLOW, "3.10.2", {"npx": _NPX}),
        (None, None, {}),
    ],
    ids=["pinned-nothing-resolves", "pinned-only-npx", "unpinned-nothing-resolves"],
)
def test_reproduce_command_falls_back_to_the_npx_command_of_the_detected_pin(
    worktree, monkeypatch, workflow, pin, binaries
):
    if workflow is not None:
        _write_workflow(worktree, "test-hygiene.yml", workflow)
    monkeypatch.setattr(calibration_format.shutil, "which", binaries.get)

    assert prettier_reproduce_command(str(worktree), _REPORT_REL) == (
        shlex.join(prettier_npx_command(pin)) + " --no-config --no-editorconfig --check " + _REPORT_REL
    )


def _fail_every_prettier_check(monkeypatch: pytest.MonkeyPatch) -> None:
    def failing_run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        returncode = 1 if "--check" in argv else 0
        return subprocess.CompletedProcess(argv, returncode, stdout="", stderr="[warn] report.md")

    monkeypatch.setattr(calibration_format.subprocess, "run", failing_run)
    monkeypatch.setattr(calibration_format, "format_plan_artifact", lambda _report_rel, _target_worktree: None)


def test_calibration_format_error_reproduce_hint_names_the_installed_binary(home, worktree, tmp_path, monkeypatch):
    _write_workflow(worktree, "test-hygiene.yml", _HYGIENE_PIN_WORKFLOW)
    global_prettier = _write_global_prettier(tmp_path / "global", version="3.10.2")
    monkeypatch.setattr(calibration_format.shutil, "which", {"prettier": str(global_prettier)}.get)
    _fail_every_prettier_check(monkeypatch)

    with pytest.raises(CalibrationFormatError) as raised:
        format_calibration_report(_REPORT_REL, str(worktree))

    message = str(raised.value)
    assert message.endswith(f"reproduce with: {global_prettier} --no-config --no-editorconfig --check {_REPORT_REL}")
    assert "npx" not in message


def test_calibration_format_error_reproduce_hint_keeps_the_pinned_spec_without_an_install(home, worktree, monkeypatch):
    _write_workflow(worktree, "test-hygiene.yml", _HYGIENE_PIN_WORKFLOW)
    monkeypatch.setattr(calibration_format.shutil, "which", {"npx": _NPX}.get)
    _fail_every_prettier_check(monkeypatch)

    with pytest.raises(CalibrationFormatError) as raised:
        format_calibration_report(_REPORT_REL, str(worktree))

    assert str(raised.value).endswith(
        f"reproduce with: npx --yes prettier@3.10.2 --no-config --no-editorconfig --check {_REPORT_REL}"
    )


@pytest.fixture
def target_below_strict_parent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    parent = tmp_path / "parent"
    target = parent / "target"
    (target / "calibration").mkdir(parents=True)
    (parent / ".prettierrc.json").write_text(json.dumps({"proseWrap": "always", "printWidth": 20}), encoding="utf-8")
    (target / _REPORT_REL).write_text("# Report\n", encoding="utf-8")
    monkeypatch.setattr(calibration_format, "_resolve_prettier_cmd", lambda _target_worktree: ("prettier-stub",))
    monkeypatch.setattr(calibration_format, "format_plan_artifact", lambda _report_rel, _target_worktree: None)
    return target


def test_calibration_report_below_a_strict_parent_ignores_the_parent_config(target_below_strict_parent, monkeypatch):
    calls = _record_subprocess_runs(monkeypatch)

    format_calibration_report(_REPORT_REL, str(target_below_strict_parent))

    assert [argv for argv, _ in calls] == [
        ["prettier-stub", *_FULLY_ISOLATED, "--write", _REPORT_REL],
        ["prettier-stub", *_FULLY_ISOLATED, "--check", _REPORT_REL],
    ]
    assert all(kwargs["cwd"] == str(target_below_strict_parent) for _, kwargs in calls)


def test_calibration_report_is_judged_by_the_target_root_config(target_below_strict_parent, monkeypatch):
    (target_below_strict_parent / ".prettierrc").write_text("proseWrap: preserve\n", encoding="utf-8")
    calls = _record_subprocess_runs(monkeypatch)

    format_calibration_report(_REPORT_REL, str(target_below_strict_parent))

    assert [argv[:-2] for argv, _ in calls] == [["prettier-stub", NO_EDITORCONFIG_FLAG]] * 2
    assert prettier_reproduce_command(str(target_below_strict_parent), _REPORT_REL) == (
        f"prettier-stub {NO_EDITORCONFIG_FLAG} --check {_REPORT_REL}"
    )


def test_reproduce_command_below_a_strict_parent_carries_the_isolation_flags(target_below_strict_parent):
    assert shlex.split(prettier_reproduce_command(str(target_below_strict_parent), _REPORT_REL)) == [
        "prettier-stub",
        *_FULLY_ISOLATED,
        "--check",
        _REPORT_REL,
    ]


def test_really_unformatted_report_below_a_strict_parent_is_still_refused(target_below_strict_parent, monkeypatch):
    _fail_every_prettier_check(monkeypatch)

    with pytest.raises(CalibrationFormatError) as raised:
        format_calibration_report(_REPORT_REL, str(target_below_strict_parent))

    assert str(raised.value).endswith(
        f"reproduce with: prettier-stub --no-config --no-editorconfig --check {_REPORT_REL}"
    )
