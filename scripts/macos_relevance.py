#!/usr/bin/env python3
# why: standard library only and Python 3.9 syntax, so the gate runs on the runner's own python3.
# why: the merge queue runs the macOS legs on the exact tree that lands on main; earlier runs only wait for runners.
from __future__ import annotations

import argparse
import contextlib
import os
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from scripts.ci_bookkeeping_api import load_event
from scripts.ci_bookkeeping_chain import Decision
from scripts.ci_bookkeeping_gate import write_output
from scripts.ci_timing_gate import write_step_summary
from scripts.macos_relevance_git import GitRunner, commit_parents, default_runner, first_parent_commits
from scripts.macos_relevance_judgement import (
    FORCE_LABEL,
    RULE_CHANGED_FILES_UNREADABLE,
    RULE_FORCE_LABEL,
    RULE_FULL_RUN_EVENT,
    RULE_INTERNAL_ERROR,
    RULE_MERGE_QUEUE_ONLY,
    RUN_RULES,
    SKIP_RULES,
    SKIP_SENTENCES,
    Judgement,
    judge_commit,
    verdict_line,
    verdicts_decision,
)
from scripts.markdown_table import markdown_row

__all__ = [
    "FORCE_LABEL",
    "RUN_RULES",
    "SKIP_RULES",
    "SKIP_SENTENCES",
    "Judgement",
    "RelevanceFacts",
    "decide",
    "facts_from",
    "judge_commit",
    "main",
    "replay_commit",
    "replay_range",
    "verdict_line",
    "verdicts_decision",
]

# why: the replay judges squash-merged pull requests, whose subjects end in (#N).
PULL_REQUEST_NUMBER = re.compile(r"\(#(\d+)\)\s*$")


@dataclass(frozen=True)
class RelevanceFacts:
    event_name: str
    labels: tuple[str, ...]


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _child(mapping: Mapping[str, object], key: str) -> Mapping[str, object]:
    value = mapping.get(key)
    return value if isinstance(value, dict) else {}


def facts_from(environ: Mapping[str, str], payload: Mapping[str, object]) -> RelevanceFacts:
    labels = _child(payload, "pull_request").get("labels")
    entries = labels if isinstance(labels, list) else []
    return RelevanceFacts(
        event_name=_text(environ.get("GITHUB_EVENT_NAME")),
        # why: GitHub compares label names without case.
        labels=tuple(_text(entry.get("name")).lower() for entry in entries if isinstance(entry, dict)),
    )


def decide(facts: RelevanceFacts) -> Judgement:
    event = facts.event_name
    checks = (
        (event not in ("pull_request", "push"), RULE_FULL_RUN_EVENT, event),
        (event == "pull_request" and FORCE_LABEL in facts.labels, RULE_FORCE_LABEL, FORCE_LABEL),
    )
    forced = next((Decision(False, rule, detail) for matched, rule, detail in checks if matched), None)
    return Judgement(forced or Decision(True, RULE_MERGE_QUEUE_ONLY, event))


def replay_commit(runner: GitRunner, rev: str) -> Judgement:
    sha, parents = commit_parents(runner, rev)
    if not parents:
        return Judgement(Decision(False, RULE_CHANGED_FILES_UNREADABLE, "a root commit has no parent"))
    return judge_commit(runner, parents[0], sha)


def replay_range(runner: GitRunner, rev_range: str) -> list[str]:
    rows = ["| pull request | macOS leg | rule | first sensitive file (side: reason) |", "| --- | --- | --- | --- |"]
    for sha, subject in first_parent_commits(runner, rev_range):
        number = PULL_REQUEST_NUMBER.search(subject)
        if number:
            decision = replay_commit(runner, sha).decision
            verdict, detail = ("skip", "-") if decision.skip else ("run", decision.detail)
            # why: a changed path is untrusted, so a non-printable character must never inject a log command.
            shown = "".join(char if char.isprintable() else "?" for char in detail)
            rows.append(markdown_row((f"#{number.group(1)}", verdict, decision.rule, shown)))
    return rows


def run_replay(args: argparse.Namespace, runner: GitRunner) -> None:
    if args.replay_commit:
        print("\n".join(replay_commit(runner, args.replay_commit).lines()))
    else:
        print("\n".join(replay_range(runner, args.replay_range)))


def main(
    argv: Sequence[str] | None = None, environ: Mapping[str, str] | None = None, runner: GitRunner = default_runner
) -> int:
    env = os.environ if environ is None else environ
    try:
        parser = argparse.ArgumentParser(description="Decide whether the macOS legs may skip their expensive steps.")
        parser.add_argument("--replay-commit", default="", help="replay: judge this commit against its first parent")
        parser.add_argument("--replay-range", default="", help="replay: one row per squash-merged pull request")
        args = parser.parse_args(argv)
        if args.replay_commit or args.replay_range:
            run_replay(args, runner)
            return 0
        facts = facts_from(env, load_event(env.get("GITHUB_EVENT_PATH", "")))
        judgement = decide(facts)
        print("\n".join(judgement.lines()))
        write_step_summary(judgement.lines())
        write_output(env, judgement.decision.skip)
    except (Exception, SystemExit) as error:
        # why: the gate must never fail its job; whatever goes wrong ends in skip=false.
        print(Judgement(Decision(False, RULE_INTERNAL_ERROR, type(error).__name__)).lines()[0])
        with contextlib.suppress(OSError):
            write_output(env, False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
