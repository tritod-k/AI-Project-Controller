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
)
from aipc.evidence.models import EvidenceBundle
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
    kind: Literal["tests", "artifact", "file_changed"]
    target: NonBlank | None = None
    minimum_passed: PositiveInt = 1

    @model_validator(mode="after")
    def valid_rule(self) -> Self:
        if self.kind == "tests":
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


class ReviewContext(_ReviewInputs):
    agent_result: AgentResult
    evidence: EvidenceBundle


CommitSHA = Annotated[str, Field(strict=True, pattern=r"^[0-9a-f]{40}$")]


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

    @model_validator(mode="after")
    def validate_paths(self) -> Self:
        if len({relative_path(p).as_posix() for p in self.allowed_paths}) != len(
            self.allowed_paths
        ):
            raise ValueError("bootstrap file paths must be unique")
        if any(relative_path(p).as_posix() != p for p in self.allowed_paths):
            raise ValueError("bootstrap file paths must be canonical")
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
