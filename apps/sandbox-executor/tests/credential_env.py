from sandbox_executor.claude_credential import CLAUDE_CREDENTIAL_ENV_NAMES

_RUNNER_KEY_NAMES = (
    "AGY_USER_TOKEN",
    "GOOGLE_API_KEY",
    "GEMINI_API_KEY",
    "PI_API_KEY",
    "OPENAI_API_KEY",
    "CODEX_API_KEY",
    "OPENCODE_API_KEY",
)

CREDENTIAL_ENV_NAMES: tuple[str, ...] = tuple(dict.fromkeys((*CLAUDE_CREDENTIAL_ENV_NAMES, *_RUNNER_KEY_NAMES)))
