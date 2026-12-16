"""Focused offline tests for dynamic provider/model compatibility and RoleIdentity."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path

import pytest

import aipc.adapters.gemini.doctor as agy_doctor
import aipc.adapters.subscription_qualification as sub_qual
from aipc.adapters.gemini.doctor import (
    AntigravityQualificationResult,
    is_compatible_agy_version,
    qualify_antigravity_runtime,
)
from aipc.adapters.subscription_qualification import (
    QUALIFIED_ANTIGRAVITY_HEADLESS_MODELS,
    QUALIFIED_CODEX_SUBSCRIPTION_MODELS,
    ProviderRuntimeQualificationReport,
    _parse_agy_models_tsv,
    _parse_codex_models_json,
    codex_binary_matches,
    discover_subscription_models,
    qualify_antigravity_subscription_runtime,
    qualify_codex_subscription_runtime,
)
from aipc.adapters.subscription_worker import bind_subscription_worker
from aipc.controller.errors import ControllerError
from aipc.provider_identity import IdentityPolicy, RoleIdentity


def _make_fake_binary(tmp_path: Path, name: str, payload: bytes) -> tuple[Path, str]:
    binary = tmp_path / name
    binary.write_bytes(payload)
    binary.chmod(0o755)
    resolved = binary.resolve()
    digest = hashlib.file_digest(resolved.open("rb"), "sha256").hexdigest()
    return resolved, digest


def _make_report(
    provider_id: str,
    executable: Path,
    digest: str,
    *,
    version: str,
    models: tuple[str, ...],
    role_overrides: dict[str, str] | None = None,
    headless_worker: bool = True,
    headless_reviewer: bool = True,
) -> ProviderRuntimeQualificationReport:
    is_codex = provider_id == "codex"
    roles = {"planner": "QUALIFIED", "worker": "QUALIFIED", "reviewer": "QUALIFIED"}
    if role_overrides:
        roles.update(role_overrides)
    return ProviderRuntimeQualificationReport(
        provider_id=provider_id,
        provider_family="openai_codex" if is_codex else "google_antigravity",
        auth_mode="codex_subscription" if is_codex else "antigravity_subscription",
        eligibility_state="QUALIFIED",
        available=True,
        cli_executable=str(executable),
        cli_identity=(str(executable), digest),
        runtime_version=version,
        sdk_version="0.160.0" if is_codex else None,
        subscription_auth_present=True,
        supported_model_ids=models,
        account_independent_metadata={"secret_read_performed": False},
        surfaces={
            "desktop_ui_present": False,
            "cli_headless_present": True,
            "sdk_present": is_codex,
            "headless_worker_supported": headless_worker,
            "headless_reviewer_supported": headless_reviewer,
            "headless_planner_supported": True,
        },
        sandbox_constraints={
            "os_kernel_sandbox_verified": is_codex,
            "workspace_isolation_mode": "codex_sdk" if is_codex else "filesystem_only",
            "allowed_modes": ("read_only",) if is_codex else ("plan", "accept-edits"),
            "shell_execution": "SANDBOXED" if is_codex else "BLOCKED",
            "git_execution": "SANDBOXED" if is_codex else "BLOCKED",
            "network_access": "BLOCKED",
        },
        capability_evidence={"filesystem_read": "AVAILABLE"},
        role_eligibility=roles,
    )


def test_agy_models_tsv_real_shape_and_fail_closed() -> None:
    tsv = (
        "gemini-4-hydrogen-medium\tGemini 4 Hydrogen (Medium)\n"
        "gemini-4.5-pro-high\tGemini 4.5 Pro (High)\n"
    )
    assert _parse_agy_models_tsv(tsv) == (
        "gemini-4-hydrogen-medium",
        "gemini-4.5-pro-high",
    )

    for bad in (
        "",
        "   \n",
        "gemini-4-hydrogen-medium\n",
        "gemini-4-hydrogen-medium\tLabel\textra\n",
        "gemini-4-hydrogen-medium\t   \n",
        "bad id\tLabel\n",
        "UNVERIFIED\tLabel\n",
        "dup-id\tOne\ndup-id\tTwo\n",
        "gemini-4-hydrogen-medium\tLabel\n\ngemini-4.5-pro-high\tLabel 2\n",
    ):
        with pytest.raises(ValueError):
            _parse_agy_models_tsv(bad)


def test_codex_models_json_visible_vs_hidden_and_malformed() -> None:
    payload = json.dumps(
        {
            "models": [
                {"slug": "gpt-5.3-codex", "visibility": "list", "enabled": True},
                {"slug": "gpt-hidden", "visibility": "hidden"},
                {"slug": "gpt-flag-off", "visible": False},
                {"slug": "gpt-flag-hidden", "hidden": True},
                {"slug": "gpt-disabled", "enabled": False},
                {"slug": "gpt-unavail", "available": False},
                {"id": "gpt-5.4-codex", "visibility": "list", "available": True},
            ]
        }
    )
    assert _parse_codex_models_json(payload) == ("gpt-5.3-codex", "gpt-5.4-codex")

    for bad in (
        "",
        "{}",
        '{"models": "not-a-list"}',
        '{"models": [123]}',
        '{"models": [{"slug": "a", "id": "b"}]}',
        '{"models": [{"slug": "UNVERIFIED"}]}',
        '{"models": [{"slug": "bad id"}]}',
        '{"models": [{"slug": "a", "visibility": 123}]}',
        '{"models": [{"slug": "a", "visible": "yes"}]}',
        '{"models": [{"slug": "a", "hidden": 1}]}',
        '{"models": [{"slug": "a", "visibility": "hidden"}]}',
        '{"models": [{"slug": "a"}, {"slug": "a"}]}',
        '{"models": [{"slug": "a", "slug": "a"}]}',
    ):
        with pytest.raises(ValueError):
            _parse_codex_models_json(bad)


def test_agy_doctor_compatible_range_and_required_flags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agy_bin, _ = _make_fake_binary(tmp_path, "agy", b"agy-bin")
    assert is_compatible_agy_version("1.5.2")
    assert is_compatible_agy_version("1.9.99")
    assert not is_compatible_agy_version("1.5.1")
    assert not is_compatible_agy_version("2.0.0")

    all_flags = "-p --model --sandbox --mode --settings --output-format --disable-slash-commands"

    def _run_probe(version_out: str, help_out: str):
        def _fake_run(argv, **_kwargs):
            if "--version" in argv:
                return subprocess.CompletedProcess(argv, 0, stdout=version_out, stderr="")
            return subprocess.CompletedProcess(argv, 0, stdout=help_out, stderr="")

        return _fake_run

    agy_doctor._cli_compat_cache.clear()
    monkeypatch.setattr(
        agy_doctor.subprocess,
        "run",
        _run_probe("1.6.0", all_flags),
    )
    ok_res = qualify_antigravity_runtime(executable=agy_bin, security_verified=True)
    assert ok_res.qualified and ok_res.cli_compatible and ok_res.version == "1.6.0"

    for bad_ver, bad_help in (
        ("2.0.0", all_flags),
        (
            "1.6.0",
            "--plan --model --sandbox --mode --settings --output-format --disable-slash-commands",
        ),
        (
            "1.6.0",
            "-p --model-name --sandbox --mode --settings --output-format --disable-slash-commands",
        ),
        ("1.6.0", "-p --model --sandbox --settings --output-format --disable-slash-commands"),
    ):
        agy_doctor._cli_compat_cache.clear()
        monkeypatch.setattr(
            agy_doctor.subprocess,
            "run",
            _run_probe(bad_ver, bad_help),
        )
        res = qualify_antigravity_runtime(executable=agy_bin, security_verified=True)
        assert not res.qualified


def test_signed_discovery_sha_revalidation_and_isolated_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agy_bin, agy_sha = _make_fake_binary(tmp_path, "agy", b"agy-v1")
    codex_bin, codex_sha = _make_fake_binary(tmp_path, "codex", b"codex-v1")
    seen_envs: list[dict[str, str]] = []

    def _fake_run(argv, **kwargs):
        seen_envs.append(dict(kwargs["env"]))
        if argv[0] == str(codex_bin):
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout='{"models": [{"slug": "gpt-5.4-codex", "visibility": "list"}]}',
                stderr="",
            )
        return subprocess.CompletedProcess(
            argv,
            0,
            stdout="gemini-4.5-pro-high\tGemini 4.5 Pro (High)\n",
            stderr="",
        )

    monkeypatch.setattr(
        sub_qual.subprocess,
        "run",
        _fake_run,
    )
    dirty_env = {
        "OPENAI_API_KEY": "dummy-openai-key",
        "GEMINI_API_KEY": "dummy-gemini-key",
        "PATH": "/usr/bin",
    }
    assert discover_subscription_models(
        "gemini-antigravity", agy_bin, agy_sha, base_env=dirty_env
    ) == ("gemini-4.5-pro-high",)
    assert discover_subscription_models("codex", codex_bin, codex_sha, base_env=dirty_env) == (
        "gpt-5.4-codex",
    )
    assert all("OPENAI_API_KEY" not in env and "GEMINI_API_KEY" not in env for env in seen_envs)

    with pytest.raises(ValueError, match="before model discovery"):
        discover_subscription_models("codex", codex_bin, "0" * 64, base_env=dirty_env)

    def _mutating_run(argv, **kwargs):
        codex_bin.write_bytes(b"codex-mutated")
        codex_bin.chmod(0o755)
        return _fake_run(argv, **kwargs)

    monkeypatch.setattr(
        sub_qual.subprocess,
        "run",
        _mutating_run,
    )
    with pytest.raises(ValueError, match="after model discovery"):
        discover_subscription_models("codex", codex_bin, codex_sha, base_env=dirty_env)

    if os.name != "nt":
        non_exec = tmp_path / "non_exec"
        non_exec.write_bytes(b"plain")
        non_exec.chmod(0o644)
        digest = hashlib.file_digest(non_exec.open("rb"), "sha256").hexdigest()
        assert not codex_binary_matches((non_exec.resolve(), digest))


def test_signed_vs_unsigned_qualification_model_discovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agy_bin, _ = _make_fake_binary(tmp_path, "agy", b"agy-qual")
    codex_bin, codex_sha = _make_fake_binary(tmp_path, "codex", b"codex-qual")
    qual_ok = AntigravityQualificationResult(
        qualified=True,
        version="1.6.0",
        reason="qualified",
        cli_compatible=True,
        sandbox_verified=False,
        effective_security_verified=True,
    )
    monkeypatch.setattr(
        sub_qual,
        "_codex_package_binding",
        lambda: (codex_bin, codex_sha),
    )

    unsigned_agy = qualify_antigravity_subscription_runtime(
        executable=agy_bin,
        qualification_override=qual_ok,
        oauth_present_override=True,
        desktop_present_override=False,
        discover_models=False,
    )
    unsigned_codex = qualify_codex_subscription_runtime(
        sdk_installed_override=True,
        sdk_version_override="0.160.0",
        runtime_version_override="0.160.0",
        cli_executable_override=str(codex_bin),
        auth_present_override=True,
        desktop_present_override=False,
        discover_models=False,
    )
    assert unsigned_agy.supported_model_ids == QUALIFIED_ANTIGRAVITY_HEADLESS_MODELS
    assert unsigned_codex.supported_model_ids == QUALIFIED_CODEX_SUBSCRIPTION_MODELS

    def _fake_run(argv, **_kwargs):
        if argv[0] == str(codex_bin):
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout='{"models": [{"slug": "gpt-5.4-codex", "visibility": "list"}]}',
                stderr="",
            )
        return subprocess.CompletedProcess(
            argv,
            0,
            stdout="gemini-4.5-pro-high\tGemini 4.5 Pro (High)\n",
            stderr="",
        )

    monkeypatch.setattr(
        sub_qual.subprocess,
        "run",
        _fake_run,
    )
    signed_agy = qualify_antigravity_subscription_runtime(
        executable=agy_bin,
        qualification_override=qual_ok,
        oauth_present_override=True,
        desktop_present_override=False,
        discover_models=True,
    )
    signed_codex = qualify_codex_subscription_runtime(
        sdk_installed_override=True,
        sdk_version_override="0.160.0",
        runtime_version_override="0.160.0",
        cli_executable_override=str(codex_bin),
        auth_present_override=True,
        desktop_present_override=False,
        discover_models=True,
    )
    assert signed_agy.supported_model_ids == ("gemini-4.5-pro-high",)
    assert signed_codex.supported_model_ids == ("gpt-5.4-codex",)


def test_hidden_and_absent_selectors_and_drift_in_require_runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    codex_bin, codex_sha = _make_fake_binary(tmp_path, "codex", b"codex-rt")
    monkeypatch.setattr(
        sub_qual,
        "_codex_package_binding",
        lambda: (codex_bin, codex_sha),
    )

    def _fake_run(argv, **_kwargs):
        return subprocess.CompletedProcess(
            argv,
            0,
            stdout=json.dumps(
                {
                    "models": [
                        {"slug": "gpt-5.4-codex", "visibility": "list"},
                        {"slug": "gpt-hidden", "visibility": "hidden"},
                    ]
                }
            ),
            stderr="",
        )

    monkeypatch.setattr(
        sub_qual.subprocess,
        "run",
        _fake_run,
    )

    report = _make_report(
        "codex",
        codex_bin,
        codex_sha,
        version="0.160.0",
        models=("gpt-5.4-codex",),
    )
    identity = RoleIdentity(
        assurance="STRICT",
        provider="codex",
        model="gpt-5.4-codex",
        executable=str(codex_bin),
        sha256=codex_sha,
        version="0.160.0",
        deadline=60,
    )
    identity.require_runtime(report, "codex", "gpt-5.4-codex", 60, role="worker")

    hidden_id = RoleIdentity(
        assurance="STRICT",
        provider="codex",
        model="gpt-hidden",
        executable=str(codex_bin),
        sha256=codex_sha,
        version="0.160.0",
        deadline=60,
    )
    hidden_report = _make_report(
        "codex",
        codex_bin,
        codex_sha,
        version="0.160.0",
        models=("gpt-hidden",),
    )
    with pytest.raises(ControllerError):
        hidden_id.require_runtime(hidden_report, "codex", "gpt-hidden", 60, role="worker")

    codex_bin.write_bytes(b"codex-drifted")
    codex_bin.chmod(0o755)
    with pytest.raises(ControllerError):
        identity.require_runtime(report, "codex", "gpt-5.4-codex", 60, role="worker")


def test_asymmetric_role_eligibility_worker_vs_reviewer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agy_bin, agy_sha = _make_fake_binary(tmp_path, "agy", b"agy-asym")
    monkeypatch.setattr(
        sub_qual.subprocess,
        "run",
        lambda argv, **_kwargs: subprocess.CompletedProcess(
            argv,
            0,
            stdout="gemini-4.5-pro-high\tGemini 4.5 Pro (High)\n",
            stderr="",
        ),
    )
    worker_id = RoleIdentity(
        assurance="SELECTOR_BOUND",
        provider="gemini-antigravity",
        model="gemini-4.5-pro-high",
        executable=str(agy_bin),
        sha256=agy_sha,
        version="1.6.0",
        deadline=60,
    )

    reviewer_only_report = _make_report(
        "gemini-antigravity",
        agy_bin,
        agy_sha,
        version="1.6.0",
        models=("gemini-4.5-pro-high",),
        role_overrides={"worker": "BLOCKED", "reviewer": "QUALIFIED"},
        headless_worker=False,
        headless_reviewer=True,
    )
    worker_id.require_runtime(
        reviewer_only_report, "gemini-antigravity", "gemini-4.5-pro-high", 60, role="reviewer"
    )
    with pytest.raises(ControllerError):
        worker_id.require_runtime(
            reviewer_only_report, "gemini-antigravity", "gemini-4.5-pro-high", 60, role="worker"
        )
    with pytest.raises(ControllerError):
        bind_subscription_worker("gemini-antigravity", "gemini-4.5-pro-high", reviewer_only_report)

    worker_only_report = _make_report(
        "gemini-antigravity",
        agy_bin,
        agy_sha,
        version="1.6.0",
        models=("gemini-4.5-pro-high",),
        role_overrides={"worker": "QUALIFIED", "reviewer": "BLOCKED"},
        headless_worker=True,
        headless_reviewer=False,
    )
    worker_id.require_runtime(
        worker_only_report, "gemini-antigravity", "gemini-4.5-pro-high", 60, role="worker"
    )
    with pytest.raises(ControllerError):
        worker_id.require_runtime(
            worker_only_report, "gemini-antigravity", "gemini-4.5-pro-high", 60, role="reviewer"
        )


def test_startup_and_terminal_metadata_conflicts_and_strict_vs_selector_bound(
    tmp_path: Path,
) -> None:
    agy_bin, agy_sha = _make_fake_binary(tmp_path, "agy", b"agy-meta")
    strict_id = RoleIdentity(
        assurance="STRICT",
        provider="gemini-antigravity",
        model="gemini-4.5-pro-high",
        executable=str(agy_bin),
        sha256=agy_sha,
        version="1.6.0",
        deadline=60,
    )
    selector_id = strict_id.model_copy(update={"assurance": "SELECTOR_BOUND"})

    init_only_frames = [
        {
            "event": "init",
            "init": {"model": "gemini-4.5-pro-high", "conversation_id": "conv-1"},
        },
        {
            "event": "result",
            "result": {"status": "SUCCESS", "response": "ok", "conversation_id": "conv-1"},
        },
    ]
    with pytest.raises(ValueError, match="terminal"):
        strict_id.inspect_response(init_only_frames, "reviewer")
    assert selector_id.inspect_response(init_only_frames, "reviewer") == ("conv-1", "UNVERIFIED")

    conflict_frames = [
        {
            "event": "init",
            "init": {"model": "gemini-4.5-pro-high", "conversation_id": "conv-2"},
        },
        {
            "event": "result",
            "result": {"status": "SUCCESS", "response": "ok", "conversation_id": "conv-1"},
        },
    ]
    with pytest.raises(ValueError, match="conflicting"):
        selector_id.inspect_response(conflict_frames, "reviewer")

    policy = IdentityPolicy(version="native-cli-v1", worker=selector_id, reviewer=selector_id)
    evidence = policy.evidence("reviewer", "gemini-4.5-pro-high", "conv-1", "UNVERIFIED")
    assert evidence["reported"] == "UNVERIFIED"
    assert evidence["backend_verified"] is False


def test_recovery_worker_model_check_strict_vs_selector_bound(tmp_path: Path) -> None:
    agy_bin, agy_sha = _make_fake_binary(tmp_path, "agy", b"agy-rec")
    strict_worker = RoleIdentity(
        assurance="STRICT",
        provider="gemini-antigravity",
        model="gemini-4.5-pro-high",
        executable=str(agy_bin),
        sha256=agy_sha,
        version="1.6.0",
        deadline=60,
    )
    selector_worker = strict_worker.model_copy(update={"assurance": "SELECTOR_BOUND"})

    worker_frames = [{"status": "SUCCESS", "conversation_id": "conv-rec"}]
    with pytest.raises(ValueError, match="missing or conflicting"):
        strict_worker.inspect_response(worker_frames, "worker")
    assert selector_worker.inspect_response(worker_frames, "worker") == ("conv-rec", "UNVERIFIED")


def test_role_identity_explicit_and_reserved_selectors(tmp_path: Path) -> None:
    agy_bin, agy_sha = _make_fake_binary(tmp_path, "agy", b"agy-sel")
    codex_bin, codex_sha = _make_fake_binary(tmp_path, "codex", b"codex-sel")

    for provider, exe, sha, ver, model in (
        ("codex", codex_bin, codex_sha, "0.159.2", "gpt-5.4-codex"),
        ("gemini-antigravity", agy_bin, agy_sha, "1.6.0", "gemini-4.5-pro-high"),
    ):
        ident = RoleIdentity(
            assurance="SELECTOR_BOUND",
            provider=provider,
            model=model,
            executable=str(exe),
            sha256=sha,
            version=ver,
            deadline=30,
        )
        assert ident.model == model

    for bad_model in (
        "auto",
        "AUTO",
        "default",
        "Default",
        "latest",
        "LATEST",
        "UNVERIFIED",
        "unverified",
        "codex-subscription-default",
        "Codex-Subscription-Default",
        "flash",
        "bad model",
        "-leading-dash",
        "bad..dots",
        "bad/slash",
    ):
        with pytest.raises(ValueError):
            RoleIdentity(
                assurance="STRICT",
                provider="codex",
                model=bad_model,
                executable=str(codex_bin),
                sha256=codex_sha,
                version="0.160.0",
                deadline=30,
            )
