"""Workstream A01 — Subscription Authentication & Runtime Qualification.

Probes officially supported Codex and Antigravity subscription runtimes without
reading or exporting raw credentials/OAuth tokens. Captures supported model IDs,
account-independent qualification metadata, availability, sandbox constraints,
and capability evidence without secrets. Explicitly separates Desktop/UI presence
from headless execution and reviewer-mode support, and hard-disables separately
billed API-key paths under the `subscription_only` operating profile.
"""

from __future__ import annotations

import base64
import hashlib
import importlib.metadata
import importlib.util
import json
import os
import re
import stat
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Literal, Self

from pydantic import Field, StrictBool, model_validator

from aipc.adapters.codex.transport import RUNTIME_VERSIONS as CODEX_QUALIFIED_RUNTIME_VERSIONS
from aipc.adapters.codex.transport import SDK_VERSION as CODEX_PINNED_SDK_VERSION
from aipc.adapters.codex.transport import _verify_codex_sdk_surface
from aipc.adapters.gemini.doctor import (
    AGY_VERSION_RANGE,
    AntigravityQualificationResult,
    find_agy_executable,
    qualify_antigravity_runtime,
)
from aipc.adapters.gemini.events import redact
from aipc.domain.models import CanonicalRecord, NonBlank
from aipc.hardening.env_isolation import (
    ChildEnvironmentIsolationError,
    EnvironmentIsolationReport,
    SubscriptionBoundaryError,
    assert_argv_no_credentials,
    assert_child_env_isolated,
    assert_subscription_only_mode,
    build_sanitized_child_env,
    inspect_credential_var_names,
)
from aipc.hardening.secrets import assert_no_secrets
from aipc.storage.json_store import _invalid_constant, _unique_object

OperatingProfile = Literal["subscription_only"]
RuntimeEligibilityState = Literal["QUALIFIED", "BLOCKED", "UNAVAILABLE"]
ModelEligibilityState = Literal[
    "QUALIFIED", "BLOCKED", "UNAVAILABLE", "RATE_LIMITED", "QUOTA_EXHAUSTED"
]
SubscriptionAuthMode = Literal["codex_subscription", "antigravity_subscription"]
ProviderFamily = Literal["openai_codex", "google_antigravity"]
OrchestrationRole = Literal["planner", "worker", "reviewer"]
CapabilityState = Literal["AVAILABLE", "BLOCKED", "UNVERIFIED", "SANDBOXED"]

PRIMARY_ANTIGRAVITY_WORKER_MODEL: str = "gemini-4-hydrogen-medium"
FALLBACK_ANTIGRAVITY_WORKER_MODEL: str = "gemini-3.8-flash-medium"
QUALIFIED_ANTIGRAVITY_HEADLESS_MODELS: tuple[str, ...] = (
    FALLBACK_ANTIGRAVITY_WORKER_MODEL,
    "flash",
    PRIMARY_ANTIGRAVITY_WORKER_MODEL,
    "gemini-4-hydrogen-low",
    "gemini-4-hydrogen-high",
    "gemini-4-hydrogen-xhigh",
)
UNVERIFIED_ANTIGRAVITY_MODELS: tuple[str, ...] = (
    "argon",
    "gemini-argon",
)
QUALIFIED_CODEX_SUBSCRIPTION_MODELS: tuple[str, ...] = (
    "codex-subscription-default",
    "gpt-5.3-codex",
    "gpt-5-codex",
    "o4-mini",
)


def enforce_subscription_only_profile(
    operating_profile: str = "subscription_only",
    *,
    auth_mode: str,
    allow_api_key_fallback: bool = False,
    child_env: Mapping[str, str] | None = None,
) -> None:
    """Hard-disable separately billed API-key paths in the `subscription_only` profile."""
    normalized_profile = str(operating_profile).strip().lower()
    if normalized_profile != "subscription_only":
        raise SubscriptionBoundaryError(
            f"Operating profile '{operating_profile}' is prohibited; "
            "AIPC 2.0 enforces operating_profile='subscription_only'."
        )
    assert_subscription_only_mode(
        auth_mode,
        component="SubscriptionQualification",
        allow_api_key_fallback=allow_api_key_fallback,
    )
    if child_env is not None:
        assert_child_env_isolated(child_env)


class SurfaceCapabilitySummary(CanonicalRecord):
    """Explicit separation between Desktop/UI presence and headless CLI/SDK execution."""

    desktop_ui_present: StrictBool
    desktop_ui_callable_headlessly: Literal[False] = False
    cli_headless_present: StrictBool
    sdk_present: StrictBool
    headless_worker_supported: StrictBool
    headless_reviewer_supported: StrictBool
    headless_planner_supported: StrictBool


class SandboxConstraintSummary(CanonicalRecord):
    """Sandbox and execution constraints for a subscription runtime."""

    os_kernel_sandbox_verified: StrictBool
    workspace_isolation_mode: NonBlank
    allowed_modes: tuple[str, ...]
    shell_execution: CapabilityState
    git_execution: CapabilityState
    network_access: CapabilityState
    verification_isolation_default: Literal["blocked"] = "blocked"


class ProviderRuntimeQualificationReport(CanonicalRecord):
    """Reproducible, secret-free qualification report for one subscription runtime."""

    provider_id: NonBlank
    provider_family: ProviderFamily
    operating_profile: OperatingProfile = "subscription_only"
    auth_mode: SubscriptionAuthMode
    eligibility_state: RuntimeEligibilityState
    available: StrictBool
    cli_executable: str | None = None
    cli_identity: tuple[str, str] | None = None
    runtime_version: str | None = None
    sdk_version: str | None = None
    subscription_auth_present: StrictBool
    supported_model_ids: tuple[str, ...] = ()
    unverified_or_unavailable_model_ids: tuple[str, ...] = ()
    model_eligibility: dict[str, ModelEligibilityState] = Field(default_factory=dict)
    account_independent_metadata: dict[str, str | bool | int] = {}
    surfaces: SurfaceCapabilitySummary
    sandbox_constraints: SandboxConstraintSummary
    capability_evidence: dict[str, CapabilityState]
    role_eligibility: dict[OrchestrationRole, RuntimeEligibilityState]
    reasons: tuple[str, ...] = ()

    @model_validator(mode="after")
    def validate_report_invariants(self) -> Self:
        assert_no_secrets(self.model_dump(mode="json"))
        expected_available = self.eligibility_state == "QUALIFIED"
        if self.available != expected_available:
            raise ValueError(
                f"available ({self.available}) must match eligibility_state=='QUALIFIED' "
                f"(got {self.eligibility_state})"
            )
        if self.surfaces.desktop_ui_callable_headlessly is not False:
            raise ValueError("Desktop UI surfaces must never be marked callable headlessly")
        if self.account_independent_metadata.get("secret_read_performed") is not False:
            raise ValueError("account_independent_metadata must record secret_read_performed=False")
        for role in ("planner", "worker", "reviewer"):
            if role not in self.role_eligibility:
                raise ValueError(f"role_eligibility missing required role '{role}'")
        return self


class RoleModelEligibilityDecision(CanonicalRecord):
    """Deterministic eligibility evaluation for a provider, role, and model request."""

    provider_id: NonBlank
    role: OrchestrationRole
    requested_model: str | None = None
    resolved_model: str | None = None
    eligibility_state: RuntimeEligibilityState
    eligible: StrictBool
    reason: NonBlank

    @model_validator(mode="after")
    def validate_decision(self) -> Self:
        assert_no_secrets(self.model_dump(mode="json"))
        if self.eligible != (self.eligibility_state == "QUALIFIED"):
            raise ValueError("eligible must equal (eligibility_state == 'QUALIFIED')")
        return self


class SubscriptionQualificationSuiteReport(CanonicalRecord):
    """Aggregated qualification report across supported subscription runtimes."""

    operating_profile: OperatingProfile = "subscription_only"
    environment_isolation: EnvironmentIsolationReport
    providers: dict[str, ProviderRuntimeQualificationReport]

    @model_validator(mode="after")
    def validate_suite(self) -> Self:
        assert_no_secrets(self.model_dump(mode="json"))
        return self

    def evaluate(
        self,
        provider_id: str,
        role: OrchestrationRole,
        requested_model: str | None = None,
    ) -> RoleModelEligibilityDecision:
        """Deterministically evaluate eligibility for a provider, role, and optional model."""
        report = self.providers.get(provider_id)
        if report is None:
            return RoleModelEligibilityDecision(
                provider_id=provider_id,
                role=role,
                requested_model=requested_model,
                resolved_model=None,
                eligibility_state="UNAVAILABLE",
                eligible=False,
                reason=f"Provider '{provider_id}' is not registered in qualification suite.",
            )
        return evaluate_runtime_eligibility(report, role=role, requested_model=requested_model)


def evaluate_runtime_eligibility(
    report: ProviderRuntimeQualificationReport,
    *,
    role: OrchestrationRole,
    requested_model: str | None = None,
) -> RoleModelEligibilityDecision:
    """Return deterministic QUALIFIED / BLOCKED / UNAVAILABLE state for role & model."""
    if report.eligibility_state != "QUALIFIED":
        reason = (
            "; ".join(report.reasons)
            if report.reasons
            else f"Provider '{report.provider_id}' is {report.eligibility_state}."
        )
        return RoleModelEligibilityDecision(
            provider_id=report.provider_id,
            role=role,
            requested_model=requested_model,
            resolved_model=None,
            eligibility_state=report.eligibility_state,
            eligible=False,
            reason=reason,
        )

    role_state = report.role_eligibility.get(role, "BLOCKED")
    if role_state != "QUALIFIED":
        return RoleModelEligibilityDecision(
            provider_id=report.provider_id,
            role=role,
            requested_model=requested_model,
            resolved_model=None,
            eligibility_state=role_state,
            eligible=False,
            reason=(
                f"Role '{role}' is {role_state} on provider '{report.provider_id}' "
                f"({'; '.join(report.reasons) or 'role unsupported'})."
            ),
        )

    if requested_model is not None:
        normalized_req = requested_model.strip()
        if normalized_req in report.unverified_or_unavailable_model_ids:
            return RoleModelEligibilityDecision(
                provider_id=report.provider_id,
                role=role,
                requested_model=normalized_req,
                resolved_model=None,
                eligibility_state="UNAVAILABLE",
                eligible=False,
                reason=(
                    f"Model '{normalized_req}' is unverified or unavailable on subscription "
                    f"runtime '{report.provider_id}'."
                ),
            )
        if normalized_req not in report.supported_model_ids:
            return RoleModelEligibilityDecision(
                provider_id=report.provider_id,
                role=role,
                requested_model=normalized_req,
                resolved_model=None,
                eligibility_state="UNAVAILABLE",
                eligible=False,
                reason=(
                    f"Model '{normalized_req}' is not in supported_model_ids "
                    f"{list(report.supported_model_ids)} for '{report.provider_id}'."
                ),
            )
        model_state = report.model_eligibility.get(normalized_req)
        if model_state is not None and model_state != "QUALIFIED":
            decision_state: RuntimeEligibilityState = (
                "BLOCKED" if model_state == "BLOCKED" else "UNAVAILABLE"
            )
            return RoleModelEligibilityDecision(
                provider_id=report.provider_id,
                role=role,
                requested_model=normalized_req,
                resolved_model=None,
                eligibility_state=decision_state,
                eligible=False,
                reason=(
                    f"Model '{normalized_req}' is {model_state} on subscription "
                    f"runtime '{report.provider_id}'."
                ),
            )
        resolved = normalized_req
    else:
        if not report.supported_model_ids:
            return RoleModelEligibilityDecision(
                provider_id=report.provider_id,
                role=role,
                requested_model=None,
                resolved_model=None,
                eligibility_state="UNAVAILABLE",
                eligible=False,
                reason=f"No qualified models available on provider '{report.provider_id}'.",
            )
        resolved_candidate = next(
            (
                model_id
                for model_id in report.supported_model_ids
                if report.model_eligibility.get(model_id, "QUALIFIED") == "QUALIFIED"
            ),
            None,
        )
        if resolved_candidate is None:
            return RoleModelEligibilityDecision(
                provider_id=report.provider_id,
                role=role,
                requested_model=None,
                resolved_model=None,
                eligibility_state="UNAVAILABLE",
                eligible=False,
                reason=(
                    f"All supported models on provider '{report.provider_id}' are "
                    "unavailable or rate-limited."
                ),
            )
        resolved = resolved_candidate

    return RoleModelEligibilityDecision(
        provider_id=report.provider_id,
        role=role,
        requested_model=requested_model,
        resolved_model=resolved,
        eligibility_state="QUALIFIED",
        eligible=True,
        reason=(
            f"Provider '{report.provider_id}' is QUALIFIED for role '{role}' "
            f"with model '{resolved}'."
        ),
    )


def _probe_antigravity_oauth_dir_present(home_dir: Path | None = None) -> bool:
    """Check presence of Antigravity OAuth session directory without reading any file contents."""
    base_home = Path(home_dir) if home_dir is not None else Path.home()
    oauth_dir = base_home / ".gemini" / "antigravity"
    try:
        return oauth_dir.is_dir()
    except OSError:
        return False


def _probe_codex_auth_metadata_present(
    home_dir: Path | None = None,
    sanitized_env: Mapping[str, str] | None = None,
) -> bool:
    """Check presence of Codex subscription session metadata without reading auth.json contents."""
    env_map = sanitized_env or {}
    codex_home_str = env_map.get("CODEX_HOME")
    if codex_home_str:
        codex_dir = Path(codex_home_str)
    else:
        base_home = Path(home_dir) if home_dir is not None else Path.home()
        codex_dir = base_home / ".codex"
    auth_file = codex_dir / "auth.json"
    try:
        return auth_file.is_file() and auth_file.stat().st_size > 0
    except OSError:
        return False


_SHELL_WRAPPER_SUFFIXES: frozenset[str] = frozenset({".cmd", ".bat", ".ps1", ".sh"})


def redact_diagnostic_text(text: str) -> str:
    """Redact secrets and private user/export paths from operator-facing diagnostics."""
    cleaned = redact(text or "")
    cleaned = re.sub(r"[A-Za-z]:[/\\]Users[/\\][^/\\\s\"']+", "[REDACTED_USER_PATH]", cleaned)
    cleaned = re.sub(r"/(?:Users|home)/[^/\s\"']+", "[REDACTED_USER_PATH]", cleaned)
    return cleaned


def format_runtime_diagnostic_report(
    report: ProviderRuntimeQualificationReport,
    *,
    role: OrchestrationRole = "worker",
    selector: str | None = None,
) -> dict[str, object]:
    """Build a secret-free diagnostic summary for a qualified or blocked runtime."""
    source = str(report.account_independent_metadata.get("runtime_source") or "unknown")
    exe_path = redact_diagnostic_text(report.cli_executable) if report.cli_executable else None
    exe_hash = report.cli_identity[1] if report.cli_identity else None
    failures = (
        tuple(redact_diagnostic_text(r) for r in report.reasons)
        if report.eligibility_state != "QUALIFIED"
        else ()
    )
    return {
        "role": role,
        "provider_id": report.provider_id,
        "source": source,
        "path": exe_path,
        "hash": exe_hash,
        "observed_versions": {
            "sdk_version": report.sdk_version,
            "runtime_version": report.runtime_version,
        },
        "selector": redact_diagnostic_text(selector) if selector is not None else None,
        "eligibility_state": report.eligibility_state,
        "failures": failures,
    }


_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


def _is_bundled_codex_path(executable: Path | str) -> bool:
    """Return True if executable points to the installed openai-codex-cli-bin wheel location."""
    try:
        package = importlib.metadata.distribution("openai-codex-cli-bin")
        name = "codex.exe" if os.name == "nt" else "codex"
        cand = Path(executable)
        cand_norm = os.path.normcase(os.path.normpath(os.fspath(cand)))
        cand_res = os.path.normcase(os.fspath(cand.resolve(strict=False)))
        for rel in (f"codex_cli_bin/bin/{name}", "codex_cli_bin"):
            located = Path(package.locate_file(rel))
            loc_norm = os.path.normcase(os.path.normpath(os.fspath(located)))
            loc_res = os.path.normcase(os.fspath(located.resolve(strict=False)))
            if rel == "codex_cli_bin":
                if (
                    cand_norm == loc_norm
                    or cand_norm.startswith(loc_norm + os.sep)
                    or cand_res == loc_res
                    or cand_res.startswith(loc_res + os.sep)
                ):
                    return True
            elif cand_norm == loc_norm or cand_res == loc_res:
                return True
        return False
    except (ImportError, OSError, ValueError, RuntimeError):
        return False


def validate_trusted_native_executable(
    executable: Path | str,
    *,
    expected_sha256: str | None = None,
) -> tuple[Path, str]:
    """Verify an opt-in absolute native executable without PATH fallback or shell wrappers."""
    if not isinstance(expected_sha256, str) or _SHA256_HEX_RE.fullmatch(expected_sha256) is None:
        raise ValueError("opt-in native executable requires an independently pinned SHA-256 digest")
    path = Path(executable)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("opt-in native executable must be an explicit absolute path")
    if path.suffix.lower() in _SHELL_WRAPPER_SUFFIXES:
        raise ValueError(f"shell wrapper '{path.suffix}' is prohibited for native executable")
    if os.name == "nt" and path.suffix.lower() != ".exe":
        raise ValueError("Windows opt-in native executable must be a .exe binary")
    if _is_bundled_codex_path(path):
        raise ValueError(
            "bundled wheel binary cannot be reinterpreted as external native executable"
        )
    try:
        st = path.lstat()
    except OSError as exc:
        raise ValueError(f"opt-in native executable unavailable: {exc}") from exc
    is_reparse = bool(getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    if stat.S_ISLNK(st.st_mode) or is_reparse or path.resolve() != path:
        raise ValueError("opt-in native executable must not be a symlink or reparse point")
    if not stat.S_ISREG(st.st_mode) or not os.access(path, os.X_OK):
        raise ValueError("opt-in native executable must be a regular executable file")
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if digest != expected_sha256:
        raise ValueError("opt-in native executable SHA-256 mismatch")
    return path, digest


def _codex_package_binding() -> tuple[Path, str] | None:
    """Identify the installed Codex CLI via the wheel and its RECORD digest."""
    try:
        package = importlib.metadata.distribution("openai-codex-cli-bin")
        name = "codex.exe" if os.name == "nt" else "codex"
        records = [f for f in package.files or () if str(f) == f"codex_cli_bin/bin/{name}"]
        if len(records) != 1:
            return None
        item = records[0]
        checksum = item.hash
        path = Path(item.locate())
        if (
            not path.is_absolute()
            or not path.is_file()
            or path.resolve() != path
            or checksum is None
            or checksum.mode != "sha256"
        ):
            return None
        digest = base64.urlsafe_b64decode(checksum.value + "==")
        return (path, digest.hex()) if len(digest) == 32 else None
    except (ImportError, OSError, ValueError, RuntimeError):
        return None


def _cli_identity(executable):
    if not executable:
        return None
    path = Path(executable)
    try:
        if not path.is_absolute() or not path.is_file() or path.resolve() != path:
            return None
        with path.open("rb") as stream:
            return str(path), hashlib.file_digest(stream, "sha256").hexdigest()
    except (OSError, RuntimeError):
        return None


def codex_binary_matches(binding: tuple[Path, str]) -> bool:
    path, expected = binding
    try:
        if path.suffix.lower() in _SHELL_WRAPPER_SUFFIXES:
            return False
        st = path.lstat()
        is_reparse = bool(getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)
        if (
            stat.S_ISLNK(st.st_mode)
            or is_reparse
            or not stat.S_ISREG(st.st_mode)
            or not os.access(path, os.X_OK)
            or path.resolve() != path
        ):
            return False
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest() == expected
    except (OSError, RuntimeError):
        return False


def _parse_agy_models_tsv(stdout: str) -> tuple[str, ...]:
    """Parse tab-separated `agy models` output (`<model_id>\\t<label>`), failing closed."""
    if not stdout or not stdout.strip():
        raise ValueError("agy models output is empty")
    discovered: list[str] = []
    seen: set[str] = set()
    for catalog_row in stdout.splitlines():
        if not catalog_row or catalog_row.strip() != catalog_row:
            raise ValueError("malformed agy models row")
        parts = catalog_row.split("\t")
        if len(parts) != 2:
            raise ValueError("malformed agy models TSV columns")
        model_id, label = parts
        if (
            not model_id
            or model_id.strip() != model_id
            or any(ch.isspace() for ch in model_id)
            or model_id == "UNVERIFIED"
            or model_id in seen
        ):
            raise ValueError("invalid or duplicate agy model_id")
        if not label.strip():
            raise ValueError("empty agy model label")
        seen.add(model_id)
        discovered.append(model_id)
    if not discovered:
        raise ValueError("no agy models discovered")
    return tuple(discovered)


def _parse_codex_models_json(stdout: str) -> tuple[str, ...]:
    """Parse `codex debug models` JSON output, accepting only visible valid selectors."""
    if not stdout or not stdout.strip():
        raise ValueError("codex debug models output is empty")
    parsed = json.loads(
        stdout,
        object_pairs_hook=_unique_object,
        parse_constant=_invalid_constant,
    )
    if isinstance(parsed, dict):
        if "models" not in parsed or not isinstance(parsed["models"], list):
            raise ValueError("malformed codex debug models object")
        entries = parsed["models"]
    elif isinstance(parsed, list):
        entries = parsed
    else:
        raise ValueError("malformed codex debug models payload")

    discovered: list[str] = []
    seen: set[str] = set()
    for catalog_row in entries:
        if not isinstance(catalog_row, dict):
            raise ValueError("malformed codex model entry")
        model_id = None
        for key in ("slug", "id", "model"):
            if key in catalog_row:
                model_id = catalog_row[key]
                break
        if (
            not isinstance(model_id, str)
            or not model_id
            or model_id.strip() != model_id
            or any(ch.isspace() for ch in model_id)
            or model_id == "UNVERIFIED"
        ):
            raise ValueError("invalid codex model_id")
        for key in ("slug", "id", "model"):
            if key in catalog_row and catalog_row[key] != model_id:
                raise ValueError("conflicting codex model_id fields")

        visible = True
        if "visibility" in catalog_row:
            vis = catalog_row["visibility"]
            if not isinstance(vis, str):
                raise ValueError("invalid codex model visibility")
            if vis != "list":
                visible = False
        for flag_name, expected_val in (
            ("visible", True),
            ("hidden", False),
            ("enabled", True),
            ("available", True),
        ):
            if flag_name in catalog_row:
                if type(catalog_row[flag_name]) is not bool:
                    raise ValueError(f"invalid codex model {flag_name} flag")
                if catalog_row[flag_name] is not expected_val:
                    visible = False

        if visible:
            if model_id in seen:
                raise ValueError("duplicate codex model_id")
            seen.add(model_id)
            discovered.append(model_id)

    if not discovered:
        raise ValueError("no visible codex models discovered")
    return tuple(discovered)


def discover_subscription_models(
    provider: Literal["codex", "gemini-antigravity"],
    executable: Path | str,
    expected_sha256: str,
    *,
    base_env: Mapping[str, str] | None = None,
) -> tuple[str, ...]:
    """Discover visible subscription models with pre/post SHA-256 revalidation."""
    pin = (Path(executable), expected_sha256)
    if not codex_binary_matches(pin):
        raise ValueError("binary SHA-256 mismatch before model discovery")

    sanitized_env = build_sanitized_child_env(base_env)
    assert_child_env_isolated(sanitized_env)
    if provider == "codex":
        argv = [str(pin[0]), "debug", "models"]
    elif provider == "gemini-antigravity":
        argv = [str(pin[0]), "models"]
    else:
        raise ValueError(f"Unsupported provider '{provider}' for model discovery")
    assert_argv_no_credentials(argv)

    res = subprocess.run(
        argv,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="strict",
        check=False,
        timeout=10,
        env=sanitized_env,
        stdin=subprocess.DEVNULL,
    )
    if not codex_binary_matches(pin):
        raise ValueError("binary SHA-256 mismatch after model discovery")
    if res.returncode != 0:
        raise ValueError(f"{provider} model discovery failed with exit code {res.returncode}")

    if provider == "codex":
        return _parse_codex_models_json(res.stdout)
    return _parse_agy_models_tsv(res.stdout)


def qualified_codex_worker(
    report: ProviderRuntimeQualificationReport | None,
    model: str,
    *,
    role: OrchestrationRole = "worker",
) -> tuple[Path, str] | None:
    if (
        report is None
        or report.provider_id != "codex"
        or report.auth_mode != "codex_subscription"
        or not report.sdk_version
        or not report.runtime_version
        or not report.available
        or not report.subscription_auth_present
        or not report.cli_executable
        or report.cli_identity is None
        or not evaluate_runtime_eligibility(report, role=role, requested_model=model).eligible
    ):
        return None
    source = report.account_independent_metadata.get("runtime_source")
    if source == "trusted_native_npm":
        pin = (Path(report.cli_identity[0]), report.cli_identity[1])
        return pin if Path(report.cli_executable) == pin[0] and codex_binary_matches(pin) else None
    binding = _codex_package_binding()
    if (
        binding is None
        or Path(report.cli_executable) != binding[0]
        or report.cli_identity != (str(binding[0]), binding[1])
        or not codex_binary_matches(binding)
    ):
        return None
    return binding


def _probe_codex_cli_version_and_capabilities(
    executable: Path,
    expected_sha256: str,
    *,
    base_env: Mapping[str, str] | None = None,
    require_models_subcommand: bool = False,
) -> tuple[bool, str | None, str]:
    """Measure real Codex CLI version separately from SDK and verify required CLI flags."""
    pin = (executable, expected_sha256)
    if not codex_binary_matches(pin):
        return False, None, "Codex CLI binary SHA-256 mismatch before probing."
    sanitized_env = build_sanitized_child_env(base_env)
    assert_child_env_isolated(sanitized_env)
    try:
        ver_res = subprocess.run(
            [str(executable), "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=5,
            env=sanitized_env,
            stdin=subprocess.DEVNULL,
        )
        raw_tokens = (ver_res.stdout or ver_res.stderr or "").strip().split()
        version_str = next(
            (
                tok
                for tok in raw_tokens
                if re.fullmatch(r"\d+\.\d+(?:\.\d+)*(?:-[A-Za-z0-9.]+)?", tok)
            ),
            None,
        )
        if ver_res.returncode != 0 or not version_str:
            return False, None, "Codex CLI --version probe failed or returned invalid version."

        help_res = subprocess.run(
            [str(executable), "exec", "--help"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=5,
            env=sanitized_env,
            stdin=subprocess.DEVNULL,
        )
        help_text = (help_res.stdout or "") + (help_res.stderr or "")
        required_flags = ("--ephemeral", "--json", "--output-schema")
        if require_models_subcommand:
            required_flags = (*required_flags, "-s", "-m", "--ignore-user-config")
        missing = [
            flag
            for flag in required_flags
            if re.search(rf"(?<![\w-]){re.escape(flag)}(?![\w-])", help_text) is None
        ]
        if help_res.returncode != 0 or missing:
            return (
                False,
                version_str,
                f"Codex CLI missing required exec flags or failed help probe: {missing}",
            )
        if require_models_subcommand:
            dbg_res = subprocess.run(
                [str(executable), "debug", "--help"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=5,
                env=sanitized_env,
                stdin=subprocess.DEVNULL,
            )
            dbg_text = (dbg_res.stdout or "") + (dbg_res.stderr or "")
            if dbg_res.returncode != 0 or "models" not in dbg_text:
                return False, version_str, "Codex CLI missing 'debug models' capability."
    except (subprocess.TimeoutExpired, OSError) as exc:
        return False, None, f"Codex CLI probe failed: {exc}"
    if not codex_binary_matches(pin):
        return False, version_str, "Codex CLI binary SHA-256 drifted during probing."
    return True, version_str, "qualified"


def _probe_codex_sdk_and_bundled_binary() -> tuple[bool, str | None, str | None]:
    """Inspect openai-codex SDK capabilities and wheel-bundled binary without PATH fallback."""
    sdk_installed = False
    sdk_ver: str | None = None
    cli_path: str | None = None
    try:
        sdk_ver = importlib.metadata.version("openai-codex")
        spec = importlib.util.find_spec("openai_codex")
        if spec is not None:
            sdk_mod = importlib.import_module("openai_codex")
            _verify_codex_sdk_surface(sdk_mod)
            sdk_installed = True
        if spec and spec.origin:
            pkg_dir = Path(spec.origin).resolve().parent
            for candidate in (
                pkg_dir / "bin" / "codex.exe",
                pkg_dir / "bin" / "codex",
                pkg_dir / "codex.exe",
                pkg_dir / "codex",
            ):
                if candidate.is_file():
                    cli_path = str(candidate)
                    break
    except (
        ModuleNotFoundError,
        importlib.metadata.PackageNotFoundError,
        ValueError,
        Exception,
    ):
        sdk_installed = False

    binding = _codex_package_binding()
    if binding is not None:
        cli_path = str(binding[0])
    return sdk_installed, sdk_ver, cli_path


def qualify_antigravity_subscription_runtime(
    *,
    operating_profile: str = "subscription_only",
    auth_mode: str = "antigravity_subscription",
    allow_api_key_fallback: bool = False,
    security_verified: bool = True,
    executable: Path | None = None,
    expected_cli_sha256: str | None = None,
    home_dir: Path | None = None,
    qualification_override: AntigravityQualificationResult | None = None,
    oauth_present_override: bool | None = None,
    desktop_present_override: bool | None = None,
    supported_models: tuple[str, ...] | None = None,
    base_env: Mapping[str, str] | None = None,
    discover_models: bool = False,
) -> ProviderRuntimeQualificationReport:
    """Probe and qualify the Antigravity CLI subscription runtime without reading credentials."""
    sanitized_env = build_sanitized_child_env(base_env)
    enforce_subscription_only_profile(
        operating_profile,
        auth_mode=auth_mode,
        allow_api_key_fallback=allow_api_key_fallback,
        child_env=sanitized_env,
    )

    if desktop_present_override is not None:
        desktop_present = desktop_present_override
    else:
        local_appdata = sanitized_env.get("LOCALAPPDATA", "")
        desktop_exe = (
            Path(local_appdata) / "Programs" / "antigravity" / "Antigravity.exe"
            if local_appdata
            else Path("")
        )
        desktop_present = desktop_exe.is_file()

    agy_exe = executable if executable is not None else find_agy_executable()
    cli_identity = _cli_identity(agy_exe)
    pin_error: str | None = None
    if expected_cli_sha256 is not None:
        if _SHA256_HEX_RE.fullmatch(expected_cli_sha256) is None:
            pin_error = "Antigravity CLI SHA-256 pin is missing or invalid."
        elif agy_exe is None or not Path(agy_exe).is_absolute() or ".." in Path(agy_exe).parts:
            pin_error = "Antigravity CLI requires an explicit absolute path."
        elif Path(agy_exe).suffix.lower() in _SHELL_WRAPPER_SUFFIXES:
            pin_error = "Antigravity CLI shell wrapper is prohibited."
        elif not codex_binary_matches((Path(agy_exe), expected_cli_sha256)):
            pin_error = "Antigravity CLI binary SHA-256 mismatch or symlink/reparse rejected."
    oauth_present = (
        oauth_present_override
        if oauth_present_override is not None
        else _probe_antigravity_oauth_dir_present(home_dir)
    )
    if pin_error is not None:
        qual = AntigravityQualificationResult(
            qualified=False,
            version=None,
            reason=pin_error,
            cli_compatible=False,
            sandbox_verified=False,
            effective_security_verified=False,
        )
    else:
        qual = (
            qualification_override
            if qualification_override is not None
            else qualify_antigravity_runtime(
                executable=agy_exe,
                security_verified=security_verified,
                require_signed_flags=discover_models,
            )
        )

    cli_present = agy_exe is not None and Path(agy_exe).is_file()
    reasons: list[str] = []

    if not cli_present and qualification_override is None:
        state: RuntimeEligibilityState = "UNAVAILABLE"
        reasons.append("Antigravity CLI executable (agy) is not installed on host.")
    elif not qual.cli_compatible:
        state = "BLOCKED"
        reasons.append(f"Antigravity CLI failed compatibility/version check: {qual.reason}")
    elif not oauth_present:
        state = "UNAVAILABLE"
        reasons.append("Antigravity OAuth subscription session directory is not present.")
    elif not (security_verified and qual.effective_security_verified):
        state = "BLOCKED"
        reasons.append("Antigravity headless security/permission deny controls are not verified.")
    else:
        state = "QUALIFIED"
        reasons.append(
            "Antigravity CLI subscription runtime qualified for isolated filesystem worker "
            "and read-only plan/reviewer modes."
        )

    is_qualified = state == "QUALIFIED"
    if supported_models is not None:
        models = supported_models
    elif is_qualified and discover_models:
        if cli_identity is None:
            state = "BLOCKED"
            is_qualified = False
            models = ()
            reasons.append("Antigravity CLI identity unavailable for signed model discovery.")
        else:
            try:
                models = discover_subscription_models(
                    "gemini-antigravity",
                    cli_identity[0],
                    cli_identity[1],
                    base_env=sanitized_env,
                )
            except (
                ValueError,
                OSError,
                subprocess.TimeoutExpired,
                ChildEnvironmentIsolationError,
            ) as exc:
                state = "BLOCKED"
                is_qualified = False
                models = ()
                reasons.append(f"Antigravity signed model discovery failed: {exc}")
    else:
        models = QUALIFIED_ANTIGRAVITY_HEADLESS_MODELS if is_qualified else ()

    surfaces = SurfaceCapabilitySummary(
        desktop_ui_present=desktop_present,
        desktop_ui_callable_headlessly=False,
        cli_headless_present=bool(cli_present or qual.cli_compatible),
        sdk_present=False,
        headless_worker_supported=is_qualified,
        headless_reviewer_supported=is_qualified,
        headless_planner_supported=is_qualified,
    )
    sandbox = SandboxConstraintSummary(
        os_kernel_sandbox_verified=False,
        workspace_isolation_mode="filesystem_only_deny_rules",
        allowed_modes=("plan", "accept-edits"),
        shell_execution="BLOCKED",
        git_execution="BLOCKED",
        network_access="BLOCKED",
        verification_isolation_default="blocked",
    )
    capabilities: dict[str, CapabilityState] = {
        "filesystem_read": "AVAILABLE" if is_qualified else "UNVERIFIED",
        "filesystem_write": "AVAILABLE" if is_qualified else "UNVERIFIED",
        "streaming_json": "AVAILABLE" if qual.cli_compatible else "UNVERIFIED",
        "readonly_plan_mode": "AVAILABLE" if is_qualified else "UNVERIFIED",
        "shell": "BLOCKED",
        "git": "BLOCKED",
        "network": "BLOCKED",
    }
    role_map: dict[OrchestrationRole, RuntimeEligibilityState] = {
        "planner": state,
        "worker": state,
        "reviewer": state,
    }

    return ProviderRuntimeQualificationReport(
        provider_id="gemini-antigravity",
        provider_family="google_antigravity",
        operating_profile="subscription_only",
        auth_mode="antigravity_subscription",
        eligibility_state=state,
        available=is_qualified,
        cli_executable=str(agy_exe) if agy_exe is not None else None,
        cli_identity=cli_identity if is_qualified else None,
        runtime_version=qual.version,
        sdk_version=None,
        subscription_auth_present=oauth_present,
        supported_model_ids=models,
        unverified_or_unavailable_model_ids=UNVERIFIED_ANTIGRAVITY_MODELS,
        account_independent_metadata={
            "qualified_cli_versions": AGY_VERSION_RANGE,
            "runtime_source": "agy_cli",
            "secret_read_performed": False,
            "sanitized_child_env": True,
        },
        surfaces=surfaces,
        sandbox_constraints=sandbox,
        capability_evidence=capabilities,
        role_eligibility=role_map,
        reasons=tuple(reasons),
    )


def qualify_codex_subscription_runtime(
    *,
    operating_profile: str = "subscription_only",
    auth_mode: str = "codex_subscription",
    allow_api_key_fallback: bool = False,
    security_verified: bool = True,
    home_dir: Path | None = None,
    sdk_installed_override: bool | None = None,
    sdk_version_override: str | None = None,
    runtime_version_override: str | None = None,
    cli_executable_override: str | None = None,
    trusted_native_executable: Path | str | None = None,
    expected_cli_sha256: str | None = None,
    auth_present_override: bool | None = None,
    desktop_present_override: bool | None = None,
    supported_models: tuple[str, ...] | None = None,
    base_env: Mapping[str, str] | None = None,
    discover_models: bool = False,
) -> ProviderRuntimeQualificationReport:
    """Probe and qualify the Codex subscription runtime without reading credentials/tokens."""
    sanitized_env = build_sanitized_child_env(base_env)
    enforce_subscription_only_profile(
        operating_profile,
        auth_mode=auth_mode,
        allow_api_key_fallback=allow_api_key_fallback,
        child_env=sanitized_env,
    )

    probed_sdk_ok, probed_sdk_ver, probed_cli = _probe_codex_sdk_and_bundled_binary()
    sdk_present = sdk_installed_override if sdk_installed_override is not None else probed_sdk_ok
    sdk_ver = sdk_version_override if sdk_version_override is not None else probed_sdk_ver

    native_error: str | None = None
    cli_identity: tuple[str, str] | None = None
    if trusted_native_executable is not None:
        runtime_source = "trusted_native_npm"
        try:
            native_path, native_sha = validate_trusted_native_executable(
                trusted_native_executable,
                expected_sha256=expected_cli_sha256,
            )
            cli_exe: str | None = str(native_path)
            cli_identity = (str(native_path), native_sha)
        except ValueError as exc:
            cli_exe = str(trusted_native_executable)
            native_error = str(exc)
    elif cli_executable_override is not None:
        runtime_source = "wheel_record"
        cli_exe = cli_executable_override
        package = _codex_package_binding()
        cli_identity = (
            (str(package[0]), package[1])
            if package and str(package[0]) == cli_exe and codex_binary_matches(package)
            else _cli_identity(cli_exe)
        )
        if expected_cli_sha256 is not None and (
            cli_identity is None or cli_identity[1] != expected_cli_sha256
        ):
            native_error = "Codex CLI SHA-256 pin mismatch."
            cli_identity = None
    else:
        runtime_source = "wheel_record"
        cli_exe = probed_cli
        package = _codex_package_binding()
        cli_identity = (
            (str(package[0]), package[1])
            if package and str(package[0]) == cli_exe and codex_binary_matches(package)
            else None
        )
        if expected_cli_sha256 is not None and (
            cli_identity is None or cli_identity[1] != expected_cli_sha256
        ):
            native_error = "Bundled Codex CLI RECORD verification or SHA-256 pin failed."
            cli_identity = None

    cli_probe_ok = True
    cli_probe_reason = "qualified"
    if runtime_version_override is not None:
        runtime_ver: str | None = runtime_version_override
    elif native_error is not None or cli_identity is None:
        runtime_ver = None
        cli_probe_ok = False
        cli_probe_reason = native_error or "Codex CLI binary identity unavailable."
    else:
        cli_probe_ok, runtime_ver, cli_probe_reason = _probe_codex_cli_version_and_capabilities(
            Path(cli_identity[0]),
            cli_identity[1],
            base_env=sanitized_env,
            require_models_subcommand=discover_models,
        )

    auth_present = (
        auth_present_override
        if auth_present_override is not None
        else _probe_codex_auth_metadata_present(home_dir, sanitized_env)
    )
    desktop_present = (
        bool(desktop_present_override) if desktop_present_override is not None else False
    )

    reasons: list[str] = []
    if not sdk_present or not sdk_ver:
        state: RuntimeEligibilityState = "UNAVAILABLE"
        reasons.append("Official openai-codex Python SDK is not installed or lacks required API.")
    elif native_error is not None:
        state = "BLOCKED"
        reasons.append(f"Opt-in native Codex executable rejected: {native_error}")
    elif not cli_probe_ok or not runtime_ver:
        state = "BLOCKED"
        reasons.append(f"Codex CLI capability/version probe failed: {cli_probe_reason}")
    elif not auth_present:
        state = "UNAVAILABLE"
        reasons.append("Codex subscription authentication session is not present on host.")
    elif not security_verified:
        state = "BLOCKED"
        reasons.append("Codex sandbox and denial-guard security controls are not verified.")
    else:
        state = "QUALIFIED"
        reasons.append(
            "Codex subscription runtime qualified with denial guard and read_only / "
            "workspace_write sandboxes."
        )

    is_qualified = state == "QUALIFIED"
    if supported_models is not None:
        models = supported_models
    elif is_qualified and discover_models:
        if cli_identity is None:
            state = "BLOCKED"
            is_qualified = False
            models = ()
            reasons.append("Codex CLI identity unavailable for signed model discovery.")
        else:
            try:
                models = discover_subscription_models(
                    "codex",
                    cli_identity[0],
                    cli_identity[1],
                    base_env=sanitized_env,
                )
            except (
                ValueError,
                OSError,
                subprocess.TimeoutExpired,
                ChildEnvironmentIsolationError,
            ) as exc:
                state = "BLOCKED"
                is_qualified = False
                models = ()
                reasons.append(f"Codex signed model discovery failed: {exc}")
    else:
        models = QUALIFIED_CODEX_SUBSCRIPTION_MODELS if is_qualified else ()

    surfaces = SurfaceCapabilitySummary(
        desktop_ui_present=desktop_present,
        desktop_ui_callable_headlessly=False,
        cli_headless_present=bool(cli_exe is not None or sdk_present),
        sdk_present=sdk_present,
        headless_worker_supported=is_qualified,
        headless_reviewer_supported=is_qualified,
        headless_planner_supported=is_qualified,
    )
    sandbox = SandboxConstraintSummary(
        os_kernel_sandbox_verified=is_qualified,
        workspace_isolation_mode="codex_sdk_workspace_write_or_read_only",
        allowed_modes=("read_only", "workspace_write"),
        shell_execution="SANDBOXED" if is_qualified else "BLOCKED",
        git_execution="SANDBOXED" if is_qualified else "BLOCKED",
        network_access="BLOCKED",
        verification_isolation_default="blocked",
    )
    capabilities: dict[str, CapabilityState] = {
        "filesystem_read": "AVAILABLE" if is_qualified else "UNVERIFIED",
        "filesystem_write": "AVAILABLE" if is_qualified else "UNVERIFIED",
        "readonly_review_mode": "AVAILABLE" if is_qualified else "UNVERIFIED",
        "resume_thread": "AVAILABLE" if is_qualified else "UNVERIFIED",
        "shell": "AVAILABLE" if is_qualified else "BLOCKED",
        "git": "AVAILABLE" if is_qualified else "BLOCKED",
        "network": "BLOCKED",
    }
    role_map: dict[OrchestrationRole, RuntimeEligibilityState] = {
        "planner": state,
        "worker": state,
        "reviewer": state,
    }

    return ProviderRuntimeQualificationReport(
        provider_id="codex",
        provider_family="openai_codex",
        operating_profile="subscription_only",
        auth_mode="codex_subscription",
        eligibility_state=state,
        available=is_qualified,
        cli_executable=cli_exe,
        cli_identity=cli_identity if is_qualified else None,
        runtime_version=runtime_ver,
        sdk_version=sdk_ver,
        subscription_auth_present=auth_present,
        supported_model_ids=models,
        unverified_or_unavailable_model_ids=(),
        account_independent_metadata={
            "pinned_sdk_version": CODEX_PINNED_SDK_VERSION,
            "qualified_runtime_versions": ",".join(sorted(CODEX_QUALIFIED_RUNTIME_VERSIONS)),
            "runtime_source": runtime_source,
            "secret_read_performed": False,
            "sanitized_child_env": True,
        },
        surfaces=surfaces,
        sandbox_constraints=sandbox,
        capability_evidence=capabilities,
        role_eligibility=role_map,
        reasons=tuple(reasons),
    )


def qualify_desktop_only_surface(
    surface_id: Literal["antigravity-desktop", "codex-desktop"],
    *,
    desktop_present: bool,
) -> ProviderRuntimeQualificationReport:
    """Explicitly classify Desktop/GUI surfaces as BLOCKED for headless execution."""
    is_agy = surface_id == "antigravity-desktop"
    return ProviderRuntimeQualificationReport(
        provider_id=surface_id,
        provider_family="google_antigravity" if is_agy else "openai_codex",
        operating_profile="subscription_only",
        auth_mode="antigravity_subscription" if is_agy else "codex_subscription",
        eligibility_state="BLOCKED",
        available=False,
        cli_executable=None,
        runtime_version=None,
        sdk_version=None,
        subscription_auth_present=False,
        supported_model_ids=(),
        unverified_or_unavailable_model_ids=UNVERIFIED_ANTIGRAVITY_MODELS if is_agy else (),
        account_independent_metadata={
            "desktop_only_surface": True,
            "secret_read_performed": False,
            "sanitized_child_env": True,
        },
        surfaces=SurfaceCapabilitySummary(
            desktop_ui_present=desktop_present,
            desktop_ui_callable_headlessly=False,
            cli_headless_present=False,
            sdk_present=False,
            headless_worker_supported=False,
            headless_reviewer_supported=False,
            headless_planner_supported=False,
        ),
        sandbox_constraints=SandboxConstraintSummary(
            os_kernel_sandbox_verified=False,
            workspace_isolation_mode="none_interactive_gui",
            allowed_modes=(),
            shell_execution="BLOCKED",
            git_execution="BLOCKED",
            network_access="BLOCKED",
            verification_isolation_default="blocked",
        ),
        capability_evidence={
            "filesystem_read": "BLOCKED",
            "filesystem_write": "BLOCKED",
            "shell": "BLOCKED",
            "git": "BLOCKED",
            "network": "BLOCKED",
        },
        role_eligibility={
            "planner": "BLOCKED",
            "worker": "BLOCKED",
            "reviewer": "BLOCKED",
        },
        reasons=(
            f"Interactive Desktop UI surface '{surface_id}' is not a qualified headless "
            "execution or reviewer transport.",
        ),
    )


def qualify_all_subscription_runtimes(
    *,
    operating_profile: str = "subscription_only",
    base_env: Mapping[str, str] | None = None,
    home_dir: Path | None = None,
    antigravity_report: ProviderRuntimeQualificationReport | None = None,
    codex_report: ProviderRuntimeQualificationReport | None = None,
    discover_models: bool = False,
    identity_policy: object | None = None,
) -> SubscriptionQualificationSuiteReport:
    """Produce a reproducible qualification suite report across all subscription runtimes."""
    source_env = os.environ if base_env is None else base_env
    removed_vars = inspect_credential_var_names(source_env)
    sanitized_env = build_sanitized_child_env(source_env)
    remaining_vars = inspect_credential_var_names(sanitized_env)
    env_report = EnvironmentIsolationReport(
        status="ISOLATED" if not remaining_vars else "CHILD_ENVIRONMENT_ISOLATION_BLOCKED",
        removed_var_names=removed_vars,
        remaining_prohibited_vars=remaining_vars,
        argv_checked=True,
        platform_case_insensitive=True,
    )

    agy_kwargs: dict[str, object] = {}
    codex_kwargs: dict[str, object] = {}
    if identity_policy is not None:
        worker_id = getattr(identity_policy, "worker", None)
        reviewer_id = getattr(identity_policy, "reviewer", None)
        roles = [r for r in (worker_id, reviewer_id) if r is not None]
        if (
            worker_id is not None
            and reviewer_id is not None
            and worker_id.provider == reviewer_id.provider
            and (worker_id.executable, worker_id.sha256)
            != (reviewer_id.executable, reviewer_id.sha256)
        ):
            raise ValueError(f"Conflicting role bindings for provider '{worker_id.provider}'")
        agy_role = next((r for r in roles if r.provider == "gemini-antigravity"), None)
        if agy_role is not None:
            agy_kwargs = {
                "executable": Path(agy_role.executable),
                "expected_cli_sha256": agy_role.sha256,
            }
        codex_role = next((r for r in roles if r.provider == "codex"), None)
        if codex_role is not None:
            if _is_bundled_codex_path(codex_role.executable):
                codex_kwargs = {"expected_cli_sha256": codex_role.sha256}
            else:
                codex_kwargs = {
                    "trusted_native_executable": codex_role.executable,
                    "expected_cli_sha256": codex_role.sha256,
                }

    agy = antigravity_report or qualify_antigravity_subscription_runtime(
        operating_profile=operating_profile,
        home_dir=home_dir,
        base_env=sanitized_env,
        discover_models=discover_models,
        **agy_kwargs,  # type: ignore[arg-type]
    )
    codex = codex_report or qualify_codex_subscription_runtime(
        operating_profile=operating_profile,
        home_dir=home_dir,
        base_env=sanitized_env,
        discover_models=discover_models,
        **codex_kwargs,  # type: ignore[arg-type]
    )
    agy_desktop = qualify_desktop_only_surface(
        "antigravity-desktop",
        desktop_present=agy.surfaces.desktop_ui_present,
    )

    return SubscriptionQualificationSuiteReport(
        operating_profile="subscription_only",
        environment_isolation=env_report,
        providers={
            "codex": codex,
            "gemini-antigravity": agy,
            "antigravity-desktop": agy_desktop,
        },
    )


def to_runtime_observation(report: ProviderRuntimeQualificationReport):
    """Normalize a ProviderRuntimeQualificationReport into a provider-neutral observation."""
    from aipc.agents.role_registry import ProviderRuntimeObservation, RoleExecutionMode
    from aipc.agents.routing_models import Capability, CapabilityStatus

    modes: list[RoleExecutionMode] = []
    if (
        report.surfaces.headless_planner_supported
        and report.role_eligibility.get("planner") == "QUALIFIED"
    ):
        modes.append("plan")
    if (
        report.surfaces.headless_worker_supported
        and report.role_eligibility.get("worker") == "QUALIFIED"
    ):
        modes.append("worker")
    if (
        report.surfaces.headless_reviewer_supported
        and report.role_eligibility.get("reviewer") == "QUALIFIED"
    ):
        modes.append("reviewer")

    cap_map: dict[Capability, CapabilityStatus] = {}
    status_lookup: dict[CapabilityState, CapabilityStatus] = {
        "AVAILABLE": CapabilityStatus.AVAILABLE,
        "BLOCKED": CapabilityStatus.BLOCKED,
        "UNVERIFIED": CapabilityStatus.UNVERIFIED,
        "SANDBOXED": CapabilityStatus.AVAILABLE,
    }
    for cap_name, cap_state in report.capability_evidence.items():
        cap_map[cap_name] = status_lookup[cap_state]

    fs_read = cap_map.get("filesystem_read")
    fs_write = cap_map.get("filesystem_write")
    if fs_read == CapabilityStatus.AVAILABLE and fs_write == CapabilityStatus.AVAILABLE:
        cap_map["filesystem"] = CapabilityStatus.AVAILABLE
    elif fs_read is not None or fs_write is not None:
        cap_map["filesystem"] = CapabilityStatus.BLOCKED

    if (
        cap_map.get("readonly_plan_mode") == CapabilityStatus.AVAILABLE
        or cap_map.get("readonly_review_mode") == CapabilityStatus.AVAILABLE
    ):
        cap_map["read_only_review"] = CapabilityStatus.AVAILABLE

    return ProviderRuntimeObservation(
        provider_id=report.provider_id,
        provider_family=report.provider_family,
        auth_mode=report.auth_mode,
        operating_profile=report.operating_profile,
        runtime_state=report.eligibility_state,
        supported_models=report.supported_model_ids,
        unverified_models=report.unverified_or_unavailable_model_ids,
        model_states=dict(report.model_eligibility),
        supported_modes=tuple(modes),
        capabilities=cap_map,
    )


__all__ = [
    "CapabilityState",
    "ChildEnvironmentIsolationError",
    "FALLBACK_ANTIGRAVITY_WORKER_MODEL",
    "ModelEligibilityState",
    "OperatingProfile",
    "OrchestrationRole",
    "PRIMARY_ANTIGRAVITY_WORKER_MODEL",
    "ProviderFamily",
    "ProviderRuntimeQualificationReport",
    "QUALIFIED_ANTIGRAVITY_HEADLESS_MODELS",
    "QUALIFIED_CODEX_SUBSCRIPTION_MODELS",
    "RoleModelEligibilityDecision",
    "RuntimeEligibilityState",
    "SandboxConstraintSummary",
    "SubscriptionAuthMode",
    "SubscriptionQualificationSuiteReport",
    "SurfaceCapabilitySummary",
    "UNVERIFIED_ANTIGRAVITY_MODELS",
    "codex_binary_matches",
    "discover_subscription_models",
    "enforce_subscription_only_profile",
    "evaluate_runtime_eligibility",
    "format_runtime_diagnostic_report",
    "qualify_all_subscription_runtimes",
    "qualify_antigravity_subscription_runtime",
    "qualify_codex_subscription_runtime",
    "qualify_desktop_only_surface",
    "qualified_codex_worker",
    "redact_diagnostic_text",
    "to_runtime_observation",
    "validate_trusted_native_executable",
]
