"""Read-only bounded runtime metadata. Never reads or displays credential files."""

import importlib
import importlib.metadata
import json
import os
import platform
import re
import shutil
import subprocess
from pathlib import Path

from aipc.hardening.env_isolation import assert_child_env_isolated, build_sanitized_child_env

REQUIRED_CLAUDE_FLAGS: tuple[str, ...] = (
    "--setting-sources",
    "--strict-mcp-config",
    "--settings",
    "--output-format",
    "--permission-mode",
    "--disallowed-tools",
)
_SUBSCRIPTION_AUTH_METHODS: frozenset[str] = frozenset({"claude.ai", "oauth"})
_KNOWN_AUTH_METHODS: frozenset[str] = frozenset(
    {"none", "api_key", "oauth", "claude.ai", "bedrock", "vertex"}
)


def _run_probe(exe: Path, *args: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(exe), *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
        shell=False,
        env=env,
    )


def runtime_info():
    info = dict(
        python=platform.python_version(),
        platform=platform.system(),
        sdk_version=None,
        runtime_version=None,
        authenticated=False,
        auth_source="unavailable",
        sandbox_available=False,
        approval_events=False,
        model="provider default (unobserved)",
    )
    try:
        sdk = importlib.import_module("claude_agent_sdk")
        info["sdk_version"] = importlib.metadata.version("claude-agent-sdk")
        exe = (
            Path(sdk.__file__).parent / "_bundled" / ("claude.exe" if os.name == "nt" else "claude")
        )
        child_env = build_sanitized_child_env()
        assert_child_env_isolated(child_env)
        version = _run_probe(exe, "--version", env=child_env)
        if version.returncode == 0:
            tokens = (version.stdout or "").strip().split()
            if tokens:
                info["runtime_version"] = tokens[0]
        help_res = _run_probe(exe, "--help", env=child_env)
        help_text = (help_res.stdout or "") + (help_res.stderr or "")
        missing_flags = [
            flag
            for flag in REQUIRED_CLAUDE_FLAGS
            if re.search(rf"(?<![\w-]){re.escape(flag)}(?![\w-])", help_text) is None
        ]
        info["cli_capabilities_ok"] = help_res.returncode == 0 and not missing_flags
        auth = _run_probe(exe, "auth", "status", "--json", env=child_env)
        if auth.returncode == 0:
            status = json.loads(auth.stdout or "")
            if not isinstance(status, dict):
                raise ValueError("auth status payload must be a JSON object")
            method = status.get("authMethod")
            info["auth_source"] = (
                method if method in _KNOWN_AUTH_METHODS else "runtime-reported (details withheld)"
            )
            info["authenticated"] = (
                status.get("loggedIn") is True and method in _SUBSCRIPTION_AUTH_METHODS
            )
        # This is a dependency/platform prerequisite, not proof that the runtime sandbox started.
        info["sandbox_available"] = platform.system() == "Darwin" or (
            platform.system() == "Linux"
            and bool(shutil.which("bwrap"))
            and bool(shutil.which("socat"))
        )
        info["compatible"] = bool(
            info["sdk_version"] and info["runtime_version"] and info.get("cli_capabilities_ok")
        )
    except (
        ImportError,
        importlib.metadata.PackageNotFoundError,
        OSError,
        subprocess.SubprocessError,
        ValueError,
    ):
        info["reason"] = "runtime/auth readiness unavailable; details withheld"
    return info
