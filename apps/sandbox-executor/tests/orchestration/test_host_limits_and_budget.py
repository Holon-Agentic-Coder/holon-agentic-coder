from __future__ import annotations

from dataclasses import replace

from sandbox_executor.orchestration.github_budget import (
    BACKOFF_CAUSE,
    QUOTA_EXHAUSTED_CAUSE,
    GitHubRequestBudget,
)
from sandbox_executor.orchestration.host_limits import (
    HostReading,
    admissible_runner_classes,
    aggregate_limits,
)
from sandbox_executor.orchestration.slot_table import SlotRow


def _row(slot_id: str, **overrides: object) -> SlotRow:
    return replace(
        SlotRow(
            slot_id=slot_id,
            agent="pi-agent/test",
            model="m1",
            runner_class="local",
            env_var_names=("RUNNER_TOKEN",),
            enabled=True,
        ),
        **overrides,
    )


def test_host_limits_admit_only_classes_under_their_caps() -> None:
    rows = [
        _row("slot-1", max_cpu_load=2.0),
        _row("slot-2", runner_class="hosted", min_free_memory_mb=1024.0),
    ]
    reading = HostReading(cpu_load=1.0, free_memory_mb=2048.0)
    assert admissible_runner_classes(rows, reading) == frozenset({"local", "hosted"})
    loaded = HostReading(cpu_load=3.0, free_memory_mb=2048.0)
    assert admissible_runner_classes(rows, loaded) == frozenset({"hosted"})
    thin = HostReading(cpu_load=1.0, free_memory_mb=512.0)
    assert admissible_runner_classes(rows, thin) == frozenset({"local"})


def test_aggregate_limits_take_the_strictest_cap_per_runner_class() -> None:
    rows = [_row("a", max_cpu_load=4.0), _row("b", max_cpu_load=1.5), _row("c", runner_class="hosted")]
    limits = {limit.runner_class: limit for limit in aggregate_limits(rows)}
    assert limits["local"].max_cpu_load == 1.5
    assert limits["hosted"].max_cpu_load is None and limits["hosted"].min_free_memory_mb is None


def test_aggregate_memory_floor_takes_the_strictest_row_of_the_class() -> None:
    rows = [_row("a", min_free_memory_mb=1024.0), _row("b", min_free_memory_mb=4096.0)]
    limits = {limit.runner_class: limit for limit in aggregate_limits(rows)}
    assert limits["local"].min_free_memory_mb == 4096.0
    thin = HostReading(cpu_load=0.0, free_memory_mb=2048.0)
    assert admissible_runner_classes(rows, thin) == frozenset()
    roomy = HostReading(cpu_load=0.0, free_memory_mb=4096.0)
    assert admissible_runner_classes(rows, roomy) == frozenset({"local"})


def test_rows_without_limits_never_cap_their_class() -> None:
    rows = [_row("slot-1"), _row("slot-2", runner_class="hosted")]
    reading = HostReading(cpu_load=99.0, free_memory_mb=0.0)
    assert admissible_runner_classes(rows, reading) == frozenset({"local", "hosted"})


def test_budget_caches_one_call_per_key() -> None:
    calls: list[str] = []

    def read_json(key: str) -> dict[str, object]:
        calls.append(key)
        return {"files": []}

    budget = GitHubRequestBudget(read_json=read_json, remaining_calls=lambda: 500)
    assert budget.fetch("pulls/1/files") == {"files": []}
    assert budget.fetch("pulls/1/files") == {"files": []}
    assert calls == ["pulls/1/files"]
    assert budget.idle_cause is None


def test_budget_backs_off_below_the_reserve_without_exhausting() -> None:
    budget = GitHubRequestBudget(read_json=lambda key: None, remaining_calls=lambda: 10, reserve_calls=25)
    assert budget.fetch("pulls/9/files") is None
    assert budget.idle_cause == BACKOFF_CAUSE
    assert not budget.exhausted


def test_exhausted_quota_pauses_fetches_and_reports_the_idle_cause() -> None:
    calls: list[str] = []
    budget = GitHubRequestBudget(read_json=lambda key: calls.append(key), remaining_calls=lambda: 0)
    assert budget.fetch("pulls/2/files") is None
    assert budget.exhausted and budget.idle_cause == QUOTA_EXHAUSTED_CAUSE
    assert calls == []


def test_quota_recovery_resumes_picks_after_the_reset() -> None:
    reads: list[str] = []
    remaining = {"calls": 0}
    budget = GitHubRequestBudget(
        read_json=lambda key: reads.append(key) or {"files": []},
        remaining_calls=lambda: remaining["calls"],
        reserve_calls=25,
    )
    assert budget.fetch("pulls/7/files") is None
    assert budget.idle_cause == QUOTA_EXHAUSTED_CAUSE
    remaining["calls"] = 10
    budget.refresh()
    assert budget.idle_cause == BACKOFF_CAUSE
    remaining["calls"] = 300
    budget.refresh()
    assert budget.idle_cause is None
    assert budget.fetch("pulls/7/files") == {"files": []}
    assert reads == ["pulls/7/files"]


def test_cached_results_survive_quota_exhaustion() -> None:
    budget = GitHubRequestBudget(read_json=lambda key: {"cached": True}, remaining_calls=lambda: 500)
    assert budget.fetch("pulls/3/files") == {"cached": True}
    budget.remaining_calls = lambda: 0
    assert budget.fetch("pulls/3/files") == {"cached": True}
    assert budget.fetch("pulls/4/files") is None
    assert budget.idle_cause == QUOTA_EXHAUSTED_CAUSE
