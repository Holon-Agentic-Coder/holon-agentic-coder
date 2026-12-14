from __future__ import annotations


def _resolver_verified_head(pushed: bool, tests_passed: bool, new_head: str) -> str:
    if not pushed or not tests_passed:
        return ""
    return (new_head or "").strip()


def _resolver_reuse_note(head_sha: str) -> str:
    return f"resolver-verified head {head_sha[:7]} reused; skipping the duplicate local pytest suite"


def _resolver_measured_note(head_sha: str) -> str:
    return f"resolver head {head_sha[:7]} already passed the local pytest suite; reusing that measured result"
