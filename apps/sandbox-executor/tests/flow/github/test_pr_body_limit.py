from __future__ import annotations

import re

import pytest
from sandbox_executor.flow.github.pr_body_limit import (
    FILES_IN_SCOPE_HEADING,
    GITHUB_PR_BODY_LIMIT,
    file_list_within_body_limit,
)

TAIL = "\n## References\nNone\n\n## Plan & Validation Metadata\n- **Plan ID:** `P-1`\n- **Model:** `model-x`\n"
NOT_LISTED = re.compile(
    r"^- Not listed: (\d+) more files? \(the full list exceeds GitHub's pull request body limit\)\r?$", re.MULTILINE
)
LONG_BULLET = "- `" + "deeply/nested/" * 12 + "module.py`"


def _bullets(count: int) -> list[str]:
    return [f"- `src/package/module_{index:05d}.py`" for index in range(count)]


def _body(bullets: list[str], summary: str = "A change.", tail: str = TAIL) -> str:
    file_list = "\n".join([FILES_IN_SCOPE_HEADING, *bullets])
    return f"## Summary\n{summary}\n\n{file_list}\n{tail}"


def _body_of_bytes(size: int, bullets: list[str]) -> str:
    padding = size - len(_body(bullets, summary="").encode())
    return _body(bullets, summary="x" * padding)


def _listed_and_not_listed(body: str) -> tuple[list[str], int]:
    file_list = body.rpartition(FILES_IN_SCOPE_HEADING)[2].partition("\n\n")[0]
    *listed, last_line = file_list.strip("\n").split("\n")
    stated = NOT_LISTED.fullmatch(last_line)
    assert stated is not None, last_line
    return listed, int(stated[1])


def test_a_body_under_the_limit_is_returned_unchanged() -> None:
    body = _body(_bullets(3))

    assert file_list_within_body_limit(body) is body


def test_a_body_of_exactly_the_limit_is_returned_unchanged() -> None:
    body = _body_of_bytes(GITHUB_PR_BODY_LIMIT, _bullets(1500))

    assert len(body.encode()) == GITHUB_PR_BODY_LIMIT
    assert file_list_within_body_limit(body) is body


def test_a_body_one_byte_over_the_limit_loses_only_trailing_bullets() -> None:
    bullets = _bullets(1500)
    body = _body_of_bytes(GITHUB_PR_BODY_LIMIT + 1, bullets)

    bounded = file_list_within_body_limit(body)

    listed, not_listed = _listed_and_not_listed(bounded)
    assert len(bounded.encode()) <= GITHUB_PR_BODY_LIMIT
    assert listed == bullets[: len(listed)]
    assert 0 < len(listed) < len(bullets)
    assert not_listed == len(bullets) - len(listed)
    text_before_the_first_bullet = body[: body.index(bullets[0])]
    assert bounded.startswith(text_before_the_first_bullet + bullets[0])
    assert NOT_LISTED.split(bounded)[-1] == "\n" + TAIL


def test_a_shortened_list_is_as_full_as_the_limit_allows() -> None:
    bullets = _bullets(3000)

    bounded = file_list_within_body_limit(_body(bullets))

    listed, _ = _listed_and_not_listed(bounded)
    first_removed_bullet = bullets[len(listed)]
    assert len(bounded.encode()) <= GITHUB_PR_BODY_LIMIT
    assert len(bounded.encode()) + len(first_removed_bullet) + len("\n") > GITHUB_PR_BODY_LIMIT


@pytest.mark.parametrize("bytes_over", range(1, 80))
def test_a_body_just_over_the_limit_is_bounded_and_as_full_as_the_limit_allows(bytes_over: int) -> None:
    bullets = _bullets(1500)
    body = _body_of_bytes(GITHUB_PR_BODY_LIMIT + bytes_over, bullets)

    bounded = file_list_within_body_limit(body)

    listed, not_listed = _listed_and_not_listed(bounded)
    first_removed_bullet = bullets[len(listed)]
    assert listed == bullets[: len(listed)]
    assert not_listed == len(bullets) - len(listed)
    assert len(bounded.encode()) <= GITHUB_PR_BODY_LIMIT
    assert len(bounded.encode()) + len(first_removed_bullet) + len("\n") > GITHUB_PR_BODY_LIMIT


def test_one_removed_bullet_is_stated_in_the_singular() -> None:
    bullets = _bullets(1500)
    body = _body_of_bytes(GITHUB_PR_BODY_LIMIT + 1, [*bullets, LONG_BULLET])

    bounded = file_list_within_body_limit(body)

    assert _listed_and_not_listed(bounded) == (bullets, 1)
    assert "- Not listed: 1 more file (the full list exceeds GitHub's pull request body limit)\n" in bounded


def test_bounding_a_bounded_body_changes_nothing() -> None:
    bounded = file_list_within_body_limit(_body(_bullets(3000)))

    assert file_list_within_body_limit(bounded) == bounded


def test_a_shortened_body_that_grows_keeps_one_not_listed_line_with_the_summed_count() -> None:
    bullets = _bullets(3000)
    bounded = file_list_within_body_limit(_body(bullets))
    listed_before, _ = _listed_and_not_listed(bounded)
    grown = bounded.replace("A change.", "A change." + "y" * 500)

    bounded_again = file_list_within_body_limit(grown)

    listed, not_listed = _listed_and_not_listed(bounded_again)
    assert len(bounded_again.encode()) <= GITHUB_PR_BODY_LIMIT
    assert len(NOT_LISTED.findall(bounded_again)) == 1
    assert len(listed) < len(listed_before)
    assert listed == bullets[: len(listed)]
    assert len(listed) + not_listed == len(bullets)
    assert bounded_again.endswith("\n" + TAIL)


def test_an_oversized_body_without_the_heading_is_returned_unchanged() -> None:
    body = "## Summary\n" + "\n".join(_bullets(3000)) + TAIL

    assert file_list_within_body_limit(body) is body


def test_an_oversized_body_whose_heading_is_followed_by_a_blank_line_is_returned_unchanged() -> None:
    body = f"{FILES_IN_SCOPE_HEADING}\n\n" + "\n".join(_bullets(3000)) + TAIL

    assert file_list_within_body_limit(body) is body


def test_only_the_last_list_is_shortened_when_a_description_quotes_the_heading() -> None:
    quoted_list = f"{FILES_IN_SCOPE_HEADING}\n- `quoted/one.py`\n- `quoted/two.py`"
    bullets = _bullets(3000)

    bounded = file_list_within_body_limit(_body(bullets, summary=quoted_list))

    listed, not_listed = _listed_and_not_listed(bounded)
    assert len(bounded.encode()) <= GITHUB_PR_BODY_LIMIT
    assert f"## Summary\n{quoted_list}\n\n{FILES_IN_SCOPE_HEADING}\n{bullets[0]}\n" in bounded
    assert len(NOT_LISTED.findall(bounded)) == 1
    assert len(listed) + not_listed == len(bullets)


def test_a_crlf_body_keeps_crlf_on_every_line_and_its_tail() -> None:
    bullets = _bullets(3000)
    body = _body(bullets).replace("\n", "\r\n")

    bounded = file_list_within_body_limit(body)

    assert len(bounded.encode()) <= GITHUB_PR_BODY_LIMIT
    assert bounded.count("\r\n") == bounded.count("\n") == bounded.count("\r")
    assert bounded.endswith("\r\n" + TAIL.replace("\n", "\r\n"))
    listed, not_listed = _listed_and_not_listed(bounded.replace("\r\n", "\n"))
    assert listed == bullets[: len(listed)]
    assert len(listed) + not_listed == len(bullets)
    assert f"{bullets[len(listed) - 1]}\r\n- Not listed: {not_listed} more files (" in bounded


def test_text_outside_the_list_above_the_limit_leaves_only_the_not_listed_line() -> None:
    bullets = _bullets(5)
    oversized_summary = "x" * (GITHUB_PR_BODY_LIMIT + 1)
    body = _body(bullets, summary=oversized_summary)

    bounded = file_list_within_body_limit(body)

    not_listed_line = "- Not listed: 5 more files (the full list exceeds GitHub's pull request body limit)"
    assert bounded == body.replace("\n".join(bullets), not_listed_line)
    assert len(bounded.encode()) > GITHUB_PR_BODY_LIMIT
    assert file_list_within_body_limit(bounded) == bounded


def test_a_lone_surrogate_does_not_raise_and_is_kept() -> None:
    bounded = file_list_within_body_limit(_body(_bullets(3000), summary="lone \ud800 surrogate"))

    assert "## Summary\nlone \ud800 surrogate\n" in bounded
    assert len(bounded.encode("utf-8", "surrogatepass")) <= GITHUB_PR_BODY_LIMIT


def test_a_not_listed_line_with_an_absurd_count_is_removed_like_any_bullet() -> None:
    absurd_line = "- Not listed: " + "9" * 5000 + " more files (the full list exceeds GitHub's pull request body limit)"
    bullets = _bullets(3000)

    bounded = file_list_within_body_limit(_body([*bullets, absurd_line]))

    listed, not_listed = _listed_and_not_listed(bounded)
    assert len(bounded.encode()) <= GITHUB_PR_BODY_LIMIT
    assert listed == bullets[: len(listed)]
    assert not_listed == len(bullets) + 1 - len(listed)


def test_a_non_ascii_body_is_bounded_by_its_encoded_bytes() -> None:
    non_ascii_summary = "é😀" * 10_000
    body = _body(_bullets(1000), summary=non_ascii_summary)
    assert len(body) < GITHUB_PR_BODY_LIMIT < len(body.encode())

    bounded = file_list_within_body_limit(body)

    listed, not_listed = _listed_and_not_listed(bounded)
    assert len(bounded.encode()) <= GITHUB_PR_BODY_LIMIT
    assert f"## Summary\n{non_ascii_summary}\n\n{FILES_IN_SCOPE_HEADING}\n" in bounded
    assert len(listed) + not_listed == 1000
    assert bounded.endswith("\n" + TAIL)
