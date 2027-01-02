from __future__ import annotations

from sandbox_executor.flow.review._asked_change_clauses import (
    _ARTIFACT_NOUNS,
    _AUXILIARY_STARTERS,
    _CLAUSE_BREAK_CONJUNCTIONS,
    _COMPARISON_WORDS,
    _CONTRACTED_NEGATIONS,
    _EXCLUDED_PAREN_RE,
    _IMPERATIVE_BOUNDARY_WORDS,
    _IMPERATIVE_VERBS,
    _INTERVENING_FINITE_VERBS,
    _PAIRED_AUXILIARIES,
    _PASSIVE_TOKEN_RE,
    _PAST_VERBS,
    _PREPOSITION_OBJECT_STARTERS,
    _RUNTIME_ACTOR_RE,
    _RUNTIME_PHRASE_RE,
    _SENTENCE_SPLIT_RE,
    _SENTINEL,
    _SINGLE_AUXILIARIES,
    _SINGULAR_AUXILIARIES,
    _is_intervening_verb,
    _is_negation,
    _replace_target,
    _split_clauses,
    _starts_condition_clause,
    _tokenize,
)

_PASSIVE_WINDOW = 6
_NEW_WINDOW = 6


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


def _is_infinitive_purpose(tokens: list[str], index: int) -> bool:
    if index < 2 or tokens[index] != "to" or index + 1 >= len(tokens):
        return False
    nxt = tokens[index + 1]
    return nxt != _SENTINEL and nxt.isalpha() and nxt not in _PREPOSITION_OBJECT_STARTERS and nxt not in _ARTIFACT_NOUNS


def _is_clause_boundary(tokens: list[str], index: int) -> bool:
    tok = tokens[index]
    return (
        tok in _IMPERATIVE_BOUNDARY_WORDS
        or tok in _COMPARISON_WORDS
        or _is_intervening_verb(tokens, index)
        or _is_infinitive_purpose(tokens, index)
    )


def _has_following_predicate(tokens: list[str], target_index: int) -> bool:
    limit = min(len(tokens), target_index + _PASSIVE_WINDOW + 1)
    for idx in range(target_index + 1, limit):
        tok = tokens[idx]
        if tok == "," or tok in _IMPERATIVE_BOUNDARY_WORDS or _is_infinitive_purpose(tokens, idx):
            return False
        if tok in _AUXILIARY_STARTERS or tok in _CONTRACTED_NEGATIONS or _is_intervening_verb(tokens, idx):
            return True
    return False


def _matches_imperative(tokens: list[str]) -> bool:
    if len(tokens) > 1 and tokens[0] == "then":
        tokens = tokens[1:]
    if not tokens or tokens[0] not in _IMPERATIVE_VERBS:
        return False
    saw_coord = False
    for idx in range(1, len(tokens)):
        tok = tokens[idx]
        if tok in {",", "and"}:
            saw_coord = True
            continue
        if tok == _SENTINEL:
            return not _has_negation_before(tokens, idx) and not (saw_coord and _has_following_predicate(tokens, idx))
        if _is_clause_boundary(tokens, idx):
            return False
    return False


def _auxiliary_end(tokens: list[str], index: int) -> int | None:
    if tokens[index] in _SINGLE_AUXILIARIES:
        return index + 1
    if index + 1 < len(tokens) and (tokens[index], tokens[index + 1]) in _PAIRED_AUXILIARIES:
        return index + 2
    return None


def _is_comma_coordinated_clause(tokens: list[str], target_index: int, saw_comma: bool, has_prior_comma: bool) -> bool:
    return saw_comma and not has_prior_comma and tokens[target_index + 1 : target_index + 3] == [",", "and"]


def _has_past_verb_at(tokens: list[str], after_aux: int) -> bool:
    if after_aux < len(tokens) and tokens[after_aux] in _PAST_VERBS:
        return True
    return after_aux + 1 < len(tokens) and not _is_negation(tokens[after_aux]) and tokens[after_aux + 1] in _PAST_VERBS


def _matches_passive_after(tokens: list[str], target_index: int, has_prior_comma: bool) -> bool:
    limit = min(len(tokens), target_index + _PASSIVE_WINDOW + 1)
    saw_comma = False
    saw_and = False
    for idx in range(target_index + 1, limit):
        tok = tokens[idx]
        if tok == ",":
            saw_comma = True
            continue
        if tok == "and":
            if _is_comma_coordinated_clause(tokens, target_index, saw_comma, has_prior_comma):
                return False
            saw_and = True
            continue
        if _is_negation(tok) or tok in _CLAUSE_BREAK_CONJUNCTIONS:
            return False
        after_aux = _auxiliary_end(tokens, idx)
        if after_aux is None:
            if tok in _INTERVENING_FINITE_VERBS:
                return False
            continue
        if (saw_comma and not saw_and) or (saw_and and tok in _SINGULAR_AUXILIARIES):
            return False
        return _has_past_verb_at(tokens, after_aux)
    return False


def _is_passive_predicate_token(tok: str, negated: bool) -> bool:
    return tok in _AUXILIARY_STARTERS or (negated and tok in (_PAST_VERBS | _INTERVENING_FINITE_VERBS))


def _advance_passive_state(
    tok: str, has_prior_comma: bool, negated: bool, saw_predicate: bool
) -> tuple[bool, bool, bool]:
    if tok == ",":
        return True, negated, saw_predicate
    if tok in _CLAUSE_BREAK_CONJUNCTIONS or (tok == "and" and saw_predicate):
        return has_prior_comma, False, False
    if _is_negation(tok):
        return has_prior_comma, True, saw_predicate or tok in _CONTRACTED_NEGATIONS
    if _is_passive_predicate_token(tok, negated):
        return has_prior_comma, negated, True
    return has_prior_comma, negated, saw_predicate


def _matches_passive(tokens: list[str]) -> bool:
    has_prior_comma = negated = saw_predicate = False
    for idx, tok in enumerate(tokens):
        has_prior_comma, negated, saw_predicate = _advance_passive_state(tok, has_prior_comma, negated, saw_predicate)
        if tok == _SENTINEL and not negated and _matches_passive_after(tokens, idx, has_prior_comma):
            return True
    return False


def _matches_new_target(tokens: list[str], start: int) -> bool:
    saw_coord = False
    for target_idx in range(start, min(len(tokens), start + _NEW_WINDOW)):
        candidate = tokens[target_idx]
        if candidate in {",", "and"}:
            saw_coord = True
            continue
        if _is_negation(candidate) or _is_clause_boundary(tokens, target_idx):
            return False
        if target_idx > start and _auxiliary_end(tokens, target_idx) is not None:
            return False
        if candidate == _SENTINEL:
            return not (saw_coord and _has_following_predicate(tokens, target_idx)) and not any(
                _is_negation(t) for t in tokens[target_idx + 1 : target_idx + 4]
            )
    return False


def _matches_new_artifact(tokens: list[str]) -> bool:
    for idx, tok in enumerate(tokens):
        if _is_negation(tok) or (tok == "of" and idx > 0 and tokens[idx - 1] == "instead"):
            return False
        if (
            tok == "new"
            and idx + 1 < len(tokens)
            and tokens[idx + 1] in _ARTIFACT_NOUNS
            and _matches_new_target(tokens, idx + 2)
        ):
            return True
    return False


def _clause_asks_to_change(clause: str) -> bool:
    clause = _EXCLUDED_PAREN_RE.sub(" ", clause)
    if _SENTINEL not in clause:
        return False
    tokens = _tokenize(clause, _PASSIVE_TOKEN_RE)
    if _starts_condition_clause(tokens):
        return False
    if _matches_imperative(tokens):
        return not _RUNTIME_PHRASE_RE.search(clause)
    if _RUNTIME_PHRASE_RE.search(clause) or _RUNTIME_ACTOR_RE.search(clause):
        return False
    return _matches_passive(tokens) or _matches_new_artifact(tokens)


def _criterion_asks_to_change(criterion: str, name: str) -> bool:
    plain = name.replace("`", "").removeprefix("./")
    prepared = _replace_target(criterion, plain) if plain else ""
    if not prepared:
        return False
    return any(
        _clause_asks_to_change(clause)
        for sentence in _SENTENCE_SPLIT_RE.split(prepared)
        if _SENTINEL in sentence
        for clause in _split_clauses(sentence)
    )
