#!/usr/bin/env python3
import hashlib
import json
import os
import subprocess
import sys
import time
from datetime import UTC, datetime
from typing import Any

from sandbox_executor.agent_runner import get_workspace_dir
from sandbox_executor.entrypoint.execution_workspace import start_branch_from_host_fetch
from sandbox_executor.git import GitRepository
from sandbox_executor.git_object_retry import run_completed_with_object_retry
from sandbox_executor.git_retry_state import subprocess_probe
from sandbox_executor.intent_row_names import intent_row_names
from sandbox_executor.knowledge.records import validated_work_item
from sandbox_executor.ledger import atomic_ledger_append
from sandbox_executor.ledger.fragments import ledger_commit_paths
from sandbox_executor.ledger.order import utc_now_z
from sandbox_executor.ledger.route import route_lines
from sandbox_executor.redaction import redact_agent_secrets, redact_command
from sandbox_executor.ref_names import (
    SlugTooLongError,
    recorded_intent_id,
    resolve_root_intent_branch,
    validate_supplied_slug,
)

_INTENT_JSON_PATH = "/tmp/intent.json"
_LEDGER_DIR_RELPATH = "holon-knowledge/ledger"
_LEDGER_ONLY_DROP_KEYS = ("work_item_context",)


def run_cmd(
    args: list[str],
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    print(f"Running: {redact_command(args)}")
    result = run_completed_with_object_retry(
        args, lambda: subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True), subprocess_probe(cwd, env)
    )
    if result.returncode != 0 and check:
        print(f"Command failed with code {result.returncode}")
        print(f"Stdout:\n{redact_agent_secrets(result.stdout)}")
        print(f"Stderr:\n{redact_agent_secrets(result.stderr)}")
        sys.exit(result.returncode)
    return result


# why: a mounted host worktree's repository config is shared with the host and mounted read-only, so the identity
# why: goes on the command line because a git config write there fails
INTENT_GIT_IDENTITY = (
    "git",
    "-c",
    "user.email=intent-agent@holon-agentic-coder.com",
    "-c",
    "user.name=Holon Intent Agent",
)


def _reject_invalid_work_item(intent_data: dict[str, Any]) -> None:
    if intent_data.get("work_item") is not None:
        try:
            intent_data["work_item"] = validated_work_item(intent_data["work_item"])
        except ValueError as exc:
            print(f"Error: {exc}")
            sys.exit(1)


# why: the fetched issue title and body are agent context only, so the ledger row persists the integer work_item alone
def _ledger_row(intent_data: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in intent_data.items() if key not in _LEDGER_ONLY_DROP_KEYS}


def _sub_intent_message(intent_data: dict[str, Any]) -> str:
    sub_intent = intent_data.get("sub_intent")
    if not isinstance(sub_intent, dict) or not sub_intent.get("slug"):
        return ""
    return f"\nSub-intent: {sub_intent['slug']}\n\nAcceptance:\n{sub_intent.get('acceptance') or ''}\n"


def _records_branch(line: str, branch: str) -> bool:
    try:
        row = json.loads(line)
    except ValueError:
        return False
    return isinstance(row, dict) and row.get("branch") == branch


# why: a run interrupted between its ledger append and its commit leaves the row uncommitted in the mounted worktree
# why: and 'checkout -B' keeps it, so a re-run would record the branch twice
def _drop_interrupted_run_rows(repo_dir: str, intents_file_path: str, branch: str) -> None:
    fragment = next(iter(route_lines(intents_file_path, json.dumps({"branch": branch}))))
    shown = run_cmd(["git", "show", f"HEAD:{os.path.relpath(fragment, repo_dir)}"], cwd=repo_dir, check=False)
    committed = (shown.stdout or "") if shown.returncode == 0 else ""
    try:
        with open(fragment, encoding="utf-8", newline="") as f:
            current = f.read()
    except FileNotFoundError:
        return
    if not current.startswith(committed):
        print(f"Left {fragment} untouched: its content does not start with the committed content")
        return
    uncommitted = current[len(committed) :].splitlines(keepends=True)
    kept = [line for line in uncommitted if not _records_branch(line, branch)]
    dropped = len(uncommitted) - len(kept)
    print(f"Dropped {dropped} uncommitted intent row(s) for {branch} left by an interrupted run")
    if dropped > 0:
        with open(fragment, "w", encoding="utf-8", newline="") as f:
            f.write(committed + "".join(kept))


# why: the digits come from the slug, not a random source, because a re-run of one flow must mint the same branch
def _flow_sequence(epoch: int, slug: str) -> int:
    slug_hash = int(hashlib.sha256(slug.encode("utf-8")).hexdigest(), 16)
    digits = str(slug_hash % 10**6).zfill(6)
    return int(f"{epoch}{digits}")


def main() -> None:  # noqa: PLR0915
    intent_json_path = _INTENT_JSON_PATH
    if not os.path.exists(intent_json_path):
        print(f"Error: {intent_json_path} does not exist.")
        sys.exit(1)

    with open(intent_json_path) as f:
        intent_data = json.load(f)

    from sandbox_executor.flow.intent_questions import validate_intent_questions

    valid_questions, unresolved = validate_intent_questions(intent_data, worktree=get_workspace_dir())
    if not valid_questions:
        unresolved_list_str = "; ".join(unresolved)
        print(
            f"Error: Unresolved questions or intent rule violations detected in intent payload. "
            "All clarifying questions and intent rules must be resolved prior to Stage 1 completion. "
            f"Unresolved: {unresolved_list_str}",
            file=sys.stderr,
        )
        sys.exit(1)

    description = intent_data.get("description", "No description provided")
    goal = intent_data.get("goal", "No goal provided")
    slug = intent_data.get("slug", "")
    branch = recorded_intent_id(intent_data)

    if not branch:
        if not slug:
            print("Error: 'intent_id' (or its deprecated alias 'branch') or 'slug' must be provided in intent JSON.")
            sys.exit(1)
        try:
            validate_supplied_slug(str(slug).strip())
        except SlugTooLongError as exc:
            print(f"Error: {exc}")
            sys.exit(1)
        import re

        slug_clean = slug.replace(" ", "-")
        slug_clean = re.sub(r"-+", "-", slug_clean)

        flow_sequence = _flow_sequence(int(time.time()), slug_clean)
        branch = resolve_root_intent_branch(intent_data, slug_clean, flow_sequence, "", "")

    intent_data.update(intent_row_names(branch))
    intent_branch = intent_data["intent_branch"]

    target_branch = intent_data.get("target_branch", "main")

    repo_dir = get_workspace_dir()
    try:
        start_branch_from_host_fetch(GitRepository(repo_dir, runner=run_cmd), repo_dir, target_branch, intent_branch)
    except RuntimeError as exc:
        print(f"Error: {redact_agent_secrets(str(exc))}")
        sys.exit(1)

    from sandbox_executor.flow.stage_conflicts import check_and_resolve_stage_conflicts

    check_and_resolve_stage_conflicts(repo_dir=repo_dir, target_branch=target_branch, stage_name="intent")

    _reject_invalid_work_item(intent_data)

    timestamp = utc_now_z()
    intent_data["status"] = "proposed"
    intent_data["created_at"] = timestamp

    ledger_dir = os.path.join(repo_dir, _LEDGER_DIR_RELPATH)
    os.makedirs(ledger_dir, exist_ok=True)
    intents_file_path = os.path.join(ledger_dir, "intents.jsonl")

    _drop_interrupted_run_rows(repo_dir, intents_file_path, branch)
    with atomic_ledger_append(intents_file_path) as lf:
        lf.write(json.dumps(_ledger_row(intent_data)) + "\n")

    questions_summary = ""
    if intent_data.get("questions") or intent_data.get("answers") or intent_data.get("open_questions"):
        resolved_content = (
            intent_data.get("answers") or intent_data.get("questions") or intent_data.get("open_questions")
        )
        questions_summary = f"\n\nResolved Questions:\n{json.dumps(resolved_content, indent=2)}\n"

    commit_msg = (
        f"intent: created {intent_branch}\n\n"
        f"Description:\n{description}\n\n"
        f"Goal:\n{goal}\n"
        f"{_sub_intent_message(intent_data)}"
        f"{questions_summary}\n"
        f"Generated by Holon Intent Agent at {datetime.now(UTC).strftime('%Y-%m-%dT%H:%M:%SZ')}\n"
    )

    run_cmd(["git", "add", *ledger_commit_paths(repo_dir, "intents.jsonl")], cwd=repo_dir)
    # why: the container only commits; the host pushes the branch after this container returns
    run_cmd([*INTENT_GIT_IDENTITY, "commit", "-m", commit_msg], cwd=repo_dir)

    print(f"Intent branch '{intent_branch}' created and intent logged.")


if __name__ == "__main__":
    main()
