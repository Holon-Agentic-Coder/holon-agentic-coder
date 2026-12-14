#!/usr/bin/env python3
import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from typing import Any

from sandbox_executor.agent_runner import get_workspace_dir
from sandbox_executor.entrypoint.execution_workspace import start_branch_from_host_fetch
from sandbox_executor.git import GitRepository
from sandbox_executor.ledger import atomic_ledger_append
from sandbox_executor.ledger.fragments import ledger_commit_paths
from sandbox_executor.ledger.order import utc_now_z
from sandbox_executor.ledger.route import route_lines
from sandbox_executor.redaction import redact_agent_secrets, redact_command
from sandbox_executor.ref_names import SlugTooLongError, resolve_root_intent_branch, validate_supplied_slug

_INTENT_JSON_PATH = "/tmp/intent.json"
_LEDGER_DIR_RELPATH = "holon-knowledge/ledger"


def run_cmd(
    args: list[str],
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    print(f"Running: {redact_command(args)}")
    result = subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True)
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


def require_integer_work_item(intent_data: dict[str, Any]) -> int | None:
    raw = intent_data.get("work_item")
    if raw is None:
        return None
    # why: the import-cycle ratchet bars entrypoints from importing flow.github.issues, so this guard is local
    if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
        print(f"Error: work_item {raw!r} is invalid: it must be a positive GitHub issue number.", file=sys.stderr)
        sys.exit(1)
    return raw


def _ledger_intent_row(intent_data: dict[str, Any]) -> dict[str, Any]:
    row = dict(intent_data)
    row.pop("work_item_context", None)
    return row


def main() -> None:  # noqa: PLR0915
    intent_json_path = _INTENT_JSON_PATH
    if not os.path.exists(intent_json_path):
        print(f"Error: {intent_json_path} does not exist.")
        sys.exit(1)

    with open(intent_json_path) as f:
        intent_data = json.load(f)

    require_integer_work_item(intent_data)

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
    branch = intent_data.get("branch")

    if not branch:
        if not slug:
            print("Error: Either 'branch' or 'slug' must be provided in intent JSON.")
            sys.exit(1)
        try:
            validate_supplied_slug(str(slug).strip())
        except SlugTooLongError as exc:
            print(f"Error: {exc}")
            sys.exit(1)
        import re

        slug_clean = slug.replace(" ", "-")
        slug_clean = re.sub(r"-+", "-", slug_clean)

        import time

        branch = resolve_root_intent_branch(intent_data, slug_clean, int(time.time()), "", "")
        intent_data["branch"] = branch

    intent_branch = f"{branch}/_"

    target_branch = intent_data.get("target_branch", "main")

    repo_dir = get_workspace_dir()
    try:
        start_branch_from_host_fetch(GitRepository(repo_dir, runner=run_cmd), repo_dir, target_branch, intent_branch)
    except RuntimeError as exc:
        print(f"Error: {redact_agent_secrets(str(exc))}")
        sys.exit(1)

    from sandbox_executor.flow.stage_conflicts import check_and_resolve_stage_conflicts

    check_and_resolve_stage_conflicts(repo_dir=repo_dir, target_branch=target_branch, stage_name="intent")

    timestamp = utc_now_z()
    intent_data["status"] = "proposed"
    intent_data["created_at"] = timestamp

    ledger_dir = os.path.join(repo_dir, _LEDGER_DIR_RELPATH)
    os.makedirs(ledger_dir, exist_ok=True)
    intents_file_path = os.path.join(ledger_dir, "intents.jsonl")

    _drop_interrupted_run_rows(repo_dir, intents_file_path, branch)
    with atomic_ledger_append(intents_file_path) as lf:
        lf.write(json.dumps(_ledger_intent_row(intent_data)) + "\n")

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
        f"{questions_summary}\n"
        f"Generated by Holon Intent Agent at {datetime.now(UTC).strftime('%Y-%m-%dT%H:%M:%SZ')}\n"
    )

    run_cmd(["git", "add", *ledger_commit_paths(repo_dir, "intents.jsonl")], cwd=repo_dir)
    # why: the container only commits; the host pushes the branch after this container returns
    run_cmd([*INTENT_GIT_IDENTITY, "commit", "-m", commit_msg], cwd=repo_dir)

    print(f"Intent branch '{intent_branch}' created and intent logged.")


if __name__ == "__main__":
    main()
