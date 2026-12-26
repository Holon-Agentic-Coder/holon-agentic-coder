
ARG UV_VERSION=0.13.7

FROM ghcr.io/astral-sh/uv:${UV_VERSION}@sha256:96f40d3904aad8d0bd010539001d36c8e2188b981e1334471a90c4a1d93bb490 AS uv-bin

FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7 AS holon-base
RUN apt-get update && \
    apt-get install -y --no-install-recommends git curl jq build-essential ca-certificates vim shellcheck gpg && \
    mkdir -p -m 0755 /etc/apt/keyrings && \
    curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg -o /etc/apt/keyrings/githubcli-archive-keyring.gpg && \
    chmod 0644 /etc/apt/keyrings/githubcli-archive-keyring.gpg && \
    echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" > /etc/apt/sources.list.d/github-cli.list && \
    apt-get update && \
    apt-get install -y --no-install-recommends gh && \
    rm -rf /var/lib/apt/lists/*

RUN dpkgArch="$(dpkg --print-architecture)" && \
    case "${dpkgArch##*-}" in \
      amd64) ARCH='x64';; \
      arm64) ARCH='arm64';; \
      *) echo "unsupported architecture"; exit 1 ;; \
    esac && \
    curl -fsSL "https://nodejs.org/dist/v24.18.0/node-v24.18.0-linux-${ARCH}.tar.gz" | tar -xz --strip-components=1 -C /usr/local && \
    npm install -g npm@11.18.0

# why: pinning prettier@3.10.2 globally matches the CI hygiene workflow pin so offline calibration_format and npx prettier resolve identically inside every role image with no registry lookup.
RUN npm install -g --no-audit --no-fund prettier@3.10.2

COPY --from=uv-bin /uv /uvx /usr/local/bin/

RUN useradd -m holon
WORKDIR /home/holon

COPY --chown=holon:holon src/ /home/holon/src/
COPY --chown=holon:holon entrypoint/role_dispatcher.sh /home/holon/entrypoint/role_dispatcher.sh
# why: the scoped review pytest guard must stay out of the holon user's reach, so root owns its directory and file.
COPY --chown=root:root --chmod=0644 entrypoint/pytest_guard/holon_scoped_guard.py /opt/holon/pytest_guard/holon_scoped_guard.py
RUN chmod 0755 /opt/holon /opt/holon/pytest_guard
RUN install -d -o holon -g holon -m 0755 /run/holon && \
    printf '%s\n' '#!/bin/sh' 'PYTHONPATH=/home/holon/src exec /usr/local/bin/python3 -m sandbox_executor.cli "$@"' > /usr/local/bin/holon && \
    chmod 0755 /usr/local/bin/holon

ENV PYTHONPATH="/home/holon/src"

ENV LEDGER_PATH=/workspace/repo/holon/ledger
ENV DOCKER_CLI_HINTS=false

ENTRYPOINT ["/home/holon/entrypoint/role_dispatcher.sh"]

USER holon
ENV PATH="/home/holon/.local/bin:/home/holon/.local/node_modules/.bin:${PATH}"
RUN mkdir -p /home/holon/.cache
RUN uv --version
# why: managed target repositories pin Prettier releases other than the image's global install, and the engine resolves a target's pinned release from the holon user's npx cache.
RUN npx --yes prettier@3.8.4 --version && npx --yes --offline prettier@3.8.4 --version
ARG SOURCE_COMMIT=unknown
LABEL org.holon.source-commit="${SOURCE_COMMIT}"

FROM holon-base AS agent-claude
RUN --mount=type=cache,id=npm-claude,uid=1000,gid=1000,target=/home/holon/.npm \
    echo "allow-scripts=@anthropic-ai/claude-code" > /home/holon/.npmrc && \
    npm install --prefix /home/holon/.local --prefer-offline --no-audit --no-fund @anthropic-ai/claude-code@2.1.302
ARG SOURCE_COMMIT=unknown
LABEL org.holon.source-commit="${SOURCE_COMMIT}"

FROM holon-base AS agent-opencode
RUN --mount=type=cache,id=npm-opencode,uid=1000,gid=1000,target=/home/holon/.npm \
    echo "allow-scripts=opencode-ai" > /home/holon/.npmrc && \
    npm install --prefix /home/holon/.local --prefer-offline --no-audit --no-fund opencode-ai@1.19.3
ARG SOURCE_COMMIT=unknown
LABEL org.holon.source-commit="${SOURCE_COMMIT}"

FROM holon-base AS agent-pi
RUN --mount=type=cache,id=npm-pi,uid=1000,gid=1000,target=/home/holon/.npm \
    echo "allow-scripts=@google/genai,protobufjs" > /home/holon/.npmrc && \
    npm install --prefix /home/holon/.local --prefer-offline --no-audit --no-fund @earendil-works/pi-coding-agent@1.3.0
ARG SOURCE_COMMIT=unknown
LABEL org.holon.source-commit="${SOURCE_COMMIT}"

FROM holon-base AS agent-codex
RUN --mount=type=cache,id=npm-codex,uid=1000,gid=1000,target=/home/holon/.npm \
    npm install --prefix /home/holon/.local --prefer-offline --no-audit --no-fund @openai/codex@0.163.0
ARG SOURCE_COMMIT=unknown
LABEL org.holon.source-commit="${SOURCE_COMMIT}"

FROM holon-base AS agent-antigravity
# why: the installer has no version of its own and is served from one unversioned URL, so its checksum is the version pin.
ARG ANTIGRAVITY_INSTALL_SHA256=588bcc376fb7c3ba60f3720bccb3c431644e1e19aebffb32db2be857dcbd15d5
RUN --mount=type=cache,id=uv-antigravity,uid=1000,gid=1000,target=/home/holon/.cache/uv \
    --mount=type=cache,id=npm-antigravity,uid=1000,gid=1000,target=/home/holon/.npm \
    { [ "${#ANTIGRAVITY_INSTALL_SHA256}" -eq 64 ] && \
      case "${ANTIGRAVITY_INSTALL_SHA256}" in *[!0123456789abcdef]*) false ;; esac; } || \
      { echo 'ANTIGRAVITY_INSTALL_SHA256 must be exactly 64 lowercase hexadecimal characters' >&2; exit 1; } && \
    curl --proto '=https' --tlsv1.2 -fsSL --compressed https://antigravity.google/cli/install.sh -o /tmp/install.sh && \
    printf '%s  %s\n' "${ANTIGRAVITY_INSTALL_SHA256}" /tmp/install.sh | sha256sum -c - && \
    bash /tmp/install.sh && \
    rm -f /tmp/install.sh
ARG SOURCE_COMMIT=unknown
LABEL org.holon.source-commit="${SOURCE_COMMIT}"

FROM holon-base AS holon-orchestrator
ARG SOURCE_COMMIT=unknown
LABEL org.holon.source-commit="${SOURCE_COMMIT}"
