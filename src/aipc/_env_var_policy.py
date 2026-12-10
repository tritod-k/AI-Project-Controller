"""Dependency-free child environment-variable name policy."""

import re

PROHIBITED_CHILD_ENV_VARS: frozenset[str] = frozenset(
    {
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "CLAUDE_API_KEY",
        "CODEX_API_KEY",
        "AZURE_OPENAI_API_KEY",
        "VERTEX_API_KEY",
        "GOOGLE_GENAI_USE_VERTEXAI",
        "GEMINI_GENAI_USE_VERTEXAI",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "GEMINI_CLI",
        "GEMINI_CLI_NO_RELAUNCH",
        "AIPC_LLM_REVIEWER_LIVE",
        "AIPC_LLM_REVIEWER_MODEL",
        "AIPC_OPERATOR_HMAC_KEY",
        "AIPC_OPERATOR_HMAC_KEY_PATH",
        "AIPC_HMAC_KEY",
        "AIPC_HMAC_SECRET",
    }
)

PROHIBITED_CHILD_ENV_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^AIPC_.*_API_KEY$", re.IGNORECASE),
    re.compile(r"^AIPC_OPERATOR_HMAC_.*$", re.IGNORECASE),
    re.compile(r"^AIPC_HMAC_", re.IGNORECASE),
    re.compile(r"^GEMINI_.*_KEY$", re.IGNORECASE),
    re.compile(r"^GOOGLE_.*_API_KEY$", re.IGNORECASE),
    re.compile(r"^OPENAI_.*_KEY$", re.IGNORECASE),
    re.compile(r"^ANTHROPIC_.*_KEY$", re.IGNORECASE),
    re.compile(r"^CLAUDE_.*_KEY$", re.IGNORECASE),
    re.compile(r"^CODEX_.*_KEY$", re.IGNORECASE),
    re.compile(r"^VERTEX_.*_KEY$", re.IGNORECASE),
)


def is_prohibited_child_env_var(name: str) -> bool:
    """Return True if an environment variable name is prohibited in child processes."""
    if not isinstance(name, str) or not name.strip():
        return False
    upper = name.strip().upper()
    if upper in PROHIBITED_CHILD_ENV_VARS:
        return True
    return any(pattern.match(upper) for pattern in PROHIBITED_CHILD_ENV_PATTERNS)
