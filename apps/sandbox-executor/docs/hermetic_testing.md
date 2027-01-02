# Hermetic Testing Standards in Sandbox Executor

## 1. Background & Root Cause Analysis

In previous versions, running the `apps/sandbox-executor` unit suite inside the executor container could delete the live
workspace of the running executor (`~/.holon-sandbox/workspace`), which forced the orphan-commit fallback seen in the
workspace-deletion incident.

### Corrected attribution

The mechanism below is accurate; the earlier blame assigned to `test_intent_creator.py` was **not**. That module already
patched `cleanup_repo_dir` (decorators at lines 9, 66, 113 and 161 of the pre-fix base), so running it alone never
removed a live workspace. An audit of every test that calls a role entrypoint without patching cleanup found the actual
exposed callers, all in one module:

- `test_executor.py`: `test_main_execution_flow`, `test_main_git_recovery_on_corrupted_repo`, the over-budget `main()`
  tests that run through `_run_over_budget_main` or `_run_over_budget_main_against_local_origin`,
  `test_main_custom_holon_repo_dir_not_deleted`, `test_main_default_workspace_deleted`,
  `test_main_raises_exception_on_failure`, `test_main_raises_runtime_error_on_cleanup_failure`,
  `test_main_mount_point_clears_contents`, `test_main_git_add_not_called_on_failure`. Two of these also exercise
  `_rmtree` directly: `test_main_default_workspace_deleted` and `test_main_raises_runtime_error_on_cleanup_failure`.

Because a guard test that cannot fail is worthless, `tests/test_sandbox_hermetic_guard.py` pairs the canary guard with a
negative control that runs a deliberately unpinned `cleanup_repo_dir()` and asserts the simulated workspace **is**
destroyed. If the resolution path ever stops pointing at the workspace, the negative control fails and the guard's
silence is no longer trusted.

### Root Cause

Under sandbox conditions (indicated by `HOLON_ROLE=executor`, `HOLON_IN_SANDBOX=1`, `/.dockerenv`, or `USER=holon`):

1. `get_workspace_dir()` defaults to `~/.holon-sandbox/workspace` when `HOLON_TARGET_WORKTREE` is not explicitly set.
2. Entrypoints (`intent_creator.main()`, `planner.main()`, `executor.main()`) invoke
   `cleanup_repo_dir(repo_dir, raise_on_error=True)` upon initialisation.
3. If a unit test executes an entrypoint without setting `HOLON_TARGET_WORKTREE` or patching `get_workspace_dir()`,
   `cleanup_repo_dir` deletes `~/.holon-sandbox/workspace`.
4. As a result, subsequent git operations in the host executor fail (`fatal: not a git repository`), forcing the
   executor into fallback re-initialisation and pushing orphan commits.

---

## 2. Mandatory Rules for Tests

### Rule 1: Every Role Entrypoint Test Must Pin `HOLON_TARGET_WORKTREE` to a Fixture

Any unit test invoking `intent_creator.main()`, `planner.main()`, or `executor.main()` MUST:

- Use pytest's `tmp_path` fixture for an isolated temporary directory.
- Pin the environment variable `HOLON_TARGET_WORKTREE` to that temporary directory using
  `monkeypatch.setenv("HOLON_TARGET_WORKTREE", str(tmp_path))`.
- Patch `get_workspace_dir` with `monkeypatch.setattr` to return `str(tmp_path)`.
- Patch or scope `cleanup_repo_dir` with `monkeypatch.setattr` to ensure cleanup only operates within the fixture.

Example pattern:

```python
def test_entrypoint_cleanup(tmp_path, monkeypatch):
    tmp_dir = str(tmp_path)
    cleanup_calls = []

    def record_cleanup(repo_dir, *, raise_on_error=False):
        cleanup_calls.append((repo_dir, raise_on_error))

    monkeypatch.setenv("HOLON_TARGET_WORKTREE", tmp_dir)
    monkeypatch.setattr("sandbox_executor.entrypoint.intent_creator.get_workspace_dir", lambda: tmp_dir)
    monkeypatch.setattr("sandbox_executor.entrypoint.intent_creator.cleanup_repo_dir", record_cleanup)

    intent_creator.main()
    assert cleanup_calls == [(tmp_dir, True)]
```

### Rule 2: Decouple Integration Tests from External Network and SSH Mounts

Integration tests (`test_intent_creator_integration.py`, `test_planner_integration.py`) must never touch real remotes
such as `github.com` or mount host `~/.ssh` keys:

- Use a named Docker volume holding a seeded worktree, seeded through
  `apps/sandbox-executor/tests/hermetic_fixtures.py`.
- Mount that worktree at the sandbox workspace path (`~/.holon-sandbox/workspace`) with `-e HOLON_TARGET_WORKTREE`
  naming the same path, as the real flow does. The container never contacts a remote, so no URL is passed. Never share
  one seeded volume between concurrently running tests: each test seeds its own.
- Isolate container networking using `--network none`.
- Inspect results and verify commits from inside the container against the same volume (`remote_show_file`), and reclaim
  the volume with `remove_remote_volume` via `self.addCleanup`.
- Gracefully skip if Docker daemon is not available.

### Rule 3: Assert Cleanup Invariants

Unit tests that verify cleanup behaviour (`_rmtree`, `_clear_dir_contents`) must affirmatively assert that all cleanup
operations target paths strictly within the allocated temporary fixture directory.

### Rule 4: Validate via Canary Regression Guard

The suite is protected by `test_sandbox_hermetic_guard.py`. This canary guard runs under simulated container conditions
(`HOLON_ROLE=executor`, `HOLON_IN_SANDBOX=1`, `USER=holon`) with a simulated `~/.holon-sandbox/workspace` containing
`canary.txt`, and fails if that directory or marker file is touched or deleted.

Two properties make the guard worth keeping:

- It runs the **whole** `apps/sandbox-executor/tests` directory. The workspace-deletion hazard was suite-wide, so a
  curated module list cannot prove it is gone -- and such a list is exactly how the earlier version of this guard ended
  up excluding `test_agent_runner.py`, the module that exercises the real `cleanup_repo_dir`/`_rmtree`.
- It launches its child with `uv run pytest` and the unit job's marker selection
  (`-m "not integration_test and not stress"`) and parallel flags (`-n auto --dist worksteal`), through the shared
  helpers in `hermetic_fixtures.py` (`pytest_suite_command`, `simulated_container_env`). The child must run pytest
  itself: only pytest honours the marker selection, so any other runner would re-run the `integration_test`-marked
  Docker image tests that the unit job never builds, and the guard would then fail for an environment reason unrelated
  to hermeticity.

### Rule 5: Prove Suite-Wide Safety in CI, Not Locally

No run on a developer machine can establish that the suite is safe for _any_ future test author. Two checks do that job
on every push, and both are machine-enforced:

1. The canary guard above, which runs the entire directory -- so a new test file is covered the moment it is added. It
   is marked `stress` and runs in its own job, `Hermetic canary guard`, rather than the unit matrix, because re-running
   the whole unit selection in a child roughly doubled the unit job's wall time. Its negative control stays in the unit
   job.
2. `test_workspace_survival_stress.py`, marked `stress`, which clones the repository onto the exact path an executor
   works in (`~/.holon-sandbox/workspace` with `HOME` redirected), runs the unit selection from inside it, and requires
   the workspace, its `.git` and its `HEAD` commit to survive. That is the incident shape; a throwaway-`HOME` canary
   never runs _from_ the workspace and so cannot demonstrate it. It runs in the three `Workspace survival shard` jobs of
   `.github/workflows/test-stress.yml` and is excluded from the ordinary unit matrix by marker expression because it
   clones the repository and re-runs the suite. The jobs of that workflow run on `ubuntu-latest` only, so neither
   suite-rerunning check runs on macOS.

Each survival shard makes its own clone and runs its third of the unit selection from inside it, through the file list
in `SURVIVAL_SHARD_FILES`; without that variable the test runs the whole selection. Every shard checks the workspace,
its canary file, its `.git` and its `HEAD`, and runs all negative controls of `test_stress_support.py`, so a hazard in
any test file turns the shard that ran it red. A shard fails if the survival test or a control was skipped rather than
executed. The required check `Workspace survival (ubuntu-latest)` is a roll-up job: it passes only when the shards
together ran every collected test, each file once.

Markers are declared in `pyproject.toml` and pytest runs with `--strict-markers`, so an unregistered or misspelled
marker fails the run instead of quietly escaping every `-m` selection.

### Rule 6: Pin the Flow Worktree Before Anything Saves a Checkpoint

`FlowContext.target_worktree` defaults to `"."` (the CLI's `--target-worktree .` contract), so a flow checkpoint lands
in `<cwd>/.holon/flow/checkpoint-<slug>.json`. Pytest runs from the repository root, and a flow running the suite in its
own worktree keeps its live checkpoint there. A test that runs the pipeline, Stage 3 admission or the children stage
must therefore build its context with `repo_dir=str(tmp_path)` (or `target_worktree`), or `monkeypatch.chdir(tmp_path)`
first.

Two autouse guards in `tests/conftest.py` enforce this, with their helpers in `tests/holon_dir_guard.py`:

- `checkout_holon_dir_guard` fails any test that creates, modifies or deletes a file under the checkout's `.holon/`,
  naming the paths. Under xdist every worker shares the checkout, so one write can fail unrelated tests on other
  workers; re-run the reported modules with `-p no:xdist` to find the test that wrote it.
- `holon_dir_session_guard` compares a snapshot taken at session start with one at session end and fails the session, so
  the run exits non-zero even when attribution is unclear. It guards the repository root and, when pytest starts in a
  subdirectory of the repository (for example `apps/sandbox-executor/`), that directory as well.

Files that existed before the session, such as a live flow's own checkpoint, only fail the guards if they change.
`tests/test_holon_dir_guard.py` proves the session guard fails a child session that writes under its `.holon/`.

---

## 3. Sandbox Safety Rail

Tests are run with `uv run pytest` and nothing else -- never a bare `pytest`, never a `.venv` binary, and never another
Python test runner.

When verifying tests in an active container environment:

- **NEVER** run full discovery (`uv run pytest`) directly inside `/home/holon/.holon-sandbox/workspace`.
- Always verify from an isolated scratch copy:
  ```bash
  export HOLON_TARGET_WORKTREE=/tmp/holon-test-fixture
  cp -r /home/holon/.holon-sandbox/workspace /tmp/holon-fixture
  cd /tmp/holon-fixture
  uv run task test
  ```

---

## 4. Fast, Parallel-Safe Unit Runs

### Ambient credentials

The autouse fixture `no_ambient_credentials` in `tests/conftest.py` clears `GITHUB_TOKEN`, `GH_TOKEN`, every `HOLON_*`
variable except the harness's own, and every name in `CREDENTIAL_ENV_NAMES` from `tests/credential_env.py`. That list is
built from `CLAUDE_CREDENTIAL_ENV_NAMES` in production code plus the runner keys that `agent_defaults` reads, so a new
production name is picked up automatically. A test that needs a token plants its own with `monkeypatch.setenv` or
`patch.dict`; it never relies on the ambient value. The review-loop container carries a real Claude token, so a test
that did rely on it would pass on a bare host and fail there.

`tests/test_credential_hermeticity.py` guards the rule. For each name it runs the credential tests in a child pytest
with that variable really set, and a probe asserts the fixture removed it. It also checks that the fixture covers every
name in the list.

### Session-wide test git config

`tests/conftest.py` has a session-scoped autouse fixture, `hermetic_git_config`, that writes a test-only gitconfig and
sets `GIT_CONFIG_GLOBAL` to it and `GIT_CONFIG_NOSYSTEM=1` for the whole session, after clearing environment-injected
git config (`GIT_CONFIG_PARAMETERS`, `GIT_CONFIG_COUNT`, `GIT_CONFIG_KEY_<n>` and `GIT_CONFIG_VALUE_<n>`). No git
process started by a test reads the developer's or the system's config. The file sets:

- `gc.auto=0`, `maintenance.auto=false`, `fetch.writeCommitGraph=false` and `core.fsmonitor=false`, so git never spawns
  housekeeping work that no test asked for (automatic `git maintenance` used to be about 1,300 extra processes over
  `test_flow.py` and `test_executor.py`);
- `core.hooksPath` pointing at an empty directory, so a developer's global hooks never run in a fixture repository;
- `init.defaultBranch=main`, a neutral `user.name` and `user.email`, `commit.gpgsign=false`, `tag.gpgsign=false` and
  `advice.detachedHead=false`, values that fixtures used to set one repository at a time.

The variables live in `os.environ`, so every child process inherits them: the stress canary's child suite, its xdist
workers and every git subprocess. A repository's own `.git/config` still overrides them. A test that builds its own git
environment (for example the `leak_env` tests in `test_cli.py`, which strip every `GIT_*` variable and point `HOME` at
an empty directory) keeps that isolation.

### Template repositories

`flow_repos` in `test_flow.py` no longer runs init, seed commit, push and clone for every test. A session-scoped
`_flow_repos_template` builds the seeded bare origin and the host clone once per session, which means once per xdist
worker, because `tmp_path_factory` is per worker. Each test copies both into its own `tmp_path` and re-points the host's
`origin` at its private copy, so it starts from an identical state and cannot see another test's commits. The template
tree is read-only: a push to or commit in the template instead of the copy fails loudly instead of leaking state into
later tests. Only convert a fixture to a template when its setup is measurably expensive, and never one whose test
asserts on the creation steps themselves.

### Network guard

The review-loop role container has no `ssh` binary and its `origin` is an ssh URL, and the resolver's pre-push gate runs
the whole suite there. A test that fetches from, or asks GitHub about, the real origin passes on a host with network
access and fails in the container. The autouse fixture `network_guard_fixture` in `tests/conftest.py`, backed by
`tests/network_guard.py`, makes that failure happen on the host too.

What it blocks, by wrapping `subprocess.Popen` (chained on top of the `gh` write guard) and the `socket` module:

- `git fetch`, `git pull`, `git push` and `git ls-remote` whose remote resolves (through `git ls-remote --get-url`, so
  `insteadOf` rewrites count) to anything other than a filesystem path, a `file://` URL or a loopback host.
- `socket.connect`, `connect_ex` and `getaddrinfo` for any non-loopback `AF_INET` or `AF_INET6` target.

What stays allowed: a local bare remote built in `tmp_path`, loopback connections and `AF_UNIX` sockets. There is no
opt-out marker; a test that needs a remote builds a local one.

The operation is refused before it starts and recorded, so the test fails at teardown even when the code under test
swallows the error. A test that expects a block clears the yielded list, as in `tests/test_network_guard.py`.

To stub a fetch correctly, patch the name where it is used, not where it is defined: for Stage 3, patch
`sandbox_executor.flow.stages.children._fetch_refspecs_error` and
`sandbox_executor.flow.stages.children.reconcile_with_origin`. The second matters as much as the first: with an
unreachable origin, reconciliation marks every child `origin_lookup_failed`, so Stage 3 logs `resuming` rather than
`running` and the test fails only in the container. The guard cannot see network calls that a child process other than
`git` makes, or a call that bypasses `subprocess.Popen`.

### Parallel execution

The unit selection runs under pytest-xdist with `-n auto --dist worksteal`, in `uv run task test`, in the unit workflow
and in `pytest_suite_command`. `auto` starts one worker per CPU. `worksteal` rebalances the uneven test durations better
than `load` or `loadfile`. The integration and stress selections stay serial (`-n` is not in `addopts`). A test that
runs under xdist must not depend on order, on the current working directory or on another test's state, and must never
write to a fixed path, the repository working tree or the real home directory: use `tmp_path`, `tmp_path_factory` or a
per-test patch of the default path. Parametrise ids must be identical in every worker, so never put a random value into
an id; give such a case a fixed `pytest.param(..., id=...)`.

To debug serially, either keep xdist loaded but start no workers, or disable the plugin:

```bash
uv run task test -n 0
uv run pytest -p no:xdist -m "not integration_test and not stress"
```

### The committed `uv.lock`

`apps/sandbox-executor/pyproject.toml` pins `requires-python = "==3.13.*"`, matching the root project and the
`python:3.13-slim` base image, so every interpreter writes the same bound into `apps/sandbox-executor/uv.lock`. The flow
runs its own `uv` calls (the executor's test run, the resolver's lint and test run, and the role containers) with
`UV_FROZEN=1`, so a stage never rewrites the lock. Frozen mode trusts the lock as it stands, so the resolver also runs
`uv lock --check` first and fails with a `LockfileMismatchError` naming `uv.lock` and `pyproject.toml` when they
disagree.

To regenerate the lock after a deliberate `pyproject.toml` change, use the `UV_VERSION` pinned in the `Dockerfile` under
Python 3.13, then commit the result:

```bash
cd apps/sandbox-executor
uv lock
uv lock --check
```

`test_uv_lock.py` runs `uv lock --check --offline` (skipped when `uv` or Python 3.13 is absent) and the `test-hygiene`
workflow runs the same check, so a lock that needs a rewrite fails in CI. A `uv.lock` change that no `pyproject.toml`
dependency or `requires-python` change explains is a defect: revert it with `git checkout <base> -- uv.lock`.
