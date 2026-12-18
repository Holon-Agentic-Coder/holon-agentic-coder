from __future__ import annotations

# why: standard library only, so the report runs on a bare checkout beside a copied flow log without the engine
import argparse
import itertools
import os
import re
import statistics
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

SETTLED_MARKER = "CI wait settled"
TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
TIMESTAMP_RE = re.compile(r"\[(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)\]")
SUFFIX_RE = re.compile(SETTLED_MARKER + r".*; slowest check '(?P<name>.+)' queued (?P<queued>\d+)s, ran (?P<ran>\d+)s")
MACOS_NAME_FRAGMENT = "macos"
SECONDS_PER_HOUR = 3600
DEFAULT_WINDOW_HOURS = 24
NO_SAMPLES_LINE = "no macOS queue samples"
LOG_SUFFIX = ".log"


@dataclass(frozen=True)
class Sample:
    at: datetime
    queued_seconds: int


@dataclass(frozen=True)
class WindowStats:
    start: datetime
    count: int
    median: float
    longest: int


def parse_timestamp(line: str) -> datetime | None:
    stamped = TIMESTAMP_RE.match(line)
    if stamped is None:
        return None
    try:
        return datetime.strptime(stamped.group(1), TIMESTAMP_FORMAT).replace(tzinfo=UTC)
    except ValueError:
        return None


def parse_line(line: str) -> Sample | None:
    slowest = SUFFIX_RE.search(line)
    if slowest is None:
        return None
    if MACOS_NAME_FRAGMENT not in slowest.group("name").lower():
        return None
    at = parse_timestamp(line)
    if at is None:
        return None
    return Sample(at=at, queued_seconds=int(slowest.group("queued")))


def window_start(at: datetime, window_hours: int) -> datetime:
    epoch_seconds = int(at.timestamp())
    seconds_into_window = epoch_seconds % (window_hours * SECONDS_PER_HOUR)
    return datetime.fromtimestamp(epoch_seconds - seconds_into_window, tz=UTC)


def summarise(samples: Iterable[Sample], window_hours: int) -> list[WindowStats]:
    queued_by_window: dict[datetime, list[int]] = {}
    for sample in samples:
        queued_by_window.setdefault(window_start(sample.at, window_hours), []).append(sample.queued_seconds)
    return [
        WindowStats(start=start, count=len(queued), median=float(statistics.median(queued)), longest=max(queued))
        for start, queued in sorted(queued_by_window.items())
    ]


def render(windows: Sequence[WindowStats], skipped: int) -> list[str]:
    window_lines = [
        f"{window.start.strftime(TIMESTAMP_FORMAT)} count={window.count} "
        f"median={window.median:.1f}s longest={window.longest}s"
        for window in windows
    ]
    return [*(window_lines or [NO_SAMPLES_LINE]), f"skipped={skipped}"]


def positive_int(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError(f"must be a positive integer, got {text}")
    return value


def warn_unreadable(path: Path | str, error: OSError) -> None:
    print(f"warning: cannot read {path}: {error.strerror or error}", file=sys.stderr)


def warn_unlistable(error: OSError) -> None:
    warn_unreadable(error.filename, error)


def directory_log_files(directory: Path) -> list[Path] | None:
    listings = [(Path(parent), names) for parent, _, names in os.walk(directory, onerror=warn_unlistable)]
    # why: os.walk yields the top directory first whenever it can be listed, so no listing at all means it could not
    if not listings:
        return None
    return sorted(parent / name for parent, names in listings for name in names if name.endswith(LOG_SUFFIX))


def read_lines(path: Path) -> list[str] | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as error:
        warn_unreadable(path, error)
        return None


def source_lines(path: Path) -> Iterable[str] | None:
    # why: os.path.isdir answers False where Path.is_dir raises on a path inside an unsearchable directory
    if not os.path.isdir(path):
        return read_lines(path)
    log_files = directory_log_files(path)
    if log_files is None:
        return None
    return itertools.chain.from_iterable(read_lines(log_file) or [] for log_file in log_files)


def scan(lines: Iterable[str]) -> tuple[list[Sample], int]:
    samples: list[Sample] = []
    skipped = 0
    for line in lines:
        if SETTLED_MARKER not in line:
            continue
        sample = parse_line(line)
        if sample is None:
            skipped += 1
        else:
            samples.append(sample)
    return samples, skipped


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Report macOS check queue seconds per time window of flow logs.")
    parser.add_argument("paths", nargs="+", type=Path)
    parser.add_argument("--window-hours", type=positive_int, default=DEFAULT_WINDOW_HOURS)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    samples: list[Sample] = []
    skipped = 0
    sources_read = 0
    for path in args.paths:
        lines = source_lines(path)
        if lines is None:
            continue
        sources_read += 1
        found, unusable = scan(lines)
        samples.extend(found)
        skipped += unusable
    for line in render(summarise(samples, args.window_hours), skipped):
        print(line)
    return 0 if sources_read else 1


if __name__ == "__main__":
    sys.exit(main())
