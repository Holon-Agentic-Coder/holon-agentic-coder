from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

from sandbox_executor.flow.github.adapter import GitHubAdapter, parse_gh_json
from sandbox_executor.flow.github.ci_head_checks import HeadCheck, RunRerunner, is_cancelled
from sandbox_executor.flow.github.forge import GitForge


def gh_run_rerunner(
    repo_dir: str, proxy_env: Mapping[str, str] | None = None, github: GitForge | None = None
) -> RunRerunner:
    adapter = github or GitHubAdapter(repo_dir, dict(proxy_env) if proxy_env else None)

    def rerun(run_id: str) -> bool:
        try:
            return adapter.rerun_run(run_id)
        except Exception:
            return False

    return rerun


@dataclass
class CancelledReruns:
    dispatch: RunRerunner
    log: Callable[[str], None]
    run_ids: list[str] = field(default_factory=list)
    seen_check_runs: set[int] = field(default_factory=set)
    is_pr_merged: Callable[[], bool] | None = None
    awaiting_start_runs: set[str] = field(default_factory=set)
    cancelled_names_by_run: dict[str, set[str]] = field(default_factory=dict)

    @property
    def awaiting_rerun_start(self) -> bool:
        return bool(self.awaiting_start_runs)

    @staticmethod
    def pr_merged_check(
        branch: str,
        repo_dir: str,
        proxy_env: Mapping[str, str] | None = None,
        github: GitForge | None = None,
    ) -> Callable[[], bool]:
        adapter = github or GitHubAdapter(repo_dir, dict(proxy_env) if proxy_env else None)

        def check() -> bool:
            try:
                result = adapter.mergeability(branch)
            except (OSError, ValueError):
                return False
            if not result.ok:
                return False
            data = parse_gh_json(result.stdout)
            return isinstance(data, dict) and str(data.get("state") or "").upper() == "MERGED"

        return check

    def _has_unseen_cancelled(self, checks: list[HeadCheck]) -> bool:
        return any(is_cancelled(c) and int(c.get("check_run_id") or 0) not in self.seen_check_runs for c in checks)

    def _pr_is_merged(self) -> bool:
        return bool(self.is_pr_merged()) if self.is_pr_merged is not None else False

    def _collect_retrigger_targets(self, checks: list[HeadCheck]) -> tuple[list[HeadCheck], list[str], str | None]:
        seen = self.seen_check_runs
        cancelled = [c for c in checks if is_cancelled(c) and int(c.get("check_run_id") or 0) not in seen]
        unrunnable = [str(c.get("name")) for c in cancelled if c.get("run_id") is None]
        if unrunnable:
            return cancelled, [], f"cancelled check {', '.join(unrunnable)} has no Actions run to re-trigger"
        run_ids = list(dict.fromkeys(str(check["run_id"]) for check in cancelled))
        again = [run_id for run_id in run_ids if run_id in self.run_ids]
        # why: a cancelled or stale run is never a pass, so a run cancelled again after its one re-trigger fails closed
        if again:
            return cancelled, [], f"run {', '.join(again)} was cancelled again after its re-trigger (cancelled twice)"
        return cancelled, run_ids, None

    def _mark_started_reruns(self, checks: list[HeadCheck]) -> None:
        for check in checks:
            run_id = check.get("run_id")
            if run_id is None:
                continue
            run_id_str = str(run_id)
            check_run_id = int(check.get("check_run_id") or 0)
            if (
                run_id_str in self.awaiting_start_runs
                and check_run_id not in self.seen_check_runs
                and not is_cancelled(check)
            ):
                self.awaiting_start_runs.discard(run_id_str)

    def _absorb_stale_sibling_cancellations(self, checks: list[HeadCheck]) -> None:
        # why: sibling jobs finishing cancellation before the rerun starts belong to the pre-rerun attempt
        for check in checks:
            if not is_cancelled(check):
                continue
            check_run_id = int(check.get("check_run_id") or 0)
            run_id = check.get("run_id")
            if check_run_id in self.seen_check_runs or run_id is None:
                continue
            run_id_str = str(run_id)
            if run_id_str not in self.awaiting_start_runs:
                continue
            name = str(check.get("name") or "")
            if name in self.cancelled_names_by_run.get(run_id_str, set()):
                continue
            self.seen_check_runs.add(check_run_id)
            self.cancelled_names_by_run.setdefault(run_id_str, set()).add(name)

    def _record_dispatched_run(self, run_id: str, checks: list[HeadCheck], cancelled: list[HeadCheck]) -> None:
        self.seen_check_runs.update(
            int(check.get("check_run_id") or 0) for check in checks if str(check.get("run_id") or "") == run_id
        )
        cancelled_names = {
            str(check.get("name") or "") for check in cancelled if str(check.get("run_id") or "") == run_id
        }
        self.cancelled_names_by_run.setdefault(run_id, set()).update(cancelled_names)
        self.run_ids.append(run_id)
        self.awaiting_start_runs.add(run_id)

    def retrigger(self, checks: list[HeadCheck]) -> str | None:
        self._mark_started_reruns(checks)
        self._absorb_stale_sibling_cancellations(checks)
        if self._has_unseen_cancelled(checks) and self._pr_is_merged():
            self.log("Merged-head CI: skipping re-trigger of cancelled runs; PR is already merged.")
            return None
        cancelled, run_ids, error = self._collect_retrigger_targets(checks)
        if error is not None:
            return error
        self.seen_check_runs.update(int(check.get("check_run_id") or 0) for check in cancelled)
        for run_id in run_ids:
            self.log(f"Merged-head CI: re-triggering cancelled run {run_id}.")
            if not self.dispatch(run_id):
                return f"re-triggering cancelled run {run_id} failed"
            self._record_dispatched_run(run_id, checks, cancelled)
        return None
