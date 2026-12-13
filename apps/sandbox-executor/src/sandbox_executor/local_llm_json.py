import json
from typing import Any


def is_utf8_text(text: str) -> bool:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


class MalformedJSONError(ValueError):
    pass


MAX_JSON_DEPTH = 64
MAX_JSON_INT_DIGITS = 19


def _bounded_int(text: str) -> int:
    if len(text.lstrip("-")) > MAX_JSON_INT_DIGITS:
        raise MalformedJSONError(f"an integer has more than {MAX_JSON_INT_DIGITS} digits")
    return int(text)


def _finite_float(text: str) -> float:
    value = float(text)
    if value != value or value in (float("inf"), float("-inf")):
        raise MalformedJSONError("a number is out of the finite range")
    return value


def _reject_constant(_name: str) -> Any:
    raise MalformedJSONError("NaN and Infinity are not JSON")


def _json_depth_exceeds(value: Any, limit: int) -> bool:
    stack = [(value, 1)]
    while stack:
        node, depth = stack.pop()
        if isinstance(node, dict | list):
            if depth > limit:
                return True
            children = node.values() if isinstance(node, dict) else node
            stack.extend((child, depth + 1) for child in children if isinstance(child, dict | list))
    return False


def _has_non_text_string(value: Any) -> bool:
    stack = [value]
    while stack:
        node = stack.pop()
        if isinstance(node, str):
            if not is_utf8_text(node):
                return True
        elif isinstance(node, dict):
            stack.extend(node.keys())
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return False


def parse_bounded_json(raw: bytes | str) -> Any:
    try:
        text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
        data = json.loads(text, parse_int=_bounded_int, parse_float=_finite_float, parse_constant=_reject_constant)
    except MalformedJSONError:
        raise
    except UnicodeDecodeError:
        raise MalformedJSONError("not valid UTF-8") from None
    except json.JSONDecodeError as exc:  # why: line and column only; the document is never quoted
        raise MalformedJSONError(f"invalid JSON at line {exc.lineno} column {exc.colno}") from None
    except RecursionError:
        raise MalformedJSONError(f"nested deeper than {MAX_JSON_DEPTH} levels") from None
    except (ValueError, OverflowError) as exc:
        raise MalformedJSONError(f"unreadable JSON ({type(exc).__name__})") from None
    if _json_depth_exceeds(data, MAX_JSON_DEPTH):
        raise MalformedJSONError(f"nested deeper than {MAX_JSON_DEPTH} levels")
    if _has_non_text_string(data):
        raise MalformedJSONError("a string is not valid Unicode (a lone surrogate escape)")
    return data
