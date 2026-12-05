from __future__ import annotations

import os

from sandbox_executor.knowledge import CredentialRedactor
from sandbox_executor.review_paths import REJECTED_DIR


def _within_rejected_dir(workspace: str, patch_path: str) -> bool:
    try:
        base, real = (os.path.realpath(os.path.join(workspace, p)) for p in (REJECTED_DIR, patch_path))
        return not os.path.isabs(patch_path) and os.path.commonpath([base, real]) == base
    except (OSError, ValueError):
        return False


def _persist_rejected_patch(workspace: str, iteration: int, patch_path: str | None, patch_text: str) -> str | None:
    if not patch_text.strip():
        return patch_path
    relative = os.path.join(REJECTED_DIR, f"iter-{iteration}.patch")
    if patch_path and _within_rejected_dir(workspace, patch_path):
        relative = patch_path
    target = os.path.join(workspace, relative)
    if os.path.isfile(target):
        return relative
    # why: the container's own file survives only on a bind mount; the payload text keeps the evidence without it.
    try:
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target + ".tmp", "w", encoding="utf-8") as handle:
            handle.write(CredentialRedactor.redact_text(patch_text))
        os.replace(target + ".tmp", target)
    except OSError:
        return patch_path
    return relative
