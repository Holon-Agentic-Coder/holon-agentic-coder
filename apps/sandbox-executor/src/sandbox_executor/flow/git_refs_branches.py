from __future__ import annotations

import re

from sandbox_executor.git_ref_helpers import BRANCH_TIP_SUFFIX as BRANCH_TIP_SUFFIX
from sandbox_executor.git_ref_helpers import EXECUTION_BRANCH_MARKER as EXECUTION_BRANCH_MARKER
from sandbox_executor.git_ref_helpers import _execution_parent_plan_branch as _execution_parent_plan_branch

EXECUTOR_GIT_ENV: dict[str, str] = {
    "GIT_AUTHOR_NAME": "Holon Executor Agent",
    "GIT_AUTHOR_EMAIL": "executor-agent@holon-agentic-coder.com",
    "GIT_COMMITTER_NAME": "Holon Executor Agent",
    "GIT_COMMITTER_EMAIL": "executor-agent@holon-agentic-coder.com",
}


def _matches_dispatch_suffix(branch: str, preferred_suffix: str) -> bool:
    bare = branch.removesuffix(BRANCH_TIP_SUFFIX)
    return bare.endswith(preferred_suffix) or re.sub(r"-\d+$", "", bare).endswith(preferred_suffix)
