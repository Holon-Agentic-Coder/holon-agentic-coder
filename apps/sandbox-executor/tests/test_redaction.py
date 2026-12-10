"""Tests for the shared redaction module and its re-export from the executor entrypoint."""

from uuid import uuid4

import pytest
from sandbox_executor import redaction, url_authority
from sandbox_executor.entrypoint import executor
from sandbox_executor.redaction import (
    COMMAND_ECHO_ENV_NAMES,
    REDACTION_MARKER,
    is_secret_env_name,
    redact_agent_secrets,
    redact_command,
    redact_env_literals,
    redact_url_value,
)

from tests.leak_assertions import (
    CREDENTIAL_FREE_URLS,
    assert_no_fragment,
    make_gh_probe,
    make_probe,
    make_url_probe,
    url_userinfo_cases,
)

REPO = "github.com/myorg/myrepo.git"
BRANCH = "I-1792762862-x/_"


@pytest.fixture
def gh_probe(monkeypatch: pytest.MonkeyPatch) -> str:
    sample = make_gh_probe()
    for name in ("GITHUB_TOKEN", "GH_TOKEN", "HOLON_AGENT_KEY", "HOLON_MITM_WEB_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GITHUB_TOKEN", sample)
    return sample


@pytest.mark.parametrize(
    "name",
    [
        "_MAX_REDACT_INPUT_LEN",
        "_PROVIDER_TOKEN_RE",
        "SECRET_FLAGS",
        "_is_secret_flag",
        "redact_text",
        "redact_args",
        "redact_env_literals",
        "redact_agent_secrets",
    ],
)
def test_executor_reexports_the_shared_redactors(name: str) -> None:
    assert getattr(executor, name) is getattr(redaction, name)


def test_git_and_flow_use_the_shared_redactor() -> None:
    from sandbox_executor import flow, git

    assert git.redact_command is redaction.redact_command
    assert git.redact_agent_secrets is redaction.redact_agent_secrets
    assert flow.redact_agent_secrets is redaction.redact_agent_secrets


def test_executor_run_cmd_echo_masks_a_bare_token_and_env_literal(
    gh_probe: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`run_cmd` echoes through the canonical command redactor, not `redact_args` alone."""
    # Neutral name and construction keep CodeQL from tainting `run_cmd`'s masked echo from this test value.
    web_value = "mitmweb-" + uuid4().hex
    monkeypatch.setenv("HOLON_MITM_WEB_PASSWORD", web_value)
    leaky = f"{gh_probe} {web_value}"

    def fake_run(*args, **kwargs):
        return executor.subprocess.CompletedProcess(args[0], 1, stdout=f"out {gh_probe}", stderr=f"err {gh_probe}")

    monkeypatch.setattr(executor.subprocess, "run", fake_run)
    with pytest.raises(executor.subprocess.CalledProcessError) as excinfo:
        executor.run_cmd(["gh", "api", "-H", f"x: {gh_probe}", "--set", web_value, "--branch", BRANCH])

    captured = capsys.readouterr()
    for text in (captured.out, captured.err, " ".join(excinfo.value.cmd)):
        for value in leaky.split():
            assert_no_fragment(text, value)
    assert f"--branch {BRANCH}" in captured.out


def test_run_git_failure_masks_a_bare_token(gh_probe: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from sandbox_executor import git

    def fake_run(cmd, **kwargs):
        return git.subprocess.CompletedProcess(cmd, 128, stdout="", stderr=f"fatal: bad credential {gh_probe}")

    monkeypatch.setattr(git.subprocess, "run", fake_run)
    with pytest.raises(RuntimeError) as excinfo:
        git.run_git(["-c", f"http.extraHeader=x: {gh_probe}", "fetch"], check=True)

    assert_no_fragment(str(excinfo.value), gh_probe)
    assert "fetch" in str(excinfo.value)


def test_redact_command_masks_anthropic_keys_in_inline_agent_settings() -> None:
    provider_sample = "sk-" + "ant-" + make_probe("anthropic")
    settings = '{"apiKey":"' + provider_sample + '"}'
    for line in (
        redact_command(["claude", "--settings", settings]),
        redact_command(["docker", "run", "-e", f"HOLON_AGENT_SETTINGS={settings}"]),
        redact_command(["echo", f"bare {provider_sample}"]),
    ):
        assert_no_fragment(line, provider_sample)


def test_agent_secret_redaction_matches_golden_output(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pins `redact_agent_secrets` to the exact output captured from main before the module move."""
    for name in ("GH_TOKEN", "HOLON_AGENT_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GITHUB_TOKEN", "literal-" + "Q7" * 6)
    fake = "ghp_" + "Z9" * 18
    corpus = "\n".join(
        [
            "clone https://x-access-token:" + fake + "@github.com/myorg/myrepo.git --branch I-1-x/_",
            "token was: " + fake,
            'api_key: "abc123" sort_key=keep cache_key=keep',
            "Authorization: Bearer abc.def.ghi",
            "http://127.0.0.1:8081/?token=" + "w" * 12 + "&page=2",
            "env value " + "literal-" + "Q7" * 6 + " end",
            "github_pat_" + "A1" * 12 + " glpat-" + "b2" * 6,
        ]
    )
    golden = (
        "clone https://*******@github.com/myorg/myrepo.git --branch I-1-x/_\n"
        "token was: *******\n"
        'api_key: "*******" sort_key=keep cache_key=keep\n'
        "Authorization: Bearer *******\n"
        "http://127.0.0.1:8081/?token=*******&page=2\n"
        "env value ******* end\n"
        "******* *******"
    )
    assert redact_agent_secrets(corpus) == golden


def test_redact_env_literals_default_names_are_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    pw_sample = make_probe("mitmweb")
    monkeypatch.setenv("HOLON_MITM_WEB_PASSWORD", pw_sample)
    # The ledger path keeps its original three names; the dashboard password is a command-echo addition.
    assert redact_env_literals(f"pw {pw_sample}") == f"pw {pw_sample}"
    assert redact_env_literals(f"pw {pw_sample}", names=COMMAND_ECHO_ENV_NAMES) == f"pw {REDACTION_MARKER}"


@pytest.mark.parametrize(
    "build_arg",
    [
        lambda t: f"GITHUB_TOKEN={t}",
        lambda t: f"GH_TOKEN={t}",
        lambda t: f"REMOTE_URL=https://x-access-token:{t}@{REPO}",
        lambda t: f"http://127.0.0.1:8081/?token={t}",
        lambda t: f"SOME_UNRECOGNISED_NAME={t}",
        lambda t: t,
    ],
    ids=["github-token", "gh-token", "repo-url-userinfo", "mitmweb-query-token", "unrecognised-key", "bare"],
)
def test_redact_command_masks_every_token_form(gh_probe: str, build_arg) -> None:
    line = redact_command(["docker", "run", "-e", build_arg(gh_probe), "--branch", BRANCH])
    assert_no_fragment(line, gh_probe)
    assert REDACTION_MARKER in line
    assert line.startswith("docker run -e ")
    assert line.endswith(f"--branch {BRANCH}")


def test_redact_command_masks_the_mitmweb_password(monkeypatch: pytest.MonkeyPatch) -> None:
    pw_sample = make_probe("mitmweb")
    monkeypatch.setenv("HOLON_MITM_WEB_PASSWORD", pw_sample)
    line = redact_command(["docker", "run", "-e", f"HOLON_MITM_WEB_PASSWORD={pw_sample}", "--set", pw_sample])
    assert_no_fragment(line, pw_sample)


def test_redact_command_keeps_repository_and_branch_readable(gh_probe: str) -> None:
    argv = [
        "git",
        "clone",
        "--branch",
        BRANCH,
        "--single-branch",
        "--depth",
        "1",
        f"https://x-access-token:{gh_probe}@{REPO}",
        ".",
    ]
    assert redact_command(argv) == (
        f"git clone --branch {BRANCH} --single-branch --depth 1 https://{REDACTION_MARKER}@{REPO} ."
    )


def test_redact_command_does_not_mask_a_branch_named_after_a_secret_word() -> None:
    argv = ["git", "clone", "--branch", "token-rotation/_", "--single-branch"]
    assert redact_command(argv) == "git clone --branch token-rotation/_ --single-branch"


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("GITHUB_TOKEN", True),
        ("GH_TOKEN", True),
        ("HOLON_AGENT_KEY", True),
        ("HOLON_MITM_WEB_PASSWORD", True),
        ("HOLON_CUSTOM_SECRET", True),
        ("HOLON_API_KEY", True),
        ("HOLON_ROLE", False),
        ("HOLON_AGENT_PROVIDER", False),
        ("HOLON_PASSIVE_MONITORING", False),
        ("HTTPS_PROXY", False),
        ("ANTHROPIC_API_KEY", True),
        ("CLAUDE_CODE_OAUTH_TOKEN", True),
        ("HOLON_DB_PASSWD", True),
        # Settings are classified by the shape of their value, never by name alone.
        ("HOLON_AGENT_SETTINGS", False),
        ("GIT_CONFIG_KEY_1", False),
        ("GIT_CONFIG_COUNT", False),
    ],
)
def test_is_secret_env_name(name: str, expected: bool) -> None:
    assert is_secret_env_name(name) is expected


def test_redact_command_catches_a_key_and_value_split_across_arguments() -> None:
    """The joined-line pass masks a `password:` key whose value arrives as the next argument."""
    probe = make_probe("s")
    line = redact_command(["mysql", "--host", "db.internal", "password:", probe])
    assert_no_fragment(line, probe)
    assert line.startswith("mysql --host db.internal password:")


def test_camel_case_api_key_json_is_masked_everywhere() -> None:
    probe = make_probe("k")
    settings = '{"apiKey":"' + probe + '"}'
    for line in (redaction.redact_text(settings), redact_agent_secrets(settings), redact_command(["-e", settings])):
        assert_no_fragment(line, probe)
        assert "apiKey" in line


def test_high_entropy_blob_without_a_provider_prefix_is_not_masked() -> None:
    """The provider sweep is a closed list of literal prefixes, not a generic high-entropy rule."""
    blob = (uuid4().hex + uuid4().hex).upper() + "+/=="
    line = f"layer digest {blob} ok"
    assert redact_agent_secrets(line) == line
    assert redact_command(["echo", blob]) == f"echo {blob}"


# Outputs captured from `redact_text` on main before the move (506b4fb). Only `sk-ant-`, `apikey` and
# password-bearing userinfo outside `http(s)://` were added to the pattern set, so text without them
# must redact byte for byte as it did there.
_MAIN_REDACT_TEXT_GOLDEN = [
    ("token: abc123def", "token: *******"),
    ('api_key: "abc123"', 'api_key: "*******"'),
    ("clone https://user:pw@example.com/r.git", "clone https://*******@example.com/r.git"),
    ("sort_key=keep cache_key=keep", "sort_key=keep cache_key=keep"),
    ("http://127.0.0.1:8081/?token=xyz&page=2", "http://127.0.0.1:8081/?token=*******&page=2"),
    ("Authorization: Bearer abc.def.ghi", "Authorization: Bearer *******"),
    ("no secrets here at all", "no secrets here at all"),
    ('client_secret = "s3"\npassword:\n  hunter2', 'client_secret = "*******"\npassword:\n  *******'),
    ("db_password=abc&x=1", "db_password=*******&x=1"),
    ("--auth-token=abc", "--auth-token=*******"),
]


@pytest.mark.parametrize(("line", "expected"), _MAIN_REDACT_TEXT_GOLDEN)
def test_redact_text_matches_main_on_ledger_inputs(line: str, expected: str) -> None:
    assert redaction.redact_text(line) == expected


@pytest.mark.parametrize("offset", [235, 240, 245, 250])
def test_executor_run_cmd_redacts_before_the_250_character_clamp(
    offset: int, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A provider value straddling the per-argument clamp leaves no 8-character fragment behind."""
    probe = make_gh_probe()
    long_arg = "x" * offset + probe + "y" * 40

    def fake_run(*args, **kwargs):
        return executor.subprocess.CompletedProcess(args[0], 2, stdout="", stderr="")

    monkeypatch.setattr(executor.subprocess, "run", fake_run)
    with pytest.raises(executor.subprocess.CalledProcessError) as excinfo:
        executor.run_cmd(["tool", long_arg, "--branch", BRANCH])

    captured = capsys.readouterr()
    for text in (captured.out, captured.err, " ".join(excinfo.value.cmd)):
        assert_no_fragment(text, probe)
    assert f"--branch {BRANCH}" in captured.out


# Proxy URL forms whose userinfo password must be masked, beyond `http(s)://`.
_PROXY_URL_FORMS = [
    pytest.param("alice:{v}@proxy.corp:8080", id="schemeless"),
    pytest.param("alice:{v}@", id="schemeless-no-host"),
    pytest.param("socks5://alice:{v}@proxy:1080", id="socks5"),
    pytest.param("socks5h://alice:{v}@", id="socks5-no-host"),
    pytest.param("http://alice:{v}@proxy:3128", id="http"),
    pytest.param("https://alice:{v}@proxy:3128", id="https"),
]


@pytest.mark.parametrize("form", _PROXY_URL_FORMS)
def test_redact_url_value_masks_a_proxy_password_in_any_form(form: str) -> None:
    sample = make_probe()
    shown = redact_url_value(form.format(v=sample))
    assert_no_fragment(shown, sample)
    assert REDACTION_MARKER in shown


@pytest.mark.parametrize("form", _PROXY_URL_FORMS)
@pytest.mark.parametrize("name", ["HOLON_PROXY_URL", "HTTP_PROXY", "https_proxy", "ALL_PROXY"])
def test_redact_command_masks_a_proxy_password_assigned_to_a_url_variable(name: str, form: str) -> None:
    sample = make_probe()
    shown = redact_command(["docker", "run", "-e", f"{name}={form.format(v=sample)}", "img"])
    assert_no_fragment(shown, sample)
    assert f"{name}=" in shown


def test_redact_command_keeps_proxy_host_and_port_readable() -> None:
    sample = make_probe()
    assert redact_command([f"HTTP_PROXY=alice:{sample}@proxy.corp:8080"]) == "HTTP_PROXY=*******@proxy.corp:8080"
    assert redact_command([f"socks5://alice:{sample}@proxy:1080"]) == "socks5://*******@proxy:1080"


@pytest.mark.parametrize(
    "line",
    [
        "ssh://git@github.com/myorg/myrepo.git",
        "git@github.com:myorg/myrepo.git",
        "contact alice@example.com for access",
        "pulled python:3.13@sha256:0123abcd",
        "HOLON_PROXY_URL=proxy.corp:8080",
        "HTTP_PROXY=http://proxy.corp:8080",
    ],
)
def test_userinfo_without_a_password_is_not_masked(line: str) -> None:
    assert redaction.redact_text(line) == line
    assert redact_command([line]) == line


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("proxy.corp:8080", False),
        ("http://proxy.corp:8080", False),
        ("ssh://git@github.com/myorg/myrepo.git", False),
        ("alice:{v}@proxy.corp:8080", True),
        ("socks5://alice:{v}@proxy:1080", True),
    ],
)
def test_carries_url_password(value: str, expected: bool) -> None:
    assert redaction.carries_url_password(value.format(v=make_probe())) is expected


def _delimited_probe() -> str:
    """A runtime-built password holding a raw `/`, `?` and `#`, the characters that end an authority."""
    return make_probe("a") + "/" + make_probe("b") + "?" + make_probe("c") + "#" + make_probe("d")


_URL_USERINFO_CASES = [pytest.param(form, seps, id=case_id) for case_id, form, seps in url_userinfo_cases()]


@pytest.mark.parametrize(("form", "separators"), _URL_USERINFO_CASES)
@pytest.mark.parametrize("name", ["HOLON_PROXY_URL", "HOLON_LOCAL_BASE_URL", "HTTP_PROXY"])
def test_url_userinfo_is_masked_and_carried_in_every_shape(name: str, form: str, separators: tuple[str, ...]) -> None:
    """Every scheme / `//` / path / password shape: the echo and the warning are masked, env-file routing fires."""
    value, parts = make_url_probe(form, separators)
    shown = redact_command(["docker", "run", "-e", f"{name}={value}", "img"])
    warning = redact_url_value(value)
    for part in parts:
        assert_no_fragment(shown, part)
        assert_no_fragment(warning, part)
    assert "@proxy" in shown and "@proxy" in warning
    assert redaction.carries_url_password(value) is True


@pytest.mark.parametrize("value", CREDENTIAL_FREE_URLS)
@pytest.mark.parametrize("name", ["HOLON_PROXY_URL", "HOLON_LOCAL_BASE_URL", "HTTP_PROXY"])
def test_credential_free_url_is_byte_identical(name: str, value: str) -> None:
    item = f"{name}={value}"
    assert redaction.redact_text(item) == item
    assert redact_command([item]) == item
    assert redact_url_value(value) == value
    assert redaction.carries_url_password(value) is False


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("http://proxy:3128", True),
        ("socks5h://alice:pw@proxy", True),
        ("//proxy:1080", True),
        ("alice:pw@proxy.corp:8080//v1", False),
        ("alice:a//b@proxy.corp:8080", False),
        ("proxy.corp:8080//v1", False),
        ("a//b", False),
    ],
)
def test_starts_with_url_authority_anchors_on_the_start(value: str, expected: bool) -> None:
    """A `//` later in the value (path or password) does not make a schemeless value an authority."""
    assert url_authority.starts_with_url_authority(value) is expected


@pytest.mark.parametrize(
    "line",
    [
        "https://github.com/myorg/myrepo/blob/main/a@b.md",
        "https://proxy.corp:8080/path@segment",
        "ssh://git@github.com/myorg/myrepo.git",
        "HOLON_PROXY_URL=proxy.corp:8080/x@y",
    ],
)
def test_at_sign_outside_the_userinfo_is_not_masked(line: str) -> None:
    assert redaction.redact_text(line) == line
    assert redaction.carries_url_password(line.split("=", 1)[-1]) is False


def test_redactor_masks_the_userinfo_of_a_delimited_password() -> None:
    """The redactor masks a password containing delimiters."""
    sample = _delimited_probe()
    url = f"https://alice:{sample}@{REPO}"
    assert redaction.redact_text(url) == f"https://{REDACTION_MARKER}@{REPO}"
    assert redaction.carries_url_password(url) is True


@pytest.mark.parametrize("secret_bearing", [True, False], ids=["secret_bearing", "plain"])
def test_redact_command_replaces_the_whole_settings_value_in_every_form(secret_bearing) -> None:
    value = "sk-" + "ant-" + "oat01-" + make_probe("settings") if secret_bearing else "/work/conf.json"
    blob = '{"env":{"CLAUDE_CODE_OAUTH_TOKEN":"' + value + '"}}' if secret_bearing else value
    for argv in (
        ["claude", "--settings", blob, "-p", "go"],
        ["claude", f"--settings={blob}", "-p", "go"],
        ["sh", "-c", f"exec claude --settings '{blob}' -p go"],
    ):
        line = redact_command(argv)
        assert "<redacted>" in line
        assert_no_fragment(line, value)
        assert "CLAUDE_CODE_OAUTH_TOKEN" not in line
    assert redact_command(["claude", "--settings", blob, "-p", "go"]) == "claude --settings <redacted> -p go"


def test_redact_command_settings_value_with_escaped_quotes_leaks_no_tail() -> None:
    secret = make_probe("escaped")
    script = 'exec claude --settings "{\\"env\\":{\\"K\\":\\"' + secret + '\\"}}" -p go'
    line = redact_command(["sh", "-c", script])
    assert_no_fragment(line, secret)
    assert line.endswith("--settings <redacted> -p go")


def test_claude_credential_variable_values_are_swept_from_echoes(monkeypatch) -> None:
    for name in ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY"):
        value = make_probe("cred")
        monkeypatch.setenv(name, value)
        assert_no_fragment(redact_command(["echo", f"value {value}"]), value)
        assert redaction.is_secret_env_name(name)


def test_redact_then_truncate_masks_a_token_straddling_the_cut() -> None:
    probe = make_gh_probe() + "0" * 4
    text = "e" * 490 + probe + " tail"

    bounded = redaction.redact_then_truncate(text, 500)

    assert bounded is not None and len(bounded) <= 500
    assert bounded.endswith(redaction.TRUNCATION_MARKER)
    assert_no_fragment(bounded, probe[3:])
    # The old order: a cut prefix is too short for the provider sweep and leaks a fragment.
    assert probe[:10] in redaction.redact_text(text[:500])


def test_redact_then_truncate_keeps_short_text_and_maps_empty_to_none() -> None:
    assert redaction.redact_then_truncate("plain failure", 500) == "plain failure"
    assert redaction.redact_then_truncate("", 500) is None
    assert redaction.redact_then_truncate(None, 500) is None


@pytest.mark.parametrize("name", ["GITHUB_TOKEN", "HOLON_AGENT_SETTINGS"])
def test_redact_agent_secrets_masks_literal_env_values(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    value = make_probe(name.lower())
    monkeypatch.setenv(name, value)

    masked = redact_agent_secrets(f"agent said: {value} and stopped")

    assert_no_fragment(masked, value)
    assert "agent said:" in masked


def test_holon_agent_settings_stays_out_of_the_command_echo_names() -> None:
    assert "HOLON_AGENT_SETTINGS" in redaction.DEFAULT_ENV_LITERAL_NAMES
    assert "HOLON_AGENT_SETTINGS" not in COMMAND_ECHO_ENV_NAMES


@pytest.mark.parametrize(
    "template",
    [
        "-c https://alice:{a}@host --api-key={b}",
        "--foo password:{a} --token={b}",
        "--foo https://alice:{a}@host --token",
    ],
)
def test_redact_command_single_arg_with_secret_flag_suffix_does_not_leak_prefix(template: str) -> None:
    """A compound single argument whose prefix before `=` ends with a secret-flag suffix is still redacted."""
    secret_a = make_probe("a")
    secret_b = make_probe("b")
    arg = template.format(a=secret_a, b=secret_b)

    for output in (redact_command([arg]), " ".join(redaction.redact_args([arg]))):
        assert_no_fragment(output, secret_a)
        if "{b}" in template:
            assert_no_fragment(output, secret_b)
        assert REDACTION_MARKER in output


@pytest.mark.parametrize(
    "line",
    [
        "an 'event' key: 'init', 'step_update'",
        "the 'type' key: 'step_update'",
    ],
)
def test_bare_key_single_quoted_prose_token_is_not_masked(line: str) -> None:
    assert redaction.redact_text(line) == line
    assert redact_agent_secrets(line) == line
    assert redact_command(["echo", line]) == f"echo {line}"


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("api_key: 'init'", f"api_key: '{REDACTION_MARKER}'"),
        ("secret: 'init'", f"secret: '{REDACTION_MARKER}'"),
        ("token: 'init'", f"token: '{REDACTION_MARKER}'"),
        ("password: 'init'", f"password: '{REDACTION_MARKER}'"),
        ("key=sk-12345678", f"key={REDACTION_MARKER}"),
        ("key='init'", f"key='{REDACTION_MARKER}'"),
        ("key=val", f"key={REDACTION_MARKER}"),
        ("\"key\": 'init'", f"\"key\": '{REDACTION_MARKER}'"),
        ("'key': 'init'", f"'key': '{REDACTION_MARKER}'"),
        ("KEY: 'init'", f"KEY: '{REDACTION_MARKER}'"),
        ('key: "init"', f'key: "{REDACTION_MARKER}"'),
        ("key: synthetic_val", f"key: {REDACTION_MARKER}"),
        ("key: 'sk-abc12345'", f"key: '{REDACTION_MARKER}'"),
        ("key: 'Zq8vN3pLx7Tq2Wm9Rk4'", f"key: '{REDACTION_MARKER}'"),
        ("key: '" + "a" * 25 + "'", f"key: '{REDACTION_MARKER}'"),
        ("key:\n  'init'", f"key:\n  '{REDACTION_MARKER}'"),
    ],
)
def test_real_key_and_secret_assignments_remain_masked(line: str, expected: str) -> None:
    assert redaction.redact_text(line) == expected
    assert redact_agent_secrets(line) == expected


@pytest.mark.parametrize(("prefix", "body"), [("ghp_", "abcdefgh"), ("sk_live_", "abcdefgh")])
def test_bare_key_single_quoted_lowercase_provider_token_remains_masked(prefix: str, body: str) -> None:
    provider_token = prefix + body
    line = f"key: '{provider_token}'"
    for masked in (redaction.redact_text(line), redact_agent_secrets(line), redact_command(["echo", line])):
        assert_no_fragment(masked, provider_token)
        assert f"key: '{REDACTION_MARKER}'" in masked


@pytest.mark.parametrize(
    "spec",
    [
        "/tmp/holon-pi-agent-abc12pwd:/home/holon/.holon-pi-agent:rw",
        "/tmp/pytest-of-holon/holon-pi-agent-abc12auth:/home/holon/.holon-pi-agent:rw",
        "/tmp/key:/home/holon/.holon-pi-agent:rw",
        "/tmp/holon-auth-key:/home/holon/.holon-pi-agent:rw",
        "/tmp/holon-pi-agent-abc12token:/home/holon/.holon-pi-agent:rw",
        "/tmp/holon-pi-agent-abc12_pat:/home/holon/.holon-pi-agent:rw",
        "/tmp/holon-pi-agent-abc12-pat:/home/holon/.holon-pi-agent:rw",
        "holon-pi-agent-abc12pwd:/home/holon/.holon-pi-agent:rw",
    ],
)
def test_docker_bind_mount_paths_ending_in_secret_keywords_are_not_masked(spec: str) -> None:
    assert redaction.redact_text(spec) == spec
    assert redact_agent_secrets(spec) == spec
    assert redact_command(["docker", "run", "-v", spec, "img"]) == f"docker run -v {spec} img"


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("password: /tmp/secret", f"password: {REDACTION_MARKER}"),
        ("token: /opt/val", f"token: {REDACTION_MARKER}"),
        ("password=/tmp/secret", f"password={REDACTION_MARKER}"),
        ("KEY=/tmp/secret", f"KEY={REDACTION_MARKER}"),
        ('"password": "/tmp/secret"', f'"password": "{REDACTION_MARKER}"'),
        ("password:\n  /tmp/secret", f"password:\n  {REDACTION_MARKER}"),
        ("token:/" + "ghp_" + "abcdefgh", f"token:{REDACTION_MARKER}"),
    ],
)
def test_secret_assignments_with_slash_values_remain_masked(line: str, expected: str) -> None:
    assert redaction.redact_text(line) == expected
    assert redact_agent_secrets(line) == expected
