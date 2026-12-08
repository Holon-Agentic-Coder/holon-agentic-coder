#!/usr/bin/env python3
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

try:
    from sandbox_executor.calibration_format import detect_pinned_prettier_version, resolve_installed_prettier
except ImportError:
    # why: make lint-md runs this file with plain Python and no installed package, so the source tree goes on the path.
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "apps" / "sandbox-executor" / "src"))
    # why: a PYTHONPATH copy of the package older than this checkout fails the import by name yet stays cached.
    for stale_module in [name for name in sys.modules if name.partition(".")[0] == "sandbox_executor"]:
        del sys.modules[stale_module]
    from sandbox_executor.calibration_format import detect_pinned_prettier_version, resolve_installed_prettier

REPO_ROOT = Path(__file__).resolve().parent.parent


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    pinned = detect_pinned_prettier_version(str(REPO_ROOT))
    if pinned is None:
        print(f"No pinned Prettier version was detected in {REPO_ROOT}; a floating one is never run.", file=sys.stderr)
        return 1
    binary = resolve_installed_prettier(str(REPO_ROOT))
    if binary is None:
        print(
            f"No installed prettier@{pinned} was found; "
            f"install it with: npm install -g --no-audit --no-fund prettier@{pinned}",
            file=sys.stderr,
        )
        return 1
    return subprocess.run([str(binary), *args], check=False).returncode


if __name__ == "__main__":
    raise SystemExit(main())
