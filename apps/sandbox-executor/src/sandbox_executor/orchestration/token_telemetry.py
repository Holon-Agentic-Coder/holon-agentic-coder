from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_PLANNER_RECORD_TYPE = "PLANNER_RESPONSE"
_CACHE_READ_KEYS = ("cache_read_tokens", "cache_read_input_tokens", "cached_tokens")
_UNCATEGORIZED = "uncategorized"
_UNKNOWN_MODEL = "unknown"


@dataclass
class TokenTotals:
    input_tokens: int = 0
    cache_read_tokens: int = 0
    output_tokens: int = 0
    by_category: dict[str, int] = field(default_factory=dict)
    by_model: dict[str, int] = field(default_factory=dict)

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.cache_read_tokens + self.output_tokens

    def to_dict(self) -> dict[str, object]:
        return {
            "input_tokens": self.input_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": self.total_tokens,
            "by_category": dict(self.by_category),
            "by_model": dict(self.by_model),
        }


@dataclass(frozen=True)
class TokenEfficiencyReport:
    orchestrator_total_tokens: int
    flow_total_tokens: int
    verified_merges: int
    orchestrator_tokens_per_merged_pr: float
    tokens_per_verified_merge: float

    def to_dict(self) -> dict[str, object]:
        return {
            "orchestrator_total_tokens": self.orchestrator_total_tokens,
            "flow_total_tokens": self.flow_total_tokens,
            "verified_merges": self.verified_merges,
            "orchestrator_tokens_per_merged_pr": self.orchestrator_tokens_per_merged_pr,
            "tokens_per_verified_merge": self.tokens_per_verified_merge,
        }


def _int_value(record: Mapping[str, Any], key: str) -> int:
    value = record.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _first_int(record: Mapping[str, Any], keys: Sequence[str]) -> int:
    return next((value for key in keys if (value := _int_value(record, key)) > 0), 0)


def _add(bucket: dict[str, int], name: str, amount: int) -> None:
    bucket[name] = bucket.get(name, 0) + amount


def _accumulate_record(totals: TokenTotals, record: Mapping[str, Any]) -> None:
    usage = record.get("usage")
    usage_record = usage if isinstance(usage, Mapping) else record
    input_tokens = _int_value(usage_record, "input_tokens")
    cache_read_tokens = _first_int(usage_record, _CACHE_READ_KEYS)
    output_tokens = _int_value(usage_record, "output_tokens")
    category = str(record.get("category") or _UNCATEGORIZED)
    model = str(record.get("model") or _UNKNOWN_MODEL)
    totals.input_tokens += input_tokens
    totals.cache_read_tokens += cache_read_tokens
    totals.output_tokens += output_tokens
    _add(totals.by_category, category, input_tokens + cache_read_tokens + output_tokens)
    _add(totals.by_model, model, input_tokens + cache_read_tokens + output_tokens)


def _read_record(line: str) -> Mapping[str, Any] | None:
    try:
        parsed = json.loads(line)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, Mapping) else None


def summarize_transcript_jsonl(paths: Sequence[str | Path]) -> TokenTotals:
    totals = TokenTotals()
    for path in paths:
        try:
            lines = Path(path).read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            # why: telemetry is best effort, so one missing or unreadable transcript must not abort the whole summary
            continue
        for line in lines:
            record = _read_record(line)
            if record is not None and record.get("type") == _PLANNER_RECORD_TYPE:
                _accumulate_record(totals, record)
    return totals


def _safe_ratio(total_tokens: int, merges: int) -> float:
    return total_tokens / merges if merges > 0 else 0.0


def build_token_efficiency_report(
    orchestrator_totals: TokenTotals,
    flow_totals: TokenTotals,
    *,
    verified_merges: int,
) -> TokenEfficiencyReport:
    return TokenEfficiencyReport(
        orchestrator_total_tokens=orchestrator_totals.total_tokens,
        flow_total_tokens=flow_totals.total_tokens,
        verified_merges=verified_merges,
        orchestrator_tokens_per_merged_pr=_safe_ratio(orchestrator_totals.total_tokens, verified_merges),
        tokens_per_verified_merge=_safe_ratio(flow_totals.total_tokens, verified_merges),
    )
