RULESET_PYTHON = """# Holon World Ruleset

This document defines the static coding conventions, runtime constraints, package specifications,
and architectural rules for this repository. All planning and execution agents must consult and obey these rules.

---

## 1. Runtime & Environment Specification

- **Python Runtime:** Strict target version `==3.13.*`.
- **Package Management:** Managed using `uv` workspace commands. No manual modification of virtualenv packages;
  all dependencies must be declared in `pyproject.toml`.
- **Project Layout:** Monorepo / Package structure:
  - Root project matches metadata constraints.
  - Sub-packages isolated or organised under `src/` or `apps/`.

---

## 2. Coding Conventions & Standards

- **PEP 8 Compliance:** All Python source files must conform to standard style rules (spacing, naming, imports layout).
- **Typing Guidelines:** Use strict static type annotations (`typing` module) for all public functions, classes,
  and method signatures.
- **Docstring Requirements:** Every module, class, and public function must have an explanatory docstring outlining
  inputs, outputs, exceptions, and side-effects.
- **Imports Discipline:**
  - Avoid wildcard imports (`from module import *`).
  - Keep core domain models independent of framework-specific classes.

---

## 3. Testing Constraints

- **Testing Tool:** `uv run pytest` as standard test runner.
- **Test Location:** Unit tests must be placed in a corresponding `tests/` directory matching
  the source file being tested.
- **Execution Boundary:** Sandbox executions are not allowed to modify tests or test assertions unless explicitly
  declared in the plan.
"""

RULESET_GENERIC = """# Holon World Ruleset

This document defines the static coding conventions, runtime constraints, package specifications,
and architectural rules for this repository. All planning and execution agents must consult and obey these rules.

---

## 1. Runtime & Environment Specification

- **Project Management:** All dependencies must be explicitly declared in project configuration files.
- **Layout:** Standard project structure with clear separation between source and tests.

---

## 2. Coding Conventions & Standards

- **Code Quality:** Maintain clean, readable, modular code adhering to language-idiomatic standards.
- **Documentation:** Document public interfaces, configuration options, and architectural decisions.

---

## 3. Testing Constraints

- **Automated Testing:** All features and bug fixes must include automated test coverage.
- **Execution Boundary:** Sandbox executions must verify changes against the project test suite.
"""

CONSTRAINTS_MD = """# Holon World Constraints

This document defines the strict security, operational, and lifecycle constraints for the Holon Agentic Coder
environment. Violating these constraints triggers automated alerts, sandbox terminations, or trust degradation.

---

## 1. Git Flow & Branch Constraints

- **Prefix-Based Isolation:** Every active task must run inside its own isolated branch prefix:
  - **Root Intents:** `I-{timestamp}-{slug}/_`. Only human operators can approve merges to canonical branches.
  - **Plan Variants:** `I-{timestamp}-{slug}/P-{timestamp}-{ticker}-{model code}/_`. Created off of the intent branch.
  - **Execution Runs:**
    `I-{timestamp}-{slug}/P-{timestamp}-{ticker}-{model code}/E-{timestamp}-{ticker}-{model code}/_`. Created off of the
    plan branch.
- **Rebase Discipline:** Before any execution run or branch merge, the working branch must be rebased from its parent
  branch to prevent divergence.
- **Commit Boundaries:** Code changes must be scoped strictly to the current active step and git branch.
  Agents are prohibited from checking out or committing directly to `main` or other intents' branches.

---

## 2. Sandbox Containment Tiers

All execution and validation activities must run inside an isolated sandbox determined by predicted entropy and trust:

1. **Process Sandbox:** (Low entropy $< 10$, high trust). Local Python sub-process with filesystem containment
   and disabled network access.
2. **Container Sandbox (Docker):** (Medium entropy $10 - 30$, standard trust). Docker container with resource
   constraints and network isolation.
3. **VM Sandbox:** (High entropy $> 30$, low/baseline trust). Highly secure VM with kernel-level isolation
   and rollback support.

---

## 3. Ledger Immutability

- **Append-Only Ledger:** The ledgers located at `holon-knowledge/ledger/` (`intents.jsonl`, `plans.jsonl`,
  `executions.jsonl`) are immutable.
- **Zero Modification Policy:** Removing, rewriting, amending, or editing historical lines in `.jsonl` files
  is strictly prohibited. Only append operations are allowed.

---

## 4. Model Routing Constraints

- **Exploration vs. Safety:** Routing is dictated by predicted plan entropy and novelty:
  - **Flash Models:** Recommended for routine tasks, boilerplate implementations, and simple tests.
  - **Deep Models:** Mandated for refactoring core modules, security-sensitive plans, or intents exceeding high entropy.
"""

METRICS_README = """# Holon Metrics Configuration

This directory contains configuration files for Holon metrics physics, entropy calculations,
and expected value (EV) formulas.
"""

ENTROPY_CONFIG = {
    "_note": "Reserved for future entropy computation integration. Not yet loaded by the runtime.",
    "weights": {
        "w1_ssa": 0.3,
        "w2_irr": 0.25,
        "w3_cl": 0.2,
        "w4_ser": 0.15,
        "w5_nov": 0.1,
    },
    "observable_weights": {
        "u1_ssa": 0.3,
        "u2_irr": 0.25,
        "u3_cl": 0.2,
        "u4_ser": 0.15,
        "u5_nov": 0.1,
    },
    "description": "Per-intent entropy risk and complexity weight factors",
}

EV_CONFIG = {
    "lambda": 0.3,
    "mu": 0.5,
    "description": "System-wide EV calculation penalty and learning weight constants",
}

SYSTEM_ENTROPY_CONFIG = {
    "_note": "Reserved for future entropy computation integration. Not yet loaded by the runtime.",
    "coefficients": {
        "alpha_bd": 1.0,
        "beta_kf": 1.0,
        "gamma_cd": 1.0,
        "delta_atv": 1.0,
        "epsilon_uc": 1.0,
    },
    "calibration_status": "uncalibrated_initial_defaults",
    "description": "System-level entropy coefficients across repository and agent swarm",
}
