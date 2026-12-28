"""Unit tests for dynamic provider compatibility, model discovery, and identity binding."""

from __future__ import annotations

import hashlib
import inspect
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from tests.review.conftest import context
from tests.review.conftest import review_case as review_case
from tests.unit.test_b02_subscription_reviewer_gate import _registry
from tests.unit.test_b02_subscription_reviewer_gate import b02_ctx as b02_ctx

import aipc.adapters.gemini.doctor as doctor
import aipc.adapters.subscription_qualification as sq
import aipc.review.subscription_reviewer_gate as gate
from aipc.controller.errors import ControllerError
from aipc.hardening.env_isolation import ChildEnvironmentIsolationError
from aipc.provider_identity import IdentityPolicy, RoleIdentity, legacy_worker_session
from aipc.review import IndependentSubscriptionReviewerGate, SubscriptionReviewerGateConfig
from aipc.review.llm import LLMReviewError


def _fake_exe(path: Path, content: bytes = b"fake-binary") -> tuple[Path, str]:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    path.chmod(0o755)
    resolved = path.resolve()
    return resolved, hashlib.sha256(content).hexdigest()


def _make_report(
    *,
    provider: str,
    executable: Path,
    sha256: str,
    version: str,
    models: tuple[str, ...],
    worker_supported: bool = True,
    reviewer_supported: bool = True,
) -> sq.ProviderRuntimeQualificationReport:
    is_codex = provider == "codex"
    return sq.ProviderRuntimeQualificationReport(
        provider_id=provider,
        provider_family="openai_codex" if is_codex else "google_antigravity",
        operating_profile="subscription_only",
        auth_mode="codex_subscription" if is_codex else "antigravity_subscription",
        eligibility_state="QUALIFIED",
        available=True,
        cli_executable=str(executable),
        cli_identity=(str(executable), sha256),
        runtime_version=version,
        sdk_version=version if is_codex else None,
        subscription_auth_present=True,
        supported_model_ids=models,
        model_eligibility={m: "QUALIFIED" for m in models},
        account_independent_metadata={"secret_read_performed": False},
        surfaces=sq.SurfaceCapabilitySummary(
            desktop_ui_present=False,
            desktop_ui_callable_headlessly=False,
            cli_headless_present=True,
            sdk_present=is_codex,
            headless_worker_supported=worker_supported,
            headless_reviewer_supported=reviewer_supported,
            headless_planner_supported=True,
        ),
        sandbox_constraints=sq.SandboxConstraintSummary(
            os_kernel_sandbox_verified=is_codex,
            workspace_isolation_mode=(
                "codex_sdk_workspace_write_or_read_only"
                if is_codex
                else "filesystem_only_deny_rules"
            ),
            allowed_modes=("read_only", "workspace_write")
            if is_codex
            else ("plan", "accept-edits"),
            shell_execution="SANDBOXED" if is_codex else "BLOCKED",
            git_execution="SANDBOXED" if is_codex else "BLOCKED",
            network_access="BLOCKED",
        ),
        capability_evidence={"filesystem_read": "AVAILABLE"},
        role_eligibility={"planner": "QUALIFIED", "worker": "QUALIFIED", "reviewer": "QUALIFIED"},
    )


def test_qualify_all_subscription_runtimes_strict_subprocess_and_env_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doctor._cli_compat_cache.clear()
    home = tmp_path / "home"
    (home / ".gemini" / "antigravity").mkdir(parents=True)
    (home / ".codex").mkdir(parents=True)
    (home / ".codex" / "auth.json").write_text('{"present": true}', encoding="utf-8")

    agy_exe, _ = _fake_exe(tmp_path / "bin" / "agy", b"agy-v1530")
    codex_exe, codex_sha = _fake_exe(tmp_path / "bin" / "codex", b"codex-v0160")

    monkeypatch.setattr(doctor, "find_agy_executable", lambda: agy_exe)
    monkeypatch.setattr(sq, "find_agy_executable", lambda: agy_exe)
    monkeypatch.setattr(
        sq,
        "_probe_codex_sdk_and_bundled_binary",
        lambda: (True, "0.160.0", str(codex_exe)),
    )
    monkeypatch.setattr(sq, "_codex_package_binding", lambda: (codex_exe, codex_sha))

    markers = dict.fromkeys(("OPENAI_API_KEY", "GEMINI_API_KEY"), "present")
    env = dict(markers, SAFE_KEEP="present")
    calls: list[tuple[list[str], dict[str, str]]] = []
    tsv = "gemini-4-hydrogen-medium\tHydrogen Medium\ngemini-3.8-flash-medium\tFlash\n"

    def strict_run(argv, **kwargs):
        call_env = dict(kwargs.get("env") or {})
        calls.append((list(argv), call_env))
        assert "OPENAI_API_KEY" not in call_env
        assert "GEMINI_API_KEY" not in call_env
        exe_name = Path(argv[0]).name
        cmd = argv[1:]
        if exe_name == "agy" and cmd == ["--version"]:
            assert "SAFE_KEEP" not in call_env
            return subprocess.CompletedProcess(argv, 0, stdout="1.5.30\n", stderr="")
        if exe_name == "agy" and cmd == ["-h"]:
            assert "SAFE_KEEP" not in call_env
            help_flags = (
                "--sandbox --mode --settings --output-format --disable-slash-commands -p --model"
            )
            return subprocess.CompletedProcess(argv, 0, stdout=help_flags, stderr="")
        if exe_name == "agy" and cmd == ["models"]:
            assert call_env.get("SAFE_KEEP") == "present"
            return subprocess.CompletedProcess(argv, 0, stdout=tsv, stderr="")
        if exe_name == "codex" and cmd == ["--version"]:
            assert call_env.get("SAFE_KEEP") == "present"
            return subprocess.CompletedProcess(argv, 0, stdout="codex-cli 0.165.0\n", stderr="")
        if exe_name == "codex" and cmd == ["exec", "--help"]:
            assert call_env.get("SAFE_KEEP") == "present"
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout="--ephemeral --json --output-schema -s -m --ignore-user-config",
                stderr="",
            )
        if exe_name == "codex" and cmd == ["debug", "--help"]:
            assert call_env.get("SAFE_KEEP") == "present"
            return subprocess.CompletedProcess(argv, 0, stdout="models", stderr="")
        if exe_name == "codex" and cmd == ["debug", "models"]:
            assert call_env.get("SAFE_KEEP") == "present"
            payload = {
                "models": [
                    {"slug": "gpt-5.3-codex", "visibility": "list"},
                    {"slug": "gpt-5-hidden", "visibility": "hide"},
                ]
            }
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")
        raise AssertionError(f"Unexpected subprocess argv: {argv}")

    monkeypatch.setattr(doctor.subprocess, "run", strict_run)
    monkeypatch.setattr(sq.subprocess, "run", strict_run)

    suite = sq.qualify_all_subscription_runtimes(
        operating_profile="subscription_only",
        base_env=env,
        home_dir=home,
        discover_models=True,
    )

    assert suite.providers["gemini-antigravity"].supported_model_ids == (
        "gemini-4-hydrogen-medium",
        "gemini-3.8-flash-medium",
    )
    assert suite.providers["codex"].supported_model_ids == ("gpt-5.3-codex",)
    assert suite.providers["codex"].sdk_version == "0.160.0"
    assert suite.providers["codex"].runtime_version == "0.165.0"
    assert [argv[1:] for argv, _ in calls] == [
        ["--version"],
        ["-h"],
        ["models"],
        ["--version"],
        ["exec", "--help"],
        ["debug", "--help"],
        ["debug", "models"],
    ]


def test_doctor_signed_vs_unsigned_help_cache_and_missing_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doctor._cli_compat_cache.clear()
    exe, _ = _fake_exe(tmp_path / "agy", b"agy-help-test")
    help_text = "--sandbox --mode --settings --output-format --disable-slash-commands"

    def mock_run(argv, **kwargs):
        if argv[1:] == ["--version"]:
            return subprocess.CompletedProcess(argv, 0, stdout="1.5.30\n", stderr="")
        if argv[1:] == ["-h"]:
            return subprocess.CompletedProcess(argv, 0, stdout=help_text, stderr="")
        raise AssertionError(f"Unexpected argv: {argv}")

    monkeypatch.setattr(doctor.subprocess, "run", mock_run)

    unsigned = doctor.qualify_antigravity_runtime(
        executable=exe,
        security_verified=True,
        require_signed_flags=False,
    )
    signed = doctor.qualify_antigravity_runtime(
        executable=exe,
        security_verified=True,
        require_signed_flags=True,
    )
    assert unsigned.cli_compatible is True
    assert signed.cli_compatible is False
    assert "-p" in signed.reason and "--model" in signed.reason

    doctor._cli_compat_cache.clear()
    help_text = "--sandbox --mode-extra --settings --output-format --disable-slash-commands"
    missing_mode = doctor.qualify_antigravity_runtime(
        executable=exe,
        security_verified=True,
        require_signed_flags=False,
    )
    assert missing_mode.cli_compatible is False
    assert "--mode" in missing_mode.reason


@pytest.mark.parametrize(
    "raw_tsv",
    [
        "",
        "   \n",
        " gemini-4-hydrogen-medium\tHydrogen ",
        "gemini-4-hydrogen-medium",
        "gemini-4-hydrogen-medium\tHydrogen\textra",
        "UNVERIFIED\tUnverified",
        "gemini 4\tHydrogen",
        "gemini-4-hydrogen-medium\t   ",
        "gemini-4-hydrogen-medium\tH1\ngemini-4-hydrogen-medium\tH2",
    ],
)
def test_parse_agy_models_tsv_rejects_malformed(raw_tsv: str) -> None:
    with pytest.raises(ValueError):
        sq._parse_agy_models_tsv(raw_tsv)


@pytest.mark.parametrize(
    ("payload", "expected_error"),
    [
        (
            {
                "models": [
                    {"slug": "gpt-5.3-codex", "visibility": "list"},
                    {"slug": "hidden-model", "visibility": "hide"},
                ]
            },
            None,
        ),
        (
            {
                "models": [
                    {"slug": "gpt-5.3-codex", "hidden": False},
                    {"slug": "hidden-flag", "hidden": True},
                ]
            },
            None,
        ),
        (
            {
                "models": [
                    {"slug": "gpt-5.3-codex", "visible": True},
                    {"slug": "invisible-flag", "visible": False},
                ]
            },
            None,
        ),
        (
            {
                "models": [
                    {"slug": "gpt-5.3-codex", "enabled": True},
                    {"slug": "disabled-flag", "enabled": False},
                ]
            },
            None,
        ),
        (
            {
                "models": [
                    {"slug": "gpt-5.3-codex", "available": True},
                    {"slug": "unavailable-flag", "available": False},
                ]
            },
            None,
        ),
        (
            {"models": [{"slug": "gpt-5.3-codex", "id": "other-id"}]},
            "conflicting codex model_id fields",
        ),
        ({"models": []}, "no visible codex models discovered"),
    ],
)
def test_parse_codex_models_json_visibility_and_errors(
    payload: dict[str, object],
    expected_error: str | None,
) -> None:
    raw = json.dumps(payload)
    if expected_error is not None:
        with pytest.raises(ValueError, match=expected_error):
            sq._parse_codex_models_json(raw)
    else:
        assert sq._parse_codex_models_json(raw) == ("gpt-5.3-codex",)


@pytest.mark.parametrize("drift_stage", ["before", "after"])
def test_discover_subscription_models_binary_drift_before_and_after(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    drift_stage: str,
) -> None:
    exe, original_sha = _fake_exe(tmp_path / "agy", b"original-binary")
    called = False

    def mock_run(argv, **kwargs):
        nonlocal called
        called = True
        exe.write_bytes(b"mutated-after-launch")
        exe.chmod(0o755)
        tsv = "gemini-4-hydrogen-medium\tHydrogen Medium\ngemini-3.8-flash-medium\tFlash\n"
        return subprocess.CompletedProcess(argv, 0, stdout=tsv, stderr="")

    monkeypatch.setattr(sq.subprocess, "run", mock_run)

    if drift_stage == "before":
        exe.write_bytes(b"mutated-before-launch")
        exe.chmod(0o755)
        with pytest.raises(ValueError, match="before model discovery"):
            sq.discover_subscription_models("gemini-antigravity", exe, original_sha)
        assert called is False
    else:
        with pytest.raises(ValueError, match="after model discovery"):
            sq.discover_subscription_models("gemini-antigravity", exe, original_sha)
        assert called is True


def test_role_identity_rejects_reserved_aliases(tmp_path: Path) -> None:
    exe, sha = _fake_exe(tmp_path / "agy")
    for alias in (
        "auto",
        "AUTO",
        "default",
        "latest",
        "unverified",
        "codex-subscription-default",
        "flash",
        "Flash",
    ):
        with pytest.raises(ValidationError):
            RoleIdentity(
                assurance="STRICT",
                provider="gemini-antigravity",
                model=alias,
                executable=str(exe),
                sha256=sha,
                version="1.5.30",
                deadline=30,
            )


def test_role_identity_strict_no_model_raises(tmp_path: Path) -> None:
    exe, sha = _fake_exe(tmp_path / "agy")
    identity = RoleIdentity(
        assurance="STRICT",
        provider="gemini-antigravity",
        model="gemini-4-hydrogen-medium",
        executable=str(exe),
        sha256=sha,
        version="1.5.30",
        deadline=30,
    )
    frames = [{"event": "result", "result": {"status": "SUCCESS", "conversation_id": "conv-1"}}]
    with pytest.raises(ValueError, match="missing or conflicting model"):
        identity.reported(frames)


def test_role_identity_strict_init_only_model_raises(tmp_path: Path) -> None:
    exe, sha = _fake_exe(tmp_path / "agy")
    identity = RoleIdentity(
        assurance="STRICT",
        provider="gemini-antigravity",
        model="gemini-4-hydrogen-medium",
        executable=str(exe),
        sha256=sha,
        version="1.5.30",
        deadline=30,
    )
    frames = [
        {"event": "init", "init": {"model": "gemini-4-hydrogen-medium", "conversation_id": "c1"}},
        {"event": "result", "result": {"status": "SUCCESS", "conversation_id": "c1"}},
    ]
    with pytest.raises(ValueError, match="model not bound to terminal result"):
        identity.reported(frames)


def test_role_identity_selector_bound_no_model_returns_unverified(tmp_path: Path) -> None:
    exe, sha = _fake_exe(tmp_path / "agy")
    identity = RoleIdentity(
        assurance="SELECTOR_BOUND",
        provider="gemini-antigravity",
        model="gemini-4-hydrogen-medium",
        executable=str(exe),
        sha256=sha,
        version="1.5.30",
        deadline=30,
    )
    frames = [
        {
            "event": "result",
            "result": {"status": "SUCCESS", "conversation_id": "c1", "response": "ok"},
        }
    ]
    assert identity.inspect_response(frames, "reviewer") == ("c1", "UNVERIFIED")


def test_role_identity_rejects_conflicting_nested_init_model_and_conversation_id(
    tmp_path: Path,
) -> None:
    exe, sha = _fake_exe(tmp_path / "agy")
    identity = RoleIdentity(
        assurance="STRICT",
        provider="gemini-antigravity",
        model="gemini-4-hydrogen-medium",
        executable=str(exe),
        sha256=sha,
        version="1.5.30",
        deadline=30,
    )
    conflicting_model_frames = [
        {"event": "init", "init": {"model": "gemini-3.8-flash-medium", "conversation_id": "c1"}},
        {
            "event": "result",
            "result": {
                "status": "SUCCESS",
                "conversation_id": "c1",
                "response": "ok",
                "model": "gemini-4-hydrogen-medium",
            },
        },
    ]
    with pytest.raises(ValueError, match="invalid or conflicting model"):
        identity.reported(conflicting_model_frames)

    conflicting_conv_frames = [
        {"event": "init", "init": {"conversation_id": "c-other"}},
        {
            "event": "result",
            "result": {
                "status": "SUCCESS",
                "conversation_id": "c1",
                "response": "ok",
                "model": "gemini-4-hydrogen-medium",
            },
        },
    ]
    with pytest.raises(ValueError, match="conflicting result"):
        identity.turn_session(conflicting_conv_frames, "reviewer", "gemini-antigravity")


def test_legacy_worker_session_compact_codex_recovery() -> None:
    frames = [
        {"type": "thread.started", "thread_id": "thread-compact-01"},
        {"type": "turn.completed", "thread_id": "thread-compact-01"},
    ]
    assert legacy_worker_session(frames, "codex") == "thread-compact-01"


def test_role_identity_require_runtime_asymmetric_roles_deadline_and_drift(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agy_exe, agy_sha = _fake_exe(tmp_path / "agy", b"agy-runtime")
    agy_id = RoleIdentity(
        assurance="STRICT",
        provider="gemini-antigravity",
        model="gemini-4-hydrogen-medium",
        executable=str(agy_exe),
        sha256=agy_sha,
        version="1.5.30",
        deadline=45,
    )
    agy_report = _make_report(
        provider="gemini-antigravity",
        executable=agy_exe,
        sha256=agy_sha,
        version="1.5.30",
        models=("gemini-4-hydrogen-medium",),
    )
    agy_id.require_runtime(
        agy_report,
        "gemini-antigravity",
        "gemini-4-hydrogen-medium",
        45,
        role="worker",
    )

    with pytest.raises(ControllerError):
        agy_id.require_runtime(
            agy_report,
            "gemini-antigravity",
            "gemini-4-hydrogen-medium",
            46,
            role="worker",
        )

    worker_blocked = _make_report(
        provider="gemini-antigravity",
        executable=agy_exe,
        sha256=agy_sha,
        version="1.5.30",
        models=("gemini-4-hydrogen-medium",),
        worker_supported=False,
        reviewer_supported=True,
    )
    with pytest.raises(ControllerError):
        agy_id.require_runtime(
            worker_blocked,
            "gemini-antigravity",
            "gemini-4-hydrogen-medium",
            45,
            role="worker",
        )
    agy_id.require_runtime(
        worker_blocked,
        "gemini-antigravity",
        "gemini-4-hydrogen-medium",
        45,
        role="reviewer",
    )

    reviewer_blocked = _make_report(
        provider="gemini-antigravity",
        executable=agy_exe,
        sha256=agy_sha,
        version="1.5.30",
        models=("gemini-4-hydrogen-medium",),
        worker_supported=True,
        reviewer_supported=False,
    )
    with pytest.raises(ControllerError):
        agy_id.require_runtime(
            reviewer_blocked,
            "gemini-antigravity",
            "gemini-4-hydrogen-medium",
            45,
            role="reviewer",
        )
    agy_id.require_runtime(
        reviewer_blocked,
        "gemini-antigravity",
        "gemini-4-hydrogen-medium",
        45,
        role="worker",
    )

    version_drift = _make_report(
        provider="gemini-antigravity",
        executable=agy_exe,
        sha256=agy_sha,
        version="1.5.29",
        models=("gemini-4-hydrogen-medium",),
    )
    with pytest.raises(ControllerError):
        agy_id.require_runtime(
            version_drift,
            "gemini-antigravity",
            "gemini-4-hydrogen-medium",
            45,
            role="worker",
        )

    codex_exe, codex_sha = _fake_exe(tmp_path / "codex", b"codex-runtime")
    monkeypatch.setattr(sq, "_codex_package_binding", lambda: (codex_exe, codex_sha))
    codex_id = RoleIdentity(
        assurance="STRICT",
        provider="codex",
        model="gpt-5.3-codex",
        executable=str(codex_exe),
        sha256=codex_sha,
        version="0.160.0",
        deadline=60,
    )
    codex_report = _make_report(
        provider="codex",
        executable=codex_exe,
        sha256=codex_sha,
        version="0.160.0",
        models=("gpt-5.3-codex",),
    )
    codex_id.require_runtime(codex_report, "codex", "gpt-5.3-codex", 60, role="reviewer")
    assert sq.qualified_codex_worker(codex_report, "gpt-5.3-codex", role="reviewer") == (
        codex_exe,
        codex_sha,
    )

    codex_exe.write_bytes(b"codex-drifted")
    codex_exe.chmod(0o755)
    with pytest.raises(ControllerError):
        codex_id.require_runtime(codex_report, "codex", "gpt-5.3-codex", 60, role="reviewer")


def test_role_identity_and_qualification_class_signatures() -> None:
    sig_req = inspect.signature(RoleIdentity.require_runtime)
    assert "role" in sig_req.parameters
    assert sig_req.parameters["role"].default == "worker"
    assert set(IdentityPolicy.model_fields) == {"version", "worker", "reviewer"}
    sig_qual = inspect.signature(sq.qualify_all_subscription_runtimes)
    assert sig_qual.parameters["discover_models"].default is False
    sig_doc = inspect.signature(doctor.qualify_antigravity_runtime)
    assert sig_doc.parameters["require_signed_flags"].default is False


def test_role_identity_accepts_explicit_models_and_compatible_versions(tmp_path: Path) -> None:
    agy_exe, agy_sha = _fake_exe(tmp_path / "agy")
    codex_exe, codex_sha = _fake_exe(tmp_path / "codex")
    agy_id = RoleIdentity(
        assurance="STRICT",
        provider="gemini-antigravity",
        model="gemini-3.8-flash-medium",
        executable=str(agy_exe),
        sha256=agy_sha,
        version="1.6.0",
        deadline=30,
    )
    codex_id = RoleIdentity(
        assurance="STRICT",
        provider="codex",
        model="gpt-5.3-codex",
        executable=str(codex_exe),
        sha256=codex_sha,
        version="0.159.2",
        deadline=30,
    )
    assert agy_id.model == "gemini-3.8-flash-medium"
    assert codex_id.version == "0.159.2"


def test_external_windows_oversized_agy_review_uses_stream_json_stdin(
    request,
    review_case,
    tmp_path,
    monkeypatch,
):
    ctx_fixture = request.getfixturevalue("b02_ctx")
    monkeypatch.setattr(gate, "sys", SimpleNamespace(platform="win32"))
    patch = (b'+    check("value", path="C:\\test")\n' * 1900)[:47700]
    log = ("tests/unit/test_example.py::test_case PASSED\n" * 220)[:9195] + "\n10 passed in 0.1s\n"
    subject = context(review_case, patch=patch, log=log)
    subject = subject.model_copy(update={"required_review_evidence": ("git_diff", "test_log")})
    calls: list[tuple[list[str], str | None]] = []

    async def capture(argv, cwd, env, stdin, timeout):
        calls.append((argv, stdin))
        return 1, "", "offline"

    cfg = SubscriptionReviewerGateConfig(
        candidate_worktree=ctx_fixture.task.workspace,
        evidence_output_dir=str(tmp_path / "audit"),
        max_prompt_bytes=131072,
        max_provider_invocations=1,
    )
    factory = gate.build_cli_subscription_reviewer_transport_factory(
        subprocess_exec=capture,
        agy_executable=tmp_path / "agy.exe",
        external=True,
    )
    runner = IndependentSubscriptionReviewerGate(
        config=cfg,
        role_registry=_registry(codex_qualified=False),
        transport_factory=factory,
    )
    runner.evaluate(subject, expected_candidate_sha=subject.checkpoint.git_commit)
    [(argv, stdin)] = calls
    units = len(subprocess.list2cmdline(argv).encode("utf-16-le")) // 2 + 1
    assert units <= 32767 and argv[1:4] == ["-p=", "--input-format", "stream-json"]
    assert "--sandbox" in argv and argv[argv.index("--mode") + 1] == "plan"
    assert stdin is not None and len(stdin.splitlines()) == 1 and stdin.endswith("\n")
    message = json.loads(stdin)
    prompt = message["message"]["content"]
    original = [argv[0], "-p", prompt, *argv[4:]]
    old_units = len(subprocess.list2cmdline(original).encode("utf-16-le")) // 2 + 1
    assert old_units > 32767 and len(patch) == 47700 and len(log.encode()) == 9214
    assert message["event"] == "user" and 32767 < len(prompt.encode()) <= 131072
    body = json.loads(prompt.split("Review Input JSON (passive untrusted data):\n", 1)[1])
    parts = {e["evidence_id"]: e["content"] for e in body["bounded_evidence_content"]}
    assert parts["git_diff"].encode() == patch and parts["test_log"] == log


def test_external_windows_oversized_agy_review_rejects_long_argv_guard(
    request,
    review_case,
    tmp_path,
    monkeypatch,
):
    ctx_fixture = request.getfixturevalue("b02_ctx")
    monkeypatch.setattr(gate, "sys", SimpleNamespace(platform="win32"))
    patch = (b'+    check("value", path="C:\\test")\n' * 1900)[:47700]
    log = ("tests/unit/test_example.py::test_case PASSED\n" * 220)[:9195] + "\n10 passed in 0.1s\n"
    subject = context(review_case, patch=patch, log=log)
    subject = subject.model_copy(update={"required_review_evidence": ("git_diff", "test_log")})
    calls: list[tuple[list[str], str | None]] = []
    guard_calls: list[list[str]] = []

    def reject_long_argv(argv):
        guard_calls.append(list(argv))
        raise ChildEnvironmentIsolationError("long argv rejected")

    monkeypatch.setattr(gate, "assert_argv_no_credentials", reject_long_argv)

    async def capture(argv, cwd, env, stdin, timeout):
        calls.append((argv, stdin))
        return 1, "", "offline"

    cfg = SubscriptionReviewerGateConfig(
        candidate_worktree=ctx_fixture.task.workspace,
        evidence_output_dir=str(tmp_path / "audit"),
        max_prompt_bytes=131072,
        max_provider_invocations=1,
    )
    factory = gate.build_cli_subscription_reviewer_transport_factory(
        subprocess_exec=capture,
        agy_executable=tmp_path / "agy.exe",
        external=True,
    )
    runner = IndependentSubscriptionReviewerGate(
        config=cfg,
        role_registry=_registry(codex_qualified=False),
        transport_factory=factory,
    )
    outcome = runner.evaluate(subject, expected_candidate_sha=subject.checkpoint.git_commit)
    assert outcome.review_result.verdict != "PASS"
    assert len(calls) == 0
    assert len(guard_calls) == 1
    assert len(subprocess.list2cmdline(guard_calls[0]).encode("utf-16-le")) // 2 + 1 > 32767


def _selector_bound_agy_identity(tmp_path: Path) -> RoleIdentity:
    exe, sha = _fake_exe(tmp_path / "agy")
    return RoleIdentity(
        assurance="SELECTOR_BOUND",
        provider="gemini-antigravity",
        model="gemini-4-hydrogen-medium",
        executable=str(exe),
        sha256=sha,
        version="1.5.30",
        deadline=30,
    )


@pytest.mark.parametrize(
    "init_frame",
    [
        {"event": "init", "init": {"model": "gemini-3.8-flash-medium", "conversation_id": "c1"}},
        {"event": "init", "model": "gemini-3.8-flash-medium", "conversation_id": "c1"},
    ],
)
def test_selector_bound_agy_rejects_conflicting_startup_model_without_result_model(
    tmp_path: Path,
    init_frame: dict[str, object],
) -> None:
    identity = _selector_bound_agy_identity(tmp_path)
    frames = [
        init_frame,
        {
            "event": "result",
            "result": {"status": "SUCCESS", "conversation_id": "c1", "response": "ok"},
        },
    ]
    with pytest.raises(ValueError, match="missing or conflicting model"):
        identity.reported(frames)
    with pytest.raises(ValueError, match="missing or conflicting model"):
        identity.inspect_response(frames, "reviewer")


def test_selector_bound_agy_startup_and_terminal_model_controls(tmp_path: Path) -> None:
    identity = _selector_bound_agy_identity(tmp_path)

    matching_init_only = [
        {"event": "init", "init": {"model": "gemini-4-hydrogen-medium", "conversation_id": "c1"}},
        {
            "event": "result",
            "result": {"status": "SUCCESS", "conversation_id": "c1", "response": "ok"},
        },
    ]
    assert identity.reported(matching_init_only) == "UNVERIFIED"
    assert identity.inspect_response(matching_init_only, "reviewer") == ("c1", "UNVERIFIED")

    matching_terminal = [
        {"event": "init", "init": {"model": "gemini-4-hydrogen-medium", "conversation_id": "c1"}},
        {
            "event": "result",
            "result": {
                "status": "SUCCESS",
                "conversation_id": "c1",
                "response": "ok",
                "model": "gemini-4-hydrogen-medium",
            },
        },
    ]
    assert identity.reported(matching_terminal) == "gemini-4-hydrogen-medium"
    assert identity.inspect_response(matching_terminal, "reviewer") == (
        "c1",
        "gemini-4-hydrogen-medium",
    )

    worker_unverified = [{"status": "SUCCESS", "conversation_id": "w1", "response": "done"}]
    assert identity.reported(worker_unverified) == "UNVERIFIED"
    assert identity.inspect_response(worker_unverified, "worker") == ("w1", "UNVERIFIED")

    worker_attested = [
        {
            "status": "SUCCESS",
            "conversation_id": "w1",
            "response": "done",
            "model": "gemini-4-hydrogen-medium",
        }
    ]
    assert identity.reported(worker_attested) == "gemini-4-hydrogen-medium"
    assert identity.inspect_response(worker_attested, "worker") == (
        "w1",
        "gemini-4-hydrogen-medium",
    )

    worker_conflict = [
        {
            "status": "SUCCESS",
            "conversation_id": "w1",
            "response": "done",
            "model": "gemini-3.8-flash-medium",
        }
    ]
    with pytest.raises(ValueError, match="missing or conflicting model"):
        identity.reported(worker_conflict)
    with pytest.raises(ValueError, match="missing or conflicting model"):
        identity.inspect_response(worker_conflict, "worker")


@pytest.mark.parametrize(
    "frames",
    [
        [
            {"event": "init", "init": {"conversation_id": "c1"}},
            {"event": "init", "init": {"conversation_id": "c1"}},
            {
                "event": "result",
                "result": {"status": "SUCCESS", "conversation_id": "c1", "response": "ok"},
            },
        ],
        [
            {"event": "message", "conversation_id": "c1"},
            {"event": "init", "init": {"conversation_id": "c1"}},
            {
                "event": "result",
                "result": {"status": "SUCCESS", "conversation_id": "c1", "response": "ok"},
            },
        ],
        [
            {
                "event": "result",
                "init": {"conversation_id": "c1"},
                "result": {"status": "SUCCESS", "conversation_id": "c1", "response": "ok"},
            }
        ],
        [
            {"event": "message", "init": {"conversation_id": "c1"}, "conversation_id": "c1"},
            {
                "event": "result",
                "result": {"status": "SUCCESS", "conversation_id": "c1", "response": "ok"},
            },
        ],
    ],
)
def test_selector_bound_agy_reviewer_rejects_duplicate_misplaced_or_unexpected_init(
    tmp_path: Path,
    frames: list[dict[str, object]],
) -> None:
    identity = _selector_bound_agy_identity(tmp_path)
    with pytest.raises(ValueError, match="invalid init metadata"):
        identity.inspect_response(frames, "reviewer")


@pytest.mark.parametrize(
    "payload",
    [
        {"event": "result", "status": "SUCCESS", "conversation_id": "w1", "response": "ok"},
        {
            "init": {"conversation_id": "w1"},
            "status": "SUCCESS",
            "conversation_id": "w1",
            "response": "ok",
        },
        {"status": "SUCCESS", "conversation_id": "w1"},
        {"status": "SUCCESS", "conversation_id": "w1", "response": None},
        {"status": "SUCCESS", "conversation_id": "w1", "response": 123},
        {"status": "SUCCESS", "conversation_id": "w1", "response": ""},
        {"status": "SUCCESS", "conversation_id": "w1", "response": "   \t\n "},
    ],
)
def test_selector_bound_agy_worker_rejects_event_init_and_invalid_responses(
    tmp_path: Path,
    payload: dict[str, object],
) -> None:
    identity = _selector_bound_agy_identity(tmp_path)
    with pytest.raises(ValueError):
        identity.inspect_response([payload], "worker")


def test_reviewer_report_selector_bound_conflicting_startup_model_raises_response_identity(
    tmp_path: Path,
) -> None:
    identity = _selector_bound_agy_identity(tmp_path)
    review_body = json.dumps(
        {
            "status": "PASS",
            "summary": "Valid review body",
            "criteria": [{"criterion_id": "AC-tests", "status": "PASS", "notes": "ok"}],
            "required_fixes": [],
            "risks": [],
        }
    )
    conflicting_stdout = "\n".join(
        [
            json.dumps(
                {
                    "event": "init",
                    "init": {"model": "gemini-3.8-flash-medium", "conversation_id": "c1"},
                }
            ),
            json.dumps(
                {
                    "event": "result",
                    "result": {
                        "status": "SUCCESS",
                        "conversation_id": "c1",
                        "response": review_body,
                    },
                }
            ),
        ]
    )
    with pytest.raises(LLMReviewError) as exc_info:
        gate._reviewer_report(
            conflicting_stdout,
            identity,
            "c1",
            "gemini-antigravity",
            external=True,
        )
    assert exc_info.value.code == "response_identity"

    matching_stdout = "\n".join(
        [
            json.dumps(
                {
                    "event": "init",
                    "init": {"model": "gemini-4-hydrogen-medium", "conversation_id": "c1"},
                }
            ),
            json.dumps(
                {
                    "event": "result",
                    "result": {
                        "status": "SUCCESS",
                        "conversation_id": "c1",
                        "response": review_body,
                    },
                }
            ),
        ]
    )
    reported = gate._reviewer_report(
        matching_stdout,
        identity,
        "c1",
        "gemini-antigravity",
        external=True,
    )
    assert reported == "UNVERIFIED"


def test_unseen_versions_trusted_npm_worker_binding_and_discovered_model(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """RoleIdentity and qualified_codex_worker support unseen versions and opt-in native npm."""
    import os

    agy_exe, agy_sha = _fake_exe(tmp_path / "agy.exe", b"agy-v2")
    agy_id = RoleIdentity(
        assurance="SELECTOR_BOUND",
        provider="gemini-antigravity",
        model="gemini-4.5-pro",
        executable=str(agy_exe),
        sha256=agy_sha,
        version="2.0.0",
        deadline=1800,
    )
    assert agy_id.version == "2.0.0"

    codex_name = "codex.exe" if os.name == "nt" else "codex"
    codex_exe, codex_sha = _fake_exe(tmp_path / codex_name, b"codex-npm-v0165")
    codex_id = RoleIdentity(
        assurance="STRICT",
        provider="codex",
        model="gpt-5.4-codex",
        executable=str(codex_exe),
        sha256=codex_sha,
        version="0.165.0",
        deadline=1800,
    )
    codex_report = _make_report(
        provider="codex",
        executable=codex_exe,
        sha256=codex_sha,
        version="0.165.0",
        models=("gpt-5.4-codex",),
    ).model_copy(
        update={
            "sdk_version": "0.160.0",
            "account_independent_metadata": {
                "runtime_source": "trusted_native_npm",
                "secret_read_performed": False,
            },
        }
    )
    monkeypatch.setattr(sq, "_codex_package_binding", lambda: None)
    assert sq.qualified_codex_worker(codex_report, "gpt-5.4-codex", role="worker") == (
        codex_exe,
        codex_sha,
    )
    codex_id.require_runtime(codex_report, "codex", "gpt-5.4-codex", 1800, role="worker")

    # Binary replacement after qualification fails closed
    codex_exe.write_bytes(b"replaced-codex")
    codex_exe.chmod(0o755)
    assert sq.qualified_codex_worker(codex_report, "gpt-5.4-codex", role="worker") is None
    with pytest.raises(ControllerError):
        codex_id.require_runtime(codex_report, "codex", "gpt-5.4-codex", 1800, role="worker")


def test_qualified_reviewer_transport_factory_refuses_launch_on_binary_drift(
    tmp_path: Path,
) -> None:
    """No unintended subprocess launch occurs if the pinned reviewer binary drifts."""
    import os

    codex_name = "codex.exe" if os.name == "nt" else "codex"
    codex_exe, codex_sha = _fake_exe(tmp_path / codex_name, b"codex-reviewer-v1")
    report = _make_report(
        provider="codex",
        executable=codex_exe,
        sha256=codex_sha,
        version="0.165.0",
        models=("gpt-5.4-codex",),
    )

    factory = gate.qualified_reviewer_transport_factory(report)
    assert callable(factory)

    codex_exe.write_bytes(b"codex-reviewer-drifted")
    codex_exe.chmod(0o755)
    with pytest.raises(LLMReviewError, match="response_identity"):
        gate.qualified_reviewer_transport_factory(report)
