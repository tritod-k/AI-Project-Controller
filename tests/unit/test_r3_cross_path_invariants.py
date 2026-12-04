"""R3 consolidated regression & adversarial tests for F1-F4 cross-path invariants."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from tests.integration.test_run_approved_plan_cli import _setup_fixture
from tests.review.conftest import review_case as review_case
from tests.unit.test_b02_subscription_reviewer_gate import b02_ctx as b02_ctx
from tests.unit.test_v141_evidence_controls import _registry, proposal

from aipc.acceptance_checks import criterion_transcript_corroborates_pass
from aipc.controller.repair_budget import (
    DurableRepairBudgetLedger,
    RepairBudgetError,
    load_policy_trust_context,
)
from aipc.project.workspace_git_checkpoint import verify_workspace_git_quiescence
from aipc.review.governance_policy import PolicyTrustContext
from aipc.review.llm.models import LLMReviewerConfig, LLMReviewRawResult
from aipc.review.llm.normalize import normalize
from aipc.review.llm.request import build_request
from aipc.review.llm.subscription_transports import CodexSubscriptionReviewerTransport
from aipc.review.models import CriterionRule
from aipc.review.subscription_reviewer_gate import (
    IndependentSubscriptionReviewerGate,
    SubscriptionReviewerGateConfig,
    build_cli_subscription_reviewer_transport_factory,
)
from aipc.review.trusted_acceptance_harness import (
    TrustedAcceptanceHarnessValidator,
    build_trusted_harness_manifest,
    verify_authenticated_criterion_execution,
)

# ---------------------------------------------------------------------------
# F1: Authenticated criterion evidence & truthful Reviewer citations
# ---------------------------------------------------------------------------


def test_f1_transcript_corroboration_rejects_missing_or_failed_named_node():
    node = "tests/unit/test_sample.py::test_behavior"
    assert criterion_transcript_corroborates_pass(
        f"{node} PASSED [100%]\n1 passed in 0.05s\n", node
    )
    assert not criterion_transcript_corroborates_pass(
        "synthetic isolated criterion transcript", node
    )
    assert not criterion_transcript_corroborates_pass(
        f"{node} FAILED [100%]\n1 failed in 0.05s\n", node
    )
    assert not criterion_transcript_corroborates_pass(
        "tests/unit/test_other.py::test_other PASSED [100%]\n1 passed in 0.05s\n", node
    )


def test_f1_normalize_never_fabricates_citation_for_uncited_objective_pass(b02_ctx):  # noqa: F811
    ctx = b02_ctx.model_copy(
        update={
            "rules": (
                CriterionRule(
                    criterion_id=b02_ctx.project.phases[0].acceptance_criteria[0].id,
                    kind="artifact",
                    target="test_log",
                ),
            )
        }
    )
    cfg = LLMReviewerConfig(
        reviewer_id="rev-f1",
        provider="openai",
        model="gpt-6.2-sol",
        worker_model="gemini-4-hydrogen-medium",
    )
    request = build_request(ctx, cfg)
    uncited = {
        "request_id": request.request_id,
        "verdict": "PASS",
        "criteria": [
            {
                "criterion_id": c.id,
                "status": "PASS",
                "reason": "Looks good.",
                "evidence_ids": [],
                "required_fix": None,
            }
            for c in ctx.project.phases[0].acceptance_criteria
        ],
        "risks": [],
        "blocker": None,
    }
    raw = LLMReviewRawResult(
        request_id=request.request_id,
        provider="openai",
        response_id="01a24164-0994-75a2-b2e8-d7d83732ec03",
        model="gpt-6.2-sol",
        status="completed",
        payload=json.dumps(uncited),
    )
    result = normalize(ctx, request, raw)
    assert result.verdict == "REVISE"
    assert result.next_phase_allowed is False
    assert result.criteria[0].status == "UNVERIFIED"
    assert result.criteria[0].evidence == []


def test_f1_shared_verifier_rejects_forged_tree_and_unauthenticated_record(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "tests" / "acceptance").mkdir(parents=True)
    test_file = repo / "tests" / "acceptance" / "test_ok.py"
    test_file.write_text(
        "def test_ok():\n    items = [1, 2, 3]\n    assert sum(items) == 6\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@e.invalid"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True)
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

    private = tmp_path / "private"
    private.mkdir()
    manifest_file = private / "manifest.json"
    manifest = build_trusted_harness_manifest(
        project_id="proj-f1",
        milestone_id="milestone-c",
        workspace=repo,
        protected_rel_paths=("tests/acceptance/test_ok.py",),
        required_criterion_ids=("AC-1",),
        criterion_test_nodes={"AC-1": ("tests/acceptance/test_ok.py::test_ok",)},
        trusted_manifest_file=manifest_file,
    )
    # 1. Missing authenticated execution record fails closed
    with pytest.raises(ValueError, match="retained authenticated criterion execution record"):
        verify_authenticated_criterion_execution(
            manifest=manifest,
            workspace_root=repo,
            candidate_sha=sha,
            criterion_id="AC-1",
            task_id="task-1",
            phase_id="p1",
            attempt=1,
            expected_node="tests/acceptance/test_ok.py::test_ok",
        )
    # 2. Execute legitimately, then verify positive + adversarial tampering
    receipts = TrustedAcceptanceHarnessValidator().execute_and_record_criteria(
        manifest=manifest,
        workspace=repo,
        candidate_sha=sha,
        phase_id="p1",
        task_id="task-1",
        attempt=1,
    )
    rec, _ = verify_authenticated_criterion_execution(
        manifest=manifest,
        workspace_root=repo,
        candidate_sha=sha,
        criterion_id="AC-1",
        task_id="task-1",
        phase_id="p1",
        attempt=1,
        expected_node="tests/acceptance/test_ok.py::test_ok",
        expected_receipt=receipts[0],
    )
    assert rec.passed is True

    # Tamper retained execution record HMAC -> rejected
    exec_file = next(private.glob("exec_*.json"))
    data = json.loads(exec_file.read_text(encoding="utf-8"))
    data["controller_mac"] = "0" * 64
    exec_file.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="HMAC"):
        verify_authenticated_criterion_execution(
            manifest=manifest,
            workspace_root=repo,
            candidate_sha=sha,
            criterion_id="AC-1",
            task_id="task-1",
            phase_id="p1",
            attempt=1,
            expected_node="tests/acceptance/test_ok.py::test_ok",
        )


# ---------------------------------------------------------------------------
# F2: Native Codex session verification on ordinary external review & pre-launch accounting
# ---------------------------------------------------------------------------


def test_f2_ordinary_external_codex_rejects_synthetic_and_accepts_provider_session(
    b02_ctx,  # noqa: F811
    tmp_path,
):
    ext_ctx = b02_ctx.model_copy(update={"required_review_evidence": ("git_diff", "test_log")})

    # 1. Synthetic / locally generated session ID is rejected fail-closed
    async def synthetic_runner(request, _env, session_id):
        return LLMReviewRawResult(
            request_id=request.request_id,
            provider="openai",
            response_id=session_id,  # locally generated codex-rev-...
            model="gpt-6.2-sol",
            status="completed",
            payload=json.dumps(proposal(request, status="PASS")),
        )

    gate_bad = IndependentSubscriptionReviewerGate(
        config=SubscriptionReviewerGateConfig(
            candidate_worktree=ext_ctx.task.workspace,
            evidence_output_dir=str(tmp_path / "ext-bad"),
            max_provider_invocations=1,
        ),
        role_registry=_registry(),
        transport_factory=lambda _b, cfg: CodexSubscriptionReviewerTransport(
            cfg, runner=synthetic_runner
        ),
    )
    bad_dec = gate_bad.evaluate(ext_ctx, expected_candidate_sha=ext_ctx.checkpoint.git_commit)
    assert bad_dec.gate_outcome == "BLOCKED"
    assert bad_dec.session_audit.rejection_code == "SHARED_SESSION_REJECTED"

    # 2. Provider-observed UUID session is accepted and adopted into session_audit
    real_uuid = "01a24164-0994-75a2-b2e8-d7d83732ec03"

    async def real_runner(request, _env, _session_id):
        return LLMReviewRawResult(
            request_id=request.request_id,
            provider="openai",
            response_id=real_uuid,
            model="gpt-6.2-sol",
            status="completed",
            payload=json.dumps(proposal(request, status="PASS")),
        )

    gate_ok = IndependentSubscriptionReviewerGate(
        config=SubscriptionReviewerGateConfig(
            candidate_worktree=ext_ctx.task.workspace,
            evidence_output_dir=str(tmp_path / "ext-ok"),
            max_provider_invocations=1,
        ),
        role_registry=_registry(),
        transport_factory=lambda _b, cfg: CodexSubscriptionReviewerTransport(
            cfg, runner=real_runner
        ),
    )
    ok_dec = gate_ok.evaluate(ext_ctx, expected_candidate_sha=ext_ctx.checkpoint.git_commit)
    assert ok_dec.gate_outcome == "PASS"
    assert ok_dec.session_audit.reviewer_session_id == real_uuid


def test_f2_pre_launch_failure_distinguished_from_confirmed_launch(b02_ctx, tmp_path):  # noqa: F811
    launched = []

    async def never_called(*_args):
        launched.append(True)
        return 0, "", ""

    # Force exe_path missing by passing codex_executable=None and overriding shutil.which
    gate = IndependentSubscriptionReviewerGate(
        config=SubscriptionReviewerGateConfig(
            candidate_worktree=b02_ctx.task.workspace,
            evidence_output_dir=str(tmp_path / "prelaunch"),
            max_provider_invocations=1,
        ),
        role_registry=_registry(),
        transport_factory=build_cli_subscription_reviewer_transport_factory(
            subprocess_exec=never_called,
            codex_executable=None,
            require_codex_session=True,
        ),
    )
    # Simulate missing codex CLI on PATH
    import aipc.review.subscription_reviewer_gate as srg

    orig_which = srg.shutil.which
    srg.shutil.which = lambda _name: None
    try:
        dec = gate.evaluate(b02_ctx, expected_candidate_sha=b02_ctx.checkpoint.git_commit)
    finally:
        srg.shutil.which = orig_which
    assert dec.gate_outcome != "PASS"
    assert launched == []
    assert gate.invocation_counts["durable_call_intents"] == 1
    assert gate.invocation_counts["pre_launch_failures"] == 1
    assert gate.invocation_counts["confirmed_process_launches"] == 0
    assert gate.invocation_counts["transport_invocations"] == 0
    assert gate.invocation_counts["received_provider_responses"] == 0


# ---------------------------------------------------------------------------
# F3: External Ledger mutation authentication
# ---------------------------------------------------------------------------


def test_f3_external_ledger_rejects_unauthenticated_finalize_and_release(tmp_path):
    spec_path, repo, _projects_root = _setup_fixture(
        tmp_path, external_identity=("ext-proj", "ext-m1", "phase-s0", "ext-task-01")
    )
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    p_ctx = PolicyTrustContext.model_validate(spec["policy_trust_context"])
    loaded_pol = load_policy_trust_context(p_ctx)
    base_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    from aipc.controller.milestone_authorization import load_and_verify_milestone_authorization
    from aipc.controller.task_queue import PersistentTaskQueue

    grant = load_and_verify_milestone_authorization(p_ctx.milestone_trust_context)
    assert grant.external_plan is not None
    ledger_path = grant.external_plan.state_dir / "repair_budget_ledger.json"
    queue_path = grant.external_plan.state_dir / "canonical_queue.json"
    ledger = DurableRepairBudgetLedger(ledger_path)
    if not ledger_path.exists():
        ledger.initialize(
            loaded_policy=loaded_pol,
            registered_roots=(spec["task_id"],),
            trust_context=p_ctx,
        )
    queue = PersistentTaskQueue(
        queue_path,
        repair_budget_path=ledger_path,
        policy_trust_context=p_ctx,
        milestone_trust_context=p_ctx.milestone_trust_context,
    )
    res, dispatch_entry = queue.reserve_and_begin_dispatch(
        spec["task_id"],
        ledger=ledger,
        worker_id="worker-1",
        provider="gemini-antigravity",
        operation_id="op-f3-1",
        candidate_sha=base_sha,
        route="INITIAL_WORKER_DISPATCH",
        target_paths=("src/app.py", "tests/test_app.py"),
    )
    inv_dec = ledger.reserve_worker_invocation(
        event_id=f"cisl-inv-{spec['task_id']}-att-01-pass-00",
        task_id=spec["task_id"],
        outer_attempt=1,
        inner_pass_index=0,
        candidate_sha=base_sha,
        target_paths=("src/app.py", "tests/test_app.py"),
        loaded_policy=loaded_pol,
        trust_context=p_ctx,
    )
    assert inv_dec.reservation is not None
    inv_res = inv_dec.reservation
    before_bytes = ledger_path.read_bytes()

    # Unauthenticated finalize, release, consume_worker_invocation, and
    # mark_worker_invocation_interrupted MUST fail closed and preserve exact Ledger bytes.
    with pytest.raises(RepairBudgetError, match="External Ledger requires signed policy"):
        ledger.finalize_attempt_budget(
            reservation_id=res.reservation_id,
            attempt_id=dispatch_entry.active_attempt_id,
        )
    assert ledger_path.read_bytes() == before_bytes

    with pytest.raises(RepairBudgetError, match="External Ledger requires signed policy"):
        ledger.release_attempt_budget(
            reservation_id=res.reservation_id,
            reason="unauthorized_attempt",
        )
    assert ledger_path.read_bytes() == before_bytes

    with pytest.raises(RepairBudgetError, match="External Ledger requires signed policy"):
        ledger.consume_worker_invocation(
            reservation_id=inv_res.reservation_id,
            attempt_id=dispatch_entry.active_attempt_id,
            worker_id="worker-1",
            provider="gemini-antigravity",
        )
    assert ledger_path.read_bytes() == before_bytes

    with pytest.raises(RepairBudgetError, match="External Ledger requires signed policy"):
        ledger.mark_worker_invocation_interrupted(
            reservation_id=inv_res.reservation_id,
            attempt_id=dispatch_entry.active_attempt_id,
            worker_id="worker-1",
            provider="gemini-antigravity",
        )
    assert ledger_path.read_bytes() == before_bytes

    # Authenticated finalize succeeds
    consumed = ledger.finalize_attempt_budget(
        reservation_id=res.reservation_id,
        attempt_id=dispatch_entry.active_attempt_id,
        loaded_policy=loaded_pol,
        trust_context=p_ctx,
    )
    assert consumed.status == "CONSUMED"


def test_f3_production_ledger_cannot_bypass_shared_auth_guard_and_preserves_legacy(
    tmp_path, monkeypatch
):
    import aipc.controller.repair_budget as rb
    from aipc.acceptance_checks import external_ledger_mutation_authorized
    from aipc.controller.milestone_authorization import load_and_verify_milestone_authorization
    from aipc.controller.task_queue import PersistentTaskQueue

    spec_path, repo, _projects_root = _setup_fixture(
        tmp_path, external_identity=("ext-proj", "ext-m1", "phase-s0", "ext-task-01")
    )
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    p_ctx = PolicyTrustContext.model_validate(spec["policy_trust_context"])
    loaded_pol = load_policy_trust_context(p_ctx)
    base_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    grant = load_and_verify_milestone_authorization(p_ctx.milestone_trust_context)
    assert grant.external_plan is not None
    ledger_path = grant.external_plan.state_dir / "repair_budget_ledger.json"
    queue_path = grant.external_plan.state_dir / "canonical_queue.json"
    ledger = DurableRepairBudgetLedger(ledger_path)
    if not ledger_path.exists():
        ledger.initialize(
            loaded_policy=loaded_pol, registered_roots=(spec["task_id"],), trust_context=p_ctx
        )
    queue = PersistentTaskQueue(
        queue_path,
        repair_budget_path=ledger_path,
        policy_trust_context=p_ctx,
        milestone_trust_context=p_ctx.milestone_trust_context,
    )
    res, dispatch_entry = queue.reserve_and_begin_dispatch(
        spec["task_id"],
        ledger=ledger,
        worker_id="worker-1",
        provider="gemini-antigravity",
        operation_id="op-f3-guard",
        candidate_sha=base_sha,
        route="INITIAL_WORKER_DISPATCH",
        target_paths=("src/app.py", "tests/test_app.py"),
    )
    inv_res = ledger.reserve_worker_invocation(
        event_id=f"cisl-inv-{spec['task_id']}-att-01-pass-00",
        task_id=spec["task_id"],
        outer_attempt=1,
        inner_pass_index=0,
        candidate_sha=base_sha,
        target_paths=("src/app.py", "tests/test_app.py"),
        loaded_policy=loaded_pol,
        trust_context=p_ctx,
    ).reservation
    assert inv_res is not None
    before_bytes = ledger_path.read_bytes()
    before_counters = ledger.load(trust_context=p_ctx).milestone_worker_invocations_consumed

    # Spy on production guard: every mutation path MUST invoke it; denial preserves bytes/counters
    guard_calls: list[dict] = []

    def spy_guard(**kwargs):
        guard_calls.append(kwargs)
        return external_ledger_mutation_authorized(**kwargs)

    monkeypatch.setattr(rb, "external_ledger_mutation_authorized", spy_guard)

    # Mismatched authority (different policy_sha256) rejected across all 4 mutation methods
    wrong_pol = loaded_pol.model_copy(update={"policy_sha256": "f" * 64})
    for fn in (
        lambda: ledger.finalize_attempt_budget(
            reservation_id=res.reservation_id,
            attempt_id=dispatch_entry.active_attempt_id,
            loaded_policy=wrong_pol,
            trust_context=p_ctx,
        ),
        lambda: ledger.release_attempt_budget(
            reservation_id=res.reservation_id,
            reason="wrong_policy",
            loaded_policy=wrong_pol,
            trust_context=p_ctx,
        ),
        lambda: ledger.consume_worker_invocation(
            reservation_id=inv_res.reservation_id,
            attempt_id=dispatch_entry.active_attempt_id,
            worker_id="worker-1",
            provider="gemini-antigravity",
            loaded_policy=wrong_pol,
            trust_context=p_ctx,
        ),
        lambda: ledger.mark_worker_invocation_interrupted(
            reservation_id=inv_res.reservation_id,
            attempt_id=dispatch_entry.active_attempt_id,
            worker_id="worker-1",
            provider="gemini-antigravity",
            loaded_policy=wrong_pol,
            trust_context=p_ctx,
        ),
    ):
        with pytest.raises(RepairBudgetError, match="External Ledger policy trust mismatch"):
            fn()
        assert ledger_path.read_bytes() == before_bytes
        assert (
            ledger.load(trust_context=p_ctx).milestone_worker_invocations_consumed
            == before_counters
        )

    # Guard cannot be bypassed: forcing ValueError blocks authenticated call and preserves bytes
    monkeypatch.setattr(
        rb,
        "external_ledger_mutation_authorized",
        lambda **kw: (_ for _ in ()).throw(ValueError("guard-enforced-stop")),
    )
    with pytest.raises(RepairBudgetError, match="guard-enforced-stop"):
        ledger.consume_worker_invocation(
            reservation_id=inv_res.reservation_id,
            attempt_id=dispatch_entry.active_attempt_id,
            worker_id="worker-1",
            provider="gemini-antigravity",
            loaded_policy=loaded_pol,
            trust_context=p_ctx,
        )
    assert ledger_path.read_bytes() == before_bytes

    # Restore spy and confirm valid authenticated consume_worker_invocation + release_attempt_budget
    # pass through the guard with both state-level and reservation-level checks
    monkeypatch.setattr(rb, "external_ledger_mutation_authorized", spy_guard)
    guard_calls.clear()
    consumed_inv = ledger.consume_worker_invocation(
        reservation_id=inv_res.reservation_id,
        attempt_id=dispatch_entry.active_attempt_id,
        worker_id="worker-1",
        provider="gemini-antigravity",
        loaded_policy=loaded_pol,
        trust_context=p_ctx,
    )
    assert consumed_inv.status == "CONSUMED"
    assert any(c.get("reservation") is not None for c in guard_calls)
    released = ledger.release_attempt_budget(
        reservation_id=res.reservation_id,
        reason="authorized_cleanup",
        loaded_policy=loaded_pol,
        trust_context=p_ctx,
    )
    assert released.status == "RELEASED"
    # Legacy milestone compatibility remains intact without external trust context
    assert external_ledger_mutation_authorized(
        state_milestone_id="milestone-c6", trust_context_present=False
    )


# ---------------------------------------------------------------------------
# F4: FINAL-04 terminal lifecycle quiescence vs valid pause between phases
# ---------------------------------------------------------------------------


def _init_minimal_final04_workspace(
    ws: Path, project_id: str, phases: list[str], state_payload: dict
) -> Path:
    ws.mkdir(parents=True, exist_ok=True)
    (ws / ".gitignore").write_text(
        "stable_c/\nworktrees/\nlogs/\n*.lock\n*.key\n.env*\n", encoding="utf-8"
    )
    (ws / ".gitattributes").write_text("* text=auto eol=lf\n", encoding="utf-8")
    proj = ws / "projects" / project_id
    state_dir = proj / "runtime" / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    phase_yaml = "\n".join(
        f"  - id: {pid}\n    name: Phase {pid}\n    objective: Obj {pid}\n"
        f"    acceptance_criteria:\n      - id: AC-{pid}\n"
        f"        statement: Pass {pid}\n        required: true"
        for pid in phases
    )
    (proj / "PROJECT.yaml").write_text(
        f"schema_version: '1.0'\nproject:\n  id: {project_id}\n  name: {project_id}\n"
        f"  workspace: {ws.as_posix()}\ncontroller:\n  max_phase_retries: 1\n"
        f"agents:\n  planner: codex\n  worker: antigravity\n  reviewer: codex\n"
        f"phases:\n{phase_yaml}\n",
        encoding="utf-8",
    )
    state_file = state_dir / "project_state.json"
    state_file.write_text(json.dumps(state_payload, indent=2) + "\n", encoding="utf-8")
    subprocess.run(["git", "init"], cwd=ws, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@e.invalid"], cwd=ws, check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=ws, check=True)
    subprocess.run(["git", "add", "."], cwd=ws, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=ws, check=True, capture_output=True)
    return state_file


def test_f4_final04_rejects_interrupted_terminal_completion_and_allows_inter_phase_pause(tmp_path):
    # 1. Interrupted after final phase completed while status is still RUNNING -> FAIL
    ws_interrupted = tmp_path / "ws_interrupted"
    state_file = _init_minimal_final04_workspace(
        ws_interrupted,
        "proj-term",
        ["p1", "p2"],
        {
            "schema_version": "1.0",
            "project_id": "proj-term",
            "run_id": "run-1",
            "status": "RUNNING",
            "current_phase": None,
            "completed_phases": ["p1", "p2"],
        },
    )
    before = state_file.read_bytes()
    report = verify_workspace_git_quiescence(ws_interrupted)
    assert not report.passed
    assert any("Pending terminal project completion reconciliation" in v for v in report.violations)
    assert state_file.read_bytes() == before  # strictly read-only

    # 2. Valid pause between phases (p1 done, p2 pending, current_phase=None) -> PASS
    ws_paused = tmp_path / "ws_paused"
    _init_minimal_final04_workspace(
        ws_paused,
        "proj-pause",
        ["p1", "p2"],
        {
            "schema_version": "1.0",
            "project_id": "proj-pause",
            "run_id": "run-2",
            "status": "RUNNING",
            "current_phase": None,
            "completed_phases": ["p1"],
        },
    )
    report_pause = verify_workspace_git_quiescence(ws_paused)
    assert report_pause.passed, report_pause.violations

    # 3. Inconsistent COMPLETED with incomplete phases -> FAIL
    ws_bad_done = tmp_path / "ws_bad_done"
    _init_minimal_final04_workspace(
        ws_bad_done,
        "proj-bad",
        ["p1", "p2"],
        {
            "schema_version": "1.0",
            "project_id": "proj-bad",
            "run_id": "run-3",
            "status": "COMPLETED",
            "current_phase": None,
            "completed_phases": ["p1"],
        },
    )
    report_bad = verify_workspace_git_quiescence(ws_bad_done)
    assert not report_bad.passed
    assert any(
        "status is COMPLETED before all required phases completed" in v
        for v in report_bad.violations
    )
