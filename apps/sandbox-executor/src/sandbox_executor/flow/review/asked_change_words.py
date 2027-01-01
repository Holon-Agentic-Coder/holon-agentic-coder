from __future__ import annotations

import re

_SENTINEL = "\x01target\x01"
_IMPERATIVE_VERBS = frozenset(
    {"add", "create", "change", "update", "modify", "extend", "edit", "rename", "replace", "remove", "delete"}
)
_PAST_VERBS = frozenset(
    {
        "added",
        "created",
        "changed",
        "updated",
        "modified",
        "extended",
        "edited",
        "renamed",
        "replaced",
        "removed",
        "deleted",
    }
)
_SINGLE_AUXILIARIES = frozenset({"is", "are", "was", "were"})
_PAIRED_AUXILIARIES = frozenset({("must", "be"), ("should", "be"), ("has", "been")})
_ARTIFACT_NOUNS = frozenset({"file", "files", "module", "script", "test", "workflow", "pattern"})
_CONDITION_WORDS = frozenset({"when", "whenever", "if", "unless", "once", "after", "before", "while", "until"})
_NEGATION_WORDS = frozenset({"not", "no", "never", "without", "neither", "nor"})
_CONTRACTED_NEGATIONS = frozenset({"don't", "isn't", "aren't", "wasn't", "weren't", "mustn't", "shouldn't", "hasn't"})

_IMPERATIVE_ALT = "|".join(sorted(_IMPERATIVE_VERBS))
_SENTENCE_SPLIT_RE = re.compile(r"\n+|[.!?][)\"'\]]*\s+")
_PUNCT_CLAUSE_SPLIT_RE = re.compile(r"[;:\u2014\u2013]")
_CONDITION_SPLIT_RE = re.compile(
    r"(?=\b(?:when|whenever|if|unless|once|after|before|while|until|each\s+time)\b)",
    re.IGNORECASE,
)
_IMPERATIVE_SPLIT_RE = re.compile(
    rf"(?:,\s*(?:(?:and|but|then|so)\s+)?|\s+(?:and|but|then|so)\s+)(?=(?:{_IMPERATIVE_ALT})\b)",
    re.IGNORECASE,
)
_OPEN_UNDERSCORE_RE = re.compile(r"(?<![A-Za-z0-9./-])_+")
_CLOSE_UNDERSCORE_RE = re.compile(r"_+(?![A-Za-z0-9./-])")
_TOKEN_RE = re.compile(r"\x01target\x01|[A-Za-z0-9_./'-]+")
_RUNTIME_PHRASE_RE = re.compile(
    r"\b(?:by\s+(?:a|the)\s+(?:command|run|script)|by\s+running|during\s+(?:a|the)\s+run"
    r"|at\s+run\s*time|on\s+(?:a|each|every)\s+run)\b",
    re.IGNORECASE,
)
_RUNTIME_ACTOR_RE = re.compile(
    r"\b(?:command|run|running|turn)\s+(?:adds|creates|changes|updates|modifies|extends|edits"
    r"|renames|replaces|removes|deletes|writes)\b",
    re.IGNORECASE,
)
_PASSIVE_WINDOW = 6
_NEW_WINDOW = 6


def _replace_target(criterion: str, plain: str) -> str:
    unquoted = criterion.replace("`", "")
    pattern = re.compile(
        rf"(?<![A-Za-z0-9./-])(?<![A-Za-z0-9./-]_)(\./)?{re.escape(plain)}"
        rf"(?![A-Za-z0-9/-]|\.[A-Za-z0-9_/-]|_[A-Za-z0-9./-])"
    )
    marked = pattern.sub(_SENTINEL, unquoted)
    if _SENTINEL not in marked:
        return ""
    without_stars = marked.replace("*", "")
    return _CLOSE_UNDERSCORE_RE.sub("", _OPEN_UNDERSCORE_RE.sub("", without_stars))


def _starts_condition_clause(tokens: list[str]) -> bool:
    if not tokens:
        return False
    return tokens[0] in _CONDITION_WORDS or tokens[:2] == ["each", "time"]


def _split_condition_head(piece: str) -> list[str]:
    parts = [part.strip() for part in piece.split(",")]
    if len(parts) < 2:
        return [piece]
    left = parts[0]
    index = 1
    while index < len(parts) - 1 and len(_TOKEN_RE.findall(left)) < 3:
        left = f"{left}, {parts[index]}"
        index += 1
    return [left, ", ".join(parts[index:])]


def _split_clauses(sentence: str) -> list[str]:
    clauses: list[str] = []
    for chunk in _PUNCT_CLAUSE_SPLIT_RE.split(sentence):
        for piece in _CONDITION_SPLIT_RE.split(chunk):
            stripped = piece.strip()
            if not stripped:
                continue
            tokens = [tok.lower() for tok in _TOKEN_RE.findall(stripped)]
            if _starts_condition_clause(tokens):
                head, *tail = _split_condition_head(stripped)
                clauses.append(head)
                for remainder in tail:
                    clauses.extend(part.strip() for part in _IMPERATIVE_SPLIT_RE.split(remainder) if part.strip())
            else:
                clauses.extend(part.strip() for part in _IMPERATIVE_SPLIT_RE.split(stripped) if part.strip())
    return clauses


def _is_negation(token: str) -> bool:
    return token in _NEGATION_WORDS or token in _CONTRACTED_NEGATIONS


def _has_negation_before(tokens: list[str], end: int) -> bool:
    for idx in range(1, end):
        tok = tokens[idx]
        if _is_negation(tok):
            return True
        if tok == "do" and idx + 1 < end and tokens[idx + 1] == "not":
            return True
        if tok == "instead" and idx + 1 < end and tokens[idx + 1] == "of":
            return True
    return False


def _matches_imperative(tokens: list[str]) -> bool:
    if not tokens or tokens[0] not in _IMPERATIVE_VERBS:
        return False
    return any(not _has_negation_before(tokens, idx) for idx, tok in enumerate(tokens) if tok == _SENTINEL)


def _auxiliary_end(tokens: list[str], index: int) -> int | None:
    if tokens[index] in _SINGLE_AUXILIARIES:
        return index + 1
    if index + 1 < len(tokens) and (tokens[index], tokens[index + 1]) in _PAIRED_AUXILIARIES:
        return index + 2
    return None


def _matches_passive_after(tokens: list[str], target_index: int) -> bool:
    limit = min(len(tokens), target_index + _PASSIVE_WINDOW + 1)
    for idx in range(target_index + 1, limit):
        if _is_negation(tokens[idx]):
            return False
        after_aux = _auxiliary_end(tokens, idx)
        if after_aux is None:
            continue
        if after_aux < len(tokens) and tokens[after_aux] in _PAST_VERBS:
            return True
        return (
            after_aux + 1 < len(tokens)
            and not _is_negation(tokens[after_aux])
            and tokens[after_aux + 1] in _PAST_VERBS
        )
    return False


def _matches_passive(tokens: list[str]) -> bool:
    if not tokens or tokens[0] in _NEGATION_WORDS:
        return False
    return any(_matches_passive_after(tokens, idx) for idx, tok in enumerate(tokens) if tok == _SENTINEL)


def _is_negated_before_new(tokens: list[str], new_index: int) -> bool:
    if new_index >= 1 and tokens[new_index - 1] in _NEGATION_WORDS:
        return True
    return (
        new_index >= 2
        and tokens[new_index - 1] in {"a", "an", "any"}
        and tokens[new_index - 2] in _NEGATION_WORDS
    )


def _is_negated_after_target(tokens: list[str], target_index: int) -> bool:
    tail = tokens[target_index + 1 : target_index + 4]
    return any(_is_negation(tok) for tok in tail)


def _matches_new_artifact(tokens: list[str]) -> bool:
    for idx, tok in enumerate(tokens):
        if tok != "new" or idx + 1 >= len(tokens) or tokens[idx + 1] not in _ARTIFACT_NOUNS:
            continue
        if _is_negated_before_new(tokens, idx):
            continue
        limit = min(len(tokens), idx + _NEW_WINDOW + 2)
        for target_idx in range(idx + 2, limit):
            if tokens[target_idx] == _SENTINEL and not _is_negated_after_target(tokens, target_idx):
                return True
    return False


def _clause_asks_to_change(clause: str) -> bool:
    if _SENTINEL not in clause:
        return False
    if _RUNTIME_PHRASE_RE.search(clause) or _RUNTIME_ACTOR_RE.search(clause):
        return False
    tokens = [tok.lower() for tok in _TOKEN_RE.findall(clause)]
    if _starts_condition_clause(tokens):
        return False
    return _matches_imperative(tokens) or _matches_passive(tokens) or _matches_new_artifact(tokens)


def _criterion_asks_to_change(criterion: str, name: str) -> bool:
    plain = name.replace("`", "").removeprefix("./")
    if not plain:
        return False
    prepared = _replace_target(criterion, plain)
    if not prepared:
        return False
    for sentence in _SENTENCE_SPLIT_RE.split(prepared):
        if _SENTINEL not in sentence:
            continue
        if any(_clause_asks_to_change(clause) for clause in _split_clauses(sentence)):
            return True
    return False
