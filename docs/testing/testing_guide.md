# Executing Unit and Integration Tests

This guide explains how to execute the unit and integration tests, run linting and format checks, and troubleshoot
environment issues in the Holon Agentic Coder repository.

---

## Unit Test Hermeticity

A unit test must be hermetic and must never assert a property of the live repository checkout. Whole-tree repository
checks (for example, `scripts/check_module_budgets.py` run against the real checkout) belong in the hygiene CI gate,
never in the unit test selection; when a unit test needs to cover such a check, it exercises the same code path against
a `tmp_path` synthetic repository instead.

---

## 1. Running Tests

Testing is managed using `pytest`. The test suite includes both unit tests and docker-based integration tests.

### Running the Entire Test Suite

To run all tests (unit and integration tests), run the following command from the workspace root:

```bash
uv run pytest
```

Expect a full serial local run of `uv run pytest` to take about 25 minutes when the `stress`-marked nested hermetic
canary (`test_sandbox_hermetic_guard`) is included, because it re-runs the unit suite in a child process. For a fast
local run without the nested canary, pass `-m "not stress"` or use `uv run task test` (see below).

> [!NOTE] **Why `PYTHONPATH` is not necessary:** Because this repository is configured as a `uv` workspace, `uv`
> automatically resolves local package dependencies. Specifically, the root `pyproject.toml` lists
> `"apps/sandbox-executor"` as a workspace member and sets its source path:
>
> ```toml
> [workspace]
> members = ["apps/sandbox-executor"]
>
> [tool.uv.sources]
> sandbox-executor = { path = "apps/sandbox-executor" }
> ```
>
> This configuration allows `uv run` to resolve module imports directly from the active source files
> (`apps/sandbox-executor/src`) without needing any manual `PYTHONPATH` overrides.

### Running Specific Tests

You can filter tests by their pytest markers (such as `integration_test` or `stress`) or by target files:

- **Run only integration tests:**
  ```bash
  uv run pytest -m integration_test
  ```
- **Skip the nested hermetic canary (`test_sandbox_hermetic_guard`):**
  ```bash
  uv run pytest -m "not stress"
  ```
- **Run only unit tests (excluding integration tests):**
  ```bash
  uv run pytest -m "not integration_test"
  ```
  Note that this still includes `stress`-marked tests such as `test_sandbox_hermetic_guard`.
- **Run the unit selection the way CI does (in parallel, with pytest-xdist):**
  ```bash
  uv run task test
  ```
  This runs `pytest -n auto --dist worksteal -m "not integration_test and not stress"`, which skips both Docker-based
  integration tests and the `stress`-marked nested hermetic canary (`test_sandbox_hermetic_guard`). To debug serially,
  use `uv run task test -n 0`, or disable xdist with
  `uv run pytest -p no:xdist -m "not integration_test and not stress"`.
- **Repeated runs:** by default, run the affected tests first with `uv run pytest <paths>`, then the full suite once
  with `uv run task test`. Repeat runs only when the intent requires measuring performance or timing behaviour
  (test-suite speed, a timing-sensitive or flaky test, a stated performance target). Take N from the intent, or state N
  and the reason; never open-ended or "many" runs. Every repetition runs with `-n auto --dist worksteal`, including runs
  under CPU load; run serially only when serial behaviour is itself the measurement, and then once. Report each run's
  pass/fail count and pytest-reported time, plus the median, from real runs only, and never re-measure a commit that
  already has a recorded figure. For scale: two test files took about 30 s per serial run under CPU load, against 16.97
  s under `-n auto`.
- **Run a specific test file:**
  ```bash
  uv run pytest apps/sandbox-executor/tests/test_planner.py
  ```

### Default Targeted Test Mode in `holon flow`

By default, `holon flow` runs targeted tests in both the execute and review stages—only the tests named by the plan or
review findings plus the tests that import the changed modules—and never starts the full suite on the host.
Merge-request CI runs the complete suite before merge; without PR CI or with an empty targeted selection, review ends as
`NOT_MEASURED` and halts before approval. Pass `--full-execute-tests` and/or `--full-review-tests` to opt into full host
suite runs, and pass both when using `--background-test-measurement`.

Without pull request CI, pass both full-suite switches (`--full-execute-tests --full-review-tests`). As long as either
stage is targeted, the unit step rule applies: the review inspection, the final head check and the terminal gate take a
head as tested by CI only when the `Run unit tests` step of the `unit (ubuntu-latest)` job ran and passed on that head,
or on an earlier head that differs from it only in ledger, plan, calibration or execution-notes paths. A child flow into
a plan branch is the one exemption; see the [sandbox executor README](../../apps/sandbox-executor/README.md#holon-flow).

In a targeted turn the scoped pytest guard refuses full-suite commands. A run that collects 85 percent or more of the
test files passes only when every positional argument is a test file and either a single file is collected, every
collected file is named in the recommended targeted command of the turn or, in a turn with no recommended command, at
most 100 files are collected. So a turn with no recommended command can run up to 100 test files named one by one, which
in a small repository is the whole suite. A run without paths, `task test`, a test root, a directory and `-k` or `-m`
without file names stay refused. Run a test file that a plan adds in a `uv run pytest <path>` command of its own. The
guard also fails every test marked `stress`, even when its file is named on its own, because such a test starts the
whole suite itself; add `-m "not stress"` to deselect them.

#### Whole-Tree Scanning Tests in Targeted Mode

Tests that scan the whole source or test tree (and can therefore break from any module change even when not selected by
import-graph impact) are listed in `holon-config/hygiene/whole_tree_tests.json`. With targeted test mode enabled, the
execute stage, the review resolver, and the combined/consolidated review tree each run the listed files in a parallel
`pytest` run of their own (`-n auto --dist worksteal -m "not integration_test and not stress"`) alongside the affected
tests before pushing. Any failure that matches an identical failure on `main` is cleared and logged; new failures in the
execute stage or review resolver return to the agent of the same stage run with the failing test name and message.

When adding a new test that scans the repository, package, or test tree, add its repository-relative POSIX path to
`holon-config/hygiene/whole_tree_tests.json` and verify the registry with
`uv run pytest apps/sandbox-executor/tests/test_whole_tree_tests_registry.py`. The registry test statically enforces
completeness, existence, uniqueness, unit-selection membership, and the 4-core timing budget (`<= 90` seconds).

---

## 2. Running Linting and Format Checks

Formatting and code quality are managed using `ruff`.

### Linting Checks

To run the static analysis checks:

```bash
uv run task lint
# Or directly:
uv run ruff check .
```

To automatically fix any autofixable linting issues:

```bash
uv run ruff check --fix .
```

### Formatting Checks

To check if the files comply with the codebase format guidelines:

```bash
uv run ruff format --check .
```

To automatically reformat the codebase:

```bash
uv run task format
# Or directly:
uv run ruff format .
```

---

## 3. Managing the Environment & Troubleshooting

### Dealing with Stale Code

If the virtual environment caches a previous build and `pytest` fails to see your local code updates (causing unexpected
`AttributeError` or missing code errors), clean the environment caches:

```bash
uv run task clean
```

_Note: This command clears all python cache directories (`__pycache__`), test caches (`.pytest_cache`), and removes the
root `.venv`. You should run `uv sync` afterwards to re-initialise a clean environment._

### Re-syncing Workspace Dependencies

To recreate and align your local virtual environment:

```bash
uv sync
```

> [!IMPORTANT] **Single Virtual Environment Rule:** Always use the `.venv` located at the root of the workspace. Do NOT
> run commands that initialise a separate virtual environment inside subdirectories (e.g.,
> `apps/sandbox-executor/.venv`), as this will cause package resolution mismatches.

## Stage 4 pre-push test failures

When the resolver's pre-push `uv run task test` fails, the halt message reads
`Resolver pre-push test failed (exit code N); failed: <ids> (+K more); full output: <path>: <excerpt>`. It names at most
10 failed test ids (about 600 characters) and stays within 2000 characters. The excerpt is summary-first: the
`short test summary info` section plus the final counts line (for example `2 failed, 198 passed in 12.34s`), or the tail
of the output when there is no such section, never the progress dots at its head. The gate sets `PYTEST_ADDOPTS` to
include `-rfE` unless it already reports failures and errors. The complete output is redacted once, before anything is
kept, and written to `.holon/review/verification/test.log` in the workspace. That directory is git-ignored, so it is
never committed. Lint failures and missing tools keep their earlier messages.

The rejected attempt is kept too. Before the container exits, the resolver's uncommitted changes (new files included,
the ledger and `.holon/` excluded) are saved as `.holon/review/rejected/iter-N.patch`, beside an `iter-N.json` record of
the failing tests, the summary and the head they were made on. The workspace is bind-mounted, so the host can read both.
The real git index is never altered: the diff uses a temporary copy of it. The patch is redacted before it is capped at
200,000 characters and written. The resolver result carries the optional `rejected_patch`, `failed_tests` and
`test_summary` fields, and the host appends one failed `ACT-RES` action row (label `rejected-attempt`) with
`rejected_patch`, `failed_tests` and the summary as `error_context`. The next resolver pass on the same head gets a
"Previous attempt failed verification" prompt section with the failing tests, the summary and the redacted, capped diff,
and is told not to repeat that change. A passing test run clears the saved attempts.
