"""Offline fixtures only. These identities and keys grant no live review authority."""

from datetime import UTC, datetime, timedelta
from hashlib import sha256
from hmac import digest as mac

import pytest
from conftest import context

from aipc.review.context import context_fingerprint, digest, review_provenance
from aipc.review.errors import ReviewContextError
from aipc.review.human_review import HumanReviewAssignment, HumanReviewRecord, evaluate_human_review
from aipc.review.reviewer import DeterministicReviewer


def test_authenticated_human_review_uses_gate_and_rejects_replay(review_case, tmp_path):
    ctx = context(review_case)
    now = datetime(2026, 11, 28, tzinfo=UTC)
    key = tmp_path / "reviewer.key"
    key.write_bytes(b"offline-test-key-" * 3)
    receipts = tmp_path / "receipts"
    receipts.mkdir()
    assignment = HumanReviewAssignment(
        assignment_id="offline-case",
        reviewer_id="fixture-independent-reviewer",
        excluded_actor_ids=(ctx.agent_result.agent_id, "fixture-commander"),
        provenance=review_provenance(ctx),
        context_digest=context_fingerprint(ctx),
        key_sha256=sha256(key.read_bytes()).hexdigest(),
        expires_at=now + timedelta(hours=1),
    )
    review = DeterministicReviewer().review(ctx).model_copy(update={"review_id": "fixture-review"})
    args = dict(
        assignment=assignment,
        expected_assignment_digest=digest(assignment),
        reviewer_key_path=key,
        receipt_root=receipts,
        now=now,
    )
    record = HumanReviewRecord.create_for_signing(assignment, review)
    record = record.model_copy(
        update={"hmac_sha256": mac(key.read_bytes(), record.signing_bytes(), "sha256").hex()}
    )
    with pytest.raises(ReviewContextError, match="signature"):
        evaluate_human_review(ctx, record.model_copy(update={"hmac_sha256": "a" * 64}), **args)
    with pytest.raises(ReviewContextError, match="assignment"):
        evaluate_human_review(ctx, record, **(args | {"expected_assignment_digest": "b" * 64}))
    unmatched = record.model_copy(update={"review": review.model_copy(update={"confidence": 0.9})})
    with pytest.raises(ReviewContextError, match="signature"):
        evaluate_human_review(ctx, unmatched, **args)
    with pytest.raises(ReviewContextError, match="expired"):
        evaluate_human_review(ctx, record, **(args | {"now": assignment.expires_at}))
    for fields, error in (
        ({"reviewer_id": ctx.agent_result.agent_id}, "independence"),
        ({"context_digest": "c" * 64}, "scope or evidence"),
    ):
        invalid = assignment.model_copy(update=fields)
        unsigned = HumanReviewRecord.create_for_signing(invalid, review)
        signed = unsigned.model_copy(
            update={"hmac_sha256": mac(key.read_bytes(), unsigned.signing_bytes(), "sha256").hex()}
        )
        with pytest.raises(ReviewContextError, match=error):
            evaluate_human_review(
                ctx,
                signed,
                **(args | {"assignment": invalid, "expected_assignment_digest": digest(invalid)}),
            )
    assert list(receipts.iterdir()) == []
    result = evaluate_human_review(ctx, record, **args)
    assert result.verdict == review.verdict
    with pytest.raises(ReviewContextError, match="replay"):
        evaluate_human_review(ctx, record, **args)
