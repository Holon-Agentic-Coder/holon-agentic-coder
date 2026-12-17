from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class TimingRecord:
    job: str
    os: str
    workflow: str
    duration: float
    commit: str = ""
    run_id: str = ""
    tests: dict[str, float] = field(default_factory=dict)
    test_seconds: float | None = None
    test_seconds_source: str = ""

    def to_json(self) -> dict[str, object]:
        data: dict[str, object] = {
            "job": self.job,
            "os": self.os,
            "workflow": self.workflow,
            "duration_seconds": self.duration,
            "commit": self.commit,
            "run_id": self.run_id,
            "tests": dict(self.tests),
        }
        if self.test_seconds is not None:
            data.update(test_seconds=self.test_seconds, test_seconds_source=self.test_seconds_source)
        return data

    @classmethod
    def from_json(cls, data: dict[str, object]) -> TimingRecord:
        tests = data.get("tests") or {}
        if not isinstance(tests, dict):
            raise ValueError("record 'tests' is not a mapping")
        test_seconds = data.get("test_seconds")
        return cls(
            job=str(data["job"]),
            os=str(data["os"]),
            workflow=str(data["workflow"]),
            duration=float(data["duration_seconds"]),
            commit=str(data.get("commit", "")),
            run_id=str(data.get("run_id", "")),
            tests={str(k): float(v) for k, v in tests.items()},
            test_seconds=None if test_seconds is None else float(test_seconds),
            test_seconds_source=str(data.get("test_seconds_source") or ""),
        )

    def judged(self) -> tuple[float, str]:
        if self.test_seconds is None:
            return self.duration, ""
        return self.test_seconds, self.test_seconds_source


@dataclass(frozen=True)
class Thresholds:
    runs: int = 5
    tolerance: float = 0.5
    min_delta: float = 120.0
    ceiling: float = 600.0
    advisory_ceiling: bool = False


@dataclass(frozen=True)
class Judged:
    ceiling_seconds: float
    ceiling_kind: str = ""
    relative_kind: str = ""
    note: str = ""
