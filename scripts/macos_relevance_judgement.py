# why: standard library only and Python 3.9 syntax, so the gate runs on the runner's own python3.
from __future__ import annotations

import subprocess
from collections.abc import Sequence
from dataclasses import dataclass

from scripts.ci_bookkeeping_chain import Decision
from scripts.macos_relevance_git import GitRunner, blob_text, parse_name_status
from scripts.macos_relevance_rules import BY_PATH, CONTENT_CAP, Verdict, judge_change

# why: scripts.ci_bookkeeping_gate.RESULT_AFFECTING_LABELS carries the same literal; a test keeps the two equal.
FORCE_LABEL = "ci-macos"

RULE_FULL_RUN_EVENT = "full-run-event"
RULE_FORCE_LABEL = "force-label"
RULE_CHANGED_FILES_UNREADABLE = "changed-files-unreadable"
RULE_NO_CHANGED_FILES = "no-changed-files"
RULE_SENSITIVE_PATH = "sensitive-path"
RULE_SENSITIVE_CONTENT = "sensitive-content"
RULE_INTERNAL_ERROR = "internal-error"
RULE_MERGE_QUEUE_ONLY = "merge-queue-only"
RULE_ALL_NEUTRAL = "all-neutral"
RUN_RULES = (
    RULE_FULL_RUN_EVENT,
    RULE_FORCE_LABEL,
    RULE_CHANGED_FILES_UNREADABLE,
    RULE_NO_CHANGED_FILES,
    RULE_SENSITIVE_PATH,
    RULE_SENSITIVE_CONTENT,
    RULE_INTERNAL_ERROR,
)
SKIP_RULES = (RULE_MERGE_QUEUE_ONLY, RULE_ALL_NEUTRAL)
SKIP_SENTENCES: dict[str, str] = {
    RULE_MERGE_QUEUE_ONLY: (
        "The macOS legs are skipped: on pull requests and pushes to main they are left to the merge queue; "
        f"add the '{FORCE_LABEL}' label or start the workflow manually to force them."
    ),
    RULE_ALL_NEUTRAL: "The macOS legs are skipped: no changed file is platform-sensitive.",
}
GIT_ERRORS = (subprocess.SubprocessError, OSError, ValueError)


@dataclass(frozen=True)
class Judgement:
    decision: Decision
    verdicts: tuple[Verdict, ...] = ()

    def lines(self) -> list[str]:
        decision = self.decision
        head = f"macos-relevance-gate: {'skip' if decision.skip else 'run'} ({decision.rule}): {decision.detail}"
        # why: a changed path is untrusted, so a non-printable character must never inject a log command.
        shown = "".join(char if char.isprintable() else "?" for char in head.rstrip())
        judged = [verdict_line(verdict) for verdict in self.verdicts]
        return [shown, *judged, *([SKIP_SENTENCES[decision.rule]] if decision.skip else [])]


def verdict_line(verdict: Verdict) -> str:
    change = verdict.change
    moved = f" <- {change.old_path}" if change.old_path and change.old_path != change.path else ""
    why = f"  {verdict.side}:{verdict.reason}" if verdict.sensitive else ""
    kind = "sensitive" if verdict.sensitive else "neutral"
    line = f"  {kind:<9} {change.status} {change.path}{moved}{why}"
    # why: a changed path is untrusted, so a non-printable character must never inject a log command.
    return "".join(char if char.isprintable() else "?" for char in line)


def verdicts_decision(verdicts: Sequence[Verdict]) -> Decision:
    # why: only positive evidence skips, so every early return runs the leg and only the last statement returns skip.
    if not verdicts:
        return Decision(False, RULE_NO_CHANGED_FILES, "")
    sensitive = next((verdict for verdict in verdicts if verdict.sensitive), None)
    if sensitive is not None:
        rule = RULE_SENSITIVE_PATH if sensitive.basis == BY_PATH else RULE_SENSITIVE_CONTENT
        return Decision(False, rule, f"{sensitive.change.path} ({sensitive.side}: {sensitive.reason})")
    return Decision(True, RULE_ALL_NEUTRAL, f"{len(verdicts)} changed files")


def judge_commit(runner: GitRunner, base: str, head: str) -> Judgement:
    try:
        changes = parse_name_status(runner(["diff", "--name-status", "-z", "-M", "--no-ext-diff", base, head, "--"]))
    except GIT_ERRORS as error:
        return Judgement(Decision(False, RULE_CHANGED_FILES_UNREADABLE, type(error).__name__))
    revs = {"new": head, "old": base}
    verdicts = tuple(
        judge_change(change, lambda side, path: blob_text(runner, revs[side], path, CONTENT_CAP)) for change in changes
    )
    return Judgement(verdicts_decision(verdicts), verdicts)
