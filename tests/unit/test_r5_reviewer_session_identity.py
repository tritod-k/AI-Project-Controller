"""External Antigravity reviews require a distinct provider-observed conversation."""

import json
import re

import pytest
from tests.review.conftest import review_case as review_case
from tests.unit.test_b02_subscription_reviewer_gate import _registry
from tests.unit.test_b02_subscription_reviewer_gate import b02_ctx as b02_ctx

from aipc.review import IndependentSubscriptionReviewerGate, SubscriptionReviewerGateConfig
from aipc.review.subscription_reviewer_gate import build_cli_subscription_reviewer_transport_factory


@pytest.mark.parametrize(
    "conversation",
    [None, "agy-rev-local", "worker-sess-agy-001", "excluded-session", "provider-session"],
)
def test_external_agy_requires_observed_conversation(b02_ctx, tmp_path, conversation):
    async def simulated_exec(argv, cwd, env, stdin_text, timeout, *, on_launch=None):
        on_launch()
        prompt = argv[argv.index("-p") + 1]
        request_id = re.search(r'"review_request_id"\s*:\s*"([0-9a-f]{64})"', prompt).group(1)
        result = {
            "request_id": request_id,
            "verdict": "BLOCKED",
            "criteria": [
                {
                    "criterion_id": c.id,
                    "status": "FAIL",
                    "reason": "Blocked",
                    "evidence_ids": ["git_diff", "test_log"],
                    "required_fix": "Verify",
                }
                for c in b02_ctx.project.phases[0].acceptance_criteria
            ],
            "risks": [],
            "blocker": "Blocked",
        }
        return (
            0,
            json.dumps(
                {
                    "event": "result",
                    "result": {"conversation_id": conversation, "response": json.dumps(result)},
                }
            ),
            "",
        )

    gate = IndependentSubscriptionReviewerGate(
        config=SubscriptionReviewerGateConfig(
            candidate_worktree=b02_ctx.task.workspace,
            evidence_output_dir=str(tmp_path / "evidence"),
            independence_policy="prefer_cross_provider",
        ),
        role_registry=_registry(codex_qualified=False),
        transport_factory=build_cli_subscription_reviewer_transport_factory(
            subprocess_exec=simulated_exec,
            agy_executable=tmp_path / "fake-agy",
        ),
    )
    decision = gate.evaluate(
        b02_ctx.model_copy(update={"required_review_evidence": ("git_diff", "test_log")}),
        expected_candidate_sha=b02_ctx.checkpoint.git_commit,
        additional_excluded_sessions=("excluded-session",),
    )
    assert decision.gate_outcome == "BLOCKED"
    if conversation == "provider-session":
        assert decision.session_audit.reviewer_session_id == conversation
    else:
        assert decision.session_audit.rejection_code == "SHARED_SESSION_REJECTED"
