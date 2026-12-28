"""Native single-command orchestrator for executing an approved project plan end-to-end.

Wires existing native AIPC components into one blocking Python lifecycle:
  1. HMAC-SHA256 Commander grant + exact approved plan SHA-256 verification
  2. Atomic Ledger + Queue dispatch reservation (TOCTOU-free)
  3. Subscription Worker + C.6 Docker CISL inner verification & bounded correction
  4. Ledger attempt finalization
  5. Clean Git + real verification log EvidenceCollector packaging (zero synthesis)
  6. Fresh, isolated, read-only IndependentSubscriptionReviewerGate evaluation
  7. Bounded outer correction on actionable REVIEW REVISE (or explicit terminal blocker
     when budget is exhausted) with consistent Queue and ProjectState updates
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from contextlib import ExitStack
from datetime import UTC, datetime
from functools import partial
from inspect import signature
from pathlib import Path
from typing import Any

from aipc.acceptance_checks import (
    all_phases_completed,
    pending_phase_completion,
    reviewer_runtime_qualified,
)
from aipc.adapters.gemini.antigravity_transport import (
    VERIFIED_ENV_TEMPLATE_SHA256,
    ContainerSnapshotVerificationReceipt,
    _CISLCleanupLease,
    _reserve_cisl_cleanup,
    normalize_cisl_container_command,
    run_cisl_container_snapshot_verifier,
)
from aipc.adapters.subscription_qualification import (
    ProviderRuntimeQualificationReport,
    evaluate_runtime_eligibility,
    qualify_all_subscription_runtimes,
    to_runtime_observation,
)
from aipc.adapters.subscription_worker import (
    AntigravitySubscriptionWorkerAutomation,
    SubscriptionWorkerConfig,
    WorkerAutomationReceipt,
    _guard_cleanup_marker_writes,
    bind_subscription_worker,
)
from aipc.agents.role_registry import (
    RoleBasedModelRegistry,
    RoleModelBinding,
    build_default_subscription_role_registry,
)
from aipc.controller.errors import ControllerError
from aipc.controller.milestone_authorization import (
    ExternalProjectPlan,
    MilestoneAuthorizationTrustContext,
    load_and_verify_milestone_authorization,
    load_external_project_definition,
    load_operator_hmac_key,
    require_external_path,
)
from aipc.controller.repair_budget import (
    DurableRepairBudgetLedger,
    load_policy_trust_context,
)
from aipc.controller.task_queue import (
    PersistentTaskQueue,
    QueuedTaskStatus,
    is_external_project_milestone,
)
from aipc.domain.models import CommandResult, TaskRequest, TestSummary
from aipc.evidence.collector import EvidenceCollector
from aipc.evidence.models import EvidenceContext
from aipc.evidence.native_verification import (
    build_git_child_env,
    canonical_cleanup_state_dirs,
    sha256,
    verify_native_docker,
)
from aipc.hardening.secrets import assert_no_secrets
from aipc.project.project_loader import load_project
from aipc.project.scaffolding import (
    build_project_runtime_layout,
    render_current_status_md,
)
from aipc.project.state_manager import StateManager
from aipc.project.state_models import ProjectStatus, RetryKind
from aipc.project.workspace_git_checkpoint import (
    WorkspaceGitQuiescenceError,
    acquire_controller_lock,
)
from aipc.review.governance_policy import PolicyTrustContext
from aipc.review.models import CriterionRule, PhaseReviewStage, ReviewContext
from aipc.review.subscription_reviewer_gate import (
    IndependentSubscriptionReviewerGate,
    SubscriptionReviewerGateConfig,
    qualified_reviewer_transport_factory,
)
from aipc.version.models import CheckpointMetadata, CheckpointType, checkpoint_identity


def _git_clean_run(repo: Path, *args: str) -> str:
    env = build_git_child_env()
    return subprocess.check_output(
        ["git", "-C", str(repo), *args],
        text=True,
        env=env,
    ).strip()


def _assert_no_unresolved_container_cleanup(*state_dirs: Path) -> None:
    for state_dir in canonical_cleanup_state_dirs(*state_dirs):
        if (state_dir / "unresolved_container_cleanup.json").exists():
            raise ControllerError(
                "CONTAINER_CLEANUP_UNRESOLVED: Commander reconciliation required before "
                "further execution"
            )


@_guard_cleanup_marker_writes
def _persist_unresolved_cleanup_markers(
    state_dirs: tuple[Path, ...],
    *,
    project_id: str,
    phase_id: str,
    task_id: str,
    attempt: int,
    candidate_sha: str,
    detail: str,
) -> None:
    match = re.search(r"container=([^\s;]+)", detail)
    container_name = match.group(1) if match else None
    for state_dir in dict.fromkeys(d.resolve() for d in state_dirs):
        marker = state_dir / "unresolved_container_cleanup.json"
        if marker.exists():
            continue
        payload = {
            "error_code": "CONTAINER_CLEANUP_UNRESOLVED",
            "project_id": project_id,
            "phase_id": phase_id,
            "task_id": task_id,
            "attempt": attempt,
            "candidate_sha": candidate_sha,
            "container_name": container_name,
            "detail": detail,
            "requires_commander_reconciliation": True,
        }
        assert_no_secrets(payload)
        state_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=state_dir, delete=False, newline="\n"
        ) as tmp:
            tmp_path = Path(tmp.name)
            tmp.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
            tmp.flush()
            os.fsync(tmp.fileno())
        tmp_path.replace(marker)


def operational_timeouts(spec: dict[str, Any]) -> tuple[int, int]:
    """Resolve independently pinned external specs without changing legacy signed defaults."""
    roles = ("worker_timeout_seconds", "reviewer_timeout_seconds")
    if "timeout_policy" not in spec:
        if any(role in spec for role in roles):
            raise ControllerError("Role overrides require a versioned execution specification")
        common = int(spec.get("timeout_seconds", 180))
        return common, common
    if spec["timeout_policy"] != "v1.4.2":
        raise ControllerError("Unknown timeout policy")
    for key in ("timeout_seconds", *roles):
        if key in spec and (type(spec[key]) is not int or not 1 <= spec[key] <= 1800):
            raise ControllerError("Invalid authenticated operational timeout")
    common = spec.get("timeout_seconds", 1800)
    return spec.get(roles[0], common), spec.get(roles[1], common)


def verify_external_checkout(plan: ExternalProjectPlan, expected_sha: str) -> None:
    from aipc.evidence.native_verification import verify_clean_git_checkout

    binding = plan.external_project
    if plan.timeout_recovery is not None and expected_sha == plan.base_commit_sha:
        from aipc.recovery.external_timeout import verify_partial

        verify_partial(plan)
        return
    try:
        verify_clean_git_checkout(
            binding.candidate_root,
            expected_sha=expected_sha,
            expected_branch=binding.source_branch,
        )
    except ValueError as exc:
        raise ControllerError(
            "External checkout differs from the clean authorized Candidate"
        ) from exc


def _parse_pytest_summary(log_text: str) -> TestSummary | None:
    passed = failed = skipped = 0
    found = False
    for line in reversed(log_text.splitlines()):
        m_p = re.search(r"(\d+)\s+passed", line)
        m_f = re.search(r"(\d+)\s+failed", line)
        m_s = re.search(r"(\d+)\s+skipped", line)
        if m_p or m_f or m_s:
            passed = int(m_p.group(1)) if m_p else 0
            failed = int(m_f.group(1)) if m_f else 0
            skipped = int(m_s.group(1)) if m_s else 0
            found = True
            break
    if not found:
        return None
    return TestSummary(
        total=passed + failed + skipped,
        passed=passed,
        failed=failed,
        skipped=skipped,
    )


def _extract_real_verification_log(receipt: Any) -> tuple[str, TestSummary | None]:
    """Extract real retained verification log text and TestSummary without synthesis."""
    log_text = ""
    tests_summary: TestSummary | None = None
    if receipt.inner_verifier_receipts:
        last_vr = receipt.inner_verifier_receipts[-1]
        if isinstance(last_vr, dict):
            log_text = str(last_vr.get("log_text") or "")
            raw_ts = last_vr.get("tests_summary")
            if raw_ts:
                tests_summary = TestSummary.model_validate(raw_ts)
        else:
            log_text = str(getattr(last_vr, "log_text", "") or "")
            if getattr(last_vr, "tests_summary", None) is not None:
                tests_summary = last_vr.tests_summary
    if not log_text.strip() and receipt.command_receipts:
        parts = []
        for cmd_rcpt in receipt.command_receipts:
            out = (cmd_rcpt.stdout or "") + ("\n" + cmd_rcpt.stderr if cmd_rcpt.stderr else "")
            if out.strip():
                parts.append(out.strip())
        log_text = "\n".join(parts)
    if tests_summary is None and log_text.strip():
        tests_summary = _parse_pytest_summary(log_text)
    return log_text, tests_summary


def _build_role_registry(
    *,
    reviewer_provider: str,
    reviewer_family: str,
    reviewer_auth_mode: str,
    reviewer_model: str,
    binding_id: str,
    qualification: ProviderRuntimeQualificationReport,
) -> RoleBasedModelRegistry:
    obs = to_runtime_observation(qualification)
    if not reviewer_runtime_qualified(
        obs,
        identity=(reviewer_provider, reviewer_family, reviewer_auth_mode),
        model=reviewer_model,
        authenticated=qualification.subscription_auth_present,
        eligible=evaluate_runtime_eligibility(
            qualification, role="reviewer", requested_model=reviewer_model
        ).eligible,
    ):
        raise ControllerError("Runtime observation does not authorize a qualified Reviewer binding")
    reg = build_default_subscription_role_registry((obs,))
    reg.register(
        RoleModelBinding(
            binding_id=binding_id,
            role="reviewer",
            provider_id=reviewer_provider,
            provider_family=reviewer_family,
            model_id=reviewer_model,
            model_tier="review_strict",
            execution_mode="reviewer",
            auth_mode=reviewer_auth_mode,
            required_capabilities=("read_only_review",),
            priority=99,
            fallback_order=0,
        )
    )
    return reg


def _transition_project_terminal(
    state_mgr: StateManager,
    project_def: Any,
    *,
    outcome: str,
) -> str:
    """Apply the approved phase result and close the project after its final phase."""
    current = state_mgr.load(project_def)
    if outcome == "PASS":
        if current.current_phase is not None:
            current = state_mgr.complete_phase(project_def)
        if current.status == ProjectStatus.RUNNING and all_phases_completed(
            current.completed_phases, {phase.id for phase in project_def.phases}
        ):
            return state_mgr.transition(project_def, ProjectStatus.COMPLETED).status.value
    elif outcome == "WAITING_PROVIDER":
        if current.status != ProjectStatus.WAITING_PROVIDER:
            state_mgr.transition(project_def, ProjectStatus.WAITING_PROVIDER)
    else:
        if current.status != ProjectStatus.FAILED:
            state_mgr.transition(project_def, ProjectStatus.FAILED)
    return state_mgr.load(project_def).status.value


def _external_completion_authority(
    auth, grant, phase_id, task_id, attempt, candidate_sha, review_id
):
    if auth.hmac_key_path is None:
        raise ControllerError(
            "External phase completion requires the authenticated Controller authority"
        )
    key = hmac.digest(
        load_operator_hmac_key(auth.hmac_key_path, forbidden_roots=auth.excluded_roots),
        b"AIPC_EXTERNAL_PHASE_COMPLETION_V1",
        "sha256",
    )
    path = auth.trusted_external_root / f"phase-completion-{grant.record_sha256}.json"
    evidence = {
        "approval_sha256": grant.record_sha256,
        "phase_id": phase_id,
        "task_id": task_id,
        "attempt_id": attempt,
        "candidate_sha": candidate_sha,
        "review_id": review_id,
        "result": "PASS",
    }
    return path, key, evidence


def _bind_approved_cisl_callback(
    callback: Callable[..., Any] | None,
    *,
    state_root: Path,
    canonical_root: Path,
    cleanup_lease: _CISLCleanupLease | None,
    approved_template_sha256: str | None,
    require_copy_integrity: bool,
) -> Callable[..., Any]:
    """Bind the controller's cleanup lease to the known native entry point only."""
    native = run_cisl_container_snapshot_verifier
    pins = {
        "approved_template_sha256": approved_template_sha256,
        "require_copy_integrity": require_copy_integrity,
    }
    unsupported = "CISL_CALLBACK_INCOMPATIBLE"
    native_callback = callback is native or callback is None
    options: dict[str, Any] = {}
    if isinstance(callback, partial) and partial.func.__get__(callback) is native:
        if type(callback) is not partial or callback.args or "cleanup_lease" in callback.keywords:
            raise ControllerError(f"{unsupported}: native partial owns no input or lease")
        options = dict(callback.keywords)
        try:
            signature(native).bind_partial(None, None, **options)
        except (TypeError, ValueError) as exc:
            raise ControllerError(f"{unsupported}: native partial input binding") from exc
        bound_root = options.get("state_root")
        if bound_root is not None and (
            not isinstance(bound_root, Path)
            or bound_root.resolve() not in (state_root.resolve(), canonical_root)
        ):
            raise ControllerError(f"{unsupported}: native partial cleanup root differs from plan")
        if any(key in options and options[key] != value for key, value in pins.items()):
            raise ControllerError(f"{unsupported}: native partial conflicts with signed settings")
        native_callback = True

    if native_callback:
        options.update(pins, state_root=state_root, cleanup_lease=cleanup_lease)
        return partial(native, **options)
    if not callable(callback):
        raise ControllerError(f"{unsupported}: verifier is not callable")
    return (
        partial(callback, **pins)
        if approved_template_sha256 is not None or require_copy_integrity
        else callback
    )


def run_approved_plan_lifecycle(
    spec_path: Path | str,
    *,
    qualification_report: ProviderRuntimeQualificationReport | None = None,
    worker_invoker: Callable[..., Any] | None = None,
    cisl_verifier: Callable[..., Any] | None = None,
    reviewer_transport_factory: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Execute one approved project plan through the complete native AIPC lifecycle."""
    spec_path = Path(spec_path)
    spec_bytes = spec_path.read_bytes()
    spec = json.loads(spec_bytes)
    auth = MilestoneAuthorizationTrustContext.model_validate(spec["milestone_trust_context"])
    callbacks = {
        "qualification_report": qualification_report,
        "worker_invoker": worker_invoker,
        "cisl_verifier": cisl_verifier,
        "reviewer_transport_factory": reviewer_transport_factory,
    }
    if is_external_project_milestone(auth.expected_milestone_id):
        expected_digest = os.environ.get("AIPC_APPROVED_PLAN_TRUST_SHA256")
        if expected_digest != hashlib.sha256(spec_bytes).hexdigest():
            raise ControllerError(
                "External execution specification lacks independent Controller pin"
            )
        require_external_path(spec_path.absolute(), label="execution spec")
        projects_root = Path(spec["projects_root"])
        require_external_path(projects_root, label="Projects Root")
        grant = load_and_verify_milestone_authorization(auth)
        if (
            grant.external_plan is None
            or projects_root != grant.external_plan.external_project.projects_root
        ):
            raise ControllerError("External execution Projects Root differs from signed plan")
        lock_path = projects_root.parent / "controller.lock"
        require_external_path(lock_path, label="lock")
        with acquire_controller_lock(lock_path), ExitStack() as cleanup_stack:
            return _run_approved_plan(spec, auth, cleanup_stack=cleanup_stack, **callbacks)
    with ExitStack() as cleanup_stack:
        return _run_approved_plan(spec, auth, cleanup_stack=cleanup_stack, **callbacks)


def _run_approved_plan(
    spec: dict[str, Any],
    auth_ctx: MilestoneAuthorizationTrustContext,
    *,
    cleanup_stack: ExitStack,
    qualification_report: ProviderRuntimeQualificationReport | None,
    worker_invoker: Callable[..., Any] | None,
    cisl_verifier: Callable[..., Any] | None,
    reviewer_transport_factory: Callable[..., Any] | None,
) -> dict[str, Any]:
    projects_root = Path(spec["projects_root"]).resolve()
    project_id = str(spec["project_id"])
    repo_path = Path(spec["candidate_repo"]).resolve()
    stable_root = Path(spec["stable_root"]).resolve()
    task_id = str(spec["task_id"])

    layout = build_project_runtime_layout(
        projects_root=projects_root,
        project_id=project_id,
        candidate_root=repo_path,
        stable_root=stable_root,
    )
    proj_dir = layout.project_root

    policy_ctx = PolicyTrustContext.model_validate(spec["policy_trust_context"])
    if auth_ctx.approved_plan_path is None:
        raise ControllerError("approved_plan_path is required in milestone_trust_context")

    # 1. Verify HMAC grant and exact approved plan bytes ONCE (TOCTOU-free)
    initial_base_sha = _git_clean_run(repo_path, "rev-parse", "HEAD")
    plan_bytes = auth_ctx.approved_plan_path.read_bytes()
    plan_obj = json.loads(plan_bytes)
    phase_id = str(plan_obj.get("phase_id") or auth_ctx.required_phase_id or "d03")
    in_scope = tuple(str(p) for p in plan_obj.get("in_scope", auth_ctx.required_in_scope_paths))
    validation_commands = tuple(str(c) for c in plan_obj.get("validation_commands", ()))

    grant = load_and_verify_milestone_authorization(
        auth_ctx,
        phase_id=phase_id,
        in_scope_paths=in_scope,
        runtime_task_id=task_id,
        runtime_source_sha=(
            str(plan_obj.get("base_commit_sha", initial_base_sha))
            if is_external_project_milestone(auth_ctx.expected_milestone_id)
            else initial_base_sha
        ),
    )
    if hashlib.sha256(plan_bytes).hexdigest() != grant.record.approved_scope.plan_sha256:
        raise ControllerError("Approved plan digest mismatch during native plan execution")

    external_plan, external_limits = grant.external_plan, grant.external_limits
    if external_plan is None:
        project_def = load_project(proj_dir / "PROJECT.yaml")
        aligned_phase = project_def.phases[0].model_copy(update={"id": phase_id})
        project_def = project_def.model_copy(update={"phases": (aligned_phase,)})
    else:
        binding = external_plan.external_project
        for name in ("projects_root", "candidate_repo", "stable_root"):
            require_external_path(Path(spec[name]), label=name)
        project_def = load_external_project_definition(external_plan)
        if (
            external_limits is None
            or (project_id, phase_id, task_id)
            != (external_plan.project_id, external_plan.phase_id, external_plan.task_id)
            or (projects_root, repo_path, stable_root)
            != (binding.projects_root, binding.candidate_root, binding.stable_root)
            or project_def.project.id != project_id
            or policy_ctx.milestone_trust_context != auth_ctx
            or spec.get("source_branch", binding.source_branch) != binding.source_branch
        ):
            raise ControllerError("External execution differs from signed registration or scope")
        require_external_path(layout.project_state_path, label="ProjectState")
        phase_state = external_plan.state_dir
        require_external_path(phase_state, label="external phase accounting")
        layout = layout.model_copy(
            update={
                "queue_path": phase_state / "canonical_queue.json",
                "budget_ledger_path": phase_state / "repair_budget_ledger.json",
            }
        )

    if external_plan is None and "timeout_policy" in spec:
        raise ControllerError("Versioned timeout requires authenticated external execution")
    worker_seconds, reviewer_seconds = operational_timeouts(spec)
    identity = external_plan.identity_policy if external_plan else None
    administrative = external_plan and external_plan.administrative
    if administrative:
        if cisl_verifier is not None:
            raise ControllerError("Administrative execution requires native CISL")
        template = external_plan.environment_template_sha256
        if template is not None and template != VERIFIED_ENV_TEMPLATE_SHA256:
            raise ControllerError("unapproved environment template digest")

    def check_continuation():
        if administrative:
            from aipc.recovery.administrative import verify_continuation

            verify_continuation(external_plan, auth_ctx)

    if "identity_policy" in spec or (
        identity
        and any(
            x is not None
            for x in (qualification_report, worker_invoker, reviewer_transport_factory)
        )
    ):
        raise ControllerError("Identity policy requires signed plan and native transports")
    if "timeout_policy" not in spec and not 1 <= reviewer_seconds <= 1200:
        raise ControllerError("Legacy Reviewer timeout outside authorized bounds")
    loaded_policy = load_policy_trust_context(policy_ctx)
    ledger = DurableRepairBudgetLedger(layout.budget_ledger_path)
    queue = PersistentTaskQueue(
        layout.queue_path,
        repair_budget_path=layout.budget_ledger_path,
        policy_trust_context=policy_ctx,
        milestone_trust_context=auth_ctx,
    )
    cleanup_dirs = canonical_cleanup_state_dirs(
        layout.state_dir, layout.queue_path.parent, layout.budget_ledger_path.parent
    )
    cleanup_lease = None
    if bool(spec.get("enable_cisl", True)):
        try:
            cleanup_lease = cleanup_stack.enter_context(_reserve_cisl_cleanup(cleanup_dirs[0]))
        except (WorkspaceGitQuiescenceError, OSError) as exc:
            raise ControllerError("CONTAINER_CLEANUP_ADMISSION_UNAVAILABLE") from exc
    _assert_no_unresolved_container_cleanup(*cleanup_dirs)

    recovery = external_plan.recovery_authority if external_plan is not None else None
    completion_pending = False
    if external_plan is not None and (recovery is None or recovery.action == "recover"):
        from aipc.controller.task_queue import TaskQueueSnapshot

        # Only route here. queue.load below verifies the current grant, which cannot
        # validate a pre-settlement snapshot still bound to its original grant.
        snapshot = TaskQueueSnapshot.model_validate_json(layout.queue_path.read_bytes())
        completion_pending = any(
            row.contract.task_id == task_id and row.status == QueuedTaskStatus.COMPLETED
            for row in snapshot.tasks
        )
    suite_providers: dict[str, ProviderRuntimeQualificationReport] = {}
    admitted_registry = None
    qual_report = qualification_report
    worker_provider = str(spec.get("worker_provider", "gemini-antigravity"))
    worker_model = str(spec.get("worker_model", "gemini-4-hydrogen-medium"))
    if (
        not completion_pending
        and (recovery is None or recovery.action == "recover")
        and worker_invoker is None
    ):
        if qual_report is None:
            suite = qualify_all_subscription_runtimes(
                operating_profile="subscription_only",
                discover_models=bool(identity),
                identity_policy=identity,
            )
            suite_providers = dict(suite.providers)
            qual_report = suite_providers.get(worker_provider)
        if identity:
            identity.worker.require_runtime(
                qual_report,
                worker_provider,
                worker_model,
                worker_seconds,
                role="worker",
            )
            identity.reviewer.require_runtime(
                suite_providers.get(spec.get("reviewer_provider")),
                spec.get("reviewer_provider"),
                spec.get("reviewer_model"),
                reviewer_seconds,
                role="reviewer",
            )
            if not spec.get("worker_model") or not spec.get("worker_provider"):
                raise ControllerError("Explicit identity selectors required")
        if administrative:
            # Resolve both roles before the irreversible intent pins this execution spec.
            reviewer = suite_providers[identity.reviewer.provider]
            for role, report in (("worker", qual_report), ("reviewer", reviewer)):
                if (
                    spec.get(f"{role}_provider_family", report.provider_family)
                    != report.provider_family
                    or spec.get(f"{role}_auth_mode", report.auth_mode) != report.auth_mode
                    or not evaluate_runtime_eligibility(
                        report, role=role, requested_model=spec[f"{role}_model"]
                    ).eligible
                ):
                    raise ControllerError("Administrative provider identity conflicts with runtime")
            admitted_registry = _build_role_registry(
                reviewer_provider=reviewer.provider_id,
                reviewer_family=reviewer.provider_family,
                reviewer_auth_mode=reviewer.auth_mode,
                reviewer_model=identity.reviewer.model,
                binding_id=str(spec.get("reviewer_binding_id", "reviewer-native-strict")),
                qualification=reviewer,
            )
        worker_invoker = bind_subscription_worker(worker_provider, worker_model, qual_report)

    if completion_pending:
        check_continuation()
    if recovery is not None and not completion_pending:
        from aipc.recovery.external_timeout import reconcile_timeout

        reconcile = reconcile_timeout
        if external_plan.administrative:
            from aipc.recovery.administrative import reconcile_administrative

            reconcile = reconcile_administrative
        action = reconcile(
            grant,
            auth_ctx,
            spec,
            layout,
            project_def,
            queue,
            ledger,
            loaded_policy,
            operational_timeouts(spec),
        )
        if action in ("settle", "close"):
            return {
                "settlement": "SETTLED" if action == "settle" else "ADMINISTRATIVELY_CLOSED",
                "gate_outcome": "NOT_RUN",
                "worker_invocations": 0,
                "reviewer_invocations": 0,
            }

    if administrative:
        from aipc.storage.json_store import guard_replacement

        destination = external_plan.project_root / "runtime/state/project_state.json"
        if layout.project_state_path != destination:
            raise ControllerError("Administrative ProjectState destination mismatch")
        cleanup_stack.enter_context(guard_replacement(destination, check_continuation))

    queued_task = next(
        (t for t in queue.load().tasks if t.contract.task_id == task_id),
        None,
    )
    if queued_task is None:
        raise ControllerError(f"Task '{task_id}' not found in canonical queue")
    if external_plan is None and queued_task.status == QueuedTaskStatus.BLOCKED:
        raise ControllerError("Blocked task cannot redispatch without authenticated reconciliation")
    policy_outer_limit = loaded_policy.policy.repair_budget.default_auto_code_repairs_per_task
    max_outer_attempts = min(queued_task.contract.max_attempts, 1 + policy_outer_limit)
    if external_plan is not None:
        budget = ledger.load(loaded_policy=loaded_policy, trust_context=policy_ctx)
        if queued_task.status == QueuedTaskStatus.COMPLETED and layout.project_state_path.is_file():
            from aipc.controller.review_recovery import _verify_settlement

            manager = StateManager(layout.project_state_path)
            state = manager.load(project_def)
            attempt = queued_task.attempts[-1]
            if pending_phase_completion(
                state,
                phase_id,
                {item.id for item in project_def.phases},
                attempt,
                initial_base_sha,
                budget.reservations.values(),
            ):
                verify_external_checkout(external_plan, initial_base_sha)
                _verify_settlement(
                    *_external_completion_authority(
                        auth_ctx,
                        grant,
                        phase_id,
                        task_id,
                        attempt.attempt_id,
                        initial_base_sha,
                        attempt.review_id,
                    )
                )
                check_continuation()
                project_status = _transition_project_terminal(manager, project_def, outcome="PASS")
                return {
                    "project_id": project_id,
                    "task_id": task_id,
                    "candidate_sha": initial_base_sha,
                    "queue_status": "COMPLETED",
                    "project_status": project_status,
                    "gate_outcome": "PASS",
                    "reconciled_completion": True,
                    "worker_invocations": 0,
                    "reviewer_invocations": 0,
                }
        if completion_pending:
            raise ControllerError("Recovery completion not pending or already reconciled")
        if recovery is None and (
            queued_task.status != QueuedTaskStatus.ELIGIBLE
            or queued_task.attempts
            or budget.reservations
            or budget.milestone_worker_invocations_consumed
        ):
            raise ControllerError("External execution replay or unresolved recovery rejected")
        verify_external_checkout(external_plan, external_plan.base_commit_sha)
        if recovery is not None:
            if (
                max_outer_attempts < 2
                or queued_task.current_attempt != 1
                or queued_task.recovery_cleared_for_attempt != 2
                or any(r.status == "RESERVED" for r in budget.reservations.values())
            ):
                raise ControllerError("Invalid recovery attempt or duplicate dispatch")
            max_outer_attempts = 2
        elif layout.project_state_path.is_file():
            state = StateManager(layout.project_state_path).load(project_def)
            phase = next(phase for phase in project_def.phases if phase.id == phase_id)
            if (
                len(project_def.phases) == 1
                or external_plan.prior_project_state_sha256
                != sha256(layout.project_state_path.read_bytes())
                or state.status != ProjectStatus.RUNNING
                or state.current_phase is not None
                or phase_id in (*state.completed_phases, *state.blocked_phases)
                or not set(phase.depends_on) <= set(state.completed_phases)
            ):
                raise ControllerError(
                    "External phase lacks signed and eligible ProjectState continuation"
                )
        elif external_plan.prior_project_state_sha256 is not None or next(
            phase.depends_on for phase in project_def.phases if phase.id == phase_id
        ):
            raise ControllerError("External phase requires previously completed dependencies")

    worker_agent_name = str(spec.get("worker_agent_name", "aipc-implementation-worker"))
    reviewer_provider = str(spec.get("reviewer_provider", "gemini-antigravity"))
    reviewer_model = str(spec.get("reviewer_model", "gemini-4-hydrogen-medium"))
    independence_policy = str(spec.get("reviewer_independence_policy", "prefer_cross_provider"))
    enable_cisl = bool(spec.get("enable_cisl", True))
    inner_default = external_limits.cisl_corrections if external_limits is not None else 1
    inner_limit = spec.get("max_inner_correction_passes", inner_default)
    if external_limits is not None and (
        spec.get("enable_cisl", True) is not True
        or type(inner_limit) is not int
        or not 0 <= inner_limit <= external_limits.cisl_corrections
        or max_outer_attempts > 1 + external_limits.automatic_outer_repairs
        or max_outer_attempts > external_limits.independent_task_reviews
    ):
        raise ControllerError("External execution specification conflicts with signed limits")
    max_inner_passes = int(inner_limit)
    cisl_image = str(spec.get("cisl_container_image", "aipc-cisl-verify:py313-v1"))
    docker_criteria = external_plan.docker_criteria if external_plan is not None else ()
    if docker_criteria and {criterion.image for criterion in docker_criteria} != {cisl_image}:
        raise ControllerError("Docker verification image differs from signed criteria")
    template = external_plan.environment_template_sha256 if external_plan is not None else None
    if template is not None and template != VERIFIED_ENV_TEMPLATE_SHA256:
        raise ControllerError("unapproved environment template digest")
    cisl_verifier = _bind_approved_cisl_callback(
        cisl_verifier,
        state_root=layout.queue_path.parent,
        canonical_root=cleanup_dirs[0],
        cleanup_lease=cleanup_lease,
        approved_template_sha256=template,
        require_copy_integrity=bool(docker_criteria),
    )
    milestone_id = str(plan_obj.get("milestone_id", grant.milestone_id))

    if qual_report is None:
        suite = qualify_all_subscription_runtimes(
            operating_profile="subscription_only",
            discover_models=bool(identity),
            identity_policy=identity,
        )
        suite_providers = dict(suite.providers)
        qual_report = suite_providers.get(worker_provider)
        if qual_report is None:
            raise ControllerError(f"Unsupported or unqualified worker provider: {worker_provider}")
    auth_mode = str(spec.get("worker_auth_mode") or qual_report.auth_mode)
    worker_family = str(spec.get("worker_provider_family") or qual_report.provider_family)

    rev_report = (
        qual_report
        if qual_report.provider_id == reviewer_provider
        else suite_providers.get(reviewer_provider)
    )
    if rev_report is None and not suite_providers:
        rev_report = qualify_all_subscription_runtimes(
            operating_profile="subscription_only",
            discover_models=bool(identity),
            identity_policy=identity,
        ).providers.get(reviewer_provider)
    if rev_report is None:
        raise ControllerError("No observed qualification for the requested Reviewer provider")
    if recovery is not None and (
        not qual_report.available
        or not qual_report.subscription_auth_present
        or not evaluate_runtime_eligibility(
            qual_report, role="worker", requested_model=worker_model
        ).eligible
        or worker_provider != qual_report.provider_id
    ):
        raise ControllerError("Recovery provider unavailable or not qualified")
    if external_plan is not None and (
        auth_mode != qual_report.auth_mode
        or worker_family != qual_report.provider_family
        or (suite_providers and rev_report is None)
        or (
            rev_report is not None
            and (
                spec.get("reviewer_provider_family", rev_report.provider_family)
                != rev_report.provider_family
                or spec.get("reviewer_auth_mode", rev_report.auth_mode) != rev_report.auth_mode
            )
        )
    ):
        raise ControllerError("External provider identity differs from runtime qualification")
    reviewer_family = str(
        spec.get("reviewer_provider_family")
        or (rev_report.provider_family if rev_report is not None else worker_family)
    )
    reviewer_auth_mode = str(
        spec.get("reviewer_auth_mode")
        or (rev_report.auth_mode if rev_report is not None else auth_mode)
    )
    reviewer_binding_id = str(spec.get("reviewer_binding_id", "reviewer-native-strict"))
    reviewer_registry = admitted_registry or _build_role_registry(
        reviewer_provider=reviewer_provider,
        reviewer_family=reviewer_family,
        reviewer_auth_mode=reviewer_auth_mode,
        reviewer_model=reviewer_model,
        binding_id=reviewer_binding_id,
        qualification=rev_report,
    )

    state_mgr = StateManager(layout.project_state_path)
    run_id = f"run-{project_id}-{task_id}"
    proj_state = (
        state_mgr.load(project_def)
        if layout.project_state_path.is_file()
        else state_mgr.initialize(project_def, run_id)
    )
    if proj_state.status == ProjectStatus.NEW:
        proj_state = state_mgr.transition(project_def, ProjectStatus.READY)
    if proj_state.status == ProjectStatus.READY:
        proj_state = state_mgr.transition(project_def, ProjectStatus.RUNNING)
    if proj_state.current_phase is None:
        proj_state = state_mgr.begin_phase(project_def, phase_id)

    # Keep temporary test log ignored by git status via local .git/info/exclude
    exclude_file = repo_path / ".git" / "info" / "exclude"
    exclude_file.parent.mkdir(parents=True, exist_ok=True)
    existing_excl = exclude_file.read_text(encoding="utf-8") if exclude_file.exists() else ""
    if ".aipc_cisl_test.log" not in existing_excl:
        if administrative:
            raise ControllerError("Administrative checkout changed after admission")
        exclude_file.write_text(
            existing_excl.rstrip("\n") + "\n.aipc_cisl_test.log\n", encoding="utf-8"
        )

    total_worker_invocations = 0
    reviewer_accounting = {
        "gate_evaluations": 0,
        "logical_review_requests": 0,
        "durable_call_intents": 0,
        "transport_preparations": 0,
        "confirmed_process_launches": 0,
        "transport_invocations": 0,
        "received_provider_responses": 0,
        "completed_provider_responses": 0,
        "pre_launch_failures": 0,
        "ambiguous_or_interrupted_outcomes": 0,
        "unresolved_transport_invocations": 0,
    }
    required_fixes: list[str] = []
    last_review_id: str | None = None
    last_report: dict[str, Any] = {}
    contributors: set[str] = set()

    for attempt_num in range(2 if recovery else 1, max_outer_attempts + 1):
        _assert_no_unresolved_container_cleanup(
            layout.state_dir, layout.queue_path.parent, layout.budget_ledger_path.parent
        )
        attempt_base_sha = _git_clean_run(repo_path, "rev-parse", "HEAD")
        fix_section = ""
        if required_fixes:
            fix_lines = "\n".join(f"- {fix}" for fix in required_fixes)
            fix_section = (
                "\n\nPrior Reviewer required fixes (address all of these cleanly):\n" + fix_lines
            )
        task_req = TaskRequest(
            schema_version="1.0",
            task_id=task_id,
            project_id=project_id,
            phase_id=phase_id,
            attempt=attempt_num,
            task_type="implementation",
            prompt=(
                f"{plan_obj['objective']}{fix_section}\n\n"
                f"Implement ONLY within in-scope paths: {', '.join(in_scope)}. "
                "Use filesystem tools only; AIPC runs isolated verification automatically. "
                "Ensure all existing and new tests pass cleanly."
            ),
            workspace=str(repo_path),
            allowed_tools=["filesystem"],
            forbidden_actions=["shell", "git", "network", "mcp"],
            timeout_seconds=worker_seconds,
            metadata={"milestone_id": milestone_id},
        )

        # 2. Atomic Ledger + Queue dispatch reservation
        op_id = (
            f"{task_id}-initial" if attempt_num == 1 else f"{task_id}-revise-att-{attempt_num:02d}"
        )
        route = "INITIAL_WORKER_DISPATCH" if attempt_num == 1 else "REVIEW_COORDINATOR"
        # For outer correction attempts (attempt > 1), verify against the current commit SHA
        # by keeping runtime_source_sha aligned to the base SHA on attempt 1 and reserving
        # against the pinned grant baseline on bounded correction retries.
        if recovery:
            op_id = f"{task_id}-recovery-02"
            route = "RECOVERY_WORKER_DISPATCH"
        dispatch_sha = initial_base_sha
        reservation, dispatch_entry = queue.reserve_and_begin_dispatch(
            task_id,
            ledger=ledger,
            worker_id=worker_agent_name,
            provider=worker_provider,
            operation_id=op_id,
            candidate_sha=dispatch_sha,
            review_id=last_review_id,
            route=route,
            target_paths=in_scope,
        )

        # 3. Native Subscription Worker + C.6 Docker CISL inner verification & bounded correction
        worker_evidence_dir = layout.receipt_dir / f"{task_id}-worker-att-{attempt_num:02d}"
        if administrative:
            from aipc.recovery.administrative import require_current

            require_current(external_plan, auth_ctx, before_dispatch=True)
        worker_evidence_dir.mkdir(parents=True, exist_ok=not administrative)
        worker_cfg = SubscriptionWorkerConfig(
            operating_profile="subscription_only",
            provider_id=worker_provider,  # type: ignore[arg-type]
            auth_mode=auth_mode,
            model_requested=worker_model,
            agent_name=worker_agent_name,
            candidate_worktree=str(repo_path),
            stable_runner_root=str(stable_root),
            evidence_output_dir=str(worker_evidence_dir.resolve()),
            in_scope_paths=in_scope,
            validation_commands=(),
            require_non_empty_diff=True,
            auto_commit_candidate=True,
            commit_message=(
                f"AIPC ({project_id}): {plan_obj.get('title', task_id)} (att {attempt_num:02d})"
            ),
            allow_api_key_fallback=False,
            enable_cisl_inner_loop=enable_cisl,
            max_inner_correction_passes=max_inner_passes,
            cisl_container_image=cisl_image,
            cisl_verifier_commands=validation_commands,
            budget_ledger_path=str(layout.budget_ledger_path.resolve()),
            policy_trust_context=policy_ctx.model_dump(mode="json"),
            milestone_trust_context=auth_ctx,
            runtime_queue_path=layout.queue_path.resolve(),
            explicit_root_task=task_id,
        )
        worker = AntigravitySubscriptionWorkerAutomation(
            worker_cfg,
            qualification_report=qual_report,
            worker_invoker=worker_invoker,
            cisl_verifier=cisl_verifier,
            cleanup_lease=cleanup_lease,
        )
        from aipc.domain.errors import AgentTimeoutError

        try:
            outcome = asyncio.run(worker.execute_worker_task(task_req))
        except AgentTimeoutError as error:
            if external_plan is not None:
                from aipc.recovery.external_timeout import retain_interruption

                retain_interruption(
                    grant, auth_ctx, spec, layout, dispatch_entry, error, worker_evidence_dir
                )
            raise
        receipt = outcome.receipt
        total_worker_invocations += receipt.worker_invocations_count
        candidate_sha = receipt.candidate_commit_sha

        check_continuation()
        # 4. Finalize Ledger attempt budget
        ledger.finalize_attempt_budget(
            operation_id=reservation.operation_id,
            reservation_id=reservation.reservation_id,
            attempt_id=dispatch_entry.active_attempt_id,
            worker_id=worker_agent_name,
            provider=worker_provider,
            loaded_policy=loaded_policy,
            trust_context=policy_ctx,
        )

        # Fail closed before any evidence/review/phase transition if container cleanup is unresolved
        unresolved_cleanup_receipts = [
            vr
            for vr in receipt.inner_verifier_receipts
            if isinstance(vr, dict) and vr.get("error_code") == "CONTAINER_CLEANUP_UNRESOLVED"
        ]
        not_cleanup_owner = receipt.inner_halt_reason == "CONTAINER_CLEANUP_NOT_OWNER"
        confirmed_unresolved = receipt.inner_halt_reason == "CONTAINER_CLEANUP_UNRESOLVED" or bool(
            unresolved_cleanup_receipts
        )
        if (
            not_cleanup_owner
            or confirmed_unresolved
            or any(
                (d / "unresolved_container_cleanup.json").exists()
                for d in canonical_cleanup_state_dirs(
                    layout.state_dir, layout.queue_path.parent, layout.budget_ledger_path.parent
                )
            )
        ):
            detail = (
                str(unresolved_cleanup_receipts[-1].get("log_text") or "")
                if unresolved_cleanup_receipts
                else receipt.inner_halt_reason or "CONTAINER_CLEANUP_UNRESOLVED"
            )
            if confirmed_unresolved and not not_cleanup_owner:
                _persist_unresolved_cleanup_markers(
                    (layout.state_dir, layout.queue_path.parent),
                    project_id=project_id,
                    phase_id=phase_id,
                    task_id=task_id,
                    attempt=attempt_num,
                    candidate_sha=candidate_sha,
                    detail=detail,
                    cleanup_lease=cleanup_lease,
                )
            stop_code = (
                "CONTAINER_CLEANUP_NOT_OWNER"
                if not_cleanup_owner
                else "CONTAINER_CLEANUP_UNRESOLVED"
            )
            check_continuation()
            queue.record_attempt_outcome(
                task_id,
                candidate_sha=candidate_sha,
                checkpoint_id=f"phase-{phase_id}-attempt-{attempt_num:02d}",
                evidence_root=str(worker_evidence_dir.resolve()),
                review_id=f"rev-skip-{task_id}-att-{attempt_num:02d}",
                review_verdict="BLOCKED",
                gate_verdict="BLOCKED",
                failure_reason=stop_code,
            )
            check_continuation()
            proj_status = _transition_project_terminal(state_mgr, project_def, outcome="BLOCKED")
            status_md_path = render_current_status_md(
                layout.project_root,
                queue_path=layout.queue_path,
                budget_ledger_path=layout.budget_ledger_path,
                approvals_dir=layout.audit_dir / "approvals",
                receipts_dir=layout.receipt_dir,
            )
            return {
                "project_id": project_id,
                "task_id": task_id,
                "attempt": attempt_num,
                "base_sha": initial_base_sha,
                "candidate_sha": candidate_sha,
                "worker_provider": receipt.provider_id,
                "worker_model": receipt.model_used,
                "worker_invocations": total_worker_invocations,
                "reviewer_invocations": reviewer_accounting["transport_invocations"],
                "reviewer_accounting": reviewer_accounting,
                "cisl_passes": receipt.inner_passes_attempted,
                "cisl_halt_reason": receipt.inner_halt_reason or "CONTAINER_CLEANUP_UNRESOLVED",
                "review_verdict": "BLOCKED",
                "gate_outcome": "BLOCKED",
                "terminal_blocker": stop_code,
                "unresolved_cleanup": not not_cleanup_owner,
                "queue_status": queue.load().tasks[0].status.value,
                "project_status": proj_status,
                "status_md_path": str(status_md_path),
            }

        # 5. Extract REAL verification log (NEVER synthesize pytest stdout or durations!)
        real_log_text, real_tests = _extract_real_verification_log(receipt)
        native_docker = None
        invalid_docker_proof = False
        if docker_criteria and receipt.inner_halt_reason == "INNER_VERIFICATION_PASSED":
            try:
                raw_receipt = (worker_evidence_dir / task_id / "worker_receipt.json").read_bytes()
                if WorkerAutomationReceipt.model_validate_json(raw_receipt) != receipt:
                    raise ValueError("retained Worker receipt differs from native outcome")
                check_continuation()
                native_docker = verify_native_docker(
                    repo_path,
                    baseline=attempt_base_sha,
                    candidate=candidate_sha,
                    worker_receipt_sha256=sha256(raw_receipt),
                    receipt=ContainerSnapshotVerificationReceipt.model_validate(
                        receipt.inner_verifier_receipts[-1]
                    ),
                    expected_commands=tuple(
                        " ".join(normalize_cisl_container_command(cmd))
                        for cmd in validation_commands
                    ),
                    requirements=docker_criteria,
                )
            except (OSError, ValueError, IndexError):
                invalid_docker_proof = True
        if external_plan is not None and not invalid_docker_proof:
            from aipc.evidence.native_verification import verify_clean_git_checkout

            if (
                receipt.inner_halt_reason != "INNER_VERIFICATION_PASSED"
                or receipt.base_commit_sha != attempt_base_sha
                or not candidate_sha
            ):
                invalid_docker_proof = True
            else:
                try:
                    verify_clean_git_checkout(repo_path, expected_sha=candidate_sha)
                except ValueError:
                    invalid_docker_proof = True
        check_continuation()
        if invalid_docker_proof or not real_log_text.strip():
            blocker = (
                "MISSING_VERIFICATION_LOG" if not real_log_text.strip() else "INVALID_CISL_EVIDENCE"
            )
            queue.record_attempt_outcome(
                task_id,
                candidate_sha=candidate_sha,
                checkpoint_id=f"phase-{phase_id}-attempt-{attempt_num:02d}",
                evidence_root=str(worker_evidence_dir.resolve()),
                review_id=f"rev-skip-{task_id}-att-{attempt_num:02d}",
                review_verdict="BLOCKED",
                gate_verdict="BLOCKED",
                failure_reason=blocker,
            )
            check_continuation()
            proj_status = _transition_project_terminal(state_mgr, project_def, outcome="BLOCKED")
            status_md_path = render_current_status_md(
                layout.project_root,
                queue_path=layout.queue_path,
                budget_ledger_path=layout.budget_ledger_path,
                approvals_dir=layout.audit_dir / "approvals",
                receipts_dir=layout.receipt_dir,
            )
            return {
                "project_id": project_id,
                "task_id": task_id,
                "attempt": attempt_num,
                "base_sha": initial_base_sha,
                "candidate_sha": candidate_sha,
                "worker_provider": receipt.provider_id,
                "worker_model": receipt.model_used,
                "worker_invocations": total_worker_invocations,
                "reviewer_invocations": reviewer_accounting["transport_invocations"],
                "reviewer_accounting": reviewer_accounting,
                "cisl_passes": receipt.inner_passes_attempted,
                "cisl_halt_reason": receipt.inner_halt_reason,
                "review_verdict": "BLOCKED",
                "gate_outcome": "BLOCKED",
                "terminal_blocker": blocker,
                "queue_status": queue.load().tasks[0].status.value,
                "project_status": proj_status,
                "status_md_path": str(status_md_path),
            }

        cmds = list(outcome.agent_result.commands)
        if not cmds and validation_commands:
            cisl_exit = 0 if receipt.inner_halt_reason == "INNER_VERIFICATION_PASSED" else 1
            cmds = [CommandResult(command=cmd, exit_code=cisl_exit) for cmd in validation_commands]
        agent_result = outcome.agent_result.model_copy(
            update={
                "commands": cmds,
                "tests": real_tests or outcome.agent_result.tests,
                "evidence": outcome.agent_result.evidence.model_copy(
                    update={"test_log_path": ".aipc_cisl_test.log"}
                ),
            }
        )

        check_continuation()
        reviewer_evidence_dir = layout.receipt_dir / f"{task_id}-review-att-{attempt_num:02d}"
        if reviewer_evidence_dir.exists():
            if external_plan is not None:
                raise ControllerError("Prior external Reviewer evidence cannot be replaced")
            shutil.rmtree(reviewer_evidence_dir)
        reviewer_evidence_dir.mkdir(parents=True, exist_ok=not administrative)
        check_continuation()

        proj_state = state_mgr._update(
            project_def,
            state_mgr.load(project_def),
            current_attempt=attempt_num,
            active_task_id=task_id,
        )

        temp_test_log = repo_path / ".aipc_cisl_test.log"
        collected_dir = reviewer_evidence_dir / "collected_evidence"
        temporary_owned = False
        check_continuation()
        try:
            with temp_test_log.open("xb" if administrative else "wb") as stream:
                temporary_owned = True
                stream.write(real_log_text.replace("\r\n", "\n").encode("utf-8"))
            collector = EvidenceCollector(
                EvidenceContext(run_id=proj_state.run_id, last_stable_checkpoint=attempt_base_sha)
            )
            evidence_bundle = collector.collect(
                task_req, agent_result, repo_path, collected_dir, native_docker=native_docker
            )
        finally:
            if temporary_owned and temp_test_log.exists():
                temp_test_log.unlink()

        manifest_dir = next(collected_dir.rglob("manifest.json")).parent.resolve()
        pre_id, _ = checkpoint_identity(project_id, phase_id, CheckpointType.PRE_PHASE, None)
        att_id, att_ref = checkpoint_identity(
            project_id, phase_id, CheckpointType.ATTEMPT, attempt_num
        )
        checkpoint = CheckpointMetadata(
            checkpoint_id=att_id,
            checkpoint_type=CheckpointType.ATTEMPT,
            project_id=project_id,
            phase_id=phase_id,
            attempt=attempt_num,
            git_ref=att_ref,
            git_commit=candidate_sha,
            source_branch=(
                external_plan.external_project.source_branch
                if external_plan is not None
                else str(spec.get("source_branch", "main"))
            ),
            parent_checkpoint=pre_id,
            created_at=datetime.now(UTC),
        )
        review_ctx = ReviewContext(
            project=project_def,
            state=proj_state,
            task=task_req,
            agent_result=agent_result,
            evidence=evidence_bundle,
            evidence_root=str(manifest_dir),
            checkpoint=checkpoint,
            phase_stage=PhaseReviewStage.AWAITING_REVIEW,
            required_review_evidence=("git_diff", "test_log") if external_plan is not None else (),
            rules=tuple(
                CriterionRule(criterion_id=policy.criterion_id, kind="native_docker", docker=policy)
                for policy in docker_criteria
            )
            or (
                CriterionRule(
                    criterion_id=next(phase for phase in project_def.phases if phase.id == phase_id)
                    .acceptance_criteria[0]
                    .id,
                    kind="tests",
                    minimum_passed=1,
                ),
            ),
        )

        # 6. Fresh, isolated, read-only Reviewer Gate
        from aipc.review.llm.models import _approved_reviewer_deadline

        with _approved_reviewer_deadline(reviewer_seconds):
            gate_cfg = SubscriptionReviewerGateConfig(
                operating_profile="subscription_only",
                candidate_worktree=str(repo_path),
                evidence_output_dir=str(reviewer_evidence_dir.resolve()),
                independence_policy=independence_policy,  # type: ignore[arg-type]
                high_risk_change=False,
                require_cross_provider_for_high_risk=False,
                require_deterministic_objective_check=True,
                reviewer_authority="aipc-native-fresh-readonly-reviewer",
                timeout_seconds=reviewer_seconds,
                max_prompt_bytes=131072,
                max_output_bytes=65536,
                # One transport call per external attempt. Admission has already bounded
                # the total number of attempts by the signed review allowance.
                max_provider_invocations=1 if external_plan is not None else None,
                allow_api_key_fallback=False,
            )
            reviewer_gate = IndependentSubscriptionReviewerGate(
                config=gate_cfg,
                role_registry=reviewer_registry,
                transport_factory=reviewer_transport_factory
                or (
                    qualified_reviewer_transport_factory(
                        rev_report,
                        policy=identity,
                        **({"before_launch": check_continuation} if administrative else {}),
                    )
                    if identity
                    else qualified_reviewer_transport_factory(rev_report)
                ),
                exclusive_receipt_creation=external_plan is not None,
                durable_attempt_audit=True,
            )
            if external_plan is not None:
                # Recheck current grant and registration before spending a review slot.
                queue.load()
                if _git_clean_run(repo_path, "rev-parse", "HEAD") != candidate_sha:
                    raise ControllerError(
                        "External review Candidate no longer matches verified work"
                    )
                check_continuation()
                contributors.update(receipt.contributing_sessions)
                contributors.add(receipt.session_id)
            gate_decision = reviewer_gate.evaluate(
                review_ctx,
                expected_candidate_sha=candidate_sha,
                worker_agent_id=worker_agent_name,
                worker_provider_family=worker_family,
                worker_session_id=receipt.session_id,
                additional_excluded_sessions=tuple(sorted(contributors - {receipt.session_id})),
                require_reported_model=external_plan is not None and identity is None,
                inherited_chat_history=False,
                read_only_sandbox=True,
                explicit_binding_id=reviewer_binding_id,
            )
        for event, count in reviewer_gate.invocation_counts.items():
            reviewer_accounting[event] += count
        if external_plan is not None:
            verify_external_checkout(external_plan, candidate_sha)

        # 7. Record Queue outcome and handle PASS / bounded REVISE / terminal blocker
        review_verdict = (
            gate_decision.review_result.verdict.value
            if gate_decision.review_result is not None
            else "BLOCKED"
        )
        raw_gate = str(gate_decision.gate_outcome)
        queue_gate_verdict = (
            raw_gate
            if raw_gate in ("PASS", "REVISE", "REVISE_REQUIRED", "BLOCKED", "ERROR", "DEFERRED")
            else "BLOCKED"
        )
        last_review_id = (
            gate_decision.review_result.review_id
            if gate_decision.review_result is not None
            else f"rev-{task_id}-att-{attempt_num:02d}"
        )
        is_budget_exhausted = raw_gate == "REVISE" and attempt_num >= max_outer_attempts
        if external_limits is not None and raw_gate == "REVISE":
            counters = ledger.load(loaded_policy=loaded_policy, trust_context=policy_ctx)
            is_budget_exhausted = is_budget_exhausted or (
                counters.milestone_worker_invocations_consumed
                >= external_limits.aggregate_worker_invocations
            )
            if is_budget_exhausted:
                queue_gate_verdict = "BLOCKED"
        failure_reason = (
            None
            if raw_gate == "PASS"
            else ("REVIEW_REVISE_BUDGET_EXHAUSTED" if is_budget_exhausted else raw_gate)
        )
        if external_plan is not None and raw_gate == "PASS":
            from aipc.controller.review_recovery import _write_settlement

            check_continuation()
            _write_settlement(
                *_external_completion_authority(
                    auth_ctx,
                    grant,
                    phase_id,
                    task_id,
                    dispatch_entry.active_attempt_id,
                    candidate_sha,
                    last_review_id,
                )
            )
        check_continuation()
        updated_task = queue.record_attempt_outcome(
            task_id,
            candidate_sha=candidate_sha,
            checkpoint_id=checkpoint.checkpoint_id,
            evidence_root=str(manifest_dir),
            review_id=last_review_id,
            review_verdict=review_verdict,
            gate_verdict=queue_gate_verdict,
            failure_reason=failure_reason,
        )

        # If actionable REVIEW REVISE and outer correction budget remains, loop cleanly
        if (
            raw_gate == "REVISE"
            and not is_budget_exhausted
            and attempt_num < max_outer_attempts
            and updated_task.status == QueuedTaskStatus.REPAIR_REQUIRED
        ):
            required_fixes = (
                list(gate_decision.review_result.required_fixes)
                if gate_decision.review_result is not None
                else ["Address Reviewer REVISE findings."]
            )
            state_mgr.increment_retry(project_def, RetryKind.PHASE_REVISION)
            continue

        # Terminal outcome: synchronize ProjectState with Queue status
        check_continuation()
        proj_status = _transition_project_terminal(state_mgr, project_def, outcome=raw_gate)
        status_md_path = render_current_status_md(
            layout.project_root,
            queue_path=layout.queue_path,
            budget_ledger_path=layout.budget_ledger_path,
            approvals_dir=layout.audit_dir / "approvals",
            receipts_dir=layout.receipt_dir,
        )
        last_report = {
            "project_id": project_id,
            "task_id": task_id,
            "attempt": attempt_num,
            "base_sha": initial_base_sha,
            "candidate_sha": candidate_sha,
            "worker_provider": receipt.provider_id,
            "worker_model": receipt.model_used,
            "worker_invocations": total_worker_invocations,
            "reviewer_invocations": reviewer_accounting["transport_invocations"],
            "reviewer_accounting": reviewer_accounting,
            "cisl_passes": receipt.inner_passes_attempted,
            "cisl_halt_reason": receipt.inner_halt_reason,
            "reviewer_provider": gate_decision.session_audit.reviewer_provider_id,
            "reviewer_model_requested": gate_decision.session_audit.reviewer_model_id,
            "reviewer_model": (
                gate_decision.review_result.metadata.get("actual_model") or "UNVERIFIED"
                if gate_decision.review_result
                else "UNVERIFIED"
            ),
            "backend_model_verified": False,
            "reviewer_independence_level": gate_decision.session_audit.independence_level,
            "review_verdict": review_verdict,
            "gate_outcome": raw_gate,
            "terminal_blocker": failure_reason,
            "queue_status": updated_task.status.value,
            "project_status": proj_status,
            "gate_receipt_path": str(gate_decision.receipt_path),
            "status_md_path": str(status_md_path),
        }
        break

    return last_report
