"""Private review/gate contracts; canonical and public schemas remain unchanged."""

from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import Field, StrictBool, StrictInt, model_serializer, model_validator

from aipc.domain.enums import ReviewVerdict
from aipc.domain.models import (
    AgentResult,
    CanonicalRecord,
    NonBlank,
    PositiveInt,
    ReviewResult,
    TaskRequest,
    TestSummary,
    Timestamp,
)
from aipc.evidence.models import DockerCriterion, EvidenceBundle
from aipc.evidence.paths import relative_path
from aipc.project.models import ProjectDefinition
from aipc.project.state_models import ProjectState
from aipc.version.models import CheckpointMetadata, StableCheckpointAuthorization

Digest = Annotated[str, Field(strict=True, pattern=r"^[0-9a-f]{64}$")]


class PhaseReviewStage(StrEnum):
    NOT_STARTED = "NOT_STARTED"
    RUNNING = "RUNNING"
    AWAITING_REVIEW = "AWAITING_REVIEW"


class CriterionRule(CanonicalRecord):
    criterion_id: NonBlank
    kind: Literal["tests", "artifact", "file_changed", "native_docker"]
    target: NonBlank | None = None
    minimum_passed: PositiveInt = 1
    docker: DockerCriterion | None = None

    @model_serializer(mode="wrap")
    def omit_absent_docker_requirement(self, handler):
        data = handler(self)
        if self.docker is None:
            data.pop("docker", None)
        return data

    @model_validator(mode="after")
    def valid_rule(self) -> Self:
        if (self.kind == "native_docker") != (self.docker is not None):
            raise ValueError("native Docker evaluator requires a typed criterion")
        if self.docker is not None and self.docker.criterion_id != self.criterion_id:
            raise ValueError("Docker criterion identity mismatch")
        if self.kind in ("tests", "native_docker"):
            if self.target is not None:
                raise ValueError("test rules have no target")
        elif self.target is None:
            raise ValueError("artifact/file rules require an explicit target")
        elif self.kind == "file_changed":
            relative_path(self.target)
        return self


class _ReviewInputs(CanonicalRecord):
    project: ProjectDefinition
    state: ProjectState
    task: TaskRequest
    evidence_root: NonBlank
    checkpoint: CheckpointMetadata
    phase_stage: PhaseReviewStage
    rules: tuple[CriterionRule, ...] = ()
    require_optional: StrictBool = False
    blockers: tuple[NonBlank, ...] = ()
    max_artifact_bytes: Annotated[StrictInt, Field(ge=1, le=16 * 1024 * 1024)] = 16 * 1024 * 1024
    max_total_bytes: Annotated[StrictInt, Field(ge=1, le=64 * 1024 * 1024)] = 64 * 1024 * 1024
    required_review_evidence: tuple[NonBlank, ...] = ()

    @model_serializer(mode="wrap")
    def omit_absent_review_requirements(self, handler):
        data = handler(self)
        if not self.required_review_evidence:
            data.pop("required_review_evidence", None)
        return data


class ReviewContext(_ReviewInputs):
    agent_result: AgentResult
    evidence: EvidenceBundle
    recovery_approval_id: NonBlank | None = None

    @model_serializer(mode="wrap")
    def omit_absent_review_authority(self, handler):
        data = handler(self)
        if not self.required_review_evidence:
            data.pop("required_review_evidence", None)
        if self.recovery_approval_id is None:
            data.pop("recovery_approval_id", None)
        return data


def awaiting_authorized_review(context: "_ReviewInputs") -> bool:
    if context.phase_stage != PhaseReviewStage.AWAITING_REVIEW:
        return False
    if isinstance(context, ReviewContext) and context.recovery_approval_id is not None:
        # checked_context has already authenticated this exact terminal subject.
        return context.state.status == "FAILED"
    return context.state.status == "RUNNING"


CommitSHA = Annotated[str, Field(strict=True, pattern=r"^[0-9a-f]{40}$")]


class ReleaseContribution(CanonicalRecord):
    parent_sha: CommitSHA
    tip_sha: CommitSHA
    kind: Literal["historical_aggregate", "supervisor_maintenance"]
    author_id: NonBlank
    author_provider: NonBlank
    author_session_id: NonBlank
    changed_paths: tuple[NonBlank, ...] = Field(min_length=1)
    attribution_sha256: Digest

    @model_validator(mode="after")
    def verify_contribution_shape(self) -> Self:
        if (
            self.parent_sha == self.tip_sha
            or tuple(sorted(set(self.changed_paths))) != self.changed_paths
            or any(relative_path(path).as_posix() != path for path in self.changed_paths)
        ):
            raise ValueError("invalid release contribution range or changed paths")
        return self


class ReleaseReviewGroup(CanonicalRecord):
    group_id: Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{0,47}$")]
    risk: Literal["high", "focused"]
    rationale: Annotated[NonBlank, Field(max_length=500)]
    paths: tuple[NonBlank, ...] = Field(min_length=1)


class PersonalReleaseReviewPlan(CanonicalRecord):
    contract: Literal["PTM-2"]
    groups: tuple[ReleaseReviewGroup, ...] = Field(min_length=1, max_length=32)

    @model_validator(mode="after")
    def unique_groups_and_paths(self) -> Self:
        ids = [group.group_id for group in self.groups]
        paths = [path for group in self.groups for path in group.paths]
        if len(set(ids)) != len(ids) or len(set(paths)) != len(paths):
            raise ValueError("release review groups must partition the paths without duplicates")
        return self


class BootstrapEvidence(CanonicalRecord):
    """Truthful Supervisor authorship and exact source-bound verification claims."""

    task_id: NonBlank
    author_id: NonBlank
    author_provider: NonBlank
    author_session_id: NonBlank
    baseline_sha: CommitSHA
    candidate_sha: CommitSHA
    allowed_paths: tuple[NonBlank, ...] = Field(min_length=1)
    tests: TestSummary
    contribution_manifest_version: Literal["1.0"] | None = None
    contributions: tuple[ReleaseContribution, ...] = ()
    review_plan: PersonalReleaseReviewPlan | None = None

    @model_serializer(mode="wrap")
    def preserve_single_author_encoding(self, handler):
        data = handler(self)
        if not self.contributions:
            data.pop("contributions", None)
            data.pop("contribution_manifest_version", None)
        if self.review_plan is None:
            data.pop("review_plan", None)
        return data

    @property
    def contributing_sessions(self) -> tuple[str, ...]:
        return tuple(
            dict.fromkeys(
                (self.author_session_id, *(c.author_session_id for c in self.contributions))
            )
        )

    @model_validator(mode="after")
    def validate_paths(self) -> Self:
        if len({relative_path(p).as_posix() for p in self.allowed_paths}) != len(
            self.allowed_paths
        ):
            raise ValueError("bootstrap file paths must be unique")
        if any(relative_path(p).as_posix() != p for p in self.allowed_paths):
            raise ValueError("bootstrap file paths must be canonical")
        if bool(self.contributions) != (self.contribution_manifest_version is not None):
            raise ValueError("release contributions require an explicit manifest version")
        if self.contributions:
            parent = self.baseline_sha
            seen = {parent}
            for contribution in self.contributions:
                if contribution.parent_sha != parent or contribution.tip_sha in seen:
                    raise ValueError("release contributions must be contiguous and nonoverlapping")
                parent = contribution.tip_sha
                seen.add(parent)
            if parent != self.candidate_sha:
                raise ValueError("release contributions must reach the candidate")
            current = self.contributions[-1]
            if (
                current.kind != "supervisor_maintenance"
                or (current.author_id, current.author_provider, current.author_session_id)
                != (self.author_id, self.author_provider, self.author_session_id)
                or any(c.kind == "historical_aggregate" for c in self.contributions[1:])
            ):
                raise ValueError(
                    "release submission must preserve historical and current authorship"
                )
        return self


class BootstrapReviewPreparation(_ReviewInputs):
    bootstrap: BootstrapEvidence


class BootstrapReviewContext(BootstrapReviewPreparation):
    evidence: EvidenceBundle


ReviewSubject = ReviewContext | BootstrapReviewContext


class BoundReview(CanonicalRecord):
    review: ReviewResult
    context_digest: Digest
    review_digest: Digest
    authority: NonBlank
    provenance: "ReviewProvenance"


class ReviewProvenance(CanonicalRecord):
    project_id: NonBlank
    run_id: NonBlank
    phase_id: NonBlank
    attempt: PositiveInt
    task_id: NonBlank
    attempt_checkpoint_id: NonBlank
    git_commit: NonBlank
    agent_result_digest: Digest | None = None
    bootstrap_evidence_digest: Digest | None = None
    evidence_digest: Digest

    @model_validator(mode="after")
    def exactly_one_subject_digest(self) -> Self:
        if (self.agent_result_digest is None) == (self.bootstrap_evidence_digest is None):
            raise ValueError("review provenance requires exactly one typed subject digest")
        return self

    @model_serializer(mode="wrap")
    def omit_unused_digest(self, handler):
        data = handler(self)
        unused = (
            "agent_result_digest"
            if self.agent_result_digest is None
            else "bootstrap_evidence_digest"
        )
        data.pop(unused, None)
        return data


class GateAction(StrEnum):
    MARK_PHASE_PASS = "MARK_PHASE_PASS"
    CREATE_STABLE_CHECKPOINT = "CREATE_STABLE_CHECKPOINT"
    ADVANCE_TO_NEXT_PHASE = "ADVANCE_TO_NEXT_PHASE"
    REPAIR_CURRENT_PHASE = "REPAIR_CURRENT_PHASE"
    HUMAN_RESOLUTION = "HUMAN_RESOLUTION"
    RESOLVE_REVIEW_INFRASTRUCTURE = "RESOLVE_REVIEW_INFRASTRUCTURE"


class PhaseGateDecision(CanonicalRecord):
    verdict: ReviewVerdict
    project_id: NonBlank
    phase_id: NonBlank
    attempt: PositiveInt
    task_id: NonBlank
    review_id: NonBlank
    actions: tuple[GateAction, ...]
    next_phase_allowed: StrictBool
    stable_checkpoint_allowed: StrictBool
    repair_required: StrictBool
    human_intervention_required: StrictBool
    reasons: tuple[str, ...]
    failed_criteria: tuple[NonBlank, ...]
    required_fixes: tuple[str, ...]
    stable_authorization: StableCheckpointAuthorization | None = None


PTM3CheckStatus = Literal["PASS", "FAIL"]
PTM3ReleaseState = Literal[
    "QUALIFICATION_FAILED",
    "READY_FOR_COMMANDER_ACCEPTANCE",
    "RELEASE_ACCEPTED",
]
PTM3NextAuthorizedAction = Literal[
    "COMMANDER_RELEASE_ACCEPTANCE",
    "HUMAN_MANUAL_STABLE_PROMOTION",
    "HALT_ON_BLOCKER",
]


class PTM3DeterministicCheckRecord(CanonicalRecord):
    """Exact-source deterministic check entry bound to an immutable artifact digest."""

    check_id: NonBlank
    status: PTM3CheckStatus
    exact_sha_bound: StrictBool = True
    candidate_sha: CommitSHA | None = None
    artifact_path: NonBlank
    artifact_sha256: Digest
    summary: NonBlank

    @model_validator(mode="after")
    def validate_sha_binding(self) -> Self:
        if self.exact_sha_bound and self.candidate_sha is None:
            raise ValueError("exact_sha_bound check requires candidate_sha")
        return self


class PTM3AdvisoryReviewRecord(CanonicalRecord):
    """Advisory Development Review record separate from historical bootstrap claims."""

    invocation_number: PositiveInt
    provider: NonBlank
    model: NonBlank
    session_id: NonBlank
    independence_level: Literal["cross_provider", "reduced_independence"]
    reviewed_revision: NonBlank
    review_scope: NonBlank
    outcome: Literal["NO_BLOCKERS", "FINDINGS_REPORTED"]
    receipt_sha256: Digest


class PTM3FindingDisposition(CanonicalRecord):
    """Explicit disposition for known historical or development findings."""

    finding_id: NonBlank
    source: NonBlank
    classification: Literal[
        "BUG",
        "REGRESSION",
        "EVIDENCE_ERROR",
        "SECURITY_OR_DATA_INTEGRITY_FAILURE",
        "IMPROVEMENT",
        "NEW_REQUIREMENT",
        "OPERATIONAL_CREDENTIAL_BOUNDARY_DEFECT",
        "OPERATIONAL_PROCESS_OWNERSHIP_DEFECT",
        "REVIEW_EVIDENCE_ACCESS_GAP",
        "STAGE_BOUNDARY_ASSURANCE_OBSERVATION",
    ]
    blocking: StrictBool
    disposition: Literal[
        "RESOLVED",
        "VERIFIED_APPLICABLE",
        "PRESERVED_CHRONOLOGY",
        "DEFERRED_BACKLOG",
        "OPEN_BLOCKING",
        "DISPUTED",
    ]
    resolution_summary: NonBlank
    evidence_ref: NonBlank | None = None
    evidence_sha256: Digest | None = None


class PTM3HistoricalReviewPin(CanonicalRecord):
    """Independently pinned immutable historical Review #10/#11 identity anchor."""

    review_number: Literal[10, 11]
    candidate_sha: CommitSHA
    receipt_sha256: Digest
    anchor_sha256: Digest


class PTM3DeterministicReleaseContract(CanonicalRecord):
    """Explicit PTM-3 deterministic Engine release qualification contract."""

    contract_version: Literal["PTM-3"] = "PTM-3"
    project_id: NonBlank
    release_id: NonBlank
    candidate_sha: CommitSHA
    pinned_stable_sha: CommitSHA
    source_branch: NonBlank
    changed_files: tuple[NonBlank, ...] = Field(min_length=1)
    mandatory_checks: tuple[PTM3DeterministicCheckRecord, ...] = Field(min_length=1)
    advisory_reviews: tuple[PTM3AdvisoryReviewRecord, ...] = ()
    required_finding_ids: tuple[NonBlank, ...] = ()
    finding_dispositions: tuple[PTM3FindingDisposition, ...] = ()
    historical_review_pins: tuple[PTM3HistoricalReviewPin, ...] = ()
    operating_restrictions: tuple[NonBlank, ...] = Field(min_length=1)
    residual_risks: tuple[NonBlank, ...] = Field(min_length=1)
    historical_review_outcomes_preserved: StrictBool = True
    release_qualification_digest: Digest

    @model_validator(mode="after")
    def validate_paths_and_uniqueness(self) -> Self:
        if tuple(sorted(set(self.changed_files))) != self.changed_files or any(
            relative_path(path).as_posix() != path for path in self.changed_files
        ):
            raise ValueError("PTM-3 changed_files must be sorted unique canonical paths")
        check_ids = [check.check_id for check in self.mandatory_checks]
        if len(set(check_ids)) != len(check_ids):
            raise ValueError("PTM-3 mandatory_checks must not contain duplicate check_id entries")
        if len(set(self.required_finding_ids)) != len(self.required_finding_ids):
            raise ValueError("PTM-3 required_finding_ids must not contain duplicates")
        return self


class PTM3CommanderReleaseAcceptance(CanonicalRecord):
    """Authenticated Commander acceptance payload bound to an exact PTM-3 qualification."""

    purpose: Literal["AIPC_PTM3_COMMANDER_RELEASE_ACCEPTANCE_V1"] = (
        "AIPC_PTM3_COMMANDER_RELEASE_ACCEPTANCE_V1"
    )
    contract_version: Literal["PTM-3"] = "PTM-3"
    commander_id: NonBlank
    acceptance_id: NonBlank
    project_id: NonBlank
    release_id: NonBlank
    candidate_sha: CommitSHA
    pinned_stable_sha: CommitSHA
    release_qualification_digest: Digest
    accepted_at: Timestamp
    expires_at: Timestamp
    decision: Literal["RELEASE_ACCEPTED"] = "RELEASE_ACCEPTED"
    allow_auto_promote_stable: Literal[False] = False

    @model_validator(mode="after")
    def validate_window(self) -> Self:
        from datetime import timedelta

        if not timedelta(0) < self.expires_at - self.accepted_at <= timedelta(days=7):
            raise ValueError("invalid PTM-3 Commander acceptance validity window")
        return self


class SignedPTM3CommanderReleaseAcceptance(CanonicalRecord):
    acceptance: PTM3CommanderReleaseAcceptance
    hmac_sha256: Digest


class PTM3ReleaseQualificationResult(CanonicalRecord):
    """Deterministic native Engine release evaluation without whole-engine AI PASS."""

    contract_version: Literal["PTM-3"] = "PTM-3"
    project_id: NonBlank
    release_id: NonBlank
    candidate_sha: CommitSHA
    pinned_stable_sha: CommitSHA
    release_state: PTM3ReleaseState
    deterministic_qualification_passed: StrictBool
    commander_acceptance_verified: StrictBool
    mandatory_whole_engine_ai_pass_required: Literal[False] = False
    historical_review_outcomes_preserved: StrictBool
    auto_promote_stable_performed: Literal[False] = False
    manual_stable_promotion_required: Literal[True] = True
    release_qualification_digest: Digest
    next_authorized_action: PTM3NextAuthorizedAction
    verified_check_ids: tuple[NonBlank, ...] = ()
    blockers: tuple[NonBlank, ...] = ()
