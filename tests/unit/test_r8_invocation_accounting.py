"""Review attempt accounting across the synchronous subprocess boundary."""

import asyncio
import json
import sys
import time

import pytest
from tests.review.conftest import review_case as review_case
from tests.unit.test_c7_rce01_reviewer_cli import _build_job_bundle, _probe

from aipc.agents.role_registry import build_default_subscription_role_registry
from aipc.review.subscription_reviewer_gate import (
    IndependentSubscriptionReviewerGate,
    SubscriptionReviewerGateConfig,
    _run_sanitized_subprocess_exec,
    build_cli_subscription_reviewer_transport_factory,
)


@pytest.mark.parametrize(
    "late_handle,slow_shutdown", [(False, False), (True, False), (False, True)]
)
def test_sync_reviewer_accounts_for_pending_spawn(
    tmp_path, monkeypatch, review_case, late_handle, slow_shutdown
):
    _, job, workspace, _ = _build_job_bundle(review_case, tmp_path)
    output = tmp_path / "review-output"
    output.mkdir()
    actual_spawn = asyncio.create_subprocess_exec
    children = []
    calls = []
    elapsed = []

    async def delayed_spawn(*args, **kwargs):
        calls.append("spawn")
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            if slow_shutdown:
                await asyncio.sleep(1.5)
            if not late_handle:
                raise
            child = await actual_spawn(
                sys.executable, "-I", "-c", "import time; time.sleep(3)", **kwargs
            )
            children.append(child)
            return child

    async def bounded_exec(argv, cwd, env, prompt, timeout, *, on_launch=None):
        started = time.monotonic()
        try:
            return await _run_sanitized_subprocess_exec(
                argv, cwd, env, prompt, 0.05, on_launch=on_launch, cleanup_timeout_seconds=0.4
            )
        finally:
            elapsed.append(time.monotonic() - started)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", delayed_spawn)
    gate = IndependentSubscriptionReviewerGate(
        config=SubscriptionReviewerGateConfig(
            candidate_worktree=str(workspace),
            evidence_output_dir=str(output),
            independence_policy="cross_provider_required",
            max_provider_invocations=1,
        ),
        role_registry=build_default_subscription_role_registry(_probe(codex_ok=True, agy_ok=True)),
        transport_factory=build_cli_subscription_reviewer_transport_factory(
            subprocess_exec=bounded_exec,
            codex_executable=tmp_path / "fixture-codex.exe",
            require_codex_session=True,
        ),
        exclusive_receipt_creation=False,
        durable_attempt_audit=True,
    )
    context = job.review_context
    identities = dict(
        expected_candidate_sha=context.checkpoint.git_commit,
        worker_agent_id=context.agent_result.agent_id,
        worker_provider_family="google_antigravity",
        worker_session_id=context.agent_result.metadata.get("session_id"),
        proposed_reviewer_session_id="r8-fixture-session",
        explicit_binding_id="reviewer-codex-strict",
    )
    decision = gate.evaluate(context, **identities)
    if slow_shutdown:
        assert elapsed[0] < 1.25
        identities["proposed_reviewer_session_id"] = "ptm2-restarted-fixture-session"
    assert calls == ["spawn"]
    assert decision.gate_outcome == "BLOCKED"
    assert decision.review_result is not None
    assert decision.review_result.metadata["launch_confirmed"] == late_handle
    assert decision.review_result.metadata["pre_launch_failure"] is False
    assert gate.invocation_counts["durable_call_intents"] == 1
    assert gate.invocation_counts["confirmed_process_launches"] == int(late_handle)
    assert gate.invocation_counts["ambiguous_or_interrupted_outcomes"] == 1
    assert len(children) == int(late_handle)
    assert all(child.returncode is not None for child in children)
    (record_path,) = output.rglob("record.json")
    record = json.loads(record_path.read_bytes())
    assert record["calls"] == 1
    assert bool(record["launch_confirmed"]) == late_handle
    assert record["review"]["metadata"]["invocation_attempt"] == 1
    repeated = gate.evaluate(context, **identities)
    assert repeated.gate_outcome == "BLOCKED"
    assert calls == ["spawn"]
    assert gate.invocation_counts["durable_call_intents"] == 1
