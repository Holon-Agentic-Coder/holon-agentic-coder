import sys

import sandbox_executor.entrypoint.executor as executor_facade

# why: distinct from 1 so the flow can tell a committed over-budget refusal from a failed run and read its row
OVER_BUDGET_EXIT_CODE = 3

EXECUTOR_GIT_EMAIL = "executor-agent@holon-agentic-coder.com"
EXECUTOR_GIT_NAME = "Holon Executor Agent"
EXECUTIONS_LEDGER_REL = "holon-knowledge/ledger/executions.jsonl"


def main() -> None:
    if len(sys.argv) < 2:
        print("Usage: executor.py <plan_branch> [agent_name] [model_name] [partial_execution_branch]")
        sys.exit(1)
    executor_facade.ExecutionRun(executor_facade.ExecutionArgs.from_argv(sys.argv)).run()
