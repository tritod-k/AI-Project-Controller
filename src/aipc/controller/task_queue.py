"""Deterministic, persistent Phase 24 task queue integrated with Controller and Recovery.

Enforces human-approved milestone boundaries, DAG dependency ordering, unique task and
attempt identities, duplicate/interrupted dispatch protection, recovery-gated resumption,
quota-exhaustion preservation, bounded retries, and secret-free atomic persistence.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sys
import threading
import time
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Self

from pydantic import Field, StrictBool, StrictInt, model_validator

from aipc.controller.errors import ControllerError
from aipc.domain.models import CanonicalRecord, NonBlank
from aipc.hardening.secrets import assert_no_secrets
from aipc.recovery.models import RecoveryAction, RecoveryDecision
from aipc.storage.json_store import load_json, write_json_atomic
from aipc.version.models import Commit, Identifier

if TYPE_CHECKING:
    from aipc.controller.milestone_authorization import (
        ExternalProjectPlan,
        MilestoneAuthorizationTrustContext,
    )
    from aipc.review.governance_policy import PolicyTrustContext

NonEmptyStr = NonBlank
PortableRelativePath = NonBlank

_PROHIBITED_MILESTONE_PREFIXES: tuple[str, ...] = (
    "phase-25",
    "phase_25",
    "phase25",
    "aipc-2.0",
    "aipc-2-",
    "aipc_2_0",
    "aipc2",
    "milestone-d",
    "milestone_d",
    "workstream-d",
    "d01",
    "d02",
    "d03",
)
_STRICTLY_BLOCKED_FUTURE_PREFIXES: tuple[str, ...] = (
    "phase-25",
    "phase_25",
    "phase25",
    "aipc-2.0",
    "aipc-2-",
    "aipc_2_0",
    "aipc2",
)
_STRICTLY_BLOCKED_FUTURE_RE = re.compile(
    r"(?<![a-z0-9])(?:milestone[-_][e-z]|workstream[-_][e-z]|"
    r"aipc[-_.]?2\.?0[-_.]?[e-z]|"
    r"(?!p(?:0[0-9]|1\d|2[0-4])(?![a-z0-9])|r0[1-9](?![a-z0-9]))(?:[e-z]0[1-9]|[e-z][1-9]\d)|"
    r"d0[4-9]|d[1-9]\d|phase[-_]?(?:2[5-9]|[3-9]\d|[1-9]\d{2,}))(?![a-z0-9])"
)


_MILESTONE_C_BASELINE_SHA = "849c86684867487f6f0ad8eb54c603cba240dd34"
_MILESTONE_C5_BASELINE_SHA = "4b0d19e3fd3ee30d06f9731ae90564581204f2be"
_MILESTONE_C6_BASELINE_SHA = "a66d19f2dbf3fe806317472c5599b2e0a381175e"
_MILESTONE_C7_BASELINE_SHA = "f98846e8639b3ab846afe49454a6f79f6b236c36"

_AUTHORIZED_LEGACY_MILESTONE_IDS: frozenset[str] = frozenset(
    {"phase-24", "milestone-a", "milestone-b"}
)
_AUTHORIZED_MILESTONE_C_WORKSTREAMS: frozenset[str] = frozenset({"c01", "c02", "c03"})
_AUTHORIZED_MILESTONE_C5_WORKSTREAMS: frozenset[str] = frozenset({"rg01", "rg02", "rg03", "rg04"})
_AUTHORIZED_MILESTONE_C6_WORKSTREAMS: frozenset[str] = frozenset({"cisl01", "cisl02", "cisl03"})
_AUTHORIZED_MILESTONE_C7_WORKSTREAMS: frozenset[str] = frozenset({"rce01", "rce02", "rce03"})
_AUTHORIZED_MILESTONE_D_WORKSTREAMS: frozenset[str] = frozenset({"d01", "d02", "d03"})
_AUTHORIZED_MILESTONE_C_IDS: frozenset[str] = frozenset({"milestone-c", "aipc-2.0-milestone-c"})
_AUTHORIZED_MILESTONE_C5_IDS: frozenset[str] = frozenset(
    {"milestone-c5", "milestone_c5", "milestone-c.5", "milestone_c.5", "c.5"}
)
_AUTHORIZED_MILESTONE_C6_IDS: frozenset[str] = frozenset(
    {"milestone-c6", "milestone_c6", "milestone-c.6", "milestone_c.6", "c.6"}
)
_AUTHORIZED_MILESTONE_C7_IDS: frozenset[str] = frozenset(
    {"milestone-c7", "milestone_c7", "milestone-c.7", "milestone_c.7", "c.7"}
)
_AUTHORIZED_MILESTONE_D_IDS: frozenset[str] = frozenset(
    {"milestone-d", "milestone_d", "workstream-d", "workstream_d"}
)
_AUTHORIZED_MILESTONE_C_COMPOSITE_PHASES: frozenset[str] = frozenset(
    {"milestone-c-repair", "milestone-c-docs", "milestone-c-hydrogen"}
)
_AUTHORIZED_MILESTONE_C_PHASES: frozenset[str] = frozenset(
    {
        "c01",
        "c02",
        "c03",
        "phase-01",
        "phase-02",
        "phase-03",
        "phase-c01",
        "phase-c02",
        "phase-c03",
        "milestone-c-repair",
        "milestone-c-docs",
        "milestone-c-hydrogen",
    }
)
_MILESTONE_C_PHASE_ALIASES: dict[str, str] = {
    "phase-01": "c01",
    "phase-02": "c02",
    "phase-03": "c03",
}
_MILESTONE_C_TOKEN_RE = re.compile(r"(?<![a-z0-9])(?:milestone[-_]c|workstream[-_]c)(?![0-9.])")
_MILESTONE_C_WORKSTREAM_RE = re.compile(r"(?<![a-z0-9])c0[123](?![0-9])")
_MILESTONE_C5_TOKEN_RE = re.compile(
    r"(?<![a-z0-9])(?:milestone[-_]c\.?5|workstream[-_]c\.?5|c\.5|rg0[1-4])(?![0-9])"
)
_MILESTONE_C6_TOKEN_RE = re.compile(
    r"(?<![a-z0-9])(?:milestone[-_]c\.?6|workstream[-_]c\.?6|c\.6|cisl0[1-3])(?![0-9])"
)
_MILESTONE_C7_TOKEN_RE = re.compile(
    r"(?<![a-z0-9])(?:milestone[-_]c\.?7|workstream[-_]c\.?7|c\.7|rce0[1-3])(?![0-9])"
)
_MILESTONE_D_TOKEN_RE = re.compile(
    r"(?<![a-z0-9])(?:milestone[-_]?d|workstream[-_]?d|d0[1-3])(?![0-9])"
)
_FORBIDDEN_WORKSTREAM_RE = re.compile(
    r"(?<![a-z0-9])(?:c(?:0[4-9]|[1-9]\d)|d(?:0[1-9]|[1-9]\d)|rg(?:00|0[5-9]|[1-9]\d)|"
    r"cisl(?:00|0[4-9]|[1-9]\d)|rce(?:00|0[4-9]|[1-9]\d))(?![0-9])"
)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _is_unapproved_future_scope(text: str) -> bool:
    lowered = text.strip().lower()
    if _STRICTLY_BLOCKED_FUTURE_RE.search(lowered):
        return True
    return any(
        lowered.startswith(prefix) or prefix in lowered for prefix in _PROHIBITED_MILESTONE_PREFIXES
    )


def _is_strictly_blocked_future_scope(text: str) -> bool:
    lowered = text.strip().lower()
    if _STRICTLY_BLOCKED_FUTURE_RE.search(lowered):
        return True
    return any(
        lowered.startswith(prefix) or prefix in lowered
        for prefix in _STRICTLY_BLOCKED_FUTURE_PREFIXES
    )


def _is_milestone_d_scope(text: str) -> bool:
    lowered = text.strip().lower()
    if _is_strictly_blocked_future_scope(lowered):
        return False
    if lowered in _AUTHORIZED_MILESTONE_D_IDS:
        return True
    return bool(_MILESTONE_D_TOKEN_RE.search(lowered))


def _is_milestone_c5_scope(text: str) -> bool:
    lowered = text.strip().lower()
    if lowered in _AUTHORIZED_MILESTONE_C5_IDS:
        return True
    return bool(_MILESTONE_C5_TOKEN_RE.search(lowered))


def _is_milestone_c6_scope(text: str) -> bool:
    lowered = text.strip().lower()
    if lowered in _AUTHORIZED_MILESTONE_C6_IDS:
        return True
    return bool(_MILESTONE_C6_TOKEN_RE.search(lowered))


def _is_milestone_c7_scope(text: str) -> bool:
    lowered = text.strip().lower()
    if lowered in _AUTHORIZED_MILESTONE_C7_IDS:
        return True
    return bool(_MILESTONE_C7_TOKEN_RE.search(lowered))


def _is_milestone_c_scope(text: str) -> bool:
    lowered = text.strip().lower()
    if (
        _is_milestone_c5_scope(lowered)
        or _is_milestone_c6_scope(lowered)
        or _is_milestone_c7_scope(lowered)
    ):
        return False
    if lowered in _AUTHORIZED_MILESTONE_C_IDS:
        return True
    return bool(_MILESTONE_C_TOKEN_RE.search(lowered) or _MILESTONE_C_WORKSTREAM_RE.search(lowered))


def _normalize_c5_milestone_id(milestone_id: str) -> str:
    low = milestone_id.strip().lower()
    if low in _AUTHORIZED_MILESTONE_C5_IDS:
        return "milestone-c5"
    if low in _AUTHORIZED_MILESTONE_C6_IDS:
        return "milestone-c6"
    if low in _AUTHORIZED_MILESTONE_C7_IDS:
        return "milestone-c7"
    return low


def _is_authorized_milestone_identifier(milestone_id: str) -> bool:
    low = milestone_id.strip().lower()
    if _is_strictly_blocked_future_scope(low) and low not in _AUTHORIZED_MILESTONE_C_IDS:
        return False
    return (
        low in _AUTHORIZED_LEGACY_MILESTONE_IDS
        or low in _AUTHORIZED_MILESTONE_C_IDS
        or low in _AUTHORIZED_MILESTONE_C5_IDS
        or low in _AUTHORIZED_MILESTONE_C6_IDS
        or low in _AUTHORIZED_MILESTONE_C7_IDS
        or low in _AUTHORIZED_MILESTONE_D_IDS
    )


def is_external_project_milestone(milestone_id: str) -> bool:
    """Identify candidate external namespaces without conveying execution authority."""
    return (
        re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", milestone_id) is not None
        and not milestone_id.startswith(("milestone-", "workstream-", "phase-"))
        and not _is_authorized_milestone_identifier(milestone_id)
        and not _is_strictly_blocked_future_scope(milestone_id)
        and not _is_milestone_d_scope(milestone_id)
        and not _is_milestone_c_scope(milestone_id)
        and not _is_milestone_c5_scope(milestone_id)
        and not _is_milestone_c6_scope(milestone_id)
        and not _is_milestone_c7_scope(milestone_id)
        and not _FORBIDDEN_WORKSTREAM_RE.search(milestone_id)
    )


class MilestoneAuthorizationEvidence(CanonicalRecord):
    """Persisted human authorization evidence for bounded Milestone C, C.5, C.6, or C.7."""

    approval_id: Identifier
    project_id: Identifier
    milestone_id: Identifier = "milestone-c"
    decision: Literal["APPROVED", "DENIED", "STALE", "EXPIRED", "REVOKED"] = "APPROVED"
    authorized_by: NonEmptyStr = "K.TRITOD"
    baseline_commit_sha: str = _MILESTONE_C_BASELINE_SHA
    authorized_workstreams: tuple[str, ...] = ("c01", "c02", "c03")
    allowed_path_prefixes: tuple[PortableRelativePath, ...] = (
        "src/",
        "tests/",
        "docs/",
        ".agents/",
        "projects/",
        "schemas/",
        "tools/",
    )
    evidence_digest: str | None = None

    @model_validator(mode="after")
    def validate_evidence(self) -> Self:
        milestone_low = self.milestone_id.strip().lower()
        is_c5 = milestone_low in _AUTHORIZED_MILESTONE_C5_IDS
        is_c6 = milestone_low in _AUTHORIZED_MILESTONE_C6_IDS
        is_c7 = milestone_low in _AUTHORIZED_MILESTONE_C7_IDS
        is_c = milestone_low in _AUTHORIZED_MILESTONE_C_IDS and not _is_unapproved_future_scope(
            self.milestone_id
        )
        if not (is_c or is_c5 or is_c6 or is_c7):
            raise ValueError(
                f"milestone_id {self.milestone_id!r} is not an authorized "
                "Milestone C, C.5, C.6, or C.7 identifier"
            )
        if is_c5:
            if "baseline_commit_sha" not in self.model_fields_set:
                object.__setattr__(self, "baseline_commit_sha", _MILESTONE_C5_BASELINE_SHA)
            if "authorized_workstreams" not in self.model_fields_set:
                object.__setattr__(self, "authorized_workstreams", ("rg01", "rg02", "rg03", "rg04"))
            if self.baseline_commit_sha != _MILESTONE_C5_BASELINE_SHA:
                raise ValueError(
                    "Milestone C.5 authorization requires baseline_commit_sha "
                    f"{_MILESTONE_C5_BASELINE_SHA!r}, got {self.baseline_commit_sha!r}"
                )
        elif is_c6:
            if "baseline_commit_sha" not in self.model_fields_set:
                object.__setattr__(self, "baseline_commit_sha", _MILESTONE_C6_BASELINE_SHA)
            if "authorized_workstreams" not in self.model_fields_set:
                object.__setattr__(self, "authorized_workstreams", ("cisl01", "cisl02", "cisl03"))
            if self.baseline_commit_sha != _MILESTONE_C6_BASELINE_SHA:
                raise ValueError(
                    "Milestone C.6 authorization requires baseline_commit_sha "
                    f"{_MILESTONE_C6_BASELINE_SHA!r}, got {self.baseline_commit_sha!r}"
                )
        elif is_c7:
            if "baseline_commit_sha" not in self.model_fields_set:
                object.__setattr__(self, "baseline_commit_sha", _MILESTONE_C7_BASELINE_SHA)
            if "authorized_workstreams" not in self.model_fields_set:
                object.__setattr__(self, "authorized_workstreams", ("rce01", "rce02", "rce03"))
            if self.baseline_commit_sha != _MILESTONE_C7_BASELINE_SHA:
                raise ValueError(
                    "Milestone C.7 authorization requires baseline_commit_sha "
                    f"{_MILESTONE_C7_BASELINE_SHA!r}, got {self.baseline_commit_sha!r}"
                )
        allowed_workstreams = (
            _AUTHORIZED_MILESTONE_C5_WORKSTREAMS
            if is_c5
            else _AUTHORIZED_MILESTONE_C6_WORKSTREAMS
            if is_c6
            else _AUTHORIZED_MILESTONE_C7_WORKSTREAMS
            if is_c7
            else _AUTHORIZED_MILESTONE_C_WORKSTREAMS
        )
        if not self.authorized_workstreams:
            raise ValueError("authorized_workstreams must not be empty")
        if any(w.strip().lower() not in allowed_workstreams for w in self.authorized_workstreams):
            raise ValueError(
                f"authorized_workstreams contains unauthorized entry: {self.authorized_workstreams}"
            )
        payload = json.dumps(
            (
                self.approval_id,
                self.project_id,
                milestone_low,
                self.decision,
                self.authorized_by,
                self.baseline_commit_sha,
                [w.strip().lower() for w in self.authorized_workstreams],
                [p.replace("\\", "/").strip() for p in self.allowed_path_prefixes],
            ),
            sort_keys=True,
            separators=(",", ":"),
        )
        expected = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        if self.evidence_digest is None:
            object.__setattr__(self, "evidence_digest", expected)
        elif self.evidence_digest != expected:
            raise ValueError("MilestoneAuthorizationEvidence digest mismatch")
        assert_no_secrets(self.model_dump(mode="json"))
        return self


def persist_milestone_authorization_evidence(
    path: Path, evidence: MilestoneAuthorizationEvidence
) -> Path:
    """Atomically persist MilestoneAuthorizationEvidence to JSON and return its path."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(target, evidence.model_dump(mode="json"))
    return target


def load_milestone_authorization_evidence(path: Path) -> MilestoneAuthorizationEvidence:
    """Load and validate persisted MilestoneAuthorizationEvidence from disk."""
    target = Path(path)
    if not target.is_file():
        raise ValueError(f"Milestone authorization evidence file not found: {target}")
    try:
        raw = load_json(target)
        assert_no_secrets(raw)
        if isinstance(raw, dict):
            ms_raw = str(raw.get("milestone_id", "")).strip().lower()
            if (
                ms_raw in _AUTHORIZED_MILESTONE_C5_IDS
                or ms_raw in _AUTHORIZED_MILESTONE_C6_IDS
                or ms_raw in _AUTHORIZED_MILESTONE_C7_IDS
            ) and not raw.get("evidence_digest"):
                raise ValueError(
                    "Milestone C.5 / C.6 / C.7 authorization evidence requires a "
                    "persisted evidence_digest"
                )
        return MilestoneAuthorizationEvidence.model_validate(raw)
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"Invalid milestone authorization evidence: {exc}") from exc


def _is_forbidden_phase_token(phase_low: str) -> bool:
    return (
        "milestone-d" in phase_low
        or "milestone_d" in phase_low
        or bool(_FORBIDDEN_WORKSTREAM_RE.search(phase_low))
    )


def _is_phase_in_workstreams(
    phase_low: str,
    workstreams: set[str],
    *,
    is_c5: bool = False,
    is_c6: bool = False,
    is_c7: bool = False,
    is_d: bool = False,
) -> bool:
    if any(
        phase_low == w or phase_low.startswith(f"{w}-") or phase_low.endswith(f"-{w}")
        for w in workstreams
    ):
        return True
    if is_c5 or is_c6 or is_c7 or is_d:
        return False
    mapped = _MILESTONE_C_PHASE_ALIASES.get(phase_low)
    if mapped is not None:
        return mapped in workstreams
    return (
        phase_low in _AUTHORIZED_MILESTONE_C_COMPOSITE_PHASES
        and _AUTHORIZED_MILESTONE_C_WORKSTREAMS.issubset(workstreams)
    )


def verify_milestone_authorization_scope(
    evidence: MilestoneAuthorizationEvidence,
    *,
    project_id: str,
    milestone_id: str,
    phase_id: str,
    in_scope_paths: Sequence[str],
    expected_approval_id: str | None = None,
) -> None:
    """Verify persisted Milestone C, C.5, C.6, or C.7 authorization evidence covers the scope."""
    ev_ms_low = evidence.milestone_id.strip().lower()
    req_ms_low = milestone_id.strip().lower()
    ev_is_c5 = ev_ms_low in _AUTHORIZED_MILESTONE_C5_IDS
    req_is_c5 = _is_milestone_c5_scope(req_ms_low)
    ev_is_c6 = ev_ms_low in _AUTHORIZED_MILESTONE_C6_IDS
    req_is_c6 = _is_milestone_c6_scope(req_ms_low)
    ev_is_c7 = ev_ms_low in _AUTHORIZED_MILESTONE_C7_IDS
    req_is_c7 = _is_milestone_c7_scope(req_ms_low)
    label = (
        "Milestone C.7"
        if (ev_is_c7 or req_is_c7)
        else "Milestone C.6"
        if (ev_is_c6 or req_is_c6)
        else "Milestone C.5"
        if (ev_is_c5 or req_is_c5)
        else "Milestone C"
    )

    if evidence.decision != "APPROVED":
        raise ValueError(f"{label} authorization is not APPROVED (decision={evidence.decision})")
    if expected_approval_id is not None and evidence.approval_id != expected_approval_id:
        raise ValueError(
            f"approval_id mismatch: expected {expected_approval_id!r}, got {evidence.approval_id!r}"
        )
    if evidence.project_id != project_id:
        raise ValueError(
            f"project_id mismatch: expected {project_id!r}, got {evidence.project_id!r}"
        )
    if ev_is_c5 != req_is_c5 or ev_is_c6 != req_is_c6 or ev_is_c7 != req_is_c7:
        raise ValueError(
            f"milestone_id mismatch: expected {milestone_id!r}, got {evidence.milestone_id!r}"
        )
    if ev_is_c5:
        if _normalize_c5_milestone_id(ev_ms_low) != _normalize_c5_milestone_id(req_ms_low):
            raise ValueError(
                f"milestone_id mismatch: expected {milestone_id!r}, got {evidence.milestone_id!r}"
            )
        if evidence.baseline_commit_sha != _MILESTONE_C5_BASELINE_SHA:
            raise ValueError(
                f"Milestone C.5 baseline_commit_sha mismatch: {evidence.baseline_commit_sha!r}"
            )
    elif ev_is_c6:
        if _normalize_c5_milestone_id(ev_ms_low) != _normalize_c5_milestone_id(req_ms_low):
            raise ValueError(
                f"milestone_id mismatch: expected {milestone_id!r}, got {evidence.milestone_id!r}"
            )
        if evidence.baseline_commit_sha != _MILESTONE_C6_BASELINE_SHA:
            raise ValueError(
                f"Milestone C.6 baseline_commit_sha mismatch: {evidence.baseline_commit_sha!r}"
            )
    elif ev_is_c7:
        if _normalize_c5_milestone_id(ev_ms_low) != _normalize_c5_milestone_id(req_ms_low):
            raise ValueError(
                f"milestone_id mismatch: expected {milestone_id!r}, got {evidence.milestone_id!r}"
            )
        if evidence.baseline_commit_sha != _MILESTONE_C7_BASELINE_SHA:
            raise ValueError(
                f"Milestone C.7 baseline_commit_sha mismatch: {evidence.baseline_commit_sha!r}"
            )
    elif ev_ms_low != req_ms_low:
        raise ValueError(
            f"milestone_id mismatch: expected {milestone_id!r}, got {evidence.milestone_id!r}"
        )

    p_low = phase_id.strip().lower()
    allowed_workstreams = {w.strip().lower() for w in evidence.authorized_workstreams}
    if _is_forbidden_phase_token(p_low) or not _is_phase_in_workstreams(
        p_low,
        allowed_workstreams,
        is_c5=ev_is_c5,
        is_c6=ev_is_c6,
        is_c7=ev_is_c7,
    ):
        raise ValueError(f"phase_id {phase_id!r} is outside authorized {label} workstream scope")

    allowed_prefixes = [p.replace("\\", "/").strip() for p in evidence.allowed_path_prefixes]
    for raw_path in in_scope_paths:
        norm = raw_path.replace("\\", "/").strip()
        is_drive_abs = len(norm) >= 2 and norm[1] == ":" and norm[0].isalpha()
        if (
            not norm
            or Path(raw_path).is_absolute()
            or Path(norm).is_absolute()
            or norm.startswith("/")
            or is_drive_abs
            or ".." in norm.split("/")
        ):
            raise ValueError(f"Unsafe or non-relative path in {label} scope: {raw_path!r}")
        if not any(norm.startswith(prefix) for prefix in allowed_prefixes):
            raise ValueError(f"Path {raw_path!r} is outside authorized {label} path prefixes")


def verify_milestone_c_authorization_scope(
    evidence: MilestoneAuthorizationEvidence,
    *,
    project_id: str,
    milestone_id: str,
    phase_id: str,
    in_scope_paths: Sequence[str],
    expected_approval_id: str | None = None,
) -> None:
    """Verify persisted Milestone C authorization evidence covers the requested scope."""
    ev_ms_low = evidence.milestone_id.strip().lower()
    if (
        ev_ms_low in _AUTHORIZED_MILESTONE_C5_IDS
        or ev_ms_low in _AUTHORIZED_MILESTONE_C6_IDS
        or ev_ms_low in _AUTHORIZED_MILESTONE_C7_IDS
        or _is_milestone_c5_scope(milestone_id)
        or _is_milestone_c6_scope(milestone_id)
        or _is_milestone_c7_scope(milestone_id)
    ):
        raise ValueError(
            f"milestone_id {milestone_id!r} is Milestone C.5/C.6/C.7 and "
            "cannot use Milestone C verifier"
        )
    verify_milestone_authorization_scope(
        evidence,
        project_id=project_id,
        milestone_id=milestone_id,
        phase_id=phase_id,
        in_scope_paths=in_scope_paths,
        expected_approval_id=expected_approval_id,
    )


class QueuedTaskStatus(StrEnum):
    PENDING = "PENDING"
    ELIGIBLE = "ELIGIBLE"
    RUNNING = "RUNNING"
    INTERRUPTED = "INTERRUPTED"
    WAITING_PROVIDER = "WAITING_PROVIDER"
    WAITING_HUMAN = "WAITING_HUMAN"
    REPAIR_REQUIRED = "REPAIR_REQUIRED"
    RECONCILIATION_REQUIRED = "RECONCILIATION_REQUIRED"
    COMPLETED = "COMPLETED"
    BLOCKED = "BLOCKED"
    DEFERRED = "DEFERRED"


class ApprovedTaskContract(CanonicalRecord):
    """Human-approved bounded task contract for deterministic queue execution."""

    task_id: Identifier
    phase_id: Identifier
    milestone_id: Identifier
    title: NonEmptyStr
    objective: NonEmptyStr
    depends_on: tuple[Identifier, ...] = ()
    max_attempts: StrictInt = Field(default=3, ge=1, le=10)
    in_scope: tuple[PortableRelativePath, ...] = Field(min_length=1)
    out_of_scope: tuple[PortableRelativePath, ...] = ()
    validation_commands: tuple[NonEmptyStr, ...] = Field(min_length=1)
    require_independent_review: StrictBool = True
    approval_id: Identifier | None = None
    approval_evidence_path: str | None = None

    @model_validator(mode="after")
    def validate_approved_scope(self) -> Self:
        for field_name, val in (
            ("task_id", self.task_id),
            ("phase_id", self.phase_id),
            ("milestone_id", self.milestone_id),
            ("title", self.title),
        ):
            if _is_strictly_blocked_future_scope(val):
                raise ValueError(
                    f"{field_name} references unapproved future roadmap scope: '{val}'"
                )
        if not _is_authorized_milestone_identifier(self.milestone_id) and not (
            is_external_project_milestone(self.milestone_id)
            and self.approval_id
            and self.approval_evidence_path
            and Path(self.approval_evidence_path).is_absolute()
            and self.require_independent_review
        ):
            raise ValueError(
                f"milestone_id {self.milestone_id!r} references unapproved milestone scope"
            )
        is_c5 = any(
            _is_milestone_c5_scope(val) for val in (self.milestone_id, self.phase_id, self.task_id)
        )
        is_c6 = any(
            _is_milestone_c6_scope(val) for val in (self.milestone_id, self.phase_id, self.task_id)
        )
        is_c7 = any(
            _is_milestone_c7_scope(val) for val in (self.milestone_id, self.phase_id, self.task_id)
        )
        is_c = any(
            _is_milestone_c_scope(val) for val in (self.milestone_id, self.phase_id, self.task_id)
        )
        is_d = any(
            _is_milestone_d_scope(val) for val in (self.milestone_id, self.phase_id, self.task_id)
        )
        if is_d:
            if self.milestone_id.strip().lower() not in _AUTHORIZED_MILESTONE_D_IDS:
                raise ValueError(
                    f"milestone_id {self.milestone_id!r} cannot host Milestone D task/phase scope"
                )
            if self.approval_id is None:
                raise ValueError(
                    "Milestone D task contract requires an explicit approval_id "
                    "reference to an external Controller-owned authorization record"
                )
            p_low = self.phase_id.strip().lower()
            if _is_strictly_blocked_future_scope(p_low) or not _is_phase_in_workstreams(
                p_low, set(_AUTHORIZED_MILESTONE_D_WORKSTREAMS), is_d=True
            ):
                raise ValueError(
                    f"phase_id {self.phase_id!r} is outside authorized Milestone D D01-D03 scope"
                )
            if self.approval_evidence_path is None or not self.approval_evidence_path.strip():
                raise ValueError(
                    "Milestone D task contract requires an explicit approval_evidence_path "
                    "to persisted authorization evidence"
                )
            from aipc.controller.milestone_authorization import (
                ControllerMilestoneAuthorizationRecord,
                _authorization_payload,
                _is_phase_allowed,
                _matches_prefix,
                _normalize_milestone_id,
                _normalize_rel_path,
            )

            evidence_path = Path(self.approval_evidence_path.strip())
            if not evidence_path.is_file():
                raise ValueError(
                    f"Milestone authorization evidence file not found: {evidence_path}"
                )
            if evidence_path.suffix.lower() in (".yaml", ".yml"):
                raise ValueError("YAML-only milestone authorization records are prohibited")
            try:
                raw_obj = load_json(evidence_path)
                assert_no_secrets(raw_obj)
                record = ControllerMilestoneAuthorizationRecord.model_validate(
                    _authorization_payload(raw_obj)
                )
            except ValueError:
                raise
            except Exception as exc:
                raise ValueError(f"Invalid Milestone D authorization evidence: {exc}") from exc
            if record.decision != "APPROVED":
                raise ValueError(
                    f"Milestone D authorization is not APPROVED (decision={record.decision})"
                )
            if record.approval_id != self.approval_id:
                raise ValueError(
                    f"approval_id mismatch: expected {self.approval_id!r}, "
                    f"got {record.approval_id!r}"
                )
            if _normalize_milestone_id(record.milestone_id) != _normalize_milestone_id(
                self.milestone_id
            ):
                raise ValueError(
                    f"milestone_id mismatch: expected {self.milestone_id!r}, "
                    f"got {record.milestone_id!r}"
                )
            if not _is_phase_allowed(self.phase_id, record):
                raise ValueError(
                    f"phase_id {self.phase_id!r} is outside authorized Milestone D workstream scope"
                )
            for raw_path in self.in_scope:
                norm = _normalize_rel_path(raw_path, label="in_scope")
                if any(
                    _matches_prefix(norm, out_p)
                    for out_p in record.approved_scope.out_of_scope_paths
                ):
                    raise ValueError(
                        f"Path {raw_path!r} is explicitly out_of_scope in Milestone D authorization"
                    )
                if not any(
                    _matches_prefix(norm, allowed_p)
                    for allowed_p in record.approved_scope.allowed_path_prefixes
                ):
                    raise ValueError(
                        f"Path {raw_path!r} is outside authorized Milestone D path prefixes"
                    )
        elif is_c5:
            if self.milestone_id.strip().lower() not in _AUTHORIZED_MILESTONE_C5_IDS:
                raise ValueError(
                    f"milestone_id {self.milestone_id!r} cannot host Milestone C.5 task/phase scope"
                )
            if self.approval_id is None:
                raise ValueError(
                    "Milestone C.5 task contract requires an explicit approval_id "
                    "reference to persisted authorization evidence"
                )
            p_low = self.phase_id.strip().lower()
            if _is_forbidden_phase_token(p_low) or not _is_phase_in_workstreams(
                p_low, set(_AUTHORIZED_MILESTONE_C5_WORKSTREAMS), is_c5=True
            ):
                raise ValueError(
                    f"phase_id {self.phase_id!r} is outside authorized "
                    "Milestone C.5 RG01-RG04 scope"
                )
            if self.approval_evidence_path is not None:
                evidence = load_milestone_authorization_evidence(Path(self.approval_evidence_path))
                verify_milestone_authorization_scope(
                    evidence,
                    project_id=evidence.project_id,
                    milestone_id=self.milestone_id,
                    phase_id=self.phase_id,
                    in_scope_paths=self.in_scope,
                    expected_approval_id=self.approval_id,
                )
        elif is_c6:
            if self.milestone_id.strip().lower() not in _AUTHORIZED_MILESTONE_C6_IDS:
                raise ValueError(
                    f"milestone_id {self.milestone_id!r} cannot host Milestone C.6 task/phase scope"
                )
            if self.approval_id is None:
                raise ValueError(
                    "Milestone C.6 task contract requires an explicit approval_id "
                    "reference to persisted authorization evidence"
                )
            p_low = self.phase_id.strip().lower()
            if _is_forbidden_phase_token(p_low) or not _is_phase_in_workstreams(
                p_low, set(_AUTHORIZED_MILESTONE_C6_WORKSTREAMS), is_c6=True
            ):
                raise ValueError(
                    f"phase_id {self.phase_id!r} is outside authorized "
                    "Milestone C.6 CISL01-CISL03 scope"
                )
            if self.approval_evidence_path is not None:
                evidence = load_milestone_authorization_evidence(Path(self.approval_evidence_path))
                verify_milestone_authorization_scope(
                    evidence,
                    project_id=evidence.project_id,
                    milestone_id=self.milestone_id,
                    phase_id=self.phase_id,
                    in_scope_paths=self.in_scope,
                    expected_approval_id=self.approval_id,
                )
        elif is_c7:
            if self.milestone_id.strip().lower() not in _AUTHORIZED_MILESTONE_C7_IDS:
                raise ValueError(
                    f"milestone_id {self.milestone_id!r} cannot host Milestone C.7 task/phase scope"
                )
            if self.approval_id is None:
                raise ValueError(
                    "Milestone C.7 task contract requires an explicit approval_id "
                    "reference to persisted authorization evidence"
                )
            p_low = self.phase_id.strip().lower()
            if _is_forbidden_phase_token(p_low) or not _is_phase_in_workstreams(
                p_low, set(_AUTHORIZED_MILESTONE_C7_WORKSTREAMS), is_c7=True
            ):
                raise ValueError(
                    f"phase_id {self.phase_id!r} is outside authorized "
                    "Milestone C.7 RCE01-RCE03 scope"
                )
            if self.approval_evidence_path is None or not self.approval_evidence_path.strip():
                raise ValueError(
                    "Milestone C.7 task contract requires an explicit approval_evidence_path "
                    "to persisted authorization evidence"
                )
            evidence = load_milestone_authorization_evidence(
                Path(self.approval_evidence_path.strip())
            )
            verify_milestone_authorization_scope(
                evidence,
                project_id=evidence.project_id,
                milestone_id=self.milestone_id,
                phase_id=self.phase_id,
                in_scope_paths=self.in_scope,
                expected_approval_id=self.approval_id,
            )
        elif is_c:
            if self.approval_id is None:
                raise ValueError(
                    "Milestone C task contract requires an explicit approval_id "
                    "reference to persisted authorization evidence"
                )
            p_low = self.phase_id.strip().lower()
            if p_low not in _AUTHORIZED_MILESTONE_C_PHASES and not p_low.startswith(
                ("c01-", "c02-", "c03-")
            ):
                raise ValueError(
                    f"phase_id {self.phase_id!r} is outside authorized Milestone C C01-C03 scope"
                )
            if self.approval_evidence_path is not None:
                evidence = load_milestone_authorization_evidence(Path(self.approval_evidence_path))
                verify_milestone_c_authorization_scope(
                    evidence,
                    project_id=evidence.project_id,
                    milestone_id=self.milestone_id,
                    phase_id=self.phase_id,
                    in_scope_paths=self.in_scope,
                    expected_approval_id=self.approval_id,
                )
        if self.task_id in self.depends_on:
            raise ValueError(f"task '{self.task_id}' cannot depend on itself")
        if len(set(self.depends_on)) != len(self.depends_on):
            raise ValueError(f"task '{self.task_id}' has duplicate dependencies")
        overlap = set(self.in_scope) & set(self.out_of_scope)
        if overlap:
            raise ValueError(f"in_scope and out_of_scope overlap: {sorted(overlap)}")
        assert_no_secrets(self.model_dump(mode="json"))
        return self


class TaskAttemptLedger(CanonicalRecord):
    """Durable audit record for a single task execution attempt."""

    attempt: StrictInt = Field(ge=1)
    attempt_id: Identifier
    operation_id: NonEmptyStr | None = None
    reservation_id: NonEmptyStr | None = None
    worker_id: Identifier
    provider: Identifier
    dispatch_stage: Literal[
        "DISPATCHED",
        "VERIFIED",
        "REVIEWED",
        "INTERRUPTED",
        "QUOTA_PAUSED",
        "TERMINAL",
    ]
    candidate_sha: Commit | None = None
    checkpoint_id: Identifier | None = None
    evidence_root: NonEmptyStr | None = None
    review_id: NonEmptyStr | None = None
    review_verdict: Literal["PASS", "REVISE", "BLOCKED", "ERROR", "DEFERRED"] | None = None
    gate_verdict: (
        Literal["PASS", "REVISE", "REVISE_REQUIRED", "BLOCKED", "ERROR", "DEFERRED"] | None
    ) = None
    failure_reason: NonEmptyStr | None = None
    started_at: datetime
    completed_at: datetime | None = None
    worker_receipt_sha256: NonEmptyStr | None = None
    worker_receipt_path: NonEmptyStr | None = None

    @model_validator(mode="after")
    def validate_no_secrets(self) -> Self:
        assert_no_secrets(self.model_dump(mode="json"))
        return self


class QueuedTaskRecord(CanonicalRecord):
    """Persistent state of an approved task inside the deterministic queue."""

    contract: ApprovedTaskContract
    status: QueuedTaskStatus = QueuedTaskStatus.PENDING
    current_attempt: StrictInt = Field(default=0, ge=0)
    active_attempt_id: Identifier | None = None
    operation_id: NonEmptyStr | None = None
    last_candidate_sha: Commit | None = None
    last_evidence_root: NonEmptyStr | None = None
    attempts: tuple[TaskAttemptLedger, ...] = ()
    interruption_reason: NonEmptyStr | None = None
    blocker_reason: NonEmptyStr | None = None
    reconciliation_required: StrictBool = False
    reconciliation_reason: NonEmptyStr | None = None
    recovery_cleared_for_attempt: StrictInt | None = None
    contract_history: tuple[ApprovedTaskContract, ...] = ()
    recovery_authority_sha256: NonEmptyStr | None = None

    @model_validator(mode="after")
    def validate_record_invariants(self) -> Self:
        if len(self.attempts) != self.current_attempt:
            raise ValueError("current_attempt must equal the number of recorded attempts")
        seen_ids: set[str] = set()
        for idx, entry in enumerate(self.attempts, start=1):
            if entry.attempt != idx:
                raise ValueError("attempt numbers must be contiguous starting at 1")
            if entry.attempt_id in seen_ids:
                raise ValueError(f"duplicate attempt_id '{entry.attempt_id}'")
            seen_ids.add(entry.attempt_id)
        if self.status == QueuedTaskStatus.RUNNING and self.active_attempt_id is None:
            raise ValueError("RUNNING task requires active_attempt_id")
        if self.status == QueuedTaskStatus.COMPLETED:
            if not self.attempts or self.attempts[-1].gate_verdict != "PASS":
                raise ValueError("COMPLETED task requires a passing final gate_verdict")
            if self.last_candidate_sha is None or self.last_evidence_root is None:
                raise ValueError("COMPLETED task requires candidate_sha and evidence_root")
        assert_no_secrets(self.model_dump(mode="json"))
        return self


class TaskQueueSnapshot(CanonicalRecord):
    """Atomic persistent snapshot of the Phase 24 automated task queue."""

    schema_version: Literal["1.0"] = "1.0"
    project_id: Identifier
    milestone_id: Identifier
    stop_at_milestone_boundary: Literal[True] = True
    approval_id: Identifier | None = None
    approval_evidence_path: str | None = None
    reconciliation_required: StrictBool = False
    reconciliation_reasons: tuple[NonEmptyStr, ...] = ()
    unresolved_reservation_ids: tuple[NonEmptyStr, ...] = ()
    tasks: tuple[QueuedTaskRecord, ...] = Field(min_length=1)
    updated_at: datetime

    @model_validator(mode="after")
    def validate_queue_graph(self) -> Self:
        external = is_external_project_milestone(self.milestone_id)
        if _is_strictly_blocked_future_scope(self.milestone_id) or not (
            _is_authorized_milestone_identifier(self.milestone_id) or external
        ):
            raise ValueError(
                f"milestone_id '{self.milestone_id}' is outside authorized Phase 24 scope"
            )
        if external and (
            len(self.tasks) != 1
            or not self.approval_id
            or not self.approval_evidence_path
            or self.tasks[0].contract.approval_id != self.approval_id
            or self.tasks[0].contract.approval_evidence_path != self.approval_evidence_path
        ):
            raise ValueError("External Queue must bind one signed task contract")
        task_map: dict[str, ApprovedTaskContract] = {}
        seen_attempt_ids: set[str] = set()
        running_count = 0

        for item in self.tasks:
            cid = item.contract.task_id
            if cid in task_map:
                raise ValueError(f"duplicate task_id '{cid}' in queue")
            if item.contract.milestone_id != self.milestone_id:
                raise ValueError(
                    f"task '{cid}' milestone '{item.contract.milestone_id}' "
                    f"differs from queue milestone '{self.milestone_id}'"
                )
            task_map[cid] = item.contract
            if item.status == QueuedTaskStatus.RUNNING:
                running_count += 1
            for att in item.attempts:
                if att.attempt_id in seen_attempt_ids:
                    raise ValueError(f"duplicate attempt_id '{att.attempt_id}' across queue")
                seen_attempt_ids.add(att.attempt_id)

        if running_count > 1:
            raise ValueError("at most one task may be RUNNING at a time")

        # Validate dependency existence and DAG acyclicity
        for cid, contract in task_map.items():
            for dep in contract.depends_on:
                if dep not in task_map:
                    raise ValueError(f"task '{cid}' depends on unknown task '{dep}'")

        visited: dict[str, int] = {}

        def _visit(node: str) -> None:
            state = visited.get(node, 0)
            if state == 1:
                raise ValueError(f"dependency cycle detected involving task '{node}'")
            if state == 2:
                return
            visited[node] = 1
            for dep in task_map[node].depends_on:
                _visit(dep)
            visited[node] = 2

        for cid in task_map:
            _visit(cid)

        assert_no_secrets(self.model_dump(mode="json"))
        return self


_PROCESS_QUEUE_LEDGER_LOCK = threading.RLock()
_QUEUE_LEDGER_LOCK_STATE = threading.local()


def _resolve_queue_ledger_lock_path(queue: object, ledger: object) -> Path | None:
    for obj in (queue, ledger):
        if obj is None:
            continue
        candidate = getattr(obj, "_path", obj)
        if isinstance(candidate, str) and not candidate.strip():
            continue
        if isinstance(candidate, (Path, str, os.PathLike)):
            return Path(os.fspath(candidate)).resolve().parent / ".queue_ledger_consistency.lock"
    return None


@contextlib.contextmanager
def _acquire_queue_ledger_lock(queue: object, ledger: object) -> Iterator[None]:
    """Serialize queue/ledger dispatch and consistency operations across threads and processes."""
    lock_path = _resolve_queue_ledger_lock_path(queue, ledger)
    with _PROCESS_QUEUE_LEDGER_LOCK:
        if lock_path is None:
            yield
            return
        held_paths: set[Path] | None = getattr(_QUEUE_LEDGER_LOCK_STATE, "held_paths", None)
        if held_paths is None:
            held_paths = set()
            _QUEUE_LEDGER_LOCK_STATE.held_paths = held_paths
        if lock_path in held_paths:
            yield
            return

        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = lock_path.open("a+b")
        locked = False
        try:
            if sys.platform == "win32":
                import msvcrt

                deadline = time.monotonic() + 30.0
                while True:
                    try:
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                        locked = True
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise
                        time.sleep(0.02)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                locked = True
            held_paths.add(lock_path)
            try:
                yield
            finally:
                held_paths.discard(lock_path)
        finally:
            try:
                if locked:
                    if sys.platform == "win32":
                        import msvcrt

                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            finally:
                fh.close()


class PersistentTaskQueue:
    """Deterministic persistent task queue integrated with Controller and Recovery rules."""

    def __init__(
        self,
        queue_path: Path,
        *,
        clock=_utc_now,
        repair_budget_path: Path | None = None,
        policy_trust_context: PolicyTrustContext | None = None,
        milestone_trust_context: MilestoneAuthorizationTrustContext | None = None,
    ) -> None:
        self._path = Path(queue_path).resolve()
        self._clock = clock
        self._repair_budget_path = (
            Path(repair_budget_path).resolve() if repair_budget_path is not None else None
        )
        self._policy_trust_context = policy_trust_context
        self._milestone_trust_context = milestone_trust_context

    @property
    def path(self) -> Path:
        return self._path

    @property
    def repair_budget_path(self) -> Path | None:
        return self._repair_budget_path

    @property
    def policy_trust_context(self) -> PolicyTrustContext | None:
        return self._policy_trust_context

    @property
    def milestone_trust_context(self) -> MilestoneAuthorizationTrustContext | None:
        return self._milestone_trust_context

    def _verify_external_milestone_trust_context(
        self,
        *,
        project_id: str,
        milestone_id: str,
        phase_id: str,
        in_scope_paths: Sequence[str],
        task_id: str | None = None,
        override_trust_ctx: MilestoneAuthorizationTrustContext | None = None,
        candidate_sha: str | None = None,
        expected_approval_id: str | None = None,
    ) -> None:
        from aipc.controller.milestone_authorization import (
            _contains_forbidden_future_e_plus,
            _normalize_milestone_id,
            load_and_verify_milestone_authorization,
            requires_external_milestone_trust,
        )

        for val in (milestone_id, phase_id, task_id):
            if val is not None and (
                _contains_forbidden_future_e_plus(val) or _is_strictly_blocked_future_scope(val)
            ):
                raise ControllerError(
                    f"Milestone/phase {val!r} references strictly blocked future scope"
                )
        if (
            self._milestone_trust_context is not None
            and override_trust_ctx is not None
            and override_trust_ctx != self._milestone_trust_context
        ):
            raise ControllerError("Mismatched MilestoneAuthorizationTrustContext rejected")
        effective_ctx = (
            override_trust_ctx if override_trust_ctx is not None else self._milestone_trust_context
        )
        needs_external_trust = requires_external_milestone_trust(
            milestone_id=milestone_id,
            phase_id=phase_id,
            task_id=task_id,
        )
        if effective_ctx is None:
            if needs_external_trust:
                raise ControllerError(
                    f"External milestone authorization trust context is required for "
                    f"milestone {milestone_id!r} (phase {phase_id!r})"
                )
            return

        try:
            planning = effective_ctx.expected_revision is not None and candidate_sha is None
            verified = load_and_verify_milestone_authorization(
                effective_ctx,
                phase_id=phase_id,
                in_scope_paths=in_scope_paths,
                planned_task_id=task_id if planning else None,
                runtime_task_id=task_id if candidate_sha is not None else None,
                runtime_source_sha=candidate_sha,
            )
            if expected_approval_id is not None and verified.approval_id != expected_approval_id:
                raise ControllerError("Queue approval differs from the signed grant")
            if verified.project_id != project_id:
                raise ControllerError(
                    f"External milestone grant project_id {verified.project_id!r} "
                    f"does not match queue project_id {project_id!r}"
                )
            if _normalize_milestone_id(verified.milestone_id) != _normalize_milestone_id(
                milestone_id
            ):
                raise ControllerError(
                    f"External milestone grant milestone_id {verified.milestone_id!r} "
                    f"does not match queue milestone_id {milestone_id!r}"
                )
        except ControllerError:
            raise
        except Exception as exc:
            raise ControllerError(
                f"External milestone authorization verification failed: {exc}"
            ) from exc

    def _verify_milestone_c_authorization(
        self,
        *,
        project_id: str,
        milestone_id: str,
        contract: ApprovedTaskContract,
        approval_evidence_path: Path | str | None = None,
        snapshot_evidence_path: str | None = None,
        extra_paths: Sequence[str] = (),
    ) -> None:
        if _is_milestone_d_scope(milestone_id) and _is_milestone_d_scope(contract.milestone_id):
            return
        is_c5 = any(
            _is_milestone_c5_scope(val)
            for val in (milestone_id, contract.milestone_id, contract.phase_id, contract.task_id)
        )
        is_c6 = any(
            _is_milestone_c6_scope(val)
            for val in (milestone_id, contract.milestone_id, contract.phase_id, contract.task_id)
        )
        is_c7 = any(
            _is_milestone_c7_scope(val)
            for val in (milestone_id, contract.milestone_id, contract.phase_id, contract.task_id)
        )
        is_c = any(
            _is_milestone_c_scope(val)
            for val in (milestone_id, contract.milestone_id, contract.phase_id, contract.task_id)
        )
        if not (is_c or is_c5 or is_c6 or is_c7):
            return

        default_filename = (
            "milestone_c7_approval.json"
            if is_c7
            else "milestone_c6_approval.json"
            if is_c6
            else "milestone_c5_approval.json"
            if is_c5
            else "milestone_c_approval.json"
        )
        resolved_path = (
            Path(approval_evidence_path)
            if approval_evidence_path is not None
            else Path(contract.approval_evidence_path)
            if contract.approval_evidence_path is not None
            else Path(snapshot_evidence_path)
            if snapshot_evidence_path is not None
            else self._path.parent / default_filename
        )
        try:
            evidence = load_milestone_authorization_evidence(resolved_path)
            verifier = (
                verify_milestone_authorization_scope
                if (is_c5 or is_c6 or is_c7)
                else verify_milestone_c_authorization_scope
            )
            verifier(
                evidence,
                project_id=project_id,
                milestone_id=milestone_id,
                phase_id=contract.phase_id,
                in_scope_paths=(*contract.in_scope, *extra_paths),
                expected_approval_id=contract.approval_id,
            )
        except Exception as exc:
            label = (
                "Milestone C.7"
                if is_c7
                else "Milestone C.6"
                if is_c6
                else "Milestone C.5"
                if is_c5
                else "Milestone C"
            )
            raise ControllerError(f"{label} authorization verification failed: {exc}") from exc

    def initialize(
        self,
        *,
        project_id: str,
        milestone_id: str,
        contracts: tuple[ApprovedTaskContract, ...] | list[ApprovedTaskContract],
        approval_id: str | None = None,
        approval_evidence_path: Path | str | None = None,
        milestone_trust_context: MilestoneAuthorizationTrustContext | None = None,
    ) -> TaskQueueSnapshot:
        """Create and persist a validated milestone task queue from approved contracts."""
        if _is_strictly_blocked_future_scope(milestone_id):
            raise ControllerError(
                f"unapproved milestone '{milestone_id}': Phase 25 / AIPC 2.0 is forbidden"
            )
        external = is_external_project_milestone(milestone_id)
        if not (_is_authorized_milestone_identifier(milestone_id) or external):
            raise ControllerError(
                f"unapproved milestone '{milestone_id}': outside authorized milestone scope"
            )
        if not contracts:
            raise ControllerError("task queue initialization requires at least one task")

        for contract in contracts:
            self._verify_external_milestone_trust_context(
                project_id=project_id,
                milestone_id=milestone_id,
                phase_id=contract.phase_id,
                in_scope_paths=contract.in_scope,
                task_id=contract.task_id,
                override_trust_ctx=milestone_trust_context,
                expected_approval_id=(
                    contract.approval_id if _is_milestone_d_scope(milestone_id) else None
                ),
            )
            self._verify_milestone_c_authorization(
                project_id=project_id,
                milestone_id=milestone_id,
                contract=contract,
                approval_evidence_path=approval_evidence_path,
            )

        records = tuple(QueuedTaskRecord(contract=c) for c in contracts)
        ev_path_str = str(approval_evidence_path) if approval_evidence_path is not None else None
        try:
            snapshot = TaskQueueSnapshot(
                project_id=project_id,
                milestone_id=milestone_id,
                approval_id=approval_id,
                approval_evidence_path=ev_path_str,
                tasks=records,
                updated_at=self._clock(),
            )
        except Exception as exc:
            raise ControllerError(f"invalid task queue contract graph: {exc}") from exc

        snapshot = self._refresh_eligibility(snapshot)
        if external:
            from aipc.controller.plan_runner import verify_external_checkout

            plan = self._verify_external_snapshot(snapshot, milestone_trust_context)
            verify_external_checkout(plan, plan.base_commit_sha)
            with _acquire_queue_ledger_lock(self, self._repair_budget_path):
                if self._path.exists():
                    raise ControllerError("External Queue already exists; replay or reset rejected")
                self._save(snapshot)
        else:
            self._save(snapshot)
        return snapshot

    def _verify_external_snapshot(
        self,
        snapshot: TaskQueueSnapshot,
        trust_context: MilestoneAuthorizationTrustContext | None = None,
    ) -> ExternalProjectPlan:
        from aipc.controller.milestone_authorization import (
            load_and_verify_milestone_authorization,
            require_external_path,
        )
        from aipc.controller.repair_budget import load_policy_trust_context

        auth = trust_context or self._milestone_trust_context
        policy = self._policy_trust_context
        if auth is None or policy is None or policy.milestone_trust_context != auth:
            raise ControllerError("External Queue requires matching authenticated policy and grant")
        contract = snapshot.tasks[0].contract
        grant = load_and_verify_milestone_authorization(
            auth,
            phase_id=contract.phase_id,
            in_scope_paths=contract.in_scope,
            planned_task_id=contract.task_id,
            now=self._clock(),
        )
        plan, limits = grant.external_plan, grant.external_limits
        if plan is None or limits is None:
            raise ControllerError("External Queue requires a verified external project plan")
        queue_path = plan.state_dir / "canonical_queue.json"
        ledger_path = plan.state_dir / "repair_budget_ledger.json"
        require_external_path(queue_path, label="Queue")
        require_external_path(ledger_path, label="Ledger")
        if (
            self.path != queue_path
            or self.repair_budget_path != ledger_path
            or snapshot.project_id != plan.project_id
            or snapshot.milestone_id != plan.milestone_id
            or snapshot.approval_id != grant.approval_id
            or Path(snapshot.approval_evidence_path or "") != grant.record_path
            or contract.title != plan.title
            or contract.objective != plan.objective
            or contract.in_scope != plan.in_scope
            or contract.out_of_scope != plan.out_of_scope
            or contract.validation_commands != plan.validation_commands
            or contract.depends_on
            or contract.max_attempts > 1 + limits.automatic_outer_repairs
            or contract.max_attempts > limits.independent_task_reviews
        ):
            raise ControllerError("External Queue differs from signed plan, scope or runtime")
        load_policy_trust_context(policy)
        return plan

    def load(self) -> TaskQueueSnapshot:
        """Load and validate the persisted task queue snapshot."""
        if not self._path.is_file():
            raise ControllerError(f"task queue file not found: {self._path}")
        try:
            raw = load_json(self._path)
            assert_no_secrets(raw)
            snapshot = TaskQueueSnapshot.model_validate(raw)
            if is_external_project_milestone(snapshot.milestone_id):
                self._verify_external_snapshot(snapshot)
            return snapshot
        except Exception as exc:
            raise ControllerError(f"corrupted or invalid task queue state: {exc}") from exc

    def _save(self, snapshot: TaskQueueSnapshot, *, before_replace=None) -> None:
        payload = snapshot.model_dump(mode="json")
        assert_no_secrets(payload)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(self._path, payload, before_replace=before_replace)

    def _refresh_eligibility(self, snapshot: TaskQueueSnapshot) -> TaskQueueSnapshot:
        status_by_id = {t.contract.task_id: t.status for t in snapshot.tasks}
        updated_tasks: list[QueuedTaskRecord] = []

        for item in snapshot.tasks:
            deps_completed = all(
                status_by_id.get(dep) == QueuedTaskStatus.COMPLETED
                for dep in item.contract.depends_on
            )
            if item.status == QueuedTaskStatus.PENDING and deps_completed:
                updated_tasks.append(item.model_copy(update={"status": QueuedTaskStatus.ELIGIBLE}))
            elif item.status == QueuedTaskStatus.ELIGIBLE and not deps_completed:
                updated_tasks.append(item.model_copy(update={"status": QueuedTaskStatus.PENDING}))
            else:
                updated_tasks.append(item)

        return snapshot.model_copy(
            update={"tasks": tuple(updated_tasks), "updated_at": self._clock()}
        )

    def is_milestone_complete(self) -> bool:
        """Return True if all approved tasks in the milestone are COMPLETED."""
        snap = self.load()
        return all(t.status == QueuedTaskStatus.COMPLETED for t in snap.tasks)

    def next_eligible_task(self) -> QueuedTaskRecord | None:
        """Return the next task eligible for dispatch, or None if blocked/complete.

        Refuses dispatch if a queue-level reconciliation blocker is active, if any task is
        currently RUNNING, INTERRUPTED, WAITING_PROVIDER, WAITING_HUMAN, or
        RECONCILIATION_REQUIRED, or if the milestone boundary has been reached.
        """
        with _acquire_queue_ledger_lock(self, self._repair_budget_path):
            snap = self._refresh_eligibility(self.load())
            self._save(snap)

            if snap.reconciliation_required or snap.unresolved_reservation_ids:
                return None

            if all(t.status == QueuedTaskStatus.COMPLETED for t in snap.tasks):
                return None

            blocking_statuses = {
                QueuedTaskStatus.RUNNING,
                QueuedTaskStatus.INTERRUPTED,
                QueuedTaskStatus.WAITING_PROVIDER,
                QueuedTaskStatus.WAITING_HUMAN,
                QueuedTaskStatus.RECONCILIATION_REQUIRED,
            }
            for item in snap.tasks:
                if item.status in blocking_statuses or item.reconciliation_required:
                    return None

            status_by_id = {t.contract.task_id: t.status for t in snap.tasks}
            for item in snap.tasks:
                if item.status in (QueuedTaskStatus.ELIGIBLE, QueuedTaskStatus.REPAIR_REQUIRED):
                    if all(
                        status_by_id.get(dep) == QueuedTaskStatus.COMPLETED
                        for dep in item.contract.depends_on
                    ):
                        return item
            return None

    def reserve_and_begin_dispatch(
        self,
        task_id: str,
        *,
        ledger: object,
        worker_id: str,
        provider: str,
        operation_id: str,
        attempt_id: str | None = None,
        candidate_sha: str = "0" * 40,
        review_id: str | None = None,
        route: str = "REVIEW_COORDINATOR",
        target_paths: tuple[str, ...] | None = None,
    ) -> tuple[object, QueuedTaskRecord]:
        """Atomically reserve attempt budget and begin task dispatch under one shared lock."""
        with contextlib.ExitStack() as lock_stack:
            lock_stack.enter_context(_acquire_queue_ledger_lock(self, ledger))
            lock_stack.enter_context(_acquire_queue_ledger_lock(None, ledger))

            snap = self._refresh_eligibility(self.load())
            if snap.reconciliation_required or snap.unresolved_reservation_ids:
                raise ControllerError(
                    "RECONCILIATION_REQUIRED: queue-level budget consistency blocker active; "
                    "human reconciliation required before dispatch"
                )
            by_id = {t.contract.task_id: t for t in snap.tasks}
            if task_id not in by_id:
                raise ControllerError(f"unapproved or unknown task_id '{task_id}'")
            for other in snap.tasks:
                if (
                    other.status == QueuedTaskStatus.RECONCILIATION_REQUIRED
                    or other.reconciliation_required
                ):
                    raise ControllerError(
                        "RECONCILIATION_REQUIRED: queue/budget consistency reconciliation "
                        f"required for task '{other.contract.task_id}' before dispatch"
                    )
                if other.status == QueuedTaskStatus.RUNNING:
                    raise ControllerError(
                        f"duplicate dispatch rejected: task '{other.contract.task_id}' is RUNNING"
                    )
                if other.status == QueuedTaskStatus.INTERRUPTED:
                    raise ControllerError(
                        f"interrupted task '{other.contract.task_id}' "
                        "requires Recovery before dispatch"
                    )

            target = by_id[task_id]
            external = is_external_project_milestone(snap.milestone_id)
            if external:
                from aipc.controller.plan_runner import verify_external_checkout
                from aipc.controller.repair_budget import DurableRepairBudgetLedger
                from aipc.recovery.external_timeout import recovery_route

                plan = self._verify_external_snapshot(snap)
                recovering = recovery_route(plan, target, route, operation_id)
                if plan.administrative:
                    from aipc.controller.milestone_authorization import (
                        load_and_verify_milestone_authorization,
                    )
                    from aipc.recovery.administrative import dispatch_guard

                    auth = self._milestone_trust_context
                    dispatch_guard(plan, auth, load_and_verify_milestone_authorization(auth))
                if recovering and (
                    provider
                    != (
                        plan.identity_policy.worker.provider
                        if plan.administrative
                        else plan.timeout_recovery.worker_provider
                    )
                    or worker_id != target.attempts[0].worker_id
                ):
                    raise ControllerError("Recovery actor differs from approval")
                verify_external_checkout(plan, target.last_candidate_sha or plan.base_commit_sha)
                if (
                    type(ledger) is not DurableRepairBudgetLedger
                    or ledger.path != self._repair_budget_path
                    or candidate_sha != plan.base_commit_sha
                    or target.current_attempt >= target.contract.max_attempts
                    or (
                        not recovering
                        and route
                        != ("REVIEW_COORDINATOR" if target.attempts else "INITIAL_WORKER_DISPATCH")
                    )
                    or (
                        not recovering
                        and target.attempts
                        and target.attempts[-1].review_verdict != "REVISE"
                    )
                    or tuple(target_paths or ()) != plan.in_scope
                ):
                    raise ControllerError(
                        "External dispatch differs from signed plan or prior work"
                    )
            if target.status not in (QueuedTaskStatus.ELIGIBLE, QueuedTaskStatus.REPAIR_REQUIRED):
                raise ControllerError(
                    f"task '{task_id}' is not eligible for dispatch (status={target.status})"
                )
            runtime_ctx = self._milestone_trust_context
            strict_runtime = runtime_ctx is not None and runtime_ctx.expected_revision is not None
            if strict_runtime and route == "INITIAL_WORKER_DISPATCH" and target_paths is None:
                target_paths = target.contract.in_scope
            if strict_runtime:
                if (
                    self._policy_trust_context is None
                    or self._policy_trust_context.milestone_trust_context != runtime_ctx
                ):
                    raise ControllerError("Runtime Queue and ledger must share signed authority")
                self._verify_external_milestone_trust_context(
                    project_id=snap.project_id,
                    milestone_id=snap.milestone_id,
                    phase_id=target.contract.phase_id,
                    in_scope_paths=(*target.contract.in_scope, *(target_paths or ())),
                    task_id=target.contract.task_id,
                    candidate_sha=candidate_sha,
                    expected_approval_id=target.contract.approval_id,
                )
            if target.recovery_authority_sha256 is not None:
                if not strict_runtime or self._policy_trust_context is None:
                    raise ControllerError("Recovery dispatch requires its signed runtime authority")
                _, recovery = self._admit_authenticated_recovery_with_plan(
                    ledger=ledger,
                    authority=runtime_ctx,
                    policy_trust_context=self._policy_trust_context,
                )
                binding = recovery.get("dispatch_binding", {})
                if (
                    not isinstance(binding, dict)
                    or binding.get("worker_id") != worker_id
                    or binding.get("provider_id") != provider
                    or recovery.get("dispatch_operation_id") != operation_id
                ):
                    raise ControllerError("Recovery dispatch differs from signed operation/actor")
            next_attempt_num = target.current_attempt + 1
            expected_attempt_id = f"att-{next_attempt_num:02d}-{task_id}"

            clean_op = operation_id.strip() if isinstance(operation_id, str) else ""
            if not clean_op:
                raise ValueError("operation_id must be a non-empty string")
            if attempt_id is not None and (
                not isinstance(attempt_id, str) or attempt_id.strip() != expected_attempt_id
            ):
                raise ValueError(
                    f"attempt_id '{attempt_id}' does not match canonical next "
                    f"attempt_id '{expected_attempt_id}'"
                )

            already_reserved = False
            loaded_policy = None
            if self._policy_trust_context is not None:
                from aipc.controller.repair_budget import load_policy_trust_context

                loaded_policy = load_policy_trust_context(self._policy_trust_context)
            if hasattr(ledger, "load"):
                existing_state = (
                    ledger.load(
                        loaded_policy=loaded_policy, trust_context=self._policy_trust_context
                    )
                    if loaded_policy is not None
                    else ledger.load()
                )
                if existing_state.project_id != snap.project_id:
                    raise ControllerError("Queue and budget ledger belong to different projects")
                if strict_runtime and (existing_state.milestone_id, existing_state.approval_id) != (
                    snap.milestone_id,
                    snap.approval_id,
                ):
                    raise ControllerError("Runtime ledger milestone or approval differs from queue")
                already_reserved = any(
                    r.operation_id == clean_op for r in existing_state.reservations.values()
                )
                if external and (
                    already_reserved
                    or any(r.status == "RESERVED" for r in existing_state.reservations.values())
                ):
                    raise ControllerError(
                        "External dispatch requires reconciliation of prior reservations"
                    )

            ledger_path_raw = getattr(ledger, "_path", None)
            budget_ledger_path = (
                Path(os.fspath(ledger_path_raw)).resolve()
                if isinstance(ledger_path_raw, (Path, str, os.PathLike))
                else None
            )

            reservation = ledger.reserve_attempt_budget(  # type: ignore[attr-defined]
                task_id=task_id,
                operation_id=clean_op,
                attempt_id=expected_attempt_id,
                attempt=next_attempt_num,
                candidate_sha=candidate_sha,
                review_id=review_id,
                route=route,
                target_paths=target_paths,
                **(
                    {"loaded_policy": loaded_policy, "trust_context": self._policy_trust_context}
                    if loaded_policy is not None
                    else {}
                ),
            )
            try:
                dispatched = self.begin_dispatch(
                    task_id,
                    worker_id=worker_id,
                    provider=provider,
                    target_paths=target_paths,
                    operation_id=clean_op,
                    expected_attempt_id=expected_attempt_id,
                    budget_ledger_path=budget_ledger_path,
                    runtime_source_sha=candidate_sha if strict_runtime else None,
                )
            except Exception:
                res_id = getattr(reservation, "reservation_id", None)
                if (
                    not already_reserved
                    and isinstance(res_id, str)
                    and getattr(reservation, "status", None) == "RESERVED"
                    and hasattr(ledger, "release_attempt_budget")
                ):
                    with contextlib.suppress(Exception):
                        ledger.release_attempt_budget(  # type: ignore[attr-defined]
                            reservation_id=res_id,
                            reason="atomic_dispatch_aborted_before_running",
                            **(
                                {
                                    "loaded_policy": loaded_policy,
                                    "trust_context": self._policy_trust_context,
                                }
                                if self._policy_trust_context is not None
                                else {}
                            ),
                        )
                raise
            return reservation, dispatched

    def begin_dispatch(
        self,
        task_id: str,
        *,
        worker_id: str,
        provider: str,
        target_paths: tuple[str, ...] | None = None,
        repair_reservation_id: str | None = None,
        operation_id: str | None = None,
        expected_attempt_id: str | None = None,
        budget_ledger_path: Path | None = None,
        policy_trust_context: PolicyTrustContext | None = None,
        milestone_trust_context: MilestoneAuthorizationTrustContext | None = None,
        runtime_source_sha: str | None = None,
    ) -> QueuedTaskRecord:
        """Record dispatch intent for an eligible task and return the updated record."""
        with contextlib.ExitStack() as lock_stack:
            lock_stack.enter_context(
                _acquire_queue_ledger_lock(self, budget_ledger_path or self._repair_budget_path)
            )
            snap = self._refresh_eligibility(self.load())
            if snap.reconciliation_required or snap.unresolved_reservation_ids:
                raise ControllerError(
                    "RECONCILIATION_REQUIRED: queue-level budget consistency blocker active; "
                    "human reconciliation required before dispatch"
                )
            by_id = {t.contract.task_id: t for t in snap.tasks}
            if task_id not in by_id:
                raise ControllerError(f"unapproved or unknown task_id '{task_id}'")

            for other in snap.tasks:
                if (
                    other.status == QueuedTaskStatus.RECONCILIATION_REQUIRED
                    or other.reconciliation_required
                ):
                    raise ControllerError(
                        "RECONCILIATION_REQUIRED: queue/budget consistency reconciliation "
                        f"required for task '{other.contract.task_id}' before dispatch"
                    )
                if other.status == QueuedTaskStatus.RUNNING:
                    raise ControllerError(
                        f"duplicate dispatch rejected: task '{other.contract.task_id}' is RUNNING"
                    )
                if other.status == QueuedTaskStatus.INTERRUPTED:
                    raise ControllerError(
                        f"interrupted task '{other.contract.task_id}' "
                        "requires Recovery before dispatch"
                    )

            target = by_id[task_id]
            runtime_ctx = milestone_trust_context or self._milestone_trust_context
            before_replace = None
            if is_external_project_milestone(snap.milestone_id):
                from aipc.controller.plan_runner import verify_external_checkout

                plan = self._verify_external_snapshot(snap, runtime_ctx)
                if plan.administrative:
                    from functools import partial

                    from aipc.recovery.administrative import require_current

                    before_replace = partial(
                        require_current, plan, runtime_ctx, before_dispatch=True
                    )
                verify_external_checkout(plan, target.last_candidate_sha or plan.base_commit_sha)
            strict_runtime = runtime_ctx is not None and runtime_ctx.expected_revision is not None
            if strict_runtime and runtime_source_sha is None:
                raise ControllerError("Runtime dispatch requires an observed source SHA")
            if strict_runtime and (
                self._policy_trust_context is None
                or self._policy_trust_context.milestone_trust_context != runtime_ctx
            ):
                raise ControllerError("Runtime Queue and ledger must share signed authority")
            self._verify_external_milestone_trust_context(
                project_id=snap.project_id,
                milestone_id=snap.milestone_id,
                phase_id=target.contract.phase_id,
                in_scope_paths=(*target.contract.in_scope, *(target_paths or ())),
                task_id=target.contract.task_id,
                override_trust_ctx=milestone_trust_context,
                candidate_sha=runtime_source_sha,
                expected_approval_id=target.contract.approval_id if strict_runtime else None,
            )
            self._verify_milestone_c_authorization(
                project_id=snap.project_id,
                milestone_id=snap.milestone_id,
                contract=target.contract,
                snapshot_evidence_path=snap.approval_evidence_path,
                extra_paths=target_paths or (),
            )
            if target.status not in (QueuedTaskStatus.ELIGIBLE, QueuedTaskStatus.REPAIR_REQUIRED):
                raise ControllerError(
                    f"task '{task_id}' is not eligible for dispatch (status={target.status})"
                )

            for dep in target.contract.depends_on:
                if by_id[dep].status != QueuedTaskStatus.COMPLETED:
                    raise ControllerError(f"task '{task_id}' dependency '{dep}' is not COMPLETED")

            norm_target_paths: tuple[str, ...] | None = None
            if target_paths is not None:
                if not target_paths:
                    raise ControllerError("target_paths cannot be empty when specified")
                in_scope = set(target.contract.in_scope)
                out_scope = set(target.contract.out_of_scope)
                normalized_list: list[str] = []
                for rel_path in target_paths:
                    norm = PortableRelativePath(rel_path) if rel_path else ""
                    if norm in out_scope or (in_scope and norm not in in_scope):
                        raise ControllerError(
                            f"out-of-scope target path '{rel_path}' rejected for task '{task_id}'"
                        )
                    if norm not in normalized_list:
                        normalized_list.append(norm)
                norm_target_paths = tuple(normalized_list)

            next_attempt_num = target.current_attempt + 1
            if next_attempt_num > target.contract.max_attempts:
                raise ControllerError(
                    f"task '{task_id}' exceeded max_attempts ({target.contract.max_attempts})"
                )

            attempt_id = f"att-{next_attempt_num:02d}-{task_id}"
            if expected_attempt_id is not None and (
                not isinstance(expected_attempt_id, str)
                or expected_attempt_id.strip() != attempt_id
            ):
                raise ControllerError(
                    f"Cannot dispatch task '{task_id}': expected_attempt_id "
                    f"'{expected_attempt_id}' does not match canonical attempt_id '{attempt_id}'"
                )

            eff_ledger_path: Path | None = (
                Path(budget_ledger_path).resolve()
                if budget_ledger_path is not None
                else self._repair_budget_path
            )
            if eff_ledger_path is None:
                for candidate_name in ("repair_budget_ledger.json", "budget.json"):
                    candidate_path = self._path.parent / candidate_name
                    if candidate_path.is_file():
                        eff_ledger_path = candidate_path.resolve()
                        break

            if (
                self._repair_budget_path is not None
                and budget_ledger_path is not None
                and Path(budget_ledger_path).resolve() != self._repair_budget_path
            ):
                raise ControllerError(
                    "Alternate budget_ledger_path rejected; queue is bound to controller ledger"
                )

            snap_ms_low = snap.milestone_id.strip().lower()
            contract_ms_low = target.contract.milestone_id.strip().lower()
            is_d_milestone = _is_milestone_d_scope(snap.milestone_id) or _is_milestone_d_scope(
                target.contract.milestone_id
            )
            is_c5_milestone = (
                not is_d_milestone
                and snap_ms_low in _AUTHORIZED_MILESTONE_C5_IDS
                and contract_ms_low in _AUTHORIZED_MILESTONE_C5_IDS
            )
            is_c6_milestone = (
                not is_d_milestone
                and snap_ms_low in _AUTHORIZED_MILESTONE_C6_IDS
                and contract_ms_low in _AUTHORIZED_MILESTONE_C6_IDS
            )
            is_c7_milestone = (
                not is_d_milestone
                and snap_ms_low in _AUTHORIZED_MILESTONE_C7_IDS
                and contract_ms_low in _AUTHORIZED_MILESTONE_C7_IDS
            )
            is_verified_legacy_c567 = is_c5_milestone or is_c6_milestone or is_c7_milestone

            uses_d01_op_tracking = any(
                t.operation_id is not None
                or any(att.operation_id is not None for att in t.attempts)
                for t in snap.tasks
            )
            if (
                is_verified_legacy_c567
                and not uses_d01_op_tracking
                and target.status in (QueuedTaskStatus.ELIGIBLE, QueuedTaskStatus.REPAIR_REQUIRED)
                and operation_id is None
                and expected_attempt_id is None
                and eff_ledger_path is not None
                and eff_ledger_path.is_file()
            ):
                lock_stack.enter_context(_acquire_queue_ledger_lock(None, eff_ledger_path))
                from aipc.controller.repair_budget import (
                    DurableRepairBudgetLedger,
                    RepairBudgetError,
                )

                try:
                    probe_budget_state = DurableRepairBudgetLedger(
                        eff_ledger_path, clock=self._clock
                    ).load()
                except RepairBudgetError as exc:
                    raise ControllerError(f"Cannot dispatch task '{task_id}': {exc}") from exc
                uses_d01_op_tracking = any(
                    r.operation_id is not None for r in probe_budget_state.reservations.values()
                )

            is_legacy_c567_initial = (
                is_verified_legacy_c567
                and not uses_d01_op_tracking
                and target.status == QueuedTaskStatus.ELIGIBLE
                and target.current_attempt == 0
                and not target.attempts
                and operation_id is None
                and expected_attempt_id is None
                and (
                    budget_ledger_path is None
                    or (
                        self._repair_budget_path is not None
                        and Path(budget_ledger_path).resolve() == self._repair_budget_path
                    )
                )
            )
            is_legacy_c567_repair = (
                is_verified_legacy_c567
                and not uses_d01_op_tracking
                and target.status == QueuedTaskStatus.REPAIR_REQUIRED
                and operation_id is None
                and expected_attempt_id is None
            )
            is_legacy_c567_prior_eligible = (
                is_verified_legacy_c567
                and target.status == QueuedTaskStatus.ELIGIBLE
                and (target.current_attempt > 0 or bool(target.attempts))
            )
            requires_op_reservation = (
                is_external_project_milestone(snap.milestone_id)
                or is_d_milestone
                or operation_id is not None
                or expected_attempt_id is not None
                or uses_d01_op_tracking
                or is_legacy_c567_prior_eligible
                or (
                    eff_ledger_path is not None
                    and not is_legacy_c567_initial
                    and not is_legacy_c567_repair
                )
            )

            clean_op_id: str | None = None
            op_reservation_id: str | None = None
            if requires_op_reservation:
                if eff_ledger_path is None or not eff_ledger_path.is_file():
                    if budget_ledger_path is not None:
                        raise ControllerError(
                            f"Cannot dispatch task '{task_id}': "
                            f"budget ledger file not found: {eff_ledger_path}"
                        )
                    raise ControllerError(
                        f"Cannot dispatch task '{task_id}': budget ledger is missing or unavailable"
                    )
                if not isinstance(operation_id, str) or not operation_id.strip():
                    raise ControllerError(
                        f"Cannot dispatch task '{task_id}': "
                        "budget-backed dispatch requires a non-blank operation_id"
                    )
                clean_op_id = operation_id.strip()
                lock_stack.enter_context(_acquire_queue_ledger_lock(None, eff_ledger_path))
                from aipc.controller.repair_budget import (
                    DurableRepairBudgetLedger,
                    RepairBudgetError,
                )

                try:
                    policy_trust = self._policy_trust_context if strict_runtime else None
                    budget_state = DurableRepairBudgetLedger(
                        eff_ledger_path, clock=self._clock
                    ).load(trust_context=policy_trust)
                except RepairBudgetError as exc:
                    raise ControllerError(
                        f"Cannot dispatch task '{task_id}' for operation_id '{clean_op_id}': {exc}"
                    ) from exc
                matching_res = [
                    r for r in budget_state.reservations.values() if r.operation_id == clean_op_id
                ]
                if len(matching_res) != 1:
                    raise ControllerError(
                        f"Cannot dispatch task '{task_id}' for operation_id '{clean_op_id}': "
                        "budget reservation is missing or not in RESERVED state"
                    )
                res = matching_res[0]
                if (
                    res.status != "RESERVED"
                    or res.task_id != task_id
                    or res.attempt_id is None
                    or res.attempt_id.strip() != attempt_id
                    or (
                        strict_runtime
                        and (
                            res.candidate_sha != runtime_source_sha
                            or res.target_paths != norm_target_paths
                            or budget_state.project_id != snap.project_id
                            or budget_state.milestone_id != snap.milestone_id
                            or budget_state.approval_id != target.contract.approval_id
                        )
                    )
                ):
                    raise ControllerError(
                        f"Cannot dispatch task '{task_id}' for operation_id '{clean_op_id}': "
                        "budget reservation is missing or not in RESERVED state"
                    )
                op_reservation_id = res.reservation_id
            if op_reservation_id is not None and repair_reservation_id is not None:
                if (
                    not isinstance(repair_reservation_id, str)
                    or not repair_reservation_id.strip()
                    or repair_reservation_id.strip() != op_reservation_id
                ):
                    raise ControllerError(
                        f"Cannot dispatch task '{task_id}': repair_reservation_id "
                        f"conflicts with operation reservation '{op_reservation_id}'"
                    )
            if target.status == QueuedTaskStatus.REPAIR_REQUIRED and is_verified_legacy_c567:
                scope_label = (
                    "Milestone C.7"
                    if is_c7_milestone
                    else "Milestone C.6"
                    if is_c6_milestone
                    else "Milestone C.5"
                )
                if self._repair_budget_path is None:
                    raise ControllerError(
                        f"{scope_label} repair dispatch requires a controller-bound budget ledger"
                    )
                if (
                    budget_ledger_path is not None
                    and Path(budget_ledger_path).resolve() != self._repair_budget_path
                ):
                    raise ControllerError(
                        "Alternate budget_ledger_path rejected; queue is bound to controller ledger"
                    )
                if (
                    self._policy_trust_context is not None
                    and policy_trust_context is not None
                    and policy_trust_context != self._policy_trust_context
                ):
                    raise ControllerError(
                        "Mismatched PolicyTrustContext rejected at queue dispatch"
                    )
                effective_trust_ctx = (
                    policy_trust_context
                    if policy_trust_context is not None
                    else self._policy_trust_context
                )
                if effective_trust_ctx is None:
                    raise ControllerError(
                        f"{scope_label} repair dispatch requires controller PolicyTrustContext"
                    )
                if repair_reservation_id is None or not repair_reservation_id.strip():
                    raise ControllerError(
                        f"{scope_label} repair dispatch requires a valid repair_reservation_id "
                        "and controller-bound budget ledger"
                    )
                from aipc.controller.repair_budget import (
                    DurableRepairBudgetLedger,
                    RepairBudgetError,
                    load_policy_trust_context,
                )

                try:
                    loaded_policy = load_policy_trust_context(effective_trust_ctx)
                    budget_ledger = DurableRepairBudgetLedger(
                        self._repair_budget_path, clock=self._clock
                    )
                    budget_ledger.consume_dispatch_reservation(
                        reservation_id=repair_reservation_id.strip(),
                        task_id=task_id,
                        attempt=next_attempt_num,
                        attempt_id=attempt_id,
                        worker_id=worker_id,
                        provider=provider,
                        candidate_sha=target.last_candidate_sha,
                        allow_recovery_redispatch=(
                            target.recovery_cleared_for_attempt == next_attempt_num
                        ),
                        loaded_policy=loaded_policy,
                        trust_context=effective_trust_ctx,
                        expected_project_id=snap.project_id,
                        expected_milestone_id=snap.milestone_id,
                        target_paths=norm_target_paths,
                        contract_in_scope=target.contract.in_scope,
                    )
                except RepairBudgetError as exc:
                    raise ControllerError(
                        f"{scope_label} repair budget enforcement rejected dispatch: {exc}"
                    ) from exc

            clean_res_id = (
                repair_reservation_id.strip()
                if isinstance(repair_reservation_id, str) and repair_reservation_id.strip()
                else op_reservation_id
            )
            ledger = TaskAttemptLedger(
                attempt=next_attempt_num,
                attempt_id=attempt_id,
                operation_id=clean_op_id,
                reservation_id=clean_res_id,
                worker_id=worker_id,
                provider=provider,
                dispatch_stage="DISPATCHED",
                started_at=self._clock(),
            )
            effective_contract = (
                target.contract.model_copy(update={"in_scope": norm_target_paths})
                if norm_target_paths is not None
                else target.contract
            )
            updated_target = target.model_copy(
                update={
                    "contract": effective_contract,
                    "status": QueuedTaskStatus.RUNNING,
                    "current_attempt": next_attempt_num,
                    "active_attempt_id": attempt_id,
                    "operation_id": clean_op_id,
                    "attempts": (*target.attempts, ledger),
                    "interruption_reason": None,
                }
            )
            self._replace_task(snap, updated_target, before_replace=before_replace)
            return updated_target

    def capture_consumption_provenance(self, *, ledger, task_id):
        """Return read-only original bindings for a Controller-authenticated plan."""
        snap = self.load()
        task = self._get_task(snap, task_id)
        state = ledger.load()
        attempt = task.attempts[-1]
        fields = (
            "attempt",
            "attempt_id",
            "operation_id",
            "reservation_id",
            "worker_id",
            "provider",
            "started_at",
        )
        rows = {}
        for key, row in state.reservations.items():
            if row.task_id == task_id and row.attempt == attempt.attempt:
                value = row.model_dump(mode="json")
                if key == attempt.reservation_id:
                    for field in (
                        "status",
                        "consumed_at",
                        "consumed_attempt_id",
                        "consumed_worker_id",
                        "consumed_provider",
                    ):
                        value.pop(field)
                elif row.bucket not in ("INITIAL_INVOCATION", "INNER_CORRECTION"):
                    continue
                elif row.status == "RELEASED":
                    continue
                rows[key] = value
        authority_path = Path(task.contract.approval_evidence_path)
        outer = state.reservations[attempt.reservation_id]
        binding = dict(
            project_id=snap.project_id,
            milestone_id=snap.milestone_id,
            task_id=task_id,
            attempt={k: attempt.model_dump(mode="json")[k] for k in fields},
            terminal_attempt=(
                attempt.model_dump(mode="json") if attempt.dispatch_stage == "TERMINAL" else None
            ),
            contract=task.contract.model_dump(mode="json"),
            contract_history=[c.model_dump(mode="json") for c in task.contract_history],
            authority_history=list(state.authority_history),
            original_authority_sha256=hashlib.sha256(authority_path.read_bytes()).hexdigest(),
            approval_id=state.approval_id,
            policy_id=state.policy_id,
            policy_sha256=state.policy_sha256,
            reservations=rows,
            outer_completion=(
                dict(
                    consumed_at=outer.model_dump(mode="json")["consumed_at"],
                    consumed_attempt_id=outer.consumed_attempt_id,
                    consumed_worker_id=outer.consumed_worker_id,
                    consumed_provider=outer.consumed_provider,
                )
                if outer.status == "CONSUMED"
                else None
            ),
        )
        self._validate_consumption_provenance(ledger, snap, task, binding)
        return binding

    def _validate_consumption_provenance(
        self,
        ledger,
        snap,
        task,
        binding,
        authority=None,
        recovery=None,
        source_sha=None,
        approval_id=None,
    ):
        from aipc.controller.milestone_authorization import (
            _matches_prefix,
            verify_approval_record_hmac,
        )
        from aipc.controller.repair_budget import RepairBudgetError

        try:
            state = ledger.validate_consumption_provenance(
                binding,
                recovery=recovery,
                source_sha=source_sha,
                approval_id=approval_id,
                queue_task=task,
            )
            identity = binding["attempt"]
            prior = task.attempts[identity["attempt"] - 1]
            contract = ApprovedTaskContract.model_validate(binding["contract"])
            row = state.reservations[identity["reservation_id"]]
            original_bytes = Path(contract.approval_evidence_path).read_bytes()
            original = json.loads(original_bytes)
            if authority is not None:
                verify_approval_record_hmac(
                    original,
                    authority.hmac_key_path,
                    forbidden_roots=authority.excluded_roots,
                    now=prior.started_at,
                )
            if (
                snap.project_id != binding["project_id"]
                or snap.milestone_id != binding["milestone_id"]
                or task.contract.task_id != binding["task_id"]
                or any(prior.model_dump(mode="json")[k] != v for k, v in identity.items())
                or contract.task_id != binding["task_id"]
                or contract.milestone_id != snap.milestone_id
                or contract.approval_id != binding["approval_id"]
                or row.approval_id != binding["approval_id"]
                or row.policy_sha256 != binding["policy_sha256"]
                or original["approval_id"] != binding["approval_id"]
                or original["project_id"] != snap.project_id
                or original["milestone_id"] != snap.milestone_id
                or original["decision"] != "APPROVED"
                or datetime.fromisoformat(original["issued_at"].replace("Z", "+00:00"))
                > prior.started_at
                or contract.task_id not in original["approved_scope"]["task_ids"]
                or contract.phase_id not in original["approved_scope"]["workstreams"]
                or any(
                    not any(
                        _matches_prefix(p, allowed)
                        for allowed in original["approved_scope"]["allowed_path_prefixes"]
                    )
                    for p in contract.in_scope
                )
                or row.candidate_sha != original["approved_scope"]["baseline_commit_sha"]
                or (
                    binding.get("terminal_attempt") is not None
                    and prior.model_dump(mode="json") != binding["terminal_attempt"]
                )
                or set(row.target_paths or ()) != set(contract.in_scope)
                or hashlib.sha256(original_bytes).hexdigest()
                != binding["original_authority_sha256"]
            ):
                raise ControllerError("Queue/original consumption provenance conflict")
            return prior
        except (RepairBudgetError, KeyError, TypeError, ValueError, IndexError, OSError) as exc:
            raise ControllerError("Invalid original consumption provenance") from exc

    def _timeout_postimage(self, snap, grant, interruption, *, settled):
        """Close the interrupted attempt without a fabricated Worker or review result."""
        task = snap.tasks[0]
        plan = grant.external_plan
        recovery = plan.recovery_authority
        attempt = task.attempts[0]
        reason = "ADMINISTRATIVE_CLOSURE_UNKNOWN" if plan.administrative else "TIMEOUT"
        resume = recovery.action == "recover"
        if (
            task.current_attempt != 1
            or task.contract.task_id != plan.task_id
            or task.contract.phase_id != plan.phase_id
            or task.status != (QueuedTaskStatus.BLOCKED if settled else QueuedTaskStatus.RUNNING)
            or task.active_attempt_id != (None if settled else recovery.attempt_id)
            or attempt.attempt_id != recovery.attempt_id
            or attempt.operation_id != interruption["operation_id"]
            or attempt.reservation_id != interruption["reservation_id"]
            or attempt.provider != interruption["provider"]
            or attempt.worker_receipt_sha256
            or attempt.review_id
            or attempt.gate_verdict
            or attempt.dispatch_stage != ("INTERRUPTED" if settled else "DISPATCHED")
            or (resume and task.contract.max_attempts < 2)
            or snap.reconciliation_required
            or task.reconciliation_required
        ):
            raise ControllerError("Timeout Queue identity or attempt budget conflict")
        if not settled:
            attempt = attempt.model_copy(
                update={
                    "dispatch_stage": "INTERRUPTED",
                    "failure_reason": reason,
                    "completed_at": None if plan.administrative else grant.record.issued_at,
                }
            )
        identity = {
            "approval_id": grant.approval_id,
            "approval_evidence_path": str(grant.record_path),
        }
        replacement = task.model_copy(
            update={
                "attempts": (attempt,),
                "status": QueuedTaskStatus.ELIGIBLE if resume else QueuedTaskStatus.BLOCKED,
                "active_attempt_id": None,
                "interruption_reason": reason,
                "recovery_cleared_for_attempt": 2 if resume else None,
                "contract_history": (*task.contract_history, task.contract),
                "contract": task.contract.model_copy(update=identity),
            }
        )
        updated = snap.model_copy(
            update={
                **identity,
                "tasks": (replacement,),
                "updated_at": grant.record.issued_at,
            }
        )
        checked = TaskQueueSnapshot.model_validate(updated.model_dump(mode="json"))
        self._verify_external_snapshot(checked)
        return checked

    def admit_authenticated_recovery(self, *, ledger, authority, policy_trust_context):
        """Revise one failed contract under HMAC authority, preserving its lineage."""
        task, _ = self._admit_authenticated_recovery_with_plan(
            ledger=ledger,
            authority=authority,
            policy_trust_context=policy_trust_context,
        )
        return task

    def _admit_authenticated_recovery_with_plan(
        self, *, ledger, authority, policy_trust_context
    ) -> tuple[QueuedTaskRecord, dict[str, object]]:
        """Revise one failed contract and return ``(task, verified_recovery_plan)``."""
        from aipc.adapters.subscription_worker import WorkerAutomationReceipt
        from aipc.controller.milestone_authorization import (
            _resolve_trusted_record_path,
            load_and_verify_milestone_authorization,
        )

        if authority.hmac_key_path is None or authority.approved_plan_path is None:
            raise ControllerError("Recovery admission requires signed plan authority")
        # Verify before trusting any plan contents or changing either canonical file.
        grant = load_and_verify_milestone_authorization(
            authority,
            phase_id=authority.required_phase_id,
            in_scope_paths=authority.required_in_scope_paths,
            now=self._clock(),
        )
        plan_bytes = authority.approved_plan_path.read_bytes()
        if hashlib.sha256(plan_bytes).hexdigest() != grant.record.approved_scope.plan_sha256:
            raise ControllerError("Recovery plan drift")
        plan = json.loads(plan_bytes)["recovery_admission"]
        contract = ApprovedTaskContract.model_validate(plan["contract"])
        if not isinstance(plan.get("previous_contract_history"), list):
            raise ControllerError("Recovery requires pinned contract history")
        previous_contract = ApprovedTaskContract.model_validate(plan["previous_contract"])
        previous_history = tuple(
            ApprovedTaskContract.model_validate(item) for item in plan["previous_contract_history"]
        )
        load_and_verify_milestone_authorization(
            authority,
            phase_id=contract.phase_id,
            in_scope_paths=contract.in_scope,
            runtime_task_id=contract.task_id,
            runtime_source_sha=grant.record.approved_scope.baseline_commit_sha,
            now=self._clock(),
        )
        with _acquire_queue_ledger_lock(self, ledger):
            snap = self.load()
            task = self._get_task(snap, contract.task_id)
            binding = plan.get("consumption_provenance")
            prior = self._validate_consumption_provenance(
                ledger,
                snap,
                task,
                binding,
                authority,
                recovery=plan,
                source_sha=grant.record.approved_scope.baseline_commit_sha,
                approval_id=grant.approval_id,
            )
            receipt_sha = plan.get("worker_receipt_sha256")
            if (
                prior is None
                or prior.dispatch_stage != "TERMINAL"
                or prior.completed_at is None
                or prior.completed_at < prior.started_at
                or binding["contract"] != plan["previous_contract"]
                or binding["contract_history"] != plan["previous_contract_history"]
                or binding["authority_history"] != plan["previous_authority_history"]
                or binding["approval_id"] != plan["previous_approval_id"]
                or binding["policy_id"] != plan["previous_policy_id"]
                or binding["policy_sha256"] != plan["previous_policy_sha256"]
                or prior.failure_reason != "SCOPE_VIOLATION_BLOCKED"
                or prior.review_id is not None
                or prior.review_verdict is not None
                or prior.gate_verdict is not None
                or not isinstance(receipt_sha, str)
                or re.fullmatch(r"[0-9a-f]{64}", receipt_sha) is None
                or prior.worker_receipt_sha256 != receipt_sha
                or not prior.worker_receipt_path
            ):
                raise ControllerError("Recovery requires an authenticated terminal receipt")
            try:
                receipt_path = _resolve_trusted_record_path(
                    Path(prior.worker_receipt_path),
                    trusted_external_root=authority.trusted_external_root,
                    excluded_roots=authority.excluded_roots,
                )
                receipt_bytes = receipt_path.read_bytes()
                receipt = WorkerAutomationReceipt.model_validate_json(receipt_bytes)
            except (OSError, ValueError) as exc:
                raise ControllerError(
                    "Recovery terminal receipt is unavailable or invalid"
                ) from exc
            if (
                hashlib.sha256(receipt_bytes).hexdigest() != receipt_sha
                or receipt.task_id != task.contract.task_id
                or receipt.provider_id != prior.provider
                or receipt.inner_halt_reason != prior.failure_reason
                or not receipt.forbidden_paths_violated
                or receipt.base_commit_sha != prior.candidate_sha
                or receipt.candidate_commit_sha != prior.candidate_sha
                or len(receipt.inner_reservation_ids) != receipt.worker_invocations_count
                or set(receipt.inner_reservation_ids)
                != set(binding["reservations"]) - {prior.reservation_id}
                or len(set(receipt.inner_reservation_ids)) != receipt.worker_invocations_count
                or receipt.inner_passes_attempted != receipt.worker_invocations_count - 1
            ):
                raise ControllerError("Recovery terminal receipt binding mismatch")
            if (
                len(snap.tasks) != 1
                or snap.reconciliation_required
                or snap.unresolved_reservation_ids
                or task.reconciliation_required
            ):
                raise ControllerError("Recovery requires native quiescent reconciliation")
            if task.recovery_authority_sha256 == grant.record_sha256 and task.contract == contract:
                if (
                    task.contract_history != (*previous_history, previous_contract)
                    or snap.approval_id != grant.approval_id
                    or Path(snap.approval_evidence_path).resolve()
                    != authority.record_path.resolve()
                    or contract.max_attempts != prior.attempt + 1
                    or task.current_attempt > contract.max_attempts
                ):
                    raise ControllerError("Recovery replay history/authority mismatch")
                ledger.adopt_recovery_authority(
                    task_id=contract.task_id,
                    authority=authority,
                    policy_trust_context=policy_trust_context,
                    queue_task=task,
                )
                return task, plan
            if (
                len(snap.tasks) != 1
                or task.status != QueuedTaskStatus.BLOCKED
                or not task.attempts
                or not task.blocker_reason
                or not task.blocker_reason.startswith("WORKER_TERMINAL_FAILURE:")
                or snap.reconciliation_required
                or snap.unresolved_reservation_ids
                or task.reconciliation_required
                or plan.get("previous_queue_sha256")
                != hashlib.sha256(self.path.read_bytes()).hexdigest()
                or plan.get("previous_contract") != task.contract.model_dump(mode="json")
                or task.contract_history != previous_history
                or plan.get("worker_receipt_sha256") != task.attempts[-1].worker_receipt_sha256
                or plan.get("previous_approval_id") != snap.approval_id
                or plan.get("task_id") != contract.task_id
                or grant.project_id != snap.project_id
                or grant.milestone_id != snap.milestone_id
                or contract.phase_id != task.contract.phase_id
                or contract.milestone_id != task.contract.milestone_id
                or contract.depends_on != task.contract.depends_on
                or contract.max_attempts != task.current_attempt + 1
                or contract.approval_id != grant.approval_id
                or Path(contract.approval_evidence_path).resolve()
                != authority.record_path.resolve()
                or not contract.require_independent_review
            ):
                raise ControllerError("Recovery contract/failed attempt binding mismatch")
            ledger.adopt_recovery_authority(
                task_id=contract.task_id,
                authority=authority,
                policy_trust_context=policy_trust_context,
                queue_task=task,
            )
            updated = task.model_copy(
                update=dict(
                    contract=contract,
                    contract_history=(*task.contract_history, task.contract),
                    status=QueuedTaskStatus.ELIGIBLE,
                    blocker_reason=None,
                    recovery_authority_sha256=grant.record_sha256,
                )
            )
            self._replace_task(
                snap.model_copy(
                    update=dict(
                        approval_id=grant.approval_id,
                        approval_evidence_path=str(authority.record_path),
                    )
                ),
                updated,
            )
            return updated, plan

    def finalize_worker_failure(
        self,
        *,
        ledger: object,
        receipt_path: Path,
        authority: MilestoneAuthorizationTrustContext,
    ) -> QueuedTaskRecord:
        """Reconcile a signed-plan-pinned failure without dispatch, review or refunds.

        Ledger consumption precedes the Queue terminal write. Replaying after either
        write verifies the same receipt/operation and never charges another invocation.
        """
        from aipc.adapters.subscription_worker import WorkerAutomationReceipt
        from aipc.controller.milestone_authorization import (
            _resolve_trusted_record_path,
            load_and_verify_milestone_authorization,
        )

        if authority.approved_plan_path is None or authority.hmac_key_path is None:
            raise ControllerError("Terminal recovery requires signed plan authority")
        path = _resolve_trusted_record_path(
            receipt_path,
            trusted_external_root=authority.trusted_external_root,
            excluded_roots=authority.excluded_roots,
        )
        receipt_bytes = path.read_bytes()
        receipt_sha = hashlib.sha256(receipt_bytes).hexdigest()
        receipt = WorkerAutomationReceipt.model_validate_json(receipt_bytes)
        with _acquire_queue_ledger_lock(self, ledger):
            snap = self.load()
            task = self._get_task(snap, receipt.task_id)
            grant = load_and_verify_milestone_authorization(
                authority,
                phase_id=task.contract.phase_id,
                in_scope_paths=task.contract.in_scope,
                runtime_task_id=task.contract.task_id,
                runtime_source_sha=receipt.base_commit_sha,
                now=self._clock(),
            )
            authority_bytes = authority.record_path.read_bytes()
            raw = json.loads(authority_bytes)
            plan_bytes = authority.approved_plan_path.read_bytes()
            plan = json.loads(plan_bytes).get("terminal_finalization", {})
            if (
                hashlib.sha256(plan_bytes).hexdigest() != grant.record.approved_scope.plan_sha256
                or hashlib.sha256(authority_bytes).hexdigest() != grant.record_sha256
                or raw.get("budget_limits", {}).get("terminal_worker_finalizations") != 1
                or grant.project_id != snap.project_id
                or grant.milestone_id != snap.milestone_id
                or plan.get("task_id") != task.contract.task_id
                or plan.get("receipt_sha256") != receipt_sha
                or Path(plan.get("receipt_path", "")).resolve() != path
                or plan.get("previous_approval_id") != snap.approval_id
                or not task.attempts
                or receipt.inner_halt_reason != "SCOPE_VIOLATION_BLOCKED"
                or not receipt.forbidden_paths_violated
                or receipt.candidate_commit_sha != receipt.base_commit_sha
            ):
                raise ControllerError("Terminal failure receipt authority/binding mismatch")
            attempt = task.attempts[-1]
            binding = plan.get("consumption_provenance")
            self._validate_consumption_provenance(ledger, snap, task, binding, authority)
            state = ledger.load()
            if (
                binding["contract"] != task.contract.model_dump(mode="json")
                or binding["contract_history"]
                != [c.model_dump(mode="json") for c in task.contract_history]
                or binding["authority_history"] != list(state.authority_history)
                or binding["approval_id"] != state.approval_id
                or binding["policy_id"] != state.policy_id
                or binding["policy_sha256"] != state.policy_sha256
            ):
                raise ControllerError("Terminal original authority/contract history conflict")
            reservation = state.reservations.get(attempt.reservation_id or "")
            if (
                state.project_id != snap.project_id
                or state.milestone_id != snap.milestone_id
                or state.approval_id != snap.approval_id
                or reservation is None
                or reservation.status not in ("RESERVED", "CONSUMED")
                or reservation.operation_id != attempt.operation_id
                or reservation.attempt_id != attempt.attempt_id
                or reservation.task_id != receipt.task_id
                or reservation.candidate_sha != receipt.base_commit_sha
                or attempt.candidate_sha not in (None, receipt.base_commit_sha)
                or attempt.attempt != task.current_attempt
                or reservation.attempt != attempt.attempt
                or task.operation_id != attempt.operation_id
                or receipt.provider_id != attempt.provider
                or plan.get("operation_id") != attempt.operation_id
                or len(receipt.inner_reservation_ids) != receipt.worker_invocations_count
                or len(set(receipt.inner_reservation_ids)) != receipt.worker_invocations_count
                or not receipt.inner_reservation_ids
            ):
                raise ControllerError("Terminal failure operation binding mismatch")
            if (
                attempt.review_id is not None
                or attempt.review_verdict is not None
                or attempt.gate_verdict is not None
                or attempt.failure_reason not in (None, receipt.inner_halt_reason)
                or attempt.worker_receipt_sha256 not in (None, receipt_sha)
                or (
                    attempt.worker_receipt_path is not None
                    and Path(attempt.worker_receipt_path).resolve() != path
                )
                or (
                    reservation.status == "CONSUMED"
                    and (
                        reservation.consumed_attempt_id != attempt.attempt_id
                        or reservation.consumed_worker_id != attempt.worker_id
                        or reservation.consumed_provider != attempt.provider
                        or reservation.consumed_at is None
                    )
                )
            ):
                raise ControllerError("Terminal failure provenance conflicts with retained facts")
            attempt_invocations = {
                key: entry
                for key, entry in state.reservations.items()
                if entry.task_id == receipt.task_id
                and entry.attempt == attempt.attempt
                and entry.bucket in ("INITIAL_INVOCATION", "INNER_CORRECTION")
                and entry.status != "RELEASED"
            }
            if (
                set(receipt.inner_reservation_ids) != set(attempt_invocations)
                or sum(r.bucket == "INITIAL_INVOCATION" for r in attempt_invocations.values()) != 1
                or sum(r.bucket == "INNER_CORRECTION" for r in attempt_invocations.values())
                != receipt.inner_passes_attempted
            ):
                raise ControllerError("Terminal receipt invocation accounting is incomplete")
            for inv_id in receipt.inner_reservation_ids:
                inv = state.reservations.get(inv_id)
                if (
                    inv is None
                    or inv.status != "CONSUMED"
                    or inv.bucket not in ("INITIAL_INVOCATION", "INNER_CORRECTION")
                    or inv.task_id != receipt.task_id
                    or inv.root_task != reservation.root_task
                    or inv.attempt != attempt.attempt
                    or inv.candidate_sha != receipt.base_commit_sha
                    or inv.consumed_worker_id != attempt.worker_id
                ):
                    raise ControllerError("Terminal receipt has no matching consumed invocation")
            if task.status == QueuedTaskStatus.BLOCKED:
                expected_attempt = dict(
                    dispatch_stage="TERMINAL",
                    candidate_sha=receipt.candidate_commit_sha,
                    evidence_root=str(path.parent),
                    worker_receipt_sha256=receipt_sha,
                    worker_receipt_path=str(path),
                    failure_reason=receipt.inner_halt_reason,
                )
                expected_task = dict(
                    active_attempt_id=None,
                    last_candidate_sha=receipt.candidate_commit_sha,
                    last_evidence_root=str(path.parent),
                    blocker_reason="WORKER_TERMINAL_FAILURE:" + receipt.inner_halt_reason,
                    reconciliation_required=False,
                    reconciliation_reason=None,
                )
                if (
                    any(getattr(attempt, key) != value for key, value in expected_attempt.items())
                    or any(getattr(task, key) != value for key, value in expected_task.items())
                    or attempt.completed_at is None
                    or attempt.completed_at < attempt.started_at
                    or attempt.completed_at != reservation.consumed_at
                    or reservation.status != "CONSUMED"
                ):
                    raise ControllerError("Terminal failure replay mismatch")
                return task
            if task.status not in (
                QueuedTaskStatus.RUNNING,
                QueuedTaskStatus.RECONCILIATION_REQUIRED,
            ):
                raise ControllerError("Task is not awaiting terminal failure reconciliation")
            if attempt.dispatch_stage != "DISPATCHED" or attempt.completed_at is not None:
                raise ControllerError("Terminal failure has conflicting prior completion state")
            if snap.reconciliation_required and any(
                not reason.startswith(
                    f"RECONCILIATION_REQUIRED: IN_PROGRESS task '{task.contract.task_id}' "
                )
                for reason in snap.reconciliation_reasons
            ):
                raise ControllerError(
                    "Unrelated reconciliation blockers require separate authority"
                )
            consumed = ledger.finalize_attempt_budget(
                operation_id=attempt.operation_id,
                reservation_id=attempt.reservation_id,
                attempt_id=attempt.attempt_id,
                worker_id=attempt.worker_id,
                provider=attempt.provider,
                **(
                    {"trust_context": self._policy_trust_context}
                    if self._policy_trust_context is not None
                    else {}
                ),
            )
            finished = attempt.model_copy(
                update=dict(
                    dispatch_stage="TERMINAL",
                    candidate_sha=receipt.candidate_commit_sha,
                    evidence_root=str(path.parent),
                    completed_at=consumed.consumed_at,
                    worker_receipt_sha256=receipt_sha,
                    worker_receipt_path=str(path),
                    failure_reason=receipt.inner_halt_reason,
                )
            )
            updated = task.model_copy(
                update=dict(
                    status=QueuedTaskStatus.BLOCKED,
                    active_attempt_id=None,
                    attempts=(*task.attempts[:-1], finished),
                    last_candidate_sha=receipt.candidate_commit_sha,
                    last_evidence_root=str(path.parent),
                    blocker_reason="WORKER_TERMINAL_FAILURE:" + receipt.inner_halt_reason,
                    reconciliation_required=False,
                    reconciliation_reason=None,
                )
            )
            proven = {attempt.reservation_id, *receipt.inner_reservation_ids}
            unresolved = tuple(r for r in snap.unresolved_reservation_ids if r not in proven)
            others_blocked = any(
                t.reconciliation_required
                for t in snap.tasks
                if t.contract.task_id != task.contract.task_id
            )
            if not unresolved and not others_blocked:
                snap = snap.model_copy(
                    update=dict(
                        reconciliation_required=False,
                        reconciliation_reasons=(),
                        unresolved_reservation_ids=(),
                    )
                )
            else:
                snap = snap.model_copy(update=dict(unresolved_reservation_ids=unresolved))
            self._replace_task(snap, updated)
            return updated

    def mark_interrupted(
        self,
        task_id: str,
        *,
        reason: str,
        quota_exhausted: bool = False,
    ) -> QueuedTaskRecord:
        """Record an interrupted dispatch or provider quota pause."""
        with _acquire_queue_ledger_lock(self, self._repair_budget_path):
            snap = self.load()
            if snap.reconciliation_required or snap.unresolved_reservation_ids:
                raise ControllerError(
                    "RECONCILIATION_REQUIRED: cannot mark task interrupted while "
                    "queue-level reconciliation blocker is active"
                )
            target = self._get_task(snap, task_id)
            if (
                target.status == QueuedTaskStatus.RECONCILIATION_REQUIRED
                or target.reconciliation_required
            ):
                raise ControllerError(
                    f"RECONCILIATION_REQUIRED: task '{task_id}' has active reconciliation blocker"
                )
            if target.status != QueuedTaskStatus.RUNNING or not target.attempts:
                raise ControllerError(f"task '{task_id}' is not currently RUNNING")

            last_att = target.attempts[-1]
            if quota_exhausted:
                # Quota exhaustion preserves retry budget by rolling back the uncompleted attempt
                prior_attempts = target.attempts[:-1]
                updated_target = target.model_copy(
                    update={
                        "status": QueuedTaskStatus.WAITING_PROVIDER,
                        "current_attempt": len(prior_attempts),
                        "active_attempt_id": None,
                        "attempts": prior_attempts,
                        "interruption_reason": reason,
                    }
                )
            else:
                updated_att = last_att.model_copy(
                    update={
                        "dispatch_stage": "INTERRUPTED",
                        "failure_reason": reason,
                        "completed_at": self._clock(),
                    }
                )
                updated_target = target.model_copy(
                    update={
                        "status": QueuedTaskStatus.INTERRUPTED,
                        "active_attempt_id": None,
                        "attempts": (*target.attempts[:-1], updated_att),
                        "interruption_reason": reason,
                    }
                )
            self._replace_task(snap, updated_target)
            return updated_target

    def resume_after_recovery(
        self,
        task_id: str,
        decision: RecoveryDecision,
    ) -> QueuedTaskRecord:
        """Resume an INTERRUPTED or WAITING_PROVIDER task only when Recovery authorizes it."""
        with _acquire_queue_ledger_lock(self, self._repair_budget_path):
            snap = self.load()
            target = self._get_task(snap, task_id)
            if (
                snap.reconciliation_required
                or snap.unresolved_reservation_ids
                or target.reconciliation_required
            ):
                raise ControllerError("RECONCILIATION_REQUIRED: cannot resume task")
            if target.status not in (
                QueuedTaskStatus.INTERRUPTED,
                QueuedTaskStatus.WAITING_PROVIDER,
            ):
                raise ControllerError(
                    f"task '{task_id}' is not in a recoverable state (status={target.status})"
                )

            reason_text = "; ".join(decision.reasons)
            if decision.action == RecoveryAction.WAITING_PROVIDER:
                updated = target.model_copy(
                    update={
                        "status": QueuedTaskStatus.WAITING_PROVIDER,
                        "interruption_reason": reason_text,
                    }
                )
                if updated != target:
                    self._replace_task(snap, updated)
                return updated

            if not decision.safe_to_automate or decision.action in (
                RecoveryAction.WAITING_HUMAN,
                RecoveryAction.RECOVERY_BLOCKED,
            ):
                updated = target.model_copy(
                    update={
                        "status": QueuedTaskStatus.WAITING_HUMAN,
                        "blocker_reason": f"Recovery requires human inspection: {reason_text}",
                    }
                )
                self._replace_task(snap, updated)
                return updated

            next_status = (
                QueuedTaskStatus.REPAIR_REQUIRED
                if target.current_attempt > 0
                else QueuedTaskStatus.ELIGIBLE
            )
            updated = target.model_copy(
                update={
                    "status": next_status,
                    "interruption_reason": None,
                    "recovery_cleared_for_attempt": target.current_attempt + 1,
                }
            )
            self._replace_task(snap, updated)
            return updated

    def defer_task(
        self,
        task_id: str,
        *,
        candidate_sha: str,
        checkpoint_id: str,
        evidence_root: str,
        review_id: str,
        reason: str,
    ) -> QueuedTaskRecord:
        """Mark a running task DEFERRED when live independent review is unverified."""
        return self.record_attempt_outcome(
            task_id,
            candidate_sha=candidate_sha,
            checkpoint_id=checkpoint_id,
            evidence_root=evidence_root,
            review_id=review_id,
            review_verdict="DEFERRED",
            gate_verdict="DEFERRED",
            failure_reason=reason,
        )

    def hold_for_human_triage(
        self,
        task_id: str,
        *,
        reason: str,
    ) -> QueuedTaskRecord:
        """Hold a REPAIR_REQUIRED task in WAITING_HUMAN while preserving ledger verdicts."""
        clean_reason = reason.strip()
        if not clean_reason:
            raise ControllerError("human triage hold requires a non-blank reason")
        with _acquire_queue_ledger_lock(self, self._repair_budget_path):
            snap = self.load()
            target = self._get_task(snap, task_id)
            if target.status != QueuedTaskStatus.REPAIR_REQUIRED:
                raise ControllerError(
                    f"task '{task_id}' must be REPAIR_REQUIRED to hold for human triage "
                    f"(got {target.status})"
                )
            updated_target = target.model_copy(
                update={
                    "status": QueuedTaskStatus.WAITING_HUMAN,
                    "active_attempt_id": None,
                    "blocker_reason": clean_reason,
                }
            )
            self._replace_task(snap, updated_target)
            return updated_target

    def halt_on_budget_exhaustion(
        self,
        task_id: str,
        *,
        reason: str,
    ) -> QueuedTaskRecord:
        """Halt a REPAIR_REQUIRED task in BLOCKED on repair budget exhaustion."""
        clean_reason = reason.strip()
        if not clean_reason:
            raise ControllerError("budget exhaustion halt requires a non-blank reason")
        with _acquire_queue_ledger_lock(self, self._repair_budget_path):
            snap = self.load()
            target = self._get_task(snap, task_id)
            if target.status != QueuedTaskStatus.REPAIR_REQUIRED:
                raise ControllerError(
                    f"task '{task_id}' must be REPAIR_REQUIRED to halt on budget exhaustion "
                    f"(got {target.status})"
                )
            updated_target = target.model_copy(
                update={
                    "status": QueuedTaskStatus.BLOCKED,
                    "active_attempt_id": None,
                    "blocker_reason": clean_reason,
                }
            )
            self._replace_task(snap, updated_target)
            return updated_target

    def resume_after_budget_extension(
        self,
        task_id: str,
        *,
        grant_approval_id: str,
        target_paths: tuple[str, ...] | None = None,
        budget_ledger_path: Path | None = None,
        policy_trust_context: PolicyTrustContext | None = None,
    ) -> QueuedTaskRecord:
        """Resume a budget-exhausted BLOCKED task with a verified Commander extension grant."""
        if not isinstance(grant_approval_id, str) or not grant_approval_id.strip():
            raise ControllerError(
                "Resuming after budget exhaustion requires a non-empty grant_approval_id"
            )
        with _acquire_queue_ledger_lock(self, self._repair_budget_path):
            snap = self.load()
            target = self._get_task(snap, task_id)
            if target.status != QueuedTaskStatus.BLOCKED:
                raise ControllerError(
                    f"task '{task_id}' must be BLOCKED to resume after budget exhaustion "
                    f"(got {target.status})"
                )
            blocker = target.blocker_reason or ""
            if "HALT_ON_RETRY_EXHAUSTION" not in blocker or "budget" not in blocker.lower():
                raise ControllerError(
                    f"task '{task_id}' is BLOCKED for non-budget reason '{blocker}'; "
                    "budget-extension resume rejected"
                )
            if target.current_attempt >= target.contract.max_attempts:
                raise ControllerError(
                    f"task '{task_id}' already reached max_attempts "
                    f"({target.contract.max_attempts})"
                )
            if target_paths is not None:
                if not target_paths:
                    raise ControllerError("target_paths cannot be empty when specified")
                in_scope = set(target.contract.in_scope)
                out_scope = set(target.contract.out_of_scope)
                for rel_path in target_paths:
                    norm = PortableRelativePath(rel_path) if rel_path else ""
                    if norm in out_scope or (in_scope and norm not in in_scope):
                        raise ControllerError(
                            f"out-of-scope target path '{rel_path}' rejected for task '{task_id}'"
                        )
            self._verify_external_milestone_trust_context(
                project_id=snap.project_id,
                milestone_id=snap.milestone_id,
                phase_id=target.contract.phase_id,
                in_scope_paths=(*target.contract.in_scope, *(target_paths or ())),
                task_id=target.contract.task_id,
                override_trust_ctx=None,
            )
            self._verify_milestone_c_authorization(
                project_id=snap.project_id,
                milestone_id=snap.milestone_id,
                contract=target.contract,
                snapshot_evidence_path=snap.approval_evidence_path,
                extra_paths=target_paths or (),
            )
            if self._repair_budget_path is None:
                raise ControllerError(
                    "Budget-extension resume requires a controller-bound budget ledger"
                )
            if (
                budget_ledger_path is not None
                and Path(budget_ledger_path).resolve() != self._repair_budget_path
            ):
                raise ControllerError(
                    "Alternate budget_ledger_path rejected; queue is bound to controller ledger"
                )
            if (
                self._policy_trust_context is not None
                and policy_trust_context is not None
                and policy_trust_context != self._policy_trust_context
            ):
                raise ControllerError(
                    "Mismatched PolicyTrustContext rejected at budget-extension resume"
                )
            effective_trust_ctx = (
                policy_trust_context
                if policy_trust_context is not None
                else self._policy_trust_context
            )
            if effective_trust_ctx is None:
                raise ControllerError(
                    "Budget-extension resume requires controller PolicyTrustContext"
                )

            from aipc.controller.repair_budget import (
                DurableRepairBudgetLedger,
                RepairBudgetError,
                load_policy_trust_context,
            )

            try:
                loaded_policy = load_policy_trust_context(effective_trust_ctx)
                budget_ledger = DurableRepairBudgetLedger(
                    self._repair_budget_path, clock=self._clock
                )
                budget_ledger.verify_resumable_grant(
                    task_id=task_id,
                    grant_approval_id=grant_approval_id.strip(),
                    target_paths=target_paths,
                    contract_in_scope=target.contract.in_scope,
                    loaded_policy=loaded_policy,
                    trust_context=effective_trust_ctx,
                    expected_project_id=snap.project_id,
                    expected_milestone_id=snap.milestone_id,
                )
            except RepairBudgetError as exc:
                raise ControllerError(
                    f"Budget-extension resume rejected by repair budget ledger: {exc}"
                ) from exc

            updated_target = target.model_copy(
                update={
                    "status": QueuedTaskStatus.REPAIR_REQUIRED,
                    "active_attempt_id": None,
                    "blocker_reason": None,
                    "interruption_reason": None,
                }
            )
            self._replace_task(snap, updated_target)
            return updated_target

    def _verify_external_review_outcome(
        self,
        snapshot: TaskQueueSnapshot,
        task: QueuedTaskRecord,
        *,
        candidate_sha: str,
        review_id: str,
        gate_verdict: str,
    ) -> None:
        from aipc.adapters.subscription_worker import WorkerAutomationReceipt
        from aipc.controller.milestone_authorization import require_external_path
        from aipc.controller.plan_runner import verify_external_checkout
        from aipc.review.subscription_reviewer_gate import SubscriptionReviewerGateDecision

        plan = self._verify_external_snapshot(snapshot)
        verify_external_checkout(plan, candidate_sha)
        attempt = task.current_attempt
        root = plan.project_root / "runtime" / "audit" / "receipts"
        worker_path = (
            root / f"{plan.task_id}-worker-att-{attempt:02d}" / plan.task_id / "worker_receipt.json"
        )
        gate_path = (
            root
            / f"{plan.task_id}-review-att-{attempt:02d}"
            / f"b02_reviewer_gate_{plan.task_id}_att_{attempt:02d}.json"
        )
        require_external_path(worker_path, label="Worker receipt")
        require_external_path(gate_path, label="Reviewer receipt")
        try:
            worker = WorkerAutomationReceipt.model_validate_json(worker_path.read_bytes())
            decision = SubscriptionReviewerGateDecision.model_validate_json(gate_path.read_bytes())
        except (OSError, ValueError) as exc:
            raise ControllerError(
                "External review requires native Worker and Reviewer receipts"
            ) from exc
        audit = decision.session_audit
        if (
            worker.task_id != plan.task_id
            or worker.candidate_commit_sha != candidate_sha
            or worker.inner_halt_reason != "INNER_VERIFICATION_PASSED"
            or worker.forbidden_paths_violated
            or Path(worker.candidate_worktree) != plan.external_project.candidate_root
            or decision.task_id != plan.task_id
            or decision.candidate_commit_sha != candidate_sha
            or decision.gate_outcome != gate_verdict
            or decision.review_result.review_id != review_id
            or Path(decision.receipt_path) != gate_path
            or audit.worker_session_id != worker.session_id
            or audit.candidate_commit_sha != candidate_sha
            or audit.reviewer_session_id == worker.session_id
            or not audit.fresh_isolated_session
            or audit.inherited_chat_history
            or not audit.read_only_sandbox_enforced
            or audit.workspace_mutated
        ):
            raise ControllerError("External review receipts are stale or differ from this dispatch")

    def record_attempt_outcome(
        self,
        task_id: str,
        *,
        candidate_sha: str,
        checkpoint_id: str,
        evidence_root: str,
        review_id: str,
        review_verdict: Literal["PASS", "REVISE", "BLOCKED", "ERROR", "DEFERRED"],
        gate_verdict: Literal["PASS", "REVISE", "REVISE_REQUIRED", "BLOCKED", "ERROR", "DEFERRED"],
        failure_reason: str | None = None,
    ) -> QueuedTaskRecord:
        """Record candidate SHA, evidence, and review/gate verdicts for a running attempt."""
        with _acquire_queue_ledger_lock(self, self._repair_budget_path):
            snap = self.load()
            target = self._get_task(snap, task_id)
            if target.status != QueuedTaskStatus.RUNNING or not target.attempts:
                raise ControllerError(f"task '{task_id}' is not RUNNING")

            if is_external_project_milestone(snap.milestone_id) and gate_verdict in (
                "PASS",
                "REVISE",
                "REVISE_REQUIRED",
            ):
                self._verify_external_review_outcome(
                    snap,
                    target,
                    candidate_sha=candidate_sha,
                    review_id=review_id,
                    gate_verdict=gate_verdict,
                )
            last_att = target.attempts[-1]
            updated_att = last_att.model_copy(
                update={
                    "dispatch_stage": "TERMINAL",
                    "candidate_sha": candidate_sha,
                    "checkpoint_id": checkpoint_id,
                    "evidence_root": evidence_root,
                    "review_id": review_id,
                    "review_verdict": review_verdict,
                    "gate_verdict": gate_verdict,
                    "failure_reason": failure_reason,
                    "completed_at": self._clock(),
                }
            )

            if gate_verdict == "PASS" and review_verdict == "PASS":
                next_status = QueuedTaskStatus.COMPLETED
                blocker = None
            elif gate_verdict == "DEFERRED" or review_verdict == "DEFERRED":
                next_status = QueuedTaskStatus.DEFERRED
                blocker = failure_reason or "LIVE_REVIEW_UNVERIFIED"
            elif gate_verdict in ("REVISE", "REVISE_REQUIRED") and review_verdict == "REVISE":
                if target.current_attempt < target.contract.max_attempts:
                    next_status = QueuedTaskStatus.REPAIR_REQUIRED
                    blocker = None
                else:
                    next_status = QueuedTaskStatus.BLOCKED
                    blocker = "RETRY_LIMIT_REACHED"
            else:
                next_status = QueuedTaskStatus.BLOCKED
                blocker = failure_reason or f"Gate={gate_verdict}, Review={review_verdict}"

            updated_target = target.model_copy(
                update={
                    "status": next_status,
                    "active_attempt_id": None,
                    "last_candidate_sha": candidate_sha,
                    "last_evidence_root": evidence_root,
                    "attempts": (*target.attempts[:-1], updated_att),
                    "blocker_reason": blocker,
                }
            )
            before_replace = None
            auth = self._milestone_trust_context
            if (
                is_external_project_milestone(snap.milestone_id)
                and auth
                and auth.expected_revision == 3
            ):
                plan = self._verify_external_snapshot(snap, auth)
                if plan.administrative:
                    from functools import partial

                    from aipc.recovery.administrative import require_current

                    before_replace = partial(require_current, plan, auth)
            self._replace_task(snap, updated_target, before_replace=before_replace)
            return updated_target

    def finalize_deferred_review(self, task_id: str) -> QueuedTaskRecord:
        """Apply an operator-pinned experimental PASS to its original deferred attempt."""
        from aipc.controller.milestone_authorization import (
            _resolve_trusted_record_path,
            load_and_verify_milestone_authorization,
        )
        from aipc.controller.repair_budget import DurableRepairBudgetLedger
        from aipc.review.subscription_reviewer_gate import SubscriptionReviewerGateDecision

        auth, ledger_path = self._milestone_trust_context, self._repair_budget_path
        if auth is None or auth.approved_plan_path is None or ledger_path is None:
            raise ControllerError("Deferred finalization requires signed authority and its Ledger")
        with _acquire_queue_ledger_lock(self, ledger_path):
            snap = self.load()
            task = self._get_task(snap, task_id)
            if not task.attempts or snap.reconciliation_required or task.reconciliation_required:
                raise ControllerError("Deferred attempt is missing or requires reconciliation")
            attempt = task.attempts[-1]
            grant = load_and_verify_milestone_authorization(
                auth,
                phase_id=task.contract.phase_id,
                in_scope_paths=task.contract.in_scope,
                runtime_task_id=task_id,
                runtime_source_sha=attempt.candidate_sha,
            )
            plan_bytes = auth.approved_plan_path.read_bytes()
            if hashlib.sha256(plan_bytes).hexdigest() != grant.record.approved_scope.plan_sha256:
                raise ControllerError("Deferred finalization plan digest mismatch")
            plan = json.loads(plan_bytes)
            if (
                plan.get("action") != "finalize_deferred_review"
                or plan.get("acceptance_mode") != "experimental"
                or grant.aggregate_worker_invocations is not None
                or grant.approval_id != task.contract.approval_id
                or (grant.project_id, grant.milestone_id) != (snap.project_id, snap.milestone_id)
                or (plan.get("attempt_id"), plan.get("operation_id"), plan.get("reservation_id"))
                != (attempt.attempt_id, attempt.operation_id, attempt.reservation_id)
                or plan.get("queue_path") != str(self.path)
                or plan.get("ledger_path") != str(ledger_path)
                or hashlib.sha256(ledger_path.read_bytes()).hexdigest() != plan.get("ledger_sha256")
            ):
                raise ControllerError("Deferred finalization authority or operation mismatch")
            reservation = (
                DurableRepairBudgetLedger(ledger_path)
                .load()
                .reservations.get(attempt.reservation_id)
            )
            if (
                reservation is None
                or reservation.status != "CONSUMED"
                or (reservation.task_id, reservation.operation_id, reservation.consumed_attempt_id)
                != (task_id, attempt.operation_id, attempt.attempt_id)
            ):
                raise ControllerError(
                    "Deferred finalization requires the original consumed reservation"
                )
            receipt_path = _resolve_trusted_record_path(
                Path(plan["gate_receipt_path"]),
                trusted_external_root=auth.trusted_external_root,
                excluded_roots=auth.excluded_roots,
            )
            receipt_bytes = receipt_path.read_bytes()
            if hashlib.sha256(receipt_bytes).hexdigest() != plan.get("gate_receipt_sha256"):
                raise ControllerError("Deferred review receipt digest mismatch")
            receipt = SubscriptionReviewerGateDecision.model_validate_json(receipt_bytes)
            review, gate, audit = (
                receipt.review_result,
                receipt.phase_gate_decision,
                receipt.session_audit,
            )
            if (
                receipt.gate_outcome != "PASS"
                or receipt.task_id != task_id
                or receipt.candidate_commit_sha != attempt.candidate_sha
                or gate is None
                or (gate.project_id, gate.phase_id, gate.attempt)
                != (snap.project_id, task.contract.phase_id, attempt.attempt)
                or audit.worker_agent_id != attempt.worker_id
                or audit.independence_level != "reduced_independence"
            ):
                raise ControllerError("Deferred review receipt is not a bound experimental PASS")
            if (
                task.status == QueuedTaskStatus.COMPLETED
                and attempt.review_id == review.review_id
                and attempt.review_verdict == attempt.gate_verdict == "PASS"
                and attempt.evidence_root == str(receipt_path.parent)
            ):
                return task
            if (
                task.status != QueuedTaskStatus.DEFERRED
                or attempt.review_verdict != "DEFERRED"
                or attempt.gate_verdict != "DEFERRED"
                or not attempt.operation_id
                or not attempt.reservation_id
                or hashlib.sha256(self.path.read_bytes()).hexdigest() != plan.get("queue_sha256")
            ):
                raise ControllerError("Deferred Queue checkpoint mismatch")
            finished = attempt.model_copy(
                update=dict(
                    review_id=review.review_id,
                    review_verdict="PASS",
                    gate_verdict="PASS",
                    evidence_root=str(receipt_path.parent),
                    failure_reason=None,
                    completed_at=self._clock(),
                )
            )
            updated = task.model_copy(
                update=dict(
                    status=QueuedTaskStatus.COMPLETED,
                    blocker_reason=None,
                    last_evidence_root=finished.evidence_root,
                    attempts=(*task.attempts[:-1], finished),
                )
            )
            self._replace_task(snap, updated)
            return updated

    def reconcile_verified_review_pass(self, task_id: str) -> QueuedTaskRecord:
        """Reconcile a blocked/deferred Queue task to COMPLETED from a signed PASS Gate receipt.

        Preserves all prior attempts, reservations, and Ledger consumption counts untouched.
        """
        from aipc.controller.milestone_authorization import (
            _resolve_trusted_record_path,
            load_and_verify_milestone_authorization,
        )
        from aipc.controller.repair_budget import DurableRepairBudgetLedger
        from aipc.review.subscription_reviewer_gate import SubscriptionReviewerGateDecision

        auth, ledger_path = self._milestone_trust_context, self._repair_budget_path
        if auth is None or auth.approved_plan_path is None or ledger_path is None:
            raise ControllerError(
                "Review-pass reconciliation requires signed authority and its Ledger"
            )
        with _acquire_queue_ledger_lock(self, ledger_path):
            snap = self.load()
            task = self._get_task(snap, task_id)
            if not task.attempts or snap.reconciliation_required or task.reconciliation_required:
                raise ControllerError("Attempt is missing or requires crash reconciliation")
            attempt = task.attempts[-1]
            plan_bytes = auth.approved_plan_path.read_bytes()
            plan = json.loads(plan_bytes)
            cand_sha = str(plan.get("candidate_commit_sha") or attempt.candidate_sha or "")
            grant = load_and_verify_milestone_authorization(
                auth,
                phase_id=task.contract.phase_id,
                in_scope_paths=task.contract.in_scope,
                runtime_task_id=task_id,
                runtime_source_sha=cand_sha,
            )
            if hashlib.sha256(plan_bytes).hexdigest() != grant.record.approved_scope.plan_sha256:
                raise ControllerError("Reconciliation plan digest mismatch")
            if (
                plan.get("action") != "reconcile_verified_review_pass"
                or plan.get("governance_version") != "1.4"
                or (grant.project_id, grant.milestone_id) != (snap.project_id, snap.milestone_id)
                or (plan.get("attempt_id"), plan.get("operation_id"), plan.get("reservation_id"))
                != (attempt.attempt_id, attempt.operation_id, attempt.reservation_id)
                or hashlib.sha256(ledger_path.read_bytes()).hexdigest() != plan.get("ledger_sha256")
            ):
                raise ControllerError("Reconciliation authority or operation binding mismatch")
            reservation = (
                DurableRepairBudgetLedger(ledger_path)
                .load()
                .reservations.get(attempt.reservation_id or "")
            )
            if (
                reservation is None
                or reservation.status != "CONSUMED"
                or (reservation.task_id, reservation.operation_id, reservation.consumed_attempt_id)
                != (task_id, attempt.operation_id, attempt.attempt_id)
            ):
                raise ControllerError("Reconciliation requires the original consumed reservation")
            receipt_path = _resolve_trusted_record_path(
                Path(plan["gate_receipt_path"]),
                trusted_external_root=auth.trusted_external_root,
                excluded_roots=auth.excluded_roots,
            )
            receipt_bytes = receipt_path.read_bytes()
            if hashlib.sha256(receipt_bytes).hexdigest() != plan.get("gate_receipt_sha256"):
                raise ControllerError("Reconciliation review receipt digest mismatch")
            receipt = SubscriptionReviewerGateDecision.model_validate_json(receipt_bytes)
            review, gate, audit = (
                receipt.review_result,
                receipt.phase_gate_decision,
                receipt.session_audit,
            )
            if (
                receipt.gate_outcome != "PASS"
                or receipt.task_id != task_id
                or receipt.candidate_commit_sha != cand_sha
                or review is None
                or gate is None
                or (gate.project_id, gate.phase_id, gate.attempt)
                != (snap.project_id, task.contract.phase_id, attempt.attempt)
                or audit.worker_agent_id != attempt.worker_id
            ):
                raise ControllerError("Reconciliation receipt is not a bound PASS decision")
            if (
                task.status == QueuedTaskStatus.COMPLETED
                and attempt.review_id == review.review_id
                and attempt.review_verdict == attempt.gate_verdict == "PASS"
                and attempt.candidate_sha == cand_sha
                and attempt.evidence_root == str(receipt_path.parent)
            ):
                return task
            if (
                task.status
                not in (
                    QueuedTaskStatus.BLOCKED,
                    QueuedTaskStatus.DEFERRED,
                    QueuedTaskStatus.REPAIR_REQUIRED,
                )
                or not attempt.operation_id
                or not attempt.reservation_id
                or hashlib.sha256(self.path.read_bytes()).hexdigest() != plan.get("queue_sha256")
            ):
                raise ControllerError("Reconciliation Queue checkpoint mismatch")
            finished = attempt.model_copy(
                update=dict(
                    candidate_sha=cand_sha,
                    review_id=review.review_id,
                    review_verdict="PASS",
                    gate_verdict="PASS",
                    evidence_root=str(receipt_path.parent),
                    failure_reason=None,
                    completed_at=self._clock(),
                )
            )
            updated = task.model_copy(
                update=dict(
                    status=QueuedTaskStatus.COMPLETED,
                    blocker_reason=None,
                    last_candidate_sha=cand_sha,
                    last_evidence_root=finished.evidence_root,
                    attempts=(*task.attempts[:-1], finished),
                )
            )
            self._replace_task(snap, updated)
            return updated

    def clear_reconciliation_blocker(
        self,
        *,
        resolved_by: str,
        note: str,
        task_ids: Sequence[str] = (),
    ) -> TaskQueueSnapshot:
        """Explicitly clear queue/task reconciliation blockers after human reconciliation."""
        clean_resolver = resolved_by.strip() if isinstance(resolved_by, str) else ""
        clean_note = note.strip() if isinstance(note, str) else ""
        if not clean_resolver:
            raise ControllerError("clear_reconciliation_blocker requires a non-blank resolved_by")
        if not clean_note:
            raise ControllerError("clear_reconciliation_blocker requires a non-blank note")
        assert_no_secrets({"resolved_by": clean_resolver, "note": clean_note})

        with _acquire_queue_ledger_lock(self, self._repair_budget_path):
            snap = self.load()
            target_ids = set(task_ids)
            known_ids = {t.contract.task_id for t in snap.tasks}
            unknown = sorted(target_ids - known_ids)
            if unknown:
                raise ControllerError(
                    f"clear_reconciliation_blocker received unknown task_id(s): {unknown}"
                )

            updated_tasks: list[QueuedTaskRecord] = []
            for task in snap.tasks:
                if task.contract.task_id in target_ids and (
                    task.status == QueuedTaskStatus.RECONCILIATION_REQUIRED
                    or task.reconciliation_required
                ):
                    reset_status = (
                        QueuedTaskStatus.REPAIR_REQUIRED
                        if task.current_attempt > 0
                        else QueuedTaskStatus.ELIGIBLE
                    )
                    updated_tasks.append(
                        task.model_copy(
                            update={
                                "status": reset_status,
                                "active_attempt_id": None,
                                "reconciliation_required": False,
                                "reconciliation_reason": None,
                                "blocker_reason": None,
                            }
                        )
                    )
                else:
                    updated_tasks.append(task)

            cleared = self._refresh_eligibility(
                snap.model_copy(
                    update={
                        "reconciliation_required": False,
                        "reconciliation_reasons": (),
                        "unresolved_reservation_ids": (),
                        "tasks": tuple(updated_tasks),
                        "updated_at": self._clock(),
                    }
                )
            )
            self._save(cleared)
            return cleared

    def _get_task(self, snap: TaskQueueSnapshot, task_id: str) -> QueuedTaskRecord:
        for item in snap.tasks:
            if item.contract.task_id == task_id:
                return item
        raise ControllerError(f"unknown task_id '{task_id}'")

    def _replace_task(
        self, snap: TaskQueueSnapshot, updated: QueuedTaskRecord, *, before_replace=None
    ) -> None:
        replaced = tuple(
            updated if item.contract.task_id == updated.contract.task_id else item
            for item in snap.tasks
        )
        refreshed = self._refresh_eligibility(
            snap.model_copy(update={"tasks": replaced, "updated_at": self._clock()})
        )
        if before_replace is None:
            self._save(refreshed)
        else:
            self._save(refreshed, before_replace=before_replace)


class ConsistencyReconciliationResult(CanonicalRecord):
    """Structured outcome of reconciling task queue and repair budget ledger."""

    status: Literal["CONSISTENT", "RECONCILED_ORPHANS", "RECONCILIATION_REQUIRED"]
    released_reservation_ids: tuple[str, ...] = ()
    escalated_task_ids: tuple[str, ...] = ()
    reasons: tuple[str, ...] = ()

    @property
    def passed(self) -> bool:
        """Return True when reconciliation did not require manual escalation."""
        return self.status != "RECONCILIATION_REQUIRED"


def _clean_non_empty_str(value: object) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        return stripped if stripped else None
    return None


def _task_never_dispatched(task: QueuedTaskRecord | None) -> bool:
    """Return True only when canonical queue state proves dispatch never occurred."""
    if task is None:
        return False
    status_val = (
        task.status.value if isinstance(task.status, QueuedTaskStatus) else str(task.status)
    )
    return (
        status_val in (QueuedTaskStatus.PENDING.value, QueuedTaskStatus.ELIGIBLE.value, "QUEUED")
        and task.current_attempt == 0
        and not task.attempts
        and task.active_attempt_id is None
        and task.operation_id is None
        and not task.reconciliation_required
    )


def reconcile_queue_and_budget_consistency(
    queue: PersistentTaskQueue,
    ledger: object,
) -> ConsistencyReconciliationResult:
    """Reconcile PersistentTaskQueue and DurableRepairBudgetLedger state fail-closed.

    - Releases orphan RESERVED ledger entries ONLY when canonical queue state proves
      the task exists in queue and dispatch never occurred (pre-dispatch with zero
      attempt/claim history), revalidated under the shared queue/ledger lock.
    - Escalates missing tasks or RUNNING/post-dispatch tasks with RESERVED, ambiguous,
      or missing/mismatched operation_id or attempt_id entries to RECONCILIATION_REQUIRED
      without releasing RESERVED budget or auto-resetting counters, persisting a durable
      queue-level reconciliation blocker in canonical_queue.json.
    - Leaves healthy COMPLETED/CONSUMED pairs consistent.
    """
    with contextlib.ExitStack() as lock_stack:
        lock_stack.enter_context(_acquire_queue_ledger_lock(queue, ledger))
        lock_stack.enter_context(_acquire_queue_ledger_lock(None, ledger))

        snap = queue.load()
        ledger_state = ledger.load()  # type: ignore[attr-defined]
        if ledger_state.project_id != snap.project_id:
            raise ControllerError("Queue and budget ledger belong to different projects")
        tasks_by_id = {t.contract.task_id: t for t in snap.tasks}

        reserved_by_task_id: dict[str, list[str]] = {}
        released_ids: list[str] = []
        escalated_ids: list[str] = []
        unresolved_res_ids: list[str] = list(snap.unresolved_reservation_ids)
        reasons: list[str] = []

        if snap.reconciliation_required:
            reasons.extend(r for r in snap.reconciliation_reasons if r not in reasons)

        for res_id, res in ledger_state.reservations.items():
            if res.status not in ("RESERVED", "CONSUMED"):
                continue
            task = tasks_by_id.get(res.task_id)
            if task is None:
                if res.task_id not in escalated_ids:
                    escalated_ids.append(res.task_id)
                if res_id not in unresolved_res_ids:
                    unresolved_res_ids.append(res_id)
                missing_reason = (
                    f"RECONCILIATION_REQUIRED: active {res.status} ledger entry '{res_id}' "
                    f"references missing task '{res.task_id}' absent from canonical_queue.json"
                )
                if missing_reason not in reasons:
                    reasons.append(missing_reason)
                continue
            if res.status != "RESERVED":
                continue
            if _task_never_dispatched(task):
                latest_snap = queue.load()
                latest_tasks_by_id = {t.contract.task_id: t for t in latest_snap.tasks}
                latest_task = latest_tasks_by_id.get(res.task_id)
                snap = latest_snap
                tasks_by_id = latest_tasks_by_id
                if latest_task is None:
                    if res.task_id not in escalated_ids:
                        escalated_ids.append(res.task_id)
                    if res_id not in unresolved_res_ids:
                        unresolved_res_ids.append(res_id)
                    missing_reason = (
                        f"RECONCILIATION_REQUIRED: active {res.status} ledger entry '{res_id}' "
                        f"references missing task '{res.task_id}' absent from canonical_queue.json"
                    )
                    if missing_reason not in reasons:
                        reasons.append(missing_reason)
                elif _task_never_dispatched(latest_task):
                    if (
                        res.bucket in ("OUTER_REPAIR", "INITIAL_DISPATCH", "RECOVERY_DISPATCH")
                        and res_id not in latest_snap.unresolved_reservation_ids
                    ):
                        ledger.release_attempt_budget(  # type: ignore[attr-defined]
                            reservation_id=res_id,
                            reason="orphan_reserved_task_not_in_progress",
                            **(
                                {"trust_context": queue._policy_trust_context}
                                if getattr(queue, "_policy_trust_context", None) is not None
                                else {}
                            ),
                        )
                        released_ids.append(res_id)
                        reasons.append(
                            f"Released orphan RESERVED reservation '{res_id}' "
                            f"for task '{res.task_id}'"
                        )
                    else:
                        if not (
                            latest_snap.reconciliation_required
                            and res_id in latest_snap.unresolved_reservation_ids
                        ):
                            reserved_by_task_id.setdefault(res.task_id, []).append(res_id)
                        if res_id not in unresolved_res_ids:
                            unresolved_res_ids.append(res_id)
                        if res.task_id not in escalated_ids:
                            escalated_ids.append(res.task_id)
                        if res_id not in latest_snap.unresolved_reservation_ids:
                            non_outer_reason = (
                                f"RECONCILIATION_REQUIRED: never-dispatched task '{res.task_id}' "
                                f"has non-releasable {res.bucket} RESERVED ledger entry '{res_id}'"
                            )
                            if non_outer_reason not in reasons:
                                reasons.append(non_outer_reason)
                else:
                    reserved_by_task_id.setdefault(res.task_id, []).append(res_id)
            else:
                reserved_by_task_id.setdefault(res.task_id, []).append(res_id)

        if released_ids:
            ledger_state = ledger.load()  # type: ignore[attr-defined]

        updated_tasks: list[QueuedTaskRecord] = []

        for task in snap.tasks:
            tid = task.contract.task_id
            if (
                task.status == QueuedTaskStatus.RECONCILIATION_REQUIRED
                or task.reconciliation_required
            ):
                if tid not in escalated_ids:
                    escalated_ids.append(tid)
                if task.reconciliation_reason and task.reconciliation_reason not in reasons:
                    reasons.append(task.reconciliation_reason)
                for res_id in reserved_by_task_id.get(tid, ()):
                    if res_id not in unresolved_res_ids:
                        unresolved_res_ids.append(res_id)
                updated_tasks.append(task)
                continue

            if task.status == QueuedTaskStatus.RUNNING:
                active_res = [
                    r
                    for r in ledger_state.reservations.values()
                    if r.task_id == tid and r.status in ("RESERVED", "CONSUMED")
                ]
                reserved_res = [r for r in active_res if r.status == "RESERVED"]
                task_op_id = _clean_non_empty_str(task.operation_id)
                att_op_id = (
                    _clean_non_empty_str(task.attempts[-1].operation_id) if task.attempts else None
                )
                task_att_id = _clean_non_empty_str(task.active_attempt_id)
                att_att_id = (
                    _clean_non_empty_str(task.attempts[-1].attempt_id) if task.attempts else None
                )
                att_res_id = (
                    _clean_non_empty_str(getattr(task.attempts[-1], "reservation_id", None))
                    if task.attempts
                    else None
                )
                op_id = task_op_id or att_op_id
                att_id = task_att_id or att_att_id

                esc_reason: str | None = None
                if reserved_res:
                    res_list = [r.reservation_id for r in reserved_res]
                    for res_id in res_list:
                        if res_id not in unresolved_res_ids:
                            unresolved_res_ids.append(res_id)
                    esc_reason = (
                        f"RECONCILIATION_REQUIRED: IN_PROGRESS task '{tid}' has unfinalized "
                        f"RESERVED ledger entries {res_list}"
                    )
                elif task_op_id is not None and att_op_id is not None and task_op_id != att_op_id:
                    esc_reason = (
                        f"RECONCILIATION_REQUIRED: IN_PROGRESS task '{tid}' operation_id "
                        f"'{task_op_id}' mismatches attempt record '{att_op_id}'"
                    )
                elif (
                    task_att_id is not None and att_att_id is not None and task_att_id != att_att_id
                ):
                    esc_reason = (
                        f"RECONCILIATION_REQUIRED: IN_PROGRESS task '{tid}' active_attempt_id "
                        f"'{task_att_id}' mismatches attempt record '{att_att_id}'"
                    )
                elif not op_id:
                    esc_reason = (
                        f"RECONCILIATION_REQUIRED: IN_PROGRESS task '{tid}' is missing operation_id"
                    )
                elif not att_id:
                    esc_reason = (
                        f"RECONCILIATION_REQUIRED: IN_PROGRESS task '{tid}' is missing attempt_id"
                    )
                else:
                    matching = [
                        r for r in active_res if r.status == "CONSUMED" and r.operation_id == op_id
                    ]
                    if not matching:
                        esc_reason = (
                            f"RECONCILIATION_REQUIRED: IN_PROGRESS task '{tid}' operation_id "
                            f"'{op_id}' is missing or mismatched in budget ledger"
                        )
                    elif len(matching) > 1:
                        esc_reason = (
                            f"RECONCILIATION_REQUIRED: IN_PROGRESS task '{tid}' has ambiguous "
                            f"multiple ledger entries for operation_id '{op_id}'"
                        )
                    else:
                        res_att = _clean_non_empty_str(matching[0].attempt_id)
                        if not res_att:
                            res_att = _clean_non_empty_str(matching[0].consumed_attempt_id)
                        if not res_att:
                            esc_reason = (
                                f"RECONCILIATION_REQUIRED: IN_PROGRESS task '{tid}' ledger entry "
                                f"'{matching[0].reservation_id}' is missing attempt_id"
                            )
                        elif res_att != att_id:
                            esc_reason = (
                                f"RECONCILIATION_REQUIRED: IN_PROGRESS task '{tid}' attempt_id "
                                f"'{att_id}' mismatches ledger '{res_att}'"
                            )
                        elif att_res_id is not None and att_res_id != matching[0].reservation_id:
                            esc_reason = (
                                f"RECONCILIATION_REQUIRED: IN_PROGRESS task '{tid}' attempt "
                                f"reservation_id '{att_res_id}' mismatches ledger "
                                f"'{matching[0].reservation_id}'"
                            )

                if esc_reason is not None:
                    if tid not in escalated_ids:
                        escalated_ids.append(tid)
                    if esc_reason not in reasons:
                        reasons.append(esc_reason)
                    updated_tasks.append(
                        task.model_copy(
                            update={
                                "status": QueuedTaskStatus.RECONCILIATION_REQUIRED,
                                "reconciliation_required": True,
                                "reconciliation_reason": esc_reason,
                                "blocker_reason": esc_reason,
                            }
                        )
                    )
                else:
                    updated_tasks.append(task)
            elif tid in reserved_by_task_id:
                res_list = reserved_by_task_id[tid]
                for res_id in res_list:
                    if res_id not in unresolved_res_ids:
                        unresolved_res_ids.append(res_id)
                esc_reason = (
                    f"RECONCILIATION_REQUIRED: task '{tid}' (status={task.status}) has "
                    f"unfinalized RESERVED ledger entries {res_list}"
                )
                if tid not in escalated_ids:
                    escalated_ids.append(tid)
                if esc_reason not in reasons:
                    reasons.append(esc_reason)
                updated_tasks.append(
                    task.model_copy(
                        update={
                            "status": QueuedTaskStatus.RECONCILIATION_REQUIRED,
                            "reconciliation_required": True,
                            "reconciliation_reason": esc_reason,
                            "blocker_reason": esc_reason,
                        }
                    )
                )
            else:
                updated_tasks.append(task)

        has_blocker = bool(escalated_ids or unresolved_res_ids or snap.reconciliation_required)
        merged_reasons = (
            tuple(
                dict.fromkeys(
                    r
                    for r in (*snap.reconciliation_reasons, *reasons)
                    if isinstance(r, str) and r.strip()
                )
            )
            if has_blocker
            else snap.reconciliation_reasons
        )
        merged_unresolved = (
            tuple(dict.fromkeys(unresolved_res_ids))
            if has_blocker
            else snap.unresolved_reservation_ids
        )
        new_tasks = tuple(updated_tasks)
        state_changed = (
            has_blocker != snap.reconciliation_required
            or merged_reasons != snap.reconciliation_reasons
            or merged_unresolved != snap.unresolved_reservation_ids
            or new_tasks != snap.tasks
        )
        if state_changed:
            queue._save(
                snap.model_copy(
                    update={
                        "reconciliation_required": has_blocker,
                        "reconciliation_reasons": merged_reasons,
                        "unresolved_reservation_ids": merged_unresolved,
                        "tasks": new_tasks,
                        "updated_at": queue._clock(),
                    }
                )
            )

        status: Literal["CONSISTENT", "RECONCILED_ORPHANS", "RECONCILIATION_REQUIRED"]
        if has_blocker:
            status = "RECONCILIATION_REQUIRED"
        elif released_ids:
            status = "RECONCILED_ORPHANS"
        else:
            status = "CONSISTENT"

        return ConsistencyReconciliationResult(
            status=status,
            released_reservation_ids=tuple(released_ids),
            escalated_task_ids=tuple(escalated_ids),
            reasons=tuple(dict.fromkeys(reasons)),
        )


__all__ = [
    "ApprovedTaskContract",
    "ConsistencyReconciliationResult",
    "MilestoneAuthorizationEvidence",
    "PersistentTaskQueue",
    "QueuedTaskRecord",
    "QueuedTaskStatus",
    "TaskAttemptLedger",
    "TaskQueueSnapshot",
    "load_milestone_authorization_evidence",
    "persist_milestone_authorization_evidence",
    "reconcile_queue_and_budget_consistency",
    "verify_milestone_authorization_scope",
    "verify_milestone_c_authorization_scope",
]
