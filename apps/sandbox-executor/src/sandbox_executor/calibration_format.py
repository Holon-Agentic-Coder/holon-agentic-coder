from __future__ import annotations

import json
import logging
import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path

from sandbox_executor.plan_artifact_format import format_plan_artifact
from sandbox_executor.prettier_config_guard import config_isolation_flags
from sandbox_executor.redaction import redact_agent_secrets

logger = logging.getLogger(__name__)

# why: target repositories without a Prettier pin keep @latest so they do not silently run a global install
# why: whose version drifts from their unpinned CI.
CI_MATCHING_PRETTIER: tuple[str, ...] = ("npx", "--yes", "prettier@latest")
_UNPINNED_NPX_PRETTIER_PACKAGES: tuple[list[str], ...] = (["prettier"], ["prettier@latest"])
PRETTIER_TIMEOUT_SECONDS = 120
PRETTIER_OUTPUT_LINES = 5
# why: Markdown output is not always a fixpoint after one Prettier write.
PRETTIER_PASSES = 3
_SEMVER_PATTERN = r"\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.+-]*)?"
_EXACT_VERSION = re.compile(rf"=?v?({_SEMVER_PATTERN})")
_WORKFLOW_PRETTIER_PIN = re.compile(rf"(?<![0-9A-Za-z._/-])prettier@({_SEMVER_PATTERN})")


# why: the commit errors live here because the format error subclasses them; ``calibration`` re-exports both.
class CalibrationCommitError(RuntimeError):
    pass


# why: subclassing keeps callers that treat a commit error as "nothing committed, nothing pushed" correct.
class CalibrationFormatError(CalibrationCommitError):
    pass


def _is_executable_file(path: Path) -> bool:
    try:
        return path.is_file() and os.access(path, os.X_OK)
    except OSError:
        return False


def _load_json_dict(path: Path) -> dict[str, object] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _pinned_prettier_from_workflows(target_worktree: str) -> str | None:
    workflows_dir = Path(target_worktree) / ".github" / "workflows"
    if not workflows_dir.is_dir():
        return None
    try:
        workflow_files = sorted(
            path for path in workflows_dir.iterdir() if path.is_file() and path.suffix in {".yml", ".yaml"}
        )
    except OSError:
        return None
    for path in workflow_files:
        try:
            content = path.read_text(encoding="utf-8")
        except OSError:
            continue
        match = _WORKFLOW_PRETTIER_PIN.search(content)
        if match is not None:
            return match.group(1)
    return None


def _pinned_prettier_from_package_json(target_worktree: str) -> str | None:
    manifest = _load_json_dict(Path(target_worktree) / "package.json")
    if manifest is None:
        return None
    for section_name in ("devDependencies", "dependencies"):
        section = manifest.get(section_name)
        if not isinstance(section, dict):
            continue
        spec = section.get("prettier")
        if isinstance(spec, str):
            match = _EXACT_VERSION.fullmatch(spec.strip())
            if match is not None:
                return match.group(1)
    return None


def detect_pinned_prettier_version(target_worktree: str) -> str | None:
    workflow_pin = _pinned_prettier_from_workflows(target_worktree)
    if workflow_pin is not None:
        return workflow_pin
    return _pinned_prettier_from_package_json(target_worktree)


def prettier_npx_command(pinned_version: str | None) -> tuple[str, ...]:
    if pinned_version:
        return ("npx", "--yes", f"prettier@{pinned_version}")
    return CI_MATCHING_PRETTIER


def _installed_prettier_version(node_modules_dir: Path) -> str | None:
    manifest = _load_json_dict(node_modules_dir / "prettier" / "package.json")
    if manifest is None:
        return None
    version = manifest.get("version")
    return version if isinstance(version, str) and version else None


def _unpinned_prettier_spec(package_json: Path) -> bool:
    manifest = _load_json_dict(package_json)
    if manifest is None:
        return False
    npx_meta = manifest.get("_npx")
    if isinstance(npx_meta, dict) and "packages" in npx_meta:
        return npx_meta["packages"] in _UNPINNED_NPX_PRETTIER_PACKAGES
    dependencies = manifest.get("dependencies")
    if not isinstance(dependencies, dict) or set(dependencies) != {"prettier"}:
        return False
    spec = dependencies["prettier"]
    return isinstance(spec, str) and _EXACT_VERSION.fullmatch(spec) is None


def _pinned_prettier_spec(package_json: Path, node_modules_dir: Path, version: str) -> bool:
    manifest = _load_json_dict(package_json)
    if manifest is None:
        return False
    npx_meta = manifest.get("_npx")
    if isinstance(npx_meta, dict) and "packages" in npx_meta:
        return npx_meta["packages"] == [f"prettier@{version}"]
    dependencies = manifest.get("dependencies")
    if not isinstance(dependencies, dict) or set(dependencies) != {"prettier"}:
        return False
    return _installed_prettier_version(node_modules_dir) == version


def _install_time(package_json: Path) -> float | None:
    try:
        return package_json.lstat().st_mtime
    except OSError:
        return None


def _cached_prettier_matches(path: Path, pinned_version: str | None) -> bool:
    package_json = path.parents[2] / "package.json"
    if pinned_version is not None:
        return _pinned_prettier_spec(package_json, path.parents[1], pinned_version)
    return _unpinned_prettier_spec(package_json)


# why: only the entry an unpinned ``npx prettier`` created is the binary lint-docs would run; a pinned or transitive
# why: copy reintroduces the prettier@3.8.4 drift. The package.json is ranked because npm normalises .bin target mtimes.
def _newest_cached_npx_prettier(pinned_version: str | None = None) -> Path | None:
    npx_cache = Path.home() / ".npm" / "_npx"
    if not npx_cache.is_dir():
        return None
    candidates = [
        (installed, path)
        for path in npx_cache.glob("*/node_modules/.bin/prettier")
        if _is_executable_file(path)
        and _cached_prettier_matches(path, pinned_version)
        and (installed := _install_time(path.parents[2] / "package.json")) is not None
    ]
    return max(candidates)[1] if candidates else None


def _local_prettier_matches(target_worktree: str, pinned_version: str | None) -> Path | None:
    local_bin = Path(target_worktree) / "node_modules" / ".bin" / "prettier"
    if not _is_executable_file(local_bin):
        return None
    if pinned_version is None:
        return local_bin
    installed = _installed_prettier_version(Path(target_worktree) / "node_modules")
    return local_bin if installed == pinned_version else None


def _prettier_package_version_for_binary(binary: Path) -> str | None:
    try:
        resolved = binary.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    for parent in resolved.parents:
        package_json = parent / "package.json"
        if not package_json.is_file():
            continue
        manifest = _load_json_dict(package_json)
        if manifest is None or manifest.get("name") != "prettier":
            return None
        version = manifest.get("version")
        return version if isinstance(version, str) and version else None
    return None


def _path_prettier_matches(pinned_version: str | None) -> Path | None:
    if pinned_version is None:
        return None
    found = shutil.which("prettier")
    if found is None:
        return None
    candidate = Path(found)
    if not _is_executable_file(candidate):
        return None
    return candidate if _prettier_package_version_for_binary(candidate) == pinned_version else None


# why: pinned repositories accept a PATH prettier whose owning package.json matches the pin offline; unpinned
# why: repositories keep ignoring PATH prettier because an arbitrary global version can drift from unpinned CI.
def resolve_installed_prettier(target_worktree: str) -> Path | None:
    pinned = detect_pinned_prettier_version(target_worktree)
    return (
        _local_prettier_matches(target_worktree, pinned)
        or _newest_cached_npx_prettier(pinned)
        or _path_prettier_matches(pinned)
    )


def _resolve_prettier_cmd(target_worktree: str) -> tuple[str, ...] | None:
    installed = resolve_installed_prettier(target_worktree)
    if installed is not None:
        return (str(installed),)
    if shutil.which("npx") is not None:
        return prettier_npx_command(detect_pinned_prettier_version(target_worktree))
    return None


resolve_prettier_command = _resolve_prettier_cmd


def prettier_reproduce_command(target_worktree: str, file_rel: str) -> str:
    cmd = _resolve_prettier_cmd(target_worktree) or prettier_npx_command(
        detect_pinned_prettier_version(target_worktree)
    )
    isolated_cmd = [*cmd, *config_isolation_flags(target_worktree, file_rel)]
    return f"{shlex.join(isolated_cmd)} --check {file_rel}"


def _run_prettier(mode: str, report_rel: str, target_worktree: str) -> subprocess.CompletedProcess[str]:
    cmd = _resolve_prettier_cmd(target_worktree) or prettier_npx_command(
        detect_pinned_prettier_version(target_worktree)
    )
    return subprocess.run(
        [*cmd, *config_isolation_flags(target_worktree, report_rel), mode, report_rel],
        cwd=target_worktree,
        capture_output=True,
        text=True,
        timeout=PRETTIER_TIMEOUT_SECONDS,
        check=False,
    )


def _summarise(label: str, proc: subprocess.CompletedProcess[str]) -> str:
    output = (proc.stdout + proc.stderr).strip().splitlines()[:PRETTIER_OUTPUT_LINES]
    return f"{label} exited {proc.returncode}: " + " | ".join(output)


def _converge_report(report_rel: str, target_worktree: str) -> str | None:
    reason = None
    for _ in range(PRETTIER_PASSES):
        write = _run_prettier("--write", report_rel, target_worktree)
        if write.returncode != 0:
            return _summarise("write", write)
        check = _run_prettier("--check", report_rel, target_worktree)
        if check.returncode == 0:
            return None
        reason = _summarise("check", check)
    return reason


def repository_prettier_failure(report_rel: str, target_worktree: str) -> str | None:
    if _resolve_prettier_cmd(target_worktree) is None:
        return "no prettier binary found and npx is not on PATH"
    try:
        return _converge_report(report_rel, target_worktree)
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"Prettier could not run: {e}"


def format_calibration_report(report_rel: str, target_worktree: str) -> None:
    format_plan_artifact(report_rel, target_worktree)
    reason = repository_prettier_failure(report_rel, target_worktree)
    if reason is None:
        logger.info("Calibration report %s passes the repository Prettier check", report_rel)
        return
    detail = redact_agent_secrets(reason)
    repro_cmd = prettier_reproduce_command(target_worktree, report_rel)
    raise CalibrationFormatError(
        f"Calibration report {report_rel} failed the repository Prettier check ({detail}); reproduce with: {repro_cmd}"
    )
