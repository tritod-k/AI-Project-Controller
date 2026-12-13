"""External interruption evidence and settlement within the approved-plan lifecycle."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
from pathlib import Path

from aipc.controller.errors import ControllerError
from aipc.controller.milestone_authorization import load_operator_hmac_key, require_external_path
from aipc.domain.models import CanonicalRecord
from aipc.evidence.native_verification import git_blob_inventory, git_read
from aipc.recovery.inspection import digest, file_hash, tree_facts
from aipc.recovery.journal import RecoveryJournal
from aipc.storage.json_store import load_json, write_json_atomic


def _require(ok, reason):
    if not ok:
        raise ControllerError(f"WAITING_HUMAN: {reason}")


def _mac(auth, data):
    key = load_operator_hmac_key(auth.hmac_key_path, forbidden_roots=auth.excluded_roots)
    return hmac.digest(key, b"AIPC_TIMEOUT_V1:" + digest(data).encode(), "sha256").hex()


def _plan_digest(plan):
    data = plan.model_dump(mode="json")
    data.pop("timeout_recovery", None)
    return digest(data)


def _partial(plan):
    repo = plan.external_project.candidate_root
    head = git_read(repo, "rev-parse", "HEAD").decode().strip()
    branch = git_read(repo, "symbolic-ref", "--short", "HEAD").decode().strip()
    flags = git_read(repo, "ls-files", "-v", "-z").split(b"\0")
    _require(
        head == plan.base_commit_sha
        and branch == plan.external_project.source_branch
        and Path(git_read(repo, "rev-parse", "--show-toplevel").decode().strip()).resolve()
        == repo.resolve()
        and not git_read(repo, "diff", "--cached", "--raw", "HEAD")
        and all(f.startswith(b"H ") for f in flags if f),
        "baseline, branch or index conflict",
    )
    original = git_blob_inventory(repo, head)
    for directory, folders, names in os.walk(repo, onerror=_walk_error):
        if Path(directory) == repo:
            if ".git" in folders:
                folders.remove(".git")
        else:
            _require(".git" not in folders + names, "nested checkout")
    current = tree_facts(repo, exclude_git=True)
    _require(original.keys() <= current.keys(), "missing tracked blob")
    changed = {p: v for p, v in current.items() if original.get(p) != v}
    for name in changed:
        path = repo / name
        _require(
            name in plan.in_scope
            and path.is_file()
            and path.stat().st_nlink == 1
            and not any(name == p or name.startswith(p + "/") for p in plan.out_of_scope),
            "unknown or conflicting partial output",
        )
    return changed


def _walk_error(error):
    raise ControllerError("Unverified Candidate contents") from error


def verify_partial(plan):
    recovery = plan.timeout_recovery
    _require(recovery is not None and _partial(plan) == recovery.partial, "partial drift")
    for name, expected in recovery.partial.items():
        copy = plan.state_dir / "rollback-01" / name
        _require(file_hash(copy) == expected, "rollback mismatch")


def _paths(layout):
    return (layout.budget_ledger_path, layout.queue_path, layout.project_state_path)


def retain_interruption(grant, auth, spec, layout, task, error, evidence_dir):
    """A missing receipt stays missing. Only owned, reaped trees can be reconciled."""
    plan = grant.external_plan
    attempt = task.attempts[-1]
    number = attempt.attempt
    folder = plan.state_dir
    record = folder / f"interruption-{number:02d}.json"
    require_external_path(record, label="interruption")
    _require(not record.exists(), "interruption already recorded")
    pid = getattr(error, "reaped_pid", None)
    partial = {}
    scope = "UNVERIFIED"
    try:
        partial = _partial(plan)
        for name, expected in partial.items():
            copy = folder / f"rollback-{number:02d}" / name
            require_external_path(copy, label="rollback")
            copy.parent.mkdir(parents=True, exist_ok=True)
            with copy.open("xb") as stream:
                stream.write((plan.external_project.candidate_root / name).read_bytes())
                stream.flush()
                os.fsync(stream.fileno())
            _require(file_hash(copy) == expected, "rollback mismatch")
        scope = "VERIFIED"
    except (OSError, ValueError, ControllerError):
        scope = "UNVERIFIED"
    data = {
        "attempt_id": attempt.attempt_id,
        "operation_id": attempt.operation_id,
        "reservation_id": attempt.reservation_id,
        "cause": "TIMEOUT",
        "termination": "REAPED" if pid else "UNKNOWN",
        "pid": pid,
        "provider": attempt.provider,
        "scope": scope,
        "partial": partial,
        "output": tree_facts(evidence_dir),
        "source": plan.base_commit_sha,
        "state": [file_hash(p) for p in _paths(layout)],
        "limits": grant.external_limits.model_dump(),
        "plan": _plan_digest(plan),
        "grant": grant.record_sha256,
        "approval": grant.approval_id,
        "revision": auth.expected_revision,
        "spec": os.environ["AIPC_APPROVED_PLAN_TRUST_SHA256"],
        "max_inner": spec.get(
            "max_inner_correction_passes", grant.external_limits.cisl_corrections
        ),
    }
    write_json_atomic(record, dict(data, authentication=_mac(auth, data)))


class _Settlement(CanonicalRecord):
    before: tuple[str, ...]
    after: tuple[str, ...]
    grant: str
    incident: str
    revision: int
    action: str
    authentication: str


def _hash_model(model):
    raw = json.dumps(model.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n"
    return hashlib.sha256(raw.encode()).hexdigest()


def _checked_intent(journal, auth, name, record_type=_Settlement):
    entry = journal.read(journal.path(name), record_type)
    _require(
        hmac.compare_digest(
            _mac(auth, entry.model_dump(exclude={"authentication"})), entry.authentication
        ),
        "untrusted recovery intent",
    )
    return entry


def recovery_route(plan, task, route, operation):
    recovery = plan.recovery_authority
    if recovery is None:
        _require(route != "RECOVERY_WORKER_DISPATCH", "missing recovery grant")
        return False
    _require(
        recovery.action == "recover"
        and task.recovery_cleared_for_attempt == 2
        and task.current_attempt == 1
        and task.status == "ELIGIBLE"
        and task.attempts[0].attempt_id == recovery.attempt_id
        and task.attempts[0].dispatch_stage == "INTERRUPTED"
        and task.attempts[0].failure_reason
        == ("ADMINISTRATIVE_CLOSURE_UNKNOWN" if plan.administrative else "TIMEOUT")
        and route == "RECOVERY_WORKER_DISPATCH"
        and operation == f"{plan.task_id}-recovery-02",
        "recovery operation does not match the interrupted attempt",
    )
    return True


def _check_revision(grant, auth, spec, layout, timeouts):
    plan = grant.external_plan
    recovery = plan.timeout_recovery
    path = plan.state_dir / "interruption-01.json"
    require_external_path(path, label="native timeout observation")
    _require(path.is_file(), "no native process and side effect evidence")
    raw = path.read_bytes()
    _require(hashlib.sha256(raw).hexdigest() == recovery.incident_sha256, "incident drift")
    data = json.loads(raw)
    proof = data.pop("authentication")
    _require(hmac.compare_digest(proof, _mac(auth, data)), "interruption authentication")
    limits = dict(data["limits"])
    _require(limits["outer_recovery_worker_invocations"] == 0, "recursive recovery")
    limits["outer_recovery_worker_invocations"] = int(recovery.action == "recover")
    outputs = layout.receipt_dir / f"{plan.task_id}-worker-att-01"
    _require(
        data["cause"] == "TIMEOUT"
        and data["termination"] == "REAPED"
        and data["pid"]
        and data["scope"] == "VERIFIED"
        and data["partial"] == recovery.partial
        and data["output"] == tree_facts(outputs)
        and data["grant"] == recovery.original_grant_sha256
        and data["attempt_id"] == recovery.attempt_id == f"att-01-{plan.task_id}"
        and data["plan"] == _plan_digest(plan)
        and data["approval"] != grant.approval_id
        and limits == grant.external_limits.model_dump(),
        "unverified process, scope, changed authority or charge",
    )
    _require(
        spec.get("timeout_policy") == "v1.4.2"
        and timeouts == (recovery.worker_timeout_seconds, recovery.reviewer_timeout_seconds)
        and all(
            spec.get(k) == getattr(recovery, k)
            for k in ("worker_model", "worker_provider", "reviewer_model", "reviewer_provider")
        )
        and spec.get("enable_cisl", True) is True
        and spec.get("max_inner_correction_passes", limits["cisl_corrections"]) == data["max_inner"]
        and spec.get("reviewer_independence_policy", "prefer_cross_provider")
        == "prefer_cross_provider",
        "unapproved recovery settings",
    )
    verify_partial(plan)
    return data


def reconcile_timeout(grant, auth, spec, layout, project, queue, ledger, policy, timeouts):
    """Under controller.lock, precommit exact before/after hashes and resume only valid prefixes."""
    from aipc.controller.repair_budget import _acquire_ledger_lock
    from aipc.controller.task_queue import TaskQueueSnapshot, _acquire_queue_ledger_lock
    from aipc.project.state_manager import StateManager

    plan = grant.external_plan
    recovery = plan.timeout_recovery
    _require(
        not os.path.lexists(plan.state_dir / "administrative-01"),
        "administrative disposition excludes timeout settlement",
    )
    journal = RecoveryJournal(plan.state_dir / "timeout-recovery")
    with _acquire_queue_ledger_lock(queue, ledger), _acquire_ledger_lock(ledger.path):
        data = _check_revision(grant, auth, spec, layout, timeouts)
        prior = recovery.previous_settlement_sha256
        before = tuple(data["state"])
        revision = data["revision"]
        if prior:
            _require(recovery.action == "recover", "duplicate settlement")
            path = journal.path("settle-01")
            _require(file_hash(path) == prior, "previous settlement drift")
            previous = _checked_intent(journal, auth, "settle-01")
            _require(
                previous.action == "settle"
                and previous.incident == recovery.incident_sha256
                and previous.before == before
                and previous.revision == revision + 1,
                "inconsistent settlement lineage",
            )
            before = previous.after
            revision = previous.revision
        _require(auth.expected_revision == revision + 1, "recovery revision mismatch")
        paths = _paths(layout)
        observed = tuple(file_hash(p) for p in paths)
        name = recovery.action + "-01"
        path = journal.path(name)
        intent = None
        if path.exists():
            intent = _checked_intent(journal, auth, name)
            _require(
                intent.before == before
                and intent.grant == grant.record_sha256
                and intent.incident == recovery.incident_sha256
                and intent.revision == auth.expected_revision
                and intent.action == recovery.action
                and any(observed == intent.after[:i] + before[i:] for i in range(4)),
                "conflicting or replayed settlement",
            )
        else:
            _require(observed == before, "interrupted state changed")
        budget = ledger.load()
        snap = TaskQueueSnapshot.model_validate(load_json(queue.path))
        manager = StateManager(layout.project_state_path)
        state = manager.load(project)
        _require(
            state.status == "RUNNING"
            and state.current_phase == plan.phase_id
            and state.active_task_id is None
            and state.current_attempt in (1, 2),
            "project phase conflict",
        )
        if observed[0] == before[0]:
            budget = ledger._timeout_postimage(budget, grant, data, policy, settled=bool(prior))
        if observed[1] == before[1]:
            _require(
                snap.approval_id != grant.approval_id
                and (prior or file_hash(Path(snap.approval_evidence_path)) == data["grant"]),
                "original grant drift",
            )
            snap = queue._timeout_postimage(snap, grant, data, settled=bool(prior))
        if observed[2] == before[2] and recovery.action == "recover":
            _require(state.current_attempt == 1, "project attempt conflict")
            retry = state.retries.model_dump()
            retry["phase_revision"] += 1
            state = manager._checked(
                project,
                state.model_copy(
                    update={
                        "current_attempt": 2,
                        "retries": state.retries.model_copy(update=retry),
                        "updated_at": grant.record.issued_at,
                    }
                ).model_dump(),
            )
        after = tuple(_hash_model(value) for value in (budget, snap, state))
        if intent is None:
            details = dict(
                before=before,
                after=after,
                grant=grant.record_sha256,
                incident=recovery.incident_sha256,
                revision=auth.expected_revision,
                action=recovery.action,
            )
            journal.write(path, _Settlement(**details, authentication=_mac(auth, details)))
        else:
            _require(after == intent.after, "changed settlement postconditions")
        if observed[0] != after[0]:
            write_json_atomic(ledger.path, budget.model_dump(mode="json"))
        if observed[1] != after[1]:
            queue._save(snap)
        if observed[2] != after[2]:
            manager.save(project, state)
        _require(tuple(file_hash(p) for p in paths) == after, "incomplete settlement")
        return recovery.action
