import json
import os
import sys

from sandbox_executor.config_env_report import env_example_text
from sandbox_executor.scaffold_prompts import EXECUTOR_TEMPLATE, PLANNER_TEMPLATE, REVIEW_LOOP_TEMPLATE
from sandbox_executor.scaffold_world import (
    CONSTRAINTS_MD,
    ENTROPY_CONFIG,
    EV_CONFIG,
    METRICS_README,
    RULESET_GENERIC,
    RULESET_PYTHON,
    SYSTEM_ENTROPY_CONFIG,
)

# why: the project layer of the layered configuration may hold secrets, so it is never committed; .env.example is.
ENV_GITIGNORE = ".env"

PYTHON_GITIGNORE = [
    ".venv/",
    ".holon-cache/",
    ENV_GITIGNORE,
    "__pycache__/",
    "*.pyc",
    ".pytest_cache/",
    ".ruff_cache/",
]

GENERIC_GITIGNORE = [
    ".holon-cache/",
    ENV_GITIGNORE,
]


def _format_rel(path: str) -> str:
    try:
        return os.path.relpath(path, os.getcwd())
    except ValueError:
        return path


def _write_file(path: str, content: str, force: bool = False) -> tuple[bool, str]:
    rel_path = _format_rel(path)
    if os.path.exists(path):
        if not force:
            return False, f"Skipped existing {rel_path} (use --force to overwrite)"
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        return True, f"Overwrote {rel_path}"

    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    return True, f"Created {rel_path}"


# why: ledgers are append-only, so an existing ledger file is never overwritten or truncated.
def _ensure_ledger_file(path: str) -> tuple[bool, str]:
    rel_path = _format_rel(path)
    if os.path.exists(path):
        return False, f"Preserved existing ledger {rel_path}"

    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8"):
        pass
    return True, f"Created ledger {rel_path}"


def _gitignore_needs_newline(gitignore_path: str) -> bool:
    if not os.path.exists(gitignore_path):
        return False
    with open(gitignore_path, "rb") as f:
        f.seek(0, os.SEEK_END)
        if f.tell() <= 0:
            return False
        f.seek(-1, os.SEEK_END)
        return f.read(1) != b"\n"


def _append_gitignore_patterns(gitignore_path: str, existing_lines: list[str], missing_patterns: list[str]) -> None:
    needs_newline = _gitignore_needs_newline(gitignore_path)
    with open(gitignore_path, "a", encoding="utf-8") as f:
        if needs_newline:
            f.write("\n")
        if not any("# Holon" in line for line in existing_lines):
            f.write("\n# Holon\n" if existing_lines else "# Holon\n")
        for p in missing_patterns:
            f.write(f"{p}\n")


def _update_gitignore(target_dir: str, template: str) -> tuple[bool, str]:
    gitignore_path = os.path.join(target_dir, ".gitignore")
    rel_path = _format_rel(gitignore_path)
    patterns = PYTHON_GITIGNORE if template == "python" else GENERIC_GITIGNORE
    existing_lines = []
    if os.path.exists(gitignore_path):
        with open(gitignore_path, encoding="utf-8") as f:
            existing_lines = [line.strip() for line in f.readlines()]
    missing_patterns = [p for p in patterns if p.strip() not in existing_lines]
    if not missing_patterns:
        return False, f".gitignore already up to date ({rel_path})"
    _append_gitignore_patterns(gitignore_path, existing_lines, missing_patterns)
    action = "Updated" if os.path.exists(gitignore_path) and existing_lines else "Created"
    return True, f"{action} {rel_path} (added: {', '.join(missing_patterns)})"


def init_project(target_dir: str = ".", template: str = "python", force: bool = False) -> int:
    try:
        target_dir = os.path.abspath(target_dir)
        os.makedirs(target_dir, exist_ok=True)

        ruleset_content = RULESET_PYTHON if template == "python" else RULESET_GENERIC

        print(f"Initialising Holon project in {_format_rel(target_dir)} (template: {template})...")

        config_dir = os.path.join(target_dir, "holon-config")
        files_to_scaffold = [
            (os.path.join(config_dir, "world", "ruleset.md"), ruleset_content),
            (os.path.join(config_dir, "world", "constraints.md"), CONSTRAINTS_MD),
            (os.path.join(config_dir, "metrics", "README.md"), METRICS_README),
            (
                os.path.join(config_dir, "metrics", "entropy_config.json"),
                json.dumps(ENTROPY_CONFIG, indent=2) + "\n",
            ),
            (
                os.path.join(config_dir, "metrics", "ev_config.json"),
                json.dumps(EV_CONFIG, indent=2) + "\n",
            ),
            (
                os.path.join(config_dir, "metrics", "system_entropy_config.json"),
                json.dumps(SYSTEM_ENTROPY_CONFIG, indent=2) + "\n",
            ),
            (os.path.join(config_dir, "prompts", "planner.template.md"), PLANNER_TEMPLATE),
            (os.path.join(config_dir, "prompts", "executor.template.md"), EXECUTOR_TEMPLATE),
            (os.path.join(config_dir, "prompts", "review_loop.template.md"), REVIEW_LOOP_TEMPLATE),
            # why: init never creates .env itself, only the commented example, so no tooling ever writes a secret file.
            (os.path.join(target_dir, ".env.example"), env_example_text()),
        ]

        for path, content in files_to_scaffold:
            _, msg = _write_file(path, content, force=force)
            print(f"  - {msg}")

        knowledge_dir = os.path.join(target_dir, "holon-knowledge")
        ledger_files = [
            os.path.join(knowledge_dir, "ledger", "intents.jsonl"),
            os.path.join(knowledge_dir, "ledger", "plans.jsonl"),
            os.path.join(knowledge_dir, "ledger", "executions.jsonl"),
        ]

        for ledger_path in ledger_files:
            _, msg = _ensure_ledger_file(ledger_path)
            print(f"  - {msg}")

        ledger_gitkeep = os.path.join(knowledge_dir, "ledger", ".gitkeep")
        if not os.path.exists(ledger_gitkeep):
            with open(ledger_gitkeep, "w", encoding="utf-8"):
                pass
            print(f"  - Created {_format_rel(ledger_gitkeep)}")

        for sub_dir in ["plans", "kb"]:
            full_sub = os.path.join(knowledge_dir, sub_dir)
            os.makedirs(full_sub, exist_ok=True)
            gitkeep = os.path.join(full_sub, ".gitkeep")
            if not os.path.exists(gitkeep):
                with open(gitkeep, "w", encoding="utf-8"):
                    pass
                print(f"  - Created {_format_rel(gitkeep)}")

        intents_dir = os.path.join(target_dir, "intents")
        os.makedirs(intents_dir, exist_ok=True)
        intents_gitkeep = os.path.join(intents_dir, ".gitkeep")
        if not os.path.exists(intents_gitkeep):
            with open(intents_gitkeep, "w", encoding="utf-8"):
                pass
            print(f"  - Created {_format_rel(intents_gitkeep)}")

        _, gitignore_msg = _update_gitignore(target_dir, template)
        print(f"  - {gitignore_msg}")

        print("Holon initialisation complete.")
        return 0
    except OSError as err:
        print(f"Error: Failed to initialise project in '{target_dir}': {err}", file=sys.stderr)
        return 1
