import os
from collections.abc import Iterable
from uuid import uuid4

FRAGMENT_LEN = 8


def make_gh_probe(prefix: str = "gh" + "p_") -> str:
    return prefix + uuid4().hex


def make_probe(label: str = "v") -> str:
    return label[:1] + uuid4().hex


def fragments(value: str, length: int = FRAGMENT_LEN) -> set[str]:
    return {value[i : i + length] for i in range(len(value) - length + 1)}


def assert_no_fragment(text: str, value: str, length: int = FRAGMENT_LEN) -> None:
    for fragment in fragments(value, length):
        offset = text.find(fragment)
        assert offset == -1, f"a {length}-character fragment of a probe value leaked at offset {offset}"


def assert_no_leak(value: str, *haystacks: str | Iterable[str] | os.PathLike, length: int = FRAGMENT_LEN) -> None:
    for index, haystack in enumerate(haystacks):
        if isinstance(haystack, os.PathLike):
            with open(haystack, encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        elif isinstance(haystack, str):
            text = haystack
        else:
            text = " ".join(str(item) for item in haystack)
        try:
            assert_no_fragment(text, value, length)
        except AssertionError as exc:
            raise AssertionError(f"haystack #{index}: {exc}") from None


def assert_names_repo(text: str, repo_path: str, branch: str | None = None) -> None:
    assert repo_path in text, "the redacted output no longer names the repository"
    if branch is not None:
        assert branch in text, "the redacted output no longer names the branch"


URL_PASSWORD_FORMS: dict[str, str] = {
    "schemeless": "alice:{v}@proxy.corp:8080",
    "schemeless-path": "alice:{v}@proxy.corp:8080/v1",
    "schemeless-double-slash-path": "alice:{v}@proxy.corp:8080//v1",
    "scheme-relative": "//alice:{v}@proxy:1080",
    "scheme-relative-double-slash-path": "//alice:{v}@proxy:1080//v1",
    "http": "http://alice:{v}@proxy:3128",
    "https-double-slash-path": "https://alice:{v}@proxy:3128//v1",
    "socks5": "socks5://alice:{v}@proxy:1080",
}

URL_PASSWORD_SEPARATORS: dict[str, tuple[str, ...]] = {
    "plain": (),
    "slash": ("/",),
    "query": ("?",),
    "fragment": ("#",),
    "at": ("@",),
    "colon": (":",),
    "double-slash": ("//",),
    "all": ("/", "?", "#", "//", ":", "@"),
}

URL_TOKEN_FORMS: dict[str, str] = {
    "token-https": "https://{v}@proxy:3128",
    "token-http-double-slash-path": "http://{v}@proxy:3128//v1",
}

CREDENTIAL_FREE_URLS: tuple[str, ...] = (
    "proxy.corp:8080",
    "proxy.corp:8080//v1",
    "proxy.corp:8080/x@y",
    "proxy.corp:8080//a@b",
    "//proxy:1080//v1",
    "http://proxy.corp:8080//v1",
    "https://github.com/myorg/myrepo/blob/main/a@b.md",
    "ssh://git@github.com/myorg/myrepo.git",
    "[::1]:8080",
    "host:8080/p?q=1#f",
)


def url_userinfo_cases() -> list[tuple[str, str, tuple[str, ...]]]:
    cases = [
        (f"{form_id}-{shape_id}", form, seps)
        for form_id, form in URL_PASSWORD_FORMS.items()
        for shape_id, seps in URL_PASSWORD_SEPARATORS.items()
    ]
    cases.extend((form_id, form, ()) for form_id, form in URL_TOKEN_FORMS.items())
    return cases


def make_url_probe(form: str, separators: tuple[str, ...]) -> tuple[str, list[str]]:
    parts = [make_probe(chr(ord("a") + i)) for i in range(len(separators) + 1)]
    sample = parts[0] + "".join(sep + part for sep, part in zip(separators, parts[1:], strict=True))
    return form.format(v=sample), parts
