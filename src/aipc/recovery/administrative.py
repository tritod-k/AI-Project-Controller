"""One-attempt administrative disposition through authenticated plan execution."""

from __future__ import annotations

import hmac
import os
import platform
from datetime import UTC, datetime, timedelta
from pathlib import Path

from aipc.controller.milestone_authorization import (
    ExternalProjectPlan,
    compute_approval_hmac_sha256,
    load_and_verify_milestone_authorization,
    load_operator_hmac_key,
    require_external_path,
)
from aipc.evidence.native_verification import git_read, verify_clean_git_checkout
from aipc.project.state_manager import StateManager
from aipc.recovery.external_timeout import (
    _checked_intent,
    _hash_model,
    _mac,
    _partial,
    _require,
    _Settlement,
)
from aipc.recovery.inspection import digest, file_hash, tree_facts
from aipc.recovery.journal import RecoveryJournal
from aipc.storage.json_store import guard_replacement, load_json, write_json_atomic

CLOSE = "administrative-close-interrupted-attempt"
CONTINUE = "continue-after-administrative-closure"
CONTROLS = (
    "exclusive_window",
    "host_boot_identity",
    "legacy_writers_revoked",
    "dispatch_disabled",
    "process_tree",
    "pid_creation_times",
    "services",
    "scheduled_jobs",
    "open_handles",
    "containers",
    "external_writes_revoked",
    "external_effects_contained",
    "immutable_acl",
    "quarantine_readback",
    "independent_inventory",
    "tool_provenance",
    "prior_receipts_absent",
)


def host_identity():
    return digest([platform.node(), platform.system(), platform.machine()])


def engine_identity():
    root = Path(__file__).resolve().parents[3]
    verify_clean_git_checkout(root)
    return {
        "root": str(root),
        "commit": git_read(root, "rev-parse", "HEAD").decode().strip(),
        "tree": git_read(root, "rev-parse", "HEAD^{tree}").decode().strip(),
        "source": digest(
            {
                name: value
                for name, value in tree_facts(root / "src").items()
                if "__pycache__" not in Path(name).parts
            }
        ),
    }


def _files(root, *, sealed=False):
    require_external_path(root, label="inventory")
    _require(root.is_dir(), "absent inventory")
    result = {}

    def failed(exc):
        raise exc

    for path, dirs, files in os.walk(root, onerror=failed):
        for entry in dirs + files:
            item = Path(path) / entry
            require_external_path(item, label="inventory member")
            rel = item.relative_to(root).as_posix()
            if entry in dirs:
                result[rel + "/"] = "directory"
                continue
            stat = item.stat()
            _require(item.is_file() and stat.st_nlink == 1, "unsafe inventory member")
            _require(not sealed or not stat.st_mode & 0o222, "writable quarantine")
            result[rel] = file_hash(item)
    return result


def inventory(root):
    return digest(_files(root))


def _separate(*roots):
    for root in roots:
        require_external_path(root, label="administrative root")
        _require(sum(root.is_relative_to(p) for p in roots) == 1, "overlapping roots")


def _read(path, expected):
    require_external_path(path, label="administrative evidence")
    _require(path.stat().st_nlink == 1 and file_hash(path) == expected, "evidence changed")
    result = load_json(path)
    _require(file_hash(path) == expected, "evidence read conflict")
    return result


def _original(plan, auth):
    """Verify historical bytes only. The expired record is never execution authority."""
    d = plan.administrative
    spec = _read(d.original_spec, d.original_spec_sha256)
    ctx = spec["milestone_trust_context"]
    record_path = Path(ctx["record_path"])
    raw = _read(record_path, d.original_grant_sha256)
    sidecar = Path(f"{record_path}.sha256")
    require_external_path(sidecar, label="original grant sidecar")
    _require(sidecar.stat().st_nlink == 1 and sidecar.stat().st_size < 1024, "unsafe sidecar")
    key = load_operator_hmac_key(auth.hmac_key_path, forbidden_roots=auth.excluded_roots)
    plan_path = Path(ctx["approved_plan_path"])
    approved = raw["approved_scope"]["plan_sha256"]
    original = ExternalProjectPlan.model_validate(_read(plan_path, approved))
    runtime = plan.project_root / "runtime"
    binding = plan.external_project
    _require(
        hmac.compare_digest(compute_approval_hmac_sha256(raw, key), raw["hmac_sha256"])
        and raw["approval_digest"] == ctx["expected_approval_digest"]
        and raw["approved_scope"]["baseline_commit_sha"] == original.base_commit_sha
        and raw["approved_scope"]["workstreams"] == [original.phase_id]
        and raw["approved_scope"]["task_ids"] == [original.task_id]
        and tuple(raw["approved_scope"]["allowed_path_prefixes"]) == original.in_scope
        and sidecar.read_bytes().split()
        == [d.original_grant_sha256.encode(), record_path.name.encode()]
        and ctx["expected_record_sha256"] == d.original_grant_sha256
        and raw["approval_id"] == ctx["expected_approval_id"] != auth.expected_approval_id
        and raw["commander_id"] == auth.expected_commander_id
        and raw["decision"] == "APPROVED"
        and raw["revision"] == 1
        and original.recovery_authority is None
        and original.identity_policy is None
        and (d.action == "recover" or plan.identity_policy is None)
        and record_path.parent == runtime / "audit/approvals"
        and plan_path.is_relative_to(runtime / "plans/approved")
        and Path(spec["candidate_repo"])
        == d.original_root
        == original.external_project.candidate_root
        and Path(spec["projects_root"]) == binding.projects_root
        and Path(spec["stable_root"]) == binding.stable_root
        and Path(ctx["hmac_key_path"]) == auth.hmac_key_path,
        "historical authority mismatch",
    )
    original_binding = original.external_project
    if d.action == "recover":
        _require(binding.source_branch != original_binding.source_branch, "branch not isolated")
        binding = binding.model_copy(
            update={
                "source_branch": original_binding.source_branch,
                "candidate_root": d.original_root,
            }
        )
    expected = plan.model_copy(
        update={
            "administrative": None,
            "identity_policy": original.identity_policy,
            "external_project": binding,
        }
    )
    _require(expected == original, "changed project, scope or baseline")
    return original, spec, raw, record_path


def check_window(plan):
    d = plan.administrative
    current = _read(d.evidence, d.incident_sha256)
    start = datetime.fromisoformat(current["observed"])
    end = datetime.fromisoformat(current["valid_until"])
    # The operator must explicitly cover the run. Never extend a signed expiry.
    allowance = timedelta(minutes=15)
    if d.action == "recover":
        roles = plan.identity_policy
        allowance += timedelta(seconds=3 * roles.worker.deadline + roles.reviewer.deadline)
    _require(
        start <= datetime.now(UTC) < end <= start + allowance
        and current["purpose"] == d.purpose
        and current["nonce"] == d.nonce
        and current["host"] == host_identity()
        and current["original_root"] == str(d.original_root)
        and current["projects_root"] == str(plan.external_project.projects_root)
        and current["controls"] == dict.fromkeys(CONTROLS, "VERIFIED")
        and current["observer"].strip()
        and current["source"] == engine_identity()
        and current["inventory"] == inventory(d.original_root)
        and current["partial"] == d.partial,
        "unverified or stale containment",
    )
    report = d.evidence.with_suffix(".report")
    require_external_path(report, label="independent report")
    facts = _read(report, current["report_sha256"])
    measurements = facts["measurements"]
    _require(
        facts["observer"] == current["observer"]
        and facts["observer"].strip() != "K.TRITOD"
        and facts["nonce"] == d.nonce
        and facts["observed"] == current["observed"]
        and facts["host"] == current["host"]
        and facts["quarantine"] == str(d.quarantine)
        and facts["first_inventory"] == facts["second_inventory"] == current["inventory"]
        and facts["partial"]
        == {
            name: [value, (d.original_root / name).stat().st_size]
            for name, value in d.partial.items()
        }
        and measurements == dict.fromkeys(CONTROLS, "VERIFIED"),
        "independent measurements incomplete",
    )
    sealed = _files(d.quarantine, sealed=True)
    _require({p: v for p, v in sealed.items() if not p.endswith("/")} == d.partial, "vault drift")
    directories = {
        parent.as_posix() + "/"
        for name in d.partial
        for parent in Path(name).parents
        if parent != Path(".")
    }
    _require(set(sealed) == set(d.partial) | directories, "unexpected quarantine entry")
    for name, expected in d.partial.items():
        _require(name in plan.in_scope, "partial outside approved scope")
        item = d.original_root / name
        _require(not item.stat().st_mode & 0o222 and file_hash(item) == expected, "partial drift")
    outputs = plan.project_root / "runtime/audit/receipts" / f"{plan.task_id}-worker-att-01"
    settings = f"{plan.task_id}/agy_worker_settings.json"
    expected = current["prior_outputs"]
    _require(
        set(expected) == {settings}
        and _files(outputs) == {f"{plan.task_id}/": "directory", **expected}
        and (outputs / settings).stat().st_size > 0,
        "legacy output drift",
    )
    _require(start <= datetime.now(UTC) < end, "stale containment")
    return current


def _conditions(grant, auth, spec, layout, timeouts):
    plan = grant.external_plan
    d = plan.administrative
    binding = plan.external_project
    resume = d.action == "recover"
    _separate(
        d.original_root,
        d.quarantine,
        binding.projects_root.parent,
        binding.stable_root,
        *((binding.candidate_root,) if resume else ()),
    )
    for evidence in (d.evidence, d.evidence.with_suffix(".report")):
        _require(
            not any(
                evidence.is_relative_to(p)
                for p in (
                    d.original_root,
                    d.quarantine,
                    binding.stable_root,
                    binding.candidate_root,
                )
            ),
            "controllable evidence location",
        )
    original, old_spec, raw, record = _original(plan, auth)
    data = check_window(plan)
    if not os.path.lexists(_journal(plan).path("continue" if resume else "close")):
        _require(
            datetime.now(UTC) - datetime.fromisoformat(data["observed"]) < timedelta(minutes=15),
            "stale initial observation",
        )
    limits = dict(raw["budget_limits"])
    _require(limits["outer_recovery_worker_invocations"] == 0, "original recovery already used")
    limits["outer_recovery_worker_invocations"] = int(resume)
    outputs = layout.receipt_dir / f"{plan.task_id}-worker-att-01"
    _require(
        limits == grant.external_limits.model_dump()
        and grant.commander_id == "K.TRITOD"
        and grant.record.issued_at >= datetime.fromisoformat(data["observed"])
        and spec["policy_trust_context"]["expected_sha256"] == binding.policy_sha256
        and data["observer"] != grant.commander_id
        and data["prior_outputs"] == tree_facts(outputs)
        and outputs == plan.project_root / "runtime/audit/receipts" / outputs.name
        and not os.path.lexists(plan.state_dir / "interruption-02.json")
        and not os.path.lexists(plan.state_dir / "interruption-01.json")
        and not os.path.lexists(plan.state_dir / "timeout-recovery")
        and _partial(original) == d.partial,
        "retained evidence or cumulative limits conflict",
    )
    if resume:
        policy = plan.identity_policy
        _require(
            spec.get("timeout_policy") == "v1.4.2"
            and timeouts == (policy.worker.deadline, policy.reviewer.deadline)
            and spec.get("enable_cisl", True) is True
            and limits["cisl_corrections"] == 2
            and limits["automatic_outer_repairs"] >= 1
            and limits["independent_task_reviews"] >= 2
            and all(
                criterion.image == spec.get("cisl_container_image", "aipc-cisl-verify:py313-v1")
                for criterion in plan.docker_criteria
            )
            and type(spec.get("max_inner_correction_passes", limits["cisl_corrections"])) is int
            and spec.get("max_inner_correction_passes", limits["cisl_corrections"])
            == limits["cisl_corrections"]
            and spec.get("reviewer_independence_policy", "prefer_cross_provider")
            == "prefer_cross_provider"
            and spec.get("worker_agent_name", "aipc-implementation-worker")
            == old_spec.get("worker_agent_name", "aipc-implementation-worker")
            and all(
                spec.get(f"{role}_{field}") == getattr(getattr(policy, role), field)
                for role in ("worker", "reviewer")
                for field in ("provider", "model")
            ),
            "unbound continuation",
        )
        verify_successor(plan)
    return data, old_spec, raw, record


def verify_successor(plan):
    d = plan.administrative
    _require(d.action == "recover", "closure cannot authorize execution")
    data = check_window(plan)
    binding = plan.external_project
    _require(
        (binding.candidate_root / ".git").is_dir()
        and ".aipc_cisl_test.log"
        in (binding.candidate_root / ".git/info/exclude").read_text(encoding="utf-8").splitlines()
        and data["successor"] == inventory(binding.candidate_root),
        "changed successor inventory",
    )
    verify_clean_git_checkout(
        binding.candidate_root,
        expected_sha=plan.base_commit_sha,
        expected_branch=binding.source_branch,
    )
    _require(not _partial(plan), "successor includes unapproved files")


def _journal(plan):
    return RecoveryJournal(plan.state_dir / "administrative-01")


def _states(plan):
    return (
        plan.project_root / "runtime/state/project_state.json",
        plan.state_dir / "canonical_queue.json",
        plan.state_dir / "repair_budget_ledger.json",
    )


def _observed(paths):
    for path in paths:
        require_external_path(path, label="administrative canonical store")
        _require(path.stat().st_nlink == 1, "linked store")
    return tuple(map(file_hash, paths))


class _AdministrativeIntent(_Settlement):
    nonce: str
    approval: str
    record_path: str
    plan_path: str
    witness: str
    pending: str
    binding: str
    pin: str
    issued: str


def _binding(plan):
    decision = plan.administrative.model_dump(mode="json")
    for key in (
        "purpose",
        "evidence",
        "nonce",
        "incident_sha256",
        "before",
        "previous_closure_sha256",
    ):
        decision.pop(key)
    return digest([decision, plan.external_project.policy_sha256, plan.base_commit_sha])


def _intent(journal, auth, name):
    intent = _checked_intent(journal, auth, name, _AdministrativeIntent)
    raw = _read(Path(intent.record_path), intent.grant)
    _read(Path(intent.plan_path), raw["approved_scope"]["plan_sha256"])
    evidence = Path(intent.witness)
    window = _read(evidence, intent.incident)
    _require(
        file_hash(evidence.with_suffix(".report")) == window["report_sha256"],
        "retained containment report changed",
    )
    if name == "continue" or auth.expected_revision == 2:
        _require(
            intent.pin == os.environ["AIPC_APPROVED_PLAN_TRUST_SHA256"]
            and intent.approval == auth.expected_approval_id
            and intent.grant == auth.expected_record_sha256,
            "changed administrative authority",
        )
    return intent


def require_current(plan, auth, *, before_dispatch=False, before_review=False):
    """Check the pinned decision and both clocks after potentially slow verification."""
    grant = load_and_verify_milestone_authorization(auth)
    d = plan.administrative
    window = _read(d.evidence, d.incident_sha256)
    root = plan.project_root / "runtime/audit/receipts"
    original = _files(root / f"{plan.task_id}-worker-att-01")
    _require(
        original == {f"{plan.task_id}/": "directory", **window["prior_outputs"]},
        "legacy evidence changed",
    )
    forbidden = ["review-att-01"]
    if before_dispatch:
        forbidden.append("worker-att-02")
    if before_review:
        task_dir = root / f"{plan.task_id}-worker-att-02" / plan.task_id
        require_external_path(task_dir, label="active Worker evidence")
    if before_dispatch or before_review:
        forbidden.append("review-att-02")
    for suffix in forbidden:
        path = root / f"{plan.task_id}-{suffix}"
        require_external_path(path, label="attempt evidence")
        _require(not os.path.lexists(path), "conflicting attempt evidence")
    end = grant.record.expires_at
    now = datetime.now(UTC)
    _require(
        grant.external_plan == plan
        and grant.record_sha256 == auth.expected_record_sha256
        and grant.record.issued_at <= now < end
        and datetime.fromisoformat(window["observed"])
        <= now
        < datetime.fromisoformat(window["valid_until"]),
        "grant or containment expired",
    )


def retain_verification(plan, auth, reservation, folder, index, receipt):
    """Evidence of work already done carries no permission to execute more work."""
    from aipc.review.subscription_reviewer_gate import _write_json_exclusive_immutable

    prefix = f"cisl_pass_{index:02d}"
    data = dict(
        grant=auth.expected_record_sha256,
        task=plan.task_id,
        attempt=2,
        inner=index,
        reservation=reservation.reservation_id,
        claim=reservation.dispatch_claim_id,
        checkpoint=file_hash(folder / f"{prefix}_checkpoint.json"),
        receipt=receipt,
    )
    data["authentication"] = _mac(auth, data)
    path = folder / f"{prefix}_verification.json"
    require_external_path(path, label="CISL verification")
    _write_json_exclusive_immutable(path, data)
    _require(load_json(path) == data, "CISL verification readback failed")


def verify_continuation(plan, auth):
    journal = _journal(plan)
    _predecessor(plan, auth, journal)
    intent = _intent(journal, auth, "continue")
    _require(intent.action == CONTINUE and intent.binding == _binding(plan), "invalid continuation")
    check_window(plan)
    require_current(plan, auth)
    return intent


def _prefix(intent, order, count):
    values = list(intent.before)
    for index in order[:count]:
        if index == 3:
            values[1] = intent.pending
        else:
            values[index] = intent.after[index]
    return tuple(values)


def dispatch_guard(plan, auth, grant):
    intent = verify_continuation(plan, auth)
    _require(
        intent.grant == grant.record_sha256
        and intent.action == CONTINUE
        and intent.after == _observed(_states(plan)),
        "administrative continuation not committed",
    )
    verify_successor(plan)
    require_current(plan, auth, before_dispatch=True)


def _predecessor(plan, auth, journal):
    d = plan.administrative
    path = journal.path("close")
    _require(file_hash(path) == d.previous_closure_sha256, "changed closure")
    prior = _intent(journal, auth, "close")
    retained = _read(Path(prior.witness), prior.incident)
    current = _read(d.evidence, d.incident_sha256)
    _require(
        retained["inventory"] == current["inventory"]
        and retained["prior_outputs"] == current["prior_outputs"]
        and prior.action == CLOSE
        and prior.after == d.before
        and prior.revision == 2
        and prior.incident != d.incident_sha256
        and prior.nonce != d.nonce
        and prior.approval != auth.expected_approval_id
        and prior.binding == _binding(plan),
        "uncommitted closure",
    )
    return prior


def reconcile_administrative(grant, auth, spec, layout, project, queue, ledger, policy, timeouts):
    """Caller holds controller.lock. Reconcile authenticated prefixes only."""
    from aipc.adapters.subscription_worker import worker_consumption_provider
    from aipc.controller.repair_budget import _acquire_ledger_lock
    from aipc.controller.task_queue import TaskQueueSnapshot, _acquire_queue_ledger_lock

    plan = grant.external_plan
    d = plan.administrative
    journal = _journal(plan)
    resume = d.action == "recover"
    if resume:
        _require(
            policy.policy.repair_budget.default_auto_code_repairs_per_task >= 1,
            "insufficient phase retry allowance",
        )
    name = "continue" if resume else "close"
    # ELIGIBLE alone is quiescent. Keep the native reconciliation barrier until commit.
    order = (3, 0, 2, 1) if resume else (0, 1, 2)
    with _acquire_queue_ledger_lock(queue, ledger), _acquire_ledger_lock(ledger.path):
        window, original, raw, record = _conditions(grant, auth, spec, layout, timeouts)
        previous = _predecessor(plan, auth, journal) if resume else None
        if not resume:
            _require(not os.path.lexists(journal.path("continue")), "continuation exists")
        paths = _states(plan)
        _require(paths == (layout.project_state_path, queue.path, ledger.path), "wrong state paths")
        seen = _observed(paths)
        before = d.before
        path = journal.path(name)
        intent = None
        if os.path.lexists(path):
            intent = _intent(journal, auth, name)
            _require(
                intent.before == before
                and intent.grant == grant.record_sha256
                and intent.revision == auth.expected_revision
                and intent.action == d.purpose
                and intent.incident == d.incident_sha256
                and any(seen == _prefix(intent, order, i) for i in range(len(order) + 1)),
                "invalid administrative prefix or replay",
            )
        else:
            _require(before == seen, "stores changed before intent")

        budget = ledger.load()
        snap = TaskQueueSnapshot.model_validate(load_json(queue.path))
        if resume and intent and seen[1] == intent.pending:
            snap = snap.model_copy(update={"reconciliation_required": False})
        (task,) = snap.tasks
        (attempt,) = task.attempts

        def authorize_write():
            require_current(plan, auth, before_dispatch=True)

        manager = StateManager(paths[0])
        state = manager.load(project)
        (call,) = (r for r in budget.reservations.values() if r.bucket == "INITIAL_INVOCATION")
        actor = original.get("worker_agent_name", "aipc-implementation-worker")
        provider = original.get("worker_provider", "gemini-antigravity")
        _require(
            call.status == "INTERRUPTED"
            and call.interruption_kind is None
            and call.dispatch_claim_id == d.claim
            and call.consumed_attempt_id == "att-01-pass-00"
            and call.consumed_worker_id == attempt.worker_id == actor
            and call.consumed_provider == worker_consumption_provider(provider)
            and attempt.provider == provider
            and attempt.operation_id == d.operation == f"{plan.task_id}-initial"
            and attempt.reservation_id == d.reservation
            and attempt.attempt_id == d.attempt_id
            and attempt.attempt == 1
            and not any(
                (
                    attempt.completed_at,
                    attempt.worker_receipt_sha256,
                    attempt.worker_receipt_path,
                    attempt.review_id,
                    attempt.review_verdict,
                    attempt.gate_verdict,
                    attempt.candidate_sha,
                    attempt.evidence_root,
                )
            )
            and task.contract.max_attempts == 2
            and task.last_candidate_sha is None
            and state.run_id == window["run_id"] == f"run-{plan.project_id}-{plan.task_id}"
            and state.current_phase == plan.phase_id
            and state.active_task_id is None
            and not state.completed_phases
            and budget.milestone_worker_invocations_limit == 4
            and budget.policy_sha256 == plan.external_project.policy_sha256,
            "legacy attempt, scope or accounting drift",
        )
        info = dict(
            reservation_id=d.reservation,
            operation_id=d.operation,
            provider=provider,
            approval=raw["approval_id"],
        )
        if seen[0] == before[0]:
            _require(
                state.current_attempt == 1
                and state.retries.phase_revision == 0
                and state.status == ("WAITING_HUMAN" if resume else "RUNNING"),
                "ProjectState not eligible",
            )
            changes = dict(
                status="RUNNING" if resume else "WAITING_HUMAN", updated_at=grant.record.issued_at
            )
            if resume:
                changes.update(
                    current_attempt=2,
                    retries=state.retries.model_copy(update={"phase_revision": 1}),
                )
            state = manager._checked(project, state.model_dump() | changes)
        if seen[1] == before[1]:
            _require(
                task.recovery_cleared_for_attempt is None
                and task.contract.approval_id == snap.approval_id != grant.approval_id
                and attempt.failure_reason == ("ADMINISTRATIVE_CLOSURE_UNKNOWN" if resume else None)
                and (
                    previous
                    or (
                        snap.approval_id == raw["approval_id"]
                        and Path(snap.approval_evidence_path) == record
                    )
                ),
                "invalid predecessor Queue",
            )
            if previous:
                _require(
                    file_hash(Path(snap.approval_evidence_path)) == previous.grant,
                    "closure grant changed",
                )
            snap = queue._timeout_postimage(snap, grant, info, settled=resume)
        if seen[2] == before[2]:
            _require(
                budget.approval_id != grant.approval_id
                and len(budget.authority_history) == int(resume)
                and (
                    budget.authority_history[-1]["recovery_authority_sha256"] == previous.grant
                    if previous
                    else budget.approval_id == raw["approval_id"]
                ),
                "invalid predecessor Ledger",
            )
            budget = ledger._timeout_postimage(budget, grant, info, policy, settled=resume)
        pending = snap.model_copy(update={"reconciliation_required": True})
        marker = _hash_model(pending) if resume else ""
        after = tuple(map(_hash_model, (state, snap, budget)))
        _require(all(a != b for a, b in zip(after, before, strict=True)), "empty transition")
        if intent:
            _require(
                after == intent.after and intent.pending == marker,
                "administrative postimage mismatch",
            )
        else:
            details = dict(
                before=before,
                after=after,
                grant=grant.record_sha256,
                incident=d.incident_sha256,
                revision=auth.expected_revision,
                action=d.purpose,
                nonce=d.nonce,
                approval=grant.approval_id,
                record_path=str(auth.record_path),
                pending=marker,
                plan_path=str(auth.approved_plan_path),
                witness=str(d.evidence),
                binding=_binding(plan),
                pin=os.environ["AIPC_APPROVED_PLAN_TRUST_SHA256"],
                issued=grant.record.issued_at.isoformat(),
            )
            prepared = _AdministrativeIntent(**details, authentication=_mac(auth, details))
            _require(_observed(paths) == before and not os.path.lexists(path), "intent race")
            require_current(plan, auth, before_dispatch=True)
            journal.write(path, prepared, before_replace=authorize_write)
            intent = _intent(journal, auth, name)

        def save_project():
            with guard_replacement(paths[0], authorize_write):
                manager.save(project, state)

        writes = (
            save_project,
            lambda: queue._save(snap, before_replace=authorize_write),
            lambda: write_json_atomic(
                ledger.path, budget.model_dump(mode="json"), before_replace=authorize_write
            ),
            lambda: queue._save(pending, before_replace=authorize_write),
        )
        start = next(j for j in range(len(order) + 1) if seen == _prefix(intent, order, j))
        for index, i in enumerate(order):
            if index < start:
                continue
            _require(
                load_and_verify_milestone_authorization(auth).record_sha256 == grant.record_sha256
                and _intent(journal, auth, name) == intent
                and (not resume or previous == _predecessor(plan, auth, journal))
                and _observed(paths) == _prefix(intent, order, index),
                "authority or prefix changed",
            )
            _conditions(grant, auth, spec, layout, timeouts)
            _require(_observed(paths) == _prefix(intent, order, index), "prefix race")
            require_current(plan, auth, before_dispatch=True)
            writes[i]()
        _require(_observed(paths) == after, "administrative commit incomplete")
        _require(_intent(journal, auth, name) == intent, "intent readback conflict")
        check_window(plan)
        require_current(plan, auth, before_dispatch=True)
        return d.action


def continued_claim(state, grant, auth, event_id):
    """Only the explicitly closed legacy call may remain UNKNOWN during Attempt 02."""
    plan = grant.external_plan
    d = plan.administrative
    journal = _journal(plan)
    prior = _predecessor(plan, auth, journal)
    dispatch = f"op-{plan.task_id}-recovery-02"
    _require(
        d.action == "recover"
        and state.approval_id == grant.approval_id
        and len(state.authority_history) == 2
        and state.authority_history[0]["recovery_authority_sha256"] == prior.grant
        and state.authority_history[1]["recovery_authority_sha256"] == grant.record_sha256
        and _intent(journal, auth, "continue").grant == grant.record_sha256,
        "missing authenticated continuation",
    )
    if event_id == dispatch:
        dispatch_guard(plan, auth, grant)
    else:
        _require(
            event_id.startswith(f"cisl-inv-{plan.task_id}-att-02-pass-"),
            "unrelated administration event",
        )
        check_window(plan)
        require_current(plan, auth, before_review=True)
    return d.claim
