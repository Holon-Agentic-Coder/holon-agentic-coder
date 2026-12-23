from __future__ import annotations

# why: workflows run this gate with the runner's system python3, so keep stdlib-only imports and Python 3.9 syntax
import statistics
from collections.abc import Sequence
from dataclasses import dataclass, replace

REPORT_LIMIT = 10
REPORT_GROWTH = 0.5
REPORT_MIN_SECONDS = 5.0
COMPARABLE_FLOOR_SECONDS = 0.05
MIN_COMPARABLE_TESTS = 20
CONCENTRATED_SHARE = 0.5
TEST_TIME_NAMES = {"suite": "suite test time", "sum": "summed test time"}
ADVISORY_CEILING_NOTE = "The ceiling is advisory for this job, so the gate does not fail."


@dataclass(frozen=True)
class Offender:
    test_id: str
    baseline: float
    current: float
    is_new: bool = False

    @property
    def growth(self) -> float:
        return self.current - self.baseline


def top_offenders(
    current: dict[str, float],
    baselines: Sequence[dict[str, float]],
    limit: int = REPORT_LIMIT,
    growth: float = REPORT_GROWTH,
    min_seconds: float = REPORT_MIN_SECONDS,
) -> list[Offender]:
    rows: list[Offender] = []
    for test_id, seconds in current.items():
        values = [b[test_id] for b in baselines if test_id in b]
        if not values:
            continue
        median = float(statistics.median(values))
        if seconds > median * (1 + growth) and seconds - median > min_seconds:
            rows.append(Offender(test_id, median, seconds))
    rows.sort(key=lambda row: (-row.growth, row.test_id))
    return rows[:limit]


def format_report(rows: Sequence[Offender]) -> list[str]:
    if not rows:
        return ["Per-test report: no test grew by more than 50 % and 5 s against its baseline median."]
    lines = [
        f"Per-test report: top {len(rows)} tests that grew by more than 50 % and 5 s against their baseline median.",
        "",
        "| test | baseline median (s) | current (s) | growth (s) |",
        "| ---- | ------------------- | ----------- | ---------- |",
    ]
    for row in rows:
        lines.append(f"| `{row.test_id}` | {row.baseline:.1f} | {row.current:.1f} | +{row.growth:.1f} |")
    return lines


def per_test_report(current: dict[str, float], baselines: Sequence[dict[str, float]]) -> list[str]:
    if not any(baselines):
        return ["Per-test report: skipped, no baseline records with per-test times yet."]
    return format_report(top_offenders(current, baselines))


@dataclass(frozen=True)
class NoiseEvidence:
    comparable: int
    median_ratio: float
    excess: float
    attributed: float
    offenders: tuple[Offender, ...]
    new_seconds: float = 0.0

    @property
    def scale(self) -> float:
        return max(1.0, self.median_ratio)

    @property
    def share(self) -> float:
        return self.attributed / self.excess if self.excess > 0 else 0.0

    @property
    def concentrated(self) -> bool:
        return self.share >= CONCENTRATED_SHARE


def baseline_medians(baselines: Sequence[dict[str, float]]) -> dict[str, float]:
    samples: dict[str, list[float]] = {}
    for record in baselines:
        for test_id, seconds in record.items():
            samples.setdefault(test_id, []).append(seconds)
    return {test_id: float(statistics.median(values)) for test_id, values in samples.items()}


def comparable_ratios(current: dict[str, float], medians: dict[str, float]) -> list[float]:
    return [
        current[test_id] / median
        for test_id, median in medians.items()
        if median >= COMPARABLE_FLOOR_SECONDS and test_id in current
    ]


def net_new_seconds(current: dict[str, float], medians: dict[str, float], scale: float = 1.0) -> float:
    new = sum(seconds for test_id, seconds in current.items() if test_id not in medians)
    vanished = sum(median for test_id, median in medians.items() if test_id not in current)
    return max(0.0, new - vanished * scale)


def per_test_excess(current: dict[str, float], medians: dict[str, float]) -> float:
    shared = sum(max(0.0, seconds - medians[test_id]) for test_id, seconds in current.items() if test_id in medians)
    return shared + net_new_seconds(current, medians)


def attributed_offenders(
    current: dict[str, float], medians: dict[str, float], scale: float, new_seconds: float
) -> list[tuple[float, Offender]]:
    rows: list[tuple[float, Offender]] = []
    added: list[tuple[str, float]] = []
    for test_id, seconds in current.items():
        if test_id not in medians:
            added.append((test_id, seconds))
            continue
        median = medians[test_id]
        attributed = seconds - median * scale
        if attributed > REPORT_MIN_SECONDS and seconds > median * scale * (1 + REPORT_GROWTH):
            rows.append((attributed, Offender(test_id, median, seconds)))
    remaining = new_seconds
    for test_id, seconds in sorted(added, key=lambda item: (-item[1], item[0])):
        part = min(seconds, remaining)
        if part <= REPORT_MIN_SECONDS:
            break
        rows.append((part, Offender(test_id, 0.0, seconds, is_new=True)))
        remaining -= part
    rows.sort(key=lambda row: (-row[0], row[1].test_id))
    # why: uncapped offenders keep a multi-test slowdown from evading CONCENTRATED_SHARE
    return rows


def gather_evidence(current: dict[str, float], baselines: Sequence[dict[str, float]]) -> NoiseEvidence | None:
    medians = baseline_medians(baselines)
    ratios = comparable_ratios(current, medians)
    excess = per_test_excess(current, medians)
    if len(ratios) < MIN_COMPARABLE_TESTS or excess <= 0:
        return None
    median_ratio = float(statistics.median(ratios))
    scale = max(1.0, median_ratio)
    new_seconds = net_new_seconds(current, medians, scale)
    rows = attributed_offenders(current, medians, scale, new_seconds)
    attributed = sum(seconds for seconds, offender in rows if not offender.is_new) + new_seconds
    offenders = tuple(offender for _, offender in rows)
    return NoiseEvidence(len(ratios), median_ratio, excess, attributed, offenders, new_seconds)


def insufficient_reason(current: dict[str, float], baselines: Sequence[dict[str, float]]) -> str:
    if not any(baselines):
        return "no baseline per-test times"
    found = len(comparable_ratios(current, baseline_medians(baselines)))
    if found < MIN_COMPARABLE_TESTS:
        return f"only {found} comparable tests, fewer than {MIN_COMPARABLE_TESTS}"
    return "no per-test excess"


def describe_evidence(evidence: NoiseEvidence) -> str:
    new, share = "", "offender share"
    if evidence.new_seconds > 0:
        new = f"{evidence.new_seconds:.1f} s of new test time net of removed tests, "
        share = "offender and new-test share"
    return (
        f"median per-test ratio {evidence.median_ratio:.2f} over {evidence.comparable} comparable tests, "
        f"{len(evidence.offenders)} offenders, {new}{share} {evidence.share:.1%} of the {evidence.excess:.1f} s "
        f"per-test excess (concentrated from {CONCENTRATED_SHARE:.0%})"
    )


def describe_offenders(offenders: Sequence[Offender]) -> str:
    parts: list[str] = []
    for offender in offenders:
        before = "new" if offender.is_new else f"{offender.baseline:.1f} s"
        printable_id = "".join(char if char.isprintable() else " " for char in offender.test_id).replace("`", "'")
        parts.append(f"`{printable_id}` {before} -> {offender.current:.1f} s")
    return ", ".join(parts)


def name_offenders(offenders: Sequence[Offender]) -> str:
    if not offenders:
        return ""
    shown = f" (top {REPORT_LIMIT} of {len(offenders)})" if len(offenders) > REPORT_LIMIT else ""
    return f" Offenders{shown}: {describe_offenders(offenders[:REPORT_LIMIT])}."


def took(seconds: float, kind: str = "") -> str:
    return f"{TEST_TIME_NAMES[kind]} was {seconds:.0f} s" if kind else f"job took {seconds:.0f} s"


def fallback_note(lacking: int, window: int, kind: str) -> str:
    return (
        f"; {lacking} of {window} baseline records carry no {TEST_TIME_NAMES[kind]}, so only the job's wall clock can "
        "be compared with them"
    )


def over_ceiling(judged: str, ceiling: float) -> str:
    return f"{judged}, above the {ceiling:.0f} s ceiling"


def ceiling_error(breach: str, label: str) -> str:
    return (
        f"::error::{breach[0].upper()}{breach[1:]}. The ceiling cannot be overridden by the '{label}' label; it "
        "changes only through a committed edit to the --ceiling flag in the workflow file."
    )


def advisory_ceiling_warning(breach: str) -> str:
    return f"::warning::{breach[0].upper()}{breach[1:]}. {ADVISORY_CEILING_NOTE}"


def cold_start_notice(found: int, runs: int, ceiling: float, judged: str) -> str:
    return (
        f"::notice::Cold start: {found} of {runs} main baseline records found, so the relative check is skipped; only "
        f"the {ceiling:.0f} s ceiling applies ({judged})."
    )


def against_baseline(judged: str, median: float, runs: int, tolerance: float, min_delta: float) -> str:
    return (
        f"{judged} against a baseline median of {median:.0f} s over {runs} main runs "
        f"(tolerance {tolerance:.0%}, minimum delta {min_delta:.0f} s)"
    )


def accepted_warning(comparison: str, label: str) -> str:
    return f"::warning::Timing regression accepted by the '{label}' label: {comparison}."


def regression_error(comparison: str, label: str) -> str:
    return (
        f"::error::Timing regression: {comparison}. Speed the job up, or add the '{label}' label to accept a "
        "deliberate slow-down."
    )


def without_command(line: str) -> str:
    return line.split("::", 2)[2] if line.startswith("::") and line.count("::") > 1 else line


@dataclass(frozen=True)
class Breach:
    words: str
    seconds: float
    limit: float


@dataclass(frozen=True)
class Verdict:
    passed: bool
    lines: tuple[str, ...]
    breach: Breach | None = None
    beneath: Verdict | None = None


def describe_scale(evidence: NoiseEvidence, breach: Breach) -> str:
    rescaled = breach.seconds / evidence.scale
    side = "inside" if rescaled <= breach.limit else "still above"
    return (
        f"divided by the suite-wide scale of {evidence.scale:.2f} the judged value is {rescaled:.1f} s, {side} its "
        f"limit of {breach.limit:.1f} s"
    )


def forgive(verdict: Verdict, breach: Breach, evidence: NoiseEvidence, basis: str, offenders: str) -> Verdict:
    forgiven = (
        f"::warning::Runner variance: {breach.words}. The breach is forgiven and the gate passes, because the "
        "slowdown is spread across the suite and not concentrated in specific tests: "
        f"{describe_scale(evidence, breach)}."
    )
    hidden = verdict.beneath
    if hidden is None or hidden.breach is None:
        return Verdict(True, (f"{forgiven} {basis}",), breach)
    relative = describe_scale(evidence, hidden.breach)
    if hidden.breach.seconds / evidence.scale > hidden.breach.limit:
        unexplained = (
            f"Runner variance does not account for the breach: {relative}. It accounts only for the ceiling breach, "
            f"which is forgiven: {breach.words}, and {describe_scale(evidence, breach)}."
        )
        return replace(hidden, lines=(f"{hidden.lines[0]} {unexplained} {basis}{offenders}",))
    both = f"{forgiven} The relative breach is forgiven with it: {hidden.breach.words}, and {relative}. {basis}"
    return Verdict(True, (both,), breach)


def rejudge(verdict: Verdict, current: dict[str, float], baselines: Sequence[dict[str, float]]) -> Verdict:
    breach = verdict.breach
    if breach is None:
        return verdict
    evidence = gather_evidence(current, baselines)
    if evidence is None:
        unassessed = f"Runner variance could not be assessed: {insufficient_reason(current, baselines)}."
        return replace(verdict, lines=(f"{verdict.lines[0]} {unassessed}",))
    basis = (
        f"Evidence against each test's median over the main baseline records ({sum(1 for b in baselines if b)} with "
        f"per-test times): {describe_evidence(evidence)}."
    )
    offenders = name_offenders(evidence.offenders)
    if evidence.concentrated:
        concentrated = f"The slowdown is concentrated in specific tests. {basis}{offenders}"
        return replace(verdict, lines=(f"{verdict.lines[0]} {concentrated}",))
    if breach.seconds / evidence.scale > breach.limit:
        unexplained = f"Runner variance does not account for the breach: {describe_scale(evidence, breach)}."
        return replace(verdict, lines=(f"{verdict.lines[0]} {unexplained} {basis}{offenders}",))
    return forgive(verdict, breach, evidence, basis, offenders)
