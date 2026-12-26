from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Iterator
from typing import Any

from sandbox_executor.ledger.merged import row_identity
from sandbox_executor.ledger.order import to_utc_z
from sandbox_executor.ledger.reconcile import ConflictResolutionError

_INSTANT_FIELD = "created_at"
_Row = dict[str, Any]


def _identity_with_one_instant_form(ledger_name: str, row: _Row) -> str:
    # why: the merged reader drops a second row of one identity, and "+00:00" and "Z" name the same instant
    instant = to_utc_z(row.get(_INSTANT_FIELD))
    return row_identity(ledger_name, row if instant is None else row | {_INSTANT_FIELD: instant})


def _identified_contents(ledger_name: str, lines: list[str]) -> Iterator[tuple[str, _Row]]:
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            content = {field: value for field, value in row.items() if field != _INSTANT_FIELD}
            yield _identity_with_one_instant_form(ledger_name, row), content


def _identity_in_words(identity: str) -> str:
    kind, value = json.loads(identity)
    if kind == "action":
        return f"action_id {value!r}"
    if kind == "keyed":
        return ", ".join(f"{field} {held!r}" for field, held in value.items() if held is not None)
    return "a row without an identifying key"


def refuse_clashing_rows(ledger_name: str, ours_added: list[str], theirs_added: list[str]) -> None:
    ours_by_identity: defaultdict[str, list[_Row]] = defaultdict(list)
    for identity, content in _identified_contents(ledger_name, ours_added):
        ours_by_identity[identity].append(content)
    for identity, content in _identified_contents(ledger_name, theirs_added):
        if any(content != ours_content for ours_content in ours_by_identity.get(identity, ())):
            words = _identity_in_words(identity)
            raise ConflictResolutionError(f"ours and theirs each added a different row for one identity ({words})")
