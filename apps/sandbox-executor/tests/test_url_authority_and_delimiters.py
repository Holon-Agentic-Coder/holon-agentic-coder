import argparse
import contextlib
import io
import itertools
import json
import os
import random
import re
import shutil
import subprocess
import tempfile
from collections.abc import Iterator

import pytest
from sandbox_executor import cli, doctor_setup, local_llm, local_llm_health, preflight_probe_cmd
from sandbox_executor.cli import doctor as cli_doctor
from sandbox_executor.launcher import env_files

from tests import seeded_secrets
from tests.fast_home import fast_home
from tests.test_url_credential_redaction import (
    _LETTERS,
    _LOCAL_ENV,
    FRAGMENT_LEN,
    HOSTS,
    INVALID_VALUE_ENV,
    INVALID_VALUE_HOST_FIELDS,
    MATRIX_SIZE,
    SUFFIXES,
    _captured,
    _credential_shapes,
    _digit_head,
    _DockerRecorder,
    _drawn,
    _invalid_value_case,
    _invalid_value_cases,
    _invalid_value_doctor,
    _isolate_invalid_value_process,
    _leaks,
    _patch_docker_host,
    _patched_env,
)
from tests.url_redaction_matrix import DOCTOR_ARGS, probe_stand_in


@pytest.mark.parametrize(
    ("form", "expected"),
    [
        ("http://alice:{c}@192.168.2.13:8081/v1", "192.168.2.13:8081"),
        ("https://{c}@proxy.corp:3128//v1", "proxy.corp:3128"),
        ("alice:{c}@proxy.corp:8080", "proxy.corp:8080"),
        ("socks5://alice:{c}@[::1]:1080", "[::1]:1080"),
        ("http://localhost:8081/v1", "localhost:8081"),
    ],
)
def test_unambiguous_host_is_still_shown(form, expected):
    from sandbox_executor.url_authority import trusted_url_authority

    rng = seeded_secrets.generator(f"url-redaction:unambiguous:{form}")
    assert trusted_url_authority(form.format(c=_drawn(rng))) == expected, seeded_secrets.seed_note()


@pytest.mark.parametrize(
    "form",
    [
        "http://alice:{d}/{c}@localhost:8081/v1",
        "//{d}?{c}@proxy:3128",
        "http://localhost:8081/v1?q={c}@x",
        "http://alice:{c}@localhost:99999",
        "http://alice:{c}@local%68ost:8081",
        "http://alice:{c}@:8081",
        # why: urlsplit reads `alice` as the host here, so the two readings disagree
        "http://alice:{c}//x@proxy.corp",
    ],
)
def test_ambiguous_or_invalid_host_is_withheld(form):
    from sandbox_executor.url_authority import trusted_url_authority

    rng = seeded_secrets.generator(f"url-redaction:ambiguous:{form}")
    assert trusted_url_authority(form.format(c=_drawn(rng), d=_digit_head(rng, 4))) is None, seeded_secrets.seed_note()


LONGEST_HOST = "a." * 126 + "a"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("proxy.example", "proxy.example"),
        ("proxy.example:3128", "proxy.example:3128"),
        ("127.0.0.1:3128", "127.0.0.1:3128"),
        ("http://PROXY.Example:8080", "proxy.example:8080"),
        ("PROXY.EXAMPLE.", "proxy.example."),
        ("http://proxy.example:8080/v1?q=1", "proxy.example:8080"),
        ("http://proxy.example:65535", "proxy.example:65535"),
        ("http://proxy.example:", "proxy.example:"),
        ("[::1]", "[::1]"),
        ("[::1]:3128", "[::1]:3128"),
        ("http://[::1]:3128/x", "[::1]:3128"),
        ("http://[::1]:", "[::1]:"),
        ("http://user@proxy.example:3128", "proxy.example:3128"),
        ("user@proxy.example", "proxy.example"),
        ("http://a@b@proxy.example", "proxy.example"),
        (f"http://{LONGEST_HOST}", LONGEST_HOST),
        ("http://proxy.example/p@q", None),
        ("http://user@proxy.example/p@q", None),
        ("http://[::1", None),
        ("http://[::1]x", None),
        ("http://[::1]x:80", None),
        ("http://[proxy.example]:80", None),
        ("http://:80", None),
        (f"http://{LONGEST_HOST}b", None),
        ("http://prox_y.example", None),
        ("http://proxy.example:0", None),
        ("http://proxy.example:65536", None),
        ("http://proxy.example:8o", None),
    ],
)
def test_trusted_url_authority_characterisation(value, expected):
    from sandbox_executor.url_authority import trusted_url_authority

    assert trusted_url_authority(value) == expected


# why: `"` is not RFC-valid raw but occurs in real values; a raw `@` placed before the host is unambiguous
URL_DELIMITERS = "!$&'()*+,;=:/?#[]@\""
DELIMITER_FORMS = {
    "schemeless": "alice:{c}@proxy.local:8080",
    "scheme-relative": "//alice:{c}@proxy.local:8080",
    "http": "http://alice:{c}@proxy.local:8080",
    "https-token": "https://{c}@proxy.local:3128/v1",
    "socks5": "socks5://alice:{c}@proxy.local:1080",
}


def _delimiter_cases(rng: random.Random) -> Iterator[tuple[str, str, list[str]]]:
    for f_id, form in DELIMITER_FORMS.items():
        for delim in URL_DELIMITERS:
            if "alice:" not in form and delim in "/?#":
                # why: a bare user with a raw `/`, `?` or `#` reads as host + path (`https://host/p@x`)
                continue
            parts = [_drawn(rng), _drawn(rng)]
            yield f"{f_id}/{delim!r}", form.format(c=delim.join(parts)), parts


def _delimiter_texts(
    case_id: str, value: str, argv: list[str], probe_argv: list[str], echo: list[str]
) -> dict[str, list[str]]:
    from sandbox_executor.redaction import redact_command, redact_text

    return {
        "main-argv": [" ".join(argv)],
        "probe-argv": [" ".join(probe_argv)],
        "echo": echo,
        "env-item-echo": [redact_command(["-e", f"HOLON_PROXY_URL={value}"])],
        # why: free text marks a schemeless value as a URL only by its `<NAME>_URL=` assignment
        "free-text": [redact_text(f"proxy {'HOLON_PROXY_URL=' if case_id.startswith('schemeless') else ''}{value} x")],
    }


ENV_FILE_PLACEHOLDER = "<env-file>"
PI_AGENT_DIR_PLACEHOLDER = "<pi-agent-dir>"
HOME_PLACEHOLDER = "<home>"
_PI_AGENT_MOUNT_SUFFIX = f":{local_llm.CONTAINER_AGENT_DIR}:rw"
# why: `mkdtemp` names the dir with this prefix plus exactly 8 random `[a-z0-9_]` characters
_PI_AGENT_DIR_NAME = re.compile(r"holon-pi-agent-[a-z0-9_]{8}")


def _fixture_paths(argv: list[str], home: str) -> dict[str, str]:
    # why: random temp-path characters can share a 4-letter run with a credential without any of it having leaked
    paths = {}
    if "--env-file" in argv:
        paths[argv[argv.index("--env-file") + 1]] = ENV_FILE_PLACEHOLDER
    base_tmp = os.path.join(home, ".holon", "tmp")
    for arg in argv:
        host = arg.removesuffix(_PI_AGENT_MOUNT_SUFFIX)
        if host != arg and os.path.dirname(host) == base_tmp and _PI_AGENT_DIR_NAME.fullmatch(os.path.basename(host)):
            paths[host] = PI_AGENT_DIR_PLACEHOLDER
    return paths


def _without_fixture_paths(texts: list[str], argv: list[str], home: str | None = None) -> list[str]:
    paths = _fixture_paths(argv, home or os.path.expanduser("~"))
    if home is not None:
        # why: the home directory name is drawn at random by mkdtemp and is not part of the output under test
        paths[home] = HOME_PLACEHOLDER
    masked = []
    for text in texts:
        for path in sorted(paths, key=len, reverse=True):
            text = text.replace(path, paths[path])
        masked.append(text)
    return masked


def _leak_sites(texts: dict[str, list[str]], argv: list[str], parts: list[str]) -> list[str]:
    return [
        where
        for where, text in texts.items()
        if any(_leaks(_without_fixture_paths(text, argv), part) for part in parts)
    ]


def _run_delimiter_case(value: str) -> tuple[int, _DockerRecorder, list[str], dict[str, str], list[str]]:
    docker = _DockerRecorder()
    env = {"HOLON_PROXY_URL": value}
    stdout = io.StringIO()
    with (
        _patched_env(env),
        pytest.MonkeyPatch.context() as mp,
        contextlib.redirect_stdout(stdout),
        contextlib.redirect_stderr(io.StringIO()),
    ):
        mp.setattr(subprocess, "run", docker)
        rc = cli.run_docker_container("planner", "img", [], agent_id="claude-agent")
        probe_argv, probe_secret = preflight_probe_cmd.build_probe_docker_cmd(
            "claude-agent", "m", "img", "probe", session_mounts=[]
        )
    echo = [line for line in stdout.getvalue().splitlines() if line.startswith("Executing:")]
    return rc, docker, probe_argv, probe_secret, echo


def _delimiter_case_failures(case_id: str, value: str, parts: list[str]) -> list[str]:
    rc, docker, probe_argv, probe_secret, echo = _run_delimiter_case(value)
    failures = _leak_sites(_delimiter_texts(case_id, value, docker.argv, probe_argv, echo), docker.argv, parts)
    if rc != 0 or not echo:
        failures.append("no-run")
    if docker.env_file.get("HOLON_PROXY_URL") != value or probe_secret.get("HOLON_PROXY_URL") != value:
        failures.append("not-env-file")
    return failures


def test_every_delimiter_in_a_password_stays_off_argv_and_echo(monkeypatch):
    _patch_docker_host(monkeypatch)
    failures = [
        f"{case_id}:{where}"
        for case_id, value, parts in _delimiter_cases(seeded_secrets.generator("url-redaction:delimiters"))
        for where in _delimiter_case_failures(case_id, value, parts)
    ]
    assert not failures, f"{len(failures)} delimiter cases failed, e.g. {failures[:40]} {seeded_secrets.seed_note()}"


def _colliding_parts() -> list[str]:
    run = "".join(_LETTERS[i] for i in (5, 3, 4, 2))
    return [run * 3, _LETTERS * 2]


def test_env_file_path_sharing_a_part_run_is_not_a_leak(monkeypatch, tmp_path_factory):
    _patch_docker_host(monkeypatch)
    parts = _colliding_parts()
    env_dir = tmp_path_factory.mktemp(f"env-{parts[0][:FRAGMENT_LEN].lower()}")
    os.chmod(env_dir, 0o700)
    monkeypatch.setattr(env_files, "env_file_dir", lambda: str(env_dir))
    value = DELIMITER_FORMS["http"].format(c="[".join(parts))
    _, docker, _, _, echo = _run_delimiter_case(value)
    _assert_collision_forced(docker.argv, echo, str(env_dir), parts[0])
    assert _delimiter_case_failures("http/'['", value, parts) == []


def _assert_collision_forced(argv: list[str], echo: list[str], env_dir: str, part: str) -> None:
    assert "--env-file" in argv, "the main run must route the value to an env-file"
    assert os.path.dirname(argv[argv.index("--env-file") + 1]) == env_dir, "the env-file must live in env_dir"
    assert _leaks([" ".join(argv)], part), "the unmasked main argv must share a run with the part"
    assert _leaks(echo, part), "the unmasked echo must share a run with the part"


@pytest.mark.parametrize(
    ("site", "template"),
    [
        ("main-argv", "docker run --env-file {path} -e X={fragment} img"),
        ("echo", "Executing: docker run --env-file {path} -e X={fragment} img"),
        ("main-argv", "docker run --env-file {path}{fragment} img"),
        ("echo", "Executing: docker run --env-file {path}{fragment} img"),
    ],
    ids=["main-argv", "echo", "main-argv-beside-path", "echo-beside-path"],
)
def test_fragment_beside_env_file_path_is_still_a_leak(site, template, tmp_path_factory):
    parts = _colliding_parts()
    path = str(tmp_path_factory.mktemp(f"env-{parts[0][:FRAGMENT_LEN].lower()}") / "holon-env-x")
    argv = ["docker", "run", "--env-file", path, "img"]
    texts = {"main-argv": [" ".join(argv)], "echo": [f"Executing: {' '.join(argv)}"]}
    texts[site] = [template.format(path=path, fragment=parts[1][:FRAGMENT_LEN])]
    assert _leak_sites(texts, argv, parts) == [site]


@pytest.mark.parametrize(
    ("text", "kept"),
    [
        ('{"url":"http://proxy.corp:8080","owner":"ops@corp.example"}', '"owner":"ops@corp.example"'),
        ("('http://proxy.corp:8080', 'ops@corp.example')", "'ops@corp.example'"),
        ("it's at http://proxy.corp:8080/ and ops@corp.example", "ops@corp.example"),
    ],
    ids=["compact-json", "python-repr", "prose-apostrophe"],
)
def test_quoted_url_ends_at_its_closing_quote(text, kept):
    from sandbox_executor.redaction import redact_text

    assert redact_text(text) == text
    assert kept in redact_text(text)


def test_credential_in_invalid_envelope_value_never_echoed(monkeypatch, tmp_path):
    # why: the HOME path and temp name may share a run with the credential, so the whole pi-agent mount path is masked
    _isolate_invalid_value_process(monkeypatch)
    monkeypatch.setattr(
        doctor_setup,
        "collect_setup_report",
        lambda *_a, **_kw: doctor_setup.SetupReport(
            items=(doctor_setup.SetupItem("docker", "ready", True, "docker and buildx ready", ""),)
        ),
    )
    failures: list[str] = []
    collided: list[str] = []
    cases = list(_invalid_value_cases(seeded_secrets.generator("url-redaction:invalid-envelope")))
    with fast_home(str(tmp_path)) as home:
        for case_id, env, host_config, credential in cases:
            # why: a budget float falls back to its default, so the run forwards the value through the env-file
            rejected = "TIMEOUT" not in case_id and "BUDGET" not in case_id
            with _invalid_value_case(case_id, env, host_config, credential, home) as (out, docker):
                codes = _invalid_value_doctor(out)
                codes.append(cli.run_docker_container("planner", "img", [], agent_id="pi"))
            if _leaks(_without_fixture_paths(out, docker.argv, home), credential):
                failures.append(case_id)
            if rejected and (codes != [1, 1, 1, 1] or docker.argv):
                failures.append(f"{case_id}:not-rejected")
            if not rejected:
                forwarded = _forwarded_run_failures(env, docker, credential, home)
                failures.extend(f"{case_id}:{where}" for where in forwarded)
                if _leaks(out, credential) and _leaks([" ".join(docker.argv)], credential):
                    collided.append(case_id)
    assert len(cases) == (len(INVALID_VALUE_ENV) + len(INVALID_VALUE_HOST_FIELDS)) * MATRIX_SIZE // (
        len(HOSTS) * len(SUFFIXES)
    )
    assert not failures, (
        f"{len(failures)}/{len(cases)} invalid-value cases failed, e.g. {failures[:5]} {seeded_secrets.seed_note()}"
    )
    assert collided, "no forwarded run drew a temp name sharing a run with its credential"


def _forwarded_run_failures(env: dict[str, str], docker: _DockerRecorder, credential: str, home: str) -> list[str]:
    failures = []
    if not docker.argv:
        failures.append("no-run")
    if _leaks(_without_fixture_paths([" ".join(docker.argv)], docker.argv, home), credential):
        failures.append("main-argv")
    failures.extend(f"not-env-file:{name}" for name in env if docker.env_file.get(name) != env[name])
    return failures


# why: mkstemp and mkdtemp both draw this name, which shares a 4-letter run with the credential below
_COLLIDING_TEMP_NAME = "zq" + _LETTERS.lower()
_COLLIDING_CREDENTIAL = "3/" + _LETTERS * 2


def test_pi_agent_dir_sharing_a_credential_run_is_not_a_leak(monkeypatch, tmp_path):
    _patch_docker_host(monkeypatch)
    monkeypatch.setattr(tempfile, "_get_candidate_names", lambda: itertools.repeat(_COLLIDING_TEMP_NAME))
    env = {**_LOCAL_ENV, "HOLON_TURN_TIMEOUT_SECONDS": f"socks5://{_COLLIDING_CREDENTIAL}@127.0.0.1/v1"}
    docker = _DockerRecorder()
    monkeypatch.setattr(local_llm, "host_models_json", lambda *_a, **_k: None)
    monkeypatch.setattr(subprocess, "run", docker)
    with _captured({**env, "HOME": str(tmp_path)}):
        cli.run_docker_container("planner", "img", [], agent_id="pi")
    pi_dir = str(tmp_path / ".holon" / "tmp" / f"holon-pi-agent-{_COLLIDING_TEMP_NAME}")
    assert f"{pi_dir}{_PI_AGENT_MOUNT_SUFFIX}" in docker.argv, "the run must mount the forced pi-agent dir"
    assert _leaks([" ".join(docker.argv)], _COLLIDING_CREDENTIAL), "the unmasked argv must share a run"
    assert _forwarded_run_failures(env, docker, _COLLIDING_CREDENTIAL, str(tmp_path)) == []


# why: no character of `_LETTERS`, so only the HOME path below can share a run with the credential
_NEUTRAL_TEMP_NAME = "abcdehik"


def test_home_path_sharing_a_credential_run_is_not_a_leak(monkeypatch, tmp_path):
    # why: pytest's run directory or a random macOS `/var/folders` prefix precedes every pi-agent mount path
    _patch_docker_host(monkeypatch)
    monkeypatch.setattr(tempfile, "_get_candidate_names", lambda: itertools.repeat(_NEUTRAL_TEMP_NAME))
    home = tmp_path / f"home-{_LETTERS[3:]}{_LETTERS[0]}".lower()
    home.mkdir()
    env = {**_LOCAL_ENV, "HOLON_TURN_TIMEOUT_SECONDS": f"socks5://{_COLLIDING_CREDENTIAL}@127.0.0.1/v1"}
    docker = _DockerRecorder()
    monkeypatch.setattr(local_llm, "host_models_json", lambda *_a, **_k: None)
    monkeypatch.setattr(subprocess, "run", docker)
    with _captured({**env, "HOME": str(home)}) as out:
        cli.run_docker_container("planner", "img", [], agent_id="pi")
    pi_dir = str(home / ".holon" / "tmp" / f"holon-pi-agent-{_NEUTRAL_TEMP_NAME}")
    assert f"{pi_dir}{_PI_AGENT_MOUNT_SUFFIX}" in docker.argv, "the run must mount the pi-agent dir under HOME"
    assert _leaks([" ".join(docker.argv)], _COLLIDING_CREDENTIAL), "the unmasked argv must share a run"
    assert _leaks(out, _COLLIDING_CREDENTIAL), "the unmasked echo must share a run"
    assert not _leaks(_without_fixture_paths(out, docker.argv, str(home)), _COLLIDING_CREDENTIAL)
    assert _forwarded_run_failures(env, docker, _COLLIDING_CREDENTIAL, str(home)) == []


@pytest.mark.parametrize(
    "home",
    [
        "/dev/shm/holon-test-home-zzab6273",
        "/tmp/pytest-of-holon/pytest-2/popen-gw3/test_x0/holon-test-home-3q4273ab",
    ],
    ids=["ci-shm-cross-slash-run", "pytest-worker-run-inside-name"],
)
def test_home_directory_name_sharing_a_credential_run_is_not_a_leak(home):
    credential = "4273/VFFQJGVZGGQF"
    text = f"{home}/.config/holon/maintainer_auth (missing)"
    assert _leaks([text], credential), "the unmasked doctor line must share a run with the credential"
    assert not _leaks(_without_fixture_paths([text], [], home), credential), "masking the home must remove the leak"


@pytest.mark.parametrize(
    "template",
    [
        "-v {path}:{mount} -e X={fragment}",
        "-v {path}{fragment}:{mount}",
        "-v {fragment}{path}:{mount}",
        "-v {base}/{fragment}/{name}:{mount}",
        "{path}",
    ],
    ids=["elsewhere", "beside-path", "before-path", "nested", "unmounted"],
)
def test_fragment_beside_pi_agent_dir_is_still_a_leak(template, monkeypatch, tmp_path):
    # why: a slash-free lower-case fragment glued onto the dir stays in the dir's name
    monkeypatch.setenv("HOME", str(tmp_path))
    base = str(tmp_path / ".holon" / "tmp")
    name = f"holon-pi-agent-{_COLLIDING_TEMP_NAME}"
    path = os.path.join(base, name)
    mount = _PI_AGENT_MOUNT_SUFFIX.removeprefix(":")
    fragment = _COLLIDING_CREDENTIAL[2:6].lower()
    argv = ["docker", "run", *template.format(path=path, base=base, name=name, mount=mount, fragment=fragment).split()]
    clean = ["docker", "run", "-v", f"{path}:{mount}"]
    assert _leak_sites({"main-argv": [" ".join(clean)]}, clean, [_COLLIDING_CREDENTIAL]) == []
    assert _leak_sites({"main-argv": [" ".join(argv)]}, argv, [_COLLIDING_CREDENTIAL]) == ["main-argv"]


FORWARDED_HOLON_NAMES = (
    *INVALID_VALUE_ENV,
    "HOLON_AGENT_SETTINGS",
    "HOLON_AGENT_EFFORT",
    "HOLON_MODEL",
    "HOLON_PROXY_URL",
    "HOLON_EXAMPLE_SETTING",
)


def _run_forwarded_value(name: str, value: str) -> tuple[int, _DockerRecorder, list[str], dict[str, str], list[str]]:
    docker = _DockerRecorder()
    stdout = io.StringIO()
    with (
        _patched_env({name: value, "HOME": os.environ["HOME"]}, clear=True),
        pytest.MonkeyPatch.context() as mp,
        contextlib.redirect_stdout(stdout),
        contextlib.redirect_stderr(io.StringIO()),
    ):
        mp.setattr(subprocess, "run", docker)
        rc = cli.run_docker_container("planner", "img", [], agent_id="claude-agent")
        probe_argv, probe_env = preflight_probe_cmd.build_probe_docker_cmd(
            "claude-agent", "m", "img", "probe", session_mounts=[]
        )
    echo = [line for line in stdout.getvalue().splitlines() if line.startswith("Executing:")]
    return rc, docker, probe_argv, probe_env, echo


def _forwarded_value_failures(name: str, value: str) -> list[str]:
    rc, docker, probe_argv, probe_env, echo = _run_forwarded_value(name, value)
    texts = {"main-argv": [" ".join(docker.argv)], "probe-argv": [" ".join(probe_argv)], "echo": echo}
    failures = _leak_sites(texts, docker.argv, [value])
    if rc != 0 or not echo:
        failures.append("no-run")
    if docker.env_file.get(name) != value or probe_env.get(name) != value:
        failures.append("not-env-file")
    return failures


@pytest.mark.parametrize("name", FORWARDED_HOLON_NAMES)
def test_every_forwarded_holon_value_stays_off_argv_and_echo(name, monkeypatch):
    _patch_docker_host(monkeypatch)
    rng = seeded_secrets.generator(f"url-redaction:forwarded:{name}")
    failures = [
        f"{name}:{shape}:{where}"
        for shape, make in _credential_shapes().items()
        for where in _forwarded_value_failures(name, make(rng))
    ]
    assert not failures, (
        f"{len(failures)} forwarded-value cases failed, e.g. {failures[:20]} {seeded_secrets.seed_note()}"
    )


UNPARSEABLE_FORMS = {
    "bad-ipv6-bracket-port": "http://{u}127.0.0.1:9[/v1",
    "bad-ipv6-bracket-host": "http://{u}[::1/v1",
    "port-out-of-range": "http://{u}localhost:99999/v1",
    "port-not-digits": "http://{u}localhost:x1/v1",
    "empty-host": "http://{u}/v1",
    "schemeless-garbage": "{u}not a url [",
}
_GOOD_HOST_URL = "http://127.0.0.1:8000/v1"
_GOOD_LOCAL_URL = "http://127.0.0.1:8001/v1"


def _unparseable_cases(rng: random.Random) -> Iterator[tuple[str, str, str, bool]]:
    # why: a delimiter inside the userinfo may make `urlsplit` read credential text as the host, withheld as ambiguous
    for f_id, form in UNPARSEABLE_FORMS.items():
        yield f"{f_id}/no-userinfo", form.format(u=""), "", True
        for c_id, make in _credential_shapes().items():
            credential = make(rng)
            plain = c_id in ("plain", "percent-encoded")
            yield f"{f_id}/{c_id}", form.format(u=f"alice:{credential}@"), credential, plain


def _run_unparseable_doctor(
    value: str, env: dict[str, str], host_config: dict
) -> tuple[dict[bool, tuple[int, str]], list[str]]:
    probed: list[str] = []
    with pytest.MonkeyPatch.context() as mp, _captured(env) as out:
        # why: plain stand-ins, not MagicMocks, as in `_doctor`
        mp.setattr(local_llm, "host_models_json", lambda *_a, host_config=host_config, **_k: host_config)
        mp.setattr(cli_doctor, "run_preflight_probe", probe_stand_in)
        mp.setattr(
            doctor_setup,
            "collect_setup_report",
            lambda *_a, **_kw: doctor_setup.SetupReport(
                items=(doctor_setup.SetupItem("docker", "ready", True, "docker and buildx ready", ""),)
            ),
        )
        assert local_llm_health.health_url(value) is None

        def fetch(url: str, timeout: float, probed: list[str] = probed) -> bytes:
            probed.append(url)
            return b"{}"

        results = {}
        for as_json in (False, True):
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                code = cli.run_doctor(argparse.Namespace(**DOCTOR_ARGS, json=as_json), fetch=fetch)
            results[as_json] = (code, stdout.getvalue())
            out.append(stdout.getvalue())
    return results, [*out, *probed]


def _unparseable_output_failures(
    case_id: str, results: dict[bool, tuple[int, str]], expected: str, plain: bool
) -> list[str]:
    text_code, text_out = results[False]
    json_code, json_out = results[True]
    try:
        environment = json.loads(json_out)["environment"]
    except (ValueError, KeyError):
        return [f"{case_id}:invalid-json"]
    if set(environment) != {"ok", "lines", "warnings"}:
        return [f"{case_id}:json-shape"]
    warnings = environment["warnings"]
    failures: list[str] = []
    if (text_code, json_code) != (0, 0) or environment["ok"] is not True:
        failures.append(f"{case_id}:exit")
    if not set(warnings) <= set(environment["lines"]):
        failures.append(f"{case_id}:json-shape")
    if plain and (expected not in warnings or expected not in text_out):
        failures.append(f"{case_id}:not-reported")
    if set(warnings) - {expected}:
        failures.append(f"{case_id}:unexpected-warning")
    return failures


def _unparseable_case_failures(case: tuple[str, str, str, bool], slot: str, expected: str) -> list[str]:
    case_id, value, credential, plain = case
    host_url, local_url = (_GOOD_HOST_URL, value) if slot == "HOLON_LOCAL_BASE_URL" else (value, _GOOD_LOCAL_URL)
    env = {**_LOCAL_ENV, "HOLON_LOCAL_BASE_URL": local_url}
    host_config = {"providers": {"vmlx": {"baseUrl": host_url, "models": [{"id": "m", "contextWindow": 65536}]}}}
    try:
        results, texts = _run_unparseable_doctor(value, env, host_config)
    except Exception as exc:  # why: any escape is the doctor crash; report the case id only
        return [f"{case_id}:crash:{type(exc).__name__}"]
    failures = _unparseable_output_failures(case_id, results, expected, plain)
    if credential and _leaks(texts, credential):
        failures.append(f"{case_id}:leak")
    if not credential and any(value in text for text in texts):
        failures.append(f"{case_id}:value-echoed")
    return failures


@pytest.mark.parametrize("slot", ["HOLON_LOCAL_BASE_URL", "host-baseUrl"])
def test_doctor_survives_unparseable_base_url(slot, monkeypatch):
    # why: the run path handles the same config, so the doctor must exit 0 and name only the source
    monkeypatch.setattr(shutil, "which", lambda *_args, **_kwargs: None)
    source = "HOLON_LOCAL_BASE_URL" if slot == "HOLON_LOCAL_BASE_URL" else "host models.json provider 'vmlx' baseUrl"
    expected = f"WARNING: {source} is not a parseable URL, so its server is not probed (value withheld)"
    cases = list(_unparseable_cases(seeded_secrets.generator(f"url-redaction:unparseable:{slot}")))
    failures = [failure for case in cases for failure in _unparseable_case_failures(case, slot, expected)]
    assert len(cases) == len(UNPARSEABLE_FORMS) * (1 + len(_credential_shapes()))
    assert not failures, (
        f"{len(failures)}/{len(cases)} unparseable-URL cases failed, e.g. {failures[:5]} {seeded_secrets.seed_note()}"
    )
