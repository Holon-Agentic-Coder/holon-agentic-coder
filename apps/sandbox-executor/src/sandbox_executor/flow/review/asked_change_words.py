from __future__ import annotations

import re

_SENTINEL = "\x01target\x01"
_IMPERATIVE_VERBS = frozenset(
    {"add", "create", "change", "update", "modify", "extend", "edit", "rename", "replace", "remove", "delete"}
)
_PAST_VERBS = frozenset(
    re.findall(r"\S+", "added created changed updated modified extended edited renamed replaced removed deleted")
)
_SINGLE_AUXILIARIES = frozenset({"is", "are", "was", "were"})
_PAIRED_AUXILIARIES = frozenset({("must", "be"), ("should", "be"), ("has", "been")})
_ARTIFACT_NOUNS = frozenset({"file", "files", "module", "script", "test", "workflow", "pattern"})
_CONDITION_WORDS = frozenset({"when", "whenever", "if", "unless", "once", "after", "before", "while", "until"})
_NEGATION_WORDS = frozenset({"not", "no", "never", "without", "neither", "nor", "cannot"})
_CONTRACTED_NEGATIONS = frozenset(
    re.findall(r"\S+", "don't doesn't didn't won't can't isn't aren't wasn't weren't mustn't shouldn't hasn't")
)
_SINGULAR_AUXILIARIES = frozenset({"is", "was", "has"})
_CLAUSE_BREAK_CONJUNCTIONS = frozenset(
    {"but", "so", "then", "yet", "while", "whereas", "because", "although", "though"}
)
_IMPERATIVE_BOUNDARY_WORDS = _CLAUSE_BREAK_CONJUNCTIONS | {"that", "which", "who", "whose", "where"}
_COMPARISON_WORDS = frozenset({"like", "unlike", "versus", "vs", "instead", "rather"})
_PREPOSITION_OBJECT_STARTERS = frozenset(
    {"the", "a", "an", "this", "these", "those", "my", "our", "its", "their", "every", "each", "all", "any"}
)
_INTERVENING_FINITE_VERBS = frozenset(
    re.findall(
        r"\S+",
        "reads read runs run ran starts start calls call handles handle writes write prints print expects expect "
        "holds hold checks check uses use loads load parses parse sends send returns return passes pass fails fail "
        "stays stay remains remain keeps keep logs log verify leave show open close stop skip ignore ensure confirm "
        "assert validate inspect watch trigger emit record adds creates changes updates modifies extends edits "
        "renames replaces removes deletes does do did have",
    )
)

_IMPERATIVE_ALT = "|".join(sorted(_IMPERATIVE_VERBS))
_SENTENCE_SPLIT_RE = re.compile(r"\n+|[.!?][)\"'\]]*\s+")
_PUNCT_CLAUSE_SPLIT_RE = re.compile(r"[;:\u2014\u2013]")
_CONDITION_SPLIT_RE = re.compile(
    r"(?=\b(?:when|whenever|if|unless|once|after|before|while|until|each\s+time)\b)",
    re.IGNORECASE,
)
_IMPERATIVE_SPLIT_RE = re.compile(
    rf"(?:,(?:[ \t]+(?:and|but|then|so))?[ \t]+|(?<=\s)(?:and|but|then|so)[ \t]+)(?=(?:{_IMPERATIVE_ALT})\b)",
    re.IGNORECASE,
)
_COMMA_AND_RE = re.compile(r",[ \t]+and[ \t]+", re.IGNORECASE)
_EXCLUDED_PAREN_RE = re.compile(
    r"\(\s*(?:not|no|never|without|instead\s+of|rather\s+than|like|unlike|similar\s+to|such\s+as|as\s+in"
    r"|e\.g\.?|for\s+example)\b[^()]*\)",
    re.IGNORECASE,
)
_OPEN_UNDERSCORE_RE = re.compile(r"(?<![A-Za-z0-9./-])_+")
_CLOSE_UNDERSCORE_RE = re.compile(r"_+(?![A-Za-z0-9/-]|\.[A-Za-z0-9_/-])")
_TOKEN_RE = re.compile(r"\x01target\x01|[A-Za-z0-9_./'-]+")
_PASSIVE_TOKEN_RE = re.compile(r"\x01target\x01|,|[A-Za-z0-9_./'-]+")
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


def _tokenize(text: str, pattern: re.Pattern[str] = _TOKEN_RE) -> list[str]:
    return [tok for raw in pattern.findall(text) if (tok := raw if raw == _SENTINEL else raw.lower().rstrip(".!?"))]


def _replace_target(criterion: str, plain: str) -> str:
    unquoted = criterion.replace("`", "")
    pattern = re.compile(
        rf"(?<![A-Za-z0-9./-])(?<![A-Za-z0-9./-]_)(\./)?{re.escape(plain)}"
        rf"(?![A-Za-z0-9/-]|\.[A-Za-z0-9_/-]|_(?:[A-Za-z0-9/-]|\.[A-Za-z0-9_/-]))"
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
    token_count = len(_TOKEN_RE.findall(parts[0]))
    index = 1
    while index < len(parts) - 1 and token_count < 3:
        token_count += len(_TOKEN_RE.findall(parts[index]))
        index += 1
    return [", ".join(parts[:index]), ", ".join(parts[index:])]


def _should_split_imperative(first_token: str, last_token: str, has_negation: bool, separator: str) -> bool:
    if not first_token:
        return True
    has_comma = "," in separator
    sep_words = _tokenize(separator)
    conj = sep_words[0] if sep_words else ""
    if not has_comma and conj == "and" and first_token not in _IMPERATIVE_VERBS:
        return False
    return not (has_negation and conj != "but" and last_token in _IMPERATIVE_VERBS)


def _split_comma_and_clauses(text: str) -> list[str]:
    parts: list[str] = []
    start = 0
    for match in _COMMA_AND_RE.finditer(text):
        if text.find(",", start, match.start()) != -1:
            break
        segment = text[start : match.start()]
        tokens_before = _tokenize(segment)
        if tokens_before and tokens_before[-1] in _IMPERATIVE_VERBS:
            continue
        piece = segment.strip()
        if piece:
            parts.append(piece)
        start = match.end()
    tail = text[start:].strip()
    if tail:
        parts.append(tail)
    return parts


def _split_imperatives(text: str) -> list[str]:
    parts: list[str] = []
    start = scanned_end = 0
    first_token = last_token = ""
    has_negation = False
    for match in _IMPERATIVE_SPLIT_RE.finditer(text):
        for tok in _tokenize(text[scanned_end : match.start()]):
            if not first_token:
                first_token = tok
            last_token = tok
            if _is_negation(tok):
                has_negation = True
        scanned_end = match.start()
        if not _should_split_imperative(first_token, last_token, has_negation, match.group(0)):
            continue
        piece = text[start : match.start()].strip()
        if piece:
            parts.append(piece)
        start = scanned_end = match.end()
        first_token = last_token = ""
        has_negation = False
    tail = text[start:].strip()
    if tail:
        parts.append(tail)
    return parts


def _split_clauses(sentence: str) -> list[str]:
    clauses: list[str] = []
    for chunk in _PUNCT_CLAUSE_SPLIT_RE.split(sentence):
        for piece in _CONDITION_SPLIT_RE.split(chunk):
            stripped = piece.strip()
            if not stripped:
                continue
            if _starts_condition_clause(_tokenize(stripped)):
                head, *segments = _split_condition_head(stripped)
                clauses.append(head)
            else:
                segments = [stripped]
            clauses.extend(
                clause
                for remainder in segments
                for sub in _split_comma_and_clauses(remainder)
                for clause in _split_imperatives(sub)
            )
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


def _is_infinitive_purpose(tokens: list[str], index: int) -> bool:
    if index < 2 or tokens[index] != "to" or index + 1 >= len(tokens):
        return False
    nxt = tokens[index + 1]
    return nxt != _SENTINEL and nxt.isalpha() and nxt not in _PREPOSITION_OBJECT_STARTERS and nxt not in _ARTIFACT_NOUNS


def _is_intervening_verb(tokens: list[str], index: int) -> bool:
    return tokens[index] in _INTERVENING_FINITE_VERBS and tokens[index - 1] not in _PREPOSITION_OBJECT_STARTERS


def _is_clause_boundary(tokens: list[str], index: int) -> bool:
    tok = tokens[index]
    return (
        tok in _IMPERATIVE_BOUNDARY_WORDS
        or tok in _COMPARISON_WORDS
        or _is_intervening_verb(tokens, index)
        or _is_infinitive_purpose(tokens, index)
    )


def _matches_imperative(tokens: list[str]) -> bool:
    if len(tokens) > 1 and tokens[0] == "then":
        tokens = tokens[1:]
    if not tokens or tokens[0] not in _IMPERATIVE_VERBS:
        return False
    for idx in range(1, len(tokens)):
        if tokens[idx] == _SENTINEL:
            return not _has_negation_before(tokens, idx)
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


def _matches_passive(clause: str) -> bool:
    tokens = _tokenize(clause, _PASSIVE_TOKEN_RE)
    has_prior_comma = negated = False
    for idx, tok in enumerate(tokens):
        if tok == ",":
            has_prior_comma = True
        elif tok in _CLAUSE_BREAK_CONJUNCTIONS:
            negated = False
        elif _is_negation(tok):
            negated = True
        elif tok == _SENTINEL and not negated and _matches_passive_after(tokens, idx, has_prior_comma):
            return True
    return False


def _matches_new_target(tokens: list[str], start: int) -> bool:
    for target_idx in range(start, min(len(tokens), start + _NEW_WINDOW)):
        candidate = tokens[target_idx]
        if _is_negation(candidate) or _is_clause_boundary(tokens, target_idx):
            return False
        if target_idx > start and _auxiliary_end(tokens, target_idx) is not None:
            return False
        if candidate == _SENTINEL and not any(_is_negation(t) for t in tokens[target_idx + 1 : target_idx + 4]):
            return True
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
    tokens = _tokenize(clause)
    if _starts_condition_clause(tokens):
        return False
    if _matches_imperative(tokens):
        return not _RUNTIME_PHRASE_RE.search(clause)
    if _RUNTIME_PHRASE_RE.search(clause) or _RUNTIME_ACTOR_RE.search(clause):
        return False
    return _matches_passive(clause) or _matches_new_artifact(tokens)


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
