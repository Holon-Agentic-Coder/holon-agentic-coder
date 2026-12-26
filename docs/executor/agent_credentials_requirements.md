# Agent Credentials & API Key Requirements

To maintain a secure and decoupled sandbox model, the Sandbox Executor does not hardcode api keys or sensitive
configuration files. Instead, it utilizes a multi-tier fallback system to retrieve and configure credentials at runtime
before starting any AI agent.

---

## The 3-Tier Fallback Contract

Credentials resolution follows three distinct fallback tiers, which are queried in sequence:

```mermaid
graph TD
    Start[Resolve Credentials] --> Tier1[Tier 1: Ephemeral Secret Bundle]
    Tier1 -->|Found| ApplyT1[Load key & unpack config_files]
    Tier1 -->|Not Found| Tier2[Tier 2: Environment Variables]
    Tier2 -->|Found| ApplyT2[Resolve GITHUB_TOKEN & HOLON_AGENT_KEY]
    Tier2 -->|Not Found| Tier3[Tier 3: Session Directory Mounts]
    Tier3 -->|Found| ApplyT3[Mount read-only host configs to container]
    Tier3 -->|Not Found| Fail[Validation Error: Exit 1]
```

### Tier 1: Ephemeral Secret Bundle

- **Source**: Resolved from the file path specified in `HOLON_SECRET_BUNDLE_PATH` (defaults to
  `/run/secrets/holon_auth.json`).
- **Use Case**: Typically used in automated CI/CD pipelines or orchestrated sandbox grids where credentials are
  provisioned dynamically for a single execution.
- **Handling**:
  - The executor reads and parses the JSON secret bundle. Container images must have `jq` installed to support
    credential extraction.
  - If `jq` is not found on `PATH` when a secret bundle is present, `role_dispatcher.sh` emits an actionable warning to
    `stderr` identifying the bundle path and noting that downstream agent authentication may fail, rather than silently
    skipping.
  - Skills and host scripts invoking `gh --jq` rely on the GitHub CLI's built-in Go parser/templating and do not require
    a host `jq` binary installed.
  - Parsing is resilient under `set -euo pipefail`: if the bundle contains malformed JSON, a warning is logged to
    `stderr` and container startup proceeds without terminating.
  - If the bundle includes an `api_key` or `token`, it is written to the `HOLON_AGENT_KEY` environment variable. The
    `claude` runner is the exception: it never consults `HOLON_AGENT_KEY`, so a bundle key is not promoted for it.
  - If the bundle includes a `config_files` dictionary, its key-value pairs (relative paths to file contents) are
    unpacked into the sandbox user's home directory.

#### Path Traversal Protection

During the unpacking of configuration files from the ephemeral secret bundle, a path-traversal safeguard is strictly
enforced to prevent malicious or malformed bundles from writing files outside the sandbox user's home directory (e.g.
overwriting `/etc/shadow` or `/usr/bin/`).

- **Validation Logic**:
  1. The target path is constructed via `os.path.abspath(os.path.expanduser(rel_path))`.
  2. The sandbox home directory is retrieved via `os.path.abspath(os.path.expanduser("~"))` and appended with a
     directory separator.
  3. The target path is verified to ensure it strictly starts with the resolved home directory prefix.
  4. If the target path attempts to write outside the home directory, a `ValueError` is raised, and the execution is
     aborted.

---

### Tier 2: Environment Variables

- **Source**: Environment variables forwarded directly to the container/process.
- **Key Variables**:
  - `HOLON_AGENT_KEY`: The primary API key or bearer token used by the agent runner. The `claude` runner does not use it
    (see [`claude`](#2-claude)).
  - `CLAUDE_CODE_OAUTH_TOKEN` and `ANTHROPIC_API_KEY`: The `claude` runner's credential variables. An explicit value
    wins over the OS keychain entry.
  - `HOLON_AGENT_OSS_MODE`: Set to `true` or `1` to run agents in offline or open-source modes without requiring
    external API keys.
  - `HOLON_AGENT_PROVIDER`: Specifies the target model provider (e.g., `openai`, `anthropic`, `google`).
  - `HOLON_AGENT_SETTINGS`: Custom JSON or file-path configurations passed directly to the agent.
  - `HOLON_AGENT_SKIP_PERMISSIONS`: Defaults to `true`; makes the `claude` and `antigravity` runners pass their
    permission-bypass flags on the command line. Only `1`, `true`, `yes` or `on` (case-insensitive) enable it; any other
    value, including an empty one, opts out.
  - `GITHUB_TOKEN` / `GH_TOKEN`: Authenticates `gh` API calls inside the container. Git fetches and pushes never run in
    a container: the host fetches and pushes with its own credentials. The `./holon` host CLI retrieves this token using
    `resolve_github_token()`, falling back to the local `gh` CLI credentials if not set in the environment. It reaches
    the container as described in
    [How the GitHub token reaches the container](#how-the-github-token-reaches-the-container).

#### How the GitHub token reaches the container

The token is kept out of every process's arguments, where `ps` and `/proc/<pid>/cmdline` could read it, and out of every
file inside the workspace:

1. **`0600` env-file.** `run_docker_container` splits the variables it forwards. A variable goes into a temporary docker
   `--env-file`, inserted right after `docker run`, when its name is classified as secret or when its `KEY=VALUE` text
   would be altered by the shared command redactor. Secret names are `GITHUB_TOKEN`, `GH_TOKEN`, `HOLON_AGENT_KEY`,
   `CLAUDE_CODE_OAUTH_TOKEN`, `ANTHROPIC_API_KEY`, `HOLON_MITM_WEB_PASSWORD` and any name the shared key regex
   recognises (for example `*_TOKEN`, `*_SECRET`, `*_PASSWORD` and `*_API_KEY`). Credential-shaped values include any
   value carrying URL userinfo with a password (a proxy or base URL in any scheme, or none, under any `HOLON_*` name),
   decided by a last-`@` userinfo rule, so a password holding a raw `/`, `?` or `#` is recognised whole.
   `HOLON_AGENT_SETTINGS` is classified by pattern, not by name: it goes into the env-file only when its value carries a
   credential shape (an `apiKey`, an `sk-ant-` key or an OAuth token key), so a credential-free settings JSON that spans
   several lines still works. Everything else stays on `-e`. The file is created with `mkstemp` and mode `0600` in the
   owner-only (`0700`) directory `~/.holon/tmp/env-files`. It is removed when the run ends, whether through success,
   failure, an early error, an exception or an interrupt. Files left behind by a killed run are swept after 24 hours.
   Docker reads the file on the client side, so no bind mount is needed. A value containing a line break is rejected
   with an error that names the variable but never the value, because the env-file format has no quoting. If the
   env-file directory or file cannot be created (an `OSError`, for example a read-only or foreign-owned `~/.holon`), the
   run stops with a clear error and a non-zero exit before `docker run`; the credentials never fall back to the argv.
   The [readiness probe](#readiness-probe-holon-doctor) builds its container environment with the same classifier
   (`is_secret_env_item`) and `write_env_file`: `HOLON_AGENT_KEY` and a credential-bearing `HOLON_AGENT_SETTINGS` travel
   in a `0600` env-file that is removed once the probe returns, times out or fails. A runner flag filled from such a
   variable (`claude --settings`) is passed as a `"${HOLON_AGENT_SETTINGS}"` reference through `sh -c` and expanded
   inside the container, so the value never reaches the host `docker run` argv.
2. **No git credentials in the container.** No git credential-helper (`GIT_CONFIG_*`) is injected and no `ssh-agent`
   socket is mounted. The role containers never clone, fetch, pull, push or run `ls-remote` against a remote; the host
   does that with its own credentials (see [Host-side fetch and push](#host-side-fetch-and-push)). `GITHUB_TOKEN` is
   forwarded for `gh` API calls only.

#### Host-side fetch and push

Every stage works in the host-provisioned `flow-<slug>` worktree bind-mounted into its container. The host fetches the
base before each container starts and pushes the committed branch after it returns (module
`sandbox_executor/flow/host_remote.py`; the standalone `holon intent`, `holon plan` and `holon execute` commands use
`cli/commands/_host_publish.py`). Nothing inside a container depends on an `ssh-agent`, SSH key, `known_hosts` or the
origin URL scheme, so a worktree whose `origin` is an SSH URL works. When the host cannot fetch or push, the stage error
names the operation, the branch and the remote (for example
`host push of '<branch>' through remote 'origin' failed: <detail>`), with credentials stripped.

#### Redaction of command and environment echoes

Every echoed command goes through one shared pattern set in `sandbox_executor.redaction`. This covers the host
`Executing: docker run ...` line, the in-sandbox `Running: ...` lines and their failure diagnostics, the planner's
agent-command echo, `git` failure messages and the mitmproxy sidecar's failure output. The same pattern set redacts
executor ledger records and agent output. Credentials are replaced with the fixed marker `*******`, while the
repository, branch and command shape stay readable (for example `https://*******@github.com/<org>/<repo>.git`). Never
add a second, divergent pattern set; extend that module instead. (The knowledge-record `CredentialRedactor` and the
mitmproxy wire-log addon, which runs inside the sidecar and cannot import the package, are pre-existing and separately
tested.)

**Redact before truncation.** Any echo that clamps its length redacts first, so a clamp can never keep a secret prefix.
The planner redacts each agent argument before its 100-character display clamp, and the executor redacts each argument
before its 250-character clamp.

The repository-wide test in `apps/sandbox-executor/tests/test_pre_commit_check.py` fails if any tracked file contains a
GitHub token shape or an `x-access-token:` URL credential.

#### Known gap: mitmweb dashboard password

`HOLON_MITM_WEB_PASSWORD` is kept out of the agent container's arguments and masked in every echo and in the sidecar's
spawn-failure diagnostics. However, it is still passed to the mitmproxy sidecar as `--set web_password=<password>` on
that container's `docker run` command line, so it is visible in the host process list while the sidecar starts. Moving
it off the command line (for example by mounting a `0600` mitmproxy `config.yaml` into the sidecar) is a tracked
follow-up. The dashboard is bound to loopback, so the exposure is limited to local process listings.

#### Known gap: `claude --settings` inside the container

The env-file keeps `HOLON_AGENT_SETTINGS` off the host `docker run` argv, but inside the container the value becomes an
argument of the `claude` process: the readiness probe's `sh -c` expands the `"${HOLON_AGENT_SETTINGS}"` reference, and
in the main run the in-container runner maps the variable to `--settings <value>` (`EnvMapping`). On a Linux host,
container processes appear in the host's process table, so a host `ps` or `/proc/<pid>/cmdline` can read a
credential-bearing settings value (an `apiKey` or an OAuth token) while that process runs. On Docker Desktop the
container runs inside a VM and the host process list does not show it. The risk is shared by the probe and the main run
and is pre-existing; the env-file routing did not introduce it. Passing the settings to `claude` as a file path instead
of inline JSON is the follow-up that removes it.

---

### Tier 3: Session Directory Mounts

- **Source**: Host credential directories mounted read-only (`:ro`) into the corresponding paths inside the container
  user's home folder (`/home/holon/`).
- **Use Case**: Enables seamless developer experience when executing containerized runs locally, reusing credentials
  stored on the host.
- **Mapping (Host -> Container)**:
  - **Antigravity**: `~/.gemini/antigravity-cli` -> `/home/holon/.gemini/antigravity-cli` & `~/.config/antigravity` ->
    `/home/holon/.config/antigravity`
  - **Claude**: `~/.config/claude` -> `/home/holon/.config/claude`
  - **Codex**: `~/.codex` -> `/home/holon/.codex`
  - **Pi**: `~/.config/pi` -> `/home/holon/.config/pi`

---

## Agent-Specific Requirements & Configuration Mappings

Each agent has specific command-line structures and validation routines:

### 1. `antigravity`

- **Binary**: `agy`
- **Command template**: `agy --model <model_name> --effort <HOLON_AGENT_EFFORT> -p <prompt>`
- **Effort Evaluation**: The `--effort` argument (e.g., `medium`, `high`) is resolved dynamically at runner execution
  time to support runtime environment changes.
- **Validation**: Requires `HOLON_AGENT_KEY` to be set, or an active session directory mounted to
  `/home/holon/.gemini/antigravity-cli` or `/home/holon/.config/gcloud`.

### 2. `claude`

- **Binary**: `claude`
- **Command template**:
  `claude --allow-dangerously-skip-permissions --permission-mode bypassPermissions --model <model_name> -p [--settings <HOLON_AGENT_SETTINGS>] <prompt>`
- **Permission bypass**: `HOLON_AGENT_SKIP_PERMISSIONS` (default `true`; only `1`, `true`, `yes` or `on`,
  case-insensitive, enable it and any other value, including an empty one, opts out) controls the two bypass flags, read
  each time the command is built. In print mode both are needed: the first only makes bypass available and the second
  selects it, otherwise every file write is refused. They are command-line parameters only and never part of the
  `HOLON_AGENT_SETTINGS` value or any settings file. The bypass is acceptable because the claude runner only executes
  inside a sandboxed role container.
- **Credential discovery**: The runner never consults `HOLON_AGENT_KEY`; `HOLON_AGENT_KEY` stays the channel for the
  other runners. The host resolves the credential in this order: an explicit `CLAUDE_CODE_OAUTH_TOKEN`, then an explicit
  `ANTHROPIC_API_KEY`, then the layered `HOLON_AGENT_OAUTH_TOKEN` (see `docs/environment_variables.md`), then the OS
  keychain entry with service `holon` and account `claude-oauth-token`. The keychain is asked only when no variable
  holds a value: on macOS with `security find-generic-password -s holon -a claude-oauth-token -w`, on Linux with
  `secret-tool lookup service holon account claude-oauth-token` (the Secret Service keyring). Any other platform has no
  store. There is no file fallback: when the entry is missing, or no store answers (tool missing, keychain locked, no
  secret service running), pre-flight fails closed with the store command of the platform. The value's format decides
  the in-container variable: an `sk-ant-oat` value (a subscription token from `claude setup-token`) is exported as
  `CLAUDE_CODE_OAUTH_TOKEN`, and any other value, such as an `sk-ant-api` key, as `ANTHROPIC_API_KEY`. The pair travels
  in the `0600` env-file, never on an echoed command line.
- **Validation**: Requires `CLAUDE_CODE_OAUTH_TOKEN` or `ANTHROPIC_API_KEY` to be set, or active session configuration
  mounted to `/home/holon/.config/claude`. The error names the keychain store commands and `claude setup-token`.
- **Storing the claude credential**: Run `claude setup-token`, then store the token with the command of the platform:

  ```bash
  # macOS
  security add-generic-password -U -s holon -a claude-oauth-token -w
  # Linux (Secret Service; secret-tool is part of libsecret)
  secret-tool store --label="Holon claude credential" service holon account claude-oauth-token
  ```

  Both commands prompt for the token, so it is neither a command-line argument nor part of the shell history. Running
  the command again replaces the entry.

- **Migration from the plaintext file**: Earlier versions kept the credential in `~/.holon/secrets/claude-oauth-token`.
  Discovery no longer reads that file. When it exists, pre-flight (`holon doctor`, and the pre-flight of `plan`,
  `execute` and `flow`) imports it once: the token is written to the keychain on the tool's standard input, read back,
  and the file is deleted only when the read-back returned the identical token. Pre-flight then prints one line on
  standard error, starting with `Imported the claude credential from ~/.holon/secrets/claude-oauth-token into`, that
  names the store and the delete. When the keychain already holds the identical token, nothing is written and the file
  is deleted all the same. In every other case (no usable store, a failed or unverified write, an entry that already
  holds a different credential, an unreadable file, a token with a character outside ASCII letters, digits and
  `._~+/=-`) the file is left untouched, the line says that it was not imported and is no longer read, and an existing
  keychain entry is never overwritten. After a failed write or with no usable store, store the token by hand and the
  next pre-flight deletes the file; when the file cannot be imported or the keychain holds a different credential, the
  line ends by asking for a manual delete once the keychain holds the wanted credential, because it is otherwise printed
  on every pre-flight. `--skip-preflight` and `HOLON_SKIP_PREFLIGHT` skip the migration together with the probe. The
  file is not read through the layered configuration either: a `HOLON_AGENT_OAUTH_TOKEN_FILE` reference that resolves to
  it (the line `.env.example` used to recommend), in `~/.holon/.env` or the process environment, is ignored on every run
  with `Warning: <origin>: ignoring HOLON_AGENT_OAUTH_TOKEN_FILE: ...`, whether the file was imported, kept or is
  already gone; remove that line. A reference to any other token file is still read and still takes precedence over the
  keychain entry. Deleting the file does not scrub backups or snapshots that still hold it; run `claude setup-token`
  again and store the new token when that matters.

- **Echo redaction**: The command echo replaces the entire `--settings` value with `<redacted>`, in the
  separate-argument, `=`-joined and `sh -c` forms, so no secret-bearing JSON reaches a log. The `HOLON_AGENT_SETTINGS`
  tunnel still carries other configuration but is not needed for authentication.

### 3. `pi`

- **Binary**: `pi`
- **Command template**: `pi -p --model <model_name> --provider <HOLON_AGENT_PROVIDER> <prompt>`
- **Session directories**: pi >= 0.84 keeps provider definitions in `~/.pi/agent/models.json`;
  `~/.config/pi/models.json` is the legacy location. **Only `models.json` is mounted**, never the directory around it,
  because that directory also holds `auth.json`, `sessions/` and `run-history.jsonl`, which a sandboxed agent must not
  read. Docker would create the missing parents of that file mount as root, so pi gets scratch `tmpfs` mounts for
  `/home/holon/.pi` and `/home/holon/.pi/agent` (and `/home/holon/.config/pi` for the legacy file) owned by uid and
  gid 1000. They are emitted before the read-only `models.json`, even when the host has none, so pi can create its
  sessions directory. Credentials, sessions and run history stay on the host.
- **Validation**: Requires `HOLON_AGENT_KEY` to be set, a mounted `models.json` (`/home/holon/.pi/agent/models.json` or
  the legacy path), or host-local model mode (see [Host-Local Model Endpoints](#host-local-model-endpoints)).

### 4. `opencode`

- **Binary**: `opencode`
- **Command template**: `opencode run --model <model_name> --agent <HOLON_AGENT_MODE> <prompt>`
- **Validation**: Requires the `HOLON_AGENT_KEY` environment variable.

### 5. `codex`

- **Binary**: `codex`
- **Command template**:
  `codex exec -m <model_name> [--oss] [--local-provider <HOLON_AGENT_LOCAL_PROVIDER>] [-c <HOLON_AGENT_CONFIG>] <prompt>`
- **Offline / Open-Source Mode**: If `HOLON_AGENT_OSS_MODE=true` is set, the `--oss` flag is appended, and API key
  validation is skipped.
- **Validation**: Requires `HOLON_AGENT_KEY` to be set, `HOLON_AGENT_OSS_MODE=true`, or an active credentials session
  directory mounted to `/home/holon/.codex`.

---

## Readiness Probe (`holon doctor`)

`holon doctor` resolves the runner and model (see
[Runner and model resolution](../agents.md#runner-and-model-resolution)) and sends **one minimal real prompt** ("Reply
with the single word OK.") through that runner inside its normal container. The container gets the same session mounts,
gateway host entries and network isolation as a real run, and the same credential mapping by the container dispatcher
(the `claude` probe carries the discovered claude variable instead of `HOLON_AGENT_KEY`). Credentials reach the probe
container the same way as a real run's, through a `0600` `--env-file` (see
[How the GitHub token reaches the container](#how-the-github-token-reaches-the-container)). The probe never runs git and
writes nothing to the repository or the ledgers.

```bash
holon doctor                                   # resolved runner and model
holon doctor --agent claude-agent --json       # structured output
holon doctor --timeout 120                     # default: HOLON_PREFLIGHT_TIMEOUT, then 60 seconds
```

Example output:

```text
Agent runner resolved to antigravity-agent (source: fallback, no --agent, HOLON_AGENT or harness marker)
Model resolved to gemini-3.8-flash-medium (source: table, default model for antigravity-agent)
Pre-flight antigravity-agent (gemini-3.8-flash-medium) via holon/agent-antigravity: QUOTA_EXHAUSTED
  exit code: 1
  hint: The provider reports exhausted quota or a rate limit. Wait for the quota to reset, or choose another runner with --agent or HOLON_AGENT.
```

After the probe report, `holon doctor` prints its environment section: the effective turn and stage budgets and, in
local-LLM mode, the model envelope and gateway probe (see
[`holon doctor` environment section](#holon-doctor-environment-section) below). With `--json` that section is carried as
`"environment": {"ok": <bool>, "lines": [...], "warnings": [...]}` next to `agent`, `model` and `preflight`, where
`warnings` repeats the section's `WARNING:` lines (empty when there are none). `holon doctor` exits `0` only when the
probe status is `ok` and the environment section found no local-LLM configuration error. Each part of the environment
section (budgets, model envelope, base-URL check, gateway probe) is isolated: an invalid configuration prints an
`Error:` line, and any unexpected exception prints
`WARNING: doctor <part> check failed unexpectedly (<ExceptionClass>); details withheld` instead of a traceback. Either
makes the exit code `1`, and `--json` still prints one valid document. The text report is written encoding-safe: any
character the terminal cannot encode (a lone surrogate, or a non-UTF-8 byte from the environment) is printed
backslash-escaped instead of raising `UnicodeEncodeError`; encodable text is printed unchanged.

| Status            | Meaning                                                                                                        | Remediation                                                                                                                                                                                                                                               |
| ----------------- | -------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `ok`              | Exit 0 with an answer; an `OK` reply wins over any logged noise.                                               | None.                                                                                                                                                                                                                                                     |
| `quota_exhausted` | `429`, `RESOURCE_EXHAUSTED`, quota or rate-limit messages.                                                     | Wait for the quota to reset, or choose another runner (`--agent`, `HOLON_AGENT`).                                                                                                                                                                         |
| `not_logged_in`   | No credential (for `claude`, no claude token or key) and no session to mount, or a login prompt.               | Set `HOLON_AGENT_KEY` or initialise and mount the session (Tier 3 above). For `claude`, store the credential in the OS keychain (see [`claude`](#2-claude)), or set `CLAUDE_CODE_OAUTH_TOKEN` (`sk-ant-oat...`) or `ANTHROPIC_API_KEY` (`sk-ant-api...`). |
| `expired_key`     | Expired or invalid key, `401`, `UNAUTHENTICATED`.                                                              | Renew `HOLON_AGENT_KEY` or re-authorise the mounted session.                                                                                                                                                                                              |
| `image_missing`   | Engine exit `125` with `No such image`: Holon passes `--pull=never`, so a missing local image is never pulled. | Build the image in a Holon checkout with `make build-images`. The status is not retried and starts no outage wait or cooldown.                                                                                                                            |
| `unknown`         | Anything else, including a timeout or a rejected model name.                                                   | Read the redacted output; check `--model` / `HOLON_MODEL` and the image.                                                                                                                                                                                  |

Probe output is redacted before it is printed. A timeout usually means the runner is waiting for an interactive login.

Role containers and the probe always run with `--pull=never`, so only locally built images ever receive credentials. A
role launch that exits `125` while `docker image inspect` reports the image missing prints a refusal naming the image
and `make build-images`, and exits `1`, so the transient container retry does not repeat it.

### Gating of `plan`, `execute` and `flow`

`holon plan`, `holon execute` and `holon flow` run the same probe straight after resolving the runner and before any
container run, intent branch, push, checkpoint or ledger row. A status other than `ok` aborts the command with a
non-zero exit code. `holon flow --dry-run` never calls an agent, so it skips the probe. A flow resumed from
`--checkpoint` is probed with the checkpoint's recorded runner and model unless `--agent` or `--model` overrides them;
`--agent` without `--model` switches to the new runner's model (`HOLON_MODEL`, then its default) rather than keeping the
checkpoint's. `--from-stage` without a checkpoint resolves the runner as a fresh run does. A flow that resumes at
`review` or `calibrate` reaches no stage that calls the runner, so it skips the probe.

- `--skip-preflight` skips the probe for one command.
- `HOLON_SKIP_PREFLIGHT=1` skips it for every command, for example in CI. The host sets it for the containers it
  launches, so nested invocations never probe again.

Notes:

- Each probe costs one minimal real model call.
- With `--token-reduce`, the probe still goes straight to the provider; it does not start the proxy sidecar.
- In host-local model mode for `pi-agent` there is no provider quota or login to check, so the probe is skipped and
  reported as `ok`.

## Host-Local Model Endpoints

An inference server running on the host (vMLX, Ollama, LM Studio, vLLM, llama.cpp, SGLang) is unreachable from the
sandbox under its natural address: container loopback is the container itself, and the host's own LAN address is not
routable inside the container namespace. The only address that works is the Docker gateway, `host.docker.internal`,
which `holon` now maps with `--add-host=host.docker.internal:host-gateway` on every run so the behaviour is identical on
Docker Desktop and Linux.

Enable it explicitly:

| Variable                 | Purpose                                                                                                           |
| ------------------------ | ----------------------------------------------------------------------------------------------------------------- |
| `HOLON_LOCAL_LLM=1`      | Opt in. Never inferred from the contents of a config file.                                                        |
| `HOLON_LOCAL_BASE_URL`   | Endpoint used when the host has no `models.json` to copy (must include scheme, e.g. `http://localhost:11434/v1`). |
| `HOLON_LOCAL_PROVIDER`   | Provider name for the generated config (falls back to `HOLON_AGENT_PROVIDER`, then `local`).                      |
| `HOLON_LOCAL_MODELS`     | Comma-separated model ids served by that endpoint (required with `HOLON_LOCAL_BASE_URL`).                         |
| `HOLON_HOST_LOCAL_HOSTS` | Comma-separated authorities that may be rewritten (for example the host LAN IP).                                  |

When opted in, `holon` builds a temporary agent directory for the container. Local mode currently applies to the **pi**
runner only; with any other `--agent` it is ignored with a warning, because the artifact produced is a pi agent
directory.

1. The host `models.json` is read from `~/.pi/agent` (falling back to `~/.config/pi`), or synthesized from
   `HOLON_LOCAL_BASE_URL` / `HOLON_LOCAL_MODELS` when absent. A present file goes through one validated loader
   (`local_llm.load_models_json`) used by the run path and `holon doctor` alike: at most 1 MiB, strict UTF-8, JSON with
   integers of at most 19 digits, finite numbers only and at most 64 levels of nesting, and the shape Holon reads
   (`providers` an object of provider objects; `baseUrl`, `apiKey` and `api` strings; `models` a list of objects with a
   non-empty string `id`, `contextWindow` and `maxTokens` integers from 1 to 2147483647, and a boolean or string
   `reasoning`). Every string and key must be valid Unicode: a lone surrogate escape such as `\ud800`, which
   `json.loads` would accept, is rejected. An invalid file is never skipped: the run aborts with `LocalLLMConfigError`
   naming the file and the field or failure class, never a value from the file. The string settings
   (`HOLON_LOCAL_BASE_URL`, `HOLON_LOCAL_PROVIDER`, `HOLON_AGENT_PROVIDER`, `HOLON_LOCAL_MODELS`,
   `HOLON_HOST_LOCAL_HOSTS`, `HOLON_REASONING_MODE`, `HOLON_CONTEXT_RESERVE_TOKENS`, `HOLON_LOCAL_CONTEXT_WINDOW`) must
   likewise be UTF-8 text; a non-UTF-8 byte is an `Error:` naming the variable, never its value, on the run path and in
   `holon doctor` alike.
2. Each provider `baseUrl` is rewritten to the gateway **only if** its authority is loopback (the whole `127.0.0.0/8`
   range and `::1`, not merely `127.0.0.1`) or explicitly declared in `HOLON_HOST_LOCAL_HOSTS`. Every other field of a
   kept provider is preserved.
3. **Providers that are not host-local are dropped from the generated file.** It is mounted into the sandbox, so copying
   a cloud provider would carry its literal `apiKey` across that boundary for an endpoint the run cannot use. If no
   provider qualifies, the synthesized endpoint is used instead.
4. The directory is mounted read-write at `/home/holon/.holon-pi-agent` and exported as `PI_CODING_AGENT_DIR`; the host
   `models.json` is deliberately **not** mounted. Modes are set for the container user (uid 1000), not the host user --
   `0777` directory and `0644` file, applied at creation time rather than tightened afterwards -- and are safe precisely
   because step 3 keeps credentials out of the file.
5. Because the endpoint now resolves through the gateway, it is added to `NO_PROXY` when the token-reduction sidecar is
   active; local traffic is therefore never intercepted, cached, or recorded in the wire logs. With the sidecar the bare
   `host.docker.internal` name is exempted as well, since some `NO_PROXY` implementations compare hostnames only; that
   widening is skipped when an external proxy is itself reached through `host.docker.internal`, where it would disable
   proxying altogether.
6. If local mode cannot be satisfied (no host config and no `HOLON_LOCAL_BASE_URL`/`HOLON_LOCAL_MODELS`), the run aborts
   with an actionable error instead of starting an agent that could only fail later.

> [!WARNING] **No blanket RFC1918 rewriting.** Loopback and explicitly declared authorities only. A genuinely remote
> inference box on the same LAN must keep its address; silently redirecting it onto the host machine would change which
> model produced the agent's output without any signal that it had.

Because a local endpoint needs no provider credential, `validate()` accepts local mode in place of `HOLON_AGENT_KEY` for
**pi** -- the parity `codex` already had through `HOLON_AGENT_OSS_MODE`. The gate is pi-only on purpose: no other runner
receives the generated configuration, so a bypass for them would only convert a clear credential error into a confusing
mid-run failure. The opt-in alone is not sufficient either: an actual endpoint (`PI_CODING_AGENT_DIR` or
`HOLON_LOCAL_BASE_URL`) must be present, so a stray flag cannot mask a missing cloud key.

#### Model Envelope

Long authoring turns on local models used to stop at whatever output limit the agent assumed, because the generated
`models.json` carried only bare model ids. `prepare_agent_dir()` now gives every model entry an explicit envelope after
the rewrite above (the loopback and allow-list rewrite, `NO_PROXY` scoping and `PI_CODING_AGENT_DIR` are unchanged):

| Variable                       | Default | Purpose                                                                                 |
| ------------------------------ | ------- | --------------------------------------------------------------------------------------- |
| `HOLON_LOCAL_CONTEXT_WINDOW`   | (none)  | Context window for model entries that declare no `contextWindow` (synthesised configs). |
| `HOLON_CONTEXT_RESERVE_TOKENS` | `4096`  | Tokens kept free for the prompt: `maxTokens` may not exceed `contextWindow` minus this. |
| `HOLON_REASONING_MODE`         | `off`   | Reasoning mode for the generated entries: `off`, `minimal`, `low`, `medium` or `high`.  |

- **`maxTokens`.** When a model entry has no `maxTokens`, it is synthesised as `min(16384, contextWindow // 4)` and the
  model id, value and reason are logged. A host value is kept unless it is a bool, not an integer, zero, negative, above
  2147483647 or larger than `contextWindow - HOLON_CONTEXT_RESERVE_TOKENS`, in which case the run aborts with
  `LocalLLMConfigError` naming the model and the field. A model with no `contextWindow` uses
  `HOLON_LOCAL_CONTEXT_WINDOW`; without either the run aborts rather than guessing a window, so configs synthesised from
  `HOLON_LOCAL_MODELS` need `HOLON_LOCAL_CONTEXT_WINDOW`.
- **Reasoning mode.** Resolved from `HOLON_REASONING_MODE`, then the host model entry, then `off` (the least-thinking
  mode, used by default for authoring stages). A host entry with `reasoning: false` always resolves to `off`, even when
  `HOLON_REASONING_MODE` asks for more (a warning is logged), because the model is declared unable to reason; a host
  string mode must be one of the allowed values. pi's `reasoning` field is a boolean capability flag, so the generated
  entry carries `reasoning: true` unless the mode is `off`, and the agent directory's `settings.json` sets
  `defaultThinkingLevel` to the least-thinking mode among the models. The mode and its source are logged.

##### `holon doctor` environment section

This is the environment section of the single `holon doctor` command, printed after the
[readiness probe](#readiness-probe-holon-doctor) report. It runs on the host and writes nothing. It prints the effective
budgets (see [Turn and Stage Budgets](../budgets.md)) and, when `HOLON_LOCAL_LLM` is enabled, for every model:

```text
model=<id> context=<n> max_tokens=<n> source=host|synthesised
reasoning=<mode> source=env|host|default
```

It then probes `<scheme>://<host>:<port>/health` once for each distinct host-side (pre-rewrite) server, with a 2 s
timeout and no proxy (providers that share a host and port, such as `/v1` and `/anthropic` on one server, share one
probe and one line), and prints `gateway=<url> prefill_cache=off|cold|warm` followed by any memory figures the server
reports. The cache is `off` when the server reports it disabled, `cold` when it is enabled with zero cached entries or
tokens, and `warm` otherwise; an unreachable server or an unrecognised response prints `prefill_cache=unknown` and never
fails the command. A `WARNING` line is printed when an emitted `maxTokens` exceeds the
`effective_defaults.max_output_tokens` of the server that serves that model, or when a model's `contextWindow` exceeds
that server's `max_prompt_tokens` (read from `effective_defaults` or the top level of the response); a model is never
compared with another server's limits. Only loopback or `HOLON_HOST_LOCAL_HOSTS` authorities are ever probed, and only
over `http` or `https` (a `file://` or `ftp://` `baseUrl` is skipped): redirects are refused, at most 1 MiB of the
response is read (a larger one prints `prefill_cache=unknown`), and the probe URL is rebuilt from host and port only, so
userinfo in a `baseUrl` is never sent or printed. A host-side base URL that cannot be parsed at all (an unbalanced `[`,
a bad port, an empty host, or no `scheme://`) is not probed either; the section prints
`WARNING: <source> is not a parseable URL, so its server is not probed (value withheld)`, naming only
`HOLON_LOCAL_BASE_URL` or the host `models.json` provider whose `baseUrl` it is, never the value, and the command does
not fail on it.

The `prefill_cache` value is moved by settings on the gateway. The table lists each lever with its usual label and its
effect on the value.

| Lever                         | Usual label (vMLX example) | Effect on `prefill_cache`                                                                                                                                                                                              |
| ----------------------------- | -------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Prefix cache enable switch    | Enable Prefix Cache        | The value is `off` while the switch is disabled; enabling it is what leaves `off`, and a freshly enabled cache reads `cold` until it holds entries.                                                                    |
| Disk block cache budget (SSD) | disk block cache budget    | Together with the keep-warm window it decides whether cached entries survive between flow turns: a cache whose entries were evicted or never filled reads `cold`, one whose entries are retained and hit reads `warm`. |
| Keep-warm TTL window          | keep-warm TTL              | The same survival rule from the time side: entries that expire before the next turn leave the cache `cold`, entries kept past it leave it `warm`.                                                                      |
| Prefill step size             | `prefillStepSize`          | Changes prefill throughput and the reported memory figures, never the `off`, `cold` or `warm` state.                                                                                                                   |
| Prefill batch size            | `prefillBatchSize`         | The same as the step size: throughput and memory figures only, never the state.                                                                                                                                        |

These are gateway-side settings. They are changed in the gateway's own settings or UI and are never read or written by
Holon. The doctor only reports what the gateway health endpoint exposes: the `prefill_cache` section, its enabled flag,
its entries and cached tokens, and the memory figures. Names vary by gateway, so the table gives the generic lever and a
usual label, with vMLX as one example. A cold prefill is much slower than a warm hit, so a value that stays `cold` or
`off` between flow turns is worth fixing on the gateway.

The section also reports the GitHub token the flow hands to the sandbox (`GITHUB_TOKEN`, then `GH_TOKEN`, then
`gh auth token`), never its value:

```text
github_token=<classic|oauth|fine-grained|app|user-to-server|unknown> source=<GITHUB_TOKEN|GH_TOKEN|gh> scopes=<list|none|unverifiable>
```

or `github_token=none (set GITHUB_TOKEN or run gh auth login)`. A classic (`ghp_`) or `gh` OAuth (`gho_`) token's scopes
come from the `X-OAuth-Scopes` header of one `GET https://api.github.com/user`. When they are known and lack `workflow`,
a `WARNING` line says that plans touching `.github/workflows/**` will fail before Stage 3 and names the fix,
`gh auth refresh -h github.com -s workflow` (a token set in the environment must instead be regenerated with the
`workflow` scope). A fine-grained (`github_pat_`), app (`ghs_`) or user-to-server (`ghu_`) token is not governed by
OAuth scopes (nor is an empty scopes header from any other non-classic token), so its scopes are `unverifiable` and a
`WARNING` line asks for the Workflows read/write permission; a failed request is unverifiable too. These warnings never
change the doctor's exit code. The same report drives the Stage 3 token scope pre-flight (see
[git_flow.md](../git_flow.md#flow-equivalence-guarantee)).
