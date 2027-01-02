# Docker Buildx Bake Migration

This document outlines the rationale, architecture, and performance benefits of migrating the Holon image build system
to Docker Buildx Bake (`docker-bake.hcl`).

---

## The Previous Build Setup

Previously, image builds were managed by a custom shell script (`build_all_images.sh`) that:

1. Built the base image (`holon/base`) sequentially.
2. Launched background parallel Bash subprocesses to build the remaining 9 images (`orchestrator` and 8 agents).
3. Attempted to load images into the local Docker daemon engine sequentially using `docker buildx build`.

### Limitations of the Previous Approach

- **Lack of a Global Dependency Graph:** Each parallel subprocess executed a separate, isolated `docker buildx build`
  command. Buildx had no awareness of the overall project graph, leading to redundant work and resource contention.
- **Local Engine Import/Export Overhead:** Downstream agent stages had to wait for the base image to be fully loaded
  into the local Docker daemon before they could begin building.
- **Cache Pollution & Overlap:** Remote cache targets (`type=gha`) shared overlapping parameters, causing cache uploads
  to conflict or overwrite one another in parallel.
- **Resource Management:** Concurrency had to be hardcoded in Bash, which is fragile and does not scale well across
  different machine sizes (local dev vs. CI runners).

---

## The Solution: Docker Buildx Bake

Docker Buildx Bake allows defining the entire project build configuration in a declarative High-Level Configuration (
HCL) file: `docker-bake.hcl`.

### Key Benefits

### 1. Directed Acyclic Graph (DAG) Execution

BuildKit compiles all targets into a single dependency tree. It resolves which stages to execute concurrently,
optimising CPU usage and maximising build parallelisation.

### 2. In-Memory Context References (`target:base`)

Instead of referencing parent images from the local Docker engine registry, downstream targets reference parent build
states in memory:

```hcl
target "agent-pi" {
  inherits = ["common"]
  contexts = {
    holon-base = "target:base"
  }
}
```

This bypasses importing and exporting intermediate base layers to disk, significantly reducing disk I/O.

### 3. Unified Cache Scope

The entire project is assigned a single unified remote GHA cache scope (`holon-sandbox-executor`):

```hcl
cache-from = CI == "true" ? ["type=gha,scope=holon-sandbox-executor"] : []
cache-to = CI == "true" ? ["type=gha,mode=max,scope=holon-sandbox-executor"] : []
```

This ensures BuildKit can match parent (`holon-base`) and child layer metadata correctly, enabling full layer caching
across targets and preventing cache thrashing.

---

## How to Run the Build

The wrapper script `build_all_images.sh` has been simplified to delegate directly to Docker Buildx Bake:

```bash
# Build all images locally (loaded into local Docker daemon)
./apps/sandbox-executor/build_all_images.sh

# Build with logs timestamped
./apps/sandbox-executor/build_all_images.sh --output-log

# Build without cache
./apps/sandbox-executor/build_all_images.sh --no-cache
```

At its core, the script executes:

```bash
docker buildx bake -f apps/sandbox-executor/docker-bake.hcl --load
```

### Build the Images from an Installed Holon

An installed `holon` package carries the build inputs, so these commands need Docker with Buildx but no repository
clone. All images are built locally:

```bash
# Build the missing and stale images of the configured runner, with the base and orchestrator images
holon setup

# Do the same for a named runner, or for every runner
holon setup --agent claude
holon setup --all

# The same build under another name, with the same options
holon images build --all

# List every image as present, missing or stale; builds nothing
holon images status
```

Without `--agent`, the runner comes from `HOLON_AGENT`, then from the detected harness agent. The targets for the
runners are listed in the default group of [docker-bake.hcl](../docker-bake.hcl).

Each image built this way gets the label `org.holon.build-context-digest`, a digest over every file of the build
context. The digest decides whether an image is up to date, because the commit in `org.holon.source-commit` does not
show uncommitted changes and also changes when no build input did. An image has one of three states:

- **present**: the digest label matches the current build inputs.
- **missing**: Docker has no image with this name.
- **stale**: the image has no digest label, was built from other build inputs, or has no full commit in
  `org.holon.source-commit` although the commit is known.

In a checkout, the build context holds only files that git tracks, with their current content. Run `git add` for a new
source file before you build. If git cannot list these files, the command stops with an error and builds nothing.

`make build-images` and `build_all_images.sh` do not set the digest label. After either of them, the next `holon setup`
therefore builds its images once more, mostly from the layer cache.

Before a run, an installed package compares the runner image's `org.holon.build-context-digest` label against the digest
of its packaged build context using the same staleness rule as `holon setup`, without git or network access. When the
image is stale, `holon doctor`, `holon plan`, `holon execute`, `holon flow` (which stops without building), and
`holon launch-check` (which reports the `runner_image` gate as `blocked` and exits `1`) report the image, both digests,
and `holon setup --agent <runner>` as the fix.

In an engine checkout (including an editable install), pre-run checks keep using the `org.holon.source-commit` git
check, `holon flow` keeps its automatic rebuild, and `holon launch-check` keeps the `rebuilds` status.

---

## Build Performance Benchmarks

Buildx Bake compiles the dependency graph of all seven images into a unified DAG, running independent target builds
concurrently while sharing intermediate base layers in memory. The table below outlines benchmark comparisons between a
cold build (`--no-cache`) and an incremental cached build:

| Target Image              | Cold Build (`--no-cache`) | Incremental Cached Build | Primary Bottleneck / Activity                       |
| ------------------------- | ------------------------- | ------------------------ | --------------------------------------------------- |
| `holon/base`              | ~72s                      | ~0.4s                    | Node.js / Python base layer compilation, apt pkgs   |
| `holon/orchestrator`      | ~4s                       | ~0.2s                    | Entrypoint script injection & source packaging      |
| `holon/agent-claude`      | ~38s                      | ~0.5s                    | `@anthropic-ai/claude-code@2.1.302` npm install     |
| `holon/agent-codex`       | ~24s                      | ~0.4s                    | `@openai/codex@0.163.0` npm install                 |
| `holon/agent-opencode`    | ~31s                      | ~0.4s                    | `opencode-ai@1.19.3` npm install                    |
| `holon/agent-pi`          | ~35s                      | ~0.5s                    | `@earendil-works/pi-coding-agent@1.3.0` npm install |
| `holon/agent-antigravity` | ~29s                      | ~0.4s                    | Antigravity CLI installer execution                 |
| **Total Build & Load**    | **~118s (concurrent)**    | **~2.8s (DAG eval)**     | Local daemon export & layer loading                 |

### Base Image Contents: Pinned uv

`holon/base`, and so every agent image and the orchestrator, ships `uv` and `uvx` in `/usr/local/bin`, on the `PATH` of
the `holon` user. The Stage 4 resolver needs them for its pre-push verification (`uv run task lint` and
`uv run task test`). The version is pinned once, by the global `UV_VERSION` build argument at the top of the
`Dockerfile`, and the binaries are copied from the official `ghcr.io/astral-sh/uv:${UV_VERSION}` image through the
`uv-bin` source stage (not a build target). The base stage runs `uv --version` as the `holon` user, so an image without
a working uv fails to build.

Both external base images, `ghcr.io/astral-sh/uv:${UV_VERSION}` and `python:3.13-slim`, are pinned by their
multi-architecture image index digest (`tag@sha256:...`), so a retagged upstream image cannot change the role
containers. Docker resolves `tag@digest` by the digest alone, so changing `UV_VERSION` requires updating the uv image
digest in the same edit of the `Dockerfile`; read it with `docker buildx imagetools inspect ghcr.io/astral-sh/uv:x.y.z`.
A bake override such as `--set '*.args.UV_VERSION=x.y.z'` on its own no longer changes the uv binary. Bumping the python
image follows the same rule: update the tag and its digest together. `tests/test_dockerfile_base_digests.py` fails when
any external `FROM` image lacks a `@sha256:` digest.

---

## Layer Caching & BuildKit Mount Scoping

Buildx Bake leverages dedicated BuildKit cache mounts and unified remote cache scopes to maximise build efficiency
without cross-target contamination:

1. **Per-Agent Isolated Cache Mounts**: Each agent stage specifies an isolated npm cache mount
   (`--mount=type=cache,id=npm-<agent>,uid=1000,gid=1000,target=/home/holon/.npm`). Isolating cache IDs per target
   prevents concurrent npm process lock contention and cache corruption during parallel stage execution.
2. **Unified Remote Cache Scope**: For CI environments, `docker-bake.hcl` assigns a single cache scope
   (`type=gha,scope=holon-sandbox-executor`). This ensures BuildKit shares common base layer hashes across all
   downstream agent targets in GitHub Actions workflows.
3. **In-Memory Context Propagation**: Downstream agent targets reference `holon-base` directly from memory during the
   DAG evaluation, avoiding costly intermediary disk writes or local Docker engine load/unload cycles.

---

## Writable Tmpfs Overlay Architecture

Under Holon's strict sandbox containment policy (`holon-config/world/constraints.md` §2 and `docs/safety.md` §2), host
credential directories mounted into containers must remain strictly read-only (`:ro`) to eliminate the risk of
credential tampering, credential leakage, or unauthorised token mutation.

However, modern CLI agent runners frequently require runtime write access to local log directories and execution caches.
To satisfy both constraints simultaneously, `sandbox_executor/cli.py` provisions in-memory Docker tmpfs overlays:

- **Read-Only Session Mount**: Host session paths (`~/.holon/sessions/antigravity` or `~/.gemini/antigravity-cli`) are
  mounted at `/home/holon/.gemini/antigravity-cli:ro`, preserving host authentication tokens.
- **Log Tmpfs Overlay**: Mounted at `/home/holon/.gemini/antigravity-cli/log:uid=1000,gid=1000`, providing volatile
  scratch space for process logs.
- **Cache Tmpfs Overlay**: Mounted at `/home/holon/.gemini/antigravity-cli/cache:uid=1000,gid=1000`, providing volatile
  cache space.
- **Config Tmpfs Overlay**: Mounted at `/home/holon/.gemini/config:uid=1000,gid=1000` to allow project state creation
  without root ownership conflicts.

This architecture guarantees that all write operations performed by the agent remain strictly ephemeral in RAM and are
purged upon container termination, preserving complete credential boundary isolation.

---

## Developer Best Practices

> [!IMPORTANT] **Run the build script locally before pushing changes:** Whenever you modify the
> [Dockerfile](../Dockerfile) or [docker-bake.hcl](../docker-bake.hcl), you must run
> `./apps/sandbox-executor/build_all_images.sh` locally to ensure there are no compilation, dependency, or concurrency
> conflicts before pushing to remote.
