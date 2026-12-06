"""Authenticated same-attempt review recovery for an immutable failed external run."""

from __future__ import annotations

import hmac
import json
import os
from collections.abc import Callable
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

from pydantic import Field, model_serializer, model_validator

from aipc.acceptance_checks import (
    recovery_response_identity_matches,
    recovery_settlement_bytes,
    reviewer_invocation_summary,
)
from aipc.controller.errors import ControllerError
from aipc.controller.milestone_authorization import (
    external_phase_state_dir,
    load_operator_hmac_key,
    require_external_path,
)
from aipc.domain.models import (
    AgentResult,
    CanonicalRecord,
    NonBlank,
    PositiveInt,
    TaskRequest,
    Timestamp,
)
from aipc.evidence.models import DockerCriterion, EvidenceContext, GitSHA, Sha256
from aipc.evidence.native_verification import git_read, sha256, verify_native_docker
from aipc.evidence.paths import authorized_root, source_file
from aipc.review.models import CriterionRule, PhaseReviewStage, ReviewContext
from aipc.version.models import CheckpointMetadata, CheckpointType, Identifier, checkpoint_identity


class ReviewRecoveryApproval(CanonicalRecord):
    purpose: Literal["AIPC_EXTERNAL_REVIEW_RECOVERY_V1"] = "AIPC_EXTERNAL_REVIEW_RECOVERY_V1"
    commander_id: NonBlank
    approval_id: Identifier
    issued_at: Timestamp
    expires_at: Timestamp
    engine_sha: GitSHA
    project_id: Identifier
    phase_id: Identifier
    task_id: Identifier
    attempt_id: Identifier
    attempt: PositiveInt
    baseline_sha: GitSHA
    candidate_sha: GitSHA
    project_sha256: Sha256
    queue_sha256: Sha256
    ledger_sha256: Sha256
    project_state_sha256: Sha256
    worker_receipt_sha256: Sha256
    original_docker_sha256: Sha256
    prior_gate_sha256: Sha256
    reverification_sha256: Sha256
    context_sha256: Sha256
    docker_criteria: tuple[DockerCriterion, ...] = Field(min_length=1)
    reverification_commands: tuple[NonBlank, ...] = Field(min_length=1)
    reviewer_binding_id: NonBlank
    reviewer_model: Literal["codex-subscription-default"] = "codex-subscription-default"
    reviewer_invocations: Literal[1] = 1
    worker_invocations: Literal[0] = 0
    historical_candidate_root: Path | None = None
    isolated_candidate_root: Path | None = None

    @model_serializer(mode="wrap")
    def _omit_absent_rebinding(self, handler):
        data = handler(self)
        if self.historical_candidate_root is None:
            data.pop("historical_candidate_root", None)
            data.pop("isolated_candidate_root", None)
        return data

    @model_validator(mode="after")
    def _validate_candidate_rebinding(self):
        historical, isolated = self.historical_candidate_root, self.isolated_candidate_root
        if historical is None and isolated is None:
            return self
        if (
            historical is None
            or isolated is None
            or not historical.is_absolute()
            or not isolated.is_absolute()
            or ".." in historical.parts
            or ".." in isolated.parts
            or historical.is_relative_to(isolated)
            or isolated.is_relative_to(historical)
        ):
            raise ValueError("historical recovery requires two distinct signed Candidate locations")
        return self


class SignedReviewRecovery(CanonicalRecord):
    approval: ReviewRecoveryApproval
    hmac_sha256: Sha256


class ReviewRecoveryTrust(CanonicalRecord):
    authority_path: Path
    authority_sha256: Sha256
    commander_id: NonBlank
    private_signer_file: Path
    workspace_root: Path
    candidate_root: Path
    stable_root: Path
    context_path: Path
    reverification_path: Path


def approval_signature(approval: ReviewRecoveryApproval, key: bytes) -> str:
    from aipc.review.llm.request import serialized

    raw = serialized(approval.model_dump(mode="json")).encode()
    return hmac.digest(key, b"AIPC_EXTERNAL_REVIEW_RECOVERY_V1\0" + raw, "sha256").hex()


def sign_review_recovery(
    approval: ReviewRecoveryApproval, signer: Path, forbidden_roots: tuple[Path, ...]
):
    key = load_operator_hmac_key(signer, forbidden_roots=forbidden_roots)
    return SignedReviewRecovery(approval=approval, hmac_sha256=approval_signature(approval, key))


def _read(path: Path, expected: str | None = None) -> bytes:
    require_external_path(path, label="review recovery input")
    target = source_file(authorized_root(path.parent), path.name)
    with target.open("rb") as stream:
        data = stream.read(32 * 1024 * 1024 + 1)
    if len(data) > 32 * 1024 * 1024 or (
        expected is not None and not hmac.compare_digest(sha256(data), expected)
    ):
        raise ControllerError(
            "review recovery input exceeded its bound or differs from the signed digest"
        )
    return data


def read_recovery_approval(trust: ReviewRecoveryTrust, engine_root: Path) -> ReviewRecoveryApproval:
    signed = SignedReviewRecovery.model_validate_json(
        _read(trust.authority_path, trust.authority_sha256)
    )
    approval = signed.approval
    now = datetime.now(UTC)
    from aipc.evidence.native_verification import verify_clean_git_checkout

    if (
        approval.commander_id != trust.commander_id
        or not approval.issued_at <= now < approval.expires_at
        or approval.expires_at - approval.issued_at > timedelta(days=1)
    ):
        raise ControllerError(
            "review recovery authority expired or does not bind this clean Engine"
        )
    try:
        verify_clean_git_checkout(engine_root, expected_sha=approval.engine_sha)
    except ValueError as exc:
        raise ControllerError(
            "review recovery authority expired or does not bind this clean Engine"
        ) from exc
    key = load_operator_hmac_key(
        trust.private_signer_file,
        forbidden_roots=(
            trust.workspace_root,
            trust.candidate_root,
            trust.stable_root,
            engine_root,
        ),
    )
    if not hmac.compare_digest(signed.hmac_sha256, approval_signature(approval, key)):
        raise ControllerError("invalid review recovery HMAC")
    return approval


_active: ContextVar[tuple[ReviewRecoveryApproval, Path, Path] | None] = ContextVar(
    "authenticated_review_recovery", default=None
)


def require_recovery_context(context: ReviewContext) -> ReviewRecoveryApproval:
    from aipc.review.context import digest

    active = _active.get()
    if active is None:
        raise ControllerError(
            "terminal review recovery has no independently authenticated Controller authority"
        )
    approval, _, _ = active
    if (
        context.recovery_approval_id != approval.approval_id
        or context.state.status != "FAILED"
        or digest(context) != approval.context_sha256
    ):
        raise ControllerError("terminal review context differs from the signed subject")
    return approval


def claim_reviewer_call(path: Path, *, approval_id: str, request_id: str) -> None:
    require_external_path(path, label="review recovery claim")
    with path.open("xb") as stream:
        stream.write(
            json.dumps(
                dict(approval_id=approval_id, request_id=request_id), sort_keys=True
            ).encode()
            + b"\n"
        )
        stream.flush()
        os.fsync(stream.fileno())


def claim_authenticated_review(context: ReviewContext, request_id: str) -> None:
    approval = require_recovery_context(context)
    active = _active.get()
    assert active is not None
    _, workspace_claim, controller_claim = active
    claim_reviewer_call(controller_claim, approval_id=approval.approval_id, request_id=request_id)
    claim_reviewer_call(workspace_claim, approval_id=approval.approval_id, request_id=request_id)


def _proof(trust: ReviewRecoveryTrust, approval: ReviewRecoveryApproval, original):
    from aipc.adapters.gemini.antigravity_transport import ContainerSnapshotVerificationReceipt

    data = json.loads(_read(trust.reverification_path, approval.reverification_sha256))
    receipt = ContainerSnapshotVerificationReceipt.model_validate(data["verifier_receipt"])
    proof = verify_native_docker(
        trust.candidate_root,
        baseline=approval.baseline_sha,
        candidate=approval.candidate_sha,
        worker_receipt_sha256=approval.worker_receipt_sha256,
        receipt=receipt,
        expected_commands=approval.reverification_commands,
        requirements=approval.docker_criteria,
        origin="deterministic_reverification",
    )
    if (
        data.get("candidate_sha") != approval.candidate_sha
        or data.get("baseline_sha") != approval.baseline_sha
        or data.get("original_worker_receipt_sha256") != approval.worker_receipt_sha256
        or data.get("original_cisl_terminal_sha256") != approval.original_docker_sha256
        or data.get("network_mode") != "none"
        or data.get("in_container_copy_inventories")
        != [proof.snapshot_sha256, proof.snapshot_sha256]
        or original.inner_verifier_receipts[-1].get("pre_snapshot_hashes") != proof.snapshot_sha256
        or original.inner_verifier_receipts[-1].get("post_snapshot_hashes") != proof.snapshot_sha256
    ):
        raise ControllerError("reverification does not corroborate the original native snapshot")
    return proof, receipt.log_text


def _terminal_inputs(trust: ReviewRecoveryTrust, approval: ReviewRecoveryApproval):
    from aipc.adapters.subscription_worker import WorkerAutomationReceipt
    from aipc.controller.repair_budget import DurableRepairBudgetLedger
    from aipc.controller.task_queue import TaskQueueSnapshot
    from aipc.project.project_loader import load_project
    from aipc.project.state_models import ProjectState
    from aipc.review.subscription_reviewer_gate import SubscriptionReviewerGateDecision

    workspace = trust.workspace_root
    recorded_candidate = approval.historical_candidate_root or trust.candidate_root
    if (
        approval.isolated_candidate_root is not None
        and approval.isolated_candidate_root != trust.candidate_root
    ):
        raise ControllerError(
            "recovery trust disagrees with the signed isolated Candidate location"
        )
    project_root = workspace / "projects" / approval.project_id
    runtime = project_root / "runtime"
    state_dir = runtime / "state"
    receipts = runtime / "audit" / "receipts"
    _read(project_root / "PROJECT.yaml", approval.project_sha256)
    project = load_project(project_root / "PROJECT.yaml")
    phase_state = external_phase_state_dir(project_root, project, approval.phase_id)
    queue = TaskQueueSnapshot.model_validate_json(
        _read(phase_state / "canonical_queue.json", approval.queue_sha256)
    )
    state = ProjectState.model_validate_json(
        _read(state_dir / "project_state.json", approval.project_state_sha256)
    )
    ledger_path = phase_state / "repair_budget_ledger.json"
    _read(ledger_path, approval.ledger_sha256)
    ledger = DurableRepairBudgetLedger(ledger_path).load()
    (task,) = queue.tasks
    attempt = task.attempts[-1]
    reservation = ledger.reservations.get(attempt.reservation_id or "")
    if (
        queue.reconciliation_required
        or queue.unresolved_reservation_ids
        or task.reconciliation_required
        or task.status != "BLOCKED"
        or state.status != "FAILED"
        or project.project.id != approval.project_id
        or queue.project_id != approval.project_id
        or Path(project.project.workspace) != recorded_candidate
        or task.contract.task_id != approval.task_id
        or task.contract.phase_id != approval.phase_id
        or state.active_task_id != approval.task_id
        or state.current_phase != approval.phase_id
        or state.current_attempt != approval.attempt
        or attempt.attempt != approval.attempt
        or attempt.attempt_id != approval.attempt_id
        or attempt.candidate_sha != approval.candidate_sha
        or attempt.dispatch_stage != "TERMINAL"
        or attempt.review_verdict != "REVISE"
        or attempt.failure_reason != "REVIEW_REVISE_BUDGET_EXHAUSTED"
        or reservation is None
        or reservation.status != "CONSUMED"
        or reservation.consumed_attempt_id != attempt.attempt_id
        or reservation.operation_id != attempt.operation_id
    ):
        raise ControllerError(
            "review recovery requires the exact terminal, accounted Worker attempt"
        )
    from aipc.evidence.native_verification import verify_clean_git_checkout

    try:
        verify_clean_git_checkout(trust.candidate_root, expected_sha=approval.candidate_sha)
    except ValueError as exc:
        raise ControllerError(
            "review recovery requires the exact terminal, accounted Worker attempt"
        ) from exc
    worker_dir = (
        receipts / f"{approval.task_id}-worker-att-{approval.attempt:02d}" / approval.task_id
    )
    worker = WorkerAutomationReceipt.model_validate_json(
        _read(worker_dir / "worker_receipt.json", approval.worker_receipt_sha256)
    )
    docker_files = tuple(worker_dir.glob("cisl-terminal-*.json"))
    if len(docker_files) != 1:
        raise ControllerError("retained Docker terminal receipt must be unique")
    docker = WorkerAutomationReceipt.model_validate(
        json.loads(_read(docker_files[0], approval.original_docker_sha256))["receipt"]
    )
    review_dir = receipts / f"{approval.task_id}-review-att-{approval.attempt:02d}"
    prior = SubscriptionReviewerGateDecision.model_validate_json(
        _read(
            review_dir / f"b02_reviewer_gate_{approval.task_id}_att_{approval.attempt:02d}.json",
            approval.prior_gate_sha256,
        )
    )
    if (
        worker != docker
        or worker.task_id != approval.task_id
        or not worker.inner_verifier_receipts
        or worker.base_commit_sha != approval.baseline_sha
        or worker.candidate_commit_sha != approval.candidate_sha
        or Path(worker.candidate_worktree) != recorded_candidate
        or worker.inner_halt_reason != "INNER_VERIFICATION_PASSED"
        or worker.forbidden_paths_violated
        or prior.gate_outcome != "REVISE"
        or prior.bound_review is None
        or prior.candidate_commit_sha != approval.candidate_sha
        or prior.review_result.review_id != attempt.review_id
        or prior.session_audit.worker_session_id != worker.session_id
        or prior.phase_gate_decision is None
        or prior.phase_gate_decision.attempt != approval.attempt
        or prior.phase_gate_decision.project_id != approval.project_id
        or prior.phase_gate_decision.phase_id != approval.phase_id
    ):
        raise ControllerError(
            "review recovery receipts disagree with prior Worker or review lineage"
        )
    if approval.historical_candidate_root is not None:
        project = project.model_copy(
            update={
                "project": project.project.model_copy(
                    update={"workspace": str(trust.candidate_root)}
                )
            }
        )
    return project, state, worker, prior, review_dir


def prepare_recovery_context(
    trust: ReviewRecoveryTrust, approval: ReviewRecoveryApproval, evidence_destination: Path
):
    """Prepare immutable evidence for Commander review; no dispatch or terminal state writes."""
    from aipc.evidence.collector import EvidenceCollector
    from aipc.evidence.models import EvidenceBundle
    from aipc.review.context import digest

    project, state, worker, prior, original_dir = _terminal_inputs(trust, approval)
    manifests = tuple((original_dir / "collected_evidence").rglob("manifest.json"))
    if len(manifests) != 1:
        raise ControllerError("original reviewer evidence is missing or ambiguous")
    manifest = manifests[0]
    bundle = EvidenceBundle.model_validate_json(_read(manifest))
    if digest(bundle) != prior.bound_review.provenance.evidence_digest:
        raise ControllerError("original reviewer evidence differs from the prior gate")
    task_request = TaskRequest.model_validate_json(_read(manifest.parent / "task.json"))
    agent = AgentResult.model_validate_json(_read(manifest.parent / "normalized_agent_result.json"))
    if digest(agent) != prior.bound_review.provenance.agent_result_digest or digest(
        task_request
    ) != _recorded_task_digest(original_dir):
        raise ControllerError("retained task identity or AgentResult differs from prior review")
    proof, log = _proof(trust, approval, worker)
    if approval.historical_candidate_root is not None:
        if Path(task_request.workspace) != approval.historical_candidate_root:
            raise ControllerError("historical task workspace differs from signed original location")
        task_request = task_request.model_copy(update={"workspace": str(trust.candidate_root)})
    evidence = EvidenceCollector(
        EvidenceContext(run_id=state.run_id, last_stable_checkpoint=approval.baseline_sha)
    ).collect(
        task_request,
        agent,
        trust.candidate_root,
        evidence_destination,
        native_docker=proof,
        trusted_test_log=log.encode("utf-8"),
    )
    root = next(evidence_destination.rglob("manifest.json")).parent
    ckpt, git_ref = checkpoint_identity(
        approval.project_id, approval.phase_id, CheckpointType.ATTEMPT, approval.attempt
    )
    pre, _ = checkpoint_identity(
        approval.project_id, approval.phase_id, CheckpointType.PRE_PHASE, None
    )
    return ReviewContext(
        project=project,
        state=state,
        task=task_request,
        agent_result=agent,
        evidence=evidence,
        evidence_root=str(root),
        phase_stage=PhaseReviewStage.AWAITING_REVIEW,
        recovery_approval_id=approval.approval_id,
        required_review_evidence=("git_diff", "test_log", "native_docker"),
        rules=tuple(
            CriterionRule(criterion_id=p.criterion_id, kind="native_docker", docker=p)
            for p in approval.docker_criteria
        ),
        checkpoint=CheckpointMetadata(
            checkpoint_id=ckpt,
            checkpoint_type=CheckpointType.ATTEMPT,
            project_id=approval.project_id,
            phase_id=approval.phase_id,
            attempt=approval.attempt,
            git_ref=git_ref,
            git_commit=approval.candidate_sha,
            parent_checkpoint=pre,
            source_branch=git_read(trust.candidate_root, "symbolic-ref", "--short", "HEAD")
            .decode()
            .strip(),
            created_at=state.updated_at,
        ),
    )


def _recorded_task_digest(review_dir: Path) -> str:
    records = tuple(
        path for path in review_dir.rglob("record.json") if "_b02_llm_audit" in str(path)
    )
    if len(records) != 1:
        raise ControllerError("prior request manifest must be unique")
    return json.loads(_read(records[0]))["manifest"]["task_digest"]


def _write_settlement(path: Path, key: bytes, evidence: dict) -> None:
    require_external_path(path, label="Controller settlement")
    try:
        with path.open("xb") as stream:
            stream.write(recovery_settlement_bytes(key, evidence))
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError as error:
        raise ControllerError("Controller settlement already exists") from error


def _verify_settlement(path: Path, key: bytes, evidence: dict) -> None:
    if not path.is_file():
        raise ControllerError("Controller-authenticated settlement unavailable; replay denied")
    raw = _read(path)
    if not hmac.compare_digest(raw, recovery_settlement_bytes(key, evidence)):
        raise ControllerError("Controller settlement authentication failed; replay denied")


def _observed_recovery_response(output, decision, claim, excluded_sessions):
    from aipc.review.llm.models import LLMReviewRawResult

    meta = decision.review_result.metadata
    response_id = meta.get("response_id")
    if response_id is None and decision.gate_outcome != "PASS":
        return {}
    request_id = claim.get("request_id") if isinstance(claim, dict) else None
    if not recovery_response_identity_matches(
        request_id,
        meta.get("review_request_id"),
        response_id,
        decision.session_audit.reviewer_session_id,
        excluded_sessions,
    ):
        raise ControllerError("Recovery response identity is missing, mismatched or excluded")
    records = tuple((output / "llm_reviews").glob(f"*/{request_id}/record.json"))
    if len(records) != 1:
        raise ControllerError("Recovery response has no unique native audit record")
    record_path = records[0]
    audit_raw = _read(record_path)
    audit = json.loads(audit_raw)
    if (
        audit.get("stage") != "COMPLETED"
        or audit.get("calls") != 1
        or audit.get("raw_ref") != "raw-01.json"
    ):
        raise ControllerError("Recovery response audit is incomplete")
    response_raw = _read(record_path.with_name("raw-01.json"))
    response = LLMReviewRawResult.model_validate_json(response_raw)
    if (
        response.request_id != request_id
        or response.response_id != response_id
        or response.status != "completed"
        or response.provider != meta.get("review_provider")
        or response.model != meta.get("actual_model")
    ):
        raise ControllerError("Recovery response differs from its native provenance")
    return {"native_audit_sha256": sha256(audit_raw), "response_sha256": sha256(response_raw)}


def _recovery_result(
    output: Path,
    approval: ReviewRecoveryApproval,
    prior,
    context: ReviewContext,
    settlement_path: Path,
    settlement_key: bytes,
    authority_sha256: str,
    controller_claim: Path,
    *,
    live_decision=None,
) -> dict:
    from aipc.review.context import context_fingerprint, digest
    from aipc.review.models import ReviewVerdict
    from aipc.review.subscription_reviewer_gate import SubscriptionReviewerGateDecision

    path = output / f"b02_reviewer_gate_{approval.task_id}_att_{approval.attempt:02d}.json"
    claim_path = output / "call-intent.json"
    if not path.exists():
        if claim_path.exists():
            raise ControllerError(
                "review transport was claimed and its outcome is unresolved; replay denied"
            )
        raise ControllerError("an incomplete review recovery output exists; replay denied")
    raw = _read(path)
    decision = SubscriptionReviewerGateDecision.model_validate_json(raw)
    claim_raw = _read(claim_path) if claim_path.exists() else None
    private_claim = _read(controller_claim) if controller_claim.is_file() else None
    if claim_raw != private_claim:
        raise ControllerError(
            "Controller invocation claim differs from recovery record; replay denied"
        )
    claim = json.loads(claim_raw) if claim_raw is not None else None
    excluded_sessions = (
        prior.session_audit.reviewer_session_id,
        prior.session_audit.worker_session_id,
        prior.session_audit.planner_session_id,
        context.agent_result.metadata.get("session_id"),
    )
    if (
        decision.task_id != approval.task_id
        or decision.candidate_commit_sha != approval.candidate_sha
        or Path(decision.receipt_path) != path
        or (
            claim is not None
            and (
                claim.get("approval_id") != approval.approval_id
                or not isinstance(claim.get("request_id"), str)
                or len(claim["request_id"]) != 64
            )
        )
        or (
            decision.bound_review is not None
            and (
                decision.bound_review.context_digest != context_fingerprint(context)
                or decision.bound_review.provenance.agent_result_digest
                != digest(context.agent_result)
                or decision.bound_review.provenance.evidence_digest != digest(context.evidence)
            )
        )
        or (
            decision.gate_outcome == "PASS"
            and (
                not claim
                or decision.review_result.metadata.get("review_request_id") != claim["request_id"]
                or decision.session_audit.reviewer_session_id
                != decision.review_result.metadata.get("response_id")
                or decision.session_audit.reviewer_session_id in excluded_sessions
                or not decision.session_audit.fresh_isolated_session
                or not decision.session_audit.read_only_sandbox_enforced
                or decision.session_audit.inherited_chat_history
                or decision.session_audit.workspace_mutated
                or decision.phase_gate_decision is None
                or decision.phase_gate_decision.verdict != ReviewVerdict.PASS
                or not decision.phase_gate_decision.next_phase_allowed
                or (
                    decision.phase_gate_decision.project_id,
                    decision.phase_gate_decision.phase_id,
                    decision.phase_gate_decision.attempt,
                )
                != (approval.project_id, approval.phase_id, approval.attempt)
                or decision.session_audit.reviewer_binding_id != approval.reviewer_binding_id
                or decision.session_audit.worker_session_id != prior.session_audit.worker_session_id
            )
        )
    ):
        raise ControllerError("settled native review receipt disagrees with authenticated recovery")
    observed_response = _observed_recovery_response(output, decision, claim, excluded_sessions)
    if (
        decision.gate_outcome == "BLOCKED"
        and observed_response
        and (
            decision.review_result.next_phase_allowed
            or (
                decision.phase_gate_decision is not None
                and decision.phase_gate_decision.next_phase_allowed
            )
        )
    ):
        raise ControllerError("settled BLOCKED recovery must not authorize next phase")
    settlement = {
        "authority_sha256": authority_sha256,
        "approval_id": approval.approval_id,
        "candidate_sha": approval.candidate_sha,
        "context_sha256": digest(context),
        "gate_sha256": sha256(raw),
        "claim_sha256": sha256(claim_raw) if claim_raw is not None else None,
        **observed_response,
    }
    if live_decision is None:
        _verify_settlement(settlement_path, settlement_key, settlement)
    elif live_decision == decision:
        _write_settlement(settlement_path, settlement_key, settlement)
    else:
        raise ControllerError("persisted settlement differs from current native decision")
    meta = decision.review_result.metadata if decision.review_result is not None else {}
    durable_claims = int(claim is not None)
    pre_launch_failures = int(bool(meta.get("pre_launch_failure")))
    received_responses = int(bool(meta.get("provider_response_received", meta.get("response_id"))))
    completed_responses = int(bool(meta.get("provider_response_completed", observed_response)))
    # Legacy receipts used successful response identity as the launch evidence.
    # An explicit observation from a new receipt takes precedence.
    confirmed_launches = int(
        not pre_launch_failures and bool(meta.get("launch_confirmed", received_responses))
    )
    accounting = reviewer_invocation_summary(
        dict(
            durable_call_intents=durable_claims,
            confirmed_process_launches=confirmed_launches,
            received_provider_responses=received_responses,
            completed_provider_responses=completed_responses,
            pre_launch_failures=pre_launch_failures,
        )
    )
    result = dict(
        approval_id=approval.approval_id,
        gate_outcome=decision.gate_outcome,
        reviewer_invocations=confirmed_launches,
        durable_call_claims=durable_claims,
        confirmed_process_launches=confirmed_launches,
        observed_transport_invocations=confirmed_launches,
        received_provider_responses=received_responses,
        completed_provider_responses=completed_responses,
        pre_launch_failures=pre_launch_failures,
        ambiguous_or_interrupted_outcomes=accounting["ambiguous_or_interrupted_outcomes"],
        worker_invocations=0,
        original_attempt=approval.attempt,
        original_verdict=prior.review_result.verdict,
        candidate_sha=approval.candidate_sha,
        gate_receipt=decision.receipt_path,
        gate_receipt_sha256=sha256(raw),
    )
    result_path = output / "review-recovery-result.json"
    encoded = (json.dumps(result, indent=2) + "\n").encode()
    if result_path.exists():
        _read(result_path, sha256(encoded))
    else:
        with result_path.open("xb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
    return result


def _received_recovery_session(output, approval, workspace_claim, controller_claim):
    from aipc.review.context import digest
    from aipc.review.llm.models import LLMReviewRawResult
    from aipc.review.llm.store import AuditRecord

    if not workspace_claim.is_file() or not controller_claim.is_file():
        return None
    claim_bytes = _read(workspace_claim)
    if claim_bytes != _read(controller_claim):
        return None
    claim = json.loads(claim_bytes)
    request_id = claim.get("request_id")
    if (
        claim.get("approval_id") != approval.approval_id
        or not isinstance(request_id, str)
        or len(request_id) != 64
        or any(character not in "0123456789abcdef" for character in request_id)
    ):
        return None
    records = tuple((output / "llm_reviews").glob(f"*/{request_id}/record.json"))
    if len(records) != 1:
        return None
    path = records[0]
    record = AuditRecord.model_validate_json(_read(path))
    if (
        record.stage not in ("RECEIVED", "INVALID", "COMPLETED")
        or record.request_id != request_id
        or record.calls != 1
        or record.raw_ref != "raw-01.json"
    ):
        return None
    raw = LLMReviewRawResult.model_validate_json(_read(path.with_name("raw-01.json")))
    if (
        raw.request_id != request_id
        or raw.status != "completed"
        or digest(raw) != record.raw_digest
    ):
        return None
    return path.parent.parent.name


def run_review_recovery(
    trust_path: Path, expected_trust_sha256: str, *, transport_factory: Callable | None = None
) -> dict:
    """Validate original evidence and settle a native decision without rewriting historic state."""
    from aipc.adapters.subscription_qualification import qualify_codex_subscription_runtime
    from aipc.controller.plan_runner import _build_role_registry
    from aipc.project.workspace_git_checkpoint import acquire_controller_lock
    from aipc.review.context import digest
    from aipc.review.evidence import checked_evidence
    from aipc.review.subscription_reviewer_gate import (
        IndependentSubscriptionReviewerGate,
        SubscriptionReviewerGateConfig,
        build_cli_subscription_reviewer_transport_factory,
    )

    trust = ReviewRecoveryTrust.model_validate_json(_read(trust_path, expected_trust_sha256))
    engine_root = Path(__file__).resolve().parents[3]
    for path in (trust.workspace_root, trust.candidate_root, trust.stable_root):
        require_external_path(path, label="review recovery root")
    roots = tuple(
        authorized_root(path)
        for path in (trust.workspace_root, trust.candidate_root, trust.stable_root, engine_root)
    )
    if any(
        a.is_relative_to(b)
        for index, a in enumerate(roots)
        for b in roots[:index] + roots[index + 1 :]
    ):
        raise ControllerError("review recovery roots must be disjoint")
    for path in (trust_path, trust.authority_path, trust.context_path):
        if any(path.resolve().is_relative_to(root) for root in roots):
            raise ControllerError(
                "review recovery authority and prepared context must be outside execution roots"
            )
    lock = trust.workspace_root / "controller.lock"
    require_external_path(lock, label="review recovery lock")
    with acquire_controller_lock(lock):
        approval = read_recovery_approval(trust, engine_root)
        private_root = authorized_root(trust.private_signer_file.parent)
        settlement_path = private_root / f"settled-review-{trust.authority_sha256}.json"
        controller_claim = private_root / f"review-claim-{trust.authority_sha256}.json"
        signer = load_operator_hmac_key(trust.private_signer_file, forbidden_roots=roots)
        settlement_key = hmac.digest(
            signer, b"AIPC_RECOVERY_CONTROLLER_SETTLEMENT_KEY_V1", "sha256"
        )
        project, state, worker, prior, original_dir = _terminal_inputs(trust, approval)
        output = (
            original_dir.parent / f"{approval.task_id}-recovered-review-att-{approval.attempt:02d}"
        )
        claim = output / "call-intent.json"
        require_external_path(output, label="review recovery outputs")
        context = ReviewContext.model_validate_json(_read(trust.context_path))
        historical_task = context.task
        if approval.historical_candidate_root is not None:
            historical_task = historical_task.model_copy(
                update={"workspace": str(approval.historical_candidate_root)}
            )
        evidence = checked_evidence(context)
        proof, log = _proof(trust, approval, worker)
        if (
            digest(context) != approval.context_sha256
            or context.project != project
            or context.state != state
            or context.checkpoint.git_commit != approval.candidate_sha
            or context.evidence.git.baseline != approval.baseline_sha
            or context.recovery_approval_id != approval.approval_id
            or context.task.task_id != approval.task_id
            or (context.task.phase_id, context.task.attempt)
            != (approval.phase_id, approval.attempt)
            or Path(context.task.workspace) != trust.candidate_root
            or digest(historical_task) != _recorded_task_digest(original_dir)
            or digest(context.agent_result) != prior.bound_review.provenance.agent_result_digest
            or {rule.docker.criterion_id: rule.docker for rule in context.rules if rule.docker}
            != {policy.criterion_id: policy for policy in approval.docker_criteria}
            or not {"git_diff", "test_log", "native_docker"}
            <= set(context.required_review_evidence)
            or json.loads(evidence["native_docker"]) != proof.model_dump(mode="json")
            or evidence["test_log"] != log.encode("utf-8")
        ):
            raise ControllerError(
                "review context or Docker artifact differs from authenticated evidence"
            )
        existing_output = output.exists() and any(output.iterdir())
        gate_receipt = output / (
            f"b02_reviewer_gate_{approval.task_id}_att_{approval.attempt:02d}.json"
        )
        resume_session = None
        if (
            existing_output
            and not os.path.lexists(gate_receipt)
            and not os.path.lexists(settlement_path)
        ):
            resume_session = _received_recovery_session(output, approval, claim, controller_claim)
        if existing_output and resume_session is None:
            return _recovery_result(
                output,
                approval,
                prior,
                context,
                settlement_path,
                settlement_key,
                trust.authority_sha256,
                controller_claim,
            )
        if resume_session is None and (
            os.path.lexists(settlement_path) or os.path.lexists(controller_claim)
        ):
            raise ControllerError("claimed recovery has missing runtime evidence; replay denied")
        report = qualify_codex_subscription_runtime()
        if not report.available or report.role_eligibility["reviewer"] != "QUALIFIED":
            raise ControllerError("qualified subscription Codex Reviewer required")
        registry = _build_role_registry(
            reviewer_provider="codex",
            reviewer_family="openai_codex",
            reviewer_auth_mode=report.auth_mode,
            reviewer_model=approval.reviewer_model,
            binding_id=approval.reviewer_binding_id,
            qualification=report,
        )
        gate = IndependentSubscriptionReviewerGate(
            config=SubscriptionReviewerGateConfig(
                candidate_worktree=str(trust.candidate_root),
                evidence_output_dir=str(output),
                independence_policy="cross_provider_required",
                max_provider_invocations=1,
                reviewer_authority="aipc-authenticated-review-recovery",
                max_prompt_bytes=131072,
            ),
            role_registry=registry,
            transport_factory=transport_factory
            or build_cli_subscription_reviewer_transport_factory(require_codex_session=True),
            exclusive_receipt_creation=True,
        )
        output.mkdir(exist_ok=True)
        context_handle = _active.set((approval, claim, controller_claim))
        try:
            decision = gate.evaluate(
                context,
                expected_candidate_sha=approval.candidate_sha,
                worker_agent_id=prior.session_audit.worker_agent_id,
                worker_provider_family=prior.session_audit.worker_provider_family,
                worker_session_id=worker.session_id,
                planner_session_id=prior.session_audit.planner_session_id,
                additional_excluded_sessions=(prior.session_audit.reviewer_session_id,),
                proposed_reviewer_session_id=resume_session,
                read_only_sandbox=True,
                explicit_binding_id=approval.reviewer_binding_id,
            )
        finally:
            _active.reset(context_handle)
        return _recovery_result(
            output,
            approval,
            prior,
            context,
            settlement_path,
            settlement_key,
            trust.authority_sha256,
            controller_claim,
            live_decision=decision,
        )
