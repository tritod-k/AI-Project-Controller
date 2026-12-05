"""R4 production-path regression tests for R4-01, R4-02, and R4-03."""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from tests.review.conftest import review_case as review_case
from tests.unit.test_b02_subscription_reviewer_gate import b02_ctx as b02_ctx
from tests.unit.test_v141_evidence_controls import _registry

from aipc.agents.role_registry import RoleModelBinding
from aipc.controller.errors import ControllerError
from aipc.controller.milestone_authorization import ExternalProjectBinding, ExternalProjectPlan
from aipc.controller.plan_runner import verify_external_checkout
from aipc.controller.review_recovery import (
    ReviewRecoveryApproval,
    ReviewRecoveryTrust,
    _active,
    _received_recovery_session,
    _recovery_result,
    read_recovery_approval,
    sign_review_recovery,
)
from aipc.evidence.models import DockerCriterion
from aipc.evidence.native_verification import sha256
from aipc.project.state_models import ProjectStatus
from aipc.review.context import digest
from aipc.review.llm.errors import LLMReviewError
from aipc.review.llm.models import LLMReviewerConfig
from aipc.review.llm.reviewer import IndependentLLMReviewer
from aipc.review.llm.subscription_transports import (
    AntigravitySubscriptionReviewerTransport,
    SubscriptionReviewerConfig,
)
from aipc.review.subscription_reviewer_gate import (
    IndependentSubscriptionReviewerGate,
    SubscriptionReviewerGateConfig,
    _run_sanitized_subprocess_exec,
    build_cli_subscription_reviewer_transport_factory,
)


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(repo), *args], text=True, stderr=subprocess.PIPE
    ).strip()


def _init_repo(repo: Path, branch: str = "main") -> tuple[Path, str]:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", branch)
    _git(repo, "config", "core.autocrlf", "false")
    _git(repo, "config", "user.email", "r4@example.invalid")
    _git(repo, "config", "user.name", "R4")
    (repo / "tracked.txt").write_bytes(b"clean\n")
    _git(repo, "add", "tracked.txt")
    _git(repo, "commit", "-m", "init")
    return Path(_git(repo, "rev-parse", "--show-toplevel")), _git(repo, "rev-parse", "HEAD")


def _codex_jsonl(
    thread_id: str, request_id: str, verdict: str, criteria_ids: tuple[str, ...]
) -> str:
    prop = {
        "request_id": request_id,
        "verdict": verdict,
        "criteria": [
            {
                "criterion_id": cid,
                "status": "PASS" if verdict == "PASS" else "FAIL",
                "reason": f"Verdict {verdict}",
                "evidence_ids": ["git_diff", "test_log"],
                "required_fix": None if verdict == "PASS" else "Fix",
            }
            for cid in criteria_ids
        ],
        "risks": [] if verdict == "PASS" else ["R4 finding"],
        "blocker": "Blocked" if verdict == "BLOCKED" else None,
    }
    return "\n".join(
        [
            json.dumps({"type": "thread.started", "thread_id": thread_id}),
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {"type": "agent_message", "text": json.dumps(prop)},
                }
            ),
            json.dumps({"type": "turn.completed"}),
        ]
    )


def _sub_cfg(
    sha: str, workspace: Path, *, provider: str, auth_mode: str, model: str
) -> SubscriptionReviewerConfig:
    return SubscriptionReviewerConfig(
        llm_config=LLMReviewerConfig(
            reviewer_id=f"rev-{provider}",
            provider=provider,
            model=model,
            timeout_seconds=10.0,
            schema_retries=0,
        ),
        auth_mode=auth_mode,
        independence_policy="allow_isolated_same_provider_fallback",
        expected_candidate_sha=sha,
        candidate_workspace=str(workspace),
        worker_session_ids=("worker-sess-01",),
    )


def test_r4_01_real_subprocess_spawn_failure_and_success_and_timeout(b02_ctx, tmp_path):  # noqa: F811
    sha = b02_ctx.checkpoint.git_commit
    ws = Path(b02_ctx.task.workspace)
    binding = RoleModelBinding(
        binding_id="rev-codex",
        role="reviewer",
        provider_id="codex",
        provider_family="openai_codex",
        model_id="codex-subscription-default",
        model_tier="review_strict",
        execution_mode="reviewer",
        auth_mode="codex_subscription",
    )
    cfg = _sub_cfg(
        sha,
        ws,
        provider="openai",
        auth_mode="codex_subscription",
        model="codex-subscription-default",
    )

    # 1. Real OS spawn failure via actual _run_sanitized_subprocess_exec
    counts_fail: dict[str, int] = {}
    tr_fail = build_cli_subscription_reviewer_transport_factory(
        subprocess_exec=_run_sanitized_subprocess_exec,
        codex_executable=tmp_path / "nonexistent-codex-binary-r4.exe",
        require_codex_session=True,
    )(binding, cfg)
    res_fail = asyncio.run(
        IndependentLLMReviewer(
            cfg.llm_config, tr_fail, audit_root=tmp_path / "aud_fail", invocation_counts=counts_fail
        ).review_async(b02_ctx)
    )
    assert res_fail.verdict == "ERROR"
    assert counts_fail.get("durable_call_intents") == 1
    assert counts_fail.get("confirmed_process_launches", 0) == 0
    assert counts_fail.get("pre_launch_failures") == 1
    assert res_fail.metadata["launch_confirmed"] is False
    assert res_fail.metadata["pre_launch_failure"] is True

    # 2. Real child process creation via _run_sanitized_subprocess_exec
    launched: list[int] = []
    rc, out, _ = asyncio.run(
        _run_sanitized_subprocess_exec(
            [sys.executable, "-c", "print('ok')"],
            ws,
            {"PATH": ""},
            None,
            10.0,
            on_launch=lambda: launched.append(1),
        )
    )
    assert rc == 0 and out.strip() == "ok" and launched == [1]

    # 3. Post-launch timeout: 1 confirmed launch, 0 pre-launch failures, 0 received
    async def post_launch_timeout(argv, cwd, env, stdin_text, timeout, *, on_launch=None):
        if on_launch is not None:
            on_launch()
            on_launch()
        raise LLMReviewError("timeout")

    counts_to: dict[str, int] = {}
    tr_to = build_cli_subscription_reviewer_transport_factory(
        subprocess_exec=post_launch_timeout,
        codex_executable=tmp_path / "fake-codex",
        require_codex_session=True,
    )(binding, cfg)
    res_to = asyncio.run(
        IndependentLLMReviewer(
            cfg.llm_config, tr_to, audit_root=tmp_path / "aud_to", invocation_counts=counts_to
        ).review_async(b02_ctx)
    )
    assert res_to.verdict == "ERROR"
    assert counts_to.get("confirmed_process_launches") == 1
    assert counts_to.get("pre_launch_failures", 0) == 0
    assert counts_to.get("received_provider_responses", 0) == 0
    assert res_to.metadata["launch_confirmed"] is True
    assert res_to.metadata["pre_launch_failure"] is False


def test_r4_01_antigravity_and_non_hook_transport_semantics(b02_ctx, tmp_path):  # noqa: F811
    sha = b02_ctx.checkpoint.git_commit
    ws = Path(b02_ctx.task.workspace)
    agy_cfg = _sub_cfg(
        sha,
        ws,
        provider="gemini",
        auth_mode="antigravity_subscription",
        model="gemini-4-hydrogen-medium",
    )
    # 1. Antigravity _run_live_agy_plan missing executable -> 0 launches, 1 pre-launch failure
    counts_agy: dict[str, int] = {}
    tr_agy = AntigravitySubscriptionReviewerTransport(
        agy_cfg, executable=tmp_path / "missing-agy.exe"
    )
    res_agy = asyncio.run(
        IndependentLLMReviewer(
            agy_cfg.llm_config,
            tr_agy,
            audit_root=tmp_path / "agy_miss",
            invocation_counts=counts_agy,
        ).review_async(b02_ctx)
    )
    assert res_agy.verdict == "ERROR"
    assert counts_agy.get("confirmed_process_launches", 0) == 0
    assert counts_agy.get("pre_launch_failures") == 1

    # 2. Non-subprocess transport (no _launch_observer) must not invent confirmed launches
    class _HttpLikeTransport:
        async def review(self, request):
            raise LLMReviewError("timeout")

    counts_http: dict[str, int] = {}
    res_http = asyncio.run(
        IndependentLLMReviewer(
            agy_cfg.llm_config,
            _HttpLikeTransport(),
            audit_root=tmp_path / "http",
            invocation_counts=counts_http,
        ).review_async(b02_ctx)
    )
    assert res_http.verdict == "ERROR"
    assert counts_http.get("confirmed_process_launches", 0) == 0
    assert res_http.metadata["launch_confirmed"] is False


@pytest.mark.parametrize(
    ("malformed", "replay_received"), [(False, False), (True, False), (True, True)]
)
def test_r4_02_blocked_recovery_settlement_and_identity_rejections(
    b02_ctx,
    tmp_path,
    malformed,
    replay_received,
    monkeypatch,  # noqa: F811
):
    sha = b02_ctx.checkpoint.git_commit
    ws = Path(b02_ctx.task.workspace)
    cids = tuple(c.id for c in b02_ctx.project.phases[0].acceptance_criteria)
    approval_id = "rec-r4-blocked"
    ctx = b02_ctx.model_copy(
        update={
            "recovery_approval_id": approval_id,
            "state": b02_ctx.state.model_copy(update={"status": ProjectStatus.FAILED}),
        }
    )
    output = tmp_path / "rec_out"
    output.mkdir()
    claim_path = output / "call-intent.json"
    priv = tmp_path / "priv"
    priv.mkdir()
    ctrl_claim = priv / "claim.json"
    settlement_path = priv / "settled.json"
    key = b"r4-settlement-key"
    provider_uuid = "01a2437d-d9ad-76d0-b265-05240e47d86e"
    calls = 0

    async def blocked_exec(argv, cwd, env, stdin_text, timeout, *, on_launch=None):
        nonlocal calls
        calls += 1
        if on_launch is not None:
            on_launch()
        req_id = re.search(r'"review_request_id"\s*:\s*"([0-9a-f]{64})"', stdin_text).group(1)
        return 0, _codex_jsonl(provider_uuid, req_id, "BLOCKED", () if malformed else cids), ""

    gate = IndependentSubscriptionReviewerGate(
        config=SubscriptionReviewerGateConfig(
            candidate_worktree=str(ws),
            evidence_output_dir=str(output),
            independence_policy="cross_provider_required",
            max_provider_invocations=1,
            reviewer_authority="aipc-authenticated-review-recovery",
            max_prompt_bytes=131072,
        ),
        role_registry=_registry(),
        transport_factory=build_cli_subscription_reviewer_transport_factory(
            subprocess_exec=blocked_exec,
            codex_executable=tmp_path / "fake-codex",
            require_codex_session=True,
        ),
        exclusive_receipt_creation=True,
    )
    approval = SimpleNamespace(
        approval_id=approval_id,
        project_id=ctx.task.project_id,
        phase_id=ctx.task.phase_id,
        task_id=ctx.task.task_id,
        attempt=ctx.task.attempt,
        candidate_sha=sha,
        context_sha256=digest(ctx),
        reviewer_binding_id="reviewer-codex-strict",
    )
    prior = SimpleNamespace(
        session_audit=SimpleNamespace(
            reviewer_session_id="prior-rev-sess",
            worker_session_id="worker-sess-01",
            planner_session_id=None,
            worker_agent_id=ctx.agent_result.agent_id,
            worker_provider_family="google_antigravity",
        ),
        review_result=SimpleNamespace(verdict="REVISE"),
    )
    tok = _active.set((approval, claim_path, ctrl_claim))

    def evaluate():
        return gate.evaluate(
            ctx,
            expected_candidate_sha=sha,
            worker_agent_id=ctx.agent_result.agent_id,
            worker_provider_family="google_antigravity",
            worker_session_id="worker-sess-01",
            additional_excluded_sessions=("prior-rev-sess",),
            proposed_reviewer_session_id="r5-recovery-correlation",
            read_only_sandbox=True,
            explicit_binding_id="reviewer-codex-strict",
        )

    class InterruptedAfterReceipt(BaseException):
        pass

    try:
        if replay_received:
            from aipc.review.llm.store import ReviewStore

            received = ReviewStore.received

            def persist_and_interrupt(self, *args, **kwargs):
                received(self, *args, **kwargs)
                raise InterruptedAfterReceipt

            with monkeypatch.context() as patch:
                patch.setattr(ReviewStore, "received", persist_and_interrupt)
                with pytest.raises(InterruptedAfterReceipt):
                    evaluate()
            assert (
                _received_recovery_session(output, approval, claim_path, ctrl_claim)
                == "r5-recovery-correlation"
            )
        dec = evaluate()
    finally:
        _active.reset(tok)

    assert calls == 1 and dec.gate_outcome == "BLOCKED"
    assert dec.session_audit.reviewer_session_id == provider_uuid
    assert malformed or (
        dec.phase_gate_decision is not None and dec.phase_gate_decision.next_phase_allowed is False
    )
    assert not dec.review_result.next_phase_allowed
    settled = _recovery_result(
        output, approval, prior, ctx, settlement_path, key, "a" * 64, ctrl_claim, live_decision=dec
    )
    assert settled["gate_outcome"] == "BLOCKED"
    assert settled["durable_call_claims"] == settled["received_provider_responses"] == 1
    assert settled["completed_provider_responses"] == 1
    assert settled["confirmed_process_launches"] == 1
    assert settled["ambiguous_or_interrupted_outcomes"] == 0
    assert (
        _recovery_result(
            output,
            approval,
            prior,
            ctx,
            settlement_path,
            key,
            "a" * 64,
            ctrl_claim,
            live_decision=None,
        )
        == settled
    )
    assert calls == 1

    # Excluded provider session on BLOCKED must be rejected
    out_ex = tmp_path / "rec_ex"
    out_ex.mkdir()

    async def excluded_exec(argv, cwd, env, stdin_text, timeout, *, on_launch=None):
        if on_launch is not None:
            on_launch()
        req_id = re.search(r'"review_request_id"\s*:\s*"([0-9a-f]{64})"', stdin_text).group(1)
        return 0, _codex_jsonl("01a2437d-d9ad-76d0-b265-05240e47d86f", req_id, "BLOCKED", cids), ""

    gate_ex = IndependentSubscriptionReviewerGate(
        config=SubscriptionReviewerGateConfig(
            candidate_worktree=str(ws),
            evidence_output_dir=str(out_ex),
            independence_policy="cross_provider_required",
            max_provider_invocations=1,
            reviewer_authority="aipc-authenticated-review-recovery",
            max_prompt_bytes=131072,
        ),
        role_registry=_registry(),
        transport_factory=build_cli_subscription_reviewer_transport_factory(
            subprocess_exec=excluded_exec,
            codex_executable=tmp_path / "fake-codex",
            require_codex_session=True,
        ),
        exclusive_receipt_creation=True,
    )
    tok2 = _active.set((approval, out_ex / "call-intent.json", priv / "claim2.json"))
    try:
        dec_ex = gate_ex.evaluate(
            ctx,
            expected_candidate_sha=sha,
            worker_agent_id=ctx.agent_result.agent_id,
            worker_provider_family="google_antigravity",
            worker_session_id="worker-sess-01",
            additional_excluded_sessions=("01a2437d-d9ad-76d0-b265-05240e47d86f",),
            read_only_sandbox=True,
            explicit_binding_id="reviewer-codex-strict",
        )
    finally:
        _active.reset(tok2)
    assert dec_ex.gate_outcome == "BLOCKED"
    assert dec_ex.review_result.metadata.get("error_code") == "response_identity"
    assert dec_ex.review_result.metadata.get("response_id") is None
    assert dec_ex.session_audit.reviewer_session_id != "01a2437d-d9ad-76d0-b265-05240e47d86f"


def test_r4_03_masked_index_rejected_without_mutating_flags(tmp_path):
    cand, sha = _init_repo(tmp_path / "cand")
    plan = ExternalProjectPlan(
        project_id="proj-r4",
        milestone_id="m-r4",
        phase_id="p1",
        task_id="task-r4",
        title="R4 Checkout",
        objective="Reject masked index",
        base_commit_sha=sha,
        in_scope=("tracked.txt",),
        validation_commands=("pytest -q",),
        external_project=ExternalProjectBinding(
            projects_root=tmp_path / "projects",
            candidate_root=cand,
            stable_root=tmp_path / "stable",
            project_sha256="a" * 64,
            policy_sha256="b" * 64,
            source_branch="main",
        ),
    )
    verify_external_checkout(plan, sha)
    for flag, prefix in (("--assume-unchanged", "h "), ("--skip-worktree", "S ")):
        _git(cand, "update-index", flag, "tracked.txt")
        (cand / "tracked.txt").write_bytes(b"masked\n")
        assert _git(cand, "status", "--porcelain") == ""
        with pytest.raises(ControllerError, match="clean authorized Candidate"):
            verify_external_checkout(plan, sha)
        assert _git(cand, "ls-files", "-v", "tracked.txt").startswith(prefix)
        _git(cand, "update-index", flag.replace("--", "--no-"), "tracked.txt")
        (cand / "tracked.txt").write_bytes(b"clean\n")
        verify_external_checkout(plan, sha)

    _git(cand, "update-index", "--assume-unchanged", "tracked.txt")
    signer = tmp_path / "outside" / "signer.key"
    signer.parent.mkdir()
    signer.write_text("r4-signer-key-0123456789abcdef\n", encoding="utf-8")
    now = datetime.now(UTC)
    approval = ReviewRecoveryApproval(
        approval_id="rec-r4-mask",
        commander_id="K.TRITOD",
        issued_at=now - timedelta(minutes=1),
        expires_at=now + timedelta(hours=1),
        engine_sha=sha,
        project_id="proj-r4",
        phase_id="p1",
        task_id="task-r4",
        attempt=1,
        attempt_id="att-01",
        baseline_sha=sha,
        candidate_sha=sha,
        reviewer_binding_id="reviewer-codex-strict",
        reviewer_model="codex-subscription-default",
        project_sha256="a" * 64,
        queue_sha256="a" * 64,
        project_state_sha256="a" * 64,
        ledger_sha256="a" * 64,
        worker_receipt_sha256="a" * 64,
        original_docker_sha256="a" * 64,
        prior_gate_sha256="a" * 64,
        reverification_sha256="a" * 64,
        context_sha256="a" * 64,
        reverification_commands=("pytest -q",),
        docker_criteria=(
            DockerCriterion(
                criterion_id="AC-1",
                image="sha256:" + "a" * 64,
                test_paths=("tests/test_ok.py",),
                minimum_passed=1,
            ),
        ),
    )
    signed = sign_review_recovery(approval, signer, forbidden_roots=(cand,))
    auth_path = tmp_path / "outside" / "signed.json"
    auth_bytes = signed.model_dump_json().encode("utf-8")
    auth_path.write_bytes(auth_bytes)
    trust = ReviewRecoveryTrust(
        commander_id="K.TRITOD",
        authority_path=auth_path,
        authority_sha256=sha256(auth_bytes),
        private_signer_file=signer,
        workspace_root=tmp_path / "ws",
        candidate_root=tmp_path / "other",
        stable_root=tmp_path / "stable",
        reverification_path=tmp_path / "outside" / "reverify.json",
        context_path=tmp_path / "outside" / "ctx.json",
    )
    with pytest.raises(ControllerError, match="clean Engine"):
        read_recovery_approval(trust, cand)
    assert _git(cand, "ls-files", "-v", "tracked.txt").startswith("h ")
