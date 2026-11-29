"""Unit and contract tests for Milestone D (D01-D03) scope bootstrap."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

import pytest
from tests.unit.test_b01_subscription_worker_automation import _init_git_repo, _qualified_report

from aipc.adapters.subscription_worker import (
    AntigravitySubscriptionWorkerAutomation,
    SubscriptionWorkerConfig,
    WorkerInvocationResponse,
)
from aipc.agents.role_registry import RoleBasedModelRegistry
from aipc.controller import (
    ApprovedTaskContract,
    ControllerError,
    MilestoneAuthorizationEvidence,
    PersistentTaskQueue,
    QueuedTaskStatus,
)
from aipc.controller.milestone_authorization import (
    ApprovedMilestoneScope,
    ControllerMilestoneAuthorizationRecord,
    MilestoneAuthorizationError,
    MilestoneAuthorizationTrustContext,
    issue_milestone_authorization_record,
    load_and_verify_milestone_authorization,
    sign_approval_record_hmac,
)
from aipc.controller.planner_engine import HumanGoalSpec, PlannerOrchestrationEngine
from aipc.controller.repair_budget import DurableRepairBudgetLedger
from aipc.controller.task_queue import reconcile_queue_and_budget_consistency
from aipc.domain.models import TaskRequest
from aipc.project.models import AcceptanceCriterion
from aipc.project.state_models import ProjectState
from aipc.review.governance_policy import (
    LoadedReviewGovernancePolicy,
    PolicyTrustContext,
    RepairBudgetPolicyConfig,
    ReviewGovernancePolicy,
    load_review_governance_policy,
)
from aipc.review.trusted_acceptance_harness import (
    UNAUTHORIZED_MILESTONE_D_BLOCKED,
    TrustedAcceptanceHarnessValidator,
    TrustedHarnessManifest,
    assert_milestone_c_scope_authorized,
    build_trusted_harness_manifest,
)

DIGEST_1 = "a" * 64
D_WORKSTREAMS = ("d01", "d02", "d03")


@pytest.mark.parametrize("initial_dispatch", [False, True])
def test_runtime_authorization_binds_work_and_rejects_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, initial_dispatch: bool
) -> None:
    ctx = _issue_d_trust_context(tmp_path)
    candidate_sha = _init_git_repo(ctx.excluded_roots[0])
    plan = ctx.trusted_external_root / "plan.json"
    plan.write_bytes(b'{"plan":1}')
    key = tmp_path / "operator.key"
    key.write_bytes(b"test-key")
    raw = json.loads(ctx.record_path.read_bytes())
    raw.update(
        expires_at="2099-01-01T00:00:00Z",
        revision=3,
        budget_limits={"aggregate_worker_invocations": 3},
    )
    raw["approved_scope"].update(
        task_ids=["task-d01"],
        plan_sha256=sha256(plan.read_bytes()).hexdigest(),
        baseline_commit_sha=candidate_sha,
    )
    signed = json.dumps(sign_approval_record_hmac(raw, key)).encode()
    ctx.record_path.write_bytes(signed)
    ctx = ctx.model_copy(
        update=dict(
            expected_record_sha256=sha256(signed).hexdigest(),
            hmac_key_path=key,
            approved_plan_path=plan,
            expected_revision=3,
            required_phase_id="d01",
        )
    )
    args = dict(
        phase_id="d01",
        in_scope_paths=("src/example.py",),
        runtime_task_id="task-d01",
        runtime_source_sha=candidate_sha,
        now=datetime(2026, 11, 28, tzinfo=UTC),
    )
    assert load_and_verify_milestone_authorization(ctx, **args).milestone_id == "milestone-d"
    for update in (
        {"runtime_task_id": "other"},
        {"runtime_source_sha": "b" * 40},
        {"in_scope_paths": ("other/file",)},
        {"now": datetime(2099, 1, 1, tzinfo=UTC)},
    ):
        with pytest.raises(MilestoneAuthorizationError):
            load_and_verify_milestone_authorization(ctx, **(args | update))
    with pytest.raises(MilestoneAuthorizationError, match="revision"):
        load_and_verify_milestone_authorization(
            ctx.model_copy(update={"expected_revision": 4}), **args
        )

    if initial_dispatch:
        workspace = ctx.excluded_roots[0]
        manifest = build_trusted_harness_manifest(
            project_id=ctx.expected_project_id,
            milestone_id="milestone-d",
            workspace=workspace,
            protected_rel_paths=("MASTER_PLAN.md",),
            approval_id=ctx.expected_approval_id,
            approval_evidence_path=ctx.record_path,
            milestone_trust_context=ctx,
        )
        evaluation = TrustedAcceptanceHarnessValidator().evaluate_candidate(
            manifest=manifest,
            workspace=workspace,
            task_id="task-d01",
            candidate_sha=candidate_sha,
            changed_files=(),
            tests_summary=None,
        )
        assert evaluation.candidate_sha == candidate_sha

    candidate = str(ctx.excluded_roots[0])
    task = TaskRequest(
        schema_version="1.0",
        task_id="task-d01",
        project_id="proj-d",
        phase_id="d01",
        attempt=1,
        task_type="implementation",
        prompt="Offline admission fixture",
        workspace=candidate,
        allowed_tools=[],
        forbidden_actions=["network"],
        timeout_seconds=30,
        metadata={"milestone_id": "milestone-d"},
    )
    worker = AntigravitySubscriptionWorkerAutomation(
        SubscriptionWorkerConfig(
            candidate_worktree=candidate,
            evidence_output_dir=str(tmp_path / "worker-evidence"),
            in_scope_paths=("src/example.py",),
            milestone_trust_context=ctx,
        )
    )
    with pytest.raises(MilestoneAuthorizationError, match="project_id"):
        asyncio.run(worker.execute_worker_task(task.model_copy(update={"project_id": "other"})))
    with pytest.raises(MilestoneAuthorizationError, match="Authenticated runtime ledger"):
        asyncio.run(worker.execute_worker_task(task))

    ledger = DurableRepairBudgetLedger(ctx.trusted_external_root / "runtime-ledger.json")
    policy_path = ctx.trusted_external_root / "policy.json"
    outer_limit = 0 if initial_dispatch else 2
    policy_path.write_bytes(
        ReviewGovernancePolicy(
            policy_version="1.0",
            policy_id="offline",
            owner="K.TRITOD",
            repair_budget=RepairBudgetPolicyConfig(
                default_auto_code_repairs_per_task=outer_limit,
                total_auto_code_repairs_per_milestone=outer_limit,
            ),
        )
        .model_dump_json()
        .encode()
    )
    policy_trust = PolicyTrustContext(
        policy_path=policy_path,
        expected_sha256=sha256(policy_path.read_bytes()).hexdigest(),
        trusted_external_root=ctx.trusted_external_root,
        excluded_roots=ctx.excluded_roots,
        approval_path=ctx.record_path,
        expected_approval_id=ctx.expected_approval_id,
        expected_owner="K.TRITOD",
        expected_project_id="proj-d",
        expected_milestone_id="milestone-d",
        milestone_trust_context=ctx,
    )
    ledger.initialize(
        loaded_policy=load_review_governance_policy(policy_trust),
        trust_context=policy_trust,
        registered_roots=[task.task_id],
    )
    queue = PersistentTaskQueue(
        ctx.trusted_external_root / "runtime-queue.json",
        repair_budget_path=ledger.path,
        milestone_trust_context=ctx,
        policy_trust_context=policy_trust,
    )
    queue.initialize(
        project_id=task.project_id,
        milestone_id="milestone-d",
        approval_id=ctx.expected_approval_id,
        contracts=(
            _d_contract(
                task_id=task.task_id,
                approval_evidence_path=str(ctx.record_path),
                in_scope=("src/example.py",),
            ),
        ),
    )
    dispatch = dict(
        ledger=ledger, worker_id="worker", provider="gemini-antigravity", operation_id="offline-op"
    )
    if initial_dispatch:
        dispatch["route"] = "INITIAL_WORKER_DISPATCH"
    before = ledger.path.read_bytes()
    with pytest.raises(ControllerError, match="source SHA"):
        queue.reserve_and_begin_dispatch(task.task_id, candidate_sha="b" * 40, **dispatch)
    assert ledger.path.read_bytes() == before
    with pytest.raises(ControllerError, match="observed source SHA"):
        queue.begin_dispatch(task.task_id, worker_id="worker", provider="gemini")

    class DispatchCrash(BaseException):
        pass

    def crash_before_queue_write(*_args, **_kwargs):
        raise DispatchCrash

    with monkeypatch.context() as crash:
        crash.setattr(queue, "_replace_task", crash_before_queue_write)
        with pytest.raises(DispatchCrash):
            queue.reserve_and_begin_dispatch(task.task_id, candidate_sha=candidate_sha, **dispatch)
    assert queue.load().tasks[0].status == QueuedTaskStatus.ELIGIBLE
    assert ledger.load().milestone_consumed == (0 if initial_dispatch else 1)
    assert reconcile_queue_and_budget_consistency(queue, ledger).status == "RECONCILED_ORPHANS"
    assert ledger.load().milestone_consumed == 0

    dispatch["operation_id"] = "after-reconciliation"
    reservation, dispatched = queue.reserve_and_begin_dispatch(
        task.task_id, candidate_sha=candidate_sha, **dispatch
    )
    assert dispatched.status == QueuedTaskStatus.RUNNING
    if initial_dispatch:
        assert reservation.bucket == "INITIAL_DISPATCH"
        assert ledger.load().milestone_consumed == 0
        assert ledger.load().milestone_worker_invocations_consumed == 0
    reserved = ledger.path.read_bytes()
    with pytest.raises(ControllerError, match="duplicate dispatch"):
        queue.reserve_and_begin_dispatch(task.task_id, candidate_sha=candidate_sha, **dispatch)
    assert ledger.path.read_bytes() == reserved

    engine = PlannerOrchestrationEngine(
        role_registry=RoleBasedModelRegistry(), clock=lambda: args["now"]
    )
    goal = _d_goal_spec(milestone_trust_context=ctx, in_scope_paths=("src/example.py",))
    state = ProjectState(
        schema_version="1.0",
        project_id=task.project_id,
        run_id="offline-run",
        current_phase="d01",
        current_attempt=1,
        status="READY",
        completed_phases=(),
        blocked_phases=(),
        active_task_id=None,
        last_review=None,
        updated_at=args["now"],
    )
    with pytest.raises(MilestoneAuthorizationError, match="task or execution scope"):
        engine.build_initial_plan(goal, state=state)

    plan.write_bytes(b'{"plan":2}')
    with pytest.raises(MilestoneAuthorizationError, match="plan"):
        load_and_verify_milestone_authorization(ctx, **args)
    with pytest.raises(MilestoneAuthorizationError, match="plan"):
        asyncio.run(worker.execute_worker_task(task))

    plan.write_bytes(b'{"plan":1}')
    observed = []

    async def offline_worker(request, cfg, _env, model):
        observed.append(request.task_id)
        (Path(cfg.candidate_worktree) / "src/example.py").write_text(
            "OFFLINE_FIXTURE = True\n", encoding="utf-8"
        )
        return WorkerInvocationResponse(
            session_id="offline-session", model_used=model, summary="Wrote offline fixture"
        )

    governed_worker = AntigravitySubscriptionWorkerAutomation(
        SubscriptionWorkerConfig(
            candidate_worktree=candidate,
            evidence_output_dir=str(tmp_path / "governed-worker-evidence"),
            agent_name="worker",
            in_scope_paths=("src/example.py",),
            milestone_trust_context=ctx,
            budget_ledger_path=str(ledger.path),
            policy_trust_context=policy_trust.model_dump(mode="json"),
        ),
        qualification_report=_qualified_report(),
        worker_invoker=offline_worker,
    )
    with pytest.raises(MilestoneAuthorizationError, match="Queue dispatch"):
        asyncio.run(governed_worker.execute_worker_task(task))
    assert observed == []
    governed_worker = AntigravitySubscriptionWorkerAutomation(
        governed_worker.config.model_copy(update={"runtime_queue_path": str(queue.path)}),
        qualification_report=_qualified_report(),
        worker_invoker=offline_worker,
    )
    result = asyncio.run(governed_worker.execute_worker_task(task))
    assert observed == [task.task_id]
    assert result.receipt.candidate_commit_sha != candidate_sha
    assert result.receipt.session_id == "offline-session"
    assert ledger.load().milestone_worker_invocations_consumed == 1
    for outer_attempt, inner_pass, allowed in [(1, 1, True), (1, 2, True), (2, 0, False)]:
        decision = ledger.reserve_worker_invocation(
            event_id=f"limit-{outer_attempt}-{inner_pass}",
            task_id=task.task_id,
            outer_attempt=outer_attempt,
            inner_pass_index=inner_pass,
            candidate_sha=candidate_sha,
            loaded_policy=load_review_governance_policy(policy_trust),
            trust_context=policy_trust,
        )
        assert decision.allowed is allowed
    assert ledger.load().milestone_worker_invocations_consumed == 3

    if not initial_dispatch:
        return
    from tests.unit.test_c03_trusted_acceptance_and_dogfooding import _make_valid_gate_decision

    final_sha = result.receipt.candidate_commit_sha
    ledger.finalize_attempt_budget(
        reservation_id=reservation.reservation_id, attempt_id=reservation.attempt_id
    )
    suspended = queue.defer_task(
        task.task_id,
        candidate_sha=final_sha,
        checkpoint_id="cp-1",
        evidence_root=str(tmp_path),
        review_id="pending",
        reason="test",
    )
    binding = _make_valid_gate_decision(task.task_id, final_sha)
    receipt_file = plan.with_name("review-gate.json")
    receipt = binding.model_dump(mode="json")
    for data in (receipt["phase_gate_decision"], receipt["bound_review"]["provenance"]):
        data.update(project_id=task.project_id, phase_id=task.phase_id)
    receipt["session_audit"].update(
        worker_agent_id="worker",
        reviewer_provider_family="google_antigravity",
        independence_level="reduced_independence",
        reduced_independence=True,
    )
    good = json.dumps(receipt).encode()
    receipt_file.write_bytes(good)
    before_queue, before_ledger = queue.path.read_bytes(), ledger.path.read_bytes()
    plan.write_text(
        json.dumps(
            dict(
                action="finalize_deferred_review",
                acceptance_mode="experimental",
                attempt_id=suspended.attempts[-1].attempt_id,
                operation_id=reservation.operation_id,
                reservation_id=reservation.reservation_id,
                queue_path=str(queue.path),
                ledger_path=str(ledger.path),
                queue_sha256=sha256(before_queue).hexdigest(),
                ledger_sha256=sha256(before_ledger).hexdigest(),
                gate_receipt_path=str(receipt_file),
                gate_receipt_sha256=sha256(good).hexdigest(),
            )
        ),
        encoding="utf-8",
    )
    raw.update(revision=4, budget_limits={})
    raw["approved_scope"].update(
        plan_sha256=sha256(plan.read_bytes()).hexdigest(), baseline_commit_sha=final_sha
    )
    signed = json.dumps(sign_approval_record_hmac(raw, key)).encode()
    ctx.record_path.write_bytes(signed)
    continuation = ctx.model_copy(
        update=dict(expected_record_sha256=sha256(signed).hexdigest(), expected_revision=4)
    )
    queue = PersistentTaskQueue(
        queue.path, repair_budget_path=ledger.path, milestone_trust_context=continuation
    )
    receipt_file.write_bytes(good + b" ")
    with pytest.raises(ControllerError, match="receipt digest"):
        queue.finalize_deferred_review(task.task_id)
    assert queue.path.read_bytes() == before_queue
    receipt_file.write_bytes(good)
    completed = queue.finalize_deferred_review(task.task_id)
    assert completed.status == QueuedTaskStatus.COMPLETED
    assert completed.attempts[-1].operation_id == reservation.operation_id
    persisted = queue.path.read_bytes()
    assert queue.finalize_deferred_review(task.task_id) == completed
    assert queue.path.read_bytes() == persisted
    assert ledger.path.read_bytes() == before_ledger


def _issue_d_trust_context(
    tmp_path: Path,
    *,
    filename: str = "external_d_grant.json",
    record_id: str = "rec-d-bootstrap-01",
    approval_id: str = "ktritod-d-20261120",
    project_id: str = "proj-d",
    milestone_id: str = "milestone-d",
    commander_id: str = "K.TRITOD",
    workstreams: tuple[str, ...] = D_WORKSTREAMS,
    allowed_path_prefixes: tuple[str, ...] = ("src/", "tests/"),
) -> MilestoneAuthorizationTrustContext:
    trusted_root = (tmp_path / "controller_trusted_root").resolve()
    candidate_root = (tmp_path / "simulated_candidate").resolve()
    stable_root = (tmp_path / "simulated_stable").resolve()
    excluded_roots = (candidate_root, stable_root)
    record_path = trusted_root / filename
    raw_grant_bytes = (
        f"commander-grant:{project_id}:{milestone_id}:{approval_id}:{commander_id}"
    ).encode()
    record, record_sha256 = issue_milestone_authorization_record(
        raw_grant_bytes=raw_grant_bytes,
        record_id=record_id,
        approval_id=approval_id,
        project_id=project_id,
        milestone_id=milestone_id,
        commander_id=commander_id,
        approved_scope=ApprovedMilestoneScope(
            workstreams=workstreams,
            allowed_path_prefixes=allowed_path_prefixes,
        ),
        output_path=record_path,
        trusted_external_root=trusted_root,
        excluded_roots=excluded_roots,
        issued_at=datetime(2026, 11, 20, 10, 0, tzinfo=UTC),
    )
    return MilestoneAuthorizationTrustContext(
        record_path=record_path,
        expected_record_sha256=record_sha256,
        expected_approval_digest=record.approval_digest,
        trusted_external_root=trusted_root,
        excluded_roots=excluded_roots,
        expected_project_id=project_id,
        expected_milestone_id=milestone_id,
        expected_commander_id=commander_id,
        expected_approval_id=approval_id,
    )


def _d_contract(
    *,
    task_id: str = "task-d01-bootstrap",
    phase_id: str = "d01",
    milestone_id: str = "milestone-d",
    approval_id: str | None = "ktritod-d-20261120",
    approval_evidence_path: str | None = None,
    in_scope: tuple[str, ...] = ("src/aipc/controller/task_queue.py",),
) -> ApprovedTaskContract:
    return ApprovedTaskContract(
        task_id=task_id,
        phase_id=phase_id,
        milestone_id=milestone_id,
        title=f"Implement {phase_id}",
        objective=f"Bounded scope bootstrap for {phase_id}",
        in_scope=in_scope,
        validation_commands=("pytest tests/unit/test_d00_scope_bootstrap.py -q",),
        approval_id=approval_id,
        approval_evidence_path=approval_evidence_path,
    )


def _d_goal_spec(
    *,
    project_id: str = "proj-d",
    milestone_id: str = "milestone-d",
    phase_id: str = "d01",
    phase_name: str = "D01 Scope Bootstrap",
    approval_granted: bool = True,
    approval_id: str | None = "ktritod-d-20261120",
    milestone_trust_context: MilestoneAuthorizationTrustContext | None = None,
    in_scope_paths: tuple[str, ...] = ("src/aipc/controller/task_queue.py",),
) -> HumanGoalSpec:
    return HumanGoalSpec(
        project_id=project_id,
        project_name="AIPC",
        workspace=".",
        milestone_id=milestone_id,
        phase_id=phase_id,
        phase_name=phase_name,
        goal_statement="Execute bounded Milestone D workstream.",
        acceptance_criteria=(AcceptanceCriterion(id="ac-1", statement="Verify D scope"),),
        in_scope_paths=in_scope_paths,
        validation_commands=("pytest tests/unit/test_d00_scope_bootstrap.py -q",),
        approval_granted=approval_granted,
        approval_id=approval_id,
        milestone_trust_context=milestone_trust_context,
    )


@pytest.mark.parametrize("workstream", D_WORKSTREAMS)
def test_milestone_d_workstreams_allowed_with_valid_external_trust_context(
    tmp_path: Path, workstream: str
) -> None:
    trust_ctx = _issue_d_trust_context(tmp_path)
    verified = load_and_verify_milestone_authorization(
        trust_ctx,
        phase_id=workstream,
        in_scope_paths=("src/aipc/controller/task_queue.py",),
    )
    assert verified.milestone_id == "milestone-d"
    assert verified.project_id == "proj-d"

    contract = _d_contract(
        task_id=f"task-{workstream}-01",
        phase_id=workstream,
        approval_evidence_path=str(trust_ctx.record_path),
    )
    loaded_policy = LoadedReviewGovernancePolicy(
        policy=ReviewGovernancePolicy(
            policy_version="1.0",
            policy_id="policy-d-bootstrap-01",
            owner="K.TRITOD",
        ),
        policy_path=tmp_path / "policy.yaml",
        policy_sha256=DIGEST_1,
        approval_path=trust_ctx.record_path,
        approval_id="ktritod-d-20261120",
        approval_evidence_digest=DIGEST_1,
        authorized_by="K.TRITOD",
        project_id="proj-d",
        milestone_id="milestone-d",
    )
    ledger_path = tmp_path / "repair_budget_ledger.json"
    ledger = DurableRepairBudgetLedger(ledger_path)
    ledger.initialize(
        loaded_policy=loaded_policy,
        registered_roots=[contract.task_id],
    )
    queue = PersistentTaskQueue(
        tmp_path / "queue.json",
        repair_budget_path=ledger_path,
        milestone_trust_context=trust_ctx,
    )
    snap = queue.initialize(
        project_id="proj-d",
        milestone_id="milestone-d",
        contracts=[contract],
        approval_id="ktritod-d-20261120",
    )
    assert snap.milestone_id == "milestone-d"
    _, dispatched = queue.reserve_and_begin_dispatch(
        contract.task_id,
        ledger=ledger,
        worker_id="worker-1",
        provider="gemini",
        operation_id=f"op-{workstream}-01",
    )
    assert dispatched.status == QueuedTaskStatus.RUNNING

    goal = _d_goal_spec(
        phase_id=workstream,
        phase_name=f"Workstream {workstream}",
        milestone_trust_context=trust_ctx,
    )
    assert goal.milestone_id == "milestone-d"
    assert goal.phase_id == workstream

    manifest = TrustedHarnessManifest(
        manifest_id="manifest-d-01",
        project_id="proj-d",
        milestone_id="milestone-d",
        approval_id="ktritod-d-20261120",
        milestone_trust_context=trust_ctx,
        pinned_file_sha256={"tests/unit/test_d00_scope_bootstrap.py": DIGEST_1},
    )
    assert manifest.milestone_id == "milestone-d"
    assert_milestone_c_scope_authorized(
        "milestone-d",
        phase_id=workstream,
        task_id=f"task-{workstream}-01",
        approval_id="ktritod-d-20261120",
        project_id="proj-d",
        in_scope_paths=("src/aipc/controller/task_queue.py",),
        milestone_trust_context=trust_ctx,
    )


def test_milestone_d_rejected_when_trust_context_missing_or_yaml_claimed(
    tmp_path: Path,
) -> None:
    (tmp_path / "PROJECT.yaml").write_text(
        "project:\n  id: proj-d\nmilestone: milestone-d\nworkstreams: [d01, d02, d03]\n",
        encoding="utf-8",
    )

    trust_ctx = _issue_d_trust_context(tmp_path)
    contract = _d_contract(approval_evidence_path=str(trust_ctx.record_path))
    queue = PersistentTaskQueue(tmp_path / "queue.json")
    with pytest.raises(
        ControllerError,
        match="External milestone authorization trust context is required",
    ):
        queue.initialize(
            project_id="proj-d",
            milestone_id="milestone-d",
            contracts=[contract],
            approval_id="ktritod-d-20261120",
        )

    with pytest.raises(ValueError, match="requires Controller-owned milestone_trust_context"):
        _d_goal_spec(milestone_trust_context=None)

    with pytest.raises(ValueError, match=UNAUTHORIZED_MILESTONE_D_BLOCKED):
        TrustedHarnessManifest(
            manifest_id="manifest-d-no-ctx",
            project_id="proj-d",
            milestone_id="milestone-d",
            approval_id="ktritod-d-20261120",
            pinned_file_sha256={"tests/unit/test_d00_scope_bootstrap.py": DIGEST_1},
        )

    with pytest.raises(ValueError, match=UNAUTHORIZED_MILESTONE_D_BLOCKED):
        assert_milestone_c_scope_authorized(
            "milestone-d",
            phase_id="d01",
            approval_id="ktritod-d-20261120",
            project_id="proj-d",
        )

    # Legacy MilestoneAuthorizationEvidence and YAML-only grants are rejected.
    with pytest.raises(ValueError):
        MilestoneAuthorizationEvidence(
            approval_id="ktritod-d-20261120",
            project_id="proj-d",
            milestone_id="milestone-d",
        )

    yaml_path = trust_ctx.trusted_external_root / "self_claimed_d.yaml"
    yaml_path.write_text(
        "milestone_id: milestone-d\ndecision: APPROVED\nworkstreams: [d01, d02, d03]\n",
        encoding="utf-8",
    )
    yaml_ctx = trust_ctx.model_copy(update={"record_path": yaml_path})
    with pytest.raises(MilestoneAuthorizationError, match="YAML-only"):
        load_and_verify_milestone_authorization(yaml_ctx, phase_id="d01")
    with pytest.raises(ValueError, match="milestone_trust_context verification failed"):
        _d_goal_spec(milestone_trust_context=yaml_ctx)


def test_milestone_d_rejects_wrong_milestone_wrong_project_tampered_digest_and_scope(
    tmp_path: Path,
) -> None:
    c7_ctx = _issue_d_trust_context(
        tmp_path / "c7",
        milestone_id="milestone-c7",
        workstreams=("rce01", "rce02"),
        approval_id="appr-c7",
    )
    d_ctx = _issue_d_trust_context(tmp_path / "d", workstreams=("d01",))

    # Wrong milestone (milestone-c7) cannot authorize milestone-d / d01.
    with pytest.raises(MilestoneAuthorizationError):
        load_and_verify_milestone_authorization(c7_ctx, phase_id="d01")
    with pytest.raises(ControllerError, match="outside approved workstreams"):
        PersistentTaskQueue(tmp_path / "q_c7.json", milestone_trust_context=c7_ctx).initialize(
            project_id="proj-d",
            milestone_id="milestone-d",
            contracts=[_d_contract(approval_evidence_path=str(d_ctx.record_path))],
            approval_id="ktritod-d-20261120",
        )
    with pytest.raises(ValueError, match="milestone_trust_context verification failed"):
        _d_goal_spec(milestone_trust_context=c7_ctx)
    with pytest.raises(ValueError, match=UNAUTHORIZED_MILESTONE_D_BLOCKED):
        assert_milestone_c_scope_authorized(
            "milestone-d",
            phase_id="d01",
            project_id="proj-d",
            milestone_trust_context=c7_ctx,
        )

    # Workstream outside approved_scope (d02 not in ("d01",)) rejected.
    with pytest.raises(MilestoneAuthorizationError, match="outside approved workstreams"):
        load_and_verify_milestone_authorization(d_ctx, phase_id="d02")
    with pytest.raises(ValueError, match="milestone_trust_context verification failed"):
        _d_goal_spec(phase_id="d02", milestone_trust_context=d_ctx)

    # Wrong project rejected.
    with pytest.raises(ControllerError, match="does not match queue project_id"):
        PersistentTaskQueue(tmp_path / "q_proj.json", milestone_trust_context=d_ctx).initialize(
            project_id="wrong-project",
            milestone_id="milestone-d",
            contracts=[_d_contract(approval_evidence_path=str(d_ctx.record_path))],
            approval_id="ktritod-d-20261120",
        )
    with pytest.raises(ValueError, match="milestone_trust_context verification failed"):
        _d_goal_spec(project_id="wrong-project", milestone_trust_context=d_ctx)
    with pytest.raises(ValueError, match=UNAUTHORIZED_MILESTONE_D_BLOCKED):
        assert_milestone_c_scope_authorized(
            "milestone-d",
            phase_id="d01",
            project_id="wrong-project",
            milestone_trust_context=d_ctx,
        )

    # Tampered approval_digest and tampered record JSON rejected.
    tampered_digest_ctx = d_ctx.model_copy(update={"expected_approval_digest": "0" * 64})
    with pytest.raises(MilestoneAuthorizationError, match="approval_digest mismatch"):
        load_and_verify_milestone_authorization(tampered_digest_ctx, phase_id="d01")

    raw = json.loads(d_ctx.record_path.read_text(encoding="utf-8"))
    raw["commander_id"] = "OTHER"
    d_ctx.record_path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(MilestoneAuthorizationError, match="SHA-256 mismatch"):
        load_and_verify_milestone_authorization(d_ctx, phase_id="d01")
    with pytest.raises(ValueError, match="milestone_trust_context verification failed"):
        _d_goal_spec(milestone_trust_context=d_ctx)


def test_milestone_e_plus_strictly_rejected_even_with_external_grant(tmp_path: Path) -> None:
    d_ctx = _issue_d_trust_context(tmp_path)

    with pytest.raises(ValueError):
        ApprovedMilestoneScope(workstreams=("e01",), allowed_path_prefixes=("src/",))

    with pytest.raises(ValueError):
        ControllerMilestoneAuthorizationRecord(
            record_id="rec-e01",
            approval_id="appr-e01",
            project_id="proj-e",
            milestone_id="milestone-e",
            commander_id="K.TRITOD",
            approved_scope=ApprovedMilestoneScope(
                workstreams=("c01",),
                allowed_path_prefixes=("src/",),
            ),
            approval_digest=DIGEST_1,
            issued_at=datetime(2026, 11, 20, 10, 0, tzinfo=UTC),
        )

    with pytest.raises(ValueError):
        MilestoneAuthorizationTrustContext(
            record_path=d_ctx.record_path,
            expected_record_sha256=d_ctx.expected_record_sha256,
            expected_approval_digest=d_ctx.expected_approval_digest,
            trusted_external_root=d_ctx.trusted_external_root,
            excluded_roots=d_ctx.excluded_roots,
            expected_project_id="proj-d",
            expected_milestone_id="milestone-e",
            expected_commander_id="K.TRITOD",
        )

    for bad_ms, bad_phase in (
        ("milestone-e", "e01"),
        ("milestone-d", "e01"),
        ("milestone-d", "phase-26"),
        ("phase-26", "e01"),
    ):
        with pytest.raises(ValueError):
            _d_goal_spec(
                milestone_id=bad_ms,
                phase_id=bad_phase,
                milestone_trust_context=d_ctx,
            )
        with pytest.raises(ValueError):
            _d_contract(
                task_id=f"task-{bad_phase}",
                milestone_id=bad_ms,
                phase_id=bad_phase,
                approval_evidence_path=str(d_ctx.record_path),
            )
        with pytest.raises(ValueError, match=UNAUTHORIZED_MILESTONE_D_BLOCKED):
            assert_milestone_c_scope_authorized(
                bad_ms,
                phase_id=bad_phase,
                project_id="proj-d",
                milestone_trust_context=d_ctx,
            )


@pytest.mark.parametrize("bad_evidence_path", [None, "", "   "])
def test_milestone_d_bare_contract_without_approval_evidence_path_raises(
    bad_evidence_path: str | None,
) -> None:
    with pytest.raises(ValueError, match="requires an explicit approval_evidence_path"):
        _d_contract(
            task_id="task-bad-future",
            phase_id="d01",
            milestone_id="milestone-d",
            approval_id="appr-c6-01",
            approval_evidence_path=bad_evidence_path,
        )
