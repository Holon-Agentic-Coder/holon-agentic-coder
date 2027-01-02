# Running Intent Creation via Docker

This guide explains how to run the Intent Creation role using the Docker sandbox environment.

The Intent Creator initializes a new development branch, appends the intent to the append-only ledger
`holon-knowledge/ledger/intents.jsonl`, and pushes the branch to the remote repository.

---

## Prerequisites

Before running the command, ensure you have:

1. Built the Docker images using the build script:
   ```bash
   ./apps/sandbox-executor/build_all_images.sh
   ```
2. Configured git access to GitHub on your host machine. The host fetches and pushes with its own credentials; the
   container never contacts the remote.

---

## 1. Prepare the Intent JSON File

Create a JSON file on your host machine (e.g., `intent.json`) representing the metadata for the intent you wish to
create.

### JSON Schema

- **`intent_id`** (string, optional): The intent's bare ID without `/_` (e.g., `I-1771890389-refactor-metrics`); the
  intent branch itself is `{intent_id}/_`. `branch` is a deprecated alias of `intent_id`; when both are given,
  `intent_id` wins. If neither is given, it will be automatically generated on the fly as `I-{timestamp}-{slug}`.
- **`slug`** (string, required if neither `intent_id` nor its deprecated alias `branch` is given): A short URL-safe
  identifier for the task.
- **`description`** (string, optional): A high-level description of what changes are being made.
- **`goal`** (string, optional): The target objective or test criteria.
- **`target_branch`** (string, optional): The base branch to check out and fork the new branch from (e.g. `develop`). If
  omitted, defaults to `main`.
- **`work_item`** (integer, optional): A positive GitHub issue number in the target repository. When set, the flow
  validates via `gh issue view` that the issue exists and is open (a missing or closed issue fails Stage 1 with an error
  naming the issue number) and copies the issue's title and body into `intent_data['work_item_context']` so the
  sandboxed role agents need no tracker access; Stage 1 writes no label. The linked pull request body carries
  `Closes #N`; decomposed sub-intents carry `Refs #N` on every child except the final one, which carries `Closes #N`. A
  halted flow releases the issue from the terminal path (`apply_terminal_gate` calls `release_flow_work_item(context)`),
  removing stale column-name status labels and never closing the issue: only the maintainer's merge closes it. A
  limit-parked flow keeps the issue untouched, and a failed GitHub call never changes the exit code (see
  [`git_flow.md`](../git_flow.md) for the detail). When GitHub is unreachable the validation only logs a warning and
  Stage 1 proceeds without the issue context. Intents without `work_item` behave exactly as before.
  `holon-knowledge/ledger/intents.jsonl` persists only the optional integer `work_item` field; no issue state is
  mirrored into the ledger.

### Example (`intent.json`)

```json
{
  "intent_id": "I-1771890389-refactor-metrics",
  "slug": "refactor-metrics",
  "description": "Clean up metrics estimators and configuration structure",
  "goal": "Refactor local metrics calculations to reduce entropy",
  "target_branch": "develop",
  "work_item": 815
}
```

---

## Recommended Execution Methods (Holon CLI)

> [!IMPORTANT] **Use the Holon CLI instead of raw `docker run` commands.** The CLI automatically discovers GitHub
> credentials and API keys, and the flow's host worktree, mounting them safely into the sandboxed container.

You can run the Intent Creator via any of the following standard pathways:

### Option A: Globally Installed Tool (`uv tool`)

If installed globally via `uv tool install ./apps/sandbox-executor` (from repository root) or
`uv tool install "git+https://github.com/Holon-Agentic-Coder/holon-agentic-coder.git@main#subdirectory=apps/sandbox-executor"`
(can pin `@main`, release `@<tag>`, or immutable `@<commit-sha>`):

```bash
holon intent intents/intent.json
```

### Option B: Ephemeral Execution (`uvx`)

Run on-demand without prior installation:

> [!WARNING] **Always specify `--from` when invoking via `uvx`.** Do not execute bare `uvx holon`. The package name
> `holon` is registered on public PyPI by an unrelated third-party project; omitting `--from` introduces a dependency
> confusion and namespace collision risk where `uvx` will attempt to download and run the third-party PyPI package.
> Additionally, local path invocations (`uvx --from ./apps/sandbox-executor`) must be run from the repository root.

```bash
# Run from local repository clone (must be run from repository root)
uvx --from ./apps/sandbox-executor holon intent intents/intent.json

# Or directly from remote Git repository (can pin @main, release @<tag>, or immutable @<commit-sha>)
uvx --from "git+https://github.com/Holon-Agentic-Coder/holon-agentic-coder.git@main#subdirectory=apps/sandbox-executor" holon intent intents/intent.json
```

### Option C: Repository Convenience Script (`./holon`)

Run from the repository root using the [`./holon`](../../holon) host wrapper:

```bash
./holon intent intents/intent.json
```

---

## Low-Level Execution (Manual `docker run`)

If you need to invoke Docker manually, run the following command, replacing the volume mount path with the path to the
JSON file you created.

> [!TIP] Use `"$PWD"` for mounting the volume to ensure compatibility across Bash, Zsh, and Fish shells. Avoid using
> `$(pwd)` in Fish shell as command substitution does not evaluate inside double quotes.

```bash
docker run --pull=never --rm \
  -e HOLON_ROLE=intent-creator \
  -v "$PWD/intents/intent.json:/tmp/intent.json" \
  -v <worktree>:/home/holon/.holon-sandbox/workspace \
  -e HOLON_TARGET_WORKTREE=/home/holon/.holon-sandbox/workspace \
  holon/orchestrator
```

The container never runs git against a remote. The host, with its own git credentials, fetches the base before the
container starts and pushes the committed branch after it returns, so no SSH key or agent is needed for the container.

### Argument Breakdown:

- **`-e HOLON_ROLE=intent-creator`**: Routes the entrypoint call to the Python intent creator module inside the
  container.
- **`-v /path/to/intent.json:/tmp/intent.json`**: Mounts your host-defined JSON file into the container at the expected
  path.
- **`-v <worktree>:/home/holon/.holon-sandbox/workspace`** and
  **`-e HOLON_TARGET_WORKTREE=/home/holon/.holon-sandbox/workspace`**: Bind-mounts the flow's host-provisioned
  `flow-<slug>` worktree at the sandbox workspace path. The intent creator works in place there and only commits; it
  never clones, fetches or pushes. The host fetches the base before the container starts and pushes the committed branch
  after it returns, using the host's own git credentials. Because no git command inside the container contacts a remote,
  no `ssh-agent`, SSH key or credential-helper is mounted or needed.

---

## 3. Verification

Once execution completes, you should verify:

1. A new remote branch has been created: `I-1771890389-refactor-metrics/_`.
2. The intent is appended to `holon-knowledge/ledger/intents.jsonl` on that branch with status `"proposed"` and a UTC
   `"created_at"` timestamp.
