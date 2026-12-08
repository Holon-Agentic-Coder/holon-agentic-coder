.DEFAULT_GOAL := help

# OS and Architecture Detection
DETECTED_OS := $(shell uname -s)
DETECTED_ARCH := $(shell uname -m)

# Dry-run detection, consulted by the guarded targets below. GNU make compacts every
# single-letter option into the FIRST word of MAKEFLAGS ("n", "nI", "sn") and places option
# arguments and VAR=value assignments after it ("I incdir_n", "n -- DETECTED_OS=Linux"), so
# only that leading cluster may be consulted. Scanning every word -- as this file's guard
# did -- reads an option's own argument as a -n: `make -I incdir_n check-prerequisites`
# printed its banner, probed nothing and exited 0, a prerequisite check silently reporting
# success. Scanning only the first word without this filtering was the older failure:
# `make DETECTED_OS=Linux` puts an assignment there and "Linux" contains an n. A first word
# that is an assignment or a long option means no short options were given at all.
MF_OPTION_CLUSTER := $(firstword $(MAKEFLAGS))
MF_OPTION_CLUSTER := $(if $(findstring =,$(MF_OPTION_CLUSTER)),,$(MF_OPTION_CLUSTER))
MF_OPTION_CLUSTER := $(filter-out -%,$(MF_OPTION_CLUSTER))
DRY_RUN := $(if $(findstring n,$(MF_OPTION_CLUSTER)),1,)

# CI Detection
CI ?= false

# Automated prerequisite installation (set to false in check-prerequisites for read-only probe)
ifeq ($(CI),true)
AUTO_INSTALL ?= false
else
AUTO_INSTALL ?= true
endif

# Terminal Colors (disabled in CI or when NO_COLOR is set)
ifeq ($(CI),true)
COLOR_BOLD :=
COLOR_GREEN :=
COLOR_RED :=
COLOR_YELLOW :=
COLOR_RESET :=
else ifdef NO_COLOR
COLOR_BOLD :=
COLOR_GREEN :=
COLOR_RED :=
COLOR_YELLOW :=
COLOR_RESET :=
else
COLOR_BOLD := \033[1m
COLOR_GREEN := \033[1;32m
COLOR_RED := \033[1;31m
COLOR_YELLOW := \033[1;33m
COLOR_RESET := \033[0m
endif

TARGET_DIR ?=
DIR ?=
LINT_TARGET = $(if $(TARGET_DIR),$(TARGET_DIR),$(if $(DIR),$(DIR),.))

.PHONY: help build-images build-image check-prerequisites prerequisites check-docker install-docker install-homebrew tools lint lint-json lint-yaml lint-shell lint-md pre-commit-check

help:
	@echo "Usage: make [target]"
	@echo ""
	@echo "Available targets:"
	@printf "  %-22s %s\n" "build-images" "Build all sandbox Docker images."
	@printf "  %-22s %s\n" "build-image" "Alias for build-images: Build all sandbox Docker images."
	@printf "  %-22s %s\n" "check-prerequisites" "Verify development prerequisites (fatal: uv, gh, openssl which must be OpenSSL not LibreSSL; advisory: GNU Make, npx, gh auth, Docker CLI/Buildx/daemon)."
	@printf "  %-22s %s\n" "check-docker" "Check Docker installation, Buildx, and daemon running status."
	@printf "  %-22s %s\n" "install-docker" "Install Docker for the detected operating system."
	@printf "  %-22s %s\n" "install-homebrew" "Install Homebrew (macOS only)."
	@printf "  %-22s %s\n" "tools" "Print absolute resolved path and version of every required toolbelt tool."
	@printf "  %-22s %s\n" "lint" "Run all linters (json, yaml, shell, md, python)."
	@printf "  %-22s %s\n" "lint-json" "Validate all JSON and JSONL files with jq."
	@printf "  %-22s %s\n" "lint-yaml" "Validate all YAML files with Prettier."
	@printf "  %-22s %s\n" "lint-shell" "Validate shell scripts with shellcheck."
	@printf "  %-22s %s\n" "lint-md" "Check markdown formatting with Prettier."
	@printf "  %-22s %s\n" "pre-commit-check" "Run pre-commit secret and scratch file detection."
	@printf "  %-22s %s\n" "help" "Show this help message."
	@echo ""

build-images:
	./apps/sandbox-executor/build_all_images.sh

build-image: build-images

## ==============================================================================
## Docker & Prerequisite Installation & Checks
## ==============================================================================

# Install Homebrew if not installed (macOS)
install-homebrew:
	@if [ "$(DETECTED_OS)" = "Darwin" ]; then \
		if [ -x /opt/homebrew/bin/brew ]; then eval "$$(/opt/homebrew/bin/brew shellenv)"; fi; \
		if ! command -v brew >/dev/null 2>&1; then \
			echo "Homebrew not found. Installing Homebrew..."; \
			NONINTERACTIVE=1 /bin/bash -c "$$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)" || exit 1; \
			if [ -x /opt/homebrew/bin/brew ]; then eval "$$(/opt/homebrew/bin/brew shellenv)"; fi; \
		else \
			echo "$(COLOR_GREEN)✅ Homebrew is already installed.$(COLOR_RESET)"; \
		fi; \
	fi

# Install Docker based on operating system
install-docker:
	@echo "$(COLOR_BOLD)Checking Docker installation for $(DETECTED_OS)...$(COLOR_RESET)"
	@if [ -n "$(DRY_RUN)" ]; then exit 0; \
	elif command -v docker >/dev/null 2>&1; then \
		echo "$(COLOR_GREEN)✅ Docker is already installed: $$(docker --version)$(COLOR_RESET)"; \
	else \
		echo "$(COLOR_YELLOW)⚠️  Docker not found. Installing Docker for $(DETECTED_OS)...$(COLOR_RESET)"; \
		if [ "$(DETECTED_OS)" = "Darwin" ]; then \
			if [ -x /opt/homebrew/bin/brew ]; then eval "$$(/opt/homebrew/bin/brew shellenv)"; fi; \
			if ! command -v brew >/dev/null 2>&1; then \
				$(MAKE) install-homebrew || exit 1; \
				if [ -x /opt/homebrew/bin/brew ]; then eval "$$(/opt/homebrew/bin/brew shellenv)"; fi; \
			fi; \
			echo "Detected macOS - installing Docker Desktop via Homebrew..."; \
			brew install --cask docker || exit 1; \
			echo "$(COLOR_GREEN)✅ Docker installed successfully.$(COLOR_RESET)"; \
			echo "Please open Docker Desktop to complete initialization."; \
		elif [ "$(DETECTED_OS)" = "Linux" ]; then \
			SUDO=$$([ "$$(id -u)" -ne 0 ] && echo "sudo" || true); \
			echo "Detected Linux - installing Docker via get.docker.com..."; \
			TMP_SCRIPT=$$(mktemp /tmp/get-docker-XXXXXX.sh); \
			trap 'rm -f "$$TMP_SCRIPT"' EXIT INT TERM; \
			curl -fsSL https://get.docker.com -o "$$TMP_SCRIPT" || { echo "$(COLOR_RED)❌ Failed to download Docker installer$(COLOR_RESET)"; exit 1; }; \
			$$SUDO sh "$$TMP_SCRIPT" || { echo "$(COLOR_RED)❌ Docker installation failed$(COLOR_RESET)"; exit 1; }; \
			if command -v systemctl >/dev/null 2>&1; then \
				$$SUDO systemctl enable --now docker 2>/dev/null || true; \
			elif command -v service >/dev/null 2>&1; then \
				$$SUDO service docker start 2>/dev/null || true; \
			fi; \
			$$SUDO usermod -aG docker "$${USER:-$$(id -un)}" 2>/dev/null || true; \
			echo "$(COLOR_GREEN)✅ Docker installed successfully.$(COLOR_RESET)"; \
			echo "⚠️  Please log out and log back in, or run newgrp docker to use Docker without sudo."; \
		else \
			echo "$(COLOR_RED)❌ Unsupported operating system: $(DETECTED_OS)$(COLOR_RESET)"; \
			exit 1; \
		fi; \
	fi

# Check Docker prerequisite (CLI, buildx, daemon)
check-docker:
	@if [ -n "$(DRY_RUN)" ]; then exit 0; fi; \
	ERRORS=0; \
	printf "%-32s " "Checking Docker CLI..."; \
	if ! command -v docker >/dev/null 2>&1; then \
		if [ "$(AUTO_INSTALL)" = "true" ]; then \
			echo "$(COLOR_YELLOW)⚠️  Docker CLI not found. Installing Docker...$(COLOR_RESET)"; \
			$(MAKE) install-docker || { echo "$(COLOR_RED)❌ Docker installation failed$(COLOR_RESET)"; ERRORS=$$((ERRORS + 1)); }; \
		fi; \
	fi; \
	if command -v docker >/dev/null 2>&1; then \
		DOCKER_STATUS=0; DOCKER_VER=$$(docker --version 2>/dev/null) || DOCKER_STATUS=$$?; \
		if [ "$$DOCKER_STATUS" -ne 0 ] || [ -z "$$(printf '%s' "$$DOCKER_VER" | tr -d '[:space:]')" ]; then \
			echo "$(COLOR_RED)❌ Unusable: docker is on PATH but 'docker --version' failed (exit $$DOCKER_STATUS) or produced no output$(COLOR_RESET)"; \
			echo "   A docker CLI that cannot report its version cannot run containerized workflows; reinstall it, or repair the PATH entry shadowing it."; \
			exit 1; \
		else \
			echo "$(COLOR_GREEN)✅ Found: $$DOCKER_VER$(COLOR_RESET)"; \
		fi; \
	else \
		echo "$(COLOR_RED)❌ Missing: Docker CLI not found$(COLOR_RESET)"; \
		echo "   Run $(COLOR_BOLD)make install-docker$(COLOR_RESET) to install."; \
		exit 1; \
	fi; \
	\
	printf "%-32s " "Checking Docker Buildx..."; \
	BUILDX_STATUS=0; BUILDX_VER=$$(docker buildx version 2>/dev/null) || BUILDX_STATUS=$$?; \
	if [ "$$BUILDX_STATUS" -eq 0 ] && [ -n "$$(printf '%s' "$$BUILDX_VER" | tr -d '[:space:]')" ]; then \
		echo "$(COLOR_GREEN)✅ Found: $$BUILDX_VER$(COLOR_RESET)"; \
	else \
		BUILDX_UNUSABLE=false; \
		if command -v docker-buildx >/dev/null 2>&1 || [ "$$BUILDX_STATUS" -eq 0 ]; then \
			BUILDX_UNUSABLE=true; \
		fi; \
		if [ "$$BUILDX_UNUSABLE" = "true" ]; then \
			echo "$(COLOR_RED)❌ Unusable: docker buildx is on PATH but 'docker buildx version' failed (exit $$BUILDX_STATUS) or produced no output$(COLOR_RESET)"; \
			echo "   Reinstall the buildx plugin or repair the PATH entry shadowing it."; \
			if [ "$(AUTO_INSTALL)" = "true" ]; then \
				if [ "$(DETECTED_OS)" = "Darwin" ]; then \
					if [ -x /opt/homebrew/bin/brew ]; then eval "$$(/opt/homebrew/bin/brew shellenv)"; fi; \
					if command -v brew >/dev/null 2>&1; then \
						brew install docker-buildx 2>/dev/null || true; \
					fi; \
				elif [ "$(DETECTED_OS)" = "Linux" ]; then \
					SUDO=$$([ "$$(id -u)" -ne 0 ] && echo "sudo" || true); \
					if command -v apt-get >/dev/null 2>&1; then \
						$$SUDO apt-get update -qq && $$SUDO apt-get install -y docker-buildx-plugin 2>/dev/null || true; \
					elif command -v dnf >/dev/null 2>&1; then \
						$$SUDO dnf install -y docker-buildx-plugin 2>/dev/null || true; \
					elif command -v pacman >/dev/null 2>&1; then \
						$$SUDO pacman -S --noconfirm docker-buildx 2>/dev/null || true; \
					fi; \
				fi; \
				BUILDX_STATUS=0; BUILDX_VER=$$(docker buildx version 2>/dev/null) || BUILDX_STATUS=$$?; \
				if [ "$$BUILDX_STATUS" -eq 0 ] && [ -n "$$(printf '%s' "$$BUILDX_VER" | tr -d '[:space:]')" ]; then \
					echo "$(COLOR_GREEN)✅ Found: $$BUILDX_VER$(COLOR_RESET)"; \
				else \
					ERRORS=$$((ERRORS + 1)); \
				fi; \
			else \
				ERRORS=$$((ERRORS + 1)); \
			fi; \
		else \
			if [ "$(AUTO_INSTALL)" = "true" ]; then \
				echo "$(COLOR_YELLOW)⚠️  Docker Buildx plugin not found. Attempting installation...$(COLOR_RESET)"; \
				if [ "$(DETECTED_OS)" = "Darwin" ]; then \
					if [ -x /opt/homebrew/bin/brew ]; then eval "$$(/opt/homebrew/bin/brew shellenv)"; fi; \
					if command -v brew >/dev/null 2>&1; then \
						brew install docker-buildx 2>/dev/null || true; \
					fi; \
				elif [ "$(DETECTED_OS)" = "Linux" ]; then \
					SUDO=$$([ "$$(id -u)" -ne 0 ] && echo "sudo" || true); \
					if command -v apt-get >/dev/null 2>&1; then \
						$$SUDO apt-get update -qq && $$SUDO apt-get install -y docker-buildx-plugin 2>/dev/null || true; \
					elif command -v dnf >/dev/null 2>&1; then \
						$$SUDO dnf install -y docker-buildx-plugin 2>/dev/null || true; \
					elif command -v pacman >/dev/null 2>&1; then \
						$$SUDO pacman -S --noconfirm docker-buildx 2>/dev/null || true; \
					fi; \
				fi; \
				BUILDX_STATUS=0; BUILDX_VER=$$(docker buildx version 2>/dev/null) || BUILDX_STATUS=$$?; \
				if [ "$$BUILDX_STATUS" -eq 0 ] && [ -n "$$(printf '%s' "$$BUILDX_VER" | tr -d '[:space:]')" ]; then \
					echo "$(COLOR_GREEN)✅ Found: $$BUILDX_VER$(COLOR_RESET)"; \
				else \
					echo "$(COLOR_RED)❌ Missing: Docker Buildx plugin not found$(COLOR_RESET)"; \
					ERRORS=$$((ERRORS + 1)); \
				fi; \
			else \
				echo "$(COLOR_RED)❌ Missing: Docker Buildx plugin not found$(COLOR_RESET)"; \
				echo "   Run $(COLOR_BOLD)make check-docker$(COLOR_RESET) to install."; \
				ERRORS=$$((ERRORS + 1)); \
			fi; \
		fi; \
	fi; \
	\
	printf "%-32s " "Checking Docker daemon status..."; \
	if docker info >/dev/null 2>&1; then \
		echo "$(COLOR_GREEN)✅ Running$(COLOR_RESET)"; \
	else \
		if [ "$(AUTO_INSTALL)" = "true" ]; then \
			echo "$(COLOR_YELLOW)⚠️  Docker daemon stopped. Attempting to start...$(COLOR_RESET)"; \
			if [ "$(DETECTED_OS)" = "Darwin" ]; then \
				open -a Docker 2>/dev/null || open -a "Docker Desktop" 2>/dev/null || true; \
			else \
				if command -v systemctl >/dev/null 2>&1; then \
					sudo systemctl start docker 2>/dev/null || true; \
				elif command -v service >/dev/null 2>&1; then \
					sudo service docker start 2>/dev/null || true; \
				fi; \
			fi; \
			for i in $$(seq 1 35); do \
				if docker info >/dev/null 2>&1; then \
					break; \
				fi; \
				sleep 1; \
			done; \
			if docker info >/dev/null 2>&1; then \
				echo "$(COLOR_GREEN)✅ Docker daemon running$(COLOR_RESET)"; \
			else \
				echo "$(COLOR_RED)❌ Stopped: Docker daemon is not running$(COLOR_RESET)"; \
				if [ "$(DETECTED_OS)" = "Darwin" ]; then \
					echo "   Please start Docker Desktop manually (open -a Docker)"; \
				else \
					echo "   Please start Docker daemon: sudo systemctl start docker"; \
				fi; \
				ERRORS=$$((ERRORS + 1)); \
			fi; \
		else \
			echo "$(COLOR_RED)❌ Stopped: Docker daemon is not running$(COLOR_RESET)"; \
			if [ "$(DETECTED_OS)" = "Darwin" ]; then \
				echo "   Please start Docker Desktop manually (open -a Docker) or run $(COLOR_BOLD)make check-docker$(COLOR_RESET)."; \
			else \
				echo "   Please start Docker daemon: sudo systemctl start docker or run $(COLOR_BOLD)make check-docker$(COLOR_RESET)."; \
			fi; \
			ERRORS=$$((ERRORS + 1)); \
		fi; \
	fi; \
	if [ $$ERRORS -gt 0 ]; then \
		exit 1; \
	fi

# Check all system prerequisites
check-prerequisites:
	@echo "$(COLOR_BOLD)====================================================$(COLOR_RESET)"
	@echo "$(COLOR_BOLD) Checking Prerequisites for holon-agentic-coder$(COLOR_RESET)"
	@echo "$(COLOR_BOLD) OS: $(DETECTED_OS) | Architecture: $(DETECTED_ARCH)$(COLOR_RESET)"
	@echo "$(COLOR_BOLD)====================================================$(COLOR_RESET)"
	@if [ -n "$(DRY_RUN)" ]; then exit 0; fi; \
	ERRORS=0; \
	WARNINGS=0; \
	printf "%-32s " "Checking GNU Make..."; \
	MAKE_OUT="$$($(MAKE) --version 2>/dev/null | head -n 1 || true)"; \
	if echo "$$MAKE_OUT" | grep -q "GNU Make"; then \
		echo "$(COLOR_GREEN)✅ Found: $$MAKE_OUT$(COLOR_RESET)"; \
	else \
		echo "$(COLOR_YELLOW)⚠️  Found non-GNU make: $$MAKE_OUT$(COLOR_RESET)"; \
		echo "   GNU Make >= 3.81 is recommended."; \
		WARNINGS=$$((WARNINGS + 1)); \
	fi; \
	\
	printf "%-32s " "Checking uv..."; \
	if command -v uv >/dev/null 2>&1; then \
		UV_STATUS=0; UV_VER=$$(uv --version 2>/dev/null) || UV_STATUS=$$?; \
		if [ "$$UV_STATUS" -ne 0 ] || [ -z "$$(printf '%s' "$$UV_VER" | tr -d '[:space:]')" ]; then \
			echo "$(COLOR_RED)❌ Unusable: uv is on PATH but 'uv --version' failed (exit $$UV_STATUS) or produced no output$(COLOR_RESET)"; \
			echo "   A uv that cannot report its version cannot run the pinned task runner; reinstall it, or repair the PATH entry shadowing it."; \
			ERRORS=$$((ERRORS + 1)); \
		else \
			echo "$(COLOR_GREEN)✅ Found: $$UV_VER$(COLOR_RESET)"; \
		fi; \
	else \
		echo "$(COLOR_RED)❌ Missing: uv not found$(COLOR_RESET)"; \
		echo "   Install uv via: curl -LsSf https://astral.sh/uv/install.sh | sh"; \
		ERRORS=$$((ERRORS + 1)); \
	fi; \
	\
	printf "%-32s " "Checking npx (Prettier)..."; \
	if command -v npx >/dev/null 2>&1; then \
		NPX_STATUS=0; NPX_VER=$$(npx --version 2>/dev/null) || NPX_STATUS=$$?; \
		if [ "$$NPX_STATUS" -ne 0 ] || [ -z "$$(printf '%s' "$$NPX_VER" | tr -d '[:space:]')" ]; then \
			echo "$(COLOR_YELLOW)⚠️  Unusable: npx is on PATH but 'npx --version' failed (exit $$NPX_STATUS) or produced no output$(COLOR_RESET)"; \
			echo "   npx is not used: Node.js runs the installed Prettier that scripts/pinned_prettier.py executes and npm installs it; reinstall node, or repair the PATH entry shadowing it."; \
			WARNINGS=$$((WARNINGS + 1)); \
		else \
			echo "$(COLOR_GREEN)✅ Found: npx v$$NPX_VER$(COLOR_RESET)"; \
		fi; \
	else \
		echo "$(COLOR_YELLOW)⚠️  Missing: npx not found$(COLOR_RESET)"; \
		echo "   'uv run task lint-docs' and 'uv run task format-docs' run an installed Prettier matching the repository pin through scripts/pinned_prettier.py, which prints the install command."; \
		echo "   npx is not used: Node.js runs the installed Prettier and npm installs it."; \
		WARNINGS=$$((WARNINGS + 1)); \
	fi; \
	\
	printf "%-32s " "Checking GitHub CLI (gh)..."; \
	if command -v gh >/dev/null 2>&1; then \
		GH_STATUS=0; GH_OUT=$$(gh --version 2>/dev/null) || GH_STATUS=$$?; \
		GH_VER=$$(printf '%s\n' "$$GH_OUT" | grep '^gh version' | head -n 1 || true); \
		if [ -z "$$(printf '%s' "$$GH_VER" | tr -d '[:space:]')" ]; then GH_VER=$$(printf '%s\n' "$$GH_OUT" | head -n 1); fi; \
		if [ "$$GH_STATUS" -ne 0 ] || [ -z "$$(printf '%s' "$$GH_OUT" | tr -d '[:space:]')" ]; then \
			echo "$(COLOR_RED)❌ Unusable: gh is on PATH but 'gh --version' failed (exit $$GH_STATUS) or produced no output$(COLOR_RESET)"; \
			echo "   A binary that cannot report its version cannot be trusted to resolve PR refs; reinstall it, or repair the PATH entry shadowing it."; \
			ERRORS=$$((ERRORS + 1)); \
		else \
			echo "$(COLOR_GREEN)✅ Found: $$GH_VER$(COLOR_RESET)"; \
			if ! gh auth status >/dev/null 2>&1; then \
				echo "$(COLOR_YELLOW)⚠️  gh is not authenticated. Run 'gh auth login' to authenticate.$(COLOR_RESET)"; \
				WARNINGS=$$((WARNINGS + 1)); \
			fi; \
		fi; \
	else \
		echo "$(COLOR_RED)❌ Missing: GitHub CLI (gh) not found$(COLOR_RESET)"; \
		echo "   Needed to resolve Pull Request refs during the flow; 'gh auth token' is the fallback when GITHUB_TOKEN/GH_TOKEN are unset."; \
		if [ "$(DETECTED_OS)" = "Darwin" ]; then \
			echo "   Install gh via: brew install gh"; \
		else \
			echo "   Install gh via: sudo apt install gh (see https://github.com/cli/cli#installation for the apt repository)"; \
		fi; \
		ERRORS=$$((ERRORS + 1)); \
	fi; \
	\
	printf "%-32s " "Checking OpenSSL..."; \
	if command -v openssl >/dev/null 2>&1; then \
		OPENSSL_STATUS=0; OPENSSL_OUT=$$(openssl version 2>/dev/null) || OPENSSL_STATUS=$$?; \
		OPENSSL_VER=$$(printf '%s\n' "$$OPENSSL_OUT" | grep -E 'OpenSSL|LibreSSL' | head -n 1 || true); \
		if [ -z "$$(printf '%s' "$$OPENSSL_VER" | tr -d '[:space:]')" ]; then OPENSSL_VER=$$(printf '%s\n' "$$OPENSSL_OUT" | head -n 1); fi; \
		if [ "$$OPENSSL_STATUS" -ne 0 ] || [ -z "$$(printf '%s' "$$OPENSSL_OUT" | tr -d '[:space:]')" ]; then \
			echo "$(COLOR_RED)❌ Unusable: openssl is on PATH but 'openssl version' failed (exit $$OPENSSL_STATUS) or produced no output$(COLOR_RESET)"; \
			echo "   launcher/root_ca.py cannot mint or read certificates through a build that cannot report its version; reinstall it, or repair the PATH entry shadowing it."; \
			ERRORS=$$((ERRORS + 1)); \
		else \
			echo "$(COLOR_GREEN)✅ Found: $$OPENSSL_VER$(COLOR_RESET)"; \
			case "$$OPENSSL_VER" in \
				OpenSSL*) : ;; \
				*) \
					echo "$(COLOR_YELLOW)⚠️  Not OpenSSL: the Root CA step needs it (launcher/root_ca_openssl.py passes -addext, which LibreSSL does not support), so this build may still fail.$(COLOR_RESET)"; \
					echo "   Install real OpenSSL — on macOS: brew install openssl; on Debian/Ubuntu: sudo apt install openssl.$(COLOR_RESET)"; \
					WARNINGS=$$((WARNINGS + 1)); \
					;; \
			esac; \
		fi; \
	else \
		echo "$(COLOR_RED)❌ Missing: openssl not found$(COLOR_RESET)"; \
		echo "   OpenSSL is required for token reduction Root CA generation (launcher/root_ca.py)."; \
		if [ "$(DETECTED_OS)" = "Darwin" ]; then \
			echo "   Install OpenSSL via: brew install openssl"; \
		else \
			echo "   Install OpenSSL via: sudo apt install openssl"; \
		fi; \
		ERRORS=$$((ERRORS + 1)); \
	fi; \
	\
	$(MAKE) check-docker AUTO_INSTALL=false || WARNINGS=$$((WARNINGS + 1)); \
	\
	echo "$(COLOR_BOLD)====================================================$(COLOR_RESET)"; \
	if [ $$ERRORS -gt 0 ]; then \
		echo "$(COLOR_RED)❌ $$ERRORS critical prerequisite(s) missing. Please install the required tools above.$(COLOR_RESET)"; \
		exit 1; \
	elif [ $$WARNINGS -gt 0 ]; then \
		echo "$(COLOR_YELLOW)⚠️  Core prerequisites satisfied, but $$WARNINGS optional/advisory check(s) raised warnings.$(COLOR_RESET)"; \
		exit 0; \
	else \
		echo "$(COLOR_GREEN)✅ All prerequisites are satisfied!$(COLOR_RESET)"; \
	fi

# Alias for check-prerequisites
prerequisites: check-prerequisites

## ==============================================================================
## OS Toolbelt & Linting Targets
## ==============================================================================

# Inspect baked-in OS toolbelt paths and versions
tools:
	@if [ -n "$(DRY_RUN)" ]; then exit 0; fi; \
	ERRORS=0; \
	echo "$(COLOR_BOLD)OS Toolbelt Inspection:$(COLOR_RESET)"; \
	for tool in git jq shellcheck uv gh npx openssl; do \
		tool_path=$$(command -v "$$tool" 2>/dev/null || true); \
		if [ -n "$$tool_path" ]; then \
			case "$$tool" in \
				git) tool_ver=$$("$$tool_path" --version 2>/dev/null | head -n 1 || true) ;; \
				jq) tool_ver=$$("$$tool_path" --version 2>/dev/null | head -n 1 || true) ;; \
				shellcheck) tool_ver=$$("$$tool_path" --version 2>/dev/null | grep -E 'version:' | head -n 1 || true); \
					if [ -z "$$tool_ver" ]; then tool_ver=$$("$$tool_path" -V 2>/dev/null | head -n 2 | tail -n 1 || true); fi; \
					if [ -z "$$tool_ver" ]; then tool_ver=$$("$$tool_path" --version 2>/dev/null | head -n 1 || true); fi ;; \
				uv) tool_ver=$$("$$tool_path" --version 2>/dev/null | head -n 1 || true) ;; \
				gh) tool_ver=$$("$$tool_path" --version 2>/dev/null | grep -E 'gh version' | head -n 1 || true); \
					if [ -z "$$tool_ver" ]; then tool_ver=$$("$$tool_path" --version 2>/dev/null | head -n 1 || true); fi ;; \
				npx) tool_ver=$$("$$tool_path" --version 2>/dev/null | head -n 1 || true) ;; \
				openssl) tool_ver=$$("$$tool_path" version 2>/dev/null | head -n 1 || true) ;; \
				*) tool_ver=$$("$$tool_path" --version 2>/dev/null | head -n 1 || true) ;; \
			esac; \
			if [ -z "$$(printf '%s' "$$tool_ver" | tr -d '[:space:]')" ]; then tool_ver="unknown version"; fi; \
			printf "  %-12s %-35s %s\n" "$$tool" "$$tool_path" "$$tool_ver"; \
		else \
			printf "  %-12s %-35s %b\n" "$$tool" "NOT FOUND" "$(COLOR_RED)missing$(COLOR_RESET)"; \
			ERRORS=$$((ERRORS + 1)); \
		fi; \
	done; \
	if [ $$ERRORS -gt 0 ]; then \
		echo "$(COLOR_RED)❌ $$ERRORS required toolbelt tool(s) missing from PATH.$(COLOR_RESET)"; \
		exit 1; \
	else \
		echo "$(COLOR_GREEN)✅ All toolbelt tools are present.$(COLOR_RESET)"; \
	fi

# Validate all JSON and JSONL files using jq
lint-json:
	@if [ -n "$(DRY_RUN)" ]; then exit 0; fi; \
	echo "$(COLOR_BOLD)Validating JSON and JSONL files with jq...$(COLOR_RESET)"; \
	FILES=$$(find $(LINT_TARGET) -type d \( -name ".git" -o -name ".venv" -o -name "holon-coherence" \) -prune -o -type f \( -name "*.json" -o -name "*.jsonl" \) -print); \
	for file in $$FILES; do \
		jq -e . "$$file" >/dev/null || { echo "$(COLOR_RED)❌ JSON/JSONL validation failed for $$file$(COLOR_RESET)"; exit 1; }; \
	done; \
	echo "$(COLOR_GREEN)✅ All JSON and JSONL files are valid.$(COLOR_RESET)"

# Validate all YAML files using Prettier
lint-yaml:
	@if [ -n "$(DRY_RUN)" ]; then exit 0; fi; \
	echo "$(COLOR_BOLD)Validating YAML files with Prettier...$(COLOR_RESET)"; \
	FILES=$$(find $(LINT_TARGET) -type d \( -name ".git" -o -name ".venv" -o -name "holon-coherence" \) -prune -o -type f \( -name "*.yml" -o -name "*.yaml" \) -print); \
	if [ -n "$$FILES" ]; then \
		echo "$$FILES" | xargs python3 scripts/pinned_prettier.py --check >/dev/null || { echo "$(COLOR_RED)❌ YAML validation failed$(COLOR_RESET)"; exit 1; }; \
	fi; \
	echo "$(COLOR_GREEN)✅ All YAML files are valid.$(COLOR_RESET)"

# Validate all shell scripts using shellcheck
lint-shell:
	@if [ -n "$(DRY_RUN)" ]; then exit 0; fi; \
	echo "$(COLOR_BOLD)Validating shell scripts with shellcheck...$(COLOR_RESET)"; \
	FILES=$$(find $(LINT_TARGET) -type d \( -name ".git" -o -name ".venv" -o -name "holon-coherence" \) -prune -o -type f -name "*.sh" -print); \
	for file in $$FILES; do \
		shellcheck "$$file" || { echo "$(COLOR_RED)❌ ShellCheck validation failed for $$file$(COLOR_RESET)"; exit 1; }; \
	done; \
	echo "$(COLOR_GREEN)✅ All shell scripts passed shellcheck.$(COLOR_RESET)"

# Check markdown formatting with Prettier
lint-md:
	@if [ -n "$(DRY_RUN)" ]; then exit 0; fi; \
	echo "$(COLOR_BOLD)Checking markdown formatting with Prettier...$(COLOR_RESET)"; \
	if [ "$(LINT_TARGET)" = "." ]; then \
		python3 scripts/pinned_prettier.py --check "**/*.md" || { echo "$(COLOR_RED)❌ Markdown formatting check failed$(COLOR_RESET)"; exit 1; }; \
	else \
		python3 scripts/pinned_prettier.py --check "$(LINT_TARGET)" || { echo "$(COLOR_RED)❌ Markdown formatting check failed$(COLOR_RESET)"; exit 1; }; \
	fi; \
	echo "$(COLOR_GREEN)✅ Markdown formatting check passed.$(COLOR_RESET)"

# Composite linter running JSON, YAML, Shell, Markdown, and Python linters
lint: lint-json lint-yaml lint-shell lint-md
	@if [ -n "$(DRY_RUN)" ]; then exit 0; fi; \
	echo "$(COLOR_BOLD)Running Python linting...$(COLOR_RESET)"; \
	uv run task lint || { echo "$(COLOR_RED)❌ Python linting failed$(COLOR_RESET)"; exit 1; }; \
	echo "$(COLOR_GREEN)✅ All lint checks passed successfully!$(COLOR_RESET)"

# Run pre-commit checks for secrets and scratch files
pre-commit-check:
	@if [ -n "$(DRY_RUN)" ]; then exit 0; fi; \
	echo "$(COLOR_BOLD)Running pre-commit check for secrets and scratch files...$(COLOR_RESET)"; \
	python3 scripts/pre_commit_check.py --staged || { echo "$(COLOR_RED)❌ Pre-commit check failed$(COLOR_RESET)"; exit 1; }; \
	echo "$(COLOR_GREEN)✅ Pre-commit check passed.$(COLOR_RESET)"


