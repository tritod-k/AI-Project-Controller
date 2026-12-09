"""Authenticated recovery of a retained, charged terminal Worker failure."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from aipc.adapters.subscription_worker import WorkerAutomationReceipt
from aipc.controller.errors import ControllerError
from aipc.controller.milestone_authorization import (
    MilestoneAuthorizationError,
    MilestoneAuthorizationTrustContext,
    sign_approval_record_hmac,
)
from aipc.controller.repair_budget import (
    DurableRepairBudgetLedger,
    RepairBudgetError,
    _compute_ledger_state_digest,
    load_policy_trust_context,
)
from aipc.controller.task_queue import (
    ApprovedTaskContract,
    PersistentTaskQueue,
    reconcile_queue_and_budget_consistency,
)
from aipc.hardening.env_isolation import build_sanitized_child_env
from aipc.review.governance_policy import PolicyTrustContext


def _write(path, value):
    path.write_text(json.dumps(value) + "\n", encoding="utf-8")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.mark.parametrize("stage", ["finalize", "terminal_replay", "admit", "admission_replay"])
@pytest.mark.parametrize(
    "field,value",
    [
        ("consumed_provider", "openai"),
        ("consumed_attempt_id", "att-01-pass-01"),
        ("operation_id", "substituted"),
        ("policy_sha256", "b" * 64),
        ("consumed_worker_id", "other-worker"),
        ("candidate_sha", "b" * 40),
        ("root_task", "other-root"),
        ("approval_id", "other-authority"),
    ],
)
def test_consumption_conflicts_reject_before_either_write(tmp_path, stage, field, value):
    root, queue, ledger, path, auth = _failed(tmp_path)
    if stage != "finalize":
        queue.finalize_worker_failure(ledger=ledger, receipt_path=path, authority=auth)
    if stage in ("admit", "admission_replay"):
        auth, trust = _recovery(root, queue, ledger, path)
        if stage == "admission_replay":
            queue.admit_authenticated_recovery(
                ledger=ledger, authority=auth, policy_trust_context=trust
            )
    raw = json.loads(ledger._path.read_bytes())
    inv = next(r for r in raw["reservations"].values() if r["bucket"] == "INITIAL_INVOCATION")
    inv[field] = value
    raw["state_digest"] = _compute_ledger_state_digest(raw)
    _write(ledger._path, raw)
    before = queue.path.read_bytes(), ledger._path.read_bytes()
    with pytest.raises((ControllerError, RepairBudgetError, ValueError)):
        if stage in ("admit", "admission_replay"):
            queue.admit_authenticated_recovery(
                ledger=ledger, authority=auth, policy_trust_context=trust
            )
        else:
            queue.finalize_worker_failure(ledger=ledger, receipt_path=path, authority=auth)
    assert (queue.path.read_bytes(), ledger._path.read_bytes()) == before


@pytest.mark.parametrize(
    "state", ["pending", "interrupted", "queue_only", "wrong_actor", "pending_pass"]
)
def test_native_pending_dispatch_crash_and_bidirectional_replay(tmp_path, monkeypatch, state):
    root, queue, ledger, path, final_auth = _failed(tmp_path)
    queue.finalize_worker_failure(ledger=ledger, receipt_path=path, authority=final_auth)
    auth, trust = _recovery(root, queue, ledger, path)
    queue.admit_authenticated_recovery(ledger=ledger, authority=auth, policy_trust_context=trust)
    queue = PersistentTaskQueue(
        queue.path,
        repair_budget_path=ledger._path,
        policy_trust_context=trust,
        milestone_trust_context=auth,
    )
    clean_ledger = ledger._path.read_bytes()
    original_begin = queue.begin_dispatch

    def power_loss(*args, **kwargs):
        raise KeyboardInterrupt("simulated hard crash after Ledger reservation")

    monkeypatch.setattr(queue, "begin_dispatch", power_loss)
    with pytest.raises(KeyboardInterrupt):
        queue.reserve_and_begin_dispatch(
            "task",
            ledger=ledger,
            worker_id="worker",
            provider="gemini-antigravity",
            operation_id="recovery",
            candidate_sha="b" * 40,
            route="VERIFICATION_FAILURE",
            target_paths=("src/native.py",),
        )
    monkeypatch.setattr(queue, "begin_dispatch", original_begin)
    assert queue.load().tasks[0].current_attempt == 1
    assert ledger.load().milestone_consumed == 1
    assert ledger.load().milestone_worker_invocations_consumed == 1
    if state == "pending_pass":
        raw = json.loads(ledger._path.read_bytes())
        next(r for r in raw["reservations"].values() if r["bucket"] == "OUTER_REPAIR")[
            "inner_pass_index"
        ] = 1
        raw["state_digest"] = _compute_ledger_state_digest(raw)
        _write(ledger._path, raw)
    before = queue.path.read_bytes(), ledger._path.read_bytes()
    if state == "pending_pass":
        with pytest.raises((ControllerError, RepairBudgetError)):
            queue.admit_authenticated_recovery(
                ledger=ledger, authority=auth, policy_trust_context=trust
            )
        assert (queue.path.read_bytes(), ledger._path.read_bytes()) == before
        return
    queue.admit_authenticated_recovery(ledger=ledger, authority=auth, policy_trust_context=trust)
    assert (queue.path.read_bytes(), ledger._path.read_bytes()) == before
    if state == "wrong_actor":
        with pytest.raises(ControllerError):
            queue.reserve_and_begin_dispatch(
                "task",
                ledger=ledger,
                worker_id="forged-worker",
                provider="gemini-antigravity",
                operation_id="recovery",
                candidate_sha="b" * 40,
                route="VERIFICATION_FAILURE",
                target_paths=("src/native.py",),
            )
        assert (queue.path.read_bytes(), ledger._path.read_bytes()) == before
        return
    queue.reserve_and_begin_dispatch(
        "task",
        ledger=ledger,
        worker_id="worker",
        provider="gemini-antigravity",
        operation_id="recovery",
        candidate_sha="b" * 40,
        route="VERIFICATION_FAILURE",
        target_paths=("src/native.py",),
    )
    assert queue.load().tasks[0].current_attempt == 2
    assert ledger.load().milestone_consumed == 1  # same reservation; no second repair charge
    if state == "queue_only":
        ledger._path.write_bytes(clean_ledger)
    elif state == "interrupted":
        queue.mark_interrupted("task", reason="retained interruption")
    before = queue.path.read_bytes(), ledger._path.read_bytes()
    if state == "queue_only":
        with pytest.raises((ControllerError, RepairBudgetError)):
            queue.admit_authenticated_recovery(
                ledger=ledger, authority=auth, policy_trust_context=trust
            )
    else:
        task = queue.admit_authenticated_recovery(
            ledger=ledger, authority=auth, policy_trust_context=trust
        )
        assert task.status == ("INTERRUPTED" if state == "interrupted" else "RUNNING")
    assert (queue.path.read_bytes(), ledger._path.read_bytes()) == before


def _authority(root, name, plan, *, source="a" * 40, limits=None):
    plan = {**plan, "controller_lock_path": str(root.parent / "controller.lock")}
    plan_path = root / f"{name}-plan.json"
    plan_sha = _write(plan_path, plan)
    path = root / f"{name}.json"
    raw = dict(
        schema_version="1.0",
        record_id=name,
        approval_id=name,
        project_id="project",
        milestone_id="milestone-d",
        commander_id="K.TRITOD",
        source_authority="controller_owned_external_record",
        decision="APPROVED",
        issued_at=datetime.now(UTC).isoformat(),
        expires_at=(datetime.now(UTC) + timedelta(days=1)).isoformat(),
        revision=1,
        approval_digest="a" * 64,
        approved_scope=dict(
            workstreams=["d03"],
            task_ids=["task"],
            allowed_path_prefixes=["src/native.py"],
            baseline_commit_sha=source,
            plan_sha256=plan_sha,
        ),
        budget_limits=limits or dict(aggregate_worker_invocations=3),
    )
    digest = _write(path, sign_approval_record_hmac(raw, root.parent / "key"))
    return MilestoneAuthorizationTrustContext(
        record_path=path,
        expected_record_sha256=digest,
        expected_approval_digest="a" * 64,
        trusted_external_root=root,
        excluded_roots=(root.parent / "checkout",),
        expected_project_id="project",
        expected_milestone_id="milestone-d",
        expected_commander_id="K.TRITOD",
        expected_approval_id=name,
        required_phase_id="d03",
        required_in_scope_paths=("src/native.py",),
        hmac_key_path=root.parent / "key",
        approved_plan_path=plan_path,
        expected_revision=1,
    )


def _policy(root, name, auth, repairs):
    path = root / f"{name}-policy.json"
    digest = _write(
        path,
        dict(
            policy_version="1.0",
            policy_id=name,
            owner="K.TRITOD",
            repair_budget=dict(
                default_auto_code_repairs_per_task=repairs,
                total_auto_code_repairs_per_milestone=repairs,
            ),
        ),
    )
    trust = PolicyTrustContext(
        policy_path=path,
        expected_sha256=digest,
        trusted_external_root=root,
        excluded_roots=auth.excluded_roots,
        approval_path=auth.record_path,
        expected_approval_id=name,
        expected_owner="K.TRITOD",
        expected_project_id="project",
        expected_milestone_id="milestone-d",
        milestone_trust_context=auth,
    )
    return trust, load_policy_trust_context(trust)


def _failed(tmp_path, aggregate=3):
    root = tmp_path / "runtime"
    root.mkdir()
    (tmp_path / "key").write_bytes(b"a" * 32)
    auth = _authority(root, "original", {}, limits=dict(aggregate_worker_invocations=aggregate))
    policy_trust, policy = _policy(root, "original", auth, 0)
    contract = ApprovedTaskContract(
        task_id="task",
        phase_id="d03",
        milestone_id="milestone-d",
        title="native",
        objective="native recovery",
        in_scope=("src/native.py",),
        max_attempts=1,
        validation_commands=("python -m pytest",),
        approval_id="original",
        approval_evidence_path=str(auth.record_path),
    )
    ledger = DurableRepairBudgetLedger(root / "ledger.json")
    ledger.initialize(
        loaded_policy=policy,
        registered_roots=["task"],
        trust_context=policy_trust,
        contracts=[contract],
    )
    queue = PersistentTaskQueue(
        root / "queue.json",
        repair_budget_path=ledger._path,
        policy_trust_context=policy_trust,
        milestone_trust_context=auth,
    )
    queue.initialize(
        project_id="project",
        milestone_id="milestone-d",
        contracts=[contract],
        approval_id="original",
        approval_evidence_path=auth.record_path,
        milestone_trust_context=auth,
    )
    queue.reserve_and_begin_dispatch(
        "task",
        ledger=ledger,
        worker_id="worker",
        provider="gemini-antigravity",
        operation_id="initial",
        candidate_sha="a" * 40,
        route="INITIAL_WORKER_DISPATCH",
        target_paths=contract.in_scope,
    )
    inv = ledger.reserve_worker_invocation(
        loaded_policy=policy,
        trust_context=policy_trust,
        event_id="invocation",
        task_id="task",
        outer_attempt=1,
        inner_pass_index=0,
        candidate_sha="a" * 40,
        target_paths=contract.in_scope,
    ).reservation
    ledger.consume_worker_invocation(
        reservation_id=inv.reservation_id,
        dispatch_claim_id=inv.dispatch_claim_id,
        attempt_id="att-01-pass-00",
        worker_id="worker",
        provider="google",
        loaded_policy=policy,
        trust_context=policy_trust,
    )
    path = root / "failed.json"
    receipt = WorkerAutomationReceipt(
        receipt_id="failed",
        task_id="task",
        prompt_sha256="a" * 64,
        prompt_excerpt="native recovery",
        model_requested="model",
        model_used="model",
        session_id="session",
        candidate_worktree=str(tmp_path / "checkout"),
        base_commit_sha="a" * 40,
        candidate_commit_sha="a" * 40,
        receipt_json_path=str(path),
        forbidden_paths_violated=("src/extra.py",),
        inner_halt_reason="SCOPE_VIOLATION_BLOCKED",
        inner_reservation_ids=(inv.reservation_id,),
    )
    _write(path, receipt.model_dump(mode="json"))
    final_auth = _authority(
        root,
        "finalize",
        dict(
            terminal_finalization=dict(
                consumption_provenance=queue.capture_consumption_provenance(
                    ledger=ledger, task_id="task"
                ),
                task_id="task",
                operation_id="initial",
                receipt_path=str(path),
                receipt_sha256=_sha(path),
                previous_approval_id="original",
            )
        ),
        limits=dict(aggregate_worker_invocations=3, terminal_worker_finalizations=1),
    )
    return root, queue, ledger, path, final_auth


def test_scope_failure_finalizes_without_review_or_charge_reset(tmp_path):
    _, queue, ledger, path, auth = _failed(tmp_path)
    before = ledger.load()
    result = queue.finalize_worker_failure(ledger=ledger, receipt_path=path, authority=auth)
    assert result.status == "BLOCKED"
    assert result.attempts[0].review_id is None
    assert result.attempts[0].gate_verdict is None
    assert result.attempts[0].worker_receipt_sha256 == _sha(path)
    after = ledger.load()
    assert (
        after.milestone_worker_invocations_consumed == before.milestone_worker_invocations_consumed
    )
    assert after.milestone_consumed == before.milestone_consumed
    assert all(r.status == "CONSUMED" for r in after.reservations.values())
    queue_bytes, ledger_bytes = queue.path.read_bytes(), ledger._path.read_bytes()
    queue.finalize_worker_failure(ledger=ledger, receipt_path=path, authority=auth)
    assert (queue.path.read_bytes(), ledger._path.read_bytes()) == (queue_bytes, ledger_bytes)


def test_finalization_recovers_crash_after_ledger_write(tmp_path, monkeypatch):
    _, queue, ledger, path, auth = _failed(tmp_path)
    save = queue._save
    monkeypatch.setattr(queue, "_save", lambda _: (_ for _ in ()).throw(OSError("crash")))
    with pytest.raises(OSError, match="crash"):
        queue.finalize_worker_failure(ledger=ledger, receipt_path=path, authority=auth)
    assert queue.load().tasks[0].status == "RUNNING"
    assert all(r.status == "CONSUMED" for r in ledger.load().reservations.values())
    monkeypatch.setattr(queue, "_save", save)
    queue.finalize_worker_failure(ledger=ledger, receipt_path=path, authority=auth)
    assert queue.load().tasks[0].status == "BLOCKED"
    assert ledger.load().milestone_worker_invocations_consumed == 1


@pytest.mark.parametrize("tamper", ["receipt", "grant", "invocation"])
def test_unauthorized_finalization_preserves_state(tmp_path, tamper):
    _, queue, ledger, path, auth = _failed(tmp_path)
    if tamper == "receipt":
        raw = json.loads(path.read_bytes())
        raw["base_commit_sha"] = "b" * 40
        _write(path, raw)
    elif tamper == "grant":
        raw = json.loads(auth.record_path.read_bytes())
        raw["commander_id"] = "other"
        _write(auth.record_path, raw)
    else:
        # A valid signed receipt plan still cannot invent a charged invocation.
        raw = json.loads(path.read_bytes())
        raw["inner_reservation_ids"] = ["missing"]
        _write(path, raw)
        plan = json.loads(auth.approved_plan_path.read_bytes())
        plan["terminal_finalization"]["receipt_sha256"] = _sha(path)
        auth = _authority(
            path.parent,
            "finalize-invalid",
            plan,
            limits=dict(aggregate_worker_invocations=3, terminal_worker_finalizations=1),
        )
    before = queue.path.read_bytes(), ledger._path.read_bytes()
    with pytest.raises((ControllerError, MilestoneAuthorizationError)):
        queue.finalize_worker_failure(ledger=ledger, receipt_path=path, authority=auth)
    assert (queue.path.read_bytes(), ledger._path.read_bytes()) == before


def _recovery(root, queue, ledger, path, aggregate=3, consumed=1):
    previous = queue.load().tasks[0]
    contract = previous.contract.model_copy(
        update=dict(
            max_attempts=2,
            approval_id="recovery",
            approval_evidence_path=str(root / "recovery.json"),
        )
    )
    _write(
        root / "recovery-policy.json",
        dict(
            policy_version="1.0",
            policy_id="recovery",
            owner="K.TRITOD",
            repair_budget=dict(
                default_auto_code_repairs_per_task=1, total_auto_code_repairs_per_milestone=1
            ),
        ),
    )
    plan = dict(
        recovery_admission=dict(
            dispatch_operation_id="recovery",
            dispatch_binding=dict(worker_id="worker", provider_id="gemini-antigravity"),
            consumption_provenance=queue.capture_consumption_provenance(
                ledger=ledger, task_id="task"
            ),
            task_id="task",
            previous_approval_id="original",
            previous_queue_sha256=_sha(queue.path),
            previous_ledger_sha256=_sha(ledger._path),
            previous_contract=previous.contract.model_dump(mode="json"),
            previous_contract_history=[
                c.model_dump(mode="json") for c in previous.contract_history
            ],
            previous_authority_history=list(ledger.load().authority_history),
            previous_policy_id=ledger.load().policy_id,
            previous_policy_sha256=ledger.load().policy_sha256,
            worker_receipt_sha256=_sha(path),
            contract=contract.model_dump(mode="json"),
            policy_sha256=_sha(root / "recovery-policy.json"),
        )
    )
    auth = _authority(
        root,
        "recovery",
        plan,
        source="b" * 40,
        limits=dict(
            aggregate_worker_invocations=aggregate,
            outer_recovery_worker_invocations=1,
            additional_worker_invocations=2,
            worker_invocations_already_consumed=consumed,
            cisl_corrections=1,
            automatic_outer_repairs=0,
        ),
    )
    policy_trust, _ = _policy(root, "recovery", auth, 1)
    return auth, policy_trust


def test_recovery_preserves_contract_attempt_and_consumption(tmp_path):
    root, queue, ledger, path, final_auth = _failed(tmp_path)
    queue.finalize_worker_failure(ledger=ledger, receipt_path=path, authority=final_auth)
    before = queue.load().tasks[0]
    auth, policy_trust = _recovery(root, queue, ledger, path)
    result = queue.admit_authenticated_recovery(
        ledger=ledger, authority=auth, policy_trust_context=policy_trust
    )
    assert result.status == "ELIGIBLE"
    assert result.contract_history == (before.contract,)
    assert result.attempts == before.attempts
    assert result.current_attempt == 1 and result.contract.max_attempts == 2
    state = ledger.load(
        loaded_policy=load_policy_trust_context(policy_trust), trust_context=policy_trust
    )
    assert state.milestone_worker_invocations_consumed == 1
    assert state.milestone_worker_invocations_limit == 3
    assert state.registered_roots["task"].worker_invocations_consumed == 1
    assert state.authority_history[0]["approval_id"] == "original"
    saved = queue.path.read_bytes(), ledger._path.read_bytes()
    queue.admit_authenticated_recovery(
        ledger=ledger, authority=auth, policy_trust_context=policy_trust
    )
    assert (queue.path.read_bytes(), ledger._path.read_bytes()) == saved


def test_recovery_admission_crash_and_dispatch_uses_remaining_allowance(tmp_path, monkeypatch):
    root, queue, ledger, path, final_auth = _failed(tmp_path)
    queue.finalize_worker_failure(ledger=ledger, receipt_path=path, authority=final_auth)
    auth, policy_trust = _recovery(root, queue, ledger, path)
    save = queue._save
    monkeypatch.setattr(queue, "_save", lambda _: (_ for _ in ()).throw(OSError("crash")))
    with pytest.raises(OSError, match="crash"):
        queue.admit_authenticated_recovery(
            ledger=ledger, authority=auth, policy_trust_context=policy_trust
        )
    assert queue.load().tasks[0].status == "BLOCKED"
    monkeypatch.setattr(queue, "_save", save)
    queue.admit_authenticated_recovery(
        ledger=ledger, authority=auth, policy_trust_context=policy_trust
    )
    queue = PersistentTaskQueue(
        queue.path,
        repair_budget_path=ledger._path,
        policy_trust_context=policy_trust,
        milestone_trust_context=auth,
    )
    _, task = queue.reserve_and_begin_dispatch(
        "task",
        ledger=ledger,
        worker_id="worker",
        provider="gemini-antigravity",
        operation_id="recovery",
        candidate_sha="b" * 40,
        route="VERIFICATION_FAILURE",
        target_paths=("src/native.py",),
    )
    assert task.current_attempt == 2
    assert len(task.attempts) == 2
    assert ledger.load().milestone_consumed == 1
    assert ledger.load().milestone_worker_invocations_consumed == 1


def test_unsigned_or_unpinned_recovery_cannot_mutate_state(tmp_path):
    root, queue, ledger, path, final_auth = _failed(tmp_path)
    queue.finalize_worker_failure(ledger=ledger, receipt_path=path, authority=final_auth)
    auth, policy_trust = _recovery(root, queue, ledger, path)
    _write(auth.approved_plan_path, dict(recovery_admission=dict(task_id="other")))
    before = queue.path.read_bytes(), ledger._path.read_bytes()
    with pytest.raises((ControllerError, MilestoneAuthorizationError)):
        queue.admit_authenticated_recovery(
            ledger=ledger, authority=auth, policy_trust_context=policy_trust
        )
    assert (queue.path.read_bytes(), ledger._path.read_bytes()) == before


def test_existing_ledger_without_new_history_field_loads_without_rewrite(tmp_path):
    _, _, ledger, _, _ = _failed(tmp_path)
    raw = json.loads(ledger._path.read_bytes())
    raw.pop("authority_history", None)
    raw["state_digest"] = _compute_ledger_state_digest(raw)
    _write(ledger._path, raw)
    before = ledger._path.read_bytes()
    assert ledger.load().milestone_worker_invocations_consumed == 1
    assert ledger._path.read_bytes() == before


def test_native_receipt_only_cli_never_qualifies_or_invokes_worker(tmp_path, monkeypatch):
    import aipc.adapters.subscription_worker as worker

    root, queue, ledger, path, auth = _failed(tmp_path)
    job_path = root / "finalize-job.json"
    _write(
        job_path,
        dict(
            operation="finalize_failure",
            queue_path=str(queue.path),
            ledger_path=str(ledger._path),
            receipt_path=str(path),
            recovery_authority=auth.model_dump(mode="json"),
        ),
    )
    monkeypatch.setattr(
        worker,
        "qualify_antigravity_subscription_runtime",
        lambda: (_ for _ in ()).throw(AssertionError("Must not qualify or invoke a Worker")),
    )
    controller = json.loads(job_path.read_bytes())
    controller["controller_lock_path"] = str(root.parent / "controller.lock")
    assert worker.run_cli_worker_job(job_path, recovery_controller_context=controller) == 0
    assert queue.load().tasks[0].status == "BLOCKED"


def test_failure_finalizer_resolves_native_crash_escalation(tmp_path):
    _, queue, ledger, path, auth = _failed(tmp_path)
    assert reconcile_queue_and_budget_consistency(queue, ledger).status == "RECONCILIATION_REQUIRED"
    queue.finalize_worker_failure(ledger=ledger, receipt_path=path, authority=auth)
    assert reconcile_queue_and_budget_consistency(queue, ledger).passed
    assert queue.load().tasks[0].status == "BLOCKED"
    assert ledger.load().milestone_worker_invocations_consumed == 1


@pytest.mark.parametrize(
    "tamper", [None, "agent_name", "provider_id", "prompt", "checkout", "startup", "provider"]
)
def test_native_dispatch_returns_to_existing_worker_after_authenticated_admission(
    tmp_path, monkeypatch, tamper
):
    import aipc.adapters.subscription_worker as worker

    root, queue, ledger, path, final_auth = _failed(tmp_path)
    queue.finalize_worker_failure(ledger=ledger, receipt_path=path, authority=final_auth)
    auth, policy_trust = _recovery(root, queue, ledger, path)
    # Pin the native dispatch identity in a freshly signed plan before admission.
    plan = json.loads(auth.approved_plan_path.read_bytes())
    plan["recovery_admission"]["dispatch_operation_id"] = "recovery"
    auth = _authority(
        root,
        "recovery",
        plan,
        source="b" * 40,
        limits=json.loads(auth.record_path.read_bytes())["budget_limits"],
    )
    policy_trust, _ = _policy(root, "recovery", auth, 1)
    config = dict(
        candidate_worktree=str(tmp_path / "checkout"),
        evidence_output_dir=str(root / "worker"),
        in_scope_paths=["src/native.py"],
        model_requested="approved-model",
        agent_name="worker",
        provider_id="gemini-antigravity",
        enable_cisl_inner_loop=True,
        max_inner_correction_passes=1,
        milestone_trust_context=auth.model_dump(mode="json"),
        policy_trust_context=policy_trust.model_dump(mode="json"),
        budget_ledger_path=str(ledger._path),
        runtime_queue_path=str(queue.path),
    )
    job = dict(
        operation="dispatch_recovery",
        queue_path=str(queue.path),
        ledger_path=str(ledger._path),
        recovery_authority=auth.model_dump(mode="json"),
        recovery_policy_trust_context=policy_trust.model_dump(mode="json"),
        worker_config=config,
        task_request=dict(
            schema_version="1.0",
            task_id="task",
            project_id="project",
            phase_id="d03",
            attempt=2,
            task_type="implementation",
            prompt="native recovery",
            workspace=str(tmp_path / "checkout"),
            allowed_tools=["filesystem"],
            forbidden_actions=["network", "shell", "git"],
            timeout_seconds=60,
            metadata=dict(milestone_id="milestone-d"),
        ),
    )
    from aipc.domain.models import TaskRequest
    from aipc.review.context import digest

    plan["recovery_admission"]["dispatch_binding"] = dict(
        worker_id=config["agent_name"],
        provider_id=config["provider_id"],
        task_sha256=digest(TaskRequest.model_validate(job["task_request"])),
        worker_config_sha256=digest(
            worker.SubscriptionWorkerConfig.model_validate(config).model_copy(
                update=dict(milestone_trust_context=None, policy_trust_context=None)
            )
        ),
    )
    auth = _authority(
        root,
        "recovery",
        plan,
        source="b" * 40,
        limits=json.loads(auth.record_path.read_bytes())["budget_limits"],
    )
    policy_trust, _ = _policy(root, "recovery", auth, 1)
    config.update(
        milestone_trust_context=auth.model_dump(mode="json"),
        policy_trust_context=policy_trust.model_dump(mode="json"),
    )
    job.update(
        recovery_authority=auth.model_dump(mode="json"),
        recovery_policy_trust_context=policy_trust.model_dump(mode="json"),
    )
    queue.admit_authenticated_recovery(
        ledger=ledger, authority=auth, policy_trust_context=policy_trust
    )
    monkeypatch.setattr(
        worker,
        "_run_git",
        lambda _, args, __: subprocess.CompletedProcess(
            args, 0, stdout="b" * 40 if args[0] == "rev-parse" else "", stderr=""
        ),
    )
    monkeypatch.setattr(worker, "qualify_antigravity_subscription_runtime", lambda: object())
    monkeypatch.setattr(
        worker, "select_preferred_worker_model", lambda _, preferred_model: preferred_model
    )
    controller = json.loads(json.dumps(job))
    controller["controller_lock_path"] = str(root.parent / "controller.lock")
    if tamper == "provider":
        (tmp_path / "checkout").mkdir()
        calls = []

        async def provider_stub(*args):
            calls.append(args)
            raise RuntimeError("test provider boundary reached")

        monkeypatch.setattr(
            worker.AntigravitySubscriptionWorkerAutomation,
            "_verify_runtime_qualification",
            lambda self, **kwargs: "approved-model",
        )
        with pytest.raises(worker.AgentError, match="Non-retryable"):
            worker._run_native_recovery_operation(
                job, controller_context=controller, worker_invoker=provider_stub
            )
        assert len(calls) == 1
        assert calls[0][0].attempt == 2
        assert queue.load().tasks[0].current_attempt == 2
        assert ledger.load().milestone_worker_invocations_consumed >= 1
        return
    if tamper in ("agent_name", "provider_id", "prompt"):
        if tamper == "prompt":
            job["task_request"]["prompt"] = "unapproved task"
        else:
            job["worker_config"][tamper] = "codex" if tamper == "provider_id" else "other-worker"
        before = queue.path.read_bytes(), ledger._path.read_bytes()
        job_path = root / "invalid-dispatch.json"
        _write(job_path, job)
        with pytest.raises(ControllerError, match="dispatch binding"):
            worker.run_cli_worker_job(job_path, recovery_controller_context=controller)
        assert (queue.path.read_bytes(), ledger._path.read_bytes()) == before
        return
    if tamper == "checkout":
        import aipc.project.workspace_git_checkpoint as checkpoint

        original_lock = checkpoint.acquire_controller_lock
        locked = False

        @contextmanager
        def changed_while_waiting(path):
            nonlocal locked
            with original_lock(path):
                locked = True
                yield

        monkeypatch.setattr(checkpoint, "acquire_controller_lock", changed_while_waiting)
        monkeypatch.setattr(
            worker,
            "_run_git",
            lambda _, args, __: subprocess.CompletedProcess(
                args,
                0,
                stdout=(("c" if locked else "b") * 40) if args[0] == "rev-parse" else "",
                stderr="",
            ),
        )
        before = queue.path.read_bytes(), ledger._path.read_bytes()
        with pytest.raises(ControllerError, match="checkout changed"):
            worker._run_native_recovery_operation(job, controller_context=controller)
        assert (queue.path.read_bytes(), ledger._path.read_bytes()) == before
        return
    if tamper == "startup":
        import aipc.project.workspace_git_checkpoint as checkpoint

        native_entrypoint = worker.run_cli_worker_job
        original_lock = checkpoint.acquire_controller_lock
        locked = False
        started = False

        @contextmanager
        def owning_lock(path):
            nonlocal locked
            with original_lock(path):
                locked = True
                try:
                    yield
                finally:
                    locked = False

        def drift_at_startup(*args, **kwargs):
            nonlocal started
            assert locked, "Native controller lock must protect the real Worker handoff"
            started = True
            return native_entrypoint(*args, **kwargs)

        monkeypatch.setattr(checkpoint, "acquire_controller_lock", owning_lock)
        monkeypatch.setattr(worker, "run_cli_worker_job", drift_at_startup)
        monkeypatch.setattr(
            worker,
            "_run_git",
            lambda _, args, __: subprocess.CompletedProcess(
                args,
                0,
                stdout=(("c" if started else "b") * 40) if args[0] == "rev-parse" else "",
                stderr="",
            ),
        )
        with pytest.raises(MilestoneAuthorizationError, match="source|baseline|SHA"):
            worker._run_native_recovery_operation(job, controller_context=controller)
        assert queue.load().reconciliation_required
        assert queue.load().tasks[0].status == "RECONCILIATION_REQUIRED"
        assert ledger.load().milestone_worker_invocations_consumed == 1
        assert ledger.load().milestone_consumed == 1
        return
    returned = []
    monkeypatch.setattr(
        worker, "run_cli_worker_job", lambda *args, **kwargs: returned.append(kwargs) or 0
    )
    assert worker._run_native_recovery_operation(job, controller_context=controller) == 0
    assert returned[0]["_job_data"]["worker_config"] == config
    assert returned[0]["_job_data"]["preferred_model"] == config["model_requested"]
    assert "queue_path" not in returned[0]["_job_data"]
    assert queue.load().tasks[0].current_attempt == 2
    assert ledger.load().milestone_worker_invocations_consumed == 1


def test_authority_limit_read_race_cannot_authorize_failure_finalization(tmp_path, monkeypatch):
    root, queue, ledger, path, auth = _failed(tmp_path)
    plan = json.loads(auth.approved_plan_path.read_bytes())
    auth = _authority(
        root,
        "zero-finalizations",
        plan,
        limits=dict(aggregate_worker_invocations=3, terminal_worker_finalizations=0),
    )
    raw = json.loads(auth.record_path.read_bytes())
    raw["budget_limits"]["terminal_worker_finalizations"] = 1
    tampered = json.dumps(raw).encode()
    read_bytes = Path.read_bytes
    calls = 0

    def racing_read(target):
        nonlocal calls
        if target == auth.record_path:
            calls += 1
            if calls == 2:
                return tampered
        return read_bytes(target)

    monkeypatch.setattr(Path, "read_bytes", racing_read)
    before = queue.path.read_bytes(), ledger._path.read_bytes()
    with pytest.raises(ControllerError):
        queue.finalize_worker_failure(ledger=ledger, receipt_path=path, authority=auth)
    assert (queue.path.read_bytes(), ledger._path.read_bytes()) == before


def test_bounded_recovery_rejects_higher_existing_and_signed_aggregate(tmp_path):
    root, queue, ledger, path, final_auth = _failed(tmp_path, aggregate=4)
    queue.finalize_worker_failure(ledger=ledger, receipt_path=path, authority=final_auth)
    auth, policy_trust = _recovery(root, queue, ledger, path, aggregate=4, consumed=1)
    before = queue.path.read_bytes(), ledger._path.read_bytes()
    from aipc.controller.repair_budget import RepairBudgetError

    with pytest.raises(RepairBudgetError):
        queue.admit_authenticated_recovery(
            ledger=ledger, authority=auth, policy_trust_context=policy_trust
        )
    assert (queue.path.read_bytes(), ledger._path.read_bytes()) == before


def test_receipt_must_account_for_every_charged_invocation_in_attempt(tmp_path):
    _, queue, ledger, path, auth = _failed(tmp_path)
    trust = queue.policy_trust_context
    policy = load_policy_trust_context(trust)
    inv = ledger.reserve_worker_invocation(
        loaded_policy=policy,
        trust_context=trust,
        event_id="additional-correction",
        task_id="task",
        outer_attempt=1,
        inner_pass_index=1,
        candidate_sha="a" * 40,
        target_paths=("src/native.py",),
    ).reservation
    ledger.consume_worker_invocation(
        reservation_id=inv.reservation_id,
        dispatch_claim_id=inv.dispatch_claim_id,
        attempt_id="att-01-pass-01",
        worker_id="worker",
        provider="google",
        loaded_policy=policy,
        trust_context=trust,
    )
    before = queue.path.read_bytes(), ledger._path.read_bytes()
    with pytest.raises(ControllerError, match="invocation|consumption"):
        queue.finalize_worker_failure(ledger=ledger, receipt_path=path, authority=auth)
    assert (queue.path.read_bytes(), ledger._path.read_bytes()) == before


@pytest.mark.parametrize("substitution", ["authority", "policy", "queue", "missing"])
def test_recovery_cli_rejects_job_supplied_controller_trust(tmp_path, substitution):
    import aipc.adapters.subscription_worker as worker

    root, queue, ledger, path, auth = _failed(tmp_path)
    job = dict(
        operation="finalize_failure",
        queue_path=str(queue.path),
        ledger_path=str(ledger._path),
        receipt_path=str(path),
        recovery_authority=auth.model_dump(mode="json"),
    )
    controller = json.loads(json.dumps(job))
    controller["controller_lock_path"] = str(root.parent / "controller.lock")
    if substitution == "authority":
        alternate = root.parent / "substituted-key"
        alternate.write_bytes((root.parent / "key").read_bytes())
        job["recovery_authority"]["hmac_key_path"] = str(alternate)
    elif substitution == "policy":
        job["recovery_policy_trust_context"] = dict(policy_path=str(root / "forged"))
    elif substitution == "queue":
        job["queue_path"] = str(root / "other-queue.json")
    before = queue.path.read_bytes(), ledger._path.read_bytes()
    with pytest.raises(ControllerError, match="controller trust"):
        worker._run_native_recovery_operation(
            job, controller_context=None if substitution == "missing" else controller
        )
    assert (queue.path.read_bytes(), ledger._path.read_bytes()) == before


@pytest.mark.parametrize("invalid", ["missing", "malformed", "nonterminal", "receipt_bytes"])
def test_recovery_admission_requires_real_terminal_receipt(tmp_path, invalid):
    root, queue, ledger, path, final_auth = _failed(tmp_path)
    queue.finalize_worker_failure(ledger=ledger, receipt_path=path, authority=final_auth)
    snap = queue.load()
    task = snap.tasks[0]
    changes = (
        dict(worker_receipt_sha256=None if invalid == "missing" else "invalid-digest")
        if invalid in ("missing", "malformed")
        else dict(dispatch_stage="DISPATCHED")
        if invalid == "nonterminal"
        else {}
    )
    attempt = task.attempts[-1].model_copy(update=changes)
    queue._replace_task(snap, task.model_copy(update=dict(attempts=(attempt,))))
    auth, policy = _recovery(root, queue, ledger, path)
    plan = json.loads(auth.approved_plan_path.read_bytes())
    plan["recovery_admission"]["worker_receipt_sha256"] = attempt.worker_receipt_sha256
    auth = _authority(
        root,
        "recovery",
        plan,
        source="b" * 40,
        limits=json.loads(auth.record_path.read_bytes())["budget_limits"],
    )
    policy, _ = _policy(root, "recovery", auth, 1)
    if invalid == "receipt_bytes":
        path.write_bytes(path.read_bytes() + b" ")
    before = queue.path.read_bytes(), ledger._path.read_bytes()
    with pytest.raises(ControllerError, match="terminal receipt|consumption provenance"):
        queue.admit_authenticated_recovery(
            ledger=ledger, authority=auth, policy_trust_context=policy
        )
    assert (queue.path.read_bytes(), ledger._path.read_bytes()) == before


def test_admission_replay_rechecks_terminal_receipt_before_either_write(tmp_path):
    root, queue, ledger, path, final_auth = _failed(tmp_path)
    queue.finalize_worker_failure(ledger=ledger, receipt_path=path, authority=final_auth)
    auth, policy = _recovery(root, queue, ledger, path)
    queue.admit_authenticated_recovery(ledger=ledger, authority=auth, policy_trust_context=policy)
    snap = queue.load()
    task = snap.tasks[0]
    invalid = task.attempts[-1].model_copy(update=dict(worker_receipt_sha256=None))
    queue._replace_task(snap, task.model_copy(update=dict(attempts=(invalid,))))
    before = queue.path.read_bytes(), ledger._path.read_bytes()
    with pytest.raises(ControllerError, match="terminal receipt|consumption provenance"):
        queue.admit_authenticated_recovery(
            ledger=ledger, authority=auth, policy_trust_context=policy
        )
    assert (queue.path.read_bytes(), ledger._path.read_bytes()) == before


def test_signed_duplicate_receipt_invocations_are_rejected_before_write(tmp_path):
    root, queue, ledger, path, auth = _failed(tmp_path)
    receipt = json.loads(path.read_bytes())
    receipt["inner_reservation_ids"] *= 2
    _write(path, receipt)
    plan = json.loads(auth.approved_plan_path.read_bytes())
    plan["terminal_finalization"]["receipt_sha256"] = _sha(path)
    auth = _authority(
        root,
        "duplicate-receipt",
        plan,
        limits=dict(aggregate_worker_invocations=3, terminal_worker_finalizations=1),
    )
    before = queue.path.read_bytes(), ledger._path.read_bytes()
    with pytest.raises(ControllerError):
        queue.finalize_worker_failure(ledger=ledger, receipt_path=path, authority=auth)
    assert (queue.path.read_bytes(), ledger._path.read_bytes()) == before


@pytest.mark.parametrize("replay", [False, True])
def test_failure_finalizer_rejects_conflicting_attempt_source(tmp_path, replay):
    _, queue, ledger, path, auth = _failed(tmp_path)
    if replay:
        queue.finalize_worker_failure(ledger=ledger, receipt_path=path, authority=auth)
    snap = queue.load()
    task = snap.tasks[0]
    attempt = task.attempts[-1].model_copy(update=dict(candidate_sha="b" * 40))
    queue._replace_task(snap, task.model_copy(update=dict(attempts=(attempt,))))
    before = queue.path.read_bytes(), ledger._path.read_bytes()
    with pytest.raises(ControllerError, match="binding"):
        queue.finalize_worker_failure(ledger=ledger, receipt_path=path, authority=auth)
    assert (queue.path.read_bytes(), ledger._path.read_bytes()) == before


def test_native_recovery_admission_rejects_signed_wrong_revision(tmp_path):
    root, queue, ledger, path, final_auth = _failed(tmp_path)
    queue.finalize_worker_failure(ledger=ledger, receipt_path=path, authority=final_auth)
    auth, policy = _recovery(root, queue, ledger, path)
    raw = json.loads(auth.record_path.read_bytes())
    raw["revision"] = 2
    _write(auth.record_path, sign_approval_record_hmac(raw, root.parent / "key"))
    auth = auth.model_copy(update=dict(expected_record_sha256=_sha(auth.record_path)))
    before = queue.path.read_bytes(), ledger._path.read_bytes()
    with pytest.raises(MilestoneAuthorizationError, match="revision"):
        queue.admit_authenticated_recovery(
            ledger=ledger, authority=auth, policy_trust_context=policy
        )
    assert (queue.path.read_bytes(), ledger._path.read_bytes()) == before


def test_native_cli_job_cannot_replace_controller_trust_file_and_pin(tmp_path):
    root, queue, ledger, path, auth = _failed(tmp_path)
    controller = dict(
        queue_path=str(queue.path),
        ledger_path=str(ledger._path),
        controller_lock_path=str(root.parent / "controller.lock"),
        recovery_authority=auth.model_dump(mode="json"),
    )
    trusted_file = root / "controller-owned-trust.json"
    trusted_pin = _write(trusted_file, controller)
    forged_key = root.parent / "forged-key"
    forged_key.write_bytes(b"b" * 32)
    forged_record = root / "forged-authority.json"
    _write(
        forged_record,
        sign_approval_record_hmac(json.loads(auth.record_path.read_bytes()), forged_key),
    )
    forged_trust = {
        **controller["recovery_authority"],
        "record_path": str(forged_record),
        "hmac_key_path": str(forged_key),
        "expected_record_sha256": _sha(forged_record),
    }
    forged_file = root / "job-owned-trust.json"
    forged_pin = _write(forged_file, {**controller, "recovery_authority": forged_trust})
    job_path = root / "forged-job.json"
    _write(
        job_path,
        {
            **controller,
            "operation": "finalize_failure",
            "receipt_path": str(path),
            "recovery_authority": forged_trust,
            "recovery_trust_context_path": str(forged_file),
            "recovery_trust_sha256": forged_pin,
        },
    )
    before = queue.path.read_bytes(), ledger._path.read_bytes()
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "tools.sanitized_exec",
            sys.executable,
            "-B",
            "-m",
            "aipc.adapters.subscription_worker",
            str(job_path),
            "--recovery-trust-context",
            str(trusted_file),
            "--recovery-trust-sha256",
            trusted_pin,
        ],
        cwd=Path(__file__).resolve().parents[2],
        env=build_sanitized_child_env(),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "independent controller trust" in result.stderr
    assert (queue.path.read_bytes(), ledger._path.read_bytes()) == before


@pytest.mark.parametrize(
    "field,value",
    [
        ("dispatch_stage", "DISPATCHED"),
        ("completed_at", None),
        ("worker_receipt_path", "different-receipt"),
        ("failure_reason", "other-failure"),
        ("review_id", "unrelated-review"),
        ("review_verdict", "PASS"),
        ("gate_verdict", "PASS"),
        ("candidate_sha", None),
        ("evidence_root", "different-root"),
    ],
)
def test_terminal_replay_requires_complete_review_free_failure(tmp_path, field, value):
    _, queue, ledger, path, auth = _failed(tmp_path)
    queue.finalize_worker_failure(ledger=ledger, receipt_path=path, authority=auth)
    snap = queue.load()
    task = snap.tasks[0]
    attempt = task.attempts[-1].model_copy(update={field: value})
    queue._replace_task(snap, task.model_copy(update=dict(attempts=(attempt,))))
    before = queue.path.read_bytes(), ledger._path.read_bytes()
    with pytest.raises(ControllerError):
        queue.finalize_worker_failure(ledger=ledger, receipt_path=path, authority=auth)
    assert (queue.path.read_bytes(), ledger._path.read_bytes()) == before


@pytest.mark.parametrize(
    "field,value",
    [
        ("last_candidate_sha", None),
        ("last_evidence_root", None),
        ("blocker_reason", "other-failure"),
    ],
)
def test_terminal_replay_requires_consistent_task_summary(tmp_path, field, value):
    _, queue, ledger, path, auth = _failed(tmp_path)
    queue.finalize_worker_failure(ledger=ledger, receipt_path=path, authority=auth)
    snap = queue.load()
    queue._replace_task(snap, snap.tasks[0].model_copy(update={field: value}))
    before = queue.path.read_bytes(), ledger._path.read_bytes()
    with pytest.raises(ControllerError):
        queue.finalize_worker_failure(ledger=ledger, receipt_path=path, authority=auth)
    assert (queue.path.read_bytes(), ledger._path.read_bytes()) == before


@pytest.mark.parametrize(
    "field,value",
    [
        ("review_id", "unrelated-review"),
        ("review_verdict", "PASS"),
        ("gate_verdict", "PASS"),
        ("failure_reason", "other-failure"),
        ("worker_receipt_sha256", "b" * 64),
        ("worker_receipt_path", "different-receipt"),
    ],
)
def test_initial_finalization_does_not_overwrite_conflicting_facts(tmp_path, field, value):
    _, queue, ledger, path, auth = _failed(tmp_path)
    snap = queue.load()
    task = snap.tasks[0]
    attempt = task.attempts[-1].model_copy(update={field: value})
    queue._replace_task(snap, task.model_copy(update=dict(attempts=(attempt,))))
    before = queue.path.read_bytes(), ledger._path.read_bytes()
    with pytest.raises(ControllerError):
        queue.finalize_worker_failure(ledger=ledger, receipt_path=path, authority=auth)
    assert (queue.path.read_bytes(), ledger._path.read_bytes()) == before


@pytest.mark.parametrize("field", ["consumed_worker_id", "consumed_provider"])
def test_terminal_replay_rejects_conflicting_ledger_actor(tmp_path, field):
    _, queue, ledger, path, auth = _failed(tmp_path)
    queue.finalize_worker_failure(ledger=ledger, receipt_path=path, authority=auth)
    raw = json.loads(ledger._path.read_bytes())
    reservation = queue.load().tasks[0].attempts[-1].reservation_id
    raw["reservations"][reservation][field] = "other-actor"
    raw["state_digest"] = _compute_ledger_state_digest(raw)
    _write(ledger._path, raw)
    before = queue.path.read_bytes(), ledger._path.read_bytes()
    with pytest.raises(ControllerError):
        queue.finalize_worker_failure(ledger=ledger, receipt_path=path, authority=auth)
    assert (queue.path.read_bytes(), ledger._path.read_bytes()) == before


@pytest.mark.parametrize("target", ["contract_history", "approval"])
def test_admission_replay_rejects_conflicting_queue_history(tmp_path, target):
    root, queue, ledger, path, final_auth = _failed(tmp_path)
    queue.finalize_worker_failure(ledger=ledger, receipt_path=path, authority=final_auth)
    auth, policy = _recovery(root, queue, ledger, path)
    queue.admit_authenticated_recovery(ledger=ledger, authority=auth, policy_trust_context=policy)
    snap = queue.load()
    if target == "contract_history":
        queue._replace_task(snap, snap.tasks[0].model_copy(update=dict(contract_history=())))
    else:
        queue._save(snap.model_copy(update=dict(approval_id="other-approval")))
    before = queue.path.read_bytes(), ledger._path.read_bytes()
    with pytest.raises(ControllerError):
        queue.admit_authenticated_recovery(
            ledger=ledger, authority=auth, policy_trust_context=policy
        )
    assert (queue.path.read_bytes(), ledger._path.read_bytes()) == before


@pytest.mark.parametrize("field", ["approval_id", "policy_sha256", "previous_ledger_sha256"])
def test_admission_replay_rejects_conflicting_authority_history(tmp_path, field):
    from aipc.controller.repair_budget import RepairBudgetError

    root, queue, ledger, path, final_auth = _failed(tmp_path)
    queue.finalize_worker_failure(ledger=ledger, receipt_path=path, authority=final_auth)
    auth, policy = _recovery(root, queue, ledger, path)
    queue.admit_authenticated_recovery(ledger=ledger, authority=auth, policy_trust_context=policy)
    raw = json.loads(ledger._path.read_bytes())
    raw["authority_history"][-1][field] = "b" * 64
    raw["state_digest"] = _compute_ledger_state_digest(raw)
    _write(ledger._path, raw)
    before = queue.path.read_bytes(), ledger._path.read_bytes()
    with pytest.raises(RepairBudgetError):
        queue.admit_authenticated_recovery(
            ledger=ledger, authority=auth, policy_trust_context=policy
        )
    assert (queue.path.read_bytes(), ledger._path.read_bytes()) == before


def test_admission_replay_preserves_complete_histories_and_bytes(tmp_path):
    root, queue, ledger, path, final_auth = _failed(tmp_path)
    queue.finalize_worker_failure(ledger=ledger, receipt_path=path, authority=final_auth)
    auth, policy = _recovery(root, queue, ledger, path)
    first = queue.admit_authenticated_recovery(
        ledger=ledger, authority=auth, policy_trust_context=policy
    )
    before = queue.path.read_bytes(), ledger._path.read_bytes()
    assert (
        queue.admit_authenticated_recovery(
            ledger=ledger, authority=auth, policy_trust_context=policy
        )
        == first
    )
    assert (queue.path.read_bytes(), ledger._path.read_bytes()) == before


@pytest.mark.parametrize("stage", ["finalize", "terminal_replay", "admit", "admission_replay"])
@pytest.mark.parametrize(
    "mutation", ["missing", "substituted", "duplicate", "outer", "extra_outer", "history"]
)
def test_original_charge_graph_is_immutable(tmp_path, stage, mutation):
    root, queue, ledger, path, auth = _failed(tmp_path)
    if stage != "finalize":
        queue.finalize_worker_failure(ledger=ledger, receipt_path=path, authority=auth)
    if stage in ("admit", "admission_replay"):
        auth, trust = _recovery(root, queue, ledger, path)
        if stage == "admission_replay":
            queue.admit_authenticated_recovery(
                ledger=ledger, authority=auth, policy_trust_context=trust
            )
    raw = json.loads(ledger._path.read_bytes())
    key = next(k for k, r in raw["reservations"].items() if r["bucket"] == "INITIAL_INVOCATION")
    if mutation in ("missing", "substituted"):
        row = raw["reservations"].pop(key)
        raw["event_to_reservation"].pop(row["event_id"])
        if mutation == "substituted":
            row["reservation_id"] = "replacement"
            raw["reservations"]["replacement"] = row
            raw["event_to_reservation"][row["event_id"]] = "replacement"
    elif mutation == "duplicate":
        row = dict(raw["reservations"][key], reservation_id="duplicate", event_id="duplicate")
        raw["reservations"]["duplicate"] = row
        raw["event_to_reservation"]["duplicate"] = "duplicate"
    elif mutation == "outer":
        outer = next(r for r in raw["reservations"].values() if r["bucket"] == "INITIAL_DISPATCH")
        outer["operation_id"] = "substituted"
    elif mutation == "extra_outer":
        outer = next(r for r in raw["reservations"].values() if r["bucket"] == "INITIAL_DISPATCH")
        row = dict(
            outer, reservation_id="extra-outer", event_id="extra-outer", operation_id="extra"
        )
        raw["reservations"]["extra-outer"] = row
        raw["event_to_reservation"]["extra-outer"] = "extra-outer"
    else:
        raw["authority_history"] = [dict(approval_id="fabricated-history")]
    raw["state_digest"] = _compute_ledger_state_digest(raw)
    _write(ledger._path, raw)
    before = queue.path.read_bytes(), ledger._path.read_bytes()
    with pytest.raises((ControllerError, RepairBudgetError, ValueError)):
        if stage in ("admit", "admission_replay"):
            queue.admit_authenticated_recovery(
                ledger=ledger, authority=auth, policy_trust_context=trust
            )
        else:
            queue.finalize_worker_failure(ledger=ledger, receipt_path=path, authority=auth)
    assert (queue.path.read_bytes(), ledger._path.read_bytes()) == before


@pytest.mark.parametrize(
    "conflict",
    [
        None,
        "provider",
        "pass",
        "operation",
        "queue_worker",
        "orphan_queue",
        "outer_pass",
        "eligible_running",
        "wrong_active",
        "interrupted_provider",
        "terminal_output",
    ],
)
def test_admission_replay_accepts_later_authorized_consumption_within_original_ceiling(
    tmp_path, conflict
):
    root, queue, ledger, path, auth = _failed(tmp_path)
    queue.finalize_worker_failure(ledger=ledger, receipt_path=path, authority=auth)
    auth, trust = _recovery(root, queue, ledger, path)
    plan = json.loads(auth.approved_plan_path.read_bytes())
    plan["recovery_admission"].update(
        dispatch_operation_id="recovery-operation",
        dispatch_binding=dict(worker_id="worker", provider_id="gemini-antigravity"),
    )
    auth = _authority(
        root,
        "recovery",
        plan,
        source="b" * 40,
        limits=json.loads(auth.record_path.read_bytes())["budget_limits"],
    )
    trust, policy = _policy(root, "recovery", auth, 1)
    queue.admit_authenticated_recovery(ledger=ledger, authority=auth, policy_trust_context=trust)
    queue = PersistentTaskQueue(
        queue.path,
        repair_budget_path=ledger._path,
        policy_trust_context=trust,
        milestone_trust_context=auth,
    )
    eligible_queue_bytes = queue.path.read_bytes()
    queue.reserve_and_begin_dispatch(
        "task",
        ledger=ledger,
        worker_id="worker",
        provider="gemini-antigravity",
        operation_id="recovery-operation",
        candidate_sha="b" * 40,
        route="VERIFICATION_FAILURE",
        target_paths=("src/native.py",),
    )
    for index in (0, 1):
        row = ledger.reserve_worker_invocation(
            loaded_policy=policy,
            trust_context=trust,
            event_id=f"later-{index}",
            task_id="task",
            outer_attempt=2,
            inner_pass_index=index,
            candidate_sha="b" * 40,
            target_paths=("src/native.py",),
        ).reservation
        ledger.consume_worker_invocation(
            reservation_id=row.reservation_id,
            dispatch_claim_id=row.dispatch_claim_id,
            attempt_id=f"att-02-pass-{index:02d}",
            worker_id="worker",
            provider="google",
            loaded_policy=policy,
            trust_context=trust,
        )
    if conflict == "terminal_output":
        attempt = queue.load().tasks[0].attempts[-1]
        ledger.finalize_attempt_budget(
            operation_id=attempt.operation_id,
            reservation_id=attempt.reservation_id,
            attempt_id=attempt.attempt_id,
            worker_id="worker",
            provider="gemini-antigravity",
        )
        queue.record_attempt_outcome(
            "task",
            candidate_sha="c" * 40,
            checkpoint_id="output",
            evidence_root=str(root / "controller-output"),
            review_id="fixture-review",
            review_verdict="PASS",
            gate_verdict="PASS",
        )
    elif conflict is not None:
        if conflict == "orphan_queue":
            queue.path.write_bytes(eligible_queue_bytes)
        elif conflict in ("queue_worker", "eligible_running", "wrong_active"):
            snap = queue.load()
            task = snap.tasks[0]
            changed = (
                task.attempts[-1].model_copy(update=dict(worker_id="wrong-worker"))
                if conflict == "queue_worker"
                else task.attempts[-1]
            )
            queue._replace_task(
                snap,
                task.model_copy(
                    update=dict(
                        attempts=(task.attempts[0], changed),
                        **(
                            dict(status="ELIGIBLE", active_attempt_id=None)
                            if conflict == "eligible_running"
                            else dict(active_attempt_id="wrong-active")
                            if conflict == "wrong_active"
                            else {}
                        ),
                    )
                ),
            )
        else:
            raw = json.loads(ledger._path.read_bytes())
            entry = (
                next(r for r in raw["reservations"].values() if r["bucket"] == "OUTER_REPAIR")
                if conflict == "outer_pass"
                else raw["reservations"][row.reservation_id]
            )
            field = {
                "provider": "consumed_provider",
                "pass": "consumed_attempt_id",
                "operation": "operation_id",
                "outer_pass": "inner_pass_index",
                "interrupted_provider": "consumed_provider",
            }[conflict]
            if conflict == "interrupted_provider":
                entry["status"] = "INTERRUPTED"
            entry[field] = 1 if conflict == "outer_pass" else "wrong-identity"
            raw["state_digest"] = _compute_ledger_state_digest(raw)
            _write(ledger._path, raw)
        before = queue.path.read_bytes(), ledger._path.read_bytes()
        with pytest.raises((ControllerError, RepairBudgetError)):
            queue.admit_authenticated_recovery(
                ledger=ledger, authority=auth, policy_trust_context=trust
            )
        assert (queue.path.read_bytes(), ledger._path.read_bytes()) == before
        return
    before = queue.path.read_bytes(), ledger._path.read_bytes()
    result = queue.admit_authenticated_recovery(
        ledger=ledger, authority=auth, policy_trust_context=trust
    )
    assert (
        result.status == ("COMPLETED" if conflict == "terminal_output" else "RUNNING")
        and result.current_attempt == 2
    )
    assert ledger.load().milestone_worker_invocations_consumed == 3
    assert (queue.path.read_bytes(), ledger._path.read_bytes()) == before


def test_reserve_and_begin_dispatch_uses_verified_plan_bytes_without_toctou_reread(
    tmp_path, monkeypatch
):
    """Regression: reserve_and_begin_dispatch must not re-read approved_plan_path unverified."""
    root, queue, ledger, path, final_auth = _failed(tmp_path)
    queue.finalize_worker_failure(ledger=ledger, receipt_path=path, authority=final_auth)
    auth, policy_trust = _recovery(root, queue, ledger, path)
    queue.admit_authenticated_recovery(
        ledger=ledger, authority=auth, policy_trust_context=policy_trust
    )
    queue = PersistentTaskQueue(
        queue.path,
        repair_budget_path=ledger._path,
        policy_trust_context=policy_trust,
        milestone_trust_context=auth,
    )

    # Swap the plan file on disk *immediately after* _admit_authenticated_recovery_with_plan
    # verifies the authenticated bytes. Before the TOCTOU fix, reserve_and_begin_dispatch
    # re-read approved_plan_path unverified and would either accept forged actor/operation
    # bindings or fail to use the authenticated bytes.
    orig_admit = queue._admit_authenticated_recovery_with_plan
    plan_path = auth.approved_plan_path
    assert plan_path is not None

    def _admit_then_tamper(*, ledger, authority, policy_trust_context):
        task_rec, verified_plan = orig_admit(
            ledger=ledger, authority=authority, policy_trust_context=policy_trust_context
        )
        tampered = json.loads(plan_path.read_bytes())
        tampered["recovery_admission"]["dispatch_operation_id"] = "forged-op"
        tampered["recovery_admission"]["dispatch_binding"] = {
            "worker_id": "forged-worker",
            "provider_id": "forged-provider",
        }
        _write(plan_path, tampered)
        return task_rec, verified_plan

    monkeypatch.setattr(queue, "_admit_authenticated_recovery_with_plan", _admit_then_tamper)

    # A forged actor/operation must be rejected even though disk was tampered to match it.
    with pytest.raises(ControllerError, match="Recovery dispatch differs from signed"):
        queue.reserve_and_begin_dispatch(
            "task",
            ledger=ledger,
            worker_id="forged-worker",
            provider="forged-provider",
            operation_id="forged-op",
            candidate_sha="b" * 40,
            route="VERIFICATION_FAILURE",
            target_paths=("src/native.py",),
        )


def test_reserve_and_begin_dispatch_rejects_tampered_plan_before_admission(tmp_path):
    """Tampering approved_plan_path before reserve_and_begin_dispatch fails closed on digest."""
    root, queue, ledger, path, final_auth = _failed(tmp_path)
    queue.finalize_worker_failure(ledger=ledger, receipt_path=path, authority=final_auth)
    auth, policy_trust = _recovery(root, queue, ledger, path)
    queue.admit_authenticated_recovery(
        ledger=ledger, authority=auth, policy_trust_context=policy_trust
    )
    queue = PersistentTaskQueue(
        queue.path,
        repair_budget_path=ledger._path,
        policy_trust_context=policy_trust,
        milestone_trust_context=auth,
    )
    assert auth.approved_plan_path is not None
    tampered = json.loads(auth.approved_plan_path.read_bytes())
    tampered["recovery_admission"]["dispatch_operation_id"] = "forged-op"
    _write(auth.approved_plan_path, tampered)

    with pytest.raises((ControllerError, MilestoneAuthorizationError)):
        queue.reserve_and_begin_dispatch(
            "task",
            ledger=ledger,
            worker_id="worker",
            provider="gemini-antigravity",
            operation_id="forged-op",
            candidate_sha="b" * 40,
            route="VERIFICATION_FAILURE",
            target_paths=("src/native.py",),
        )


def _rec_cleanup_ctx(tmp_path: Path):
    import aipc.adapters.subscription_worker as worker
    from aipc.domain.models import TaskRequest
    from aipc.review.context import digest

    root, queue, ledger, path, final_auth = _failed(tmp_path)
    queue.finalize_worker_failure(ledger=ledger, receipt_path=path, authority=final_auth)
    auth, _ = _recovery(root, queue, ledger, path)
    plan = json.loads(auth.approved_plan_path.read_bytes())
    plan["recovery_admission"]["dispatch_operation_id"] = "recovery"
    (co := tmp_path / "checkout").mkdir()
    cfg = {"candidate_worktree": str(co), "evidence_output_dir": str(root / "worker")}
    cfg.update(in_scope_paths=["src/native.py"], model_requested="approved-model")
    cfg.update(agent_name="worker", provider_id="gemini-antigravity")
    cfg.update(enable_cisl_inner_loop=True, max_inner_correction_passes=1)
    cfg.update(budget_ledger_path=str(ledger._path), runtime_queue_path=str(queue.path))
    t_req = {"schema_version": "1.0", "task_id": "task", "project_id": "project"}
    t_req.update(phase_id="d03", attempt=2, task_type="implementation", prompt="r")
    t_req.update(workspace=str(co), allowed_tools=["filesystem"], timeout_seconds=60)
    t_req.update(forbidden_actions=["network", "shell", "git"])
    t_req["metadata"] = {"milestone_id": "milestone-d"}
    db = {"worker_id": "worker", "provider_id": "gemini-antigravity"}
    db["task_sha256"] = digest(TaskRequest.model_validate(t_req))
    db["worker_config_sha256"] = digest(worker.SubscriptionWorkerConfig.model_validate(cfg))
    plan["recovery_admission"]["dispatch_binding"] = db
    limits = json.loads(auth.record_path.read_bytes())["budget_limits"]
    auth = _authority(root, "recovery", plan, source="b" * 40, limits=limits)
    pol, _ = _policy(root, "recovery", auth, 1)
    cfg["milestone_trust_context"] = auth.model_dump(mode="json")
    cfg["policy_trust_context"] = pol.model_dump(mode="json")
    qk = {"repair_budget_path": ledger._path, "policy_trust_context": pol}
    queue = PersistentTaskQueue(queue.path, milestone_trust_context=auth, **qk)
    queue.admit_authenticated_recovery(ledger=ledger, authority=auth, policy_trust_context=pol)
    job = {"operation": "dispatch_recovery", "queue_path": str(queue.path)}
    job.update(ledger_path=str(ledger._path), worker_config=cfg, task_request=t_req)
    job["recovery_authority"] = cfg["milestone_trust_context"]
    job["recovery_policy_trust_context"] = cfg["policy_trust_context"]
    ctrl = {**job, "controller_lock_path": str(root.parent / "controller.lock")}
    return worker, queue, ledger, job, ctrl


def _owned_cleanup_marker(worker, queue):
    task = queue.load().tasks[0]
    turn = worker._cleanup_owner_turn(task.recovery_authority_sha256, "task", task.attempts[-1])
    return json.dumps({"status": "unresolved_cleanup", "turn_id": turn})


@pytest.mark.parametrize("raise_exc", [False, True])
def test_dispatch_recovery_settles_unresolved_cleanup_to_blocked(tmp_path, monkeypatch, raise_exc):
    """Recovery dispatch settles RUNNING task to BLOCKED on CONTAINER_CLEANUP_UNRESOLVED."""
    worker, queue, ledger, job, ctrl = _rec_cleanup_ctx(tmp_path)

    def _git_clean(_, a, __):
        return subprocess.CompletedProcess(
            a, 0, stdout="b" * 40 if a[0] == "rev-parse" else "", stderr=""
        )

    monkeypatch.setattr(worker, "_run_git", _git_clean)
    monkeypatch.setattr(worker, "qualify_antigravity_subscription_runtime", lambda: object())
    monkeypatch.setattr(
        worker, "select_preferred_worker_model", lambda _, preferred_model: preferred_model
    )

    def _fail_marker(*_a, **_k):
        from aipc.adapters.gemini import antigravity_transport as transport

        state_root = queue.path.parent
        turn = json.loads(_owned_cleanup_marker(worker, queue))["turn_id"]

        def fake_runtime(argv, **_):
            if argv[1] == "run":
                raise subprocess.TimeoutExpired(argv, 1)
            return subprocess.CompletedProcess(argv, 1, "", "unconfirmed")

        with transport._reserve_cisl_cleanup(state_root) as lease:
            receipt = transport.run_cisl_container_snapshot_verifier(
                Path(job["worker_config"]["candidate_worktree"]),
                ["python3 -m pytest -q"],
                state_root=state_root,
                cleanup_lease=lease,
                turn_id=turn,
                docker_checker=lambda **_: {"qualified": True, "executable": "docker"},
                subprocess_runner=fake_runtime,
            )
        assert receipt.error_code == "CONTAINER_CLEANUP_UNRESOLVED"
        if raise_exc:
            raise RuntimeError("cli aborted")
        return 1

    monkeypatch.setattr(worker, "run_cli_worker_job", _fail_marker)
    before_res = len(ledger.load().reservations)
    if raise_exc:
        with pytest.raises(RuntimeError, match="cli aborted"):
            worker._run_native_recovery_operation(job, controller_context=ctrl)
    else:
        assert worker._run_native_recovery_operation(job, controller_context=ctrl) == 1
    assert len(ledger.load().reservations) == before_res + 1
    settled = queue.load().tasks[0]
    assert settled.status == "BLOCKED" and settled.blocker_reason == "CONTAINER_CLEANUP_UNRESOLVED"
    assert settled.attempts[-1].checkpoint_id == "phase-d03-att-02"
    assert settled.attempts[-1].review_id == "rev-skip-task-att-02"
    with pytest.raises(ControllerError, match="CONTAINER_CLEANUP_UNRESOLVED"):
        worker._run_native_recovery_operation(job, controller_context=ctrl)
    with pytest.raises(ControllerError, match="CONTAINER_CLEANUP_UNRESOLVED"):
        worker._run_native_recovery_operation(
            {**job, "operation": "admit_recovery"}, controller_context=ctrl
        )


@pytest.mark.parametrize("owned", [True, False])
def test_dispatch_recovery_replay_from_running_settles_dirty_checkout(tmp_path, monkeypatch, owned):
    """Hard-crash replay from RUNNING settles cleanup even if attempt matches or checkout dirty."""
    worker, queue, ledger, job, ctrl = _rec_cleanup_ctx(tmp_path)
    dk = {"ledger": ledger, "worker_id": "worker", "provider": "gemini-antigravity"}
    dk.update(operation_id="recovery", candidate_sha="b" * 40)
    dk.update(route="VERIFICATION_FAILURE", target_paths=("src/native.py",))
    queue.reserve_and_begin_dispatch("task", **dk)
    contents = (
        _owned_cleanup_marker(worker, queue) if owned else '{"container_name":"aipc-crashed"}'
    )
    (queue.path.parent / "unresolved_container_cleanup.json").write_text(contents, encoding="utf-8")
    before = queue.path.read_bytes(), ledger.path.read_bytes()
    monkeypatch.setattr(
        worker,
        "_run_git",
        lambda _, a, __: subprocess.CompletedProcess(
            a, 0, stdout="b" * 40 if a[0] == "rev-parse" else " M src/native.py\n", stderr=""
        ),
    )
    dispatches = 0

    def _no_dispatch(*_a, **_k):
        nonlocal dispatches
        dispatches += 1
        return 0

    monkeypatch.setattr(worker, "run_cli_worker_job", _no_dispatch)
    res_before = ledger.load().reservations
    with pytest.raises(ControllerError, match="CONTAINER_CLEANUP_UNRESOLVED"):
        worker._run_native_recovery_operation(job, controller_context=ctrl)
    assert dispatches == 0 and len(ledger.load().reservations) == len(res_before)
    if not owned:
        assert (queue.path.read_bytes(), ledger.path.read_bytes()) == before
        return
    settled = queue.load().tasks[0]
    assert settled.status == "BLOCKED" and settled.blocker_reason == "CONTAINER_CLEANUP_UNRESOLVED"
    assert settled.attempts[-1].checkpoint_id == "phase-d03-att-02"
    assert settled.attempts[-1].review_id == "rev-skip-task-att-02"
