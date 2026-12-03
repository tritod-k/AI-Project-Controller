"""Canonical and identity revalidation shared by review and gate consumers."""

import hashlib
import json
from pathlib import Path

from aipc.project.state_manager import StateManager
from aipc.review.bootstrap import (
    BOOTSTRAP_TASK_TYPE,
    check_bootstrap_observations,
    require_bootstrap_authority,
)
from aipc.review.errors import ReviewContextError
from aipc.review.evidence import checked_evidence
from aipc.review.models import (
    BootstrapReviewContext,
    ReviewContext,
    ReviewProvenance,
    ReviewSubject,
)


def digest(value) -> str:
    payload = value.model_dump(mode="json")
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
    ).hexdigest()


def checked_context(context: ReviewSubject) -> tuple[ReviewSubject, dict[str, bytes]]:
    if not isinstance(context, (ReviewContext, BootstrapReviewContext)):
        raise ReviewContextError("expected typed review context")
    try:
        context = type(context).model_validate(context)
        is_bootstrap = isinstance(context, BootstrapReviewContext)
        subject = context.bootstrap if is_bootstrap else context.agent_result
        if is_bootstrap:
            require_bootstrap_authority(context)
        elif context.task.task_type == BOOTSTRAP_TASK_TYPE:
            raise ValueError("Worker contexts cannot use the bootstrap review task type")
        elif context.recovery_approval_id is not None:
            from aipc.controller.review_recovery import require_recovery_context

            require_recovery_context(context)
        StateManager._checked(context.project, context.state)
        task, state, bundle, checkpoint = (
            context.task,
            context.state,
            context.evidence,
            context.checkpoint,
        )
        phase = next(p for p in context.project.phases if p.id == task.phase_id)
        project_ids = (
            context.project.project.id,
            state.project_id,
            task.project_id,
            bundle.project_id,
            checkpoint.project_id,
        )
        if len(set(project_ids)) != 1:
            raise ValueError("project identity mismatch")
        if not (task.phase_id == state.current_phase == bundle.phase_id == checkpoint.phase_id):
            raise ValueError("phase identity mismatch")
        if not (task.attempt == state.current_attempt == bundle.attempt == checkpoint.attempt):
            raise ValueError("attempt identity mismatch")
        if not (task.task_id == subject.task_id == bundle.task_id == state.active_task_id):
            raise ValueError("task identity mismatch")
        if state.run_id != bundle.run_id:
            raise ValueError("run identity mismatch")
        if Path(task.workspace).resolve() != Path(context.project.project.workspace).resolve():
            raise ValueError("workspace identity mismatch")
        if checkpoint.checkpoint_type != "ATTEMPT":
            raise ValueError("review needs an attempt checkpoint")
        if bundle.git.status == "collected" and bundle.git.head != checkpoint.git_commit:
            raise ValueError("Git evidence and approved attempt commit mismatch")
        if bundle.tests.structured != subject.tests:
            raise ValueError("test claims differ from canonical result")
        commands = () if is_bootstrap else context.agent_result.commands
        if [(c.command, c.exit_code) for c in bundle.commands] != [
            (c.command, c.exit_code) for c in commands
        ]:
            raise ValueError("command claims differ from canonical result")
        rule_ids = [r.criterion_id for r in context.rules]
        if len(set(rule_ids)) != len(rule_ids) or not set(rule_ids) <= {
            c.id for c in phase.acceptance_criteria
        }:
            raise ValueError("duplicate/unknown criterion rules")
        evidence = checked_evidence(context)
        if is_bootstrap:
            check_bootstrap_observations(context, evidence)
    except ReviewContextError:
        raise
    except Exception as exc:
        raise ReviewContextError(
            "invalid canonical review context or identity association"
        ) from exc
    return context, evidence


def context_fingerprint(context: ReviewSubject) -> str:
    """Caller must first revalidate actual evidence; hash is not origin authentication."""
    return digest(context)


def review_provenance(context: ReviewSubject) -> ReviewProvenance:
    is_bootstrap = isinstance(context, BootstrapReviewContext)
    subject_digests = (
        {"bootstrap_evidence_digest": digest(context.bootstrap)}
        if is_bootstrap
        else {"agent_result_digest": digest(context.agent_result)}
    )
    return ReviewProvenance(
        project_id=context.task.project_id,
        run_id=context.state.run_id,
        phase_id=context.task.phase_id,
        attempt=context.task.attempt,
        task_id=context.task.task_id,
        attempt_checkpoint_id=context.checkpoint.checkpoint_id,
        git_commit=context.checkpoint.git_commit,
        **subject_digests,
        evidence_digest=digest(context.evidence),
    )
