from __future__ import annotations

import secrets
import time


def build_iteration_execution_id(iteration: int) -> str:
    # why: the hex keeps same-second ids distinct across flows; nothing parses older REV-ITR-<n>-<epoch> ids strictly.
    return f"REV-ITR-{iteration}-{int(time.time())}-{secrets.token_hex(4)}"
