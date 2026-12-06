"""Bounded R7 subprocess lifecycle, timeout ceiling, and rendered-prompt cap regressions."""

import asyncio
import json
import shutil
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from pydantic import ValidationError
from tests.review.conftest import review_case as review_case
from tests.unit.test_c7_rce01_reviewer_cli import (
    _build_job_bundle,
    _init_git_worktree,
    _probe,
)

from aipc.agents.role_registry import build_default_subscription_role_registry
from aipc.controller.errors import ControllerError
from aipc.controller.review_recovery import ReviewRecoveryApproval, _recovery_result
from aipc.controller.self_dev_runner import (
    CandidateImportOriginReport,
    CandidateVerificationReceipt,
)
from aipc.domain.models import TestSummary
from aipc.evidence.models import DockerCriterion
from aipc.review.bootstrap import (
    BOOTSTRAP_MILESTONE,
    BOOTSTRAP_TASK_TYPE,
    BootstrapReviewAuthority,
    BootstrapReviewTrust,
    bootstrap_review_trust,
    bound_bootstrap_job,
    build_bootstrap_evidence,
    claim_bootstrap_review,
    sign_bootstrap_review_authority,
)
from aipc.review.context import digest
from aipc.review.llm.errors import LLMConfigurationError, LLMReviewError
from aipc.review.llm.models import LLMReviewerConfig
from aipc.review.llm.request import build_request
from aipc.review.llm.store import AuditRecord
from aipc.review.llm.subscription_transports import SubscriptionReviewerConfig
from aipc.review.models import BootstrapEvidence, BootstrapReviewPreparation
from aipc.review.subscription_reviewer_gate import (
    EXIT_REVISE_OR_BLOCKED,
    C7ReviewJob,
    IndependentSubscriptionReviewerGate,
    SubscriptionReviewerGateConfig,
    _assemble_defensive_reviewer_prompt,
    _build_codex_cli_runner,
    _run_sanitized_subprocess_exec,
    build_cli_subscription_reviewer_transport_factory,
    run_subscription_reviewer_job,
)
from aipc.review.trusted_acceptance_harness import (
    _DEFAULT_PROTECTED_HARNESS_GLOBS,
    TrustedAcceptanceHarnessValidator,
    build_trusted_harness_manifest,
)


@pytest.mark.parametrize("trigger", ["inner-timeout", "outer-cancel"])
def test_r7_f1_stalled_spawn_raises_cleanup_unconfirmed_promptly(tmp_path, monkeypatch, trigger):
    async def exercise():
        started = asyncio.Event()
        never_finishes = asyncio.Event()
        launches = []

        async def stalled_spawn(*args, **kwargs):
            started.set()
            await never_finishes.wait()
            raise AssertionError("unreachable")

        monkeypatch.setattr(asyncio, "create_subprocess_exec", stalled_spawn)
        t0 = time.monotonic()
        call = asyncio.create_task(
            _run_sanitized_subprocess_exec(
                ["local-codex"],
                tmp_path,
                {},
                None,
                0.05 if trigger == "inner-timeout" else 10.0,
                on_launch=lambda: launches.append(True),
                cleanup_timeout_seconds=0.05,
            )
        )
        if trigger == "outer-cancel":
            await started.wait()
            call.cancel()
        with pytest.raises(LLMReviewError) as exc_info:
            await call
        return exc_info.value.code, time.monotonic() - t0, launches

    code, elapsed, launches = asyncio.run(exercise())
    assert code == "cleanup_unconfirmed"
    assert elapsed < 1.5
    assert launches == []


def test_r7_f1_late_spawn_handle_is_killed_and_reaped(tmp_path, monkeypatch):
    async def exercise():
        started = asyncio.Event()
        release = asyncio.Event()
        events = []

        class LateChild:
            returncode = None

            def kill(self):
                events.append("kill")
                self.returncode = -9

            async def communicate(self):
                events.append("reap")
                return b"", b""

        async def slow_spawn(*args, **kwargs):
            started.set()
            await release.wait()
            return LateChild()

        monkeypatch.setattr(asyncio, "create_subprocess_exec", slow_spawn)
        call = asyncio.create_task(
            _run_sanitized_subprocess_exec(
                ["local-codex"],
                tmp_path,
                {},
                None,
                0.04,
                on_launch=lambda: events.append("launch"),
                cleanup_timeout_seconds=0.04,
            )
        )
        await started.wait()
        with pytest.raises(LLMReviewError) as exc_info:
            await call
        code = exc_info.value.code
        release.set()
        await asyncio.sleep(0.05)
        return code, events

    code, events = asyncio.run(exercise())
    assert code == "cleanup_unconfirmed"
    assert "launch" in events
    assert "kill" in events
    assert "reap" in events


@pytest.mark.parametrize(
    "case",
    [
        "cancel-before-launch-oserror",
        "cancel-after-launch",
        "exit-race-process-lookup",
        "double-cancel-during-cleanup",
    ],
)
def test_r7_f1_spawn_and_exit_race_lifecycle(tmp_path, monkeypatch, case):
    async def exercise():
        started = asyncio.Event()
        release = asyncio.Event()
        events = []

        class RaceChild:
            returncode = None

            def kill(self):
                if case == "exit-race-process-lookup":
                    self.returncode = 0
                    raise ProcessLookupError()
                events.append("kill")
                self.returncode = -9

            async def communicate(self):
                events.append("reap")
                return b"", b""

        async def fake_spawn(*args, **kwargs):
            started.set()
            await release.wait()
            if case == "cancel-before-launch-oserror":
                raise OSError("missing binary")
            return RaceChild()

        monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_spawn)
        task = asyncio.create_task(
            _run_sanitized_subprocess_exec(
                ["local-codex"],
                tmp_path,
                {},
                None,
                5.0,
                on_launch=lambda: events.append("launch"),
                cleanup_timeout_seconds=0.2,
            )
        )
        await started.wait()
        task.cancel()
        if case == "double-cancel-during-cleanup":
            await asyncio.sleep(0.01)
            task.cancel()
            with pytest.raises(LLMReviewError) as exc_info:
                await task
            release.set()
            await asyncio.sleep(0.02)
            return exc_info.value.code, events
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        return "cancelled", events

    outcome, events = asyncio.run(exercise())
    expected = {
        "cancel-before-launch-oserror": ("cancelled", []),
        "cancel-after-launch": ("cancelled", ["launch", "kill", "reap"]),
        "exit-race-process-lookup": ("cancelled", ["launch", "reap"]),
        "double-cancel-during-cleanup": ("cleanup_unconfirmed", ["launch"]),
    }
    assert outcome == expected[case][0]
    assert all(tok in events for tok in expected[case][1])
    if case == "cancel-before-launch-oserror":
        assert events == []


@pytest.mark.parametrize("boundary", ["inner", "outer", "cancel"])
def test_r7_f1_local_windows_subprocess_reaped_with_stdin(tmp_path, monkeypatch, boundary):
    async def exercise():
        real_spawn = asyncio.create_subprocess_exec
        processes = []
        launched = asyncio.Event()

        async def record(*args, **kwargs):
            proc = await real_spawn(*args, **kwargs)
            processes.append(proc)
            return proc

        monkeypatch.setattr(asyncio, "create_subprocess_exec", record)
        t0 = time.monotonic()
        call = asyncio.create_task(
            _run_sanitized_subprocess_exec(
                [sys.executable, "-I", "-c", "import time; time.sleep(30)"],
                tmp_path,
                {},
                "synthetic stdin payload\n",
                0.08 if boundary == "inner" else 5.0,
                on_launch=launched.set,
                cleanup_timeout_seconds=2.0,
            )
        )
        try:
            await asyncio.wait_for(launched.wait(), timeout=3.0)
            if boundary == "inner":
                with pytest.raises(LLMReviewError, match="timeout"):
                    await call
            elif boundary == "outer":
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(call, timeout=0.08)
            else:
                call.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await call
            return [proc.returncode for proc in processes], time.monotonic() - t0
        finally:
            for proc in processes:
                if proc.returncode is None:
                    proc.kill()
                    await proc.communicate()

    returncodes, elapsed = asyncio.run(exercise())
    assert len(returncodes) == 1 and returncodes[0] is not None
    assert elapsed < 4.0


def test_r7_f1_gate_stalled_spawn_truthful_accounting_and_no_duplicate_dispatch(
    tmp_path, monkeypatch, review_case
):
    _, worker_job, workspace, _ = _build_job_bundle(review_case, tmp_path)
    worker_ctx = worker_job.review_context
    output_dir = tmp_path / "gate_out"
    output_dir.mkdir()
    spawn_calls = 0
    release = asyncio.Event()

    async def stalled_spawn(*args, **kwargs):
        nonlocal spawn_calls
        spawn_calls += 1
        await release.wait()
        raise AssertionError("unreachable")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", stalled_spawn)

    async def bounded_exec(argv, cwd, env, stdin_text, timeout, *, on_launch=None):
        return await _run_sanitized_subprocess_exec(
            argv,
            cwd,
            env,
            stdin_text,
            0.04,
            on_launch=on_launch,
            cleanup_timeout_seconds=0.04,
        )

    registry = build_default_subscription_role_registry(_probe(codex_ok=True, agy_ok=True))
    factory = build_cli_subscription_reviewer_transport_factory(
        subprocess_exec=bounded_exec,
        codex_executable=tmp_path / "fake-codex.exe",
        require_codex_session=True,
    )
    gate_cfg = SubscriptionReviewerGateConfig(
        candidate_worktree=str(workspace),
        evidence_output_dir=str(output_dir),
        independence_policy="cross_provider_required",
        max_provider_invocations=1,
        timeout_seconds=10,
    )
    gate = IndependentSubscriptionReviewerGate(
        config=gate_cfg,
        role_registry=registry,
        transport_factory=factory,
        exclusive_receipt_creation=False,
    )
    dec1 = gate.evaluate(
        worker_ctx,
        expected_candidate_sha=worker_ctx.checkpoint.git_commit,
        worker_agent_id=worker_ctx.agent_result.agent_id,
        worker_provider_family="google_antigravity",
        worker_session_id=worker_ctx.agent_result.metadata.get("session_id"),
        proposed_reviewer_session_id="r7-stalled-session-01",
        explicit_binding_id="reviewer-codex-strict",
    )
    assert dec1.gate_outcome == "BLOCKED"
    assert dec1.session_audit.rejection_code == "REVIEWER_CLEANUP_UNCONFIRMED"
    assert dec1.review_result.metadata.get("pre_launch_failure") is False
    assert dec1.review_result.metadata.get("spawn_ambiguous") is True
    assert gate.invocation_counts["pre_launch_failures"] == 0
    assert gate.invocation_counts["durable_call_intents"] == 1
    assert spawn_calls == 1

    # Re-evaluating the same session returns cached settlement without a duplicate spawn.
    dec2 = gate.evaluate(
        worker_ctx,
        expected_candidate_sha=worker_ctx.checkpoint.git_commit,
        worker_agent_id=worker_ctx.agent_result.agent_id,
        worker_provider_family="google_antigravity",
        worker_session_id=worker_ctx.agent_result.metadata.get("session_id"),
        proposed_reviewer_session_id="r7-stalled-session-01",
        explicit_binding_id="reviewer-codex-strict",
    )
    assert dec2.gate_outcome == "BLOCKED"
    assert spawn_calls == 1


def test_r7_f4_timeout_ceiling_1200_enforced():
    cfg_llm = LLMReviewerConfig(
        reviewer_id="reviewer-codex-strict",
        provider="openai",
        model="codex-subscription-default",
        timeout_seconds=1200,
    )
    cfg_gate = SubscriptionReviewerGateConfig(
        candidate_worktree="C:/candidate",
        evidence_output_dir="C:/output",
        timeout_seconds=1200,
    )
    assert cfg_llm.timeout_seconds == 1200.0
    assert cfg_gate.timeout_seconds == 1200
    with pytest.raises(ValidationError):
        LLMReviewerConfig(
            reviewer_id="reviewer-codex-strict",
            provider="openai",
            model="codex-subscription-default",
            timeout_seconds=1201,
        )
    with pytest.raises(ValidationError):
        SubscriptionReviewerGateConfig(
            candidate_worktree="C:/candidate",
            evidence_output_dir="C:/output",
            timeout_seconds=1201,
        )


def test_r7_f6_rendered_prompt_cap_enforced_before_claim_and_runner(tmp_path, review_case):
    _, worker_job, workspace, stable = _build_job_bundle(review_case, tmp_path)
    worker = worker_job.review_context
    private = tmp_path / "operator"
    private.mkdir()
    key = private / "synthetic-key.txt"
    key.write_bytes(b"synthetic-local-signing-key")
    package = workspace / "src" / "aipc"
    package.mkdir(parents=True)
    init_file = package / "__init__.py"
    init_file.write_text("def marker():\n    return 1\n", encoding="utf-8")
    baseline = _init_git_worktree(workspace)
    candidate = _init_git_worktree(workspace, "x = 2\n")
    task = worker.task.model_copy(
        update={
            "task_type": BOOTSTRAP_TASK_TYPE,
            "allowed_tools": [],
            "phase_id": "bootstrap-review",
            "task_id": "review-engine-bootstrap",
        }
    )
    project = worker.project.model_dump(mode="json")
    project["phases"][0]["id"] = task.phase_id
    project["phases"][0]["acceptance_criteria"] = [
        c for c in project["phases"][0]["acceptance_criteria"] if c["required"]
    ]
    state = worker.state.model_copy(
        update={"current_phase": task.phase_id, "active_task_id": task.task_id}
    )
    receipt = CandidateVerificationReceipt(
        candidate_sha=candidate,
        isolation_mode="isolated_subprocess",
        import_origin_verified=True,
        import_origin_report=CandidateImportOriginReport(
            verified=True,
            expected_candidate_src=str(package),
            actual_imported_file=str(init_file),
        ),
        sanitized_env_verified=True,
        exit_code=0,
        passed=True,
        status_code="OK",
        summary="Synthetic isolated verification",
    )
    receipt_path = tmp_path / "verify.json"
    receipt_path.write_text(receipt.model_dump_json(), encoding="utf-8")
    test_log = tmp_path / "pytest.log"
    test_log.write_bytes(b"1 passed in 0.01s\n")
    prep = BootstrapReviewPreparation(
        project=project,
        state=state,
        task=task,
        checkpoint=worker.checkpoint.model_copy(
            update={
                "git_commit": candidate,
                "phase_id": task.phase_id,
                "checkpoint_id": f"phase-{task.phase_id}-attempt-01",
                "git_ref": f"refs/tags/aipc/{task.project_id}/phase-{task.phase_id}/attempt-01",
                "parent_checkpoint": f"phase-{task.phase_id}-pre",
            }
        ),
        phase_stage=worker.phase_stage,
        rules=(),
        evidence_root=str(tmp_path / "bootstrap-ev"),
        bootstrap=BootstrapEvidence(
            task_id=task.task_id,
            author_id="fixture-supervisor",
            author_provider="openai",
            author_session_id=str(uuid4()),
            baseline_sha=baseline,
            candidate_sha=candidate,
            allowed_paths=("candidate.py",),
            tests=TestSummary(total=1, passed=1, failed=0, skipped=0),
        ),
    )
    ctx = build_bootstrap_evidence(
        context=prep,
        verification_receipt_path=receipt_path,
        test_log_path=test_log,
    )
    probe_cfg = LLMReviewerConfig(
        reviewer_id="reviewer-codex-strict",
        provider="openai",
        model="codex-subscription-default",
        max_request_bytes=131072,
    )
    probe_now = datetime_utc_now()
    probe_approval = BootstrapReviewAuthority(
        commander_id="K.TRITOD",
        approval_id="bootstrap-f6-probe",
        project_id=task.project_id,
        phase_id=task.phase_id,
        task_id=task.task_id,
        issued_at=probe_now[0],
        expires_at=probe_now[1],
        context_sha256=digest(ctx),
        job_sha256="a" * 64,
        harness_sha256="a" * 64,
    )
    probe_signed = sign_bootstrap_review_authority(
        probe_approval, key, forbidden_roots=(workspace, stable)
    )
    probe_grant = private / "probe-grant.json"
    probe_raw_grant = probe_signed.model_dump_json().encode("utf-8")
    probe_grant.write_bytes(probe_raw_grant)
    probe_trust = BootstrapReviewTrust(
        grant_path=probe_grant,
        grant_sha256=sha256_hex(probe_raw_grant),
        hmac_key_path=key,
        expected_commander_id="K.TRITOD",
        gate_receipt_path=private / "probe-gate.json",
        cli_receipt_path=private / "probe-cli.json",
        invocation_claim_path=private / "probe-claim.json",
        excluded_roots=(workspace, stable),
    )
    probe_spec = private / "probe-trust.json"
    probe_raw_spec = probe_trust.model_dump_json().encode("utf-8")
    probe_spec.write_bytes(probe_raw_spec)
    with bootstrap_review_trust(probe_spec, sha256_hex(probe_raw_spec)):
        req = build_request(ctx, probe_cfg)
    raw_bytes = len(req.instructions.encode("utf-8")) + len(req.input_json.encode("utf-8"))
    rendered_bytes = len(_assemble_defensive_reviewer_prompt(req).encode("utf-8"))
    assert rendered_bytes > raw_bytes
    tight_cap = raw_bytes + 64
    assert tight_cap < rendered_bytes

    tight_sub_cfg = SubscriptionReviewerConfig(
        llm_config=probe_cfg.model_copy(update={"max_request_bytes": tight_cap}),
        auth_mode="codex_subscription",
        independence_policy="allow_isolated_same_provider_fallback",
        expected_candidate_sha=candidate,
        candidate_workspace=str(workspace),
    )
    runner_calls = 0

    async def fake_exec(*args, **kwargs):
        nonlocal runner_calls
        runner_calls += 1
        return 0, "", ""

    runner = _build_codex_cli_runner(
        tight_sub_cfg,
        subprocess_exec=fake_exec,
        codex_executable=tmp_path / "fake-codex.exe",
        require_codex_session=True,
    )
    with pytest.raises(LLMConfigurationError, match="rendered reviewer prompt exceeds byte budget"):
        asyncio.run(runner(req, {}, "sess-cap-01"))
    assert runner_calls == 0

    policy = private / "policy.yaml"
    policy.write_bytes(worker_job.trust_context.policy_path.read_bytes())
    grant = private / "grant.json"
    claim = private / "claim.json"
    cli_receipt = private / "cli.json"
    gate_receipt = private / f"b02_reviewer_gate_{task.task_id}_att_{task.attempt:02d}.json"
    job = C7ReviewJob.model_validate(
        worker_job.model_dump(mode="json")
        | {
            "review_context": ctx.model_dump(mode="json"),
            "expected_candidate_sha": candidate,
            "worker_agent_id": None,
            "worker_provider_family": None,
            "worker_session_id": None,
            "planner_provider_family": None,
            "planner_session_id": None,
            "explicit_binding_id": "reviewer-codex-strict",
            "cli_receipt_path": str(cli_receipt),
            "gate_config": worker_job.gate_config.model_dump(mode="json")
            | {
                "evidence_output_dir": str(private),
                "independence_policy": "allow_isolated_same_provider_fallback",
                "max_prompt_bytes": tight_cap,
            },
            "trust_context": worker_job.trust_context.model_dump(mode="json")
            | {
                "policy_path": str(policy),
                "trusted_external_root": str(private),
                "approval_path": str(grant),
                "expected_approval_id": "bootstrap-f6",
                "expected_milestone_id": BOOTSTRAP_MILESTONE,
            },
            "task_contract": worker_job.task_contract.model_dump(mode="json")
            | {
                "phase_id": task.phase_id,
                "task_id": task.task_id,
                "milestone_id": BOOTSTRAP_MILESTONE,
                "title": "F6 cap enforcement",
                "objective": "Verify rendered prompt cap",
                "in_scope": ["candidate.py"],
                "approval_id": "bootstrap-f6",
                "approval_evidence_path": str(grant),
                "max_attempts": 1,
            },
        }
    )
    job_path = private / "job.json"
    job_path.write_text(job.model_dump_json(), encoding="utf-8")
    now = datetime_utc_now()
    approval = BootstrapReviewAuthority(
        commander_id="K.TRITOD",
        approval_id="bootstrap-f6",
        project_id=task.project_id,
        phase_id=task.phase_id,
        task_id=task.task_id,
        issued_at=now[0],
        expires_at=now[1],
        context_sha256=digest(ctx),
        job_sha256=digest(job),
        harness_sha256="a" * 64,
    )
    signed = sign_bootstrap_review_authority(approval, key, forbidden_roots=(workspace, stable))
    raw_grant = signed.model_dump_json().encode("utf-8")
    grant.write_bytes(raw_grant)
    trust = BootstrapReviewTrust(
        grant_path=grant,
        grant_sha256=sha256_hex(raw_grant),
        hmac_key_path=key,
        expected_commander_id="K.TRITOD",
        gate_receipt_path=gate_receipt,
        cli_receipt_path=cli_receipt,
        invocation_claim_path=claim,
        excluded_roots=(workspace, stable),
    )
    spec_path = private / "trust.json"
    raw_spec = trust.model_dump_json().encode("utf-8")
    spec_path.write_bytes(raw_spec)
    gate_only = IndependentSubscriptionReviewerGate(
        config=job.gate_config,
        role_registry=build_default_subscription_role_registry(_probe(codex_ok=True, agy_ok=True)),
        transport_factory=build_cli_subscription_reviewer_transport_factory(
            subprocess_exec=fake_exec,
            codex_executable=tmp_path / "fake-codex.exe",
            require_codex_session=True,
        ),
    )
    with bootstrap_review_trust(spec_path, sha256_hex(raw_spec)):
        from aipc.review.subscription_reviewer_gate import bound_bootstrap_job

        with bound_bootstrap_job(digest(job)):
            dec = gate_only.evaluate(
                ctx,
                expected_candidate_sha=candidate,
                explicit_binding_id="reviewer-codex-strict",
            )
    assert dec.gate_outcome == "BLOCKED"
    assert dec.session_audit.rejection_code == "MISSING_OR_INVALID_EVIDENCE"
    assert not claim.exists()
    assert runner_calls == 0


@pytest.mark.parametrize(
    "scenario",
    ["confirmed-pre-launch", "ambiguous-stalled-spawn", "launched-cleanup-failure"],
)
def test_r7_f1_reviewstore_gate_and_recovery_consistency(
    tmp_path, monkeypatch, review_case, scenario
):
    _, worker_job, workspace, _ = _build_job_bundle(review_case, tmp_path)
    worker_ctx = worker_job.review_context
    output_dir = tmp_path / "gate_out"
    output_dir.mkdir()
    spawn_calls = 0
    release = asyncio.Event()

    if scenario == "confirmed-pre-launch":
        monkeypatch.setattr(shutil, "which", lambda _name: None)

        async def never_called(*args, **kwargs):
            nonlocal spawn_calls
            spawn_calls += 1
            raise AssertionError("spawn must not execute when codex binary is absent")

        monkeypatch.setattr(asyncio, "create_subprocess_exec", never_called)
    elif scenario == "ambiguous-stalled-spawn":

        async def stalled_spawn(*args, **kwargs):
            nonlocal spawn_calls
            spawn_calls += 1
            await release.wait()
            raise AssertionError("unreachable")

        monkeypatch.setattr(asyncio, "create_subprocess_exec", stalled_spawn)
    else:

        class UnkillableChild:
            returncode = None

            def kill(self):
                pass

            async def communicate(self, input=None):
                await release.wait()
                return b"", b""

        async def launched_then_hang(*args, **kwargs):
            nonlocal spawn_calls
            spawn_calls += 1
            return UnkillableChild()

        monkeypatch.setattr(asyncio, "create_subprocess_exec", launched_then_hang)

    async def bounded_exec(argv, cwd, env, stdin_text, timeout, *, on_launch=None):
        return await _run_sanitized_subprocess_exec(
            argv,
            cwd,
            env,
            stdin_text,
            0.04,
            on_launch=on_launch,
            cleanup_timeout_seconds=0.04,
        )

    registry = build_default_subscription_role_registry(_probe(codex_ok=True, agy_ok=True))
    factory = build_cli_subscription_reviewer_transport_factory(
        subprocess_exec=bounded_exec,
        codex_executable=None
        if scenario == "confirmed-pre-launch"
        else tmp_path / "fake-codex.exe",
        require_codex_session=True,
    )
    gate_cfg = SubscriptionReviewerGateConfig(
        candidate_worktree=str(workspace),
        evidence_output_dir=str(output_dir),
        independence_policy="cross_provider_required",
        max_provider_invocations=1,
        timeout_seconds=10,
    )
    gate = IndependentSubscriptionReviewerGate(
        config=gate_cfg,
        role_registry=registry,
        transport_factory=factory,
        exclusive_receipt_creation=False,
    )
    rev_session = f"r7-consistency-{scenario}"
    dec1 = gate.evaluate(
        worker_ctx,
        expected_candidate_sha=worker_ctx.checkpoint.git_commit,
        worker_agent_id=worker_ctx.agent_result.agent_id,
        worker_provider_family="google_antigravity",
        worker_session_id=worker_ctx.agent_result.metadata.get("session_id"),
        proposed_reviewer_session_id=rev_session,
        explicit_binding_id="reviewer-codex-strict",
    )

    record_paths = list((output_dir / "llm_reviews").rglob("record.json"))
    assert len(record_paths) == 1
    audit_record = AuditRecord.model_validate_json(record_paths[0].read_text(encoding="utf-8"))
    assert audit_record.stage == "COMPLETED"
    assert audit_record.review is not None
    store_meta = audit_record.review.metadata
    gate_file = (
        output_dir
        / f"b02_reviewer_gate_{worker_ctx.task.task_id}_att_{worker_ctx.task.attempt:02d}.json"
    )
    gate_meta = json.loads(gate_file.read_text(encoding="utf-8"))["review_result"]["metadata"]

    if scenario == "confirmed-pre-launch":
        assert dec1.gate_outcome == "WAITING_PROVIDER"
        assert dec1.session_audit.rejection_code == "REVIEWER_QUOTA_OR_UNAVAILABLE"
        assert store_meta["error_code"] == "sdk_missing"
        assert store_meta["pre_launch_failure"] is True
        assert store_meta["launch_confirmed"] is False
        assert "spawn_ambiguous" not in store_meta
        assert gate_meta["pre_launch_failure"] is True
        assert gate.invocation_counts["pre_launch_failures"] == 1
        assert gate.invocation_counts["confirmed_process_launches"] == 0
        assert spawn_calls == 0
    elif scenario == "ambiguous-stalled-spawn":
        assert dec1.gate_outcome == "BLOCKED"
        assert dec1.session_audit.rejection_code == "REVIEWER_CLEANUP_UNCONFIRMED"
        assert store_meta["error_code"] == "cleanup_unconfirmed"
        assert store_meta["pre_launch_failure"] is False
        assert store_meta["launch_confirmed"] is False
        assert store_meta["spawn_ambiguous"] is True
        assert gate_meta["pre_launch_failure"] is False
        assert gate_meta["spawn_ambiguous"] is True
        assert gate.invocation_counts["pre_launch_failures"] == 0
        assert gate.invocation_counts["confirmed_process_launches"] == 0
        assert gate.invocation_counts["durable_call_intents"] == 1
        assert spawn_calls == 1
    else:
        assert dec1.gate_outcome == "BLOCKED"
        assert dec1.session_audit.rejection_code == "REVIEWER_CLEANUP_UNCONFIRMED"
        assert store_meta["error_code"] == "cleanup_unconfirmed"
        assert store_meta["pre_launch_failure"] is False
        assert store_meta["launch_confirmed"] is True
        assert "spawn_ambiguous" not in store_meta
        assert gate_meta["pre_launch_failure"] is False
        assert gate_meta["launch_confirmed"] is True
        assert gate.invocation_counts["pre_launch_failures"] == 0
        assert gate.invocation_counts["confirmed_process_launches"] == 1
        assert spawn_calls == 1

    # Replay against same ReviewStore session does not trigger duplicate spawn.
    before_replay_spawns = spawn_calls
    dec2 = gate.evaluate(
        worker_ctx,
        expected_candidate_sha=worker_ctx.checkpoint.git_commit,
        worker_agent_id=worker_ctx.agent_result.agent_id,
        worker_provider_family="google_antigravity",
        worker_session_id=worker_ctx.agent_result.metadata.get("session_id"),
        proposed_reviewer_session_id=rev_session,
        explicit_binding_id="reviewer-codex-strict",
    )
    assert dec2.gate_outcome == dec1.gate_outcome
    assert spawn_calls == before_replay_spawns

    # Verify review_recovery unresolved-claim replay denial and settled counter parity.
    now = datetime.now(UTC)
    approval = ReviewRecoveryApproval(
        commander_id="K.TRITOD",
        approval_id=f"r7-rec-{scenario}",
        issued_at=now - timedelta(minutes=1),
        expires_at=now + timedelta(hours=1),
        engine_sha=worker_ctx.checkpoint.git_commit,
        project_id=worker_ctx.project.project.id,
        phase_id=worker_ctx.task.phase_id,
        task_id=worker_ctx.task.task_id,
        attempt_id="att-01",
        attempt=worker_ctx.task.attempt,
        baseline_sha=worker_ctx.checkpoint.git_commit,
        candidate_sha=worker_ctx.checkpoint.git_commit,
        project_sha256="a" * 64,
        queue_sha256="a" * 64,
        ledger_sha256="a" * 64,
        project_state_sha256="a" * 64,
        worker_receipt_sha256="a" * 64,
        original_docker_sha256="a" * 64,
        prior_gate_sha256="a" * 64,
        reverification_sha256="a" * 64,
        context_sha256="a" * 64,
        docker_criteria=(
            DockerCriterion(
                criterion_id="AC-tests",
                image="sha256:" + "a" * 64,
                test_paths=("tests/unit/test_r7_reviewer_lifecycle.py",),
                minimum_passed=1,
            ),
        ),
        reverification_commands=("pytest -q",),
        reviewer_binding_id="reviewer-codex-strict",
    )
    unresolved_dir = tmp_path / "unresolved_out"
    unresolved_dir.mkdir()
    ctrl_claim = tmp_path / "ctrl_claim.json"
    claim_raw = json.dumps(
        {"approval_id": approval.approval_id, "request_id": gate_meta["review_request_id"]}
    ).encode("utf-8")
    (unresolved_dir / "call-intent.json").write_bytes(claim_raw)
    ctrl_claim.write_bytes(claim_raw)
    with pytest.raises(ControllerError, match="unresolved; replay denied"):
        _recovery_result(
            unresolved_dir,
            approval,
            dec1,
            worker_ctx,
            tmp_path / "unsettlement.json",
            b"r7-settlement-key",
            "d" * 64,
            ctrl_claim,
        )

    (output_dir / "call-intent.json").write_bytes(claim_raw)
    settled = _recovery_result(
        output_dir,
        approval,
        dec2,
        worker_ctx,
        tmp_path / "settlement.json",
        b"r7-settlement-key",
        "d" * 64,
        ctrl_claim,
        live_decision=dec2,
    )
    if scenario == "confirmed-pre-launch":
        assert settled["pre_launch_failures"] == 1
        assert settled["confirmed_process_launches"] == 0
        assert settled["ambiguous_or_interrupted_outcomes"] == 0
    elif scenario == "ambiguous-stalled-spawn":
        assert settled["pre_launch_failures"] == 0
        assert settled["confirmed_process_launches"] == 0
        assert settled["ambiguous_or_interrupted_outcomes"] == 1
    else:
        assert settled["pre_launch_failures"] == 0
        assert settled["confirmed_process_launches"] == 1
        assert settled["ambiguous_or_interrupted_outcomes"] == 1


def test_r7_f1_bootstrap_cli_durable_claim_blocks_replay_and_aligns_recovery(
    tmp_path, monkeypatch, review_case
):
    _, worker_job, workspace, stable = _build_job_bundle(review_case, tmp_path)
    worker = worker_job.review_context
    private = tmp_path / "operator"
    private.mkdir()
    key = private / "synthetic-key.txt"
    key.write_bytes(b"synthetic-local-signing-key")
    package = workspace / "src" / "aipc"
    package.mkdir(parents=True)
    init_file = package / "__init__.py"
    init_file.write_text("def marker():\n    return 42\n", encoding="utf-8")
    baseline = _init_git_worktree(workspace)
    candidate = _init_git_worktree(workspace, "x = 2\n")
    subprocess.run(
        ["git", "clone", "--quiet", "--no-local", str(workspace), str(stable)],
        check=True,
        capture_output=True,
    )
    task = worker.task.model_copy(
        update={
            "task_type": BOOTSTRAP_TASK_TYPE,
            "allowed_tools": [],
            "phase_id": "bootstrap-review",
            "task_id": "review-engine-bootstrap",
        }
    )
    project = worker.project.model_dump(mode="json")
    project["phases"][0]["id"] = task.phase_id
    project["phases"][0]["acceptance_criteria"] = [
        c for c in project["phases"][0]["acceptance_criteria"] if c["required"]
    ]
    state = worker.state.model_copy(
        update={"current_phase": task.phase_id, "active_task_id": task.task_id}
    )
    receipt = CandidateVerificationReceipt(
        candidate_sha=candidate,
        isolation_mode="isolated_subprocess",
        import_origin_verified=True,
        import_origin_report=CandidateImportOriginReport(
            verified=True,
            expected_candidate_src=str(package),
            actual_imported_file=str(init_file),
        ),
        sanitized_env_verified=True,
        exit_code=0,
        passed=True,
        status_code="OK",
        summary="1 passed in 0.01s",
    )
    receipt_path = tmp_path / "verify.json"
    receipt_path.write_text(receipt.model_dump_json(), encoding="utf-8")
    test_log = tmp_path / "pytest.log"
    test_log.write_bytes(b"1 passed in 0.01s\n")
    prep = BootstrapReviewPreparation(
        project=project,
        state=state,
        task=task,
        checkpoint=worker.checkpoint.model_copy(
            update={
                "git_commit": candidate,
                "phase_id": task.phase_id,
                "checkpoint_id": f"phase-{task.phase_id}-attempt-01",
                "git_ref": f"refs/tags/aipc/{task.project_id}/phase-{task.phase_id}/attempt-01",
                "parent_checkpoint": f"phase-{task.phase_id}-pre",
            }
        ),
        phase_stage=worker.phase_stage,
        rules=(),
        evidence_root=str(tmp_path / "bootstrap-ev"),
        bootstrap=BootstrapEvidence(
            task_id=task.task_id,
            author_id="fixture-supervisor",
            author_provider="google_antigravity",
            author_session_id=str(uuid4()),
            baseline_sha=baseline,
            candidate_sha=candidate,
            allowed_paths=("candidate.py",),
            tests=TestSummary(total=1, passed=1, failed=0, skipped=0),
        ),
    )
    grant = private / "grant.json"
    ctrl_file = "tests/_aipc_controller/test_f1_cli.py"
    ctrl_src = private / "test_f1_cli.py"
    ctrl_src.write_bytes(b"from aipc import marker\n\ndef test_f1():\n    assert marker() == 42\n")
    req_cids = tuple(c.id for c in prep.project.phases[0].acceptance_criteria if c.required)
    manifest = build_trusted_harness_manifest(
        project_id=prep.task.project_id,
        milestone_id=BOOTSTRAP_MILESTONE,
        workspace=workspace,
        protected_rel_paths=("candidate.py",),
        protected_harness_globs=tuple(
            p for p in _DEFAULT_PROTECTED_HARNESS_GLOBS if p != "src/aipc/controller/task_queue.py"
        ),
        manifest_id="r7-f1-cli-manifest",
        approval_id="bootstrap-f1-cli",
        approval_evidence_path=grant,
        trusted_manifest_file=private / "f1-harness.json",
        required_criterion_ids=req_cids,
        criterion_test_nodes={cid: (f"{ctrl_file}::test_f1",) for cid in req_cids},
        manifest_authority="stable_controller",
        controller_test_sources={ctrl_file: (ctrl_src, "fixture-ctrl", "f1 cli acceptance")},
    )
    criterion_receipts = TrustedAcceptanceHarnessValidator().execute_and_record_criteria(
        manifest=manifest,
        workspace=workspace,
        candidate_sha=prep.bootstrap.candidate_sha,
        phase_id=prep.task.phase_id,
        task_id=prep.task.task_id,
        attempt=prep.task.attempt,
    )
    execution_logs = {
        rec["receipt"]["log_sha256"]: rec["execution_log"].encode("utf-8")
        for exec_path in private.glob("exec_*.json")
        for rec in [json.loads(exec_path.read_bytes())]
    }
    ctx = build_bootstrap_evidence(
        context=prep,
        verification_receipt_path=receipt_path,
        test_log_path=test_log,
        criterion_receipts=criterion_receipts,
        criterion_manifest=manifest,
        criterion_execution_logs=execution_logs,
    )
    policy = private / "policy.yaml"
    policy.write_bytes(worker_job.trust_context.policy_path.read_bytes())
    claim = private / "claim.json"
    cli_receipt = private / "cli.json"
    gate_receipt = private / f"b02_reviewer_gate_{task.task_id}_att_{task.attempt:02d}.json"
    job = C7ReviewJob.model_validate(
        worker_job.model_dump(mode="json")
        | {
            "review_context": ctx.model_dump(mode="json"),
            "expected_candidate_sha": candidate,
            "worker_agent_id": None,
            "worker_provider_family": None,
            "worker_session_id": None,
            "planner_provider_family": None,
            "planner_session_id": None,
            "explicit_binding_id": "reviewer-codex-strict",
            "cli_receipt_path": str(cli_receipt),
            "gate_config": worker_job.gate_config.model_dump(mode="json")
            | {
                "evidence_output_dir": str(private),
                "independence_policy": "allow_isolated_same_provider_fallback",
                "max_prompt_bytes": 262144,
            },
            "trust_context": worker_job.trust_context.model_dump(mode="json")
            | {
                "policy_path": str(policy),
                "trusted_external_root": str(private),
                "approval_path": str(grant),
                "expected_approval_id": "bootstrap-f1-cli",
                "expected_milestone_id": BOOTSTRAP_MILESTONE,
            },
            "task_contract": worker_job.task_contract.model_dump(mode="json")
            | {
                "phase_id": task.phase_id,
                "task_id": task.task_id,
                "milestone_id": BOOTSTRAP_MILESTONE,
                "title": "F1 CLI stalled spawn",
                "objective": "Verify ReviewStore/Gate/CLI/claim consistency",
                "in_scope": ["candidate.py"],
                "approval_id": "bootstrap-f1-cli",
                "approval_evidence_path": str(grant),
                "max_attempts": 1,
            },
        }
    )
    job_path = private / "job.json"
    job_path.write_text(job.model_dump_json(), encoding="utf-8")
    issued, expires = datetime_utc_now()
    approval = BootstrapReviewAuthority(
        commander_id="K.TRITOD",
        approval_id="bootstrap-f1-cli",
        project_id=task.project_id,
        phase_id=task.phase_id,
        task_id=task.task_id,
        issued_at=issued,
        expires_at=expires,
        context_sha256=digest(ctx),
        job_sha256=digest(job),
        harness_sha256=digest(manifest),
    )
    signed = sign_bootstrap_review_authority(approval, key, forbidden_roots=(workspace, stable))
    raw_grant = signed.model_dump_json().encode("utf-8")
    grant.write_bytes(raw_grant)
    trust = BootstrapReviewTrust(
        grant_path=grant,
        grant_sha256=sha256_hex(raw_grant),
        hmac_key_path=key,
        expected_commander_id="K.TRITOD",
        gate_receipt_path=gate_receipt,
        cli_receipt_path=cli_receipt,
        invocation_claim_path=claim,
        excluded_roots=(workspace, stable),
    )
    spec_path = private / "trust.json"
    raw_spec = trust.model_dump_json().encode("utf-8")
    spec_path.write_bytes(raw_spec)
    spec_sha = sha256_hex(raw_spec)

    spawn_calls = 0
    release = asyncio.Event()

    async def stalled_spawn(*args, **kwargs):
        nonlocal spawn_calls
        spawn_calls += 1
        await release.wait()
        raise AssertionError("unreachable")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", stalled_spawn)

    async def bounded_exec(argv, cwd, env, stdin_text, timeout, *, on_launch=None):
        return await _run_sanitized_subprocess_exec(
            argv,
            cwd,
            env,
            stdin_text,
            0.04,
            on_launch=on_launch,
            cleanup_timeout_seconds=0.04,
        )

    factory = build_cli_subscription_reviewer_transport_factory(
        subprocess_exec=bounded_exec,
        codex_executable=tmp_path / "fake-codex.exe",
        require_codex_session=True,
    )
    code, cli_rec = run_subscription_reviewer_job(
        job_path,
        bootstrap_trust=(spec_path, spec_sha),
        runtime_probe=lambda: _probe(codex_ok=True, agy_ok=True),
        transport_factory=factory,
    )
    assert code == EXIT_REVISE_OR_BLOCKED
    assert cli_rec is not None and cli_rec.gate_outcome == "BLOCKED"
    assert cli_rec.session_isolation_audit.rejection_code == "REVIEWER_CLEANUP_UNCONFIRMED"
    assert cli_rec.canonical_review.metadata["error_code"] == "cleanup_unconfirmed"
    assert cli_rec.canonical_review.metadata["pre_launch_failure"] is False
    assert cli_rec.canonical_review.metadata["launch_confirmed"] is False
    assert cli_rec.canonical_review.metadata["spawn_ambiguous"] is True

    store_records = list((private / "llm_reviews").rglob("record.json"))
    assert len(store_records) == 1
    store_rec = AuditRecord.model_validate_json(store_records[0].read_text(encoding="utf-8"))
    store_meta = store_rec.review.metadata
    gate_data = json.loads(gate_receipt.read_text(encoding="utf-8"))
    gate_meta = gate_data["review_result"]["metadata"]
    assert store_meta.items() <= gate_meta.items()
    assert gate_meta == cli_rec.canonical_review.metadata
    for key_name in (
        "error_code",
        "pre_launch_failure",
        "launch_confirmed",
        "spawn_ambiguous",
        "review_request_id",
    ):
        assert (
            store_meta[key_name]
            == gate_meta[key_name]
            == cli_rec.canonical_review.metadata[key_name]
        )
    assert claim.is_file()
    assert spawn_calls == 1

    # Durable claim prevents any duplicate dispatch on retry/recovery.
    with bootstrap_review_trust(spec_path, spec_sha), bound_bootstrap_job(digest(job)):
        with pytest.raises(FileExistsError):
            claim_bootstrap_review(ctx)
    replay_code, replay_rec = run_subscription_reviewer_job(
        job_path,
        bootstrap_trust=(spec_path, spec_sha),
        runtime_probe=lambda: _probe(codex_ok=True, agy_ok=True),
        transport_factory=factory,
    )
    assert replay_code != 0 and replay_rec is None
    assert spawn_calls == 1


def datetime_utc_now():
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)
    return now - timedelta(minutes=1), now + timedelta(hours=1)


def sha256_hex(raw: bytes) -> str:
    import hashlib

    return hashlib.sha256(raw).hexdigest()
