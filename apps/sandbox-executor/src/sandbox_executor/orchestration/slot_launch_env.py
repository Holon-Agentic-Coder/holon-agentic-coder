from __future__ import annotations

import os
from collections.abc import Iterable, Mapping
from pathlib import Path


def child_env(env_var_names: Iterable[str], environ: Mapping[str, str] | None = None) -> dict[str, str]:
    source = os.environ if environ is None else environ
    # why: the child receives only the declared variables plus PATH and HOME: the launcher needs PATH to resolve the
    # why: holon binary, and the flow CLI and the agent runner it spawns read holon configuration anchored at HOME
    resolved = {name: source[name] for name in env_var_names if name in source}
    resolved |= {base: source[base] for base in ("PATH", "HOME") if base in source}
    return resolved


def state_mtime_ns(path: Path) -> int:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return 0
