from __future__ import annotations

from dataclasses import dataclass, field

from sandbox_executor.flow.github.merge import GhRunner
from sandbox_executor.flow.in_flight import AdmissionUnavailable, InFlightFlow, open_flow_pull_requests
from sandbox_executor.flow.shallow_wrapper_helpers import lineage_root
from sandbox_executor.git import run_git
from sandbox_executor.ledger.fragments import FRAGMENT_SUFFIX, pending_rel_dir, root_intent_id
from sandbox_executor.ledger.merged import GitRunner, Row, _git_text, parse_jsonl_rows

_HEAD_REF_PREFIXES = ("refs/remotes/origin/", "refs/heads/")


@dataclass(frozen=True)
class InFlightLedgerRows:
    current_branch: str
    rows_by_branch: dict[str, list[Row]] = field(default_factory=dict)
    warnings: tuple[str, ...] = ()


def _heads_by_pull_request_number(flows: list[InFlightFlow]) -> list[str]:
    numbered = sorted(flows, key=lambda flow: flow.number or 0)
    return list(dict.fromkeys(flow.head for flow in numbered if flow.head))


def _fetched_head_ref(git: GitRunner, repo_dir: str, head: str) -> str | None:
    for prefix in _HEAD_REF_PREFIXES:
        ref = f"{prefix}{head}"
        if _git_text(git, repo_dir, ["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"]) is not None:
            return ref
    return None


def _own_fragment_path(ledger_name: str, head: str) -> str:
    # why: a head also carries the fragments it inherited from the target branch, and those rows are not its own
    own_root = root_intent_id({"branch": head})
    return f"{pending_rel_dir(ledger_name)}/{own_root}{FRAGMENT_SUFFIX}"


def _own_fragment_rows(git: GitRunner, repo_dir: str, ref: str, fragment_path: str) -> list[Row] | None:
    try:
        fragment_text = _git_text(git, repo_dir, ["show", f"{ref}:{fragment_path}"])
    except UnicodeDecodeError:
        return None
    return parse_jsonl_rows(fragment_text or "")


def _open_flow_pull_requests(
    repo_dir: str, own_root: str, run_gh: GhRunner | None
) -> list[InFlightFlow] | AdmissionUnavailable:
    try:
        return open_flow_pull_requests(repo_dir, own_root, run_gh)
    except UnicodeDecodeError:
        return AdmissionUnavailable("'gh' returned output that is not UTF-8 text")


def _discovery_warning(unavailable: AdmissionUnavailable) -> str:
    return (
        f"in-flight rows could not be read ({unavailable.reason}); only canonical and pending rows are shown, "
        "without rows of other open pull requests"
    )


def _unfetched_heads_warning(unfetched_heads: list[str]) -> str:
    return (
        f"in-flight rows of {len(unfetched_heads)} open pull request head(s) are not shown because the head is not "
        f"fetched: {', '.join(unfetched_heads)}; run 'git fetch' to include their rows"
    )


def _undecodable_heads_warning(undecodable_heads: list[str]) -> str:
    return (
        f"in-flight rows of {len(undecodable_heads)} open pull request head(s) are not shown because the head's "
        f"ledger fragment is not UTF-8 text: {', '.join(undecodable_heads)}"
    )


def read_in_flight_ledger_rows(
    repo_dir: str, ledger_name: str, *, discover: bool = True, run_gh: GhRunner | None = None, git: GitRunner = run_git
) -> InFlightLedgerRows:
    current_branch = (_git_text(git, repo_dir, ["symbolic-ref", "--short", "-q", "HEAD"]) or "").strip()
    if not discover:
        return InFlightLedgerRows(current_branch)
    flows = _open_flow_pull_requests(repo_dir, lineage_root(current_branch), run_gh)
    if isinstance(flows, AdmissionUnavailable):
        return InFlightLedgerRows(current_branch, warnings=(_discovery_warning(flows),))
    rows_by_branch: dict[str, list[Row]] = {}
    unfetched_heads: list[str] = []
    undecodable_heads: list[str] = []
    for head in _heads_by_pull_request_number(flows):
        ref = _fetched_head_ref(git, repo_dir, head)
        if ref is None:
            unfetched_heads.append(head)
            continue
        rows = _own_fragment_rows(git, repo_dir, ref, _own_fragment_path(ledger_name, head))
        if rows is None:
            undecodable_heads.append(head)
        elif rows:
            rows_by_branch[head] = rows
    causes = ((_unfetched_heads_warning, unfetched_heads), (_undecodable_heads_warning, undecodable_heads))
    warnings = tuple(warning(heads) for warning, heads in causes if heads)
    return InFlightLedgerRows(current_branch, rows_by_branch, warnings)
