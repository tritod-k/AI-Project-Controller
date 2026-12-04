"""Regressions for v1.4.1 native Docker evidence and signed review calls."""

import hashlib
import json
import subprocess
from pathlib import Path

import pytest
from tests.llm.support import proposal
from tests.review.conftest import review_case as review_case
from tests.unit.test_b02_subscription_reviewer_gate import _registry
from tests.unit.test_b02_subscription_reviewer_gate import b02_ctx as b02_ctx

from aipc.adapters.gemini.antigravity_transport import (
    _check_no_env_files,
    _hash_workspace_files,
    run_cisl_container_snapshot_verifier,
)
from aipc.adapters.gemini.errors import GeminiAdapterError
from aipc.review.llm.subscription_transports import CodexSubscriptionReviewerTransport
from aipc.review.subscription_reviewer_gate import (
    IndependentSubscriptionReviewerGate,
    SubscriptionReviewerGateConfig,
)


def test_approved_environment_template_is_exact_and_opt_in(tmp_path):
    original = (Path(__file__).resolve().parents[2] / ".env.example").read_bytes()
    digest = hashlib.sha256(original).hexdigest()
    template = tmp_path / ".env.example"
    template.write_bytes(original)
    with pytest.raises(GeminiAdapterError):
        _check_no_env_files(tmp_path)
    _check_no_env_files(tmp_path, approved_template_sha256=digest)
    template.write_bytes(original + b"\n")
    with pytest.raises(GeminiAdapterError):
        _check_no_env_files(tmp_path, approved_template_sha256=digest)
    with pytest.raises(GeminiAdapterError):
        _check_no_env_files(
            tmp_path, approved_template_sha256=hashlib.sha256(template.read_bytes()).hexdigest()
        )
    template.write_bytes(original)
    (tmp_path / "nested").mkdir()
    (tmp_path / "nested" / ".env.example").write_bytes(original)
    with pytest.raises(GeminiAdapterError):
        _check_no_env_files(tmp_path, approved_template_sha256=digest)


@pytest.mark.parametrize("mode", ["complete", "missing", "changed", "extra"])
def test_cisl_requires_exact_container_copy_observations(tmp_path, mode):
    (tmp_path / "module.py").write_bytes(b"sentinel = 1\n")
    inventory = _hash_workspace_files(tmp_path)
    digest = hashlib.sha256(
        json.dumps(inventory, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    observed = {
        "complete": (digest, digest),
        "missing": (digest,),
        "changed": (digest, "0" * 64),
        "extra": (digest, digest, digest),
    }[mode]

    def runner(args, **kwargs):
        assert args[args.index("--network") + 1] == "none"
        assert args[args.index("--pull") + 1] == "never"
        output = "\n".join(f"__AIPC_COPY_DIGEST__={value}" for value in observed)
        return subprocess.CompletedProcess(args, 0, output + "\n__AIPC_EXIT_CODES__=[0]", "")

    receipt = run_cisl_container_snapshot_verifier(
        tmp_path,
        ("python -m ruff check module.py",),
        require_copy_integrity=True,
        docker_checker=lambda **_: {"qualified": True, "executable": "docker"},
        subprocess_runner=runner,
    )
    assert receipt.snapshot_immutable
    assert receipt.passed == (mode == "complete")


def test_docker_verification_does_not_treat_counts_as_named_results():
    from aipc.adapters.gemini.antigravity_transport import ContainerSnapshotVerificationReceipt
    from aipc.evidence.models import DockerCriterion
    from aipc.evidence.native_verification import verify_test_outcomes

    policy = DockerCriterion(
        criterion_id="AC-docker",
        image="sha256:" + "a" * 64,
        test_paths=("tests/test_one.py",),
        expected_nodes=("tests/test_one.py::test_one",),
        minimum_passed=1,
    )
    receipt = ContainerSnapshotVerificationReceipt(
        passed=True,
        pre_snapshot_hashes={},
        post_snapshot_hashes={},
        snapshot_immutable=True,
        host_git_diff_check_passed=True,
        container_image=policy.image,
        exit_codes=(0,),
        commands_executed=("python3 -B -m pytest",),
        tests_summary={"total": 1, "passed": 1, "failed": 0, "skipped": 0},
        log_text="1 passed in 0.01s",
    )
    with pytest.raises(ValueError, match="named outcomes"):
        verify_test_outcomes(receipt, policy)
    receipt = receipt.model_copy(
        update={"log_text": "tests/test_one.py::test_one PASSED [100%]\n1 passed in 0.01s"}
    )
    assert verify_test_outcomes(receipt, policy) == ("tests/test_one.py::test_one",)


def test_signed_review_call_limit_rejects_wrong_binding_without_retry(b02_ctx, tmp_path):
    calls = []

    async def wrong_binding(request, _env, _session_id):
        calls.append(request.request_id)
        return {**proposal(request, status="PASS"), "request_id": "f" * 64}

    gate = IndependentSubscriptionReviewerGate(
        config=SubscriptionReviewerGateConfig(
            candidate_worktree=b02_ctx.task.workspace,
            evidence_output_dir=str(tmp_path / "signed"),
            max_provider_invocations=1,
        ),
        role_registry=_registry(),
        transport_factory=lambda _binding, config: CodexSubscriptionReviewerTransport(
            config, runner=wrong_binding
        ),
    )
    decision = gate.evaluate(b02_ctx, expected_candidate_sha=b02_ctx.checkpoint.git_commit)
    assert decision.gate_outcome != "PASS"
    assert len(calls) == 1
    assert gate.invocation_counts == {
        "gate_evaluations": 1,
        "logical_review_requests": 1,
        "durable_call_intents": 1,
        "transport_preparations": 1,
        "confirmed_process_launches": 1,
        "transport_invocations": 1,
        "received_provider_responses": 1,
        "completed_provider_responses": 1,
        "pre_launch_failures": 0,
        "ambiguous_or_interrupted_outcomes": 0,
        "unresolved_transport_invocations": 0,
    }


def test_rejected_reviewer_gate_records_no_transport_call(b02_ctx, tmp_path):
    def prohibited(*_args):
        pytest.fail("a rejected review must not create a transport")

    gate = IndependentSubscriptionReviewerGate(
        config=SubscriptionReviewerGateConfig(
            candidate_worktree=b02_ctx.task.workspace,
            evidence_output_dir=str(tmp_path / "rejected"),
            max_provider_invocations=1,
        ),
        role_registry=_registry(),
        transport_factory=prohibited,
    )
    decision = gate.evaluate(
        b02_ctx, expected_candidate_sha=b02_ctx.checkpoint.git_commit, read_only_sandbox=False
    )
    assert decision.gate_outcome != "PASS"
    assert gate.invocation_counts == {
        "gate_evaluations": 1,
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
