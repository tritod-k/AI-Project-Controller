"""Focused unit tests for signed CLI identity binding, opt-in native binaries, and dispatch."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
from tests.llm.support import proposal
from tests.review.conftest import review_case as review_case
from tests.unit.test_b02_subscription_reviewer_gate import b02_ctx as b02_ctx

import aipc.adapters.gemini.doctor as doctor
import aipc.adapters.subscription_qualification as sq
import aipc.adapters.subscription_worker as sw
import aipc.controller.plan_runner as plan_runner
import aipc.review.subscription_reviewer_gate as gate
from aipc.agents.role_registry import RoleSelectionRequest, build_default_subscription_role_registry
from aipc.controller.errors import ControllerError
from aipc.provider_identity import IdentityPolicy, RoleIdentity
from aipc.review import IndependentSubscriptionReviewerGate, SubscriptionReviewerGateConfig
from aipc.review.llm import LLMReviewError
from aipc.review.llm.models import _approved_reviewer_deadline


def _fake_bin(path: Path, payload: bytes = b"signed-cli-binary") -> tuple[Path, str]:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    path.chmod(0o755)
    resolved = path.resolve()
    return resolved, hashlib.sha256(payload).hexdigest()


def _codex_exe_name() -> str:
    return "codex.exe" if os.name == "nt" else "codex"


def _agy_exe_name() -> str:
    return "agy.exe" if os.name == "nt" else "agy"


def test_controller_signed_identity_binding_and_argv_dispatch(
    b02_ctx: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Signed IdentityPolicy selects role-specific binaries/models via qualification and argv."""
    doctor._cli_compat_cache.clear()
    home = tmp_path / "home"
    (home / ".gemini" / "antigravity").mkdir(parents=True)
    (home / ".codex").mkdir(parents=True)
    (home / ".codex" / "auth.json").write_text('{"present": true}', encoding="utf-8")

    agy_exe, agy_sha = _fake_bin(tmp_path / "opt_agy" / _agy_exe_name(), b"agy-signed-v2")
    codex_exe, codex_sha = _fake_bin(tmp_path / "opt_codex" / _codex_exe_name(), b"codex-npm-v2")
    shadow_dir = tmp_path / "path_shadow"
    _fake_bin(shadow_dir / _agy_exe_name(), b"shadow-agy")
    _fake_bin(shadow_dir / _codex_exe_name(), b"shadow-codex")
    monkeypatch.setenv("PATH", f"{shadow_dir}{os.pathsep}{os.environ.get('PATH', '')}")

    monkeypatch.setattr(sq, "_codex_package_binding", lambda: None)
    monkeypatch.setattr(sq, "_is_bundled_codex_path", lambda _p: False)
    monkeypatch.setattr(
        sq,
        "_probe_codex_sdk_and_bundled_binary",
        lambda: (True, "0.160.0", None),
    )

    probe_calls: list[list[str]] = []
    real_run = subprocess.run

    def mock_probe(argv, **kwargs):
        if argv and Path(argv[0]).name.lower() in ("git", "git.exe"):
            return real_run(argv, **kwargs)
        probe_calls.append(list(argv))
        exe = Path(argv[0])
        cmd = argv[1:]
        if exe == agy_exe and cmd == ["--version"]:
            return subprocess.CompletedProcess(argv, 0, stdout="1.9.0\n", stderr="")
        if exe == agy_exe and cmd == ["-h"]:
            flags = (
                "--sandbox --mode --settings --output-format --disable-slash-commands -p --model"
            )
            return subprocess.CompletedProcess(argv, 0, stdout=flags, stderr="")
        if exe == agy_exe and cmd == ["models"]:
            return subprocess.CompletedProcess(
                argv, 0, stdout="gemini-4.5-pro\tGemini 4.5 Pro\n", stderr=""
            )
        if exe == codex_exe and cmd == ["--version"]:
            return subprocess.CompletedProcess(argv, 0, stdout="codex-cli 0.172.0\n", stderr="")
        if exe == codex_exe and cmd == ["exec", "--help"]:
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout="--ephemeral --json --output-schema -s -m --ignore-user-config",
                stderr="",
            )
        if exe == codex_exe and cmd == ["debug", "--help"]:
            return subprocess.CompletedProcess(argv, 0, stdout="models", stderr="")
        if exe == codex_exe and cmd == ["debug", "models"]:
            payload = {"models": [{"slug": "gpt-5.4-codex", "visibility": "list"}]}
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")
        raise AssertionError(f"Unexpected or shadowed probe argv: {argv}")

    monkeypatch.setattr(doctor.subprocess, "run", mock_probe)
    monkeypatch.setattr(sq.subprocess, "run", mock_probe)

    worker_timeout, reviewer_timeout = plan_runner.operational_timeouts(
        {
            "timeout_policy": "v1.4.2",
            "worker_timeout_seconds": 1800,
            "reviewer_timeout_seconds": 1800,
        }
    )
    assert (worker_timeout, reviewer_timeout) == (1800, 1800)

    policy = IdentityPolicy(
        version="native-cli-v1",
        worker=RoleIdentity(
            assurance="SELECTOR_BOUND",
            provider="gemini-antigravity",
            model="gemini-4.5-pro",
            executable=str(agy_exe),
            sha256=agy_sha,
            version="1.9.0",
            deadline=worker_timeout,
        ),
        reviewer=RoleIdentity(
            assurance="STRICT",
            provider="codex",
            model="gpt-5.4-codex",
            executable=str(codex_exe),
            sha256=codex_sha,
            version="0.172.0",
            deadline=reviewer_timeout,
        ),
    )

    suite = sq.qualify_all_subscription_runtimes(
        operating_profile="subscription_only",
        home_dir=home,
        discover_models=True,
        identity_policy=policy,
    )
    agy_rep = suite.providers["gemini-antigravity"]
    codex_rep = suite.providers["codex"]
    assert agy_rep.cli_identity == (str(agy_exe), agy_sha)
    assert codex_rep.cli_identity == (str(codex_exe), codex_sha)
    assert codex_rep.sdk_version == "0.160.0"
    assert codex_rep.runtime_version == "0.172.0"

    diag = sq.format_runtime_diagnostic_report(codex_rep, role="reviewer", selector="gpt-5.4-codex")
    assert diag["source"] == "trusted_native_npm"
    assert diag["observed_versions"] == {"sdk_version": "0.160.0", "runtime_version": "0.172.0"}

    policy.worker.require_runtime(
        agy_rep, "gemini-antigravity", "gemini-4.5-pro", 1800, role="worker"
    )
    policy.reviewer.require_runtime(codex_rep, "codex", "gpt-5.4-codex", 1800, role="reviewer")

    worker_invoker = sw.bind_subscription_worker("gemini-antigravity", "gemini-4.5-pro", agy_rep)
    assert worker_invoker.keywords["binding"] == (agy_exe, agy_sha)

    reg = plan_runner._build_role_registry(
        reviewer_provider="codex",
        reviewer_family="openai_codex",
        reviewer_auth_mode="codex_subscription",
        reviewer_model="gpt-5.4-codex",
        binding_id="reviewer-native-strict",
        qualification=codex_rep,
    )
    sel = reg.resolve(
        RoleSelectionRequest(
            role="reviewer",
            explicit_binding_id="reviewer-native-strict",
            explicit_model_id="gpt-5.4-codex",
            worker_provider_family="google_antigravity",
        )
    )
    assert sel.outcome == "SELECTED" and sel.selected_binding is not None

    subject = b02_ctx
    captured_requests: list[Any] = []
    orig_assemble = gate._assemble_defensive_reviewer_prompt

    def capture_prompt(req: Any) -> str:
        captured_requests.append(req)
        return orig_assemble(req)

    monkeypatch.setattr(gate, "_assemble_defensive_reviewer_prompt", capture_prompt)

    thread_uuid = "11111111-1111-4111-8111-111111111111"
    launched_argv: list[list[str]] = []

    async def fake_spawn(*argv, **kwargs):
        launched_argv.append(list(argv))
        assert len(captured_requests) == 1
        review_body = json.dumps(proposal(captured_requests[0], status="PASS"))
        codex_stdout = "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": thread_uuid}),
                json.dumps({"type": "turn.started", "thread_id": thread_uuid}),
                json.dumps(
                    {
                        "type": "item.started",
                        "thread_id": thread_uuid,
                        "item": {"id": "m1", "type": "agent_message", "thread_id": thread_uuid},
                    }
                ),
                json.dumps(
                    {
                        "type": "item.completed",
                        "thread_id": thread_uuid,
                        "item": {
                            "id": "m1",
                            "type": "agent_message",
                            "text": review_body,
                            "model": "gpt-5.4-codex",
                            "thread_id": thread_uuid,
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "turn.completed",
                        "thread_id": thread_uuid,
                        "usage": {
                            "input_tokens": 10,
                            "cached_input_tokens": 0,
                            "output_tokens": 5,
                            "reasoning_output_tokens": 0,
                        },
                    }
                ),
            ]
        )

        class _Proc:
            returncode = 0

            async def communicate(self, input=None):
                return codex_stdout.encode("utf-8"), b""

        return _Proc()

    monkeypatch.setattr(gate.asyncio, "create_subprocess_exec", fake_spawn)
    factory = gate.qualified_reviewer_transport_factory(codex_rep, policy=policy)
    with _approved_reviewer_deadline(reviewer_timeout):
        runner = IndependentSubscriptionReviewerGate(
            config=SubscriptionReviewerGateConfig(
                candidate_worktree=subject.task.workspace,
                evidence_output_dir=str(tmp_path / "rev_audit"),
                timeout_seconds=1800,
                max_provider_invocations=1,
            ),
            role_registry=reg,
            transport_factory=factory,
        )
        decision = runner.evaluate(
            subject,
            expected_candidate_sha=subject.checkpoint.git_commit,
            explicit_binding_id="reviewer-native-strict",
        )
    assert decision.gate_outcome == "PASS"
    assert len(launched_argv) == 1
    assert launched_argv[0][0] == str(codex_exe)
    assert "--ignore-user-config" in launched_argv[0]
    assert launched_argv[0][launched_argv[0].index("-m") + 1] == "gpt-5.4-codex"


def test_missing_and_mismatched_digest_block_before_any_probe_and_explain(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing or mismatched digest fails before any subprocess probe with clear diagnostics."""
    doctor._cli_compat_cache.clear()
    home = tmp_path / "home"
    (home / ".gemini" / "antigravity").mkdir(parents=True)
    (home / ".codex").mkdir(parents=True)
    (home / ".codex" / "auth.json").write_text('{"present": true}', encoding="utf-8")

    codex_exe, codex_sha = _fake_bin(tmp_path / _codex_exe_name(), b"codex-real")
    agy_exe, _ = _fake_bin(tmp_path / _agy_exe_name(), b"agy-real")
    monkeypatch.setattr(sq, "_is_bundled_codex_path", lambda _p: False)
    monkeypatch.setattr(sq, "_probe_codex_sdk_and_bundled_binary", lambda: (True, "0.160.0", None))

    calls: list[list[str]] = []

    def forbid_run(argv, **kwargs):
        calls.append(list(argv))
        raise AssertionError(f"Subprocess probe must not run: {argv}")

    monkeypatch.setattr(doctor.subprocess, "run", forbid_run)
    monkeypatch.setattr(sq.subprocess, "run", forbid_run)

    missing_digest_report = sq.qualify_codex_subscription_runtime(
        home_dir=home,
        trusted_native_executable=codex_exe,
        expected_cli_sha256=None,
        discover_models=True,
    )
    assert missing_digest_report.eligibility_state == "BLOCKED"
    assert calls == []
    diag = sq.format_runtime_diagnostic_report(missing_digest_report)
    assert diag["eligibility_state"] == "BLOCKED"
    assert any("SHA-256" in f for f in diag["failures"])

    bad_sha = "0" * 64
    assert bad_sha != codex_sha
    mismatch_codex = sq.qualify_codex_subscription_runtime(
        home_dir=home,
        trusted_native_executable=codex_exe,
        expected_cli_sha256=bad_sha,
        discover_models=True,
    )
    assert mismatch_codex.eligibility_state == "BLOCKED"
    assert calls == []

    mismatch_agy = sq.qualify_antigravity_subscription_runtime(
        home_dir=home,
        executable=agy_exe,
        expected_cli_sha256=bad_sha,
        discover_models=True,
    )
    assert mismatch_agy.eligibility_state == "BLOCKED"
    assert calls == []


def test_invalid_bundle_never_reinterpreted_as_external_and_no_shim_or_conflict(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bundled path with broken RECORD is never trusted_native_npm; shims/conflicts fail."""
    home = tmp_path / "home"
    (home / ".gemini" / "antigravity").mkdir(parents=True)
    (home / ".codex").mkdir(parents=True)
    (home / ".codex" / "auth.json").write_text('{"present": true}', encoding="utf-8")

    bundled_exe, bundled_sha = _fake_bin(
        tmp_path / "site-packages" / "codex_cli_bin" / "bin" / _codex_exe_name(),
        b"tampered-bundle",
    )
    monkeypatch.setattr(sq, "_is_bundled_codex_path", lambda p: Path(p) == bundled_exe)
    monkeypatch.setattr(sq, "_codex_package_binding", lambda: None)
    monkeypatch.setattr(
        sq, "_probe_codex_sdk_and_bundled_binary", lambda: (True, "0.160.0", str(bundled_exe))
    )

    with pytest.raises(ValueError, match="bundled wheel binary"):
        sq.validate_trusted_native_executable(bundled_exe, expected_sha256=bundled_sha)

    agy_exe, agy_sha = _fake_bin(tmp_path / _agy_exe_name(), b"agy-ok")
    monkeypatch.setattr(
        doctor.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a[0], 0, stdout="1.5.30\n", stderr=""),
    )
    policy_bundled = IdentityPolicy(
        version="native-cli-v1",
        worker=RoleIdentity(
            assurance="SELECTOR_BOUND",
            provider="gemini-antigravity",
            model="gemini-4-hydrogen-medium",
            executable=str(agy_exe),
            sha256=agy_sha,
            version="1.5.30",
            deadline=60,
        ),
        reviewer=RoleIdentity(
            assurance="STRICT",
            provider="codex",
            model="gpt-5.3-codex",
            executable=str(bundled_exe),
            sha256=bundled_sha,
            version="0.160.0",
            deadline=60,
        ),
    )
    suite = sq.qualify_all_subscription_runtimes(home_dir=home, identity_policy=policy_bundled)
    assert suite.providers["codex"].eligibility_state == "BLOCKED"
    assert suite.providers["codex"].account_independent_metadata["runtime_source"] == "wheel_record"

    shim = tmp_path / "codex.cmd"
    shim.write_text("@echo off\r\n", encoding="utf-8")
    shim_sha = hashlib.sha256(shim.read_bytes()).hexdigest()
    with pytest.raises(ValueError, match="shell wrapper"):
        sq.validate_trusted_native_executable(shim, expected_sha256=shim_sha)

    codex_a, sha_a = _fake_bin(tmp_path / "a" / _codex_exe_name(), b"codex-a")
    codex_b, sha_b = _fake_bin(tmp_path / "b" / _codex_exe_name(), b"codex-b")
    conflicting = IdentityPolicy(
        version="native-cli-v1",
        worker=RoleIdentity(
            assurance="STRICT",
            provider="codex",
            model="gpt-5.3-codex",
            executable=str(codex_a),
            sha256=sha_a,
            version="0.165.0",
            deadline=60,
        ),
        reviewer=RoleIdentity(
            assurance="STRICT",
            provider="codex",
            model="gpt-5.3-codex",
            executable=str(codex_b),
            sha256=sha_b,
            version="0.165.0",
            deadline=60,
        ),
    )
    with pytest.raises(ValueError, match="Conflicting role bindings"):
        sq.qualify_all_subscription_runtimes(home_dir=home, identity_policy=conflicting)


def test_negative_pinned_flags_and_replacement_refusal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fully pinned binaries missing required flags fail closed; post-qual drift refuses launch."""
    doctor._cli_compat_cache.clear()
    home = tmp_path / "home"
    (home / ".gemini" / "antigravity").mkdir(parents=True)
    (home / ".codex").mkdir(parents=True)
    (home / ".codex" / "auth.json").write_text('{"present": true}', encoding="utf-8")

    codex_exe, codex_sha = _fake_bin(tmp_path / _codex_exe_name(), b"codex-missing-flags")
    agy_exe, agy_sha = _fake_bin(tmp_path / _agy_exe_name(), b"agy-missing-flags")
    monkeypatch.setattr(sq, "_is_bundled_codex_path", lambda _p: False)
    monkeypatch.setattr(sq, "_probe_codex_sdk_and_bundled_binary", lambda: (True, "0.160.0", None))

    def missing_flag_run(argv, **kwargs):
        exe = Path(argv[0])
        cmd = argv[1:]
        if exe == agy_exe and cmd == ["--version"]:
            return subprocess.CompletedProcess(argv, 0, stdout="1.9.5\n", stderr="")
        if exe == agy_exe and cmd == ["-h"]:
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout="--sandbox --mode --settings --output-format --disable-slash-commands",
                stderr="",
            )
        if exe == codex_exe and cmd == ["--version"]:
            return subprocess.CompletedProcess(argv, 0, stdout="codex-cli 0.175.0\n", stderr="")
        if exe == codex_exe and cmd == ["exec", "--help"]:
            return subprocess.CompletedProcess(argv, 0, stdout="--ephemeral --json", stderr="")
        raise AssertionError(f"Unexpected probe: {argv}")

    monkeypatch.setattr(doctor.subprocess, "run", missing_flag_run)
    monkeypatch.setattr(sq.subprocess, "run", missing_flag_run)

    agy_bad = sq.qualify_antigravity_subscription_runtime(
        home_dir=home,
        executable=agy_exe,
        expected_cli_sha256=agy_sha,
        discover_models=True,
    )
    assert agy_bad.eligibility_state == "BLOCKED"
    assert any("unqualified agy version" in r and "--model" in r for r in agy_bad.reasons)

    codex_bad = sq.qualify_codex_subscription_runtime(
        home_dir=home,
        trusted_native_executable=codex_exe,
        expected_cli_sha256=codex_sha,
        discover_models=True,
    )
    assert codex_bad.eligibility_state == "BLOCKED"
    assert any("--output-schema" in r for r in codex_bad.reasons)

    # Replacement after qualification refuses worker and reviewer launch with 0 spawns
    agy_exe.write_bytes(b"replaced-agy")
    agy_exe.chmod(0o755)
    worker_report = sq.ProviderRuntimeQualificationReport(
        provider_id="gemini-antigravity",
        provider_family="google_antigravity",
        auth_mode="antigravity_subscription",
        eligibility_state="QUALIFIED",
        available=True,
        cli_executable=str(agy_exe),
        cli_identity=(str(agy_exe), agy_sha),
        runtime_version="1.9.5",
        subscription_auth_present=True,
        supported_model_ids=("gemini-4.5-pro",),
        model_eligibility={"gemini-4.5-pro": "QUALIFIED"},
        account_independent_metadata={"runtime_source": "agy_cli", "secret_read_performed": False},
        surfaces=sq.SurfaceCapabilitySummary(
            desktop_ui_present=False,
            cli_headless_present=True,
            sdk_present=False,
            headless_worker_supported=True,
            headless_reviewer_supported=True,
            headless_planner_supported=True,
        ),
        sandbox_constraints=sq.SandboxConstraintSummary(
            os_kernel_sandbox_verified=False,
            workspace_isolation_mode="filesystem_only_deny_rules",
            allowed_modes=("plan", "accept-edits"),
            shell_execution="BLOCKED",
            git_execution="BLOCKED",
            network_access="BLOCKED",
        ),
        capability_evidence={"filesystem_read": "AVAILABLE", "filesystem_write": "AVAILABLE"},
        role_eligibility={"planner": "QUALIFIED", "worker": "QUALIFIED", "reviewer": "QUALIFIED"},
    )
    with pytest.raises(ControllerError):
        sw.bind_subscription_worker("gemini-antigravity", "gemini-4.5-pro", worker_report)
    with pytest.raises(LLMReviewError, match="response_identity"):
        gate.qualified_reviewer_transport_factory(worker_report)

    spawn_called = False

    async def fail_spawn(*args, **kwargs):
        nonlocal spawn_called
        spawn_called = True
        raise AssertionError("Must not spawn drifted binary")

    monkeypatch.setattr(gate.asyncio, "create_subprocess_exec", fail_spawn)
    with pytest.raises(LLMReviewError, match="response_identity"):
        asyncio.run(
            gate._run_sanitized_subprocess_exec(
                [str(agy_exe), "--version"],
                tmp_path,
                {},
                None,
                5.0,
                executable_binding=(agy_exe, agy_sha),
            )
        )
    assert spawn_called is False


def test_upgrade_then_revert_and_selector_bound_unverified_preservation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Upgrading to unseen version+model and reverting both qualify; missing proof is UNVERIFIED."""
    home = tmp_path / "home"
    (home / ".gemini" / "antigravity").mkdir(parents=True)
    (home / ".codex").mkdir(parents=True)
    (home / ".codex" / "auth.json").write_text('{"present": true}', encoding="utf-8")

    codex_exe, codex_sha = _fake_bin(tmp_path / _codex_exe_name(), b"codex-upgrade-test")
    monkeypatch.setattr(sq, "_is_bundled_codex_path", lambda _p: False)
    monkeypatch.setattr(sq, "_probe_codex_sdk_and_bundled_binary", lambda: (True, "0.160.0", None))

    state = {"ver": "0.175.0", "model": "gpt-5.4-codex"}

    def mock_run(argv, **kwargs):
        cmd = argv[1:]
        if cmd == ["--version"]:
            return subprocess.CompletedProcess(
                argv, 0, stdout=f"codex-cli {state['ver']}\n", stderr=""
            )
        if cmd == ["exec", "--help"]:
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout="--ephemeral --json --output-schema -s -m --ignore-user-config",
                stderr="",
            )
        if cmd == ["debug", "--help"]:
            return subprocess.CompletedProcess(argv, 0, stdout="models", stderr="")
        if cmd == ["debug", "models"]:
            payload = {"models": [{"slug": state["model"], "visibility": "list"}]}
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")
        raise AssertionError(f"Unexpected argv: {argv}")

    monkeypatch.setattr(sq.subprocess, "run", mock_run)

    upgraded = sq.qualify_codex_subscription_runtime(
        home_dir=home,
        trusted_native_executable=codex_exe,
        expected_cli_sha256=codex_sha,
        discover_models=True,
    )
    assert upgraded.eligibility_state == "QUALIFIED"
    assert upgraded.supported_model_ids == ("gpt-5.4-codex",)

    # Missing model from discovery fails selection
    reg_up = build_default_subscription_role_registry((sq.to_runtime_observation(upgraded),))
    assert (
        reg_up.resolve(
            RoleSelectionRequest(role="reviewer", explicit_model_id="gpt-5.4-codex")
        ).outcome
        == "SELECTED"
    )
    assert (
        reg_up.resolve(
            RoleSelectionRequest(role="reviewer", explicit_model_id="gpt-5.3-codex")
        ).outcome
        == "NO_ELIGIBLE_BINDING"
    )

    # Revert to baseline version & model
    state["ver"] = "0.160.0"
    state["model"] = "gpt-5.3-codex"
    reverted = sq.qualify_codex_subscription_runtime(
        home_dir=home,
        trusted_native_executable=codex_exe,
        expected_cli_sha256=codex_sha,
        discover_models=True,
    )
    assert reverted.eligibility_state == "QUALIFIED"
    assert reverted.runtime_version == "0.160.0"
    assert reverted.supported_model_ids == ("gpt-5.3-codex",)

    # Absent backend proof remains UNVERIFIED for SELECTOR_BOUND
    agy_exe, agy_sha = _fake_bin(tmp_path / _agy_exe_name(), b"agy-selector")
    sel_id = RoleIdentity(
        assurance="SELECTOR_BOUND",
        provider="gemini-antigravity",
        model="gemini-4.5-pro",
        executable=str(agy_exe),
        sha256=agy_sha,
        version="1.9.0",
        deadline=1800,
    )
    frames = [{"status": "SUCCESS", "conversation_id": "w-1", "response": "done"}]
    assert sel_id.inspect_response(frames, "worker") == ("w-1", "UNVERIFIED")


def test_worker_signed_argv_dispatch_and_mismatch_refusal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Worker transports pass role-specific path/options in argv and refuse mismatches."""
    from aipc.domain.models import TaskRequest

    agy_exe, agy_sha = _fake_bin(tmp_path / _agy_exe_name(), b"agy-worker-bin")
    codex_exe, codex_sha = _fake_bin(tmp_path / _codex_exe_name(), b"codex-worker-bin")
    worktree = tmp_path / "wt"
    worktree.mkdir()

    agy_id = RoleIdentity(
        assurance="SELECTOR_BOUND",
        provider="gemini-antigravity",
        model="gemini-4.5-pro",
        executable=str(agy_exe),
        sha256=agy_sha,
        version="1.9.0",
        deadline=1800,
    )
    codex_id = RoleIdentity(
        assurance="STRICT",
        provider="codex",
        model="gpt-5.4-codex",
        executable=str(codex_exe),
        sha256=codex_sha,
        version="0.172.0",
        deadline=1800,
    )

    captured: list[list[str]] = []

    async def fake_owned(
        task,
        config,
        env,
        resolved_model,
        argv,
        ev_dir,
        *,
        codex=False,
        identity=None,
    ):
        captured.append(list(argv))
        return sw.WorkerInvocationResponse(
            session_id="11111111-1111-4111-8111-111111111111",
            model_used="UNVERIFIED" if not codex else resolved_model,
            raw_output_ref=str(ev_dir / "out.json"),
        )

    monkeypatch.setattr(sw, "_owned_worker_cli", fake_owned)

    task = TaskRequest(
        schema_version="1.0",
        task_id="t-compat-1",
        project_id="proj-1",
        phase_id="p-1",
        attempt=1,
        task_type="implementation",
        prompt="Implement bounded change.",
        workspace=str(worktree),
        allowed_tools=["filesystem"],
        forbidden_actions=["shell", "git", "network", "mcp"],
        timeout_seconds=1800,
    )

    agy_cfg = sw.SubscriptionWorkerConfig(
        operating_profile="subscription_only",
        provider_id="gemini-antigravity",
        auth_mode="antigravity_subscription",
        model_requested="gemini-4.5-pro",
        candidate_worktree=str(worktree),
        evidence_output_dir=str(tmp_path / "ev_agy"),
    )
    asyncio.run(
        sw.invoke_antigravity_cli_worker(
            task,
            agy_cfg,
            {},
            "gemini-4.5-pro",
            binding=(agy_exe, agy_sha),
            identity=agy_id,
        )
    )
    assert captured[-1][0] == str(agy_exe)
    assert captured[-1][captured[-1].index("--model") + 1] == "gemini-4.5-pro"

    codex_cfg = sw.SubscriptionWorkerConfig(
        operating_profile="subscription_only",
        provider_id="codex",
        auth_mode="codex_subscription",
        model_requested="gpt-5.4-codex",
        candidate_worktree=str(worktree),
        evidence_output_dir=str(tmp_path / "ev_codex"),
    )
    asyncio.run(
        sw.invoke_codex_cli_worker(
            task,
            codex_cfg,
            {},
            "gpt-5.4-codex",
            binding=(codex_exe, codex_sha),
            identity=codex_id,
        )
    )
    assert captured[-1][0] == str(codex_exe)
    assert captured[-1][captured[-1].index("-m") + 1] == "gpt-5.4-codex"
    assert "--ignore-user-config" in captured[-1]

    calls_before_mismatch = len(captured)
    with pytest.raises(ControllerError, match="Signed Worker executable binding mismatch"):
        asyncio.run(
            sw.invoke_codex_cli_worker(
                task,
                codex_cfg,
                {},
                "gpt-5.4-codex",
                binding=(codex_exe, "0" * 64),
                identity=codex_id,
            )
        )
    assert len(captured) == calls_before_mismatch
