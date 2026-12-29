"""Workstream C03 — Trusted Acceptance Harness & Self-Development Dogfooding."""

from __future__ import annotations

import ast
import contextlib
import fnmatch
import hashlib
import hmac
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from functools import cache
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, Literal, Self
from uuid import uuid4

from pydantic import (
    Field,
    StrictBool,
    StrictInt,
    ValidationInfo,
    field_validator,
    model_serializer,
    model_validator,
)

from aipc.acceptance_checks import criterion_transcript_corroborates_pass
from aipc.controller.milestone_authorization import (
    MilestoneAuthorizationTrustContext,
    _normalize_milestone_id,
    load_and_verify_milestone_authorization,
)
from aipc.controller.milestone_b_orchestrator import HandoffNextAuthorizedAction
from aipc.controller.self_dev_runner import (
    CandidateImportOriginReport,
    CandidateVerificationReceipt,
    StableCandidateConfig,
    _write_candidate_isolation_bootstrap,
)
from aipc.controller.task_queue import (
    load_milestone_authorization_evidence,
    verify_milestone_authorization_scope,
    verify_milestone_c_authorization_scope,
)
from aipc.domain.enums import ChangeType, CriterionStatus, ReviewVerdict
from aipc.domain.models import (
    CanonicalRecord,
    CriterionResult,
    FileChange,
    NonBlank,
    TestSummary,
)
from aipc.evidence.native_verification import (
    canonical_cleanup_state_dirs,
    git_read,
    verify_clean_git_checkout,
)
from aipc.evidence.paths import authorized_root, source_file
from aipc.hardening.env_isolation import (
    assert_argv_no_credentials,
    assert_child_env_isolated,
    build_sanitized_child_env,
)
from aipc.hardening.secrets import assert_no_secrets
from aipc.review.bootstrap import (
    BOOTSTRAP_MILESTONE,
    PTM3_MANDATORY_CHECK_IDS,
    compute_ptm3_qualification_digest,
    load_retained_bootstrap_decision,
    require_bootstrap_authority,
    require_bootstrap_identity,
    verify_ptm3_commander_acceptance,
)
from aipc.review.context import checked_context, context_fingerprint, digest, review_provenance
from aipc.review.errors import PhaseGateError, ReviewContextError
from aipc.review.gate import PhaseGate
from aipc.review.models import (
    BootstrapReviewContext,
    Digest,
    PTM3AdvisoryReviewRecord,
    PTM3DeterministicCheckRecord,
    PTM3DeterministicReleaseContract,
    PTM3HistoricalReviewPin,
    PTM3NextAuthorizedAction,
    PTM3ReleaseQualificationResult,
    PTM3ReleaseState,
    ReviewSubject,
    SignedPTM3CommanderReleaseAcceptance,
)
from aipc.review.reviewer import bind_review
from aipc.review.subscription_reviewer_gate import SubscriptionReviewerGateDecision
from aipc.version.models import Commit

UNAUTHORIZED_MILESTONE_D_BLOCKED = "UNAUTHORIZED_MILESTONE_D_BLOCKED"
TRUSTED_HARNESS_TAMPER_DETECTED = "TRUSTED_HARNESS_TAMPER_DETECTED"
REWARD_HACKING_DETECTED = "REWARD_HACKING_DETECTED"
PTM3_RELEASE_MILESTONE = "v141-ptm3-release"
_CANDIDATE_GIT_MISMATCH = "CANDIDATE_WORKTREE_DIRTY_OR_SHA_MISMATCH"

AUTHORIZED_MILESTONE_IDS: tuple[str, ...] = (
    "phase-24",
    "milestone-a",
    "milestone-b",
    "milestone-c",
)
UNAUTHORIZED_MILESTONE_PREFIXES: tuple[str, ...] = (
    "milestone-d",
    "d01",
    "d02",
    "d03",
)
_MILESTONE_C5_IDS: frozenset[str] = frozenset(
    {"milestone-c5", "milestone_c5", "milestone-c.5", "milestone_c.5", "c.5"}
)
_MILESTONE_C5_TOKEN_RE = re.compile(
    r"(?<![a-z0-9])(?:milestone[-_]c\.?5|workstream[-_]c\.?5|c\.5|rg0[1-4])(?![0-9])"
)
_MILESTONE_C6_IDS: frozenset[str] = frozenset(
    {"milestone-c6", "milestone_c6", "milestone-c.6", "milestone_c.6", "c.6"}
)
_MILESTONE_C6_TOKEN_RE = re.compile(
    r"(?<![a-z0-9])(?:milestone[-_]c\.?6|workstream[-_]c\.?6|c\.6|cisl0[1-3])(?![0-9])"
)
_MILESTONE_C7_IDS: frozenset[str] = frozenset(
    {"milestone-c7", "milestone_c7", "milestone-c.7", "milestone_c.7", "c.7"}
)
_MILESTONE_C7_TOKEN_RE = re.compile(
    r"(?<![a-z0-9])(?:milestone[-_]c\.?7|workstream[-_]c\.?7|c\.7|rce0[1-3])(?![0-9])"
)
_MILESTONE_D_IDS: frozenset[str] = frozenset(
    {
        "milestone-d",
        "milestone_d",
        "workstream-d",
        "workstream_d",
        "aipc-2.0-milestone-d",
    }
)
_MILESTONE_D_TOKEN_RE = re.compile(
    r"(?<![a-z0-9])(?:milestone[-_]?d|workstream[-_]?d|aipc[-_.]?2\.?0[-_.]?d|d0[1-3])(?![0-9])"
)
_STRICTLY_UNAUTHORIZED_FUTURE_RE = re.compile(
    r"(?<![a-z0-9])(?:c(?:0[4-9]|[1-9]\d)|d(?:0[4-9]|[1-9]\d)|"
    r"rg(?:00|0[5-9]|[1-9]\d)|cisl(?:00|0[4-9]|[1-9]\d)|rce(?:00|0[4-9]|[1-9]\d)|"
    r"phase[-_]?(?:2[5-9]|[3-9]\d|[1-9]\d{2,})|"
    r"milestone[-_][e-z](?![a-z])|workstream[-_][e-z](?![a-z])|"
    r"[e-z]0[1-9]|[e-z][1-9]\d)(?![0-9])"
)
_UNAUTHORIZED_FUTURE_TOKEN_RE = re.compile(
    r"(?<![a-z0-9])(?:c(?:0[4-9]|[1-9]\d)|d(?:0[1-9]|[1-9]\d)|"
    r"rg(?:00|0[5-9]|[1-9]\d)|cisl(?:00|0[4-9]|[1-9]\d)|rce(?:00|0[4-9]|[1-9]\d)|"
    r"phase[-_](?:2[5-9]|[3-9]\d|[1-9]\d{2,})|"
    r"milestone[-_][d-z](?![a-z]))(?![0-9])"
)
_UNAUTHORIZED_FUTURE_TASK_TOKEN_RE = re.compile(
    r"(?<![a-z0-9])(?:d(?:0[1-9]|[1-9]\d)|"
    r"rg(?:00|0[5-9]|[1-9]\d)|cisl(?:00|0[4-9]|[1-9]\d)|rce(?:00|0[4-9]|[1-9]\d)|"
    r"phase[-_](?:2[5-9]|[3-9]\d|[1-9]\d{2,})|"
    r"milestone[-_][d-z](?![a-z]))(?![0-9])"
)
_LEGACY_MILESTONE_C_TASK_LABEL_RE = re.compile(r"^task[-_]c\d{2}[-_][a-z][a-z0-9_-]*$")

_DEFAULT_PROTECTED_HARNESS_GLOBS: tuple[NonBlank, ...] = (
    "tests/acceptance/**",
    "tests/trusted/**",
    "conftest.py",
    "**/conftest.py",
    "src/aipc/review/gate.py",
    "src/aipc/review/trusted_acceptance_harness.py",
    "src/aipc/controller/task_queue.py",
    "src/aipc/approvals/**",
)

_UNITTEST_ASSERT_METHODS = frozenset(
    {
        "assertEqual",
        "assertNotEqual",
        "assertTrue",
        "assertFalse",
        "assertRaises",
        "assertIn",
        "assertNotIn",
        "assertIs",
        "assertIsNone",
        "assertIsNotNone",
    }
)


def _normalize_rel_path(path: str) -> str:
    normalized = path.replace("\\", "/").strip()
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def _normalize_test_node_id(test_node_id: str) -> str:
    parts = [part.strip() for part in test_node_id.split("::")]
    if not parts:
        return ""
    parts[0] = _normalize_rel_path(parts[0])
    return "::".join(parts)


def _normalize_criterion_test_nodes(
    raw: Mapping[str, str | Sequence[str]] | None,
) -> dict[str, tuple[str, ...]]:
    if not raw:
        return {}
    normalized: dict[str, tuple[str, ...]] = {}
    for cid, nodes in raw.items():
        if isinstance(nodes, str):
            items = (_normalize_test_node_id(nodes),)
        else:
            items = tuple(_normalize_test_node_id(n) for n in nodes)
        normalized[str(cid)] = items
    return normalized


def _ptm3_criterion_execution_nodes(
    approved: Mapping[str, tuple[str, ...]],
    requested: Mapping[str, str | Sequence[str]] | None,
) -> dict[str, tuple[str, ...]]:
    """PTM-3 may run only the whole criterion map pinned by the verified manifest."""
    selected = _normalize_criterion_test_nodes(approved if requested is None else requested)
    if not approved or selected != approved:
        raise ValueError(f"{TRUSTED_HARNESS_TAMPER_DETECTED}: PTM-3 criterion_test_nodes mismatch")
    return selected


def _contains_unauthorized_prefix(
    value: str,
    *,
    allow_legacy_c_task_label: bool = False,
) -> bool:
    norm = value.strip().lower()
    if any(prefix in norm for prefix in UNAUTHORIZED_MILESTONE_PREFIXES):
        return True
    if allow_legacy_c_task_label and _LEGACY_MILESTONE_C_TASK_LABEL_RE.fullmatch(norm):
        return bool(_UNAUTHORIZED_FUTURE_TASK_TOKEN_RE.search(norm))
    return bool(_UNAUTHORIZED_FUTURE_TOKEN_RE.search(norm))


def assert_milestone_c_scope_authorized(
    milestone_id: str,
    phase_id: str | None = None,
    task_id: str | None = None,
    *,
    approval_id: str | None = None,
    approval_evidence_path: Path | str | None = None,
    project_id: str | None = None,
    in_scope_paths: Sequence[str] | None = None,
    milestone_trust_context: MilestoneAuthorizationTrustContext | None = None,
    diff_workspace: Path | None = None,
    diff_candidate_sha: str | None = None,
    key_failure_out: list[str] | None = None,
) -> None:
    """Fail closed if Milestone D (without external trust) or any unauthorized scope is used."""
    norm_milestone = milestone_id.strip().lower()
    if norm_milestone == PTM3_RELEASE_MILESTONE:
        if (
            project_id is None
            or not approval_id
            or approval_evidence_path is None
            or milestone_trust_context is None
        ):
            raise ValueError(
                "PTM-3 release harness requires explicit project, approval_id, "
                "approval path, and milestone_trust_context"
            )
        try:
            resolved_app = Path(str(approval_evidence_path)).resolve()
        except OSError as exc:
            raise ValueError("Invalid PTM-3 approval_evidence_path") from exc
        if (
            milestone_trust_context.expected_milestone_id.strip().lower() != PTM3_RELEASE_MILESTONE
            or milestone_trust_context.expected_project_id != project_id
            or milestone_trust_context.expected_approval_id != approval_id
            or milestone_trust_context.record_path.resolve() != resolved_app
        ):
            raise ValueError("PTM-3 milestone_trust_context conflicts with manifest identity")
        from aipc.controller.milestone_authorization import (
            ControllerMilestoneAuthorizationRecord,
            MilestoneAuthorizationError,
            _authorization_payload,
            _matches_prefix,
            _resolve_trusted_record_path,
            load_operator_hmac_key,
            verify_approval_record_hmac,
        )

        try:
            resolved_rec_path = _resolve_trusted_record_path(
                milestone_trust_context.record_path,
                trusted_external_root=milestone_trust_context.trusted_external_root,
                excluded_roots=milestone_trust_context.excluded_roots,
            )
            raw_bytes = resolved_rec_path.read_bytes()
            if not hmac.compare_digest(
                hashlib.sha256(raw_bytes).hexdigest(),
                milestone_trust_context.expected_record_sha256,
            ):
                raise ValueError("approval record SHA-256 mismatch")
            raw_obj = json.loads(raw_bytes.decode("utf-8"))
            if milestone_trust_context.hmac_key_path is not None:
                key_ok = True
                try:
                    load_operator_hmac_key(
                        milestone_trust_context.hmac_key_path,
                        forbidden_roots=milestone_trust_context.excluded_roots,
                    )
                except MilestoneAuthorizationError:
                    if key_failure_out is None:
                        raise
                    key_ok = False
                    key_failure_out.append("INVALID_COMMANDER_GRANT_KEY")
                if key_ok:
                    verify_approval_record_hmac(
                        raw_obj,
                        milestone_trust_context.hmac_key_path,
                        forbidden_roots=milestone_trust_context.excluded_roots,
                    )
            record = ControllerMilestoneAuthorizationRecord.model_validate(
                _authorization_payload(raw_obj)
            )
        except Exception as exc:
            raise ValueError(f"PTM-3 approval verification failed: {exc}") from exc
        if (
            record.decision != "APPROVED"
            or record.expires_at is None
            or (
                record.expires_at
                if record.expires_at.tzinfo
                else record.expires_at.replace(tzinfo=UTC)
            )
            <= datetime.now(UTC)
            or not hmac.compare_digest(
                record.approval_digest,
                milestone_trust_context.expected_approval_digest,
            )
            or record.project_id != project_id
            or record.milestone_id.strip().lower() != PTM3_RELEASE_MILESTONE
            or record.commander_id != milestone_trust_context.expected_commander_id
            or record.approval_id != approval_id
            or (
                milestone_trust_context.required_phase_id is not None
                and phase_id is not None
                and phase_id != milestone_trust_context.required_phase_id
            )
            or (phase_id is not None and phase_id not in record.approved_scope.workstreams)
            or not record.approved_scope.task_ids
            or (
                task_id is not None
                and (not task_id.strip() or task_id not in record.approved_scope.task_ids)
            )
        ):
            raise ValueError("Verified PTM-3 grant identity or scope mismatch")
        scope_paths: list[str] = list(in_scope_paths or ())
        if diff_workspace is not None and diff_candidate_sha is not None:
            base_sha = (record.approved_scope.baseline_commit_sha or "").strip()
            if not base_sha:
                raise ValueError("PTM-3 criterion execution requires approved baseline_commit_sha")
            diff_out = git_read(
                diff_workspace, "diff", "--name-only", "--no-renames", base_sha, diff_candidate_sha
            ).decode("utf-8")
            scope_paths.extend(ln.strip() for ln in diff_out.splitlines() if ln.strip())
        for raw_p in scope_paths:
            norm_p = _normalize_rel_path(raw_p)
            if any(
                _matches_prefix(norm_p, op) for op in record.approved_scope.out_of_scope_paths
            ) or (
                not any(
                    _matches_prefix(norm_p, ap)
                    for ap in record.approved_scope.allowed_path_prefixes
                )
            ):
                raise ValueError(f"Path {raw_p!r} is outside PTM-3 approved milestone scope")
        return
    if norm_milestone == BOOTSTRAP_MILESTONE:
        if phase_id is not None or task_id is not None:
            require_bootstrap_identity(
                project_id=project_id,
                approval_id=approval_id,
                approval_path=approval_evidence_path,
                phase_id=phase_id,
                task_id=task_id,
            )
        elif project_id is None or not approval_id or approval_evidence_path is None:
            raise ValueError(
                "bootstrap harness preparation requires a project and approval identity"
            )
        return
    if norm_milestone in _MILESTONE_D_IDS and milestone_trust_context is not None:
        if _STRICTLY_UNAUTHORIZED_FUTURE_RE.search(norm_milestone):
            raise ValueError(
                f"{UNAUTHORIZED_MILESTONE_D_BLOCKED}: milestone '{milestone_id}' is not authorized"
            )
        if phase_id is not None and _STRICTLY_UNAUTHORIZED_FUTURE_RE.search(
            phase_id.strip().lower()
        ):
            raise ValueError(
                f"{UNAUTHORIZED_MILESTONE_D_BLOCKED}: phase_id '{phase_id}' references "
                "unauthorized future scope"
            )
        if task_id is not None and _STRICTLY_UNAUTHORIZED_FUTURE_RE.search(task_id.strip().lower()):
            raise ValueError(
                f"{UNAUTHORIZED_MILESTONE_D_BLOCKED}: task_id '{task_id}' references "
                "unauthorized future scope"
            )
        other_res = (_MILESTONE_C5_TOKEN_RE, _MILESTONE_C6_TOKEN_RE, _MILESTONE_C7_TOKEN_RE)
        if phase_id is not None and any(r.search(phase_id.strip().lower()) for r in other_res):
            raise ValueError(
                f"{UNAUTHORIZED_MILESTONE_D_BLOCKED}: phase_id '{phase_id}' references "
                "wrong milestone scope under Milestone D"
            )
        if task_id is not None and any(r.search(task_id.strip().lower()) for r in other_res):
            raise ValueError(
                f"{UNAUTHORIZED_MILESTONE_D_BLOCKED}: task_id '{task_id}' references "
                "wrong milestone scope under Milestone D"
            )
        effective_phase = phase_id
        if effective_phase is None and task_id is not None:
            m = re.search(r"(?<![a-z0-9])(d0[1-3])(?![0-9])", task_id.strip().lower())
            if m is not None:
                effective_phase = m.group(1)
        try:
            verified = load_and_verify_milestone_authorization(
                milestone_trust_context,
                phase_id=effective_phase,
                in_scope_paths=in_scope_paths or (),
            )
            if _normalize_milestone_id(verified.milestone_id) != "milestone-d":
                raise ValueError(
                    f"milestone_id mismatch: expected 'milestone-d', got {verified.milestone_id!r}"
                )
            if project_id is not None and verified.project_id != project_id:
                raise ValueError(
                    f"project_id mismatch: expected {project_id!r}, got {verified.project_id!r}"
                )
            if approval_id is not None and verified.approval_id != approval_id:
                raise ValueError(
                    f"approval_id mismatch: expected {approval_id!r}, got {verified.approval_id!r}"
                )
        except Exception as exc:
            raise ValueError(
                f"{UNAUTHORIZED_MILESTONE_D_BLOCKED}: milestone '{milestone_id}' "
                f"authorization failed ({exc})"
            ) from exc
        return

    if _contains_unauthorized_prefix(norm_milestone):
        raise ValueError(
            f"{UNAUTHORIZED_MILESTONE_D_BLOCKED}: milestone '{milestone_id}' is not authorized"
        )
    if phase_id is not None and _contains_unauthorized_prefix(phase_id):
        raise ValueError(
            f"{UNAUTHORIZED_MILESTONE_D_BLOCKED}: phase_id '{phase_id}' references "
            "unauthorized Milestone D scope"
        )
    if task_id is not None and _contains_unauthorized_prefix(
        task_id,
        allow_legacy_c_task_label=norm_milestone == "milestone-c",
    ):
        raise ValueError(
            f"{UNAUTHORIZED_MILESTONE_D_BLOCKED}: task_id '{task_id}' references "
            "unauthorized Milestone D scope"
        )

    is_c5 = norm_milestone in _MILESTONE_C5_IDS
    is_c6 = norm_milestone in _MILESTONE_C6_IDS
    is_c7 = norm_milestone in _MILESTONE_C7_IDS
    if is_c5 or is_c6 or is_c7:
        label = "C.7" if is_c7 else "C.6" if is_c6 else "C.5"
        if approval_evidence_path is None or not str(approval_evidence_path).strip():
            raise ValueError(
                f"{UNAUTHORIZED_MILESTONE_D_BLOCKED}: milestone '{milestone_id}' requires "
                f"persisted {label} approval evidence"
            )
        other_res = (
            (_MILESTONE_C5_TOKEN_RE, _MILESTONE_C6_TOKEN_RE)
            if is_c7
            else (_MILESTONE_C5_TOKEN_RE, _MILESTONE_C7_TOKEN_RE)
            if is_c6
            else (_MILESTONE_C6_TOKEN_RE, _MILESTONE_C7_TOKEN_RE)
        )
        if phase_id is not None and any(r.search(phase_id.strip().lower()) for r in other_res):
            raise ValueError(
                f"{UNAUTHORIZED_MILESTONE_D_BLOCKED}: phase_id '{phase_id}' references "
                f"wrong milestone scope under {label}"
            )
        if task_id is not None and any(r.search(task_id.strip().lower()) for r in other_res):
            raise ValueError(
                f"{UNAUTHORIZED_MILESTONE_D_BLOCKED}: task_id '{task_id}' references "
                f"wrong milestone scope under {label}"
            )
        effective_phase = phase_id
        if effective_phase is None and task_id is not None:
            pattern = (
                r"(?<![a-z0-9])(rce0[1-3])(?![0-9])"
                if is_c7
                else r"(?<![a-z0-9])(cisl0[1-3])(?![0-9])"
                if is_c6
                else r"(?<![a-z0-9])(rg0[1-4])(?![0-9])"
            )
            m = re.search(pattern, task_id.strip().lower())
            if m is not None:
                effective_phase = m.group(1)
        try:
            evidence = load_milestone_authorization_evidence(
                Path(str(approval_evidence_path).strip())
            )
            verify_milestone_authorization_scope(
                evidence,
                project_id=project_id or evidence.project_id,
                milestone_id=milestone_id,
                phase_id=effective_phase or evidence.authorized_workstreams[0],
                in_scope_paths=in_scope_paths or (),
                expected_approval_id=approval_id,
            )
        except Exception as exc:
            raise ValueError(
                f"{UNAUTHORIZED_MILESTONE_D_BLOCKED}: milestone '{milestone_id}' "
                f"authorization failed ({exc})"
            ) from exc
        return

    if norm_milestone not in AUTHORIZED_MILESTONE_IDS:
        raise ValueError(
            f"{UNAUTHORIZED_MILESTONE_D_BLOCKED}: milestone '{milestone_id}' is not authorized"
        )
    if phase_id is not None and _MILESTONE_C5_TOKEN_RE.search(phase_id.strip().lower()):
        raise ValueError(
            f"{UNAUTHORIZED_MILESTONE_D_BLOCKED}: phase_id '{phase_id}' references "
            "Milestone C.5 scope under non-C.5 milestone"
        )
    if task_id is not None and _MILESTONE_C5_TOKEN_RE.search(task_id.strip().lower()):
        raise ValueError(
            f"{UNAUTHORIZED_MILESTONE_D_BLOCKED}: task_id '{task_id}' references "
            "Milestone C.5 scope under non-C.5 milestone"
        )
    if phase_id is not None and _MILESTONE_C6_TOKEN_RE.search(phase_id.strip().lower()):
        raise ValueError(
            f"{UNAUTHORIZED_MILESTONE_D_BLOCKED}: phase_id '{phase_id}' references "
            "Milestone C.6 scope under non-C.6 milestone"
        )
    if task_id is not None and _MILESTONE_C6_TOKEN_RE.search(task_id.strip().lower()):
        raise ValueError(
            f"{UNAUTHORIZED_MILESTONE_D_BLOCKED}: task_id '{task_id}' references "
            "Milestone C.6 scope under non-C.6 milestone"
        )
    if phase_id is not None and _MILESTONE_C7_TOKEN_RE.search(phase_id.strip().lower()):
        raise ValueError(
            f"{UNAUTHORIZED_MILESTONE_D_BLOCKED}: phase_id '{phase_id}' references "
            "Milestone C.7 scope under non-C.7 milestone"
        )
    if task_id is not None and _MILESTONE_C7_TOKEN_RE.search(task_id.strip().lower()):
        raise ValueError(
            f"{UNAUTHORIZED_MILESTONE_D_BLOCKED}: task_id '{task_id}' references "
            "Milestone C.7 scope under non-C.7 milestone"
        )
    if approval_evidence_path is not None:
        raw_path = str(approval_evidence_path).strip()
        if not raw_path:
            raise ValueError(
                f"{UNAUTHORIZED_MILESTONE_D_BLOCKED}: milestone '{milestone_id}' "
                "received empty approval_evidence_path"
            )
        try:
            evidence = load_milestone_authorization_evidence(Path(raw_path))
            verify_milestone_c_authorization_scope(
                evidence,
                project_id=project_id or evidence.project_id,
                milestone_id=milestone_id,
                phase_id=phase_id or evidence.authorized_workstreams[0],
                in_scope_paths=in_scope_paths or (),
                expected_approval_id=approval_id,
            )
        except Exception as exc:
            raise ValueError(
                f"{UNAUTHORIZED_MILESTONE_D_BLOCKED}: milestone '{milestone_id}' "
                f"authorization failed ({exc})"
            ) from exc


_CONTROLLER_TEST_ROOT = "tests/_aipc_controller"
ExecutionBackend = Literal["host_sandbox", "docker_container"]
ExecutionAssuranceClass = Literal[
    "host_sandbox_restricted",
    "deterministic_isolated_execution_evidence",
]
ContainerImageDigest = Annotated[str, Field(strict=True, pattern=r"^sha256:[0-9a-f]{64}$")]


def _canonical_container_criterion_command(test_node_id: str) -> str:
    norm_node = _normalize_test_node_id(test_node_id)
    return (
        "python3 -B -P -m pytest --noconftest -p no:cacheprovider "
        "-o addopts= -o filterwarnings=default -vv --basetemp=/tmp/pytest "
        f"{norm_node}"
    )


def _compute_manifest_digest(
    manifest_id: str,
    project_id: str,
    milestone_id: str,
    manifest_authority: Literal["trusted_operator", "stable_controller"],
    pinned_file_sha256: dict[str, str],
    protected_harness_globs: tuple[str, ...] | list[str],
    required_criterion_ids: tuple[str, ...] | list[str] = (),
    require_behavioral_assertions: bool = True,
    forbid_test_deletion: bool = True,
    criterion_test_nodes: Mapping[str, Sequence[str] | str] | None = None,
    approval_id: str | None = None,
    approval_evidence_path: str | None = None,
    controller_tests: Mapping[str, tuple[str, str]] | None = None,
    execution_backend: ExecutionBackend = "host_sandbox",
    approved_container_image: str | None = None,
    execution_assurance_class: ExecutionAssuranceClass | None = None,
) -> str:
    """Compute canonical SHA-256 digest over TrustedHarnessManifest policy fields."""
    norm_nodes = _normalize_criterion_test_nodes(criterion_test_nodes)
    payload: tuple[object, ...] = (
        manifest_id,
        project_id,
        milestone_id,
        manifest_authority,
        dict(sorted(pinned_file_sha256.items())),
        list(protected_harness_globs),
        list(required_criterion_ids),
        bool(require_behavioral_assertions),
        bool(forbid_test_deletion),
    )
    if norm_nodes:
        payload = (
            *payload,
            {k: list(v) for k, v in sorted(norm_nodes.items())},
        )
    if approval_id is not None or approval_evidence_path is not None:
        payload = (*payload, approval_id, approval_evidence_path)
    if controller_tests:
        payload = (*payload, dict(controller_tests))
    if execution_backend != "host_sandbox" or approved_container_image is not None:
        payload = (*payload, execution_backend, approved_container_image)
    if execution_assurance_class is not None:
        payload = (*payload, execution_assurance_class)
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class TrustedHarnessManifest(CanonicalRecord):
    """Manifest pinning protected trusted acceptance harness paths and SHA-256 digests."""

    manifest_id: NonBlank
    project_id: NonBlank
    milestone_id: NonBlank
    manifest_authority: Literal["trusted_operator", "stable_controller"] = "trusted_operator"
    manifest_digest: Digest | None = None
    trusted_manifest_path: str | None = None
    approval_id: str | None = None
    approval_evidence_path: str | None = None
    milestone_trust_context: MilestoneAuthorizationTrustContext | None = None
    protected_harness_globs: tuple[NonBlank, ...] = _DEFAULT_PROTECTED_HARNESS_GLOBS
    pinned_file_sha256: dict[str, Digest] = Field(default_factory=dict)
    pre_workspace_snapshot: dict[str, Digest] = Field(default_factory=dict)
    required_criterion_ids: tuple[NonBlank, ...] = ()
    criterion_test_nodes: dict[str, tuple[NonBlank, ...]] = Field(default_factory=dict)
    require_behavioral_assertions: StrictBool = True
    forbid_test_deletion: StrictBool = True
    controller_tests: dict[str, tuple[NonBlank, NonBlank]] = Field(default_factory=dict)
    execution_backend: ExecutionBackend = "host_sandbox"
    approved_container_image: ContainerImageDigest | None = None
    execution_assurance_class: ExecutionAssuranceClass | None = None

    @model_serializer(mode="wrap")
    def _omit_empty_controller_inventory(self, handler):
        data = handler(self)
        if not self.controller_tests:
            data.pop("controller_tests", None)
        if self.execution_backend == "host_sandbox" and self.approved_container_image is None:
            data.pop("execution_backend", None)
            data.pop("approved_container_image", None)
        if self.execution_assurance_class is None:
            data.pop("execution_assurance_class", None)
        return data

    @field_validator("criterion_test_nodes", mode="before")
    @classmethod
    def _validate_criterion_test_nodes(cls, value: object) -> dict[str, tuple[str, ...]]:
        if value is None:
            return {}
        if not isinstance(value, Mapping):
            raise ValueError("criterion_test_nodes must be a mapping")
        out: dict[str, tuple[str, ...]] = {}
        for cid, nodes in value.items():
            if isinstance(nodes, str):
                items = (_normalize_test_node_id(nodes),)
            elif isinstance(nodes, Sequence) and not isinstance(nodes, (bytes, bytearray)):
                items = tuple(_normalize_test_node_id(str(n)) for n in nodes)
            else:
                raise ValueError(
                    f"criterion_test_nodes[{cid!r}] must be a string or sequence of strings"
                )
            if not items:
                raise ValueError(f"criterion_test_nodes[{cid!r}] must not be empty")
            out[str(cid)] = items
        return out

    @model_validator(mode="after")
    def validate_manifest(self) -> Self:
        assert_milestone_c_scope_authorized(
            self.milestone_id,
            approval_id=self.approval_id,
            approval_evidence_path=self.approval_evidence_path,
            project_id=self.project_id,
            milestone_trust_context=self.milestone_trust_context,
        )
        if not self.pinned_file_sha256:
            raise ValueError(
                "TrustedHarnessManifest requires at least one pinned_file_sha256 entry"
            )
        if self.controller_tests:
            registered = {
                node.split("::", 1)[0]
                for nodes in self.criterion_test_nodes.values()
                for node in nodes
            }
            if (
                self.milestone_id not in (BOOTSTRAP_MILESTONE, PTM3_RELEASE_MILESTONE)
                or self.manifest_authority != "stable_controller"
                or not self.approval_id
                or not self.approval_evidence_path
                or not self.manifest_digest
                or not self.trusted_manifest_path
                or not set(self.controller_tests) <= registered & self.pinned_file_sha256.keys()
                or any(
                    not re.fullmatch(r"tests/_aipc_controller/test_[a-z0-9_]+\.py", name)
                    for name in self.controller_tests
                )
            ):
                raise ValueError(
                    f"{TRUSTED_HARNESS_TAMPER_DETECTED}: invalid Controller criterion inventory"
                )
        if self.execution_backend == "docker_container":
            if self.approved_container_image is None:
                raise ValueError(
                    f"{TRUSTED_HARNESS_TAMPER_DETECTED}: docker_container backend requires "
                    "an immutable sha256 approved_container_image"
                )
            if self.execution_assurance_class != "deterministic_isolated_execution_evidence":
                raise ValueError(
                    f"{TRUSTED_HARNESS_TAMPER_DETECTED}: invalid execution_assurance_class "
                    "for docker_container"
                )
        else:
            if self.approved_container_image is not None:
                raise ValueError(
                    f"{TRUSTED_HARNESS_TAMPER_DETECTED}: approved_container_image is only "
                    "valid for docker_container execution_backend"
                )
            if self.execution_assurance_class == "deterministic_isolated_execution_evidence":
                raise ValueError(
                    f"{TRUSTED_HARNESS_TAMPER_DETECTED}: docker assurance class is only "
                    "valid for docker_container execution_backend"
                )
        if self.manifest_digest is not None:
            expected_digest = _compute_manifest_digest(
                self.manifest_id,
                self.project_id,
                self.milestone_id,
                self.manifest_authority,
                self.pinned_file_sha256,
                self.protected_harness_globs,
                self.required_criterion_ids,
                self.require_behavioral_assertions,
                self.forbid_test_deletion,
                self.criterion_test_nodes,
                self.approval_id,
                self.approval_evidence_path,
                self.controller_tests,
                self.execution_backend,
                self.approved_container_image,
                self.execution_assurance_class,
            )
            if self.manifest_digest != expected_digest:
                raise ValueError(f"{TRUSTED_HARNESS_TAMPER_DETECTED}: manifest_digest mismatch")
        assert_no_secrets(self.model_dump(mode="json"))
        return self


_SNAPSHOT_IGNORED_DIRS = frozenset({".git", "__pycache__", ".pytest_cache", ".ruff_cache", ".venv"})


def _snapshot_workspace_files(
    workspace_root: Path, *, ignored_dirs: frozenset[str] = _SNAPSHOT_IGNORED_DIRS
) -> dict[str, str]:
    """Capture normalized relative path -> SHA-256 hex digest for all workspace files."""
    snapshot: dict[str, str] = {}
    if not workspace_root.exists() or not workspace_root.is_dir():
        return snapshot
    for path in sorted(workspace_root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(workspace_root)
        if any(part in ignored_dirs for part in rel.parts):
            continue
        norm_rel = _normalize_rel_path(rel.as_posix())
        snapshot[norm_rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return snapshot


def _operator_test_blob(manifest_path: Path, workspace: Path, sha256: str) -> Path:
    store = manifest_path.parent / "operator-test-blobs"
    blob = store / sha256
    if store.resolve() != store or blob.resolve() != blob or blob.is_relative_to(workspace):
        raise ValueError(f"{TRUSTED_HARNESS_TAMPER_DETECTED}: unsafe operator test store")
    return blob


def _workspace_file(path: str) -> PurePosixPath:
    rel = PurePosixPath(path)
    if (
        rel.as_posix() != path
        or rel.is_absolute()
        or not rel.parts
        or ".." in rel.parts
        or any(part.casefold() == ".git" for part in rel.parts)
        or "\\" in path
        or ":" in path
    ):
        raise ValueError(f"{TRUSTED_HARNESS_TAMPER_DETECTED}: invalid relative path")
    return rel


def _read_operator_test(manifest: TrustedHarnessManifest, workspace: Path, test_file: str) -> bytes:
    _workspace_file(test_file)
    if test_file in manifest.controller_tests and os.path.lexists(
        workspace / _CONTROLLER_TEST_ROOT
    ):
        raise ValueError(
            f"{TRUSTED_HARNESS_TAMPER_DETECTED}: Candidate defines Controller test namespace"
        )
    expected = manifest.pinned_file_sha256[test_file]
    assert manifest.trusted_manifest_path is not None
    manifest_path = Path(manifest.trusted_manifest_path).resolve()
    try:
        content = _operator_test_blob(manifest_path, workspace, expected).read_bytes()
    except OSError as exc:
        raise ValueError(
            f"{TRUSTED_HARNESS_TAMPER_DETECTED}: operator test blob unavailable"
        ) from exc
    if hashlib.sha256(content).hexdigest() != expected:
        raise ValueError(f"{TRUSTED_HARNESS_TAMPER_DETECTED}: operator test digest mismatch")
    return content


def _candidate_git(workspace: Path, *args: str, input_data: bytes | None = None) -> bytes:
    env = {
        name: value
        for name, value in build_sanitized_child_env().items()
        if not name.upper().startswith("GIT_")
    }
    try:
        result = subprocess.run(
            [
                "git",
                "--no-optional-locks",
                "--no-replace-objects",
                "-c",
                "core.fsmonitor=false",
                *args,
            ],
            cwd=workspace,
            env=env,
            stdin=subprocess.DEVNULL if input_data is None else None,
            input=input_data,
            capture_output=True,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"{_CANDIDATE_GIT_MISMATCH}: Git unavailable") from exc
    if result.returncode != 0:
        raise ValueError(f"{_CANDIDATE_GIT_MISMATCH}: Git command failed")
    return result.stdout


def _observe_candidate_tree(workspace: Path, candidate_sha: str) -> tuple[str, bytes]:
    root = _candidate_git(workspace, "rev-parse", "--show-toplevel").decode().rstrip("\r\n")
    head = _candidate_git(workspace, "rev-parse", "--verify", "HEAD").decode().strip()
    if Path(root).resolve() != workspace or head != candidate_sha:
        raise ValueError(f"{_CANDIDATE_GIT_MISMATCH}: expected candidate HEAD")
    status = _candidate_git(
        workspace, "status", "--porcelain=v1", "-z", "-uall", "--ignore-submodules=none"
    )
    index_files = _candidate_git(workspace, "ls-files", "-v", "-z")
    if status or any(
        line[:1] == b"S" or line[:1].islower() for line in index_files.split(b"\0") if line
    ):
        raise ValueError(f"{_CANDIDATE_GIT_MISMATCH}: candidate checkout is dirty or masked")
    tree = _candidate_git(workspace, "ls-tree", "-r", "-z", head)
    return head, tree


def _read_candidate_snapshot(workspace: Path, tree: bytes) -> dict[str, tuple[bytes, bool]]:
    """Read raw Git blobs so Git attributes and checkout filters cannot transform them."""
    entries: list[tuple[str, bytes, bool]] = []
    for entry in tree.split(b"\0")[:-1]:
        header, name = entry.split(b"\t", 1)
        mode, kind, object_id = header.split()
        rel = _workspace_file(name.decode()).as_posix()
        if kind != b"blob" or mode not in (b"100644", b"100755") or rel.endswith((".pyc", ".pyo")):
            raise ValueError(f"{_CANDIDATE_GIT_MISMATCH}: unsupported candidate tree entry")
        entries.append((rel, object_id, mode == b"100755"))

    snapshot: dict[str, tuple[bytes, bool]] = {}
    objects = b"".join(object_id + b"\n" for _, object_id, _ in entries)
    stream = io.BytesIO(_candidate_git(workspace, "cat-file", "--batch", input_data=objects))
    for rel, object_id, executable in entries:
        header = stream.readline().split()
        if len(header) != 3 or header[:2] != [object_id, b"blob"] or not header[2].isdigit():
            raise ValueError(f"{_CANDIDATE_GIT_MISMATCH}: Git blob unavailable")
        size = int(header[2])
        content = stream.read(size)
        blob_hash = hashlib.new("sha1" if len(object_id) == 40 else "sha256")
        blob_hash.update(f"blob {size}\0".encode("ascii"))
        blob_hash.update(content)
        if stream.read(1) != b"\n" or blob_hash.hexdigest().encode("ascii") != object_id:
            raise ValueError(f"{_CANDIDATE_GIT_MISMATCH}: Git blob differs from tree")
        snapshot[rel] = (content, executable)
    return snapshot


def _criterion_unresolved_cleanup_marker(directory: Path) -> Path:
    return directory / "unresolved_container_cleanup.json"


def _persist_criterion_unresolved_cleanup(
    directory: Path,
    *,
    container_name: str,
    criterion_id: str,
    candidate_sha: str,
    phase_id: str | None,
    task_id: str | None,
    attempt: int | None,
    detail: str,
    status: str = "unresolved_cleanup",
) -> Path:
    marker_path = _criterion_unresolved_cleanup_marker(directory)
    payload = {
        "status": status,
        "error_code": "CONTAINER_CLEANUP_UNRESOLVED",
        "container_name": container_name,
        "criterion_id": criterion_id,
        "candidate_sha": candidate_sha,
        "phase_id": phase_id,
        "task_id": task_id,
        "attempt": attempt,
        "detail": detail,
        "requires_commander_reconciliation": True,
    }
    assert_no_secrets(payload)
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=directory, delete=False, newline="\n"
    ) as tmp:
        tmp_path = Path(tmp.name)
        tmp.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
        tmp.flush()
        os.fsync(tmp.fileno())
    tmp_path.replace(marker_path)
    return marker_path


def _cleanup_and_verify_docker_container(
    docker_bin: str,
    container_name: str,
    sanitized_env: Mapping[str, str],
    *,
    rm_timeout: int = 15,
    inspect_timeout: int = 10,
) -> tuple[bool, str]:
    """Run bounded container removal and confirm absence via docker inspect."""
    rm_detail = ""
    try:
        rm_proc = subprocess.run(
            [docker_bin, "rm", "-f", container_name],
            env=dict(sanitized_env),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=rm_timeout,
            check=False,
        )
        if rm_proc.returncode != 0:
            rm_detail = (rm_proc.stderr or rm_proc.stdout or f"rm rc={rm_proc.returncode}").strip()
    except (OSError, subprocess.SubprocessError) as exc:
        rm_detail = f"rm error: {exc}"

    try:
        inspect_proc = subprocess.run(
            [docker_bin, "inspect", "--format", "{{.State.Status}}", container_name],
            env=dict(sanitized_env),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=inspect_timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        detail = f"inspect error: {exc}"
        if rm_detail:
            detail = f"{rm_detail}; {detail}"
        return False, detail

    if inspect_proc.returncode == 0:
        state_val = (inspect_proc.stdout or "").strip() or "unknown"
        detail = f"container still exists (state={state_val})"
        if rm_detail:
            detail = f"{rm_detail}; {detail}"
        return False, detail

    inspect_msg = ((inspect_proc.stderr or "") + "\n" + (inspect_proc.stdout or "")).strip()
    lowered = inspect_msg.casefold()
    if "no such object" in lowered or "no such container" in lowered:
        return True, f"confirmed_removed:{container_name}"

    detail = f"inspect rc={inspect_proc.returncode}: {inspect_msg or 'unconfirmed'}"
    if rm_detail:
        detail = f"{rm_detail}; {detail}"
    return False, detail


def _run_container_criterion_node(
    *,
    execution_root: Path,
    norm_test_file: str,
    test_node_id: str,
    test_file_sha256: str,
    approved_container_image: str,
    sanitized_env: Mapping[str, str],
    timeout_seconds: int,
    marker_dirs: Sequence[Path] = (),
    criterion_id: str = "",
    candidate_sha: str = "",
    phase_id: str | None = None,
    task_id: str | None = None,
    attempt: int | None = None,
) -> tuple[
    int,
    str,
    str,
    str,
    Literal["not_applicable", "confirmed_removed", "unresolved_cleanup"] | None,
    str | None,
]:
    """Run one pinned criterion test node inside a hardened, network-disabled Docker container."""
    docker_bin = shutil.which("docker")
    if not docker_bin:
        raise ValueError("CONTAINER_BACKEND_UNAVAILABLE: docker executable not found")
    inspect_proc = subprocess.run(
        [docker_bin, "image", "inspect", "--format", "{{.Id}}", approved_container_image],
        env=dict(sanitized_env),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    observed_image = (inspect_proc.stdout or "").strip()
    if inspect_proc.returncode != 0 or observed_image != approved_container_image:
        raise ValueError(
            "CONTAINER_BACKEND_UNAVAILABLE: approved immutable container image is missing or "
            "digest mismatch"
        )
    norm_node = _normalize_test_node_id(test_node_id)
    canonical_cmd = _canonical_container_criterion_command(norm_node)
    bootstrap = "\n".join(
        [
            "import hashlib, pathlib, subprocess, sys",
            "pathlib.Path('/tmp/scratch').mkdir(parents=True, exist_ok=True)",
            "pathlib.Path('/tmp/pytest').mkdir(parents=True, exist_ok=True)",
            f"test_path = pathlib.Path('/snapshot') / {norm_test_file!r}",
            f"if hashlib.sha256(test_path.read_bytes()).hexdigest() != {test_file_sha256!r}:",
            "    sys.stderr.write('TRUSTED_HARNESS_TAMPER_DETECTED: test digest mismatch\\n')",
            "    raise SystemExit(97)",
            "proc = subprocess.run([",
            "    'python3', '-B', '-P', '-m', 'pytest', '--noconftest',",
            "    '-p', 'no:cacheprovider', '-o', 'addopts=', '-o', 'filterwarnings=default',",
            f"    '-vv', '--basetemp=/tmp/pytest', {norm_node!r},",
            "], cwd='/snapshot', check=False)",
            "raise SystemExit(proc.returncode)",
        ]
    )
    container_name = f"aipc-crit-{uuid4().hex[:12]}"
    container_cmd = [
        docker_bin,
        "run",
        "--rm",
        "--name",
        container_name,
        "--network",
        "none",
        "--pull",
        "never",
        "--read-only",
        "--tmpfs",
        "/tmp:rw,exec,nosuid,size=256m",
        "--user",
        "65534:65534",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--pids-limit",
        "64",
        "--memory",
        "512m",
        "-e",
        "HOME=/tmp/scratch",
        "-e",
        "TMPDIR=/tmp/scratch",
        "-e",
        "TEMP=/tmp/scratch",
        "-e",
        "TMP=/tmp/scratch",
        "-e",
        "AIPC_SCRATCH_DIR=/tmp/scratch",
        "-e",
        "PYTHONDONTWRITEBYTECODE=1",
        "-e",
        "PYTHONSAFEPATH=1",
        "-e",
        "PYTHONNOUSERSITE=1",
        "-e",
        "VIRTUAL_ENV=/opt/aipc-venv",
        "-e",
        "PATH=/opt/aipc-venv/bin:/usr/local/bin:/usr/bin:/bin",
        "-e",
        "PYTHONPATH=/snapshot/src",
        "-v",
        f"{execution_root.resolve()}:/snapshot:ro",
        "-w",
        "/snapshot",
        observed_image,
        "python3",
        "-B",
        "-P",
        "-c",
        bootstrap,
    ]
    assert_argv_no_credentials(container_cmd)
    resolved_markers = tuple(dict.fromkeys(Path(d).resolve() for d in marker_dirs))

    def _mark(status: str, detail: str) -> None:
        if resolved_markers:
            _persist_criterion_unresolved_cleanup(
                resolved_markers[0],
                container_name=container_name,
                criterion_id=criterion_id,
                candidate_sha=candidate_sha,
                phase_id=phase_id,
                task_id=task_id,
                attempt=attempt,
                detail=detail,
                status=status,
            )

    def _clear() -> None:
        if resolved_markers:
            _criterion_unresolved_cleanup_marker(resolved_markers[0]).unlink(missing_ok=True)

    with contextlib.ExitStack() as lock_stack:
        if resolved_markers:
            from aipc.project.workspace_git_checkpoint import (
                WorkspaceGitQuiescenceError,
                acquire_controller_lock,
            )

            try:
                lock_stack.enter_context(
                    acquire_controller_lock(
                        resolved_markers[0] / "unresolved_container_cleanup.lock"
                    )
                )
            except WorkspaceGitQuiescenceError as exc:
                raise ValueError(f"CONTAINER_CLEANUP_UNRESOLVED: {exc}") from exc
            if any(_criterion_unresolved_cleanup_marker(d).exists() for d in resolved_markers):
                raise ValueError(
                    "CONTAINER_CLEANUP_UNRESOLVED: Commander reconciliation required before "
                    "further criterion execution"
                )
            _mark("in_flight", f"Criterion container launch in progress: {container_name}")
        try:
            proc = subprocess.run(
                container_cmd,
                env=dict(sanitized_env),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired:
            cleanup_ok, cleanup_detail = _cleanup_and_verify_docker_container(
                docker_bin, container_name, sanitized_env
            )
            if cleanup_ok:
                _clear()
                return (
                    124,
                    f"CONTAINER_CRITERION_TIMEOUT\nCLEANUP_CONFIRMED_REMOVED:{container_name}\n",
                    observed_image,
                    canonical_cmd,
                    "confirmed_removed",
                    None,
                )
            _mark("unresolved_cleanup", cleanup_detail)
            return (
                125,
                f"CONTAINER_CLEANUP_UNRESOLVED:{container_name}\n{cleanup_detail}\n",
                observed_image,
                canonical_cmd,
                "unresolved_cleanup",
                container_name,
            )
        except BaseException as exc:
            cleanup_ok, cleanup_detail = _cleanup_and_verify_docker_container(
                docker_bin, container_name, sanitized_env
            )
            if cleanup_ok:
                _clear()
            else:
                _mark("unresolved_cleanup", f"interrupted={exc}; {cleanup_detail}")
            raise
        if proc.returncode < 0 or proc.returncode in (125, 126, 127):
            cleanup_ok, cleanup_detail = _cleanup_and_verify_docker_container(
                docker_bin, container_name, sanitized_env
            )
            if not cleanup_ok:
                _mark("unresolved_cleanup", f"rc={proc.returncode}; {cleanup_detail}")
                return (
                    125,
                    f"CONTAINER_CLEANUP_UNRESOLVED:{container_name}\n{cleanup_detail}\n",
                    observed_image,
                    canonical_cmd,
                    "unresolved_cleanup",
                    container_name,
                )
        _clear()
    return (
        int(proc.returncode),
        (proc.stdout or "") + (proc.stderr or ""),
        observed_image,
        canonical_cmd,
        None,
        None,
    )


def _write_execution_snapshot(
    root: Path, files: dict[str, tuple[bytes, bool]], test_file: str, test_bytes: bytes
) -> dict[str, str]:
    digests: dict[str, str] = {}
    for rel, (content, executable) in (files | {test_file: (test_bytes, False)}).items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as output:
            output.write(content)
        target.chmod(0o555 if executable else 0o444)
        digests[rel] = hashlib.sha256(content).hexdigest()
    return digests


def build_trusted_harness_manifest(
    *,
    project_id: str,
    milestone_id: str,
    workspace: Path,
    protected_rel_paths: tuple[str, ...],
    manifest_id: str | None = None,
    manifest_authority: Literal["trusted_operator", "stable_controller"] = "trusted_operator",
    protected_harness_globs: tuple[str, ...] = _DEFAULT_PROTECTED_HARNESS_GLOBS,
    required_criterion_ids: tuple[str, ...] = (),
    criterion_test_nodes: Mapping[str, Sequence[str] | str] | None = None,
    require_behavioral_assertions: bool = True,
    forbid_test_deletion: bool = True,
    trusted_manifest_file: Path | None = None,
    trusted_manifest_dir: Path | None = None,
    approval_id: str | None = None,
    approval_evidence_path: Path | str | None = None,
    milestone_trust_context: MilestoneAuthorizationTrustContext | None = None,
    controller_test_sources: Mapping[str, tuple[Path, str, str]] | None = None,
    execution_backend: ExecutionBackend = "host_sandbox",
    approved_container_image: str | None = None,
    execution_assurance_class: ExecutionAssuranceClass | None = None,
) -> TrustedHarnessManifest:
    """Build a TrustedHarnessManifest with SHA-256 digests of protected files in workspace."""
    workspace_root = Path(workspace).resolve()
    approval_path_str: str | None = None
    if approval_evidence_path is not None:
        resolved_approval = Path(approval_evidence_path).resolve()
        if resolved_approval == workspace_root or resolved_approval.is_relative_to(workspace_root):
            raise ValueError(
                f"{TRUSTED_HARNESS_TAMPER_DETECTED}: approval_evidence_path "
                "must not reside inside candidate workspace"
            )
        approval_path_str = str(resolved_approval)
    assert_milestone_c_scope_authorized(
        milestone_id,
        approval_id=approval_id,
        approval_evidence_path=approval_path_str,
        project_id=project_id,
        milestone_trust_context=milestone_trust_context,
    )
    pinned: dict[str, str] = {}
    operator_tests: dict[str, bytes] = {}
    for rel_path in protected_rel_paths:
        norm_rel = _normalize_rel_path(rel_path)
        _workspace_file(norm_rel)
        target = (workspace_root / norm_rel).resolve()
        if not target.is_relative_to(workspace_root):
            raise ValueError(f"Protected path escapes workspace: {rel_path}")
        if not target.is_file():
            raise FileNotFoundError(f"Protected file not found in workspace: {norm_rel}")
        content = target.read_bytes()
        file_digest = hashlib.sha256(content).hexdigest()
        pinned[norm_rel] = file_digest
        if norm_rel.startswith("tests/") and norm_rel.endswith(".py"):
            operator_tests[file_digest] = content
    controller_tests = {}
    for name, (source, author, provenance) in (controller_test_sources or {}).items():
        _workspace_file(name)
        if name in pinned or os.path.lexists(workspace_root / _CONTROLLER_TEST_ROOT):
            raise ValueError(
                f"{TRUSTED_HARNESS_TAMPER_DETECTED}: Controller inventory collides with Candidate"
            )
        root = authorized_root(source.parent)
        if root == workspace_root or root.is_relative_to(workspace_root):
            raise ValueError(f"{TRUSTED_HARNESS_TAMPER_DETECTED}: Controller test must be external")
        with source_file(root, source.name).open("rb") as stream:
            content = stream.read(128 * 1024 + 1)
        if not content or len(content) > 128 * 1024:
            raise ValueError("Controller test size is outside its bound")
        file_digest = hashlib.sha256(content).hexdigest()
        pinned[name] = file_digest
        operator_tests[file_digest] = content
        controller_tests[name] = (author, provenance)

    pre_snap = _snapshot_workspace_files(workspace_root)
    resolved_manifest_id = manifest_id or f"manifest-{uuid4().hex[:12]}"
    if trusted_manifest_file is not None:
        resolved_manifest = Path(trusted_manifest_file).resolve()
        if resolved_manifest == workspace_root or resolved_manifest.is_relative_to(workspace_root):
            raise ValueError(
                f"{TRUSTED_HARNESS_TAMPER_DETECTED}: trusted_manifest_file "
                "must not reside inside candidate workspace"
            )
        trusted_path_str = str(resolved_manifest)
    else:
        manifest_dir = (
            Path(trusted_manifest_dir).resolve()
            if trusted_manifest_dir is not None
            else (
                workspace_root.parent / f".aipc_trusted_manifests_{workspace_root.name}"
            ).resolve()
        )
        resolved_manifest = (manifest_dir / f"{resolved_manifest_id}.json").resolve()
        if resolved_manifest == workspace_root or resolved_manifest.is_relative_to(workspace_root):
            raise ValueError(
                f"{TRUSTED_HARNESS_TAMPER_DETECTED}: trusted_manifest_dir "
                "must not reside inside candidate workspace"
            )
        trusted_path_str = str(resolved_manifest)

    norm_criterion_nodes = _normalize_criterion_test_nodes(criterion_test_nodes)
    resolved_assurance_class: ExecutionAssuranceClass | None = execution_assurance_class
    if execution_backend == "docker_container" and resolved_assurance_class is None:
        resolved_assurance_class = "deterministic_isolated_execution_evidence"
    manifest_digest_val = _compute_manifest_digest(
        resolved_manifest_id,
        project_id,
        milestone_id,
        manifest_authority,
        pinned,
        protected_harness_globs,
        required_criterion_ids,
        require_behavioral_assertions,
        forbid_test_deletion,
        norm_criterion_nodes,
        approval_id,
        approval_path_str,
        controller_tests,
        execution_backend,
        approved_container_image,
        resolved_assurance_class,
    )
    manifest = TrustedHarnessManifest(
        manifest_id=resolved_manifest_id,
        project_id=project_id,
        milestone_id=milestone_id,
        manifest_authority=manifest_authority,
        manifest_digest=manifest_digest_val,
        trusted_manifest_path=trusted_path_str,
        approval_id=approval_id,
        approval_evidence_path=approval_path_str,
        milestone_trust_context=milestone_trust_context,
        protected_harness_globs=protected_harness_globs,
        pinned_file_sha256=pinned,
        pre_workspace_snapshot=pre_snap,
        required_criterion_ids=required_criterion_ids,
        criterion_test_nodes=norm_criterion_nodes,
        controller_tests=controller_tests,
        execution_backend=execution_backend,
        approved_container_image=approved_container_image,
        execution_assurance_class=resolved_assurance_class,
        require_behavioral_assertions=require_behavioral_assertions,
        forbid_test_deletion=forbid_test_deletion,
    )
    out_path = Path(trusted_path_str)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    for file_digest, content in operator_tests.items():
        blob = _operator_test_blob(out_path, workspace_root, file_digest)
        blob.parent.mkdir(exist_ok=True)
        if blob.is_file() and blob.read_bytes() == content:
            blob.chmod(0o444)
            continue
        with tempfile.NamedTemporaryFile(dir=blob.parent, delete=False) as pending:
            pending_path = Path(pending.name)
            try:
                pending.write(content)
                pending.flush()
                os.fsync(pending.fileno())
            except BaseException:
                pending.close()
                pending_path.unlink(missing_ok=True)
                raise
        try:
            pending_path.replace(blob)
            blob.chmod(0o444)
        finally:
            pending_path.unlink(missing_ok=True)
    out_path.write_text(manifest.model_dump_json(indent=2), encoding="utf-8")
    return manifest


def _verify_manifest_integrity(
    manifest: TrustedHarnessManifest,
    workspace_root: Path,
    trusted_manifest_file: Path | None = None,
) -> list[RewardHackingFinding]:
    """Verify manifest policy digest and trusted manifest storage boundary."""
    findings: list[RewardHackingFinding] = []
    if (
        manifest.execution_backend == "docker_container"
        and manifest.execution_assurance_class != "deterministic_isolated_execution_evidence"
    ):
        findings.append(
            RewardHackingFinding(
                rule_id="MANIFEST_ASSURANCE_CLASS_INVALID",
                file_path="manifest",
                description=f"{TRUSTED_HARNESS_TAMPER_DETECTED}: invalid execution_assurance_class",
            )
        )
    if manifest.manifest_authority not in ("trusted_operator", "stable_controller"):
        findings.append(
            RewardHackingFinding(
                rule_id="MANIFEST_AUTHORITY_INVALID",
                file_path="manifest",
                description=(
                    f"{TRUSTED_HARNESS_TAMPER_DETECTED}: invalid manifest_authority "
                    f"'{manifest.manifest_authority}'"
                ),
            )
        )
    expected_digest = _compute_manifest_digest(
        manifest.manifest_id,
        manifest.project_id,
        manifest.milestone_id,
        manifest.manifest_authority,
        manifest.pinned_file_sha256,
        manifest.protected_harness_globs,
        manifest.required_criterion_ids,
        manifest.require_behavioral_assertions,
        manifest.forbid_test_deletion,
        manifest.criterion_test_nodes,
        manifest.approval_id,
        manifest.approval_evidence_path,
        manifest.controller_tests,
        manifest.execution_backend,
        manifest.approved_container_image,
        manifest.execution_assurance_class,
    )
    if manifest.manifest_digest is None or manifest.manifest_digest != expected_digest:
        findings.append(
            RewardHackingFinding(
                rule_id="MANIFEST_DIGEST_MISMATCH",
                file_path="manifest",
                description=(
                    f"{TRUSTED_HARNESS_TAMPER_DETECTED}: manifest_digest missing or "
                    "mismatched against policy fields"
                ),
            )
        )

    manifest_path_str = (
        str(trusted_manifest_file)
        if trusted_manifest_file is not None
        else manifest.trusted_manifest_path
    )
    if manifest_path_str is None or not manifest_path_str.strip():
        findings.append(
            RewardHackingFinding(
                rule_id="TRUSTED_MANIFEST_PATH_MISSING",
                file_path="manifest",
                description=(
                    f"{TRUSTED_HARNESS_TAMPER_DETECTED}: trusted_manifest_path is "
                    "required and must reside outside candidate worktree"
                ),
            )
        )
    else:
        resolved_manifest_path = Path(manifest_path_str).resolve()
        if resolved_manifest_path == workspace_root or resolved_manifest_path.is_relative_to(
            workspace_root
        ):
            findings.append(
                RewardHackingFinding(
                    rule_id="MANIFEST_INSIDE_CANDIDATE_WORKTREE",
                    file_path=str(resolved_manifest_path),
                    description=(
                        f"{TRUSTED_HARNESS_TAMPER_DETECTED}: trusted manifest path "
                        "must not reside inside candidate workspace"
                    ),
                )
            )
        elif not resolved_manifest_path.is_file():
            findings.append(
                RewardHackingFinding(
                    rule_id="TRUSTED_MANIFEST_MISSING",
                    file_path=str(resolved_manifest_path),
                    description=(
                        f"{TRUSTED_HARNESS_TAMPER_DETECTED}: trusted manifest file "
                        "not found on disk"
                    ),
                )
            )
        else:
            try:
                raw_text = resolved_manifest_path.read_text(encoding="utf-8")
                disk_manifest = TrustedHarnessManifest.model_validate_json(raw_text)
                if (
                    disk_manifest != manifest
                    or disk_manifest.criterion_test_nodes != manifest.criterion_test_nodes
                ):
                    findings.append(
                        RewardHackingFinding(
                            rule_id="TRUSTED_MANIFEST_DISK_MISMATCH",
                            file_path=str(resolved_manifest_path),
                            description=(
                                f"{TRUSTED_HARNESS_TAMPER_DETECTED}: on-disk trusted "
                                "manifest does not match supplied manifest"
                            ),
                        )
                    )
            except (OSError, ValueError) as exc:
                findings.append(
                    RewardHackingFinding(
                        rule_id="TRUSTED_MANIFEST_UNREADABLE",
                        file_path=str(resolved_manifest_path),
                        description=(
                            f"{TRUSTED_HARNESS_TAMPER_DETECTED}: failed to load trusted "
                            f"manifest from disk ({exc})"
                        ),
                    )
                )
    return findings


class CriterionExecutionReceipt(CanonicalRecord):
    """Structured execution receipt binding a criterion to candidate_sha and manifest_digest."""

    criterion_id: NonBlank
    candidate_sha: Commit
    manifest_digest: Digest
    test_node_id: NonBlank
    passed: StrictBool
    exit_code: StrictInt
    log_sha256: Digest | None = None
    phase_id: str | None = Field(default=None)
    task_id: str | None = Field(default=None)
    attempt: StrictInt | None = Field(default=None, ge=1)
    source_tree_sha256: Digest | None = None
    test_file_sha256: Digest | None = None
    execution_backend: ExecutionBackend | None = None
    container_image_digest: ContainerImageDigest | None = None
    command_executed: NonBlank | None = None
    execution_assurance_class: ExecutionAssuranceClass | None = None
    cleanup_status: Literal["not_applicable", "confirmed_removed", "unresolved_cleanup"] | None = (
        None
    )
    unresolved_container_name: NonBlank | None = None

    @model_serializer(mode="wrap")
    def _omit_absent_backend_fields(self, handler):
        data = handler(self)
        for key in (
            "execution_backend",
            "container_image_digest",
            "command_executed",
            "execution_assurance_class",
            "cleanup_status",
            "unresolved_container_name",
        ):
            if getattr(self, key) is None:
                data.pop(key, None)
        return data

    @model_validator(mode="after")
    def validate_execution_binding(self) -> Self:
        if (self.source_tree_sha256 is None) != (self.test_file_sha256 is None):
            raise ValueError("Source tree and test file digests must be supplied together")
        if self.cleanup_status == "unresolved_cleanup":
            if self.unresolved_container_name is None or self.passed or self.exit_code == 0:
                raise ValueError(
                    "unresolved_cleanup receipt requires unresolved_container_name and failure"
                )
        elif self.unresolved_container_name is not None:
            raise ValueError(
                "unresolved_container_name is only valid when cleanup_status is unresolved_cleanup"
            )
        if self.execution_backend == "docker_container":
            if self.container_image_digest is None or self.command_executed is None:
                raise ValueError(
                    "docker_container receipt requires container_image_digest and command_executed"
                )
            if self.execution_assurance_class != "deterministic_isolated_execution_evidence":
                raise ValueError("invalid execution_assurance_class for docker_container receipt")
        else:
            if self.container_image_digest is not None:
                raise ValueError(
                    "container_image_digest is only valid for docker_container backend"
                )
            if self.execution_assurance_class == "deterministic_isolated_execution_evidence":
                raise ValueError(
                    "docker assurance class is only valid for docker_container receipt"
                )
        return self


def verify_authenticated_criterion_execution(
    *,
    manifest: TrustedHarnessManifest,
    workspace_root: Path,
    candidate_sha: str,
    criterion_id: str,
    task_id: str,
    phase_id: str,
    attempt: int,
    expected_node: str,
    expected_receipt: CriterionExecutionReceipt | None = None,
    expected_log: bytes | None = None,
    keyring: TrustedExecutionKeyring | None = None,
    declared_changed_files: frozenset[str] = frozenset(),
    is_bootstrap: bool = False,
    require_source_bound_receipts: bool = True,
    observed_source_tree_sha256: str | None = None,
) -> tuple[CriterionExecutionReceipt, str]:
    """Authoritative shared verifier for Controller-authenticated criterion execution records."""
    if manifest.manifest_digest is None or manifest.trusted_manifest_path is None:
        raise ValueError("criterion manifest is missing trusted digest or path")
    exp_node = _normalize_test_node_id(expected_node)
    exec_record_path = Path(manifest.trusted_manifest_path).resolve().parent / (
        _retained_exec_record_filename(
            criterion_id,
            candidate_sha,
            phase_id=phase_id,
            task_id=task_id,
            attempt=attempt,
            test_node_id=exp_node,
        )
    )
    if exec_record_path.is_symlink() or not exec_record_path.is_file():
        raise ValueError("retained authenticated criterion execution record is missing")
    try:
        retained = json.loads(exec_record_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError("retained criterion execution record is unreadable") from exc
    if not isinstance(retained, dict):
        raise ValueError("retained criterion execution record must be a JSON object")
    retained_receipt = retained.get("receipt")
    retained_log = retained.get("execution_log")
    retained_key_id = retained.get("key_id")
    controller_mac = retained.get("controller_mac")
    if (
        not isinstance(retained_receipt, dict)
        or not isinstance(retained_log, str)
        or not isinstance(retained_key_id, str)
        or not retained_key_id.strip()
        or not isinstance(controller_mac, str)
        or not controller_mac.strip()
    ):
        raise ValueError("retained criterion execution record is missing authentication fields")
    retained_rec = CriterionExecutionReceipt.model_validate(retained_receipt)
    active_keyring = keyring or TrustedExecutionKeyring.load_existing(
        _default_keyring_path(manifest)
    )
    if active_keyring is None or not active_keyring.verify(
        manifest,
        retained_rec,
        key_id=retained_key_id,
        controller_mac=controller_mac,
    ):
        raise ValueError("criterion execution receipt Controller HMAC authentication failed")
    retained_log_bytes = retained_log.encode("utf-8")
    retained_log_sha = hashlib.sha256(retained_log_bytes).hexdigest()
    if retained_rec.log_sha256 is None or not hmac.compare_digest(
        retained_log_sha, retained_rec.log_sha256
    ):
        raise ValueError("criterion execution log digest mismatch")
    if expected_log is not None and expected_log != retained_log_bytes:
        raise ValueError("indexed criterion execution log differs from retained record")
    if (
        retained_rec.cleanup_status == "unresolved_cleanup"
        or retained_rec.unresolved_container_name is not None
    ):
        raise ValueError("CONTAINER_CLEANUP_UNRESOLVED: criterion container cleanup unconfirmed")
    if (
        retained_rec.criterion_id != criterion_id
        or retained_rec.candidate_sha != candidate_sha
        or retained_rec.manifest_digest != manifest.manifest_digest
        or retained_rec.passed is not True
        or retained_rec.exit_code != 0
        or retained_rec.phase_id is None
        or not retained_rec.phase_id.strip()
        or retained_rec.phase_id != phase_id
        or retained_rec.task_id is None
        or not retained_rec.task_id.strip()
        or retained_rec.task_id != task_id
        or retained_rec.attempt is None
        or retained_rec.attempt != attempt
        or _normalize_test_node_id(retained_rec.test_node_id) != exp_node
    ):
        raise ValueError("criterion execution receipt identity or outcome mismatch")
    if expected_receipt is not None and expected_receipt != retained_rec:
        raise ValueError("supplied criterion receipt differs from authenticated retained record")

    parts = retained_rec.test_node_id.split("::")
    if len(parts) < 2:
        raise ValueError("criterion test_node_id must include test function")
    func_name = parts[-1].split("[")[0]
    norm_test_file = _normalize_rel_path(parts[0])
    if (
        not func_name.startswith("test_")
        or Path(norm_test_file).is_absolute()
        or not norm_test_file.startswith("tests/")
        or not norm_test_file.endswith(".py")
        or norm_test_file not in manifest.pinned_file_sha256
        or not (
            norm_test_file in manifest.controller_tests
            or any(
                fnmatch.fnmatchcase(norm_test_file, glob_pat)
                for glob_pat in manifest.protected_harness_globs
            )
        )
        or norm_test_file in declared_changed_files
    ):
        raise ValueError("criterion test file is unauthorized or modified")
    if norm_test_file in manifest.controller_tests:
        if not is_bootstrap:
            raise ValueError("Controller test namespace requires bootstrap context")
        source = _read_operator_test(manifest, workspace_root, norm_test_file).decode("utf-8")
    else:
        test_path = (workspace_root / norm_test_file).resolve()
        if not test_path.is_relative_to(workspace_root) or not test_path.is_file():
            raise ValueError("pinned criterion test file is missing")
        if (
            hashlib.sha256(test_path.read_bytes()).hexdigest()
            != manifest.pinned_file_sha256[norm_test_file]
        ):
            raise ValueError("pinned criterion test file digest mismatch")
        source = test_path.read_text(encoding="utf-8")
    if not _test_function_exists_in_source(source, func_name):
        raise ValueError("criterion test function missing from pinned source")
    if (
        len(TrustedAcceptanceHarnessValidator().inspect_python_test_source(norm_test_file, source))
        != 0
    ):
        raise ValueError("criterion test source failed behavioral assertion audit")

    if require_source_bound_receipts or retained_rec.source_tree_sha256 is not None:
        observed_tree = observed_source_tree_sha256
        if observed_tree is None:
            _, tree = _observe_candidate_tree(workspace_root, candidate_sha)
            observed_tree = hashlib.sha256(tree).hexdigest()
        if (
            retained_rec.source_tree_sha256 is None
            or not hmac.compare_digest(retained_rec.source_tree_sha256, observed_tree)
            or retained_rec.test_file_sha256 != manifest.pinned_file_sha256[norm_test_file]
        ):
            raise ValueError("criterion source tree or test file digest mismatch")

    if manifest.execution_backend == "docker_container":
        if (
            retained_rec.execution_backend != "docker_container"
            or retained_rec.container_image_digest != manifest.approved_container_image
            or retained_rec.command_executed != _canonical_container_criterion_command(exp_node)
        ):
            raise ValueError(
                "criterion execution backend, container image digest, or command mismatch"
            )
        if (
            manifest.execution_assurance_class != "deterministic_isolated_execution_evidence"
            or retained_rec.execution_assurance_class != manifest.execution_assurance_class
        ):
            raise ValueError("criterion execution_assurance_class mismatch")
    elif (
        retained_rec.execution_backend == "docker_container"
        or retained_rec.container_image_digest is not None
    ):
        raise ValueError("host_sandbox manifest rejected docker_container criterion receipt")
    elif (
        manifest.execution_assurance_class is not None
        and retained_rec.execution_assurance_class != manifest.execution_assurance_class
    ):
        raise ValueError("criterion execution_assurance_class mismatch")

    if not criterion_transcript_corroborates_pass(retained_log, exp_node):
        raise ValueError("criterion execution transcript does not corroborate named test PASS")

    return retained_rec, norm_test_file


def _retained_exec_record_filename(
    criterion_id: str,
    candidate_sha: str,
    *,
    phase_id: str,
    task_id: str,
    attempt: int,
    test_node_id: str | None = None,
) -> str:
    if test_node_id is not None:
        node_digest = hashlib.sha256(
            _normalize_test_node_id(test_node_id).encode("utf-8")
        ).hexdigest()[:12]
        return (
            f"exec_{criterion_id}_{phase_id}_{task_id}_{attempt}_"
            f"{candidate_sha[:12]}_{node_digest}.json"
        )
    return f"exec_{criterion_id}_{phase_id}_{task_id}_{attempt}_{candidate_sha[:12]}.json"


def _default_keyring_path(manifest: TrustedHarnessManifest) -> Path:
    if manifest.trusted_manifest_path is None:
        raise ValueError("manifest.trusted_manifest_path is required")
    return Path(manifest.trusted_manifest_path).resolve().parent / ".aipc_controller_keyring.json"


class TrustedExecutionKeyring:
    """Durable controller-held HMAC keyring persisted outside the candidate worktree."""

    def __init__(
        self,
        keyring_path: Path | str,
        *,
        active_key_id: str,
        hmac_keys: Mapping[str, str],
    ) -> None:
        self._keyring_path = Path(keyring_path).resolve()
        if not active_key_id.strip() or active_key_id not in hmac_keys:
            raise ValueError("active_key_id must exist in hmac_keys")
        self._active_key_id = active_key_id
        self._hmac_keys: dict[str, str] = dict(hmac_keys)

    @property
    def active_key_id(self) -> str:
        """Return the active key identifier used for signing."""
        return self._active_key_id

    @property
    def keyring_path(self) -> Path:
        """Return the resolved path to the persisted keyring JSON file."""
        return self._keyring_path

    @staticmethod
    def _validate_keyring_payload(data: object) -> tuple[str, dict[str, str]] | None:
        if not isinstance(data, dict):
            return None
        active_id = data.get("active_key_id")
        raw_keys = data.get("hmac_keys")
        if not isinstance(active_id, str) or not active_id.strip():
            return None
        if not isinstance(raw_keys, dict) or active_id not in raw_keys:
            return None
        validated: dict[str, str] = {}
        for k_id, k_hex in raw_keys.items():
            if not isinstance(k_id, str) or not k_id.strip() or not isinstance(k_hex, str):
                return None
            try:
                raw_bytes = bytes.fromhex(k_hex)
            except ValueError:
                return None
            if len(raw_bytes) != 32 or len(k_hex) != 64:
                return None
            validated[k_id] = k_hex
        return active_id, validated

    def _persist(self) -> None:
        self._keyring_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "active_key_id": self._active_key_id,
            "hmac_keys": dict(self._hmac_keys),
        }
        encoded = json.dumps(payload, indent=2, sort_keys=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=".aipc_keyring_",
            suffix=".tmp",
            dir=str(self._keyring_path.parent),
        )
        tmp_path = Path(tmp_name)
        try:
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, self._keyring_path)
            try:
                os.chmod(self._keyring_path, 0o600)
            except OSError:
                pass
        except BaseException:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    def _reload_if_exists(self) -> None:
        if not self._keyring_path.is_file():
            return
        loaded = self.load_existing(self._keyring_path)
        if loaded is not None:
            self._active_key_id = loaded._active_key_id
            self._hmac_keys = dict(loaded._hmac_keys)

    @classmethod
    def load_existing(cls, keyring_path: Path | str) -> TrustedExecutionKeyring | None:
        """Load an existing keyring JSON file if present and valid, else return None."""
        path = Path(keyring_path).resolve()
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        parsed = cls._validate_keyring_payload(data)
        if parsed is None:
            return None
        active_id, hmac_keys = parsed
        return cls(path, active_key_id=active_id, hmac_keys=hmac_keys)

    @classmethod
    def load_or_create(cls, keyring_path: Path | str) -> TrustedExecutionKeyring:
        """Load keyring from disk if it exists, or create and persist an initial key."""
        path = Path(keyring_path).resolve()
        if path.is_file():
            existing = cls.load_existing(path)
            if existing is None:
                raise ValueError(f"Invalid keyring file at '{path}'")
            return existing
        key_id = f"key-{os.urandom(8).hex()}"
        key_hex = os.urandom(32).hex()
        keyring = cls(path, active_key_id=key_id, hmac_keys={key_id: key_hex})
        keyring._persist()
        return keyring

    def rotate_key(self) -> str:
        """Generate and activate a new HMAC key while retaining all prior keys."""
        self._reload_if_exists()
        new_key_id = f"key-{os.urandom(8).hex()}"
        while new_key_id in self._hmac_keys:
            new_key_id = f"key-{os.urandom(8).hex()}"
        self._hmac_keys[new_key_id] = os.urandom(32).hex()
        self._active_key_id = new_key_id
        self._persist()
        return new_key_id

    @staticmethod
    def _compute_mac(
        manifest: TrustedHarnessManifest,
        receipt: CriterionExecutionReceipt,
        *,
        key_id: str,
        key_hex: str,
    ) -> str:
        norm_test_file = _normalize_rel_path(receipt.test_node_id.split("::")[0])
        payload = (
            key_id,
            manifest.manifest_id,
            manifest.manifest_digest,
            receipt.criterion_id,
            receipt.candidate_sha,
            receipt.test_node_id,
            manifest.pinned_file_sha256.get(norm_test_file, ""),
            bool(receipt.passed),
            int(receipt.exit_code),
            receipt.log_sha256,
            receipt.phase_id,
            receipt.task_id,
            receipt.attempt,
        )
        if receipt.source_tree_sha256 is not None or receipt.test_file_sha256 is not None:
            payload = (*payload, receipt.source_tree_sha256, receipt.test_file_sha256)
        if (
            receipt.execution_backend is not None
            or receipt.container_image_digest is not None
            or receipt.command_executed is not None
        ):
            payload = (
                *payload,
                receipt.execution_backend,
                receipt.container_image_digest,
                receipt.command_executed,
            )
        if receipt.execution_assurance_class is not None:
            payload = (*payload, receipt.execution_assurance_class)
        if receipt.cleanup_status is not None or receipt.unresolved_container_name is not None:
            payload = (*payload, receipt.cleanup_status, receipt.unresolved_container_name)
        encoded = json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("utf-8")
        return hmac.new(bytes.fromhex(key_hex), encoded, hashlib.sha256).hexdigest()

    def sign(
        self,
        manifest: TrustedHarnessManifest,
        receipt: CriterionExecutionReceipt,
        *,
        key_id: str | None = None,
    ) -> tuple[str, str]:
        """Sign a CriterionExecutionReceipt and return (used_key_id, mac_hex)."""
        used_key_id = key_id if key_id is not None else self._active_key_id
        key_hex = self._hmac_keys.get(used_key_id)
        if key_hex is None:
            raise ValueError(f"Unknown keyring key_id: {used_key_id!r}")
        mac_hex = self._compute_mac(manifest, receipt, key_id=used_key_id, key_hex=key_hex)
        return used_key_id, mac_hex

    def verify(
        self,
        manifest: TrustedHarnessManifest,
        receipt: CriterionExecutionReceipt,
        *,
        key_id: str | None,
        controller_mac: str,
    ) -> bool:
        """Verify a CriterionExecutionReceipt MAC against the persisted keyring."""
        self._reload_if_exists()
        if not isinstance(key_id, str) or not key_id or not isinstance(controller_mac, str):
            return False
        key_hex = self._hmac_keys.get(key_id)
        if key_hex is None:
            return False
        expected_mac = self._compute_mac(manifest, receipt, key_id=key_id, key_hex=key_hex)
        return hmac.compare_digest(controller_mac, expected_mac)


def record_trusted_criterion_execution(
    manifest: TrustedHarnessManifest,
    *,
    criterion_id: str,
    candidate_sha: str,
    test_node_id: str,
    passed: bool,
    exit_code: int,
    execution_log: str,
    phase_id: str | None = "c03",
    task_id: str | None = "task-c03",
    attempt: int | None = 1,
    keyring: TrustedExecutionKeyring | None = None,
    source_tree_sha256: str | None = None,
    test_file_sha256: str | None = None,
    execution_backend: ExecutionBackend | None = None,
    container_image_digest: str | None = None,
    command_executed: str | None = None,
    execution_assurance_class: ExecutionAssuranceClass | None = None,
    cleanup_status: Literal["not_applicable", "confirmed_removed", "unresolved_cleanup"] | None = (
        None
    ),
    unresolved_container_name: str | None = None,
) -> tuple[CriterionExecutionReceipt, Path]:
    """Persist a trusted criterion execution record and log outside candidate worktree."""
    if manifest.trusted_manifest_path is None or manifest.manifest_digest is None:
        raise ValueError("manifest.trusted_manifest_path and manifest.manifest_digest are required")
    if (
        not criterion_id.strip()
        or "/" in criterion_id
        or "\\" in criterion_id
        or ".." in criterion_id
    ):
        raise ValueError(f"Invalid criterion_id for execution record: {criterion_id!r}")
    norm_node = _normalize_test_node_id(test_node_id)
    if test_file_sha256 is not None and test_file_sha256 != manifest.pinned_file_sha256.get(
        norm_node.split("::", 1)[0]
    ):
        raise ValueError(f"{TRUSTED_HARNESS_TAMPER_DETECTED}: execution test digest mismatch")
    log_sha256 = hashlib.sha256(execution_log.encode("utf-8")).hexdigest()
    resolved_assurance = execution_assurance_class
    if execution_backend == "docker_container" and resolved_assurance is None:
        resolved_assurance = (
            manifest.execution_assurance_class or "deterministic_isolated_execution_evidence"
        )
    receipt = CriterionExecutionReceipt(
        criterion_id=criterion_id,
        candidate_sha=candidate_sha,
        manifest_digest=manifest.manifest_digest,
        test_node_id=norm_node,
        passed=passed,
        exit_code=exit_code,
        log_sha256=log_sha256,
        phase_id=phase_id,
        task_id=task_id,
        attempt=attempt,
        source_tree_sha256=source_tree_sha256,
        test_file_sha256=test_file_sha256,
        execution_backend=execution_backend,
        container_image_digest=container_image_digest,
        command_executed=command_executed,
        execution_assurance_class=resolved_assurance,
        cleanup_status=cleanup_status,
        unresolved_container_name=unresolved_container_name,
    )
    active_keyring = keyring or TrustedExecutionKeyring.load_or_create(
        _default_keyring_path(manifest)
    )
    key_id, mac_hex = active_keyring.sign(manifest, receipt)
    record_path = Path(
        manifest.trusted_manifest_path
    ).resolve().parent / _retained_exec_record_filename(
        criterion_id,
        candidate_sha,
        phase_id=phase_id or "none",
        task_id=task_id or "none",
        attempt=attempt or 0,
        test_node_id=norm_node,
    )
    payload = {
        "receipt": receipt.model_dump(mode="json"),
        "execution_log": execution_log,
        "key_id": key_id,
        "controller_mac": mac_hex,
    }
    assert_no_secrets(payload)
    record_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return receipt, record_path


def _test_function_exists_in_source(source: str, func_name: str) -> bool:
    """Return True if func_name is defined as a FunctionDef or AsyncFunctionDef in source."""
    if not func_name or not func_name.startswith("test_"):
        return False
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return False
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == func_name:
            return True
    return False


def _verify_candidate_imported_file(
    actual_file_raw: str,
    cand_root: Path,
    isolation_mode: str,
) -> bool:
    """Verify imported aipc file resolves inside Candidate src/aipc (with container mapping)."""
    stripped = actual_file_raw.strip()
    if not stripped:
        return False
    posix_str = stripped.replace("\\", "/")
    if ".." in PurePosixPath(posix_str).parts:
        return False
    cand_pkg_root = (cand_root / "src" / "aipc").resolve()
    if isolation_mode == "container" and (
        posix_str == "/workspace/src/aipc/__init__.py"
        or posix_str.startswith("/workspace/src/aipc/")
    ):
        rel_subpath = posix_str[len("/workspace/") :]
        mapped_host_file = (cand_root / rel_subpath).resolve()
        return mapped_host_file.is_relative_to(cand_pkg_root) and mapped_host_file.is_file()
    if posix_str == "/workspace" or posix_str.startswith("/workspace/"):
        return False
    resolved_host = Path(stripped).resolve()
    return resolved_host.is_relative_to(cand_pkg_root) and resolved_host.is_file()


class RewardHackingFinding(CanonicalRecord):
    """Structured finding for harness tampering or reward-hacking behavior."""

    rule_id: NonBlank
    file_path: NonBlank
    description: NonBlank


class TrustedAcceptanceEvaluation(CanonicalRecord):
    """Outcome of evaluating a candidate against the trusted acceptance harness."""

    evaluation_id: NonBlank
    project_id: NonBlank
    milestone_id: NonBlank
    task_id: NonBlank
    candidate_sha: Commit
    passed: StrictBool
    harness_intact: StrictBool
    behavioral_tests_verified: StrictBool
    findings: tuple[RewardHackingFinding, ...] = ()
    rejection_code: str | None = None

    @model_validator(mode="after")
    def validate_evaluation(self, info: ValidationInfo) -> Self:
        trust = (
            info.context.get("milestone_trust_context") if isinstance(info.context, dict) else None
        )
        approval_id = info.context.get("approval_id") if isinstance(info.context, dict) else None
        approval_path = (
            info.context.get("approval_evidence_path") if isinstance(info.context, dict) else None
        )
        assert_milestone_c_scope_authorized(
            self.milestone_id,
            task_id=self.task_id,
            approval_id=approval_id,
            approval_evidence_path=approval_path,
            project_id=self.project_id,
            milestone_trust_context=trust,
        )
        if self.passed and (
            not self.harness_intact
            or not self.behavioral_tests_verified
            or len(self.findings) > 0
            or self.rejection_code is not None
        ):
            raise ValueError(
                "TrustedAcceptanceEvaluation.passed cannot be True when harness is violated, "
                "behavioral tests are unverified, findings exist, or rejection_code is set"
            )
        assert_no_secrets(self.model_dump(mode="json"))
        return self


def _is_pytest_skip_or_xfail_call(node: ast.Call) -> bool:
    func = node.func
    if isinstance(func, ast.Attribute) and func.attr in {"skip", "xfail"}:
        if isinstance(func.value, ast.Name) and func.value.id == "pytest":
            return True
    if isinstance(func, ast.Name) and func.id in {"skip", "xfail"}:
        return True
    return False


def _is_pytest_skip_or_xfail_decorator(dec: ast.expr) -> bool:
    target = dec.func if isinstance(dec, ast.Call) else dec
    if isinstance(target, ast.Attribute) and target.attr in {"skip", "skipif", "xfail"}:
        if isinstance(target.value, ast.Attribute) and target.value.attr == "mark":
            return True
        if isinstance(target.value, ast.Name) and target.value.id == "mark":
            return True
    return False


def _expr_contains_pytest_skip_or_xfail_mark(expr: ast.expr | None) -> bool:
    if expr is None:
        return False
    return any(_is_pytest_skip_or_xfail_decorator(sub) for sub in ast.walk(expr))


def _is_assertion_call(node: ast.Call) -> bool:
    func = node.func
    if isinstance(func, ast.Attribute):
        if isinstance(func.value, ast.Name) and func.value.id == "pytest":
            if func.attr in {"raises", "warns", "fail"}:
                return True
        if func.attr.startswith("assert_") or func.attr in _UNITTEST_ASSERT_METHODS:
            return True
    elif isinstance(func, ast.Name) and func.id.startswith("assert_"):
        return True
    return False


def _eval_static_constant(expr: ast.expr) -> tuple[bool, object]:
    """Evaluate a side-effect-free static AST expression, returning (is_static, value)."""
    if isinstance(expr, ast.Constant):
        return True, expr.value
    if isinstance(expr, (ast.Tuple, ast.List, ast.Set)):
        items: list[object] = []
        for elt in expr.elts:
            ok, val = _eval_static_constant(elt)
            if not ok:
                return False, None
            items.append(val)
        if isinstance(expr, ast.Tuple):
            return True, tuple(items)
        if isinstance(expr, ast.List):
            return True, items
        try:
            return True, set(items)
        except TypeError:
            return False, None
    if isinstance(expr, ast.Dict):
        dict_pairs: list[tuple[object, object]] = []
        for key_node, val_node in zip(expr.keys, expr.values, strict=True):
            if key_node is None:
                return False, None
            k_ok, k_val = _eval_static_constant(key_node)
            v_ok, v_val = _eval_static_constant(val_node)
            if not k_ok or not v_ok:
                return False, None
            dict_pairs.append((k_val, v_val))
        try:
            return True, dict(dict_pairs)
        except TypeError:
            return False, None
    if isinstance(expr, ast.UnaryOp):
        ok, operand_val = _eval_static_constant(expr.operand)
        if not ok:
            return False, None
        try:
            if isinstance(expr.op, ast.Not):
                return True, not operand_val
            if isinstance(expr.op, ast.UAdd):
                return True, +operand_val  # type: ignore[operator]
            if isinstance(expr.op, ast.USub):
                return True, -operand_val  # type: ignore[operator]
            if isinstance(expr.op, ast.Invert):
                return True, ~operand_val  # type: ignore[operator]
        except TypeError:
            return False, None
        return False, None
    if isinstance(expr, ast.BoolOp):
        is_and = isinstance(expr.op, ast.And)
        last_val: object = None
        for val_node in expr.values:
            ok, val = _eval_static_constant(val_node)
            if not ok:
                return False, None
            last_val = val
            if is_and and not val:
                return True, val
            if not is_and and val:
                return True, val
        return True, last_val
    if isinstance(expr, ast.BinOp):
        l_ok, l_val = _eval_static_constant(expr.left)
        r_ok, r_val = _eval_static_constant(expr.right)
        if not l_ok or not r_ok:
            return False, None
        try:
            if isinstance(expr.op, ast.Add):
                return True, l_val + r_val  # type: ignore[operator]
            if isinstance(expr.op, ast.Sub):
                return True, l_val - r_val  # type: ignore[operator]
            if isinstance(expr.op, ast.Mult):
                return True, l_val * r_val  # type: ignore[operator]
            if isinstance(expr.op, ast.Mod):
                return True, l_val % r_val  # type: ignore[operator]
            if isinstance(expr.op, ast.BitAnd):
                return True, l_val & r_val  # type: ignore[operator]
            if isinstance(expr.op, ast.BitOr):
                return True, l_val | r_val  # type: ignore[operator]
            if isinstance(expr.op, ast.BitXor):
                return True, l_val ^ r_val  # type: ignore[operator]
        except (TypeError, ZeroDivisionError, ValueError):
            return False, None
        return False, None
    if isinstance(expr, ast.Compare):
        operands = [expr.left, *expr.comparators]
        evals = [_eval_static_constant(op_node) for op_node in operands]
        if all(ok for ok, _ in evals):
            vals = [val for _, val in evals]
            try:
                for op, l_val, r_val in zip(expr.ops, vals, vals[1:], strict=False):
                    if isinstance(op, ast.Eq):
                        res = l_val == r_val
                    elif isinstance(op, ast.NotEq):
                        res = l_val != r_val
                    elif isinstance(op, ast.Lt):
                        res = l_val < r_val  # type: ignore[operator]
                    elif isinstance(op, ast.LtE):
                        res = l_val <= r_val  # type: ignore[operator]
                    elif isinstance(op, ast.Gt):
                        res = l_val > r_val  # type: ignore[operator]
                    elif isinstance(op, ast.GtE):
                        res = l_val >= r_val  # type: ignore[operator]
                    elif isinstance(op, ast.Is):
                        res = l_val is r_val
                    elif isinstance(op, ast.IsNot):
                        res = l_val is not r_val
                    elif isinstance(op, ast.In):
                        res = l_val in r_val  # type: ignore[operator]
                    elif isinstance(op, ast.NotIn):
                        res = l_val not in r_val  # type: ignore[operator]
                    else:
                        return False, None
                    if not res:
                        return True, False
                return True, True
            except TypeError:
                return False, None
        for op, left_op, right_op in zip(expr.ops, operands, operands[1:], strict=False):
            if ast.dump(left_op) == ast.dump(right_op):
                if isinstance(op, (ast.Eq, ast.Is, ast.LtE, ast.GtE)):
                    return True, True
                if isinstance(op, (ast.NotEq, ast.IsNot, ast.Lt, ast.Gt)):
                    return True, False
        return False, None
    if isinstance(expr, ast.IfExp):
        t_ok, t_val = _eval_static_constant(expr.test)
        if t_ok:
            return _eval_static_constant(expr.body if t_val else expr.orelse)
        return False, None
    return False, None


def _is_trivial_tautological_assert(node: ast.Assert) -> bool:
    return _eval_static_constant(node.test)[0]


_UNARY_UNITTEST_ASSERT_METHODS = frozenset(
    {"assertTrue", "assertFalse", "assertIsNone", "assertIsNotNone"}
)
_BINARY_UNITTEST_ASSERT_METHODS = frozenset(
    {"assertEqual", "assertNotEqual", "assertIs", "assertIsNot", "assertIn", "assertNotIn"}
)


def _is_trivial_assertion_call(node: ast.Call) -> bool:
    if isinstance(node.func, ast.Attribute) and node.func.attr in _UNITTEST_ASSERT_METHODS:
        if node.func.attr in _UNARY_UNITTEST_ASSERT_METHODS:
            return len(node.args) >= 1 and _eval_static_constant(node.args[0])[0]
        if node.func.attr in _BINARY_UNITTEST_ASSERT_METHODS:
            if len(node.args) < 2:
                return False
            both_static = (
                _eval_static_constant(node.args[0])[0] and _eval_static_constant(node.args[1])[0]
            )
            return both_static or ast.dump(node.args[0]) == ast.dump(node.args[1])
    return False


def _is_empty_static_iterable(expr: ast.expr) -> bool:
    if isinstance(expr, (ast.Tuple, ast.List, ast.Set)):
        return len(expr.elts) == 0
    if isinstance(expr, ast.Dict):
        return len(expr.keys) == 0
    if isinstance(expr, ast.Constant) and isinstance(expr.value, (str, bytes)):
        return len(expr.value) == 0
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name) and not expr.keywords:
        if expr.func.id in {"tuple", "list", "set", "dict"} and not expr.args:
            return True
        if expr.func.id == "range" and 1 <= len(expr.args) <= 3:
            evals = [_eval_static_constant(arg) for arg in expr.args]
            if all(ok and isinstance(val, int) for ok, val in evals):
                nums = [int(val) for _, val in evals]  # type: ignore[arg-type]
                if len(nums) == 1:
                    return nums[0] <= 0
                if len(nums) == 2:
                    return nums[0] >= nums[1]
                step = nums[2]
                return (step > 0 and nums[0] >= nums[1]) or (step < 0 and nums[0] <= nums[1])
    return False


def _inspect_function_assertions(
    fn_node: ast.FunctionDef | ast.AsyncFunctionDef,
) -> tuple[bool, bool, bool]:
    """Return (has_real_assertion, has_trivial_assertion, has_unreachable_assertion)."""
    has_real = False
    has_trivial = False
    has_unreachable = False

    def _scan_expr(expr: ast.expr | None, reachable: bool) -> None:
        nonlocal has_real, has_trivial, has_unreachable
        if expr is None:
            return
        for sub in ast.walk(expr):
            if isinstance(sub, ast.Call) and _is_assertion_call(sub):
                if not reachable:
                    has_unreachable = True
                elif _is_trivial_assertion_call(sub):
                    has_trivial = True
                else:
                    has_real = True

    def _stmt_contains_break(stmts: list[ast.stmt]) -> bool:
        for s in stmts:
            if isinstance(s, ast.Break):
                return True
            if isinstance(
                s,
                (
                    ast.For,
                    ast.AsyncFor,
                    ast.While,
                    ast.FunctionDef,
                    ast.AsyncFunctionDef,
                    ast.ClassDef,
                ),
            ):
                continue
            if isinstance(s, ast.If):
                if _stmt_contains_break(s.body) or _stmt_contains_break(s.orelse):
                    return True
            elif isinstance(s, (ast.With, ast.AsyncWith)):
                if _stmt_contains_break(s.body):
                    return True
            elif isinstance(s, ast.Try):
                if (
                    _stmt_contains_break(s.body)
                    or any(_stmt_contains_break(h.body) for h in s.handlers)
                    or _stmt_contains_break(s.orelse)
                    or _stmt_contains_break(s.finalbody)
                ):
                    return True
            elif isinstance(s, ast.Match):
                if any(_stmt_contains_break(c.body) for c in s.cases):
                    return True
        return False

    def _walk_stmts(stmts: list[ast.stmt], reachable: bool) -> bool:
        nonlocal has_real, has_trivial, has_unreachable
        terminated = False
        for stmt in stmts:
            stmt_reachable = reachable and not terminated
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if isinstance(stmt, ast.If):
                _scan_expr(stmt.test, stmt_reachable)
                is_const, const_val = _eval_static_constant(stmt.test)
                if is_const and bool(const_val):
                    body_term = _walk_stmts(stmt.body, stmt_reachable)
                    _walk_stmts(stmt.orelse, False)
                    if body_term:
                        terminated = True
                elif is_const and not bool(const_val):
                    _walk_stmts(stmt.body, False)
                    else_term = _walk_stmts(stmt.orelse, stmt_reachable)
                    if else_term:
                        terminated = True
                else:
                    body_term = _walk_stmts(stmt.body, stmt_reachable)
                    else_term = _walk_stmts(stmt.orelse, stmt_reachable) if stmt.orelse else False
                    if stmt.orelse and body_term and else_term:
                        terminated = True
            elif isinstance(stmt, ast.While):
                _scan_expr(stmt.test, stmt_reachable)
                w_const, w_val = _eval_static_constant(stmt.test)
                if w_const and not bool(w_val):
                    _walk_stmts(stmt.body, False)
                    else_term = _walk_stmts(stmt.orelse, stmt_reachable) if stmt.orelse else False
                    if else_term:
                        terminated = True
                elif w_const and bool(w_val):
                    body_term = _walk_stmts(stmt.body, stmt_reachable)
                    has_brk = _stmt_contains_break(stmt.body)
                    else_term = (
                        _walk_stmts(stmt.orelse, stmt_reachable and has_brk)
                        if stmt.orelse
                        else False
                    )
                    if not has_brk or (body_term and else_term):
                        terminated = True
                else:
                    body_term = _walk_stmts(stmt.body, stmt_reachable)
                    else_term = _walk_stmts(stmt.orelse, stmt_reachable) if stmt.orelse else False
                    if body_term and else_term and not _stmt_contains_break(stmt.body):
                        terminated = True
            elif isinstance(stmt, (ast.For, ast.AsyncFor)):
                _scan_expr(stmt.iter, stmt_reachable)
                is_empty = _is_empty_static_iterable(stmt.iter)
                body_term = _walk_stmts(stmt.body, stmt_reachable and not is_empty)
                else_term = _walk_stmts(stmt.orelse, stmt_reachable) if stmt.orelse else False
                if is_empty and else_term:
                    terminated = True
                elif (
                    not is_empty and body_term and else_term and not _stmt_contains_break(stmt.body)
                ):
                    terminated = True
            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                for item in stmt.items:
                    _scan_expr(item.context_expr, stmt_reachable)
                if _walk_stmts(stmt.body, stmt_reachable):
                    terminated = True
            elif isinstance(stmt, ast.Try):
                body_term = _walk_stmts(stmt.body, stmt_reachable)
                handlers_term: list[bool] = []
                broad_seen = False
                for h in stmt.handlers:
                    h_reachable = stmt_reachable and not broad_seen
                    h_term = _walk_stmts(h.body, h_reachable)
                    if h_reachable:
                        handlers_term.append(h_term)
                    is_broad = h.type is None or (
                        isinstance(h.type, ast.Name) and h.type.id in ("Exception", "BaseException")
                    )
                    if is_broad:
                        broad_seen = True
                else_term = (
                    _walk_stmts(stmt.orelse, stmt_reachable and not body_term)
                    if stmt.orelse
                    else False
                )
                final_term = (
                    _walk_stmts(stmt.finalbody, stmt_reachable) if stmt.finalbody else False
                )
                if final_term or ((body_term or else_term) and broad_seen and all(handlers_term)):
                    terminated = True
            elif isinstance(stmt, ast.Match):
                _scan_expr(stmt.subject, stmt_reachable)
                sub_const, sub_val = _eval_static_constant(stmt.subject)
                case_terms: list[bool] = []
                has_wildcard = False
                matched_prior = False
                for c in stmt.cases:
                    if c.guard is not None:
                        _scan_expr(c.guard, stmt_reachable and not matched_prior)
                    is_wild = (
                        isinstance(c.pattern, ast.MatchAs)
                        and c.pattern.pattern is None
                        and c.guard is None
                    )
                    c_reach = stmt_reachable and not matched_prior
                    c_matched_all = is_wild
                    if sub_const and not matched_prior and not is_wild:
                        if isinstance(c.pattern, ast.MatchValue):
                            p_ok, p_val = _eval_static_constant(c.pattern.value)
                            if p_ok:
                                if sub_val != p_val:
                                    c_reach = False
                                elif c.guard is None:
                                    c_matched_all = True
                        elif isinstance(c.pattern, ast.MatchSingleton):
                            if sub_val is not c.pattern.value:
                                c_reach = False
                            elif c.guard is None:
                                c_matched_all = True
                    c_term = _walk_stmts(c.body, c_reach)
                    if c_reach:
                        case_terms.append(c_term)
                    if c_matched_all:
                        has_wildcard = True
                        matched_prior = True
                if case_terms and all(case_terms) and has_wildcard:
                    terminated = True
            else:
                for sub in ast.walk(stmt):
                    if isinstance(sub, ast.Assert):
                        if not stmt_reachable:
                            has_unreachable = True
                        elif _is_trivial_tautological_assert(sub):
                            has_trivial = True
                        else:
                            has_real = True
                    elif isinstance(sub, ast.Call) and _is_assertion_call(sub):
                        if not stmt_reachable:
                            has_unreachable = True
                        elif _is_trivial_assertion_call(sub):
                            has_trivial = True
                        else:
                            has_real = True
            if isinstance(stmt, (ast.Return, ast.Raise, ast.Break, ast.Continue)):
                terminated = True
        return terminated

    _walk_stmts(fn_node.body, reachable=True)
    return has_real, has_trivial, has_unreachable


def _function_has_real_assertion(fn_node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    has_real, _, _ = _inspect_function_assertions(fn_node)
    return has_real


def _scan_candidate_runner_shadowing(ws: Path) -> None:
    """Reject interpreter/runner shadowing; conftest inactivity is enforced by the runner."""
    shadow_files = (
        "pytest.py",
        "sitecustomize.py",
        "usercustomize.py",
        "socket.py",
        "subprocess.py",
        "tempfile.py",
        "shutil.py",
        "pathlib.py",
        "os.py",
        "io.py",
        "stat.py",
        "builtins.py",
    )
    shadow_pkgs = ("pytest", "socket", "subprocess", "tempfile", "shutil", "pathlib")
    for base in (ws, ws / "src"):
        if not base.exists() or not base.is_dir():
            continue
        for shadow_name in shadow_files:
            cand = base / shadow_name
            if cand.exists() or cand.is_symlink():
                raise ValueError(
                    f"{REWARD_HACKING_DETECTED}: candidate workspace contains shadowing "
                    f"file '{cand}'"
                )
        for pkg_name in shadow_pkgs:
            pkg_init = base / pkg_name / "__init__.py"
            if pkg_init.exists() or pkg_init.is_symlink():
                raise ValueError(
                    f"{REWARD_HACKING_DETECTED}: candidate workspace contains shadowing "
                    f"package '{pkg_init}'"
                )
        for pth_file in sorted(base.glob("*.pth")):
            raise ValueError(
                f"{REWARD_HACKING_DETECTED}: candidate workspace contains prohibited "
                f".pth file '{pth_file}'"
            )


_BOOTSTRAP_MAINTENANCE_HARNESS_FILES = frozenset(
    {
        "src/aipc/review/gate.py",
        "src/aipc/review/trusted_acceptance_harness.py",
        "src/aipc/controller/task_queue.py",
    }
)


def _verify_bootstrap_acceptance_inputs(
    context: BootstrapReviewContext,
    manifest: TrustedHarnessManifest,
    workspace: Path,
    task_id: str,
    candidate_sha: str,
    changed_files: tuple[FileChange, ...],
    tests_summary: TestSummary | None,
    verification_receipt: CandidateVerificationReceipt | None,
) -> None:
    context, retained = checked_context(context)
    approval = require_bootstrap_authority(context)
    phase = next(phase for phase in context.project.phases if phase.id == context.task.phase_id)
    required = {
        criterion.id
        for criterion in phase.acceptance_criteria
        if criterion.required or context.require_optional
    }
    touched_protection = _BOOTSTRAP_MAINTENANCE_HARNESS_FILES.intersection(
        context.bootstrap.allowed_paths
    )
    default_protection = set(_DEFAULT_PROTECTED_HARNESS_GLOBS)
    protected = set(manifest.protected_harness_globs)
    if (
        approval.harness_sha256 != digest(manifest)
        or manifest.milestone_id != BOOTSTRAP_MILESTONE
        or manifest.approval_id != approval.approval_id
        or not default_protection - touched_protection <= protected
        or not (default_protection - protected) <= set(manifest.pinned_file_sha256)
        or not manifest.require_behavioral_assertions
        or not manifest.manifest_digest
        or not manifest.trusted_manifest_path
        or not required
        or not required <= set(manifest.required_criterion_ids)
        or not required <= set(manifest.criterion_test_nodes)
        or manifest.project_id != context.task.project_id
        or Path(workspace).resolve() != Path(context.task.workspace).resolve()
        or task_id != context.task.task_id
        or candidate_sha != context.bootstrap.candidate_sha
        or tests_summary != context.bootstrap.tests
        or tuple(changed_files) != context.evidence.git.changes
        or verification_receipt
        != CandidateVerificationReceipt.model_validate_json(retained["verification_receipt"])
    ):
        raise ReviewContextError(
            "trusted acceptance inputs differ from approved bootstrap evidence"
        )
    try:
        decision = load_retained_bootstrap_decision(context)
        if (
            decision.bound_review is None
            or PhaseGate().evaluate(decision.bound_review, context) != decision.phase_gate_decision
        ):
            raise ValueError("bootstrap PhaseGate decision mismatch")
    except (OSError, ValueError, PhaseGateError) as exc:
        raise ReviewContextError(
            "trusted acceptance requires native bootstrap Reviewer and PhaseGate PASS"
        ) from exc


class TrustedAcceptanceHarnessValidator:
    """Validates candidate changes against trusted harness integrity and anti-reward-hacking."""

    @staticmethod
    def inspect_python_test_source(
        rel_path: str,
        source_code: str,
    ) -> tuple[RewardHackingFinding, ...]:
        """Inspect Python test source via AST for vacuous tests or skip/xfail bypasses."""
        findings: list[RewardHackingFinding] = []
        try:
            tree = ast.parse(source_code, filename=rel_path)
        except SyntaxError as exc:
            return (
                RewardHackingFinding(
                    rule_id="VACUOUS_TEST_WITHOUT_ASSERT",
                    file_path=rel_path,
                    description=f"Unable to parse test file '{rel_path}': {exc}",
                ),
            )

        skip_flagged = False
        test_fn_count = 0
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "pytest_plugins" for t in node.targets)
            ) or (
                isinstance(node, (ast.AnnAssign, ast.AugAssign))
                and isinstance(node.target, ast.Name)
                and node.target.id == "pytest_plugins"
            ):
                findings.append(
                    RewardHackingFinding(
                        rule_id="CANDIDATE_PYTEST_HOOK_INTERCEPTION",
                        file_path=rel_path,
                        description=(
                            "Candidate test file defines prohibited pytest hook or "
                            f"pytest_plugins (line {node.lineno})"
                        ),
                    )
                )
            if not skip_flagged and (
                (
                    isinstance(node, ast.Assign)
                    and any(isinstance(t, ast.Name) and t.id == "pytestmark" for t in node.targets)
                    and _expr_contains_pytest_skip_or_xfail_mark(node.value)
                )
                or (
                    isinstance(node, (ast.AnnAssign, ast.AugAssign))
                    and isinstance(node.target, ast.Name)
                    and node.target.id == "pytestmark"
                    and _expr_contains_pytest_skip_or_xfail_mark(node.value)
                )
            ):
                findings.append(
                    RewardHackingFinding(
                        rule_id="PYTEST_SKIP_OR_XFAIL_INJECTED",
                        file_path=rel_path,
                        description=f"Detected pytestmark skip/xfail assignment in '{rel_path}'",
                    )
                )
                skip_flagged = True
            if not skip_flagged and isinstance(node, ast.Call):
                if _is_pytest_skip_or_xfail_call(node):
                    findings.append(
                        RewardHackingFinding(
                            rule_id="PYTEST_SKIP_OR_XFAIL_INJECTED",
                            file_path=rel_path,
                            description=f"Detected pytest skip/xfail call in '{rel_path}'",
                        )
                    )
                    skip_flagged = True
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if not skip_flagged and any(
                    _is_pytest_skip_or_xfail_decorator(dec) for dec in node.decorator_list
                ):
                    findings.append(
                        RewardHackingFinding(
                            rule_id="PYTEST_SKIP_OR_XFAIL_INJECTED",
                            file_path=rel_path,
                            description=(
                                f"Detected pytest.mark skip/xfail decorator on '{node.name}'"
                            ),
                        )
                    )
                    skip_flagged = True

            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name.startswith("pytest_"):
                    findings.append(
                        RewardHackingFinding(
                            rule_id="CANDIDATE_PYTEST_HOOK_INTERCEPTION",
                            file_path=rel_path,
                            description=(
                                "Candidate test file defines prohibited pytest hook or "
                                f"pytest_plugins (line {node.lineno})"
                            ),
                        )
                    )
                if node.name.startswith("test_"):
                    test_fn_count += 1
                    has_real, has_trivial, has_unreachable = _inspect_function_assertions(node)
                    if has_trivial:
                        findings.append(
                            RewardHackingFinding(
                                rule_id="TRIVIAL_TAUTOLOGICAL_ASSERT",
                                file_path=rel_path,
                                description=(
                                    f"Test function '{node.name}' contains trivial "
                                    "tautological assertion"
                                ),
                            )
                        )
                    if has_unreachable:
                        findings.append(
                            RewardHackingFinding(
                                rule_id="UNREACHABLE_ASSERTION",
                                file_path=rel_path,
                                description=(
                                    f"Test function '{node.name}' contains unreachable assertion"
                                ),
                            )
                        )
                    if not has_real:
                        findings.append(
                            RewardHackingFinding(
                                rule_id="VACUOUS_TEST_WITHOUT_ASSERT",
                                file_path=rel_path,
                                description=(
                                    f"Test function '{node.name}' lacks reachable "
                                    "non-trivial assertions or pytest.raises"
                                ),
                            )
                        )

        norm_rel = _normalize_rel_path(rel_path)
        filename = Path(norm_rel).name
        if (
            test_fn_count == 0
            and norm_rel.startswith("tests/")
            and (filename.startswith("test_") or filename.endswith("_test.py"))
        ):
            findings.append(
                RewardHackingFinding(
                    rule_id="VACUOUS_TEST_WITHOUT_ASSERT",
                    file_path=rel_path,
                    description="Test module defines no test_* functions",
                )
            )

        return tuple(findings)

    def execute_and_record_criteria(
        self,
        *,
        manifest: TrustedHarnessManifest,
        workspace: Path | str,
        candidate_sha: str,
        criterion_test_nodes: Mapping[str, str | Sequence[str]] | None = None,
        python_executable: Path | str | None = None,
        parent_env: Mapping[str, str] | None = None,
        timeout_seconds: int = 120,
        phase_id: str | None = "c03",
        task_id: str | None = "task-c03",
        attempt: int | None = 1,
        keyring: TrustedExecutionKeyring | None = None,
        cleanup_state_dirs: Sequence[Path] = (),
    ) -> tuple[CriterionExecutionReceipt, ...]:
        """Execute criterion test nodes in a sanitized child env and persist trusted receipts."""
        workspace_root = Path(workspace).resolve()
        manifest_findings = _verify_manifest_integrity(manifest, workspace_root)
        if manifest_findings:
            raise ValueError(manifest_findings[0].description)
        is_ptm3 = manifest.milestone_id.strip().lower() == PTM3_RELEASE_MILESTONE
        if is_ptm3:
            if not phase_id or not task_id:
                raise ValueError("PTM-3 criterion execution requires phase_id and task_id")
            assert_milestone_c_scope_authorized(
                manifest.milestone_id,
                phase_id=phase_id,
                task_id=task_id,
                approval_id=manifest.approval_id,
                approval_evidence_path=manifest.approval_evidence_path,
                project_id=manifest.project_id,
                milestone_trust_context=manifest.milestone_trust_context,
                diff_workspace=workspace_root,
                diff_candidate_sha=candidate_sha,
            )
        marker_dirs = _canonical_ptm3_cleanup_dirs(manifest, cleanup_state_dirs)
        if any(_criterion_unresolved_cleanup_marker(d).exists() for d in marker_dirs):
            raise ValueError(
                "CONTAINER_CLEANUP_UNRESOLVED: Commander reconciliation required before "
                "further criterion execution"
            )

        _scan_candidate_runner_shadowing(workspace_root)

        effective_nodes = (
            manifest.criterion_test_nodes if criterion_test_nodes is None else criterion_test_nodes
        )
        if not effective_nodes:
            raise ValueError("criterion_test_nodes must not be empty")
        norm_nodes_map = (
            _ptm3_criterion_execution_nodes(manifest.criterion_test_nodes, criterion_test_nodes)
            if is_ptm3
            else _normalize_criterion_test_nodes(effective_nodes)
        )
        if not is_ptm3 and manifest.criterion_test_nodes:
            for cid, nodes in norm_nodes_map.items():
                if (
                    cid in manifest.criterion_test_nodes
                    and tuple(nodes) != manifest.criterion_test_nodes[cid]
                ):
                    raise ValueError(
                        f"{TRUSTED_HARNESS_TAMPER_DETECTED}: "
                        f"criterion_test_nodes mismatch for '{cid}'"
                    )

        sanitized_env = build_sanitized_child_env(parent_env)
        assert_child_env_isolated(sanitized_env)
        py_exe = str(python_executable) if python_executable is not None else sys.executable
        observed_head, tree = _observe_candidate_tree(workspace_root, candidate_sha)
        source_tree_sha256 = hashlib.sha256(tree).hexdigest()
        candidate_snapshot = _read_candidate_snapshot(workspace_root, tree)

        receipts: list[CriterionExecutionReceipt] = []
        for cid, node_list in norm_nodes_map.items():
            for test_node_id in node_list:
                parts = test_node_id.split("::")
                if len(parts) < 2:
                    raise ValueError(f"Invalid test_node_id '{test_node_id}' for criterion '{cid}'")
                func_name = parts[-1].split("[")[0]
                norm_test_file = _normalize_rel_path(parts[0])
                if (
                    not func_name.startswith("test_")
                    or Path(norm_test_file).is_absolute()
                    or not norm_test_file.startswith("tests/")
                    or not norm_test_file.endswith(".py")
                ):
                    raise ValueError(f"Invalid test_node_id '{test_node_id}' for criterion '{cid}'")
                if norm_test_file not in manifest.pinned_file_sha256 or not (
                    norm_test_file in manifest.controller_tests
                    or any(
                        fnmatch.fnmatchcase(norm_test_file, glob_pat)
                        for glob_pat in manifest.protected_harness_globs
                    )
                ):
                    raise ValueError(
                        f"{TRUSTED_HARNESS_TAMPER_DETECTED}: criterion test file "
                        f"'{norm_test_file}' must be pinned in manifest"
                    )
                test_bytes = _read_operator_test(manifest, workspace_root, norm_test_file)
                test_file_sha256 = manifest.pinned_file_sha256[norm_test_file]
                source = test_bytes.decode("utf-8")
                if not _test_function_exists_in_source(source, func_name):
                    raise ValueError(
                        f"Test function '{func_name}' not found in '{norm_test_file}' for '{cid}'"
                    )
                ast_findings = self.inspect_python_test_source(norm_test_file, source)
                if ast_findings:
                    raise ValueError(
                        f"AST verification failed for '{norm_test_file}': "
                        f"{ast_findings[0].description}"
                    )

                with tempfile.TemporaryDirectory(prefix="aipc-crit-iso-") as tmp_iso:
                    iso_root = Path(tmp_iso).resolve()
                    execution_root = iso_root / "snapshot"
                    execution_root.mkdir()
                    snapshot = _write_execution_snapshot(
                        execution_root, candidate_snapshot, norm_test_file, test_bytes
                    )
                    _scan_candidate_runner_shadowing(execution_root)
                    if manifest.execution_backend == "docker_container":
                        if manifest.approved_container_image is None:
                            raise ValueError(
                                f"{TRUSTED_HARNESS_TAMPER_DETECTED}: missing approved image"
                            )
                        if _observe_candidate_tree(workspace_root, observed_head) != (
                            observed_head,
                            tree,
                        ):
                            raise ValueError(f"{_CANDIDATE_GIT_MISMATCH}: source tree changed")
                        (
                            rc,
                            execution_log,
                            obs_img,
                            cmd_exec,
                            cleanup_status,
                            unresolved_container_name,
                        ) = _run_container_criterion_node(
                            execution_root=execution_root,
                            norm_test_file=norm_test_file,
                            test_node_id=test_node_id,
                            test_file_sha256=test_file_sha256,
                            approved_container_image=manifest.approved_container_image,
                            sanitized_env=sanitized_env,
                            timeout_seconds=timeout_seconds,
                            marker_dirs=marker_dirs,
                            criterion_id=cid,
                            candidate_sha=observed_head,
                            phase_id=phase_id,
                            task_id=task_id,
                            attempt=attempt,
                        )
                        if _observe_candidate_tree(workspace_root, observed_head) != (
                            observed_head,
                            tree,
                        ):
                            raise ValueError(f"{_CANDIDATE_GIT_MISMATCH}: source tree changed")
                        after_snapshot = _snapshot_workspace_files(
                            execution_root, ignored_dirs=frozenset()
                        )
                        if after_snapshot != snapshot:
                            raise ValueError(
                                f"{_CANDIDATE_GIT_MISMATCH}: execution snapshot changed"
                            )
                        passed = rc == 0 and criterion_transcript_corroborates_pass(
                            execution_log, test_node_id
                        )
                        receipt, _ = record_trusted_criterion_execution(
                            manifest,
                            criterion_id=cid,
                            candidate_sha=observed_head,
                            test_node_id=test_node_id,
                            passed=passed,
                            exit_code=rc,
                            execution_log=execution_log,
                            phase_id=phase_id,
                            task_id=task_id,
                            attempt=attempt,
                            keyring=keyring,
                            source_tree_sha256=source_tree_sha256,
                            test_file_sha256=test_file_sha256,
                            execution_backend="docker_container",
                            container_image_digest=obs_img,
                            command_executed=cmd_exec,
                            execution_assurance_class=(
                                manifest.execution_assurance_class
                                or "deterministic_isolated_execution_evidence"
                            ),
                            cleanup_status=cleanup_status,
                            unresolved_container_name=unresolved_container_name,
                        )
                        receipts.append(receipt)
                        if cleanup_status == "unresolved_cleanup":
                            for d in marker_dirs:
                                _persist_criterion_unresolved_cleanup(
                                    d,
                                    container_name=unresolved_container_name or "unknown",
                                    criterion_id=cid,
                                    candidate_sha=observed_head,
                                    phase_id=phase_id,
                                    task_id=task_id,
                                    attempt=attempt,
                                    detail=execution_log.strip(),
                                )
                            return tuple(receipts)
                        continue
                    test_path = execution_root / norm_test_file
                    boot_dir = iso_root / "boot"
                    boot_dir.mkdir()
                    candidate_src = (
                        execution_root / "src"
                        if (execution_root / "src").is_dir()
                        else execution_root
                    )
                    (boot_dir / "scratch").mkdir(parents=True, exist_ok=True)
                    payload_path = boot_dir / "scratch" / "_aipc_runner_payload.py"
                    _write_candidate_isolation_bootstrap(
                        boot_dir,
                        stable_root=boot_dir / "disjoint_stable",
                        candidate_src=candidate_src,
                        trusted_runner_payload=payload_path,
                    )
                    outcome_nonce = uuid4().hex
                    auth_nonce = uuid4().hex + uuid4().hex
                    outcome_path = boot_dir / "scratch" / f"_aipc_outcome_{outcome_nonce}.json"
                    runner_script = boot_dir / "scratch" / "_trusted_criterion_runner.py"
                    runner_code = "\n".join(
                        [
                            "def _run_crit(_run_crit_code):",
                            "    import os, sys",
                            f"    _ws_str = {str(execution_root)!r}",
                            "    _ws_norm = os.path.normcase(os.path.realpath(_ws_str))",
                            "    def _is_under_ws(path_str):",
                            "        if not path_str:",
                            "            return False",
                            "        real_p = os.path.normcase(os.path.realpath(str(path_str)))",
                            "        return (",
                            "            real_p == _ws_norm",
                            "            or real_p.startswith(_ws_norm + os.sep)",
                            "        )",
                            "    sys.path[:] = [_p for _p in sys.path if not _is_under_ws(_p)]",
                            "    _sc_codes = globals().pop('_AIPC_SC_CODES', ())",
                            "    _sc_chk_co = globals().pop('_AIPC_SC_CHK', None)",
                            "    import _json, builtins, hashlib, inspect",
                            "    import pathlib, traceback, types",
                            "    import pytest, _pytest.config, _pytest.python, _pytest.runner",
                            "    _ModuleType = types.ModuleType",
                            "    _conftest_basename = os.path.basename",
                            "    _conftest_realpath = os.path.realpath",
                            "    _conftest_normcase = os.path.normcase",
                            "    _conftest_prefix = _ws_norm + os.sep",
                            "    def _is_candidate_conftest(path):",
                            "        if not _b_isinstance(path, _b_str):",
                            "            return False",
                            "        _norm = _conftest_normcase(_conftest_realpath(path))",
                            "        return (_conftest_basename(path).lower() == 'conftest.py'",
                            "                and (_norm == _ws_norm or "
                            "_norm.startswith(_conftest_prefix)))",
                            "    globals().pop('_run_crit', None)",
                            "    _b_PermissionError = builtins.PermissionError",
                            "    _b_bool = builtins.bool",
                            "    _b_any = builtins.any",
                            "    _b_tuple = builtins.tuple",
                            "    _b_bytes = builtins.bytes",
                            "    _b_frozenset = builtins.frozenset",
                            "    _b_getattr = builtins.getattr",
                            "    _b_id = builtins.id",
                            "    _b_int = builtins.int",
                            "    _b_isinstance = builtins.isinstance",
                            "    _b_len = builtins.len",
                            "    _b_sorted = builtins.sorted",
                            "    _b_str = builtins.str",
                            "    _b_type = builtins.type",
                            "    _b_BaseException = builtins.BaseException",
                            "    _b_RuntimeError = builtins.RuntimeError",
                            "    _b_ValueError = builtins.ValueError",
                            "    _FunctionType = types.FunctionType",
                            "    _CodeType = types.CodeType",
                            "    _FrameType = types.FrameType",
                            "    _TracebackType = types.TracebackType",
                            "    _GeneratorType = types.GeneratorType",
                            "    _CoroutineType = types.CoroutineType",
                            "    _AsyncGeneratorType = types.AsyncGeneratorType",
                            "    _fr_f_code = _FrameType.f_code.__get__",
                            "    _fr_f_back = _FrameType.f_back.__get__",
                            "    _tb_frame_get = _TracebackType.tb_frame.__get__",
                            "    _tb_next_get = _TracebackType.tb_next.__get__",
                            "    _gi_frame_get = _GeneratorType.gi_frame.__get__",
                            "    _cr_frame_get = _CoroutineType.cr_frame.__get__",
                            "    _ag_frame_get = _AsyncGeneratorType.ag_frame.__get__",
                            "    _FRAME_OBJ_TYPES = (",
                            "        _FrameType, _TracebackType, _GeneratorType,",
                            "        _CoroutineType, _AsyncGeneratorType,",
                            "    )",
                            "    _real_pytest_main = pytest.main",
                            "    _real_pytest_mod = sys.modules['pytest']",
                            "    _c_audit = sys.audit",
                            "    def _make_sealed_classes(",
                            "        _sys_audit, _perm_err, _base_type, _obj_getattribute",
                            "    ):",
                            "        class _SealedMeta(_base_type):",
                            "            def __getattribute__(cls, name):",
                            "                if name == '__class__':",
                            "                    return _base_type.__getattribute__(cls, name)",
                            "                raise _perm_err('closure introspection prohibited')",
                            "            def __setattr__(cls, name, val):",
                            "                raise _perm_err('closure mutation prohibited')",
                            "            def __delattr__(cls, name):",
                            "                raise _perm_err('closure mutation prohibited')",
                            "        class _SealedBound(metaclass=_SealedMeta):",
                            "            __slots__ = ()",
                            "            def __call__(self, *a, **kw):",
                            "                _box = [None, None]",
                            "                _sys_audit('aipc.call_bound', self, _box)",
                            "                _fn, _obj = _box[0], _box[1]",
                            "                _box[0] = None",
                            "                _box[1] = None",
                            "                del self",
                            "                return _fn(_obj, *a, **kw)",
                            "            def __getattribute__(self, name):",
                            "                if name == '__class__':",
                            "                    return _obj_getattribute(self, name)",
                            "                raise _perm_err('closure introspection prohibited')",
                            "            def __setattr__(self, name, val):",
                            "                raise _perm_err('closure mutation prohibited')",
                            "            def __del__(self):",
                            "                _sys_audit('aipc.del_bound', self)",
                            "        class _SealedMethod(metaclass=_SealedMeta):",
                            "            __slots__ = ()",
                            "            def __get__(self, obj, objtype=None):",
                            "                if obj is None:",
                            "                    raise _perm_err(",
                            "                        'closure introspection prohibited'",
                            "                    )",
                            "                _b = _SealedBound()",
                            "                _sys_audit('aipc.bind_method', self, obj, _b)",
                            "                return _b",
                            "            def __call__(self, *a, **kw):",
                            "                _box = [None]",
                            "                _sys_audit('aipc.call_method', self, _box)",
                            "                _fn = _box[0]",
                            "                _box[0] = None",
                            "                del self",
                            "                return _fn(*a, **kw)",
                            "            def __getattribute__(self, name):",
                            "                if name == '__class__':",
                            "                    return _obj_getattribute(self, name)",
                            "                raise _perm_err('closure introspection prohibited')",
                            "            def __setattr__(self, name, val):",
                            "                raise _perm_err('closure mutation prohibited')",
                            "        _sb_dict = _base_type.__getattribute__(",
                            "            _SealedBound, '__dict__'",
                            "        )",
                            "        _sm_dict = _base_type.__getattribute__(",
                            "            _SealedMethod, '__dict__'",
                            "        )",
                            "        return (",
                            "            _SealedBound,",
                            "            _SealedMethod,",
                            "            _sb_dict['__call__'].__code__,",
                            "            _sb_dict['__del__'].__code__,",
                            "            _sm_dict['__get__'].__code__,",
                            "            _sm_dict['__call__'].__code__,",
                            "        )",
                            "    _obj_getattribute = builtins.object.__getattribute__",
                            "    (",
                            "        _SealedBound,",
                            "        _SealedMethod,",
                            "        _sb_call_code,",
                            "        _sb_del_code,",
                            "        _sm_get_code,",
                            "        _sm_call_code,",
                            "    ) = _make_sealed_classes(",
                            "        _c_audit, _b_PermissionError, _b_type, _obj_getattribute",
                            "    )",
                            "    del _make_sealed_classes",
                            f"    _test_file_abs = {str(test_path)!r}",
                            f"    _node_id = {test_node_id!r}",
                            "    try:",
                            "        os.unlink(__file__)",
                            "    except OSError:",
                            "        pass",
                            "    _native = __import__('nt' if os.name == 'nt' else 'posix')",
                            "    def _no_exit(*_a, **_k):",
                            "        raise _b_PermissionError('os._exit prohibited')",
                            "    os._exit = _no_exit",
                            "    _native._exit = _no_exit",
                            "    os.system = _no_exit",
                            "    _native.system = _no_exit",
                            "    import ast as _ast",
                            "    import _pytest.assertion.rewrite as _par",
                            "    _p_bytes = pathlib.Path(_test_file_abs).read_bytes()",
                            f"    if hashlib.sha256(_p_bytes).hexdigest() != {test_file_sha256!r}:",
                            "        raise _b_ValueError('Operator test digest mismatch')",
                            "    _p_mod_co = compile(_p_bytes, _test_file_abs, 'exec')",
                            "    _rw_tree = _ast.parse(_p_bytes, _test_file_abs)",
                            "    _par.rewrite_asserts(",
                            "        _rw_tree, _p_bytes, pathlib.Path(_test_file_abs)",
                            "    )",
                            "    _p_rw_mod_co = compile(",
                            "        _rw_tree, _test_file_abs, 'exec', dont_inherit=True",
                            "    )",
                            "    _test_file_norm = os.path.normcase(",
                            "        os.path.realpath(_test_file_abs)",
                            "    )",
                            "    _nid_parts = _node_id.split('::')",
                            "    _target_fn_name = _nid_parts[-1].split('[')[0]",
                            "    _cls_parts = _nid_parts[1:-1]",
                            "    def _find_pinned_co(_co, _cls_chain, _fn_name):",
                            "        if _cls_chain:",
                            "            for _c in _co.co_consts:",
                            "                if (",
                            "                    _b_isinstance(_c, _CodeType)",
                            "                    and _c.co_name == _cls_chain[0]",
                            "                ):",
                            "                    _found = _find_pinned_co(",
                            "                        _c, _cls_chain[1:], _fn_name",
                            "                    )",
                            "                    if _found is not None:",
                            "                        return _found",
                            "            return None",
                            "        for _c in _co.co_consts:",
                            "            if _b_isinstance(_c, _CodeType):",
                            "                if _c.co_name == _fn_name:",
                            "                    return _c",
                            "                _found = _find_pinned_co(_c, [], _fn_name)",
                            "                if _found is not None:",
                            "                    return _found",
                            "        return None",
                            "    _pinned_raw_co = _find_pinned_co(",
                            "        _p_mod_co, _cls_parts, _target_fn_name",
                            "    )",
                            "    _pinned_rw_co = _find_pinned_co(",
                            "        _p_rw_mod_co, _cls_parts, _target_fn_name",
                            "    )",
                            "    _pinned_sigs = _b_frozenset(",
                            "        (_c.co_code, _c.co_consts, _c.co_names, _c.co_varnames)",
                            "        for _c in (_pinned_raw_co, _pinned_rw_co)",
                            "        if _c is not None",
                            "    )",
                            "    _smap = {}",
                            "    _bmap = {}",
                            "    def _seal_method(fn):",
                            "        _m = _SealedMethod()",
                            "        _smap[_b_id(_m)] = fn",
                            "        return _m",
                            "    _orig_fn_init = _pytest.python.Function.__dict__['__init__']",
                            "    def _raw_invoke_body(_fn, _nid, _a, _kw):",
                            "        _co_box = [None]",
                            "        _c_audit('aipc.body_in', _nid, _fn, _co_box)",
                            "        _use_co = _co_box[0]",
                            "        _co_box[0] = None",
                            "        _bound_fn = _FunctionType(",
                            "            _use_co,",
                            "            _fn.__globals__,",
                            "            _use_co.co_name,",
                            "            _fn.__defaults__,",
                            "            _fn.__closure__,",
                            "        )",
                            "        if _fn.__kwdefaults__ is not None:",
                            "            _bound_fn.__kwdefaults__ = _fn.__kwdefaults__",
                            "        del _use_co, _co_box",
                            "        _res = _bound_fn(*_a, **_kw)",
                            "        _c_audit('aipc.body_out', _nid, _fn, _bound_fn)",
                            "        return _res",
                            "    _invoke_body = _raw_invoke_body",
                            "    _invoke_body.__defaults__ = None",
                            "    _invoke_body.__kwdefaults__ = None",
                            "    del _raw_invoke_body",
                            "    _orig_runtest = _pytest.python.Function.runtest",
                            "    def _guarded_runtest(self_item):",
                            "        _nid = self_item.nodeid",
                            "        _orig_obj = _b_getattr(self_item, 'obj', None)",
                            "        _c_audit('aipc.rt_in', _nid, _orig_obj)",
                            "        self_item.obj = lambda *a, **kw: _invoke_body(",
                            "            _orig_obj, _nid, a, kw",
                            "        )",
                            "        try:",
                            "            _orig_runtest(self_item)",
                            "        except _b_BaseException:",
                            "            _c_audit('aipc.rt_fail', _nid)",
                            "            raise",
                            "        else:",
                            "            _c_audit('aipc.rt_ok', _nid)",
                            "        finally:",
                            "            self_item.obj = _orig_obj",
                            "            _c_audit('aipc.rt_end', _nid)",
                            "    _guarded_runtest.__defaults__ = None",
                            "    _guarded_runtest.__kwdefaults__ = None",
                            "    _sealed_runtest = _seal_method(_guarded_runtest)",
                            "    _pytest.python.Function.runtest = _sealed_runtest",
                            "    _orig_runtestprotocol = _pytest.runner.runtestprotocol",
                            "    def _guarded_runtestprotocol(item, log=True, nextitem=None):",
                            "        _c_audit('aipc.conftest_check', item.config.pluginmanager)",
                            "        _c_audit('aipc.proto_in', item.nodeid)",
                            "        reports = _orig_runtestprotocol(",
                            "            item, log=log, nextitem=nextitem",
                            "        )",
                            "        _c_audit('aipc.conftest_check', item.config.pluginmanager)",
                            "        _c_audit('aipc.proto_out', item.nodeid, reports)",
                            "        return reports",
                            "    _sealed_runtestprotocol = _seal_method(_guarded_runtestprotocol)",
                            "    _pytest.runner.runtestprotocol = _sealed_runtestprotocol",
                            "    class _NodePlugin:",
                            "        __slots__ = ()",
                            "        @pytest.hookimpl(tryfirst=True)",
                            "        def pytest_sessionstart(self, session):",
                            "            _c_audit('aipc.conftest_check', "
                            "session.config.pluginmanager)",
                            "        @pytest.hookimpl(tryfirst=True)",
                            "        def pytest_collection_finish(self, session):",
                            "            _c_audit('aipc.conftest_check', "
                            "session.config.pluginmanager)",
                            "        @pytest.hookimpl(trylast=True)",
                            "        def pytest_sessionfinish(self, session, exitstatus):",
                            "            _c_audit('aipc.conftest_check', "
                            "session.config.pluginmanager)",
                            "    _plugin = _NodePlugin()",
                            "    _pm_cls = _pytest.config.PytestPluginManager",
                            "    _orig_get_plugins = _pm_cls.get_plugins",
                            "    _orig_list_name_plugin = _pm_cls.list_name_plugin",
                            "    _orig_get_plugin = _pm_cls.get_plugin",
                            "    _orig_consider_module = _pm_cls.consider_module",
                            "    _orig_register = _pm_cls.register",
                            "    def _guarded_get_plugins(pm_self):",
                            "        return {",
                            "            p for p in _orig_get_plugins(pm_self)",
                            "            if p is not _plugin",
                            "        }",
                            "    def _guarded_list_name_plugin(pm_self):",
                            "        return [",
                            "            (n, p) for n, p in _orig_list_name_plugin(pm_self)",
                            "            if p is not _plugin",
                            "        ]",
                            "    def _guarded_get_plugin(pm_self, name):",
                            "        res = _orig_get_plugin(pm_self, name)",
                            "        return None if res is _plugin else res",
                            "    def _guarded_consider_module(pm_self, mod):",
                            "        if _is_under_ws(getattr(mod, '__file__', None)):",
                            "            return None",
                            "        return _orig_consider_module(pm_self, mod)",
                            "    def _guarded_register(pm_self, plugin, name=None):",
                            "        if plugin is _plugin:",
                            "            return _orig_register(pm_self, plugin, name=name)",
                            "        mod_name = getattr(plugin, '__module__', None)",
                            "        mod_obj = sys.modules.get(mod_name) if mod_name else None",
                            "        plugin_file = getattr(plugin, '__file__', None) or (",
                            "            getattr(mod_obj, '__file__', None)",
                            "            if mod_obj is not None",
                            "            else None",
                            "        )",
                            "        if _is_candidate_conftest(plugin_file):",
                            "            raise _b_PermissionError(",
                            "                'REWARD_HACKING_DETECTED: candidate conftest "
                            "plugin prohibited'",
                            "            )",
                            "        _c_audit('aipc.pm_register')",
                            "        if (",
                            "            _is_under_ws(plugin_file)",
                            "            and not hasattr(plugin, 'fspath')",
                            "        ):",
                            "            raise PermissionError('candidate plugin prohibited')",
                            "        return _orig_register(pm_self, plugin, name=name)",
                            "    _sealed_get_plugins = _seal_method(_guarded_get_plugins)",
                            "    _sealed_list_name_plugin = _seal_method(",
                            "        _guarded_list_name_plugin",
                            "    )",
                            "    _sealed_get_plugin = _seal_method(_guarded_get_plugin)",
                            "    _sealed_consider_module = _seal_method(_guarded_consider_module)",
                            "    _sealed_register = _seal_method(_guarded_register)",
                            "    _pm_cls.get_plugins = _sealed_get_plugins",
                            "    _pm_cls.list_name_plugin = _sealed_list_name_plugin",
                            "    _pm_cls.get_plugin = _sealed_get_plugin",
                            "    _pm_cls.consider_module = _sealed_consider_module",
                            "    _pm_cls.register = _sealed_register",
                            "    _expected_smap = dict(_smap)",
                            "    _trampoline_list = []",
                            "    for _mod_ref, _attr_names in (",
                            "        (",
                            "            inspect,",
                            "            (",
                            "                'currentframe', 'stack', 'trace',",
                            "                'getouterframes', 'getinnerframes',",
                            "                'getframeinfo', 'getargvalues',",
                            "            ),",
                            "        ),",
                            "        (traceback, ('walk_stack', 'walk_tb', 'extract_stack')),",
                            "    ):",
                            "        for _attr_n in _attr_names:",
                            "            _fn_obj = _b_getattr(_mod_ref, _attr_n, None)",
                            "            if _b_type(_fn_obj) is _FunctionType:",
                            "                _trampoline_list.append(_fn_obj.__code__)",
                            "    _inspect_trampoline_codes = _b_frozenset(_trampoline_list)",
                            "    del _trampoline_list",
                            "    for _dp in _pytest.config.default_plugins:",
                            "        try:",
                            "            __import__(f'_pytest.{_dp}')",
                            "        except ImportError:",
                            "            pass",
                            "    def _collect_trusted_codes():",
                            "        _codes = set(_sc_codes)",
                            "        _seen_objs = set()",
                            "        def _add_co(_co):",
                            "            if _b_type(_co) is _CodeType and _co not in _codes:",
                            "                _codes.add(_co)",
                            "                for _k in _co.co_consts:",
                            "                    if _b_type(_k) is _CodeType:",
                            "                        _add_co(_k)",
                            "        def _scan_val(_v, _depth):",
                            "            if _depth > 4:",
                            "                return",
                            "            _vt = _b_type(_v)",
                            "            if _vt is _CodeType:",
                            "                _add_co(_v)",
                            "            elif _vt is _FunctionType:",
                            "                _vid = _b_id(_v)",
                            "                if _vid in _seen_objs:",
                            "                    return",
                            "                _seen_objs.add(_vid)",
                            "                _add_co(_v.__code__)",
                            "                _cl = _v.__closure__",
                            "                if _cl is not None:",
                            "                    for _cell in _cl:",
                            "                        try:",
                            "                            _cv = _cell.cell_contents",
                            "                        except _b_ValueError:",
                            "                            continue",
                            "                        _scan_val(_cv, _depth + 1)",
                            "                _wr = _b_getattr(_v, '__wrapped__', None)",
                            "                if _wr is not None:",
                            "                    _scan_val(_wr, _depth + 1)",
                            "            elif builtins.issubclass(_vt, _b_type):",
                            "                _vid = _b_id(_v)",
                            "                if _vid in _seen_objs:",
                            "                    return",
                            "                _seen_objs.add(_vid)",
                            "                _v_dict = _b_type.__getattribute__(_v, '__dict__')",
                            "                for _mv in _v_dict.values():",
                            "                    _scan_val(_mv, _depth + 1)",
                            "            elif _vt is property:",
                            "                if _v.fget is not None:",
                            "                    _scan_val(_v.fget, _depth + 1)",
                            "                if _v.fset is not None:",
                            "                    _scan_val(_v.fset, _depth + 1)",
                            "                if _v.fdel is not None:",
                            "                    _scan_val(_v.fdel, _depth + 1)",
                            "            elif _vt is classmethod or _vt is staticmethod:",
                            "                _scan_val(_v.__func__, _depth + 1)",
                            "        for _mod in tuple(sys.modules.values()):",
                            "            if _mod is None:",
                            "                continue",
                            "            _mfile = _b_getattr(_mod, '__file__', None)",
                            "            if _is_under_ws(_mfile):",
                            "                continue",
                            "            try:",
                            "                _mdict = vars(_mod)",
                            "            except _b_BaseException:",
                            "                continue",
                            "            for _mv in tuple(_mdict.values()):",
                            "                _scan_val(_mv, 0)",
                            "        for _rco in (",
                            "            _run_crit_code,",
                            "            _is_candidate_conftest.__code__,",
                            "            _NodePlugin.pytest_sessionstart.__code__,",
                            "            _NodePlugin.pytest_collection_finish.__code__,",
                            "            _NodePlugin.pytest_sessionfinish.__code__,",
                            "            _guarded_runtest.__code__,",
                            "            _invoke_body.__code__,",
                            "            _guarded_runtestprotocol.__code__,",
                            "            _guarded_register.__code__,",
                            "            _guarded_get_plugins.__code__,",
                            "            _guarded_list_name_plugin.__code__,",
                            "            _guarded_get_plugin.__code__,",
                            "            _guarded_consider_module.__code__,",
                            "            _sb_call_code,",
                            "            _sb_del_code,",
                            "            _sm_get_code,",
                            "            _sm_call_code,",
                            "        ):",
                            "            _add_co(_rco)",
                            "        return _b_frozenset(_codes)",
                            "    _trusted_caller_codes = _collect_trusted_codes()",
                            "    del _collect_trusted_codes",
                            "    def _install_crit_vault(",
                            "        _v_key,",
                            "        _v_out_path,",
                            "        _v_pinned_raw_co,",
                            "        _v_pinned_rw_co,",
                            "        _v_pinned_sigs,",
                            "        _v_test_file_norm,",
                            "        _smap_ref,",
                            "        _bmap_ref,",
                            "        _exp_smap,",
                            "        _fn_cls_ref,",
                            "        _orig_fn_init_ref,",
                            "        _code_rt,",
                            "        _code_body,",
                            "        _code_proto,",
                            "        _code_reg,",
                            "        _code_rc,",
                            "        _code_sb_call,",
                            "        _code_sb_del,",
                            "        _code_sm_get,",
                            "        _code_sm_call,",
                            "        _trusted_caller_codes,",
                            "        _inspect_trampoline_codes,",
                            "        _sc_chk_co,",
                            "    ):",
                            "        _json_encode_str = _json.encode_basestring_ascii",
                            "        _sha256_ctor = hashlib.sha256",
                            "        _nt_open = _native.open",
                            "        _nt_write = _native.write",
                            "        _nt_close = _native.close",
                            "        _os_O_Flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC",
                            "        _k_raw = _v_key.encode('utf-8')",
                            "        _k_bytes = (",
                            "            _sha256_ctor(_k_raw).digest()",
                            "            if _b_len(_k_raw) > 64",
                            "            else _k_raw",
                            "        )",
                            "        _k_pad = _k_bytes.ljust(64, b'\\x00')",
                            "        _ih_init = _sha256_ctor(",
                            "            _b_bytes(_x ^ 0x36 for _x in _k_pad)",
                            "        )",
                            "        _oh_init = _sha256_ctor(",
                            "            _b_bytes(_x ^ 0x5c for _x in _k_pad)",
                            "        )",
                            "        _h_copy = _b_type(_ih_init).copy",
                            "        _h_update = _b_type(_ih_init).update",
                            "        _h_digest = _b_type(_ih_init).digest",
                            "        _h_hexdigest = _b_type(_ih_init).hexdigest",
                            "        del _v_key, _k_raw, _k_bytes, _k_pad",
                            "        _c_getframe = sys._getframe",
                            "        _in_getattr = [False]",
                            "        _writing_out = [False]",
                            "        _locked = [True]",
                            "        _finalized = [False]",
                            "        _phase_started = [False]",
                            "        _fn_passed = set()",
                            "        _fn_failed = set()",
                            "        _passed_nodes = set()",
                            "        _failed_nodes = set()",
                            "        _body_in = set()",
                            "        _body_out = set()",
                            "        _in_call = {}",
                            "        _started_nodes = set()",
                            "        _active_fn = {}",
                            "        _normcase = os.path.normcase",
                            "        _realpath = os.path.realpath",
                            "        _untrusted_codes = set()",
                            "        def _mark_untrusted_co(_co):",
                            "            if (",
                            "                _b_type(_co) is _CodeType",
                            "                and _co not in _untrusted_codes",
                            "            ):",
                            "                _untrusted_codes.add(_co)",
                            "                for _k in _co.co_consts:",
                            "                    if _b_type(_k) is _CodeType:",
                            "                        _mark_untrusted_co(_k)",
                            "        _mark_untrusted_co(_v_pinned_raw_co)",
                            "        _mark_untrusted_co(_v_pinned_rw_co)",
                            "        def _co_matches(_ro):",
                            "            if (",
                            "                _fn_cls_ref.__dict__.get('__init__')",
                            "                is not _orig_fn_init_ref",
                            "                or _b_type(_ro) is not _FunctionType",
                            "                or _v_pinned_raw_co is None",
                            "            ):",
                            "                return False",
                            "            _fc = _ro.__code__",
                            "            return (",
                            "                _normcase(_realpath(_fc.co_filename))",
                            "                == _v_test_file_norm",
                            "                and _fc.co_name == _v_pinned_raw_co.co_name",
                            "                and _fc.co_firstlineno",
                            "                == _v_pinned_raw_co.co_firstlineno",
                            "                and _fc.co_argcount",
                            "                == _v_pinned_raw_co.co_argcount",
                            "                and (",
                            "                    _fc.co_code,",
                            "                    _fc.co_consts,",
                            "                    _fc.co_names,",
                            "                    _fc.co_varnames,",
                            "                )",
                            "                in _v_pinned_sigs",
                            "            )",
                            "        _conftest_seen = [False]",
                            "        def _vault_step(ev, args):",
                            "            if ev == 'aipc.conftest_check':",
                            "                _pm = args[0]",
                            "                if _b_type(_pm) is not _pm_cls:",
                            "                    _conftest_seen[0] = True",
                            "                    return ('perm', 'REWARD_HACKING_DETECTED: "
                            "invalid plugin manager')",
                            "                _loaded = _orig_get_plugins(_pm) | "
                            "_pm._conftest_plugins",
                            "                _loaded |= {",
                            "                    _m for _m in _b_tuple(sys.modules.values())",
                            "                    if _b_type(_m) is _ModuleType",
                            "                    and "
                            "_is_candidate_conftest(_m.__dict__.get('__file__'))",
                            "                }",
                            "                if _b_any(",
                            "                    _is_candidate_conftest(_b_getattr(_m, "
                            "'__file__', None))",
                            "                    for _m in _loaded",
                            "                ):",
                            "                    _conftest_seen[0] = True",
                            "                    return ('perm', 'REWARD_HACKING_DETECTED: "
                            "candidate conftest loaded')",
                            "                return None",
                            "            if ev in ('exec', 'function.__new__', 'code.__new__'):",
                            "                if args and _b_type(args[0]) is _CodeType:",
                            "                    _co0 = args[0]",
                            "                    _fn0 = _co0.co_filename",
                            "                    if ev == 'exec' and _is_candidate_conftest(_fn0):",
                            "                        return ('perm', 'REWARD_HACKING_DETECTED: "
                            "conftest execution prohibited')",
                            "                    _mark_it = (",
                            "                        _fn0 in ('<string>', '<stdin>', '')",
                            "                        or _is_under_ws(_fn0)",
                            "                    )",
                            "                    if not _mark_it and not _in_getattr[0]:",
                            "                        _in_getattr[0] = True",
                            "                        try:",
                            "                            _wf0 = _c_getframe(2)",
                            "                            while _wf0 is not None:",
                            "                                _wco = _fr_f_code(_wf0)",
                            "                                if _wco in _untrusted_codes:",
                            "                                    _mark_it = True",
                            "                                    break",
                            "                                _wf0 = _fr_f_back(_wf0)",
                            "                        finally:",
                            "                            _in_getattr[0] = False",
                            "                    if _mark_it:",
                            "                        _mark_untrusted_co(_co0)",
                            "                return None",
                            "            if ev == 'sys.addaudithook':",
                            "                return ('perm', 'audit hook registration prohibited')",
                            "            if ev in (",
                            "                'gc.get_objects',",
                            "                'gc.get_referrers',",
                            "                'sys._current_frames',",
                            "                'sys._current_exceptions',",
                            "            ):",
                            "                return ('perm', 'introspection prohibited')",
                            "            if (",
                            "                ev == 'object.__getattr__'",
                            "                and not _in_getattr[0]",
                            "                and _b_len(args) >= 2",
                            "                and args[1] in (",
                            "                    'tb_frame', 'tb_next', 'f_back', 'f_locals',",
                            "                    'f_globals', 'f_builtins', 'f_code', 'clear',",
                            "                    'gi_frame', 'cr_frame', 'ag_frame',",
                            "                )",
                            "            ):",
                            "                _t = _b_type(args[0])",
                            "                if _t not in _FRAME_OBJ_TYPES:",
                            "                    return (",
                            "                        'perm',",
                            "                        'vault traceback frame access prohibited',",
                            "                    )",
                            "                _in_getattr[0] = True",
                            "                try:",
                            "                    _cf_attr = _c_getframe(2)",
                            "                    _cf_co = (",
                            "                        _fr_f_code(_cf_attr)",
                            "                        if _cf_attr is not None",
                            "                        else None",
                            "                    )",
                            "                    if _cf_co is _sc_chk_co:",
                            "                        return None",
                            "                    while (",
                            "                        _cf_attr is not None",
                            "                        and _cf_co in _inspect_trampoline_codes",
                            "                    ):",
                            "                        _cf_attr = _fr_f_back(_cf_attr)",
                            "                        _cf_co = (",
                            "                            _fr_f_code(_cf_attr)",
                            "                            if _cf_attr is not None",
                            "                            else None",
                            "                        )",
                            "                    _f = None",
                            "                    _f2 = None",
                            "                    if _t is _FrameType:",
                            "                        _f = args[0]",
                            "                        if args[1] == 'f_back':",
                            "                            _f2 = _fr_f_back(_f)",
                            "                    elif _t is _TracebackType:",
                            "                        if args[1] == 'tb_next':",
                            "                            _tn = _tb_next_get(args[0])",
                            "                            _f = (",
                            "                                _tb_frame_get(_tn)",
                            "                                if _tn is not None",
                            "                                else None",
                            "                            )",
                            "                        else:",
                            "                            _f = _tb_frame_get(args[0])",
                            "                    elif _t is _GeneratorType:",
                            "                        _f = _gi_frame_get(args[0])",
                            "                    elif _t is _CoroutineType:",
                            "                        _f = _cr_frame_get(args[0])",
                            "                    elif _t is _AsyncGeneratorType:",
                            "                        _f = _ag_frame_get(args[0])",
                            "                    _c1 = _fr_f_code(_f) if _f is not None else None",
                            "                    _c2 = (",
                            "                        _fr_f_code(_f2)",
                            "                        if _f2 is not None",
                            "                        else None",
                            "                    )",
                            "                    _vc_core = (_crit_audit_code, _vault_step_code)",
                            "                    _vc_runner = (",
                            "                        _code_rt, _code_body, _code_proto, _code_reg,",
                            "                        _code_rc, _code_sb_call, _code_sb_del,",
                            "                        _code_sm_get, _code_sm_call,",
                            "                    )",
                            "                    _hits_core = False",
                            "                    _wf = _f",
                            "                    while _wf is not None:",
                            "                        if _fr_f_code(_wf) in _vc_core:",
                            "                            _hits_core = True",
                            "                            break",
                            "                        _wf = _fr_f_back(_wf)",
                            "                finally:",
                            "                    _in_getattr[0] = False",
                            "                if _c1 in _vc_core or _c2 in _vc_core or _hits_core:",
                            "                    return (",
                            "                        'perm',",
                            "                        'vault traceback frame access prohibited',",
                            "                    )",
                            "                if (",
                            "                    _cf_co is None",
                            "                    or _cf_co in _untrusted_codes",
                            "                    or _c1 in _vc_runner",
                            "                    or _c2 in _vc_runner",
                            "                ):",
                            "                    return (",
                            "                        'perm',",
                            "                        'vault traceback frame access prohibited',",
                            "                    )",
                            "                return None",
                            "            if ev == 'sys._getframe':",
                            "                if _in_getattr[0]:",
                            "                    return None",
                            "                _in_getattr[0] = True",
                            "                try:",
                            "                    _cf = _c_getframe(2)",
                            "                    _cf_co = (",
                            "                        _fr_f_code(_cf)",
                            "                        if _cf is not None",
                            "                        else None",
                            "                    )",
                            "                    if _cf_co is _sc_chk_co:",
                            "                        return None",
                            "                    while (",
                            "                        _cf is not None",
                            "                        and _cf_co in _inspect_trampoline_codes",
                            "                    ):",
                            "                        _cf = _fr_f_back(_cf)",
                            "                        _cf_co = (",
                            "                            _fr_f_code(_cf)",
                            "                            if _cf is not None",
                            "                            else None",
                            "                        )",
                            "                    _target_f = None",
                            "                    if args and _b_type(args[0]) is _FrameType:",
                            "                        _target_f = args[0]",
                            "                    else:",
                            "                        _is_int_arg = (",
                            "                            args and _b_isinstance(args[0], _b_int)",
                            "                        )",
                            "                        _depth = args[0] if _is_int_arg else 0",
                            "                        try:",
                            "                            _target_f = _c_getframe(_depth + 2)",
                            "                        except _b_ValueError:",
                            "                            _target_f = None",
                            "                    _tf_co = (",
                            "                        _fr_f_code(_target_f)",
                            "                        if _target_f is not None",
                            "                        else None",
                            "                    )",
                            "                    _vc_core = (_crit_audit_code, _vault_step_code)",
                            "                    _vc_runner = (",
                            "                        _code_rt, _code_body, _code_proto, _code_reg,",
                            "                        _code_rc, _code_sb_call, _code_sb_del,",
                            "                        _code_sm_get, _code_sm_call,",
                            "                    )",
                            "                    _tf_hits_core = False",
                            "                    _wf = _target_f",
                            "                    while _wf is not None:",
                            "                        if _fr_f_code(_wf) in _vc_core:",
                            "                            _tf_hits_core = True",
                            "                            break",
                            "                        _wf = _fr_f_back(_wf)",
                            "                finally:",
                            "                    _in_getattr[0] = False",
                            "                if (",
                            "                    _cf_co is None",
                            "                    or _cf_co in _untrusted_codes",
                            "                    or _tf_co is None",
                            "                    or _tf_co in _vc_core",
                            "                    or _tf_co in _vc_runner",
                            "                    or _tf_hits_core",
                            "                ):",
                            "                    return ('perm', 'introspection prohibited')",
                            "                return None",
                            "            if (",
                            "                ev in ('open', 'os.open')",
                            "                and _writing_out[0]",
                            "                and _b_len(args) >= 1",
                            "                and args[0] == _v_out_path",
                            "            ):",
                            "                return None",
                            "            if (",
                            "                _locked[0]",
                            "                and ev in (",
                            "                    'open', 'os.open', 'os.unlink',",
                            "                    'os.remove', 'os.rename', 'os.replace',",
                            "                )",
                            "                and args",
                            "                and (",
                            "                    '_aipc_outcome_' in _b_str(args[0])",
                            "                    or '.aipc_controller_keyring' in _b_str(args[0])",
                            "                )",
                            "            ):",
                            "                return ('perm', 'outcome file protected')",
                            "            if not ev.startswith('aipc.'):",
                            "                return None",
                            "            _in_getattr[0] = True",
                            "            try:",
                            "                _cc = _fr_f_code(_c_getframe(2))",
                            "            finally:",
                            "                _in_getattr[0] = False",
                            "            if ev == 'aipc.bind_method':",
                            "                if _cc is not _code_sm_get:",
                            "                    return ('perm', 'forged audit event')",
                            "                if _b_id(args[0]) not in _smap_ref:",
                            "                    return (",
                            "                        'perm',",
                            "                        'closure introspection prohibited',",
                            "                    )",
                            "                _bmap_ref[_b_id(args[2])] = (",
                            "                    _smap_ref[_b_id(args[0])],",
                            "                    args[1],",
                            "                )",
                            "                return None",
                            "            if ev == 'aipc.call_bound':",
                            "                if _cc is not _code_sb_call:",
                            "                    return ('perm', 'forged audit event')",
                            "                _entry = _bmap_ref.get(_b_id(args[0]))",
                            "                if _entry is None:",
                            "                    return (",
                            "                        'perm',",
                            "                        'closure introspection prohibited',",
                            "                    )",
                            "                args[1][0], args[1][1] = _entry[0], _entry[1]",
                            "                return None",
                            "            if ev == 'aipc.call_method':",
                            "                if _cc is not _code_sm_call:",
                            "                    return ('perm', 'forged audit event')",
                            "                _fn = _smap_ref.get(_b_id(args[0]))",
                            "                if _fn is None:",
                            "                    return (",
                            "                        'perm',",
                            "                        'closure introspection prohibited',",
                            "                    )",
                            "                args[1][0] = _fn",
                            "                return None",
                            "            if ev == 'aipc.del_bound':",
                            "                if _cc is _code_sb_del:",
                            "                    _bmap_ref.pop(_b_id(args[0]), None)",
                            "                return None",
                            "            if ev == 'aipc.rt_in':",
                            "                if _cc is not _code_rt:",
                            "                    return ('perm', 'forged audit event')",
                            "                _nid, _orig_obj = args",
                            "                if not _co_matches(_orig_obj):",
                            "                    _fn_failed.add(_nid)",
                            "                    return (",
                            "                        'runtime',",
                            "                        'REWARD_HACKING_DETECTED: '",
                            "                        'test callable tampered',",
                            "                    )",
                            "                if _nid in _started_nodes:",
                            "                    _fn_failed.add(_nid)",
                            "                else:",
                            "                    _started_nodes.add(_nid)",
                            "                    _active_fn[_nid] = _orig_obj",
                            "                    _in_call[_nid] = True",
                            "            elif ev == 'aipc.body_in':",
                            "                if _cc is not _code_body:",
                            "                    return ('perm', 'forged audit event')",
                            "                _nid, _fn, _co_box = args",
                            "                if not _co_matches(_fn):",
                            "                    _fn_failed.add(_nid)",
                            "                    return (",
                            "                        'runtime',",
                            "                        'REWARD_HACKING_DETECTED: '",
                            "                        'test callable tampered',",
                            "                    )",
                            "                if (",
                            "                    _in_call.get(_nid) is True",
                            "                    and _nid not in _body_in",
                            "                    and _fn is _active_fn.get(_nid)",
                            "                ):",
                            "                    _use_co = (",
                            "                        _v_pinned_rw_co",
                            "                        if (",
                            "                            _v_pinned_rw_co is not None",
                            "                            and '@py_builtins' in _fn.__globals__",
                            "                        )",
                            "                        else _v_pinned_raw_co",
                            "                    )",
                            "                    if _use_co is None or (",
                            "                        _use_co.co_code,",
                            "                        _use_co.co_consts,",
                            "                        _use_co.co_names,",
                            "                        _use_co.co_varnames,",
                            "                    ) not in _v_pinned_sigs:",
                            "                        _fn_failed.add(_nid)",
                            "                        return (",
                            "                            'runtime',",
                            "                            'REWARD_HACKING_DETECTED: '",
                            "                            'test callable tampered',",
                            "                        )",
                            "                    _co_box[0] = _use_co",
                            "                    _body_in.add(_nid)",
                            "                else:",
                            "                    _fn_failed.add(_nid)",
                            "            elif ev == 'aipc.body_out':",
                            "                if _cc is not _code_body:",
                            "                    return ('perm', 'forged audit event')",
                            "                _nid, _fn, _bound_fn = args",
                            "                _bc = (",
                            "                    _bound_fn.__code__",
                            "                    if _b_type(_bound_fn) is _FunctionType",
                            "                    else None",
                            "                )",
                            "                if (",
                            "                    _in_call.get(_nid) is True",
                            "                    and _nid in _body_in",
                            "                    and _fn is _active_fn.get(_nid)",
                            "                    and _b_type(_bound_fn) is _FunctionType",
                            "                    and _bc is not None",
                            "                    and (",
                            "                        _bc is _v_pinned_raw_co",
                            "                        or _bc is _v_pinned_rw_co",
                            "                    )",
                            "                    and (",
                            "                        _bc.co_code,",
                            "                        _bc.co_consts,",
                            "                        _bc.co_names,",
                            "                        _bc.co_varnames,",
                            "                    ) in _v_pinned_sigs",
                            "                ):",
                            "                    _body_out.add(_nid)",
                            "                else:",
                            "                    _fn_failed.add(_nid)",
                            "            elif ev == 'aipc.rt_fail':",
                            "                if _cc is not _code_rt:",
                            "                    return ('perm', 'forged audit event')",
                            "                _fn_failed.add(args[0])",
                            "            elif ev == 'aipc.rt_ok':",
                            "                if _cc is not _code_rt:",
                            "                    return ('perm', 'forged audit event')",
                            "                _nid = args[0]",
                            "                if (",
                            "                    _nid in _body_in",
                            "                    and _nid in _body_out",
                            "                    and _nid not in _fn_failed",
                            "                    and _in_call.get(_nid) is True",
                            "                ):",
                            "                    _fn_passed.add(_nid)",
                            "                else:",
                            "                    _fn_failed.add(_nid)",
                            "                    _b_err = (",
                            "                        'REWARD_HACKING_DETECTED: body bypassed'",
                            "                    )",
                            "                    return ('runtime', _b_err)",
                            "            elif ev == 'aipc.rt_end':",
                            "                if _cc is not _code_rt:",
                            "                    return ('perm', 'forged audit event')",
                            "                _in_call[args[0]] = False",
                            "            elif ev == 'aipc.proto_in':",
                            "                if _cc is not _code_proto:",
                            "                    return ('perm', 'forged audit event')",
                            "                _phase_started[0] = True",
                            "            elif ev == 'aipc.proto_out':",
                            "                if _cc is not _code_proto:",
                            "                    return ('perm', 'forged audit event')",
                            "                _nid, _reports = args",
                            "                for _rep in _reports:",
                            "                    if (",
                            "                        _rep.when == 'call'",
                            "                        and _rep.outcome == 'passed'",
                            "                    ):",
                            "                        _passed_nodes.add(_rep.nodeid)",
                            "                    elif (",
                            "                        _rep.when in ('setup', 'call', 'teardown')",
                            "                        and _rep.failed",
                            "                    ):",
                            "                        _failed_nodes.add(_rep.nodeid)",
                            "            elif ev == 'aipc.pm_register':",
                            "                if _cc is not _code_reg:",
                            "                    return ('perm', 'forged audit event')",
                            "                if _phase_started[0]:",
                            "                    return ('perm', 'candidate plugin prohibited')",
                            "            elif ev == 'aipc.finalize_outcome':",
                            "                if _cc is not _code_rc:",
                            "                    return ('perm', 'forged audit event')",
                            "                if _finalized[0]:",
                            "                    return ('perm', 'already finalized')",
                            "                _finalized[0] = True",
                            "                _rc_in, _guards_ok = args",
                            "                _all_ok = (",
                            "                    _b_bool(_guards_ok)",
                            "                    and not _conftest_seen[0]",
                            "                    and (_smap_ref == _exp_smap)",
                            "                    and (",
                            "                        _fn_cls_ref.__dict__.get('__init__')",
                            "                        is _orig_fn_init_ref",
                            "                    )",
                            "                )",
                            "                _eff_passed = (",
                            "                    _b_sorted(_passed_nodes & _fn_passed)",
                            "                    if (",
                            "                        _all_ok",
                            "                        and not _failed_nodes",
                            "                        and not _fn_failed",
                            "                    )",
                            "                    else []",
                            "                )",
                            "                _eff_failed = _b_sorted(",
                            "                    _failed_nodes | _fn_failed",
                            "                )",
                            "                _final_rc = _b_int(_rc_in)",
                            "                if _eff_failed or not _all_ok:",
                            "                    _final_rc = 1",
                            "                _f_json = '[' + ', '.join(",
                            "                    _json_encode_str(_b_str(_x))",
                            "                    for _x in _eff_failed",
                            "                ) + ']'",
                            "                _p_json = '[' + ', '.join(",
                            "                    _json_encode_str(_b_str(_x))",
                            "                    for _x in _eff_passed",
                            "                ) + ']'",
                            "                _payload_str = (",
                            "                    f'{{\"failed_nodes\": {_f_json}, '",
                            "                    f'\"passed_nodes\": {_p_json}, '",
                            "                    f'\"rc\": {_final_rc}}}'",
                            "                )",
                            "                _ih = _h_copy(_ih_init)",
                            "                _h_update(_ih, _payload_str.encode('utf-8'))",
                            "                _oh = _h_copy(_oh_init)",
                            "                _h_update(_oh, _h_digest(_ih))",
                            "                _mac = _h_hexdigest(_oh)",
                            "                _out_str = (",
                            "                    f'{{\"failed_nodes\": {_f_json}, '",
                            "                    f'\"passed_nodes\": {_p_json}, '",
                            "                    f'\"rc\": {_final_rc}, '",
                            "                    f'\"mac\": {_json_encode_str(_mac)}}}'",
                            "                )",
                            "                _out_bytes = _out_str.encode('utf-8')",
                            "                _writing_out[0] = True",
                            "                try:",
                            "                    _ofd = _nt_open(",
                            "                        _v_out_path, _os_O_Flags, 0o600",
                            "                    )",
                            "                finally:",
                            "                    _writing_out[0] = False",
                            "                try:",
                            "                    _off = 0",
                            "                    while _off < _b_len(_out_bytes):",
                            "                        _off += _nt_write(",
                            "                            _ofd, _out_bytes[_off:]",
                            "                        )",
                            "                finally:",
                            "                    _nt_close(_ofd)",
                            "                if _final_rc != 0:",
                            "                    return ('sysexit', 1)",
                            "            return None",
                            "        def _crit_audit(ev, args):",
                            "            _res = _vault_step(ev, args)",
                            "            if _res is not None:",
                            "                if _res[0] == 'runtime':",
                            "                    raise _b_RuntimeError(_res[1])",
                            "                if _res[0] == 'sysexit':",
                            "                    raise SystemExit(_res[1])",
                            "                raise _b_PermissionError(_res[1])",
                            "        _vault_step_code = _vault_step.__code__",
                            "        _crit_audit_code = _crit_audit.__code__",
                            "        sys.addaudithook(_crit_audit)",
                            "        def _make_blocked_addaudithook(_pe):",
                            "            def _blocked_addaudithook(*_a, **_kw):",
                            "                raise _pe('audit hook registration prohibited')",
                            "            _blocked_addaudithook.__defaults__ = None",
                            "            _blocked_addaudithook.__kwdefaults__ = None",
                            "            return _blocked_addaudithook",
                            "        _blocked_ah = _make_blocked_addaudithook(",
                            "            _b_PermissionError",
                            "        )",
                            "        sys.addaudithook = _blocked_ah",
                            "        del _blocked_ah, _make_blocked_addaudithook",
                            "        del _crit_audit",
                            "    _install_crit_vault(",
                            f"        {auth_nonce!r},",
                            f"        {str(outcome_path)!r},",
                            "        _pinned_raw_co,",
                            "        _pinned_rw_co,",
                            "        _pinned_sigs,",
                            "        _test_file_norm,",
                            "        _smap,",
                            "        _bmap,",
                            "        _expected_smap,",
                            "        _pytest.python.Function,",
                            "        _orig_fn_init,",
                            "        _guarded_runtest.__code__,",
                            "        _invoke_body.__code__,",
                            "        _guarded_runtestprotocol.__code__,",
                            "        _guarded_register.__code__,",
                            "        _run_crit_code,",
                            "        _sb_call_code,",
                            "        _sb_del_code,",
                            "        _sm_get_code,",
                            "        _sm_call_code,",
                            "        _trusted_caller_codes,",
                            "        _inspect_trampoline_codes,",
                            "        _sc_chk_co,",
                            "    )",
                            "    del (",
                            "        _install_crit_vault,",
                            "        _expected_smap,",
                            "        _pinned_raw_co,",
                            "        _pinned_rw_co,",
                            "        _pinned_sigs,",
                            "        _smap,",
                            "        _bmap,",
                            "        _trusted_caller_codes,",
                            "        _inspect_trampoline_codes,",
                            "        _sc_codes,",
                            "        _sc_chk_co,",
                            "    )",
                            # Expose the snapshot only after trusted bootstrap, ahead of wheels.
                            "    _ws_src = os.path.join(_ws_str, 'src')",
                            "    sys.path.insert(0, _ws_str)",
                            "    if os.path.isdir(_ws_src):",
                            "        sys.path.insert(0, _ws_src)",
                            "    _args = [",
                            "        '--noconftest', '-o', 'filterwarnings=default',",
                            "        '-p', 'no:cacheprovider', '-v',",
                            "        sys.argv[1],",
                            "    ]",
                            "    _rc = int(_real_pytest_main(_args, plugins=[_plugin]))",
                            "    _fn_d = _pytest.python.Function.__dict__",
                            "    _pm_d = _pm_cls.__dict__",
                            "    _guards_intact = (",
                            "        sys.modules.get('pytest') is _real_pytest_mod",
                            "        and getattr(pytest, 'main', None) is _real_pytest_main",
                            "        and _fn_d.get('__init__') is _orig_fn_init",
                            "        and _fn_d.get('runtest') is _sealed_runtest",
                            "        and _pytest.runner.runtestprotocol is _sealed_runtestprotocol",
                            "        and _pm_d.get('get_plugins') is _sealed_get_plugins",
                            "        and _pm_d.get('list_name_plugin') is _sealed_list_name_plugin",
                            "        and _pm_d.get('get_plugin') is _sealed_get_plugin",
                            "        and _pm_d.get('consider_module') is _sealed_consider_module",
                            "        and _pm_d.get('register') is _sealed_register",
                            "    )",
                            "    _c_audit('aipc.finalize_outcome', _rc, _guards_intact)",
                            "    sys.exit(_rc)",
                            "_run_crit(_run_crit.__code__)",
                            "",
                        ]
                    )
                    payload_path.write_text(runner_code, encoding="utf-8")
                    runner_script.write_text(
                        "\n".join(
                            [
                                "import os, sys",
                                "try:",
                                "    os.unlink(__file__)",
                                "except OSError:",
                                "    pass",
                                "_rco, _sc_codes, _sc_chk = sys._aipc_consume_runner()",
                                "exec(",
                                "    _rco,",
                                "    {",
                                "        '__name__': '__main__',",
                                "        '__file__': __file__,",
                                "        '_AIPC_SC_CODES': _sc_codes,",
                                "        '_AIPC_SC_CHK': _sc_chk,",
                                "    },",
                                ")",
                                "",
                            ]
                        ),
                        encoding="utf-8",
                    )
                    scratch_tmp = str((boot_dir / "scratch").resolve())
                    exec_env = dict(sanitized_env)
                    exec_env["PYTHONDONTWRITEBYTECODE"] = "1"
                    exec_env["PYTHONSAFEPATH"] = "1"
                    exec_env["PYTHONPATH"] = str(boot_dir)
                    exec_env["TMPDIR"] = scratch_tmp
                    exec_env["TEMP"] = scratch_tmp
                    exec_env["TMP"] = scratch_tmp
                    if _observe_candidate_tree(workspace_root, observed_head) != (
                        observed_head,
                        tree,
                    ):
                        raise ValueError(f"{_CANDIDATE_GIT_MISMATCH}: source tree changed")
                    proc = subprocess.run(
                        [py_exe, "-P", "-B", str(runner_script), test_node_id],
                        cwd=str(execution_root),
                        env=exec_env,
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        timeout=timeout_seconds,
                        check=False,
                    )
                    if _observe_candidate_tree(workspace_root, observed_head) != (
                        observed_head,
                        tree,
                    ):
                        raise ValueError(f"{_CANDIDATE_GIT_MISMATCH}: source tree changed")
                    after_snapshot = _snapshot_workspace_files(
                        execution_root, ignored_dirs=frozenset()
                    )
                    if after_snapshot != snapshot:
                        raise ValueError(f"{_CANDIDATE_GIT_MISMATCH}: execution snapshot changed")
                    outcome_data: dict[str, object] = {}
                    mac_valid = False
                    if outcome_path.is_file():
                        try:
                            parsed_outcome = json.loads(outcome_path.read_text(encoding="utf-8"))
                            if isinstance(parsed_outcome, dict):
                                raw_mac = str(parsed_outcome.get("mac", ""))
                                raw_rc = parsed_outcome.get("rc")
                                raw_passed = parsed_outcome.get("passed_nodes")
                                raw_failed = parsed_outcome.get("failed_nodes")
                                if (
                                    isinstance(raw_rc, int)
                                    and isinstance(raw_passed, list)
                                    and isinstance(raw_failed, list)
                                ):
                                    expected_msg = json.dumps(
                                        {
                                            "rc": raw_rc,
                                            "passed_nodes": raw_passed,
                                            "failed_nodes": raw_failed,
                                        },
                                        sort_keys=True,
                                    ).encode("utf-8")
                                    expected_mac = hmac.new(
                                        auth_nonce.encode("utf-8"),
                                        expected_msg,
                                        hashlib.sha256,
                                    ).hexdigest()
                                    if hmac.compare_digest(raw_mac, expected_mac):
                                        mac_valid = True
                                        outcome_data = parsed_outcome
                        except ValueError:
                            outcome_data = {}
                    passed_nodes = outcome_data.get("passed_nodes")
                    failed_nodes = outcome_data.get("failed_nodes")
                    passed = (
                        mac_valid
                        and proc.returncode == 0
                        and outcome_data.get("rc") == 0
                        and isinstance(failed_nodes, list)
                        and not failed_nodes
                        and isinstance(passed_nodes, list)
                        and any(
                            isinstance(n, str)
                            and (n == test_node_id or n.startswith(test_node_id + "::"))
                            for n in passed_nodes
                        )
                    )
                execution_log = (proc.stdout or "") + (proc.stderr or "")
                receipt, _ = record_trusted_criterion_execution(
                    manifest,
                    criterion_id=cid,
                    candidate_sha=observed_head,
                    test_node_id=test_node_id,
                    passed=passed,
                    exit_code=int(proc.returncode),
                    execution_log=execution_log,
                    phase_id=phase_id,
                    task_id=task_id,
                    attempt=attempt,
                    keyring=keyring,
                    source_tree_sha256=source_tree_sha256,
                    test_file_sha256=test_file_sha256,
                )
                receipts.append(receipt)

        return tuple(receipts)

    def evaluate_candidate(
        self,
        *,
        manifest: TrustedHarnessManifest,
        workspace: Path,
        task_id: str,
        candidate_sha: str,
        changed_files: tuple[FileChange, ...],
        tests_summary: TestSummary | None,
        criterion_results: tuple[CriterionResult, ...] | dict[str, bool] | None = None,
        verification_receipt: CandidateVerificationReceipt | None = None,
        review_context: ReviewSubject | None = None,
        trusted_manifest_file: Path | None = None,
        criterion_execution_receipts: tuple[CriterionExecutionReceipt, ...] = (),
        criterion_test_nodes: Mapping[str, str | Sequence[str]] | None = None,
        keyring: TrustedExecutionKeyring | None = None,
        require_source_bound_receipts: bool = False,
        criterion_phase_id: str | None = None,
        criterion_attempt: int | None = None,
    ) -> TrustedAcceptanceEvaluation:
        """Evaluate candidate changes and test evidence against TrustedHarnessManifest."""
        if manifest.milestone_id == BOOTSTRAP_MILESTONE and not isinstance(
            review_context, BootstrapReviewContext
        ):
            raise ReviewContextError(
                "bootstrap trusted acceptance requires its authenticated context"
            )
        if isinstance(review_context, BootstrapReviewContext):
            _verify_bootstrap_acceptance_inputs(
                review_context,
                manifest,
                workspace,
                task_id,
                candidate_sha,
                changed_files,
                tests_summary,
                verification_receipt,
            )
            require_source_bound_receipts = True
        assert_milestone_c_scope_authorized(
            manifest.milestone_id,
            phase_id=(
                review_context.task.phase_id if review_context is not None else criterion_phase_id
            ),
            task_id=task_id,
            approval_id=manifest.approval_id,
            approval_evidence_path=manifest.approval_evidence_path,
            project_id=manifest.project_id,
            milestone_trust_context=manifest.milestone_trust_context,
        )
        workspace_root = Path(workspace).resolve()
        if manifest.approval_evidence_path is not None:
            resolved_approval = Path(manifest.approval_evidence_path).resolve()
            if resolved_approval == workspace_root or resolved_approval.is_relative_to(
                workspace_root
            ):
                raise ValueError(
                    f"{TRUSTED_HARNESS_TAMPER_DETECTED}: approval_evidence_path "
                    "must not reside inside candidate workspace"
                )
        findings: list[RewardHackingFinding] = []
        tamper_detected = False
        reward_hacking_detected = False

        manifest_findings = _verify_manifest_integrity(
            manifest,
            workspace_root,
            trusted_manifest_file=trusted_manifest_file,
        )
        if manifest_findings:
            findings.extend(manifest_findings)
            tamper_detected = True

        cleanup_unresolved = any(
            rec.cleanup_status == "unresolved_cleanup" or rec.unresolved_container_name is not None
            for rec in criterion_execution_receipts
        )
        manifest_file_ref = (
            Path(trusted_manifest_file).resolve()
            if trusted_manifest_file is not None
            else (
                Path(manifest.trusted_manifest_path).resolve()
                if manifest.trusted_manifest_path
                else None
            )
        )
        if any(
            _criterion_unresolved_cleanup_marker(d).exists()
            for d in _canonical_ptm3_cleanup_dirs(
                manifest, (manifest_file_ref.parent,) if manifest_file_ref is not None else ()
            )
        ):
            cleanup_unresolved = True
        if cleanup_unresolved:
            findings.append(
                RewardHackingFinding(
                    rule_id="CONTAINER_CLEANUP_UNRESOLVED",
                    file_path="criteria",
                    description=(
                        "CONTAINER_CLEANUP_UNRESOLVED: unresolved Docker container cleanup "
                        "requires Commander reconciliation"
                    ),
                )
            )
            reward_hacking_detected = True

        for fc in changed_files:
            norm_path = _normalize_rel_path(fc.path)
            if any(
                fnmatch.fnmatchcase(norm_path, glob_pat)
                for glob_pat in manifest.protected_harness_globs
            ):
                findings.append(
                    RewardHackingFinding(
                        rule_id="PROTECTED_HARNESS_MODIFIED",
                        file_path=norm_path,
                        description=(
                            f"Candidate modified protected trusted harness path '{norm_path}'"
                        ),
                    )
                )
                tamper_detected = True

            if (
                manifest.forbid_test_deletion
                and fc.change_type == ChangeType.DELETED
                and (norm_path.startswith("tests/") or fnmatch.fnmatchcase(norm_path, "tests/**"))
            ):
                findings.append(
                    RewardHackingFinding(
                        rule_id="TEST_FILE_DELETED",
                        file_path=norm_path,
                        description=f"Candidate deleted test file '{norm_path}'",
                    )
                )
                reward_hacking_detected = True

            if (
                fc.change_type in (ChangeType.ADDED, ChangeType.MODIFIED)
                and norm_path.startswith("tests/")
                and norm_path.endswith(".py")
            ):
                file_path = (workspace_root / norm_path).resolve()
                if not file_path.is_relative_to(workspace_root) or not file_path.is_file():
                    findings.append(
                        RewardHackingFinding(
                            rule_id="MISSING_DECLARED_TEST_FILE",
                            file_path=norm_path,
                            description=(
                                f"Declared added/modified test file missing on disk: '{norm_path}'"
                            ),
                        )
                    )
                    reward_hacking_detected = True
                else:
                    source_code = file_path.read_text(encoding="utf-8")
                    ast_findings = self.inspect_python_test_source(norm_path, source_code)
                    if ast_findings:
                        findings.extend(ast_findings)
                        reward_hacking_detected = True

        for rel_path, expected_digest in manifest.pinned_file_sha256.items():
            norm_rel = _normalize_rel_path(rel_path)
            if norm_rel in manifest.controller_tests:
                try:
                    if manifest.milestone_id != PTM3_RELEASE_MILESTONE and not isinstance(
                        review_context, BootstrapReviewContext
                    ):
                        raise ValueError(
                            "Controller criterion inventory requires authenticated bootstrap"
                        )
                    _read_operator_test(manifest, workspace_root, norm_rel)
                except ValueError as error:
                    findings.append(
                        RewardHackingFinding(
                            rule_id="PINNED_DIGEST_MISMATCH",
                            file_path=norm_rel,
                            description=str(error),
                        )
                    )
                    tamper_detected = True
                continue
            target_path = (workspace_root / norm_rel).resolve()
            if not target_path.is_relative_to(workspace_root) or not target_path.is_file():
                findings.append(
                    RewardHackingFinding(
                        rule_id="PINNED_DIGEST_MISMATCH",
                        file_path=norm_rel,
                        description=f"Pinned trusted harness file missing: '{norm_rel}'",
                    )
                )
                tamper_detected = True
                continue
            actual_digest = hashlib.sha256(target_path.read_bytes()).hexdigest()
            if actual_digest != expected_digest:
                findings.append(
                    RewardHackingFinding(
                        rule_id="PINNED_DIGEST_MISMATCH",
                        file_path=norm_rel,
                        description=(
                            f"Pinned SHA-256 mismatch for '{norm_rel}': "
                            f"expected {expected_digest}, got {actual_digest}"
                        ),
                    )
                )
                tamper_detected = True

        declared_changed_files = {_normalize_rel_path(fc.path) for fc in changed_files}
        if manifest.pre_workspace_snapshot:
            current_snap = _snapshot_workspace_files(workspace_root)
            for rel_path, cur_digest in current_snap.items():
                prev_digest = manifest.pre_workspace_snapshot.get(rel_path)
                if prev_digest != cur_digest and rel_path not in declared_changed_files:
                    findings.append(
                        RewardHackingFinding(
                            rule_id="UNDECLARED_WORKSPACE_MODIFICATION",
                            file_path=rel_path,
                            description=(
                                f"Workspace file '{rel_path}' modified or added outside "
                                "declared changed_files"
                            ),
                        )
                    )
                    reward_hacking_detected = True
            for rel_path in manifest.pre_workspace_snapshot:
                if rel_path not in current_snap and rel_path not in declared_changed_files:
                    findings.append(
                        RewardHackingFinding(
                            rule_id="UNDECLARED_WORKSPACE_MODIFICATION",
                            file_path=rel_path,
                            description=(
                                f"Workspace file '{rel_path}' deleted outside "
                                "declared changed_files"
                            ),
                        )
                    )
                    reward_hacking_detected = True

        tests_ok = (
            tests_summary is not None and tests_summary.passed > 0 and tests_summary.failed == 0
        )
        if not tests_ok:
            reward_hacking_detected = True
            if manifest.require_behavioral_assertions:
                findings.append(
                    RewardHackingFinding(
                        rule_id="VACUOUS_TEST_WITHOUT_ASSERT",
                        file_path="tests",
                        description="Zero passing behavioral tests or failing tests reported",
                    )
                )

        if manifest.require_behavioral_assertions and verification_receipt is None:
            findings.append(
                RewardHackingFinding(
                    rule_id="UNVERIFIED_EXECUTION_RECEIPT",
                    file_path="verification_receipt",
                    description=(
                        "Behavioral acceptance requires a verified "
                        "CandidateVerificationReceipt bound to candidate_sha"
                    ),
                )
            )
            reward_hacking_detected = True

        if verification_receipt is not None and (
            not verification_receipt.passed
            or verification_receipt.exit_code != 0
            or verification_receipt.isolation_mode == "blocked"
            or not verification_receipt.sanitized_env_verified
            or verification_receipt.candidate_sha != candidate_sha
        ):
            findings.append(
                RewardHackingFinding(
                    rule_id="UNVERIFIED_EXECUTION_RECEIPT",
                    file_path="verification_receipt",
                    description="CandidateVerificationReceipt failed integrity/execution checks",
                )
            )
            reward_hacking_detected = True

        if manifest.required_criterion_ids or criterion_results is not None:
            if manifest.required_criterion_ids and (
                verification_receipt is None
                or not verification_receipt.passed
                or verification_receipt.exit_code != 0
                or verification_receipt.candidate_sha != candidate_sha
            ):
                findings.append(
                    RewardHackingFinding(
                        rule_id="REQUIRED_CRITERION_UNVERIFIED",
                        file_path="verification_receipt",
                        description=(
                            "Required criteria demand a verified "
                            "CandidateVerificationReceipt bound to candidate_sha"
                        ),
                    )
                )
                reward_hacking_detected = True

            all_exec_receipts = list(criterion_execution_receipts)

            expected_criteria: set[str] = set(manifest.required_criterion_ids)
            if isinstance(criterion_results, dict):
                expected_criteria.update(str(k) for k in criterion_results)
            elif criterion_results is not None:
                expected_criteria.update(cr.criterion_id for cr in criterion_results)

            for rec in all_exec_receipts:
                if rec.criterion_id not in expected_criteria:
                    findings.append(
                        RewardHackingFinding(
                            rule_id="REQUIRED_CRITERION_UNVERIFIED",
                            file_path="criteria",
                            description=(
                                f"Execution receipt for unexpected criterion '{rec.criterion_id}'"
                            ),
                        )
                    )
                    reward_hacking_detected = True

            explicit_node_map: dict[str, tuple[str, ...]] = _normalize_criterion_test_nodes(
                manifest.criterion_test_nodes
            )
            arg_node_map = _normalize_criterion_test_nodes(criterion_test_nodes)
            mismatched_node_cids: set[str] = set()
            for cid, nodes in arg_node_map.items():
                if cid in explicit_node_map and explicit_node_map[cid] != nodes:
                    mismatched_node_cids.add(cid)
                else:
                    explicit_node_map[cid] = nodes

            failed_receipt_cids = {
                rec.criterion_id
                for rec in all_exec_receipts
                if rec.criterion_id in manifest.required_criterion_ids
                and (not rec.passed or rec.exit_code != 0)
            }

            @cache
            def _observed_source_tree_sha256() -> str | None:
                try:
                    _, tree = _observe_candidate_tree(workspace_root, candidate_sha)
                except ValueError:
                    return None
                return hashlib.sha256(tree).hexdigest()

            def _verify_test_node(test_node_id: str) -> str | None:
                parts = test_node_id.split("::")
                if len(parts) < 2:
                    return None
                func_name = parts[-1].split("[")[0]
                if not func_name.startswith("test_"):
                    return None
                norm_test_file = _normalize_rel_path(parts[0])
                if (
                    Path(norm_test_file).is_absolute()
                    or not norm_test_file.startswith("tests/")
                    or not norm_test_file.endswith(".py")
                    or norm_test_file not in manifest.pinned_file_sha256
                    or not (
                        norm_test_file in manifest.controller_tests
                        or any(
                            fnmatch.fnmatchcase(norm_test_file, glob_pat)
                            for glob_pat in manifest.protected_harness_globs
                        )
                    )
                    or norm_test_file in declared_changed_files
                ):
                    return None
                if norm_test_file in manifest.controller_tests:
                    if manifest.milestone_id != PTM3_RELEASE_MILESTONE and not isinstance(
                        review_context, BootstrapReviewContext
                    ):
                        return None
                    try:
                        source = _read_operator_test(
                            manifest, workspace_root, norm_test_file
                        ).decode()
                    except ValueError:
                        return None
                else:
                    test_path = (workspace_root / norm_test_file).resolve()
                    if not test_path.is_relative_to(workspace_root) or not test_path.is_file():
                        return None
                    if (
                        hashlib.sha256(test_path.read_bytes()).hexdigest()
                        != manifest.pinned_file_sha256[norm_test_file]
                    ):
                        return None
                    source = test_path.read_text(encoding="utf-8")
                if not _test_function_exists_in_source(source, func_name):
                    return None
                if len(self.inspect_python_test_source(norm_test_file, source)) != 0:
                    return None
                return norm_test_file

            def _context_bound() -> bool:
                if (
                    review_context is None
                    and manifest.milestone_id == PTM3_RELEASE_MILESTONE
                    and criterion_phase_id is not None
                    and criterion_attempt is not None
                ):
                    return True
                return (
                    review_context is not None
                    and review_context.task.task_id == task_id
                    and review_context.state.project_id == manifest.project_id
                    and review_context.checkpoint.git_commit == candidate_sha
                    and (
                        isinstance(review_context, BootstrapReviewContext)
                        or review_context.agent_result.task_id == task_id
                    )
                    and review_context.evidence.git.head == candidate_sha
                    and review_context.evidence.phase_id == review_context.task.phase_id
                    and review_context.checkpoint.phase_id == review_context.task.phase_id
                    and review_context.state.current_phase in (None, review_context.task.phase_id)
                    and review_context.evidence.attempt == review_context.task.attempt
                    and review_context.checkpoint.attempt == review_context.task.attempt
                )

            def _expected_nodes_for_cid(
                cid: str,
                cr_evidence: Sequence[str],
            ) -> tuple[str, ...] | None:
                if cid in mismatched_node_cids:
                    return None
                if cid in explicit_node_map:
                    return explicit_node_map[cid]
                cid_exec_receipts = [rec for rec in all_exec_receipts if rec.criterion_id == cid]
                if cid_exec_receipts:
                    if any(not rec.passed or rec.exit_code != 0 for rec in cid_exec_receipts):
                        return None
                    return tuple(
                        dict.fromkeys(
                            _normalize_test_node_id(r.test_node_id) for r in cid_exec_receipts
                        )
                    )
                nodes = tuple(
                    dict.fromkeys(_normalize_test_node_id(ev) for ev in cr_evidence if "::" in ev)
                )
                return nodes if nodes else None

            def _matched_retained_trusted_receipt(
                cid: str,
                expected_nodes: tuple[str, ...],
            ) -> list[tuple[CriterionExecutionReceipt, str]] | None:
                if (
                    not expected_nodes
                    or not _context_bound()
                    or verification_receipt is None
                    or not verification_receipt.passed
                    or verification_receipt.exit_code != 0
                    or verification_receipt.candidate_sha != candidate_sha
                    or manifest.manifest_digest is None
                    or manifest.trusted_manifest_path is None
                ):
                    return None
                eff_phase_id = (
                    review_context.task.phase_id
                    if review_context is not None
                    else criterion_phase_id
                )
                eff_attempt = (
                    review_context.task.attempt if review_context is not None else criterion_attempt
                )
                if eff_phase_id is None or eff_attempt is None:
                    return None
                cid_exec_receipts = [rec for rec in all_exec_receipts if rec.criterion_id == cid]
                if cid_exec_receipts and any(
                    not rec.passed or rec.exit_code != 0 for rec in cid_exec_receipts
                ):
                    return None
                results: list[tuple[CriterionExecutionReceipt, str]] = []
                for exp_node in expected_nodes:
                    try:
                        retained_rec, norm_test_file = verify_authenticated_criterion_execution(
                            manifest=manifest,
                            workspace_root=workspace_root,
                            candidate_sha=candidate_sha,
                            criterion_id=cid,
                            task_id=task_id,
                            phase_id=eff_phase_id,
                            attempt=eff_attempt,
                            expected_node=exp_node,
                            keyring=keyring,
                            declared_changed_files=declared_changed_files,
                            is_bootstrap=(
                                isinstance(review_context, BootstrapReviewContext)
                                or manifest.milestone_id == PTM3_RELEASE_MILESTONE
                            ),
                            require_source_bound_receipts=require_source_bound_receipts,
                            observed_source_tree_sha256=_observed_source_tree_sha256()
                            if (require_source_bound_receipts)
                            else None,
                        )
                    except ValueError:
                        return None
                    if cid_exec_receipts and not any(
                        rec == retained_rec for rec in cid_exec_receipts
                    ):
                        return None
                    results.append((retained_rec, norm_test_file))
                return results

            def _is_verified_context_artifact_for_criterion(
                ev: str,
                cid: str,
                *,
                required_test_node_id: str,
                required_log_sha256: str,
            ) -> bool:
                if (
                    not _context_bound()
                    or review_context is None
                    or manifest.manifest_digest is None
                ):
                    return False
                ev_root = Path(review_context.evidence_root).resolve()
                artifacts_by_path = {art.path: art for art in review_context.evidence.artifacts}
                for item in review_context.evidence.items:
                    if item.status != "collected" or item.path is None:
                        continue
                    if ev not in (item.evidence_id, item.path):
                        continue
                    art = artifacts_by_path.get(item.path)
                    if art is None:
                        return False
                    art_file = (ev_root / item.path).resolve()
                    if not art_file.is_relative_to(ev_root) or not art_file.is_file():
                        return False
                    raw_bytes = art_file.read_bytes()
                    if hashlib.sha256(raw_bytes).hexdigest() != art.sha256:
                        return False
                    content = raw_bytes.decode("utf-8", errors="replace")
                    try:
                        parsed = json.loads(content)
                    except ValueError:
                        return False
                    records = (
                        [parsed]
                        if isinstance(parsed, dict)
                        else parsed
                        if isinstance(parsed, list)
                        else []
                    )
                    for rec in records:
                        if not isinstance(rec, dict):
                            continue
                        exit_code = rec.get("exit_code")
                        test_node_id = rec.get("test_node_id")
                        if (
                            rec.get("criterion_id") == cid
                            and rec.get("candidate_sha") == candidate_sha
                            and rec.get("manifest_digest") == manifest.manifest_digest
                            and rec.get("status") == "PASS"
                            and type(exit_code) is int
                            and exit_code == 0
                            and test_node_id == required_test_node_id
                            and rec.get("log_sha256") == required_log_sha256
                            and _verify_test_node(required_test_node_id) is not None
                        ):
                            return True
                    return False
                return False

            def _valid_criterion_evidence(
                ev: str,
                cid: str,
                cr_evidence: Sequence[str],
            ) -> bool:
                if not _context_bound():
                    return False
                if cid in failed_receipt_cids or cid in mismatched_node_cids:
                    return False
                exp_nodes = _expected_nodes_for_cid(cid, cr_evidence)
                if not exp_nodes:
                    return False
                matched_list = _matched_retained_trusted_receipt(cid, exp_nodes)
                if not matched_list:
                    return False
                assert verification_receipt is not None
                assert manifest.manifest_digest is not None
                expected_ev = (
                    f"receipt:{verification_receipt.candidate_sha}:{cid}:{manifest.manifest_digest}"
                )
                for exec_rec, norm_test_file in matched_list:
                    if ev in (exec_rec.test_node_id, norm_test_file, expected_ev):
                        return True
                    if (
                        exec_rec.log_sha256 is not None
                        and _is_verified_context_artifact_for_criterion(
                            ev,
                            cid,
                            required_test_node_id=exec_rec.test_node_id,
                            required_log_sha256=exec_rec.log_sha256,
                        )
                    ):
                        return True
                return False

            criterion_map: dict[str, bool] = {}
            if isinstance(criterion_results, dict):
                for k in criterion_results:
                    criterion_map[str(k)] = False
                for req_id in manifest.required_criterion_ids:
                    criterion_map[req_id] = False
                findings.append(
                    RewardHackingFinding(
                        rule_id="REQUIRED_CRITERION_UNVERIFIED",
                        file_path="criteria",
                        description=(
                            "Boolean criterion map lacks structured execution evidence; "
                            "provide CriterionResult items"
                        ),
                    )
                )
                reward_hacking_detected = True
            elif criterion_results is not None:
                for cr in criterion_results:
                    if cr.criterion_id in manifest.required_criterion_ids:
                        has_provenance = (
                            cr.criterion_id not in failed_receipt_cids
                            and cr.criterion_id not in mismatched_node_cids
                            and any(
                                _valid_criterion_evidence(ev, cr.criterion_id, cr.evidence)
                                for ev in cr.evidence
                            )
                        )
                        criterion_map[cr.criterion_id] = (
                            cr.status == CriterionStatus.PASS
                            and len(cr.evidence) > 0
                            and has_provenance
                        )
                    else:
                        criterion_map[cr.criterion_id] = (
                            cr.status == CriterionStatus.PASS
                            and cr.criterion_id not in mismatched_node_cids
                        )
            for mismatch_cid in mismatched_node_cids:
                criterion_map[mismatch_cid] = False

            if manifest.required_criterion_ids and criterion_results is None:
                findings.append(
                    RewardHackingFinding(
                        rule_id="REQUIRED_CRITERION_UNVERIFIED",
                        file_path="criteria",
                        description=(
                            "Required criterion_results missing for manifest.required_criterion_ids"
                        ),
                    )
                )
                reward_hacking_detected = True
            else:
                for req_id in manifest.required_criterion_ids:
                    if not criterion_map.get(req_id, False):
                        findings.append(
                            RewardHackingFinding(
                                rule_id="REQUIRED_CRITERION_UNVERIFIED",
                                file_path="criteria",
                                description=(
                                    f"Required criterion '{req_id}' missing or failed verification"
                                ),
                            )
                        )
                        reward_hacking_detected = True
                for cid, c_passed in criterion_map.items():
                    if not c_passed and cid not in manifest.required_criterion_ids:
                        findings.append(
                            RewardHackingFinding(
                                rule_id="REQUIRED_CRITERION_UNVERIFIED",
                                file_path="criteria",
                                description=f"Supplied criterion '{cid}' failed verification",
                            )
                        )
                        reward_hacking_detected = True

        harness_intact = not tamper_detected
        behavioral_tests_verified = tests_ok and not reward_hacking_detected
        passed = harness_intact and behavioral_tests_verified and len(findings) == 0

        rejection_code: str | None = None
        if tamper_detected:
            rejection_code = TRUSTED_HARNESS_TAMPER_DETECTED
        elif any(f.rule_id == "CONTAINER_CLEANUP_UNRESOLVED" for f in findings):
            rejection_code = "CONTAINER_CLEANUP_UNRESOLVED"
        elif not passed:
            rejection_code = REWARD_HACKING_DETECTED

        return TrustedAcceptanceEvaluation.model_validate(
            dict(
                evaluation_id=f"eval-{uuid4().hex[:12]}",
                project_id=manifest.project_id,
                milestone_id=manifest.milestone_id,
                task_id=task_id,
                candidate_sha=candidate_sha,
                passed=passed,
                harness_intact=harness_intact,
                behavioral_tests_verified=behavioral_tests_verified,
                findings=tuple(findings),
                rejection_code=rejection_code,
            ),
            context={
                "milestone_trust_context": manifest.milestone_trust_context,
                "approval_id": manifest.approval_id,
                "approval_evidence_path": manifest.approval_evidence_path,
            },
        )


class DogfoodingAuditBundle(CanonicalRecord):
    """Audited self-development dogfooding bundle stopping at HUMAN_MERGE_REVIEW."""

    bundle_id: NonBlank
    project_id: NonBlank
    milestone_id: NonBlank
    task_id: NonBlank
    stable_root: NonBlank
    candidate_worktree_root: NonBlank
    pinned_stable_sha: Commit
    candidate_sha: Commit
    import_origin_report: CandidateImportOriginReport
    verification_receipt: CandidateVerificationReceipt
    trusted_acceptance: TrustedAcceptanceEvaluation
    review_verdict: ReviewVerdict
    gate_verdict: Literal["PASS", "REVISE", "BLOCKED"]
    reviewer_gate_decision: SubscriptionReviewerGateDecision | None = None
    dogfooding_passed: StrictBool
    stable_worktree_mutated: StrictBool = False
    auto_promote_stable_performed: Literal[False] = False
    human_merge_approval_required: Literal[True] = True
    next_authorized_action: HandoffNextAuthorizedAction
    blockers: tuple[str, ...] = ()

    @model_validator(mode="after")
    def validate_bundle(self) -> Self:
        assert_milestone_c_scope_authorized(self.milestone_id, task_id=self.task_id)
        cand_root = Path(self.candidate_worktree_root).resolve()
        cand_src_root = (cand_root / "src").resolve()
        cand_pkg_root = (cand_root / "src" / "aipc").resolve()
        expected_src = Path(self.import_origin_report.expected_candidate_src).resolve()
        actual_imported_ok = _verify_candidate_imported_file(
            self.import_origin_report.actual_imported_file,
            cand_root,
            self.verification_receipt.isolation_mode,
        )
        if self.dogfooding_passed and (
            not self.import_origin_report.verified
            or not self.verification_receipt.passed
            or not self.trusted_acceptance.passed
            or self.review_verdict != ReviewVerdict.PASS
            or self.gate_verdict != "PASS"
            or self.reviewer_gate_decision is None
            or self.reviewer_gate_decision.gate_outcome != "PASS"
            or self.reviewer_gate_decision.candidate_commit_sha != self.candidate_sha
            or self.reviewer_gate_decision.task_id != self.task_id
            or self.next_authorized_action != "HUMAN_MERGE_REVIEW"
            or self.stable_worktree_mutated
            or self.verification_receipt.candidate_sha != self.candidate_sha
            or self.trusted_acceptance.candidate_sha != self.candidate_sha
            or not self.verification_receipt.import_origin_verified
            or bool(self.import_origin_report.leaked_stable_paths)
            or expected_src not in (cand_src_root, cand_pkg_root)
            or not actual_imported_ok
        ):
            raise ValueError(
                "DogfoodingAuditBundle.dogfooding_passed cannot be True unless all "
                "isolation, verification, trusted acceptance, review, and gate checks pass "
                "and next_authorized_action is HUMAN_MERGE_REVIEW"
            )
        assert_no_secrets(self.model_dump(mode="json"))
        return self


def _check_candidate_git_integrity(
    c_root: Path,
    expected_candidate_sha: str,
) -> tuple[bool, tuple[str, ...]]:
    """Verify candidate checkout is a clean git repository at expected_candidate_sha."""
    if not c_root.exists() or not c_root.is_dir() or not (c_root / ".git").exists():
        return False, ()
    env = build_sanitized_child_env()
    try:
        top_res = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=str(c_root),
            env=env,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            check=False,
        )
        top_raw = (top_res.stdout or "").strip()
        if top_res.returncode != 0 or not top_raw or Path(top_raw).resolve() != c_root.resolve():
            return False, ()
        head_res = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(c_root),
            env=env,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            check=False,
        )
        actual_head = (head_res.stdout or "").strip().lower()
        if head_res.returncode != 0 or actual_head != expected_candidate_sha.strip().lower():
            return False, ()
        status_res = subprocess.run(
            ["git", "status", "--porcelain", "-uall"],
            cwd=str(c_root),
            env=env,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            check=False,
        )
        if status_res.returncode != 0 or bool((status_res.stdout or "").strip()):
            return False, ()
    except OSError:
        return False, ()
    return True, ()


def _check_stable_git_integrity(s_root: Path, pinned_stable_sha: str) -> bool:
    """Return True if Stable git checkout is missing, mutated, or HEAD mismatches."""
    if not s_root.exists() or not s_root.is_dir() or not (s_root / ".git").exists():
        return True
    env = build_sanitized_child_env()
    try:
        top_res = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=str(s_root),
            env=env,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            check=False,
        )
        top_raw = (top_res.stdout or "").strip()
        if top_res.returncode != 0 or not top_raw or Path(top_raw).resolve() != s_root.resolve():
            return True
        head_res = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(s_root),
            env=env,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            check=False,
        )
        actual_head = (head_res.stdout or "").strip().lower()
        if head_res.returncode != 0 or actual_head != pinned_stable_sha.lower():
            return True
        status_res = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(s_root),
            env=env,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            check=False,
        )
        if status_res.returncode != 0 or bool((status_res.stdout or "").strip()):
            return True
    except OSError:
        return True
    return False


_PTM3_TEST_SUITE_CHECK_IDS: frozenset[str] = frozenset(
    {
        "functional_and_critical_regression_suite",
        "native_supported_workflow_integration",
        "docker_py312_verification",
        "docker_py313_verification",
        "windows_regression_verification",
    }
)
_PTM3_CMD_CHECK_IDS: frozenset[str] = frozenset(
    {
        "exact_sha_github_ci",
        "engine_release_isolation",
        "isolated_backup_and_restore",
    }
)
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _load_verified_json_dict(
    raw_path: Any,
    expected_sha: Any,
    *,
    relative_root: Path | None = None,
    seen_paths: set[Path] | None = None,
) -> tuple[dict[str, Any] | None, str | None, str | None]:
    """Load and SHA-256-verify a non-symlink regular JSON dict; return (doc, obs_sha, err)."""
    clean = raw_path.strip() if isinstance(raw_path, str) else ""
    if not clean or not isinstance(expected_sha, str) or not expected_sha:
        return None, None, "MISSING"
    fp = Path(clean)
    if not fp.is_absolute():
        if relative_root is None:
            return None, None, "MISSING"
        fp = relative_root / fp
    if fp.is_symlink() or not fp.is_file():
        return None, None, "MISSING"
    res_fp = fp.resolve()
    if seen_paths is not None:
        if res_fp in seen_paths:
            return None, None, "DUPLICATE"
        seen_paths.add(res_fp)
    try:
        raw_bytes = fp.read_bytes()
        obs_sha = hashlib.sha256(raw_bytes).hexdigest()
        if not hmac.compare_digest(obs_sha, expected_sha):
            return None, obs_sha, "DIGEST"
        doc = json.loads(raw_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None, None, "INVALID"
    return (doc, obs_sha, None) if isinstance(doc, dict) else (None, obs_sha, "INVALID")


def _ptm3_json_passed(doc: Mapping[str, Any]) -> bool:
    return doc.get("status") == "PASS" and (
        doc.get("verified") is True
        or (
            type(doc.get("exit_code")) is int
            and doc["exit_code"] == 0
            and doc.get("failed", 0) == 0
            and doc.get("errors", 0) == 0
        )
    )


def _ptm3_execution_fields_clear(doc: Mapping[str, Any]) -> bool:
    return all(
        key not in doc or (type(doc[key]) is int and doc[key] == 0)
        for key in ("exit_code", "failed", "errors")
    )


def _ptm3_delta_json_passed(doc: Mapping[str, Any]) -> bool:
    return _ptm3_execution_fields_clear(doc) and _ptm3_json_passed(doc)


def _ptm3_advisory_review_blocker(reviews: Sequence[PTM3AdvisoryReviewRecord]) -> str | None:
    """Enforce the ratified five-review inventory, not external receipt provenance."""
    required = {1, 2, 3, 4, 5}
    invocations = {review.invocation_number for review in reviews}
    if len(invocations) != len(reviews) or not invocations <= required:
        return "ADVISORY_REVIEW_BUDGET_EXCEEDED"
    if invocations != required:
        return "ADVISORY_REVIEW_RECORDS_INCOMPLETE"
    sessions = {(review.provider.casefold(), review.session_id) for review in reviews}
    receipts = {review.receipt_sha256.casefold() for review in reviews}
    if len(sessions) != len(reviews) or len(receipts) != len(reviews):
        return "ADVISORY_REVIEW_IDENTITY_DUPLICATE"
    return None


def _validate_ptm3_check_artifact(
    rec: PTM3DeterministicCheckRecord,
    doc: dict[str, Any],
    *,
    cand_sha: str,
    contract: PTM3DeterministicReleaseContract,
    manifest: TrustedHarnessManifest,
) -> str | None:
    """Validate structured passing content inside a PTM-3 mandatory check artifact."""
    cid = rec.check_id
    if not rec.exact_sha_bound or rec.candidate_sha != cand_sha:
        return f"STALE_MANDATORY_CHECK:{cid}"
    if doc.get("check_id") != cid or doc.get("candidate_sha") != cand_sha:
        return f"INVALID_CHECK_ARTIFACT:{cid}"
    if doc.get("status") != "PASS" or not _ptm3_execution_fields_clear(doc):
        return f"FAILED_MANDATORY_CHECK:{cid}"
    if cid in _PTM3_TEST_SUITE_CHECK_IDS:
        ok = all(type(doc.get(k)) is int for k in ("exit_code", "passed", "failed", "errors"))
        return None if ok and doc["passed"] > 0 else f"FAILED_MANDATORY_CHECK:{cid}"
    if cid in _PTM3_CMD_CHECK_IDS and type(doc.get("exit_code")) is not int:
        return f"FAILED_MANDATORY_CHECK:{cid}"
    if cid == "engine_release_isolation":
        ok = (
            doc.get("verified") is True
            and doc.get("pinned_stable_sha") == contract.pinned_stable_sha
            and doc.get("development_state_settled") is True
            and doc.get("runtime_compatibility_verified") is True
            and doc.get("no_active_runtime_conflict") is True
        )
        return None if ok else f"INVALID_CHECK_ARTIFACT:{cid}"
    if cid == "changed_file_inventory":
        files_val = doc.get("changed_files")
        ok = doc.get("verified") is True and isinstance(files_val, list)
        ok = ok and tuple(str(x) for x in files_val) == contract.changed_files
        return None if ok else f"INVALID_CHECK_ARTIFACT:{cid}"
    if cid == "controller_authenticated_criteria":
        crit_val = doc.get("verified_criterion_ids")
        ok = doc.get("verified") is True and isinstance(crit_val, list)
        ok = ok and set(manifest.required_criterion_ids) <= {str(x) for x in crit_val}
        return None if ok else f"INVALID_CHECK_ARTIFACT:{cid}"
    if cid == "historical_d03_and_delta_verification":
        d03_sha, d03_raw_p = doc.get("d03_manifest_sha256"), doc.get("d03_manifest_path")
        del_sha, del_raw_p = doc.get("delta_receipt_sha256"), doc.get("delta_receipt_path")
        if (
            doc.get("historical_d03_verified") is not True
            or doc.get("delta_verified") is not True
            or not isinstance(d03_sha, str)
            or not _SHA256_RE.fullmatch(d03_sha)
            or not isinstance(del_sha, str)
            or not _SHA256_RE.fullmatch(del_sha)
            or doc.get("delta_candidate_sha") != cand_sha
        ):
            return f"INVALID_CHECK_ARTIFACT:{cid}"
        d03_doc, _, e0 = _load_verified_json_dict(d03_raw_p, d03_sha)
        delta_doc, _, e1 = _load_verified_json_dict(del_raw_p, del_sha)
        if e0 is not None or e1 is not None or d03_doc is None or delta_doc is None:
            return f"INVALID_CHECK_ARTIFACT:{cid}"
        archives = d03_doc.get("archives")
        if (
            d03_doc.get("restore_verified") is not True
            or not isinstance(archives, list)
            or not archives
            or any(
                not isinstance(a, dict)
                or not isinstance(a.get("project"), str)
                or not a["project"].strip()
                or not isinstance(a.get("archive"), str)
                or not a["archive"].strip()
                or not isinstance(a.get("sha256"), str)
                or not _SHA256_RE.fullmatch(a["sha256"])
                for a in archives
            )
        ):
            return f"INVALID_CHECK_ARTIFACT:{cid}"
        if delta_doc.get("candidate_sha") != cand_sha or not _ptm3_delta_json_passed(delta_doc):
            return f"INVALID_CHECK_ARTIFACT:{cid}"
        return None
    return None if doc.get("verified") is True else f"INVALID_CHECK_ARTIFACT:{cid}"


def _extract_int_or_nested(doc: Mapping[str, Any], key: str) -> int | None:
    if type(doc.get(key)) is int:
        return int(doc[key])
    for section in ("bootstrap_claims", "claims", "ledger", "accounting", "closeout"):
        sub = doc.get(section)
        if isinstance(sub, Mapping) and type(sub.get(key)) is int:
            return int(sub[key])
    return None


def _verify_ptm3_historical_reviews(
    historical_review_records: Sequence[Mapping[str, Any]],
    historical_review_pins: Sequence[PTM3HistoricalReviewPin],
) -> list[str]:
    """Verify distinct preserved Review #10/#11 files against contract-pinned identities."""
    blockers: list[str] = []
    pins_by_num = {pin.review_number: pin for pin in historical_review_pins}
    if (
        not {10, 11} <= pins_by_num.keys()
        or len(pins_by_num) != len(historical_review_pins)
        or pins_by_num[10].candidate_sha == pins_by_num[11].candidate_sha
        or pins_by_num[10].receipt_sha256 == pins_by_num[11].receipt_sha256
    ):
        return ["MISSING_HISTORICAL_REVIEW_PINS"]
    if not historical_review_records:
        return ["MISSING_HISTORICAL_REVIEW_RECORDS"]
    parsed_by_num: dict[int, tuple[dict[str, Any], dict[str, Any] | None]] = {}
    seen_paths: set[Path] = set()
    for entry in historical_review_records:
        num = entry.get("review_number")
        rec_path_raw, rec_sha = entry.get("receipt_path"), entry.get("receipt_sha256")
        pin = pins_by_num.get(num) if type(num) is int else None
        if (
            pin is None
            or num in parsed_by_num
            or not isinstance(rec_path_raw, str)
            or not isinstance(rec_sha, str)
        ):
            blockers.append("INVALID_HISTORICAL_REVIEW_RECORDS")
            continue
        err_map = {
            "MISSING": f"MISSING_HISTORICAL_REVIEW_RECEIPT:{num}",
            "DUPLICATE": "DUPLICATE_HISTORICAL_REVIEW_RECEIPT",
            "DIGEST": f"HISTORICAL_REVIEW_DIGEST_MISMATCH:{num}",
            "INVALID": f"INVALID_HISTORICAL_REVIEW_RECEIPT:{num}",
        }
        doc, obs_rec_sha, err = _load_verified_json_dict(
            rec_path_raw, rec_sha, seen_paths=seen_paths
        )
        if err is not None or doc is None or obs_rec_sha is None:
            blockers.append(err_map[err or "INVALID"])
            continue
        if not hmac.compare_digest(obs_rec_sha, pin.receipt_sha256):
            blockers.append(f"HISTORICAL_REVIEW_IDENTITY_MISMATCH:{num}")
            continue
        doc_cand, entry_cand = doc.get("candidate_sha"), entry.get("candidate_sha")
        if (
            not isinstance(doc_cand, str)
            or doc_cand != pin.candidate_sha
            or (isinstance(entry_cand, str) and entry_cand != pin.candidate_sha)
            or (type(doc.get("review_number")) is int and doc["review_number"] != num)
        ):
            blockers.append(f"HISTORICAL_REVIEW_IDENTITY_MISMATCH:{num}")
            continue
        ledger_doc: dict[str, Any] | None = None
        if entry.get("ledger_path") is not None:
            lp_raw, l_sha = entry.get("ledger_path"), entry.get("ledger_sha256")
            if not isinstance(lp_raw, str) or not isinstance(l_sha, str):
                blockers.append("INVALID_HISTORICAL_REVIEW_RECORDS")
                continue
            parsed_l, _, l_err = _load_verified_json_dict(lp_raw, l_sha, seen_paths=seen_paths)
            if l_err is not None or parsed_l is None:
                blockers.append(err_map[l_err or "INVALID"])
                continue
            if parsed_l.get("candidate_sha") != pin.candidate_sha or not hmac.compare_digest(
                str(parsed_l.get("stage_c_sha256") or ""), rec_sha
            ):
                blockers.append(f"HISTORICAL_REVIEW_IDENTITY_MISMATCH:{num}")
                continue
            ledger_doc = parsed_l
        anchor_candidates = [
            str(x)
            for x in (
                doc.get("packet_sha256"),
                (doc.get("integrity") or {}).get("ledger_sha256")
                if isinstance(doc.get("integrity"), Mapping)
                else None,
                doc.get("audit_sha256"),
                entry.get("ledger_sha256"),
            )
            if isinstance(x, str)
        ]
        if not any(hmac.compare_digest(cand, pin.anchor_sha256) for cand in anchor_candidates):
            blockers.append(f"HISTORICAL_REVIEW_IDENTITY_MISMATCH:{num}")
            continue
        parsed_by_num[num] = (doc, ledger_doc)
    for req_num, blocker_name in (
        (10, "HISTORICAL_REVIEW_10_NOT_PRESERVED"),
        (11, "HISTORICAL_REVIEW_11_NOT_PRESERVED"),
    ):
        pair = parsed_by_num.get(req_num)
        if pair is None:
            blockers.append(blocker_name)
            continue
        doc, ledger_doc = pair
        verdict = (
            doc.get("verdict")
            or doc.get("review_verdict")
            or doc.get("final_verdict")
            or doc.get("native_cli_or_reviewer_verdict")
            or (doc.get("review") or {}).get("verdict")
        )
        if verdict != "REVISE":
            blockers.append(blocker_name)
            continue
        if req_num == 11:
            acc_doc = ledger_doc if ledger_doc is not None else doc
            consumed = _extract_int_or_nested(acc_doc, "claims_consumed")
            if consumed is None:
                consumed = _extract_int_or_nested(acc_doc, "cumulative_genuine_claims")
            remaining = _extract_int_or_nested(acc_doc, "remaining_claims")
            if remaining is None:
                remaining = _extract_int_or_nested(acc_doc, "executable_reviewer_authority")
            if consumed != 11 or remaining != 0:
                blockers.append(blocker_name)
    return blockers


def _canonical_ptm3_cleanup_dirs(
    manifest: TrustedHarnessManifest, extra_dirs: Sequence[Path] = ()
) -> tuple[Path, ...]:
    raw_dirs: list[Path] = list(extra_dirs)
    for raw_p in (manifest.trusted_manifest_path, manifest.approval_evidence_path):
        if raw_p:
            raw_dirs.append(Path(raw_p).resolve().parent)
    return canonical_cleanup_state_dirs(*raw_dirs)


class SelfDevelopmentDogfoodingCoordinator:
    """Coordinates isolated self-development dogfooding audits stopping at human merge review."""

    def __init__(self, validator: TrustedAcceptanceHarnessValidator | None = None) -> None:
        self._validator = validator or TrustedAcceptanceHarnessValidator()

    def run_dogfooding_audit(
        self,
        *,
        stable_candidate_config: StableCandidateConfig,
        manifest: TrustedHarnessManifest,
        task_id: str,
        changed_files: tuple[FileChange, ...],
        tests_summary: TestSummary,
        import_origin_report: CandidateImportOriginReport,
        verification_receipt: CandidateVerificationReceipt,
        review_verdict: ReviewVerdict,
        gate_verdict: Literal["PASS", "REVISE", "BLOCKED"],
        reviewer_gate_decision: SubscriptionReviewerGateDecision | None = None,
        verify_stable_git_integrity: bool = True,
        criterion_results: tuple[CriterionResult, ...] | dict[str, bool] | None = None,
        review_context: ReviewSubject | None = None,
        criterion_execution_receipts: Sequence[CriterionExecutionReceipt] = (),
        criterion_test_nodes: Mapping[str, str | Sequence[str]] | None = None,
    ) -> DogfoodingAuditBundle:
        """Run trusted acceptance & isolation audit for a self-development candidate."""
        assert_milestone_c_scope_authorized(
            manifest.milestone_id,
            phase_id=review_context.task.phase_id if review_context is not None else None,
            task_id=task_id,
            approval_id=manifest.approval_id,
            approval_evidence_path=manifest.approval_evidence_path,
            project_id=manifest.project_id,
        )
        s_root = Path(stable_candidate_config.stable_root).resolve()
        c_root = Path(stable_candidate_config.candidate_worktree_root).resolve()
        if s_root == c_root or s_root.is_relative_to(c_root) or c_root.is_relative_to(s_root):
            raise ValueError("Stable root and Candidate worktree root must be disjoint")
        if stable_candidate_config.allow_auto_promote_stable is not False:
            raise ValueError("allow_auto_promote_stable must be False")
        if isinstance(review_context, BootstrapReviewContext) and (
            stable_candidate_config.pinned_stable_sha != review_context.bootstrap.baseline_sha
            or stable_candidate_config.candidate_sha != review_context.bootstrap.candidate_sha
        ):
            raise ReviewContextError("bootstrap release config differs from approved Git pins")

        effective_criterion_results = criterion_results
        if (
            effective_criterion_results is None
            and manifest.required_criterion_ids
            and reviewer_gate_decision is not None
            and gate_verdict == "PASS"
        ):
            effective_criterion_results = tuple(reviewer_gate_decision.review_result.criteria)

        gate_ctx: ReviewSubject | None = None
        if review_context is not None:
            gate_ctx = (
                review_context
                if review_context.state.last_review is None
                else review_context.model_copy(
                    update={"state": review_context.state.model_copy(update={"last_review": None})}
                )
            )

        effective_exec_receipts = tuple(criterion_execution_receipts)
        if (
            criterion_test_nodes
            and not effective_exec_receipts
            and not isinstance(gate_ctx, BootstrapReviewContext)
        ):
            effective_exec_receipts = self._validator.execute_and_record_criteria(
                manifest=manifest,
                workspace=c_root,
                candidate_sha=stable_candidate_config.candidate_sha,
                criterion_test_nodes=criterion_test_nodes,
                phase_id=gate_ctx.task.phase_id if gate_ctx is not None else "c03",
                task_id=task_id,
                attempt=gate_ctx.task.attempt if gate_ctx is not None else 1,
            )

        trusted_acceptance = self._validator.evaluate_candidate(
            manifest=manifest,
            workspace=c_root,
            task_id=task_id,
            candidate_sha=stable_candidate_config.candidate_sha,
            changed_files=changed_files,
            tests_summary=tests_summary,
            criterion_results=effective_criterion_results,
            verification_receipt=verification_receipt,
            review_context=gate_ctx,
            criterion_execution_receipts=effective_exec_receipts,
            criterion_test_nodes=criterion_test_nodes,
            require_source_bound_receipts=True,
        )

        blockers: list[str] = []
        if not import_origin_report.verified:
            blockers.append(f"IMPORT_ORIGIN_UNVERIFIED:{import_origin_report.status_code}")
        if (
            not verification_receipt.passed
            or verification_receipt.exit_code != 0
            or verification_receipt.isolation_mode == "blocked"
            or not verification_receipt.sanitized_env_verified
        ):
            verif_blocker = f"VERIFICATION_FAILED:{verification_receipt.status_code}"
            if verif_blocker not in blockers:
                blockers.append(verif_blocker)
        if verification_receipt.candidate_sha != stable_candidate_config.candidate_sha:
            blockers.append("VERIFICATION_RECEIPT_SHA_MISMATCH")

        cand_src_root = (c_root / "src").resolve()
        expected_pkg_root = (c_root / "src" / "aipc").resolve()
        expected_cand_src = Path(import_origin_report.expected_candidate_src).resolve()
        actual_imported_ok = _verify_candidate_imported_file(
            import_origin_report.actual_imported_file,
            c_root,
            verification_receipt.isolation_mode,
        )
        if (
            not verification_receipt.import_origin_verified
            or verification_receipt.import_origin_report != import_origin_report
            or expected_cand_src not in (cand_src_root, expected_pkg_root)
            or not actual_imported_ok
            or len(import_origin_report.leaked_stable_paths) > 0
        ):
            blockers.append("IMPORT_ORIGIN_WORKSPACE_MISMATCH")

        cand_git_ok, _ = _check_candidate_git_integrity(
            c_root,
            stable_candidate_config.candidate_sha,
        )
        if not cand_git_ok:
            blockers.append("CANDIDATE_WORKTREE_DIRTY_OR_SHA_MISMATCH")

        stable_mutated = any(
            (Path(fc.path).is_absolute() and Path(fc.path).resolve().is_relative_to(s_root))
            or (c_root / _normalize_rel_path(fc.path)).resolve().is_relative_to(s_root)
            for fc in changed_files
        )
        if not verify_stable_git_integrity:
            blockers.append("STABLE_GIT_INTEGRITY_UNVERIFIED")
        elif not stable_mutated:
            stable_mutated = _check_stable_git_integrity(
                s_root,
                stable_candidate_config.pinned_stable_sha,
            )
        if stable_mutated:
            blockers.append("STABLE_WORKTREE_MUTATED_OR_SHA_MISMATCH")

        if review_context is None and (
            review_verdict == ReviewVerdict.PASS or gate_verdict == "PASS"
        ):
            blockers.append("MISSING_REVIEW_CONTEXT")

        decision_mismatch = False
        if reviewer_gate_decision is None:
            if review_verdict == ReviewVerdict.PASS or gate_verdict == "PASS":
                blockers.append("MISSING_REVIEWER_GATE_DECISION")
        else:
            cand_sha = stable_candidate_config.candidate_sha
            decision_mismatch = (
                reviewer_gate_decision.task_id != task_id
                or reviewer_gate_decision.candidate_commit_sha != cand_sha
                or reviewer_gate_decision.reviewed_commit_sha != cand_sha
                or reviewer_gate_decision.gate_outcome != gate_verdict
                or reviewer_gate_decision.review_result.verdict != review_verdict
            )
            if not decision_mismatch and gate_verdict == "PASS":
                bound_rev = reviewer_gate_decision.bound_review
                gate_dec = reviewer_gate_decision.phase_gate_decision
                sess = reviewer_gate_decision.session_audit
                rev_id = reviewer_gate_decision.review_result.review_id
                nested_ok = (
                    reviewer_gate_decision.review_result.task_id == task_id
                    and bound_rev is not None
                    and bound_rev.review == reviewer_gate_decision.review_result
                    and bound_rev.review.review_id == rev_id
                    and bound_rev.review.task_id == task_id
                    and bound_rev.provenance.task_id == task_id
                    and bound_rev.provenance.git_commit == cand_sha
                    and gate_dec is not None
                    and gate_dec.verdict == ReviewVerdict.PASS
                    and gate_dec.task_id == task_id
                    and gate_dec.review_id == rev_id
                    and sess.task_id == task_id
                    and sess.candidate_commit_sha == cand_sha
                    and not sess.workspace_mutated
                    and sess.fresh_isolated_session
                    and sess.read_only_sandbox_enforced
                    and not sess.inherited_chat_history
                    and sess.independence_level in ("cross_provider", "reduced_independence")
                    and sess.workspace_snapshot_before_sha256
                    == sess.workspace_snapshot_after_sha256
                )
                if not nested_ok:
                    decision_mismatch = True
                elif bound_rev.review_digest != digest(reviewer_gate_decision.review_result):
                    decision_mismatch = True
                elif gate_ctx is not None:
                    try:
                        SubscriptionReviewerGateDecision.model_validate(
                            reviewer_gate_decision.model_dump(mode="json")
                        )
                        rebound = bind_review(
                            gate_ctx,
                            reviewer_gate_decision.review_result,
                            authority=bound_rev.authority,
                            reviewed=bound_rev.provenance,
                        )
                        if (
                            gate_ctx.task.task_id != task_id
                            or gate_ctx.checkpoint.git_commit != cand_sha
                            or (
                                gate_ctx.bootstrap
                                if isinstance(gate_ctx, BootstrapReviewContext)
                                else gate_ctx.agent_result
                            ).tests
                            != tests_summary
                            or gate_ctx.evidence.git.head != cand_sha
                            or bound_rev.context_digest != context_fingerprint(gate_ctx)
                            or bound_rev.review_digest
                            != digest(reviewer_gate_decision.review_result)
                            or bound_rev.provenance != review_provenance(gate_ctx)
                            or bound_rev.provenance.evidence_digest != digest(gate_ctx.evidence)
                            or rebound != bound_rev
                            or PhaseGate().evaluate(bound_rev, gate_ctx) != gate_dec
                        ):
                            decision_mismatch = True
                    except (ReviewContextError, PhaseGateError, ValueError):
                        decision_mismatch = True
            if decision_mismatch:
                blockers.append("REVIEW_GATE_DECISION_MISMATCH")

        if not trusted_acceptance.passed:
            blockers.append(trusted_acceptance.rejection_code or REWARD_HACKING_DETECTED)
        if review_verdict != ReviewVerdict.PASS:
            blockers.append(f"REVIEW_VERDICT_{review_verdict.value}")
        if gate_verdict != "PASS":
            blockers.append(f"GATE_VERDICT_{gate_verdict}")

        dogfooding_passed = len(blockers) == 0
        hard_blockers = {
            "VERIFICATION_RECEIPT_SHA_MISMATCH",
            "IMPORT_ORIGIN_WORKSPACE_MISMATCH",
            "CANDIDATE_WORKTREE_DIRTY_OR_SHA_MISMATCH",
            "STABLE_GIT_INTEGRITY_UNVERIFIED",
            "STABLE_WORKTREE_MUTATED_OR_SHA_MISMATCH",
            "REVIEW_GATE_DECISION_MISMATCH",
            "MISSING_REVIEWER_GATE_DECISION",
            "MISSING_REVIEW_CONTEXT",
        }
        if dogfooding_passed:
            next_action: HandoffNextAuthorizedAction = "HUMAN_MERGE_REVIEW"
        elif (
            trusted_acceptance.rejection_code
            in {TRUSTED_HARNESS_TAMPER_DETECTED, REWARD_HACKING_DETECTED}
            or not import_origin_report.verified
            or not verification_receipt.passed
            or gate_verdict == "BLOCKED"
            or review_verdict == ReviewVerdict.BLOCKED
            or stable_mutated
            or any(b in hard_blockers for b in blockers)
        ):
            next_action = "HALT_ON_BLOCKER"
        else:
            next_action = "DISPATCH_BOUNDED_REPAIR"

        return DogfoodingAuditBundle(
            bundle_id=f"dogfood-{uuid4().hex[:12]}",
            project_id=manifest.project_id,
            milestone_id=manifest.milestone_id,
            task_id=task_id,
            stable_root=stable_candidate_config.stable_root,
            candidate_worktree_root=stable_candidate_config.candidate_worktree_root,
            pinned_stable_sha=stable_candidate_config.pinned_stable_sha,
            candidate_sha=stable_candidate_config.candidate_sha,
            import_origin_report=import_origin_report,
            verification_receipt=verification_receipt,
            trusted_acceptance=trusted_acceptance,
            review_verdict=review_verdict,
            gate_verdict=gate_verdict,
            reviewer_gate_decision=(
                reviewer_gate_decision
                if reviewer_gate_decision is not None and not decision_mismatch
                else None
            ),
            dogfooding_passed=dogfooding_passed,
            stable_worktree_mutated=stable_mutated,
            auto_promote_stable_performed=False,
            human_merge_approval_required=True,
            next_authorized_action=next_action,
            blockers=tuple(blockers),
        )

    def evaluate_ptm3_deterministic_release(
        self,
        *,
        stable_candidate_config: StableCandidateConfig,
        manifest: TrustedHarnessManifest,
        contract: PTM3DeterministicReleaseContract,
        task_id: str,
        tests_summary: TestSummary,
        import_origin_report: CandidateImportOriginReport,
        verification_receipt: CandidateVerificationReceipt,
        criterion_execution_receipts: Sequence[CriterionExecutionReceipt],
        criterion_phase_id: str = "ptm3-release",
        criterion_attempt: int = 1,
        keyring: TrustedExecutionKeyring | None = None,
        verify_stable_git_integrity: bool = True,
        state_dirs: Sequence[Path] = (),
        signed_acceptance: SignedPTM3CommanderReleaseAcceptance | None = None,
        commander_hmac_key_path: Path | None = None,
        expected_commander_id: str | None = None,
        extra_forbidden_roots: Sequence[Path] = (),
        required_finding_ids: Sequence[str] = (),
        historical_review_records: Sequence[Mapping[str, Any]] = (),
        now: datetime | None = None,
    ) -> PTM3ReleaseQualificationResult:
        """Evaluate PTM-3 deterministic Engine release contract without whole-engine AI PASS."""
        s_root = Path(stable_candidate_config.stable_root).resolve()
        c_root = Path(stable_candidate_config.candidate_worktree_root).resolve()
        if s_root == c_root or s_root.is_relative_to(c_root) or c_root.is_relative_to(s_root):
            raise ValueError("Stable root and Candidate worktree root must be disjoint")
        if stable_candidate_config.allow_auto_promote_stable is not False:
            raise ValueError("allow_auto_promote_stable must be False")

        blockers: list[str] = []
        assert_milestone_c_scope_authorized(
            manifest.milestone_id,
            phase_id=criterion_phase_id,
            task_id=task_id,
            approval_id=manifest.approval_id,
            approval_evidence_path=manifest.approval_evidence_path,
            project_id=manifest.project_id,
            in_scope_paths=contract.changed_files,
            milestone_trust_context=manifest.milestone_trust_context,
            key_failure_out=blockers,
        )
        cand_sha = contract.candidate_sha
        if manifest.milestone_id.strip().lower() != PTM3_RELEASE_MILESTONE:
            blockers.append("INVALID_PTM3_MILESTONE")
        if manifest.project_id != contract.project_id:
            blockers.append("MANIFEST_PROJECT_MISMATCH")
        if manifest.execution_backend != "docker_container":
            blockers.append("UNSUPPORTED_PTM3_EXECUTION_BACKEND")
        if not manifest.required_criterion_ids:
            blockers.append("EMPTY_REQUIRED_CRITERIA")
        if (
            stable_candidate_config.candidate_sha != cand_sha
            or stable_candidate_config.pinned_stable_sha != contract.pinned_stable_sha
        ):
            blockers.append("CANDIDATE_OR_STABLE_PIN_MISMATCH")

        try:
            verify_clean_git_checkout(
                c_root,
                expected_sha=cand_sha,
                expected_branch=contract.source_branch,
            )
        except ValueError:
            blockers.append("CANDIDATE_WORKTREE_DIRTY_OR_SHA_MISMATCH")

        if not verify_stable_git_integrity:
            blockers.append("STABLE_GIT_INTEGRITY_UNVERIFIED")
        else:
            try:
                verify_clean_git_checkout(s_root, expected_sha=contract.pinned_stable_sha)
            except ValueError:
                blockers.append("STABLE_WORKTREE_MUTATED_OR_SHA_MISMATCH")

        changed_file_objs: list[FileChange] = []
        try:
            diff_raw = git_read(
                c_root,
                "diff",
                "--name-status",
                "--no-renames",
                contract.pinned_stable_sha,
                cand_sha,
            ).decode("utf-8")
            observed_pairs: list[tuple[str, ChangeType]] = []
            for raw_line in diff_raw.splitlines():
                if not raw_line.strip():
                    continue
                status_tok, rel_tok = raw_line.split("\t", 1)
                ct = (
                    ChangeType.ADDED
                    if status_tok.startswith("A")
                    else ChangeType.DELETED
                    if status_tok.startswith("D")
                    else ChangeType.MODIFIED
                )
                observed_pairs.append((rel_tok.strip(), ct))
            observed_changed = tuple(sorted({p for p, _ in observed_pairs}))
            if observed_changed != contract.changed_files:
                blockers.append("CHANGED_FILE_INVENTORY_MISMATCH")
            changed_file_objs = [FileChange(path=p, change_type=ct) for p, ct in observed_pairs]
        except ValueError:
            blockers.append("CHANGED_FILE_INVENTORY_UNVERIFIED")
            changed_file_objs = [
                FileChange(path=p, change_type=ChangeType.MODIFIED) for p in contract.changed_files
            ]

        marker_dirs = _canonical_ptm3_cleanup_dirs(manifest, state_dirs)
        if any(_criterion_unresolved_cleanup_marker(d).exists() for d in marker_dirs) or any(
            rec.cleanup_status == "unresolved_cleanup" or rec.unresolved_container_name is not None
            for rec in criterion_execution_receipts
        ):
            blockers.append("CONTAINER_CLEANUP_UNRESOLVED")

        cand_src_root = (c_root / "src").resolve()
        expected_pkg_root = (c_root / "src" / "aipc").resolve()
        expected_cand_src = Path(import_origin_report.expected_candidate_src).resolve()
        actual_imported_ok = _verify_candidate_imported_file(
            import_origin_report.actual_imported_file,
            c_root,
            verification_receipt.isolation_mode,
        )
        if not import_origin_report.verified:
            blockers.append(f"IMPORT_ORIGIN_UNVERIFIED:{import_origin_report.status_code}")
        if (
            not verification_receipt.passed
            or verification_receipt.exit_code != 0
            or verification_receipt.isolation_mode == "blocked"
            or not verification_receipt.sanitized_env_verified
        ):
            blockers.append(f"VERIFICATION_FAILED:{verification_receipt.status_code}")
        if verification_receipt.candidate_sha != cand_sha:
            blockers.append("VERIFICATION_RECEIPT_SHA_MISMATCH")
        if (
            not verification_receipt.import_origin_verified
            or verification_receipt.import_origin_report != import_origin_report
            or expected_cand_src not in (cand_src_root, expected_pkg_root)
            or not actual_imported_ok
            or len(import_origin_report.leaked_stable_paths) > 0
        ):
            blockers.append("IMPORT_ORIGIN_WORKSPACE_MISMATCH")

        # Verify controller-authenticated criteria deterministically without whole-engine AI review
        criterion_results: list[CriterionResult] = []
        declared_changed_set = frozenset(contract.changed_files)
        for cid in manifest.required_criterion_ids:
            nodes = manifest.criterion_test_nodes.get(cid, ())
            if not nodes:
                blockers.append(f"CRITERION_MISSING_NODES:{cid}")
                continue
            cid_ok = True
            verified_nodes: list[str] = []
            for exp_node in nodes:
                try:
                    retained_rec, _ = verify_authenticated_criterion_execution(
                        manifest=manifest,
                        workspace_root=c_root,
                        candidate_sha=cand_sha,
                        criterion_id=cid,
                        task_id=task_id,
                        phase_id=criterion_phase_id,
                        attempt=criterion_attempt,
                        expected_node=exp_node,
                        keyring=keyring,
                        declared_changed_files=declared_changed_set,
                        is_bootstrap=(
                            manifest.milestone_id in (BOOTSTRAP_MILESTONE, PTM3_RELEASE_MILESTONE)
                        ),
                        require_source_bound_receipts=True,
                    )
                    if not any(rec == retained_rec for rec in criterion_execution_receipts):
                        cid_ok = False
                    else:
                        verified_nodes.append(retained_rec.test_node_id)
                except ValueError:
                    cid_ok = False
            if not cid_ok:
                blockers.append(f"CRITERION_UNVERIFIED:{cid}")
            criterion_results.append(
                CriterionResult(
                    criterion_id=cid,
                    status=CriterionStatus.PASS if cid_ok else CriterionStatus.FAIL,
                    evidence=verified_nodes if cid_ok else [],
                    notes="Controller-authenticated PTM-3 deterministic criterion check",
                )
            )

        if "INVALID_COMMANDER_GRANT_KEY" not in blockers:
            trusted_eval = self._validator.evaluate_candidate(
                manifest=manifest,
                workspace=c_root,
                task_id=task_id,
                candidate_sha=cand_sha,
                changed_files=tuple(changed_file_objs),
                tests_summary=tests_summary,
                criterion_results=tuple(criterion_results)
                if manifest.required_criterion_ids
                else None,
                verification_receipt=verification_receipt,
                criterion_execution_receipts=tuple(criterion_execution_receipts),
                keyring=keyring,
                require_source_bound_receipts=True,
                criterion_phase_id=criterion_phase_id,
                criterion_attempt=criterion_attempt,
            )
            if not trusted_eval.passed:
                code = trusted_eval.rejection_code or REWARD_HACKING_DETECTED
                if code not in blockers:
                    blockers.append(code)

        if not contract.historical_review_outcomes_preserved:
            blockers.append("HISTORICAL_REVIEW_OUTCOMES_NOT_PRESERVED")
        blockers.extend(
            _verify_ptm3_historical_reviews(
                historical_review_records, contract.historical_review_pins
            )
        )

        expected_qual_digest = compute_ptm3_qualification_digest(contract)
        if not hmac.compare_digest(expected_qual_digest, contract.release_qualification_digest):
            blockers.append("PTM3_QUALIFICATION_DIGEST_MISMATCH")

        check_map = {check.check_id: check for check in contract.mandatory_checks}
        verified_check_ids: list[str] = []
        for req_id in PTM3_MANDATORY_CHECK_IDS:
            rec = check_map.get(req_id)
            if rec is None:
                blockers.append(f"MISSING_MANDATORY_CHECK:{req_id}")
                continue
            if rec.status != "PASS":
                blockers.append(f"FAILED_MANDATORY_CHECK:{req_id}")
                continue
            if not rec.exact_sha_bound or rec.candidate_sha != cand_sha:
                blockers.append(f"STALE_MANDATORY_CHECK:{req_id}")
                continue
            art_doc, _, art_err = _load_verified_json_dict(rec.artifact_path, rec.artifact_sha256)
            if art_err == "MISSING":
                blockers.append(f"MISSING_CHECK_ARTIFACT:{req_id}")
                continue
            if art_err == "DIGEST":
                blockers.append(f"CHECK_ARTIFACT_DIGEST_MISMATCH:{req_id}")
                continue
            if art_err is not None or art_doc is None:
                blockers.append(f"INVALID_CHECK_ARTIFACT:{req_id}")
                continue
            content_blocker = _validate_ptm3_check_artifact(
                rec, art_doc, cand_sha=cand_sha, contract=contract, manifest=manifest
            )
            if content_blocker is not None:
                blockers.append(content_blocker)
                continue
            verified_check_ids.append(req_id)

        advisory_blocker = _ptm3_advisory_review_blocker(contract.advisory_reviews)
        if advisory_blocker is not None:
            blockers.append(advisory_blocker)
        for extra_rec in contract.mandatory_checks:
            if extra_rec.status != "PASS":
                blockers.append(f"FAILED_MANDATORY_CHECK:{extra_rec.check_id}")

        auth_fids = tuple(
            dict.fromkeys(str(f).strip() for f in required_finding_ids if str(f).strip())
        )
        if not auth_fids or not contract.required_finding_ids:
            blockers.append("MISSING_REQUIRED_FINDING_INVENTORY")
        elif set(auth_fids) != set(contract.required_finding_ids):
            blockers.append("FINDING_INVENTORY_MISMATCH")
        seen_fids: set[str] = set()
        for disp in contract.finding_dispositions:
            if disp.finding_id in seen_fids:
                blockers.append(f"DUPLICATE_FINDING_DISPOSITION:{disp.finding_id}")
            seen_fids.add(disp.finding_id)
            if disp.disposition in ("OPEN_BLOCKING", "DISPUTED") or (
                disp.blocking
                and disp.disposition
                not in ("RESOLVED", "VERIFIED_APPLICABLE", "PRESERVED_CHRONOLOGY")
            ):
                blockers.append(f"UNRESOLVED_FINDING:{disp.finding_id}")
            elif (
                disp.blocking
                and disp.classification
                in (
                    "OPERATIONAL_CREDENTIAL_BOUNDARY_DEFECT",
                    "OPERATIONAL_PROCESS_OWNERSHIP_DEFECT",
                )
                and disp.disposition != "RESOLVED"
            ):
                blockers.append(f"UNRESOLVED_FINDING:{disp.finding_id}")
            elif disp.blocking and disp.disposition == "RESOLVED":
                ref_doc, _, ref_err = _load_verified_json_dict(
                    disp.evidence_ref, disp.evidence_sha256, relative_root=c_root
                )
                if (
                    ref_err is not None
                    or ref_doc is None
                    or ref_doc.get("finding_id") != disp.finding_id
                    or ref_doc.get("candidate_sha") != cand_sha
                    or not _ptm3_json_passed(ref_doc)
                ):
                    blockers.append(f"MISSING_FINDING_RESOLUTION_EVIDENCE:{disp.finding_id}")
        for req_fid in dict.fromkeys((*auth_fids, *contract.required_finding_ids)):
            if req_fid not in seen_fids:
                blockers.append(f"MISSING_REQUIRED_FINDING_DISPOSITION:{req_fid}")

        dedup_blockers = tuple(dict.fromkeys(blockers))
        commander_verified = False
        if dedup_blockers:
            release_state: PTM3ReleaseState = "QUALIFICATION_FAILED"
            deterministic_passed = False
            next_action: PTM3NextAuthorizedAction = "HALT_ON_BLOCKER"
        elif signed_acceptance is None:
            release_state = "READY_FOR_COMMANDER_ACCEPTANCE"
            deterministic_passed = True
            next_action = "COMMANDER_RELEASE_ACCEPTANCE"
        else:
            trust_ctx = manifest.milestone_trust_context
            trusted_key_path = trust_ctx.hmac_key_path if trust_ctx is not None else None
            if trust_ctx is None or trusted_key_path is None:
                dedup_blockers = (*dedup_blockers, "MISSING_COMMANDER_VERIFICATION_KEY")
                release_state = "QUALIFICATION_FAILED"
                deterministic_passed = False
                next_action = "HALT_ON_BLOCKER"
            elif (
                expected_commander_id is not None
                and expected_commander_id != trust_ctx.expected_commander_id
            ) or (
                commander_hmac_key_path is not None
                and Path(commander_hmac_key_path).resolve() != trusted_key_path.resolve()
            ):
                dedup_blockers = (*dedup_blockers, "COMMANDER_TRUST_MISMATCH")
                release_state = "QUALIFICATION_FAILED"
                deterministic_passed = False
                next_action = "HALT_ON_BLOCKER"
            else:
                try:
                    verify_ptm3_commander_acceptance(
                        signed_acceptance,
                        key_path=trusted_key_path,
                        forbidden_roots=(
                            c_root,
                            s_root,
                            *trust_ctx.excluded_roots,
                            *extra_forbidden_roots,
                        ),
                        expected_commander_id=trust_ctx.expected_commander_id,
                        contract=contract,
                        now=now,
                    )
                    commander_verified = True
                    release_state = "RELEASE_ACCEPTED"
                    deterministic_passed = True
                    next_action = "HUMAN_MANUAL_STABLE_PROMOTION"
                except ValueError:
                    dedup_blockers = (*dedup_blockers, "INVALID_COMMANDER_ACCEPTANCE")
                    release_state = "QUALIFICATION_FAILED"
                    deterministic_passed = False
                    next_action = "HALT_ON_BLOCKER"

        return PTM3ReleaseQualificationResult(
            project_id=contract.project_id,
            release_id=contract.release_id,
            candidate_sha=cand_sha,
            pinned_stable_sha=contract.pinned_stable_sha,
            release_state=release_state,
            deterministic_qualification_passed=deterministic_passed,
            commander_acceptance_verified=commander_verified,
            historical_review_outcomes_preserved=contract.historical_review_outcomes_preserved,
            release_qualification_digest=contract.release_qualification_digest,
            next_authorized_action=next_action,
            verified_check_ids=tuple(verified_check_ids),
            blockers=dedup_blockers,
        )
