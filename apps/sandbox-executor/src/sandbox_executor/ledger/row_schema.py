from __future__ import annotations

VALID_CATEGORIES: set[str] = {"code", "doc", "config", "test", "build", "dependency", "budget"}
VALID_OUTCOMES: set[str] = {"success", "failure", "reverted", "blocked"}
VALID_ORIGINS: set[str] = {"initial_implementation", "pr_review", "ci_fix", "calibration", "operator"}
VALID_SEVERITIES: set[str] = {"critical", "important", "nit"}
VALID_DISPOSITIONS: set[str] = {"applied", "rejected"}
VALID_ENTRY_TYPES: set[str] = {"action", "summary"}

OPTIONAL_OMITTED_FIELDS: tuple[str, ...] = ("stage", "budget_name", "budget_seconds", "elapsed_seconds")

_DEFAULT_ACTION_ORIGIN = "initial_implementation"

_ACTION_KNOWN_KEYS: frozenset[str] = frozenset(
    {
        "action_id",
        "execution_id",
        "action",
        "category",
        "target",
        "outcome",
        "entry_type",
        "parent_action_id",
        "event_type",
        "labels",
        "error_context",
        "mistake_category",
        "action_origin",
        "review_severity",
        "review_iteration",
        "review_finding_ids",
        "review_disposition",
        "rejection_reason",
        "introduced_by_action_id",
        "created_at",
        *OPTIONAL_OMITTED_FIELDS,
    }
)

_SUMMARY_KNOWN_KEYS: frozenset[str] = frozenset(
    {
        "execution_id",
        "plan_branch",
        "agent",
        "model",
        "status",
        "entry_type",
        "agent_version",
        "summary",
        "created_at",
        "agent_output_truncated",
        "agent_output_bytes",
        "ledger_revision",
        "sub_intents",
        "execution_file",
    }
)
