"""Authenticate an externally enrolled reviewer before submitting to PhaseGate."""

import hashlib
import hmac
import json
import os
from datetime import UTC, datetime
from pathlib import Path

from pydantic import AwareDatetime

from aipc.controller.milestone_authorization import load_operator_hmac_key
from aipc.domain.models import CanonicalRecord, NonBlank, ReviewResult
from aipc.evidence.paths import authorized_root
from aipc.review.context import checked_context, context_fingerprint, digest, review_provenance
from aipc.review.errors import ReviewContextError
from aipc.review.gate import PhaseGate
from aipc.review.models import Digest, PhaseGateDecision, ReviewContext, ReviewProvenance
from aipc.review.reviewer import bind_review


class HumanReviewAssignment(CanonicalRecord):
    """Enrollment and scope pinned by the trusted controller outside the candidate."""

    assignment_id: NonBlank
    reviewer_id: NonBlank
    excluded_actor_ids: tuple[NonBlank, ...]
    provenance: ReviewProvenance
    context_digest: Digest
    key_sha256: Digest
    expires_at: AwareDatetime


class HumanReviewRecord(CanonicalRecord):
    assignment_digest: Digest
    review: ReviewResult
    hmac_sha256: Digest | None = None

    @classmethod
    def create_for_signing(
        cls, assignment: HumanReviewAssignment, review: ReviewResult
    ) -> "HumanReviewRecord":
        return cls(assignment_digest=digest(assignment), review=review)

    def signing_bytes(self) -> bytes:
        return f"aipc-human-review-v1\n{self.assignment_digest}\n{digest(self.review)}\n".encode()


def evaluate_human_review(
    context: ReviewContext,
    record: HumanReviewRecord,
    *,
    assignment: HumanReviewAssignment,
    expected_assignment_digest: str,
    reviewer_key_path: Path,
    receipt_root: Path,
    now: datetime | None = None,
) -> PhaseGateDecision:
    """Validate assignment, signature, evidence, and one-use receipt before returning a decision."""
    assignment = HumanReviewAssignment.model_validate(assignment)
    record = HumanReviewRecord.model_validate(record)
    assignment_digest = digest(assignment)
    if (
        assignment_digest != expected_assignment_digest
        or record.assignment_digest != assignment_digest
    ):
        raise ReviewContextError("Human review assignment identity mismatch")
    if (now or datetime.now(UTC)) >= assignment.expires_at:
        raise ReviewContextError("Human review assignment expired")
    context, _ = checked_context(context)
    if assignment.provenance != review_provenance(
        context
    ) or assignment.context_digest != context_fingerprint(context):
        raise ReviewContextError("Human review assignment differs from frozen scope or evidence")
    excluded = (*assignment.excluded_actor_ids, context.agent_result.agent_id)
    if not assignment.excluded_actor_ids or assignment.reviewer_id.strip().casefold() in {
        identity.strip().casefold() for identity in excluded
    }:
        raise ReviewContextError("Human reviewer independence is not established")
    protected = (Path(context.task.workspace).resolve(), Path(context.evidence_root).resolve())
    root = authorized_root(receipt_root)
    if not receipt_root.is_absolute() or any(root.is_relative_to(path) for path in protected):
        raise ReviewContextError("Human review receipt root must be externally trusted")
    key = load_operator_hmac_key(reviewer_key_path, forbidden_roots=(*protected, root))
    if len(key) < 32 or not hmac.compare_digest(
        hashlib.sha256(key).hexdigest(), assignment.key_sha256
    ):
        raise ReviewContextError("Human reviewer key does not match the trusted enrollment")
    expected = hmac.digest(key, record.signing_bytes(), "sha256").hex()
    if not hmac.compare_digest(record.hmac_sha256 or "", expected):
        raise ReviewContextError("Human review signature mismatch")
    submission = bind_review(
        context,
        record.review,
        authority=f"human:{assignment.reviewer_id}",
        reviewed=assignment.provenance,
    )
    decision = PhaseGate().evaluate(submission, context)
    slot = hashlib.sha256(assignment.assignment_id.encode()).hexdigest()
    receipt = {
        "assignment": assignment.model_dump(mode="json"),
        "signed_review": record.model_dump(mode="json"),
        "decision": decision.model_dump(mode="json"),
    }
    try:
        with (root / f"human-review-{slot}.json").open("x", encoding="utf-8") as stream:
            stream.write(json.dumps(receipt, sort_keys=True) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError as exc:
        raise ReviewContextError("Human review assignment replay rejected") from exc
    return decision
