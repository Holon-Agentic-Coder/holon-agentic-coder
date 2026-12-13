import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass

from sandbox_executor.env_resolve import env_value

STRICT_ENV = "HOLON_ATTRIBUTION_STRICT"
_RECORD_SEP = "\x1e"
_FIELD_SEP = "\x1f"
OPT_OUT_VALUES = frozenset({"0", "false", "no", "off"})
ATTRIBUTION_PREFIXES = (
    "co-authored-by",
    "co-developed-by",
    "generated-by",
    "assisted-by",
    "generated with [claude code",
)
# why: Claude Code writes its footer as "🤖 Generated with [Claude Code](...)", so the emoji must not hide the prefix.
ROBOT_EMOJI = "\N{ROBOT FACE}"

_GIT_RUNNER_ERRORS = (subprocess.SubprocessError, OSError, RuntimeError)


@dataclass(frozen=True)
class AttributionFinding:
    sha: str
    trailer: str


def is_attribution_line(line: str) -> bool:
    text = line.lstrip()
    if text.startswith(ROBOT_EMOJI):
        text = text.removeprefix(ROBOT_EMOJI).lstrip()
    return text.lower().startswith(ATTRIBUTION_PREFIXES)


def find_attribution_trailers(base_ref: str, git_runner: Callable[[list[str]], str]) -> list[AttributionFinding]:
    fmt = f"{_RECORD_SEP}%h{_FIELD_SEP}%B"
    try:
        out = git_runner(["log", "--no-merges", f"--format={fmt}", f"{base_ref}..HEAD"])
    except _GIT_RUNNER_ERRORS:
        return []
    findings: list[AttributionFinding] = []
    for record in out.split(_RECORD_SEP):
        sha, _, body = record.partition(_FIELD_SEP)
        findings.extend(
            AttributionFinding(sha.strip(), line.strip())
            for line in body.splitlines()
            if not line.startswith("#") and is_attribution_line(line)
        )
    return findings


def format_attribution_report(findings: list[AttributionFinding]) -> str:
    if not findings:
        return ""
    lines = [f"Attribution trailers found in {len(findings)} line(s) of the execution branch's own commits:"]
    lines.extend(f"  {f.sha}: {f.trailer}" for f in findings)
    lines.append("History is not rewritten; the maintainer's rule is that no commit carries an attribution trailer.")
    return "\n".join(lines)


def attribution_is_strict() -> bool:
    value = env_value(STRICT_ENV)
    return False if value is not None and value.strip().lower() in OPT_OUT_VALUES else True


def check_attribution(base_ref: str | None, git_runner: Callable[[list[str]], str]) -> tuple[bool, str]:
    if not base_ref:
        return True, ""
    report = format_attribution_report(find_attribution_trailers(base_ref, git_runner))
    if not report:
        return True, ""
    return not attribution_is_strict(), report


def attribution_allows_publish(base_ref: str | None, git_runner: Callable[[list[str]], str]) -> bool:
    from sandbox_executor.redaction import redact_text

    ok, report = check_attribution(base_ref, git_runner)
    if report:
        print(redact_text(report), file=sys.stderr)
    return ok