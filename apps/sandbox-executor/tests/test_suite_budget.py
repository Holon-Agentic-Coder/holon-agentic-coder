import subprocess
import sys
from pathlib import Path

import pytest
from sandbox_executor.entrypoint.suite_budget import (
    TIMEOUT_HEADROOM_FACTOR,
    duration_over_budget,
    peak_memory_fraction,
    scaled_suite_timeout,
    suite_budget_fields,
)
from sandbox_executor.entrypoint.test_measurement import TEST_TIMEOUT_ENV, configured_timeout

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
DURATION_KEYS = {
    "test_duration_seconds",
    "test_timeout_seconds",
    "test_duration_fraction_of_timeout",
    "test_duration_over_budget",
}
PEAK_KEYS = {"test_peak_memory_fraction", "test_peak_memory_over_budget"}


def _cgroup(tmp_path: Path, **files: str) -> str:
    for name, text in files.items():
        (tmp_path / f"memory.{name}").write_text(text, encoding="utf-8")
    return str(tmp_path)


def test_duration_at_exactly_the_budget_is_not_over() -> None:
    assert duration_over_budget(800.0, 1000.0) is False


def test_duration_just_above_the_budget_is_over() -> None:
    assert duration_over_budget(800.01, 1000.0) is True


def test_scaled_timeout_of_the_default_floor() -> None:
    assert scaled_suite_timeout(900.0) == 1680.0


def test_a_floor_above_the_scaled_timeout_wins() -> None:
    assert scaled_suite_timeout(2000.0) == 2000.0


@pytest.mark.parametrize("duration", [975.77, 1301.0])
def test_measured_suite_leaves_headroom_under_the_default_timeout(
    monkeypatch: pytest.MonkeyPatch, duration: float
) -> None:
    monkeypatch.delenv(TEST_TIMEOUT_ENV, raising=False)
    timeout = configured_timeout()
    assert timeout >= TIMEOUT_HEADROOM_FACTOR * duration
    assert not duration_over_budget(duration, timeout)


def test_peak_fraction_reads_peak_over_limit(tmp_path: Path) -> None:
    cgroup_dir = _cgroup(tmp_path, peak="3046000000\n", max="3758096384\n")
    assert peak_memory_fraction(cgroup_dir) == pytest.approx(3046000000 / 3758096384)


@pytest.mark.parametrize("files", [{"max": "3758096384"}, {"peak": "3046000000"}, {"peak": "1", "max": "max"}])
def test_peak_fraction_is_none_without_a_numeric_peak_and_limit(tmp_path: Path, files: dict[str, str]) -> None:
    assert peak_memory_fraction(_cgroup(tmp_path, **files)) is None


def test_fields_without_a_peak_hold_only_the_duration_keys() -> None:
    fields = suite_budget_fields(1301.0, 1680.0, None)
    assert set(fields) == DURATION_KEYS
    assert fields["test_duration_fraction_of_timeout"] == round(1301.0 / 1680.0, 4)
    assert fields["test_duration_over_budget"] is False


def test_fields_with_a_peak_above_the_budget_flag_it() -> None:
    fields = suite_budget_fields(1301.0, 1680.0, 0.9)
    assert set(fields) == DURATION_KEYS | PEAK_KEYS
    assert fields["test_peak_memory_over_budget"] is True


def test_fields_with_a_peak_at_the_budget_do_not_flag_it() -> None:
    assert suite_budget_fields(1301.0, 1680.0, 0.85)["test_peak_memory_over_budget"] is False


def test_suite_budget_imports_neither_the_executor_package_nor_test_measurement() -> None:
    probe = (
        "import sys\n"
        "import sandbox_executor.entrypoint.suite_budget\n"
        "assert 'sandbox_executor.entrypoint.executor' not in sys.modules\n"
        "assert 'sandbox_executor.entrypoint.test_measurement' not in sys.modules\n"
    )
    subprocess.run([sys.executable, "-c", probe], cwd=SRC_DIR, check=True, timeout=60)
