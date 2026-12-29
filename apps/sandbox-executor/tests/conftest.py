import os
import socket
import subprocess
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest
from sandbox_executor import claude_keychain, config_env, github_rate_limit_wait, github_token
from sandbox_executor.agent_defaults import detected_harness_markers
from sandbox_executor.cli import doctor_env
from sandbox_executor.entrypoint import resolver_test_failure
from sandbox_executor.entrypoint.test_failure_classify import NOT_RUN
from sandbox_executor.flow import process_reaper, run_lock
from sandbox_executor.flow.admission import AdmissionDecision
from sandbox_executor.flow.github import token_scopes
from sandbox_executor.knowledge import consult
from sandbox_executor.knowledge.ledger_fragment_sync import sync_ledger_and_fragments
from sandbox_executor.launcher import coherence, env_files, mounts
from sandbox_executor.ledger import validate_stage_ledger
from sandbox_executor.runners import antigravity, claude_models

from tests import fast_tmp_dirs, network_guard, serial_order_isolation
from tests.checkout_ledger_stand_in import CheckoutLedgerStandIn, write_stand_in_ledgers
from tests.credential_env import CREDENTIAL_ENV_NAMES
from tests.fake_keychain import FakeKeychain
from tests.flow.sleep_patch import time_with_sleep
from tests.gh_write_guard import guarded_popen
from tests.hermetic_fixtures import (
    REPO_ROOT,
    describe_index_changes,
    knowledge_index_snapshot,
)
from tests.holon_dir_guard import fail_on_holon_dir_changes, guarded_roots, snapshot_roots
from tests.real_branches_guard import guarded_popen as real_branches_popen
from tests.real_branches_guard import repository_identity
from tests.review_fakes import FakeEnsemble, install_fake_reviewers
from tests.worktree_fixtures import init_feature_worktree

_AMBIENT_CREDENTIAL_NAMES = ("GITHUB_TOKEN", "GH_TOKEN", *CREDENTIAL_ENV_NAMES)
_AMBIENT_PREFIX = "HOLON_"

_HARNESS_NAMES = frozenset(
    {
        "HOLON_HERMETIC_GUARD_CHILD",
        "HOLON_STRESS_CHILD",
        "HOLON_CHILD_SUITE_ACTIVE",
        "HOLON_ROLE",
        "HOLON_IN_SANDBOX",
    }
)


_TEST_GIT_CONFIG = """\
[gc]
\tauto = 0
[maintenance]
\tauto = false
[fetch]
\twriteCommitGraph = false
[core]
\thooksPath = {hooks_dir}
\tfsmonitor = false
[init]
\tdefaultBranch = main
[user]
\tname = Holon Test
\temail = test@holon.invalid
[commit]
\tgpgsign = false
[tag]
\tgpgsign = false
[advice]
\tdetachedHead = false
"""


_GIT_ENV_CONFIG_NAMES = frozenset({"GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT"})
_GIT_ENV_CONFIG_PREFIXES = ("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")


def pytest_configure(config: pytest.Config) -> None:
    config.add_cleanup(fast_tmp_dirs.install_fast_numbered_dirs())
    # why: modules imported at collection read the claude registry before any fixture runs.
    session_patch = pytest.MonkeyPatch()
    session_patch.setattr(claude_models, "resolve_claude_credential", lambda: None)
    config.add_cleanup(session_patch.undo)
    claude_models.served_models.cache_clear()


pytest_collection_modifyitems = serial_order_isolation.shuffle_collected_items


# why: leading _00_ orders this autouse fixture before monkeypatch so teardown checks run after monkeypatch.undo().
@pytest.fixture(autouse=True)
def _00_serial_state_isolation() -> Iterator[None]:
    yield from serial_order_isolation.isolate_conftest_serial_state()


@pytest.fixture(autouse=True)
def fresh_claude_model_listing() -> Iterator[None]:
    claude_models.served_models.cache_clear()
    yield
    claude_models.served_models.cache_clear()


_FIRST_DIRECTORY_NODES = pytest.StashKey[dict[Path, pytest.Directory]]()


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_make_collect_report(collector: pytest.Collector) -> Iterator[None]:
    report = yield
    if not isinstance(collector, pytest.Directory):
        return report
    first_nodes = collector.config.stash.setdefault(_FIRST_DIRECTORY_NODES, {})
    first = first_nodes.setdefault(collector.path, collector)
    conftest = collector.config.pluginmanager.get_plugin(str(collector.path / "conftest.py"))
    if first is not collector and conftest is not None:
        collector.session._fixturemanager.parsefactories(holder=conftest, node=collector)
    return report


@pytest.fixture
def _private_test_root(tmp_path_factory) -> Path:
    root = fast_tmp_dirs.PRIVATE_TEST_DIRS.new(tmp_path_factory.getbasetemp())
    for name in ("claude-home", "env-files", "layered-config"):
        (root / name).mkdir(mode=0o700)
    # why: mkdir applies the umask, and the env-file directory must be owner-only and writable whatever it is.
    os.chmod(root / "env-files", 0o700)
    return root


@pytest.fixture(scope="session", autouse=True)
def hermetic_git_config(tmp_path_factory) -> Iterator[str]:
    config_dir = tmp_path_factory.mktemp("git-config")
    hooks_dir = config_dir / "hooks"
    hooks_dir.mkdir()
    config_file = config_dir / "gitconfig"
    config_file.write_text(_TEST_GIT_CONFIG.format(hooks_dir=hooks_dir.as_posix()), encoding="utf-8")
    with pytest.MonkeyPatch.context() as mp:
        for name in list(os.environ):
            if name in _GIT_ENV_CONFIG_NAMES or name.startswith(_GIT_ENV_CONFIG_PREFIXES):
                mp.delenv(name, raising=False)
        mp.setenv("GIT_CONFIG_GLOBAL", str(config_file))
        mp.setenv("GIT_CONFIG_NOSYSTEM", "1")
        yield str(config_file)


def _no_github_api(url, headers, timeout):
    raise OSError("the GitHub API is not reachable from the test suite")


def _no_github_quota(*_args, **_kwargs):
    return None


def _no_real_rate_limit_sleep(seconds: float) -> None:
    raise AssertionError(f"a test reached a real {seconds:.0f} s GitHub rate limit wait; install a fake clock")


_SLEEP_REFUSING_CLOCK = github_rate_limit_wait.RateLimitClock(sleep=_no_real_rate_limit_sleep)


# why: strip ambient credentials and HOLON_* vars so tests never hit real tokens; set explicitly via monkeypatch.setenv.
@pytest.fixture(autouse=True)
def no_ambient_credentials(monkeypatch):
    for name in list(os.environ):
        if name in _HARNESS_NAMES:
            continue
        if name in _AMBIENT_CREDENTIAL_NAMES or name.startswith(_AMBIENT_PREFIX):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.setattr(github_token, "_run_gh", lambda argv: subprocess.CompletedProcess(argv, 1, "", "gh disabled"))
    monkeypatch.setattr(mounts, "_run_gh", lambda argv: subprocess.CompletedProcess(argv, 1, "", "gh disabled"))
    monkeypatch.setattr(token_scopes, "_urllib_fetch", _no_github_api)
    monkeypatch.setattr(doctor_env, "read_quota", _no_github_quota)
    monkeypatch.setattr(github_rate_limit_wait, "default_clock", _SLEEP_REFUSING_CLOCK)

    def env_token() -> tuple[str | None, str]:
        token = os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN")
        return (token, "env") if token else (None, "none")

    monkeypatch.setattr(mounts, "resolve_github_token", env_token)


@pytest.fixture(autouse=True)
def isolated_claude_home(_private_test_root: Path, monkeypatch):
    fake_home = str(_private_test_root / "claude-home")
    monkeypatch.setenv("HOME", fake_home)
    # why: the empty test HOME has no npm cache, so an unpinned npx Prettier would otherwise wait on the registry
    monkeypatch.setenv("NPM_CONFIG_OFFLINE", "true")


_REAL_COHERENCE_INSTALL_PROBE = coherence._coherence_installed


@pytest.fixture(autouse=True)
def stub_host_dependent_flow_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    from sandbox_executor.entrypoint.test_measurement import TestMeasurement

    # why: a flow context spawns a sidecar when the host has the coherence image or CLI, so no test may depend on it.
    monkeypatch.setattr(coherence, "_coherence_installed", lambda: False)
    monkeypatch.setattr("sandbox_executor.flow.admission.check_admission", lambda *_a, **_k: AdmissionDecision(True))
    monkeypatch.setattr("sandbox_executor.entrypoint.executor.seams.measure_executor_tests", lambda *_args, **_kw: {})
    unmeasured = TestMeasurement(None, None, None, None, 127, "test task not run in this test", "")
    monkeypatch.setattr("sandbox_executor.flow.review.local_tests.run_measurement", lambda _workspace: unmeasured)
    monkeypatch.setattr("sandbox_executor.flow.review.local_tests.background_suite", _refuse_real_background_suite)


def _refuse_real_background_suite() -> None:
    raise AssertionError("a test reached the real background test suite; use the background_suite_spawns fixture")


@pytest.fixture
def real_coherence_install_probe(stub_host_dependent_flow_checks: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(coherence, "_coherence_installed", _REAL_COHERENCE_INSTALL_PROBE)


@pytest.fixture(autouse=True)
def fake_keychain(monkeypatch) -> FakeKeychain:
    fake = FakeKeychain()
    monkeypatch.setattr(claude_keychain, "run_keychain_tool", fake.run)
    monkeypatch.setattr(claude_keychain, "current_platform", lambda: fake.platform)
    return fake


@pytest.fixture(autouse=True)
def no_resolver_failure_diagnosis(monkeypatch):
    monkeypatch.setattr(resolver_test_failure, "resolver_failure_loop", lambda _repo_dir: None)
    monkeypatch.setattr(resolver_test_failure, "resolver_serial_rerun", lambda _repo_dir, _ids: NOT_RUN)


@pytest.fixture(autouse=True)
def isolated_env_file_dir(_private_test_root: Path, monkeypatch):
    env_dir = _private_test_root / "env-files"
    monkeypatch.setattr(env_files, "env_file_dir", lambda: str(env_dir))
    return env_dir


@pytest.fixture(autouse=True)
def _isolate_agent_defaults(no_ambient_credentials, monkeypatch: pytest.MonkeyPatch) -> None:
    for _runner_id, name in detected_harness_markers():
        monkeypatch.delenv(name, raising=False)
    for name in ("HOLON_AGENT", "HOLON_MODEL", "HOLON_PREFLIGHT_TIMEOUT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOLON_SKIP_PREFLIGHT", "1")


def _layered_config_env() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if key.startswith(_AMBIENT_PREFIX) or key == "GITHUB_TOKEN"}


@pytest.fixture(autouse=True)
def isolated_layered_config(
    _isolate_agent_defaults, _private_test_root: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    layer_dir = _private_test_root / "layered-config"
    monkeypatch.setattr(config_env, "user_env_path", lambda: layer_dir / "user.env")
    monkeypatch.setattr(config_env, "project_env_path", lambda start: layer_dir / "project.env")
    config_env.remember(None)
    before = _layered_config_env()
    yield
    config_env.remember(None)
    for key, value in _layered_config_env().items():
        if key not in before:
            del os.environ[key]
        elif before[key] != value:
            os.environ[key] = before[key]
    for key, value in before.items():
        os.environ.setdefault(key, value)


@pytest.fixture(autouse=True)
def checkout_knowledge_index_guard() -> Iterator[None]:
    before = knowledge_index_snapshot(REPO_ROOT)
    yield
    after = knowledge_index_snapshot(REPO_ROOT)
    changes = describe_index_changes(before, after)
    if changes:
        pytest.fail(
            "Test wrote the checkout's holon-knowledge/.index/: "
            + ", ".join(changes)
            + " -- pin repo_dir and the working directory to tmp_path to fix this.",
            pytrace=False,
        )


@pytest.fixture(scope="session", autouse=True)
def holon_dir_session_guard() -> Iterator[tuple[str, ...]]:
    roots = guarded_roots(REPO_ROOT, os.getcwd())
    before = snapshot_roots(roots)
    yield roots
    fail_on_holon_dir_changes(roots, before, "The test session")


@pytest.fixture(autouse=True)
def checkout_holon_dir_guard(holon_dir_session_guard: tuple[str, ...]) -> Iterator[None]:
    before = snapshot_roots(holon_dir_session_guard)
    yield
    fail_on_holon_dir_changes(holon_dir_session_guard, before, "Test")


_CHECKOUT_LEDGERS = ("intents.jsonl", "plans.jsonl", "executions.jsonl")


@pytest.fixture(autouse=True)
def checkout_ledger_guard() -> Iterator[None]:

    def snapshot() -> dict[str, tuple[int, int] | None]:
        result: dict[str, tuple[int, int] | None] = {}
        for name in _CHECKOUT_LEDGERS:
            path = os.path.join(REPO_ROOT, "holon-knowledge", "ledger", name)
            try:
                stat = os.stat(path)
                result[name] = (stat.st_size, stat.st_mtime_ns)
            except OSError:
                result[name] = None
        return result

    before = snapshot()
    yield
    changed = sorted(name for name, state in snapshot().items() if state != before[name])
    if changed:
        pytest.fail(
            "Test wrote the checkout's holon-knowledge/ledger/: "
            + ", ".join(changed)
            + " -- pin repo_dir and the working directory to tmp_path to fix this.",
            pytrace=False,
        )


@pytest.fixture(scope="session")
def checkout_ledger_stand_in(tmp_path_factory: pytest.TempPathFactory) -> CheckoutLedgerStandIn:
    root = tmp_path_factory.mktemp("checkout-ledgers")
    write_stand_in_ledgers(root)
    return CheckoutLedgerStandIn(root)


# why: the checkout's own ledgers grow with every flow, so indexing them again in each test gets slower every day.
@pytest.fixture(autouse=True)
def small_checkout_ledgers(monkeypatch: pytest.MonkeyPatch, checkout_ledger_stand_in: CheckoutLedgerStandIn) -> None:
    def sync_small_ledgers(db_path: str, ledger: str) -> None:
        stand_in = checkout_ledger_stand_in.ledger_for(ledger)
        sync_ledger_and_fragments(db_path, stand_in)

    monkeypatch.setattr(consult, "sync_ledger_and_fragments", sync_small_ledgers)


@pytest.fixture(autouse=True)
def small_checkout_ledger_ids(monkeypatch: pytest.MonkeyPatch, checkout_ledger_stand_in: CheckoutLedgerStandIn) -> None:
    def validate_small_ledgers(repo_dir: str | None, stage: object) -> None:
        checked = checkout_ledger_stand_in.repository_for(repo_dir or os.curdir)
        validate_stage_ledger(checked, stage)

    monkeypatch.setattr("sandbox_executor.flow.pipeline.validate_stage_ledger", validate_small_ledgers)


@pytest.fixture
def host_push_waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    waits: list[float] = []
    monkeypatch.setattr("sandbox_executor.flow.host_remote.time", time_with_sleep(waits.append))
    return waits


@pytest.fixture
def real_checkout_ledgers(small_checkout_ledgers: None, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(consult, "sync_ledger_and_fragments", sync_ledger_and_fragments)
    return Path(REPO_ROOT) / "holon-knowledge" / "ledger"


@pytest.fixture(autouse=True)
def gh_write_guard(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    blocked: list[str] = []
    monkeypatch.setattr(subprocess, "Popen", guarded_popen(blocked))
    yield blocked
    if blocked:
        pytest.fail("Unmocked gh write command(s) ran in this test: " + "; ".join(blocked), pytrace=False)


@pytest.fixture(autouse=True)
def network_guard_fixture(monkeypatch: pytest.MonkeyPatch, gh_write_guard: list[str]) -> Iterator[list[str]]:
    blocked: list[str] = []
    monkeypatch.setattr(subprocess, "Popen", network_guard.guarded_popen(blocked))
    replacements = network_guard.guarded_socket_calls(blocked)
    monkeypatch.setattr(socket.socket, "connect", replacements["socket.connect"])
    monkeypatch.setattr(socket.socket, "connect_ex", replacements["socket.connect_ex"])
    monkeypatch.setattr(socket, "getaddrinfo", replacements["getaddrinfo"])
    yield blocked
    if blocked:
        pytest.fail("Network access ran in this test: " + "; ".join(blocked), pytrace=False)


@pytest.fixture(scope="session")
def real_branches_identity() -> frozenset[str]:
    identity = repository_identity(REPO_ROOT)
    if not identity:
        pytest.fail(f"The ref listing guard cannot identify the repository holding {REPO_ROOT}.", pytrace=False)
    return identity


@pytest.fixture(autouse=True)
def real_branches_guard(
    monkeypatch: pytest.MonkeyPatch, network_guard_fixture: list[str], real_branches_identity: frozenset[str]
) -> Iterator[list[str]]:
    blocked: list[str] = []
    monkeypatch.setattr(subprocess, "Popen", real_branches_popen(blocked, real_branches_identity))
    yield blocked
    if blocked:
        pytest.fail(
            "A test listed the refs of the real repository: "
            + "; ".join(blocked)
            + " -- pass --target-worktree or cwd naming a temporary repository.",
            pytrace=False,
        )


_FEATURE_WORKTREE_CWD_TESTS = frozenset(
    {
        ("cli/test_flow_cli.py", "TestHolonFlowCLI"),
        ("cli/test_flow_cli.py", "test_review_loop_handler_masks_a_quoted_password_head"),
        ("cli/test_flow_cli.py", "test_calibrate_handler_masks_a_quoted_password_head"),
        ("test_calibration.py", "TestCLICalibrateCommand"),
        ("test_review_loop.py", "TestCLIDispatchReviewLoop"),
        ("flow/test_pipeline.py", "TestFlowCLI.test_cli_flow_dry_run_dispatch"),
        ("flow/test_pipeline_touch_set.py", "TestAllowOverlapCLI"),
    }
)


@pytest.fixture(autouse=True)
def _listed_feature_worktree_cwd(request: pytest.FixtureRequest) -> None:
    try:
        rel_path = request.node.path.relative_to(os.path.dirname(__file__)).as_posix()
    except ValueError:
        return
    name = request.node.originalname
    cls = request.node.cls
    if {(rel_path, name), (rel_path, cls and cls.__name__), (rel_path, cls and f"{cls.__name__}.{name}")} & (
        _FEATURE_WORKTREE_CWD_TESTS
    ):
        request.getfixturevalue("feature_worktree_cwd")


@pytest.fixture
def feature_worktree_cwd(tmp_path_factory, monkeypatch) -> str:
    path = init_feature_worktree(tmp_path_factory.mktemp("feature-worktree"))
    monkeypatch.chdir(path)
    return path


@pytest.fixture
def isolated_cooldown_and_discovery(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    # why: cooldown writes under $HOME/.holon/preflight-cooldown and agy discovery shells out if uncached
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(antigravity, "_DISCOVERY_CACHE", [()])
    return tmp_path


@pytest.fixture
def sandboxed_clean_reviewers(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeEnsemble]:
    yield install_fake_reviewers(monkeypatch)


@pytest.fixture(autouse=True)
def stub_review_workspace_head(monkeypatch: pytest.MonkeyPatch) -> None:
    head = SimpleNamespace(returncode=0, stdout="stage3-head\n")
    monkeypatch.setattr("sandbox_executor.flow.review.local_tests.run_git", lambda *_a, **_k: head)


@pytest.fixture(autouse=True)
def release_flow_run_state() -> Iterator[None]:
    yield
    process_reaper.reset_reaper()
    held = list(run_lock._held)
    real_git_dir = os.path.dirname(run_lock.run_lock_path(REPO_ROOT, "probe") or "/") if held else None
    in_checkout = [path for path in held if os.path.dirname(path) == real_git_dir]
    run_lock.release_flow_run_lock()
    assert not in_checkout, f"a test took a flow run lock in the real repository: {in_checkout}"
