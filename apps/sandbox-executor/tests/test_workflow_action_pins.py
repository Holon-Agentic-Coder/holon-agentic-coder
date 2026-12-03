import re
from pathlib import Path

import pytest

# why: no YAML parser is a project dependency, so uses: lines are scanned with a regex
_USES_LINE = re.compile(r"""^\s*(?:-\s+)?uses:\s*["']?(?P<ref>[^\s"'#]+)["']?\s*(?P<comment>#.*)?$""")
_FULL_SHA = re.compile(r"^[0-9a-f]{40}$")
_TAG_COMMENT = re.compile(r"^#\s*(?:why:\s*)?(?P<tag>v\d+(?:\.\d+)*)\s*$")
_LOCAL_OR_DOCKER_PREFIXES = ("./", "docker://")

VERIFIED_PINS = {
    "actions/checkout": ("3d3c42e5aac5ba805825da76410c181273ba90b1", "v7"),
    "docker/setup-qemu-action": ("c7c53464625b32c7a7e944ae62b3e17d2b600130", "v3"),
    "docker/setup-buildx-action": ("f87e5991a6d7451dcb8d9637bfbc97413f497069", "v4"),
    "crazy-max/ghaction-github-runtime": ("04d248b84655b509d8c44dc1d6f990c879747487", "v4"),
    "astral-sh/setup-uv": ("d31148d669074a8d0a63714ba94f3201e7020bc3", "v8.3.0"),
    "actions/upload-artifact": ("ea165f8d65b6e75b540449e92b4886f43607fa02", "v4"),
    "actions/setup-python": ("a26af69be951a213d495a4c3e4e4022e16d87065", "v5"),
    "actions/setup-node": ("49933ea5288caeca8642d1e84afbd3f7d6820020", "v4"),
}

_CHECKOUT_SHA, _ = VERIFIED_PINS["actions/checkout"]


def _workflows_dir() -> Path:
    for parent in Path(__file__).resolve().parents:
        candidate = parent / ".github" / "workflows"
        if candidate.is_dir():
            return candidate
    raise AssertionError("no .github/workflows directory above the test module")


def _workflow_files() -> list[Path]:
    workflows = _workflows_dir()
    return sorted([*workflows.glob("*.yml"), *workflows.glob("*.yaml")])


def is_local_or_docker(ref: str) -> bool:
    return ref.startswith(_LOCAL_OR_DOCKER_PREFIXES)


def parse_uses(line: str) -> tuple[str, str] | None:
    match = _USES_LINE.match(line)
    if match is None:
        return None
    return match["ref"], (match["comment"] or "").strip()


def _action_repository(action: str) -> str:
    return "/".join(action.split("/")[:2])


def _verified_pin_mismatch(action: str, sha: str, tag: str) -> str | None:
    verified = VERIFIED_PINS.get(_action_repository(action))
    if verified is None:
        return None
    verified_sha, verified_tag = verified
    if sha != verified_sha:
        return f"{action} is pinned to {sha}, expected verified {verified_sha}"
    if tag != verified_tag:
        return f"{action} tag comment {tag} does not match verified {verified_tag}"
    return None


def pin_violation(ref: str, comment: str) -> str | None:
    action, separator, sha = ref.partition("@")
    if not separator:
        return f"{ref} has no @ref"
    if _FULL_SHA.match(sha) is None:
        return f"{ref} is not pinned to a 40-character commit SHA"
    tag_comment = _TAG_COMMENT.match(comment)
    if tag_comment is None:
        return f"{ref} has no trailing version tag comment"
    return _verified_pin_mismatch(action, sha, tag_comment["tag"])


def _third_party_uses() -> list[tuple[str, str, str]]:
    found: list[tuple[str, str, str]] = []
    for workflow in _workflow_files():
        for number, line in enumerate(workflow.read_text(encoding="utf-8").splitlines(), start=1):
            parsed = parse_uses(line)
            if parsed is not None and not is_local_or_docker(parsed[0]):
                found.append((f"{workflow.name}:{number}", *parsed))
    return found


def workflow_violations() -> list[str]:
    violations: list[str] = []
    for location, ref, comment in _third_party_uses():
        reason = pin_violation(ref, comment)
        if reason is not None:
            violations.append(f"{location}: {reason}")
    return violations


def test_every_third_party_action_is_sha_pinned_with_tag() -> None:
    violations = workflow_violations()
    assert not violations, "\n".join(violations)


def test_workflows_reference_third_party_actions() -> None:
    assert _third_party_uses()


@pytest.mark.parametrize(
    ("ref", "comment"),
    [
        ("actions/checkout@v7", ""),
        ("actions/checkout@main", "# why: v7"),
        ("actions/checkout@3d3c42e", "# why: v7"),
        (f"actions/checkout@{_CHECKOUT_SHA}", ""),
        ("actions/checkout@0123456789abcdef0123456789abcdef01234567", "# why: v7"),
        (f"actions/checkout@{_CHECKOUT_SHA}", "# why: v6"),
        ("actions/checkout", ""),
    ],
)
def test_unpinned_third_party_refs_are_rejected(ref: str, comment: str) -> None:
    assert pin_violation(ref, comment) is not None


@pytest.mark.parametrize("comment", ["# v7", "# why: v7"])
def test_verified_pin_with_tag_comment_is_accepted(comment: str) -> None:
    assert pin_violation(f"actions/checkout@{_CHECKOUT_SHA}", comment) is None


@pytest.mark.parametrize("ref", ["./.github/actions/ci-timing-gate", "docker://alpine:3"])
def test_local_and_docker_refs_are_allowed(ref: str) -> None:
    assert is_local_or_docker(ref)


@pytest.mark.parametrize(
    "line",
    [
        f"      - uses: actions/checkout@{_CHECKOUT_SHA} # why: v7",
        f"        uses: 'actions/checkout@{_CHECKOUT_SHA}' # why: v7",
        f'        uses: "actions/checkout@{_CHECKOUT_SHA}"  # why: v7',
    ],
)
def test_parse_uses_handles_list_and_quoted_forms(line: str) -> None:
    assert parse_uses(line) == (f"actions/checkout@{_CHECKOUT_SHA}", "# why: v7")
