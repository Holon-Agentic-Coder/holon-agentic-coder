import sys

import sandbox_executor.entrypoint.executor.run as execution_run
import sandbox_executor.entrypoint.executor.seams as seams
from sandbox_executor.entrypoint.executor.seams import EXECUTIONS_LEDGER_REL as EXECUTIONS_LEDGER_REL
from sandbox_executor.entrypoint.executor.seams import EXECUTOR_GIT_EMAIL as EXECUTOR_GIT_EMAIL
from sandbox_executor.entrypoint.executor.seams import EXECUTOR_GIT_NAME as EXECUTOR_GIT_NAME
from sandbox_executor.entrypoint.executor.seams import OVER_BUDGET_EXIT_CODE as OVER_BUDGET_EXIT_CODE


def main() -> None:
    if len(sys.argv) < 2:
        print("Usage: executor.py <plan_branch> [agent_name] [model_name] [partial_execution_branch]")
        sys.exit(1)
    execution_run.ExecutionRun(seams.ExecutionArgs.from_argv(sys.argv)).run()
