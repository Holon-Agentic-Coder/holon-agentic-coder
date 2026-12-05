from __future__ import annotations

import os
import subprocess
import tempfile
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field

from sandbox_executor.calibration import calibration_commit_env
from sandbox_executor.ledger.fragments import LEDGER_DIR_REL, LEDGER_NAMES, PENDING_DIR_REL, ledger_stem
from sandbox_executor.redaction import redact_agent_secrets

LEDGER_FILE_SUFFIX = ".jsonl"
CALIBRATION_REPORT_SUFFIX = "_calibration.md"
PLANS_DIR_PREFIX = "plans/"
REGULAR_FILE_MODE = "100644"
FOLLOW_UP_SUFFIX = "/follow-up"

GitRunFn = Callable[..., subprocess.CompletedProcess[bytes]]


class CarryOverError(RuntimeError):
    pass


class FollowUpPushError(CarryOverError):
    pass


@dataclass(frozen=True)
class GitRepo:
    path: str
    run: GitRunFn = subprocess.run

    def call(
        self, args: list[str], *, stdin: bytes | None = None, env: Mapping[str, str] | None = None
    ) -> subprocess.CompletedProcess[bytes]:
        return self.run(
            ["git", *args], cwd=self.path, input=stdin, env=None if env is None else dict(env), capture_output=True
        )

    def blob_bytes(self, args: list[str], *, stdin: bytes | None = None, env: Mapping[str, str] | None = None) -> bytes:
        result = self.call(args, stdin=stdin, env=env)
        if result.returncode != 0:
            detail = redact_agent_secrets(result.stderr.decode("utf-8", "replace").strip())
            raise CarryOverError(f"git {' '.join(args[:2])} failed: {detail}")
        return result.stdout

    def output(self, args: list[str], *, stdin: bytes | None = None, env: Mapping[str, str] | None = None) -> str:
        return self.blob_bytes(args, stdin=stdin, env=env).decode("utf-8").strip()

    def resolves(self, ref: str) -> bool:
        return self.call(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"]).returncode == 0

    def lines(self, args: list[str]) -> list[str]:
        return [line for line in self.output(args).splitlines() if line]


@dataclass(frozen=True)
class CarryOver:
    report_path: str
    report_blob: str
    report_missing: bool
    ledger_contents: dict[str, bytes] = field(default_factory=dict)
    rows_appended: dict[str, int] = field(default_factory=dict)

    @property
    def is_empty(self) -> bool:
        return not self.report_missing and not self.ledger_contents


def ledger_family_of(path: str) -> str | None:
    for name in LEDGER_NAMES:
        stem = ledger_stem(name)
        if path == f"{LEDGER_DIR_REL}/{name}":
            return stem
        fragment_dir = f"{PENDING_DIR_REL}/{stem}/"
        if path.startswith(fragment_dir) and path.endswith(LEDGER_FILE_SUFFIX) and "/" not in path[len(fragment_dir) :]:
            return stem
    return None


def ledger_rows(text: str) -> list[str]:
    return [line for line in text.split("\n") if line.strip()]


def missing_rows(known_rows: set[str], calibrated_text: str) -> list[str]:
    missing: list[str] = []
    for row in ledger_rows(calibrated_text):
        if row not in known_rows and row not in missing:
            missing.append(row)
    return missing


def appended_content(parent_bytes: bytes, rows: Iterable[str]) -> bytes:
    separator = b"\n" if parent_bytes and not parent_bytes.endswith(b"\n") else b""
    content = parent_bytes + separator + b"".join(row.encode("utf-8") + b"\n" for row in rows)
    if not content.startswith(parent_bytes):
        raise CarryOverError("appended ledger content does not start with the base content")
    return content


def is_carry_over_path(path: str) -> bool:
    is_report = path.startswith(PLANS_DIR_PREFIX) and path.endswith(CALIBRATION_REPORT_SUFFIX)
    return is_report or path.startswith(f"{LEDGER_DIR_REL}/")


def blob_at(git: GitRepo, ref: str, path: str) -> bytes:
    result = git.call(["show", f"{ref}:{path}"])
    return result.stdout if result.returncode == 0 else b""


def blob_id_at(git: GitRepo, ref: str, path: str) -> str | None:
    result = git.call(["rev-parse", "--verify", "--quiet", f"{ref}:{path}"])
    return result.stdout.decode("utf-8").strip() if result.returncode == 0 else None


def ledger_paths_on(git: GitRepo, ref: str) -> list[str]:
    paths = git.lines(["ls-tree", "-r", "--name-only", ref, "--", LEDGER_DIR_REL])
    return [path for path in paths if ledger_family_of(path)]


def ledger_paths_to_carry(git: GitRepo, parent_ref: str, calibrated_ref: str) -> list[str]:
    changed = git.lines(["diff", "--name-only", "--diff-filter=AM", parent_ref, calibrated_ref, "--", LEDGER_DIR_REL])
    return sorted(path for path in changed if ledger_family_of(path))


def family_rows_on(git: GitRepo, ref: str, families: set[str]) -> dict[str, set[str]]:
    rows: dict[str, set[str]] = {family: set() for family in families}
    for path in ledger_paths_on(git, ref):
        family = ledger_family_of(path)
        if family in rows:
            rows[family].update(ledger_rows(blob_at(git, ref, path).decode("utf-8")))
    return rows


def calibration_report_between(git: GitRepo, execution_ref: str, calibrated_ref: str, fallback: str) -> str:
    changed = git.lines(["diff", "--name-only", execution_ref, calibrated_ref, "--", "plans"])
    reports = [path for path in changed if path.endswith(CALIBRATION_REPORT_SUFFIX)]
    return reports[0] if len(reports) == 1 else fallback


def plan_carry_over(git: GitRepo, parent_ref: str, calibrated_ref: str, report_path: str) -> CarryOver:
    report_blob = blob_id_at(git, calibrated_ref, report_path)
    if report_blob is None:
        raise CarryOverError(f"calibration report {report_path} is missing on {calibrated_ref}")
    paths = ledger_paths_to_carry(git, parent_ref, calibrated_ref)
    # why: promotion moves pending rows into the canonical file, so a row is known when any file of its ledger has it
    known = family_rows_on(git, parent_ref, {str(ledger_family_of(path)) for path in paths})
    contents: dict[str, bytes] = {}
    counts: dict[str, int] = {}
    for path in paths:
        family_rows = known[str(ledger_family_of(path))]
        rows = missing_rows(family_rows, blob_at(git, calibrated_ref, path).decode("utf-8"))
        if rows:
            contents[path] = appended_content(blob_at(git, parent_ref, path), rows)
            counts[path] = len(rows)
            family_rows.update(rows)
    # why: Stage 5 restamps every report it regenerates, so a parent already holding one gets no timestamp-only commit
    report_missing = blob_id_at(git, parent_ref, report_path) is None
    return CarryOver(report_path, report_blob, report_missing, contents, counts)


def _carry_over_tree(git: GitRepo, carry_over: CarryOver, parent_sha: str, env: Mapping[str, str]) -> str:
    git.output(["read-tree", parent_sha], env=env)
    blobs = {
        path: git.output(["hash-object", "-w", "--stdin"], stdin=content, env=env)
        for path, content in carry_over.ledger_contents.items()
    }
    if carry_over.report_missing:
        blobs[carry_over.report_path] = carry_over.report_blob
    for path, blob in blobs.items():
        git.output(["update-index", "--add", "--cacheinfo", f"{REGULAR_FILE_MODE},{blob},{path}"], env=env)
    return git.output(["write-tree"], env=env)


def commit_carry_over(git: GitRepo, carry_over: CarryOver, parent_sha: str, message: str, branch: str) -> str:
    commit = parent_sha
    if not carry_over.is_empty:
        with tempfile.TemporaryDirectory(prefix="holon-follow-up-index-") as index_dir:
            env = {**calibration_commit_env(), "GIT_INDEX_FILE": os.path.join(index_dir, "index")}
            tree = _carry_over_tree(git, carry_over, parent_sha, env)
            commit = git.output(["commit-tree", tree, "-p", parent_sha, "-m", message], env=env)
    git.output(["update-ref", f"refs/heads/{branch}", commit])
    return commit


def _commit_is_own_carry_over(git: GitRepo, commit: str, calibration_email: str) -> bool:
    committer = git.output(["log", "-1", "--format=%ce", commit])
    paths = git.lines(["diff-tree", "--no-commit-id", "--name-only", "-r", commit])
    return committer == calibration_email and all(is_carry_over_path(path) for path in paths)


def follow_up_reusable(git: GitRepo, base_ref: str, follow_up_ref: str) -> bool:
    if git.lines(["rev-list", "--min-parents=2", f"{base_ref}..{follow_up_ref}"]):
        return False
    calibration_email = calibration_commit_env()["GIT_COMMITTER_EMAIL"]
    commits = git.lines(["rev-list", f"{base_ref}..{follow_up_ref}"])
    return all(_commit_is_own_carry_over(git, commit, calibration_email) for commit in commits)


def push_follow_up(git: GitRepo, follow_up: str, protected: tuple[str, ...]) -> None:
    if not follow_up.endswith(FOLLOW_UP_SUFFIX) or follow_up in protected:
        raise FollowUpPushError(f"refusing to push {follow_up}: it is not a follow-up branch")
    pushed = git.call(["push", "origin", f"refs/heads/{follow_up}:refs/heads/{follow_up}"])
    if pushed.returncode != 0:
        detail = redact_agent_secrets(pushed.stderr.decode("utf-8", "replace").strip())
        raise FollowUpPushError(f"git push of {follow_up} failed: {detail}")
