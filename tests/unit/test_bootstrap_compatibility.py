"""Offline checks for authenticated Antigravity selector binding."""

import hashlib
import json
import subprocess

import pytest

from aipc.adapters import subscription_qualification as qualification
from aipc.adapters.gemini import doctor
from aipc.controller.errors import ControllerError
from aipc.provider_identity import RoleIdentity
from aipc.review.subscription_reviewer_gate import _reviewer_report


def profile(exe, **changes):
    return RoleIdentity.model_validate(
        dict(
            assurance="SELECTOR_BOUND",
            provider="gemini-antigravity",
            executable=str(exe),
            sha256=hashlib.sha256(exe.read_bytes()).hexdigest(),
            version="1.5.31",
            model="gemini-fixture-medium",
            deadline=1800,
        )
        | changes
    )


@pytest.mark.parametrize("role", ["worker", "reviewer"])
def test_signed_sessions(tmp_path, role):
    exe = tmp_path / "agy.exe"
    exe.write_bytes(b"synthetic")
    rule = profile(exe)
    result = dict(status="SUCCESS", conversation_id="one", response="answer")
    frames = [result] if role == "worker" else [dict(event="result", result=result)]
    assert rule.inspect_response(frames, role) == ("one", "UNVERIFIED")
    if role == "reviewer":
        assert _reviewer_report(json.dumps(frames[0]), rule, "one", "agy", external=True) == (
            "UNVERIFIED"
        )
    strict = profile(exe, assurance="STRICT")
    with pytest.raises(ValueError):
        strict.inspect_response(frames, role)
    result["model"] = rule.model
    assert strict.inspect_response(frames, role) == ("one", rule.model)
    for change in (
        dict(model="different"),
        dict(model="UNVERIFIED"),
        dict(status="FAILED"),
        dict(conversation_id=""),
        dict(error="unexpected"),
    ):
        before = result.copy()
        result.update(change)
        with pytest.raises(ValueError):
            rule.inspect_response(frames, role)
        result.clear()
        result.update(before)


@pytest.mark.parametrize("nested", [True, False])
def test_initialization_cannot_supply_the_terminal_model(tmp_path, nested):
    exe = tmp_path / "agy.exe"
    exe.touch()
    rule = profile(exe)
    session = "fresh"
    start = {"event": "init"}
    metadata = start.setdefault("init", {}) if nested else start
    metadata.update(model=rule.model, conversation_id=session)
    final = dict(status="SUCCESS", response="review", conversation_id=session)
    end = dict(event="result", result=final)
    assert rule.inspect_response([start, end], "reviewer") == (session, "UNVERIFIED")
    final["model"] = rule.model
    assert rule.inspect_response([start, end], "reviewer") == (session, rule.model)
    for field, value in (("model", "other"), ("conversation_id", "different"), ("error", "x")):
        previous = metadata.copy()
        metadata[field] = value
        with pytest.raises(ValueError):
            rule.inspect_response([start, end], "reviewer")
        metadata.clear()
        metadata.update(previous)
    with pytest.raises(ValueError):
        rule.inspect_response([start, start, end], "reviewer")


@pytest.mark.parametrize("change", [{"response": ""}, {"event": "failed"}, {"init": {}}])
def test_malformed_selector_worker(tmp_path, change):
    exe = tmp_path / "agy.exe"
    exe.touch()
    event = dict(status="SUCCESS", response="done", conversation_id="fresh")
    with pytest.raises(ValueError):
        profile(exe).inspect_response([event | change], "worker")


@pytest.mark.parametrize("model", ["", "default", "auto", "latest", "--flag", "a b", "x\n"])
def test_reject_implicit(tmp_path, model):
    exe = tmp_path / "agy.exe"
    exe.touch()
    with pytest.raises(ValueError):
        profile(exe, model=model)


@pytest.mark.parametrize("fault", ["ok", "missing", "bad-help", "failed", "drift", "denied"])
def test_signed_discovery(tmp_path, monkeypatch, fault):
    exe = tmp_path / "agy.exe"
    exe.write_bytes(b"synthetic")
    exe.chmod(0o755)
    rule = profile(exe)
    (tmp_path / ".gemini" / "antigravity").mkdir(parents=True)

    def metadata(argv, **kwargs):
        assert argv[0] == str(exe)
        if argv[1] == "--version":
            return subprocess.CompletedProcess(argv, 0, "1.5.31", "")
        if argv[1] == "-h":
            flags = " ".join(doctor.REQUIRED_AGY_FLAGS) + " --model --print --print-timeout"
            if fault == "bad-help":
                flags = flags.replace("--model", "--model-info")
            return subprocess.CompletedProcess(argv, 0, flags, "")
        assert argv[1:] == ["models"]
        name = "other" if fault == "missing" else rule.model
        return subprocess.CompletedProcess(argv, int(fault == "failed"), f"{name}\tTest\n", "")

    monkeypatch.setattr(subprocess, "run", metadata)
    report = qualification.qualify_antigravity_subscription_runtime(
        executable=exe, home_dir=tmp_path, discover_models=True, security_verified=fault != "denied"
    )
    if fault == "drift":
        exe.write_bytes(b"changed")
    args = (report, rule.provider, rule.model, 1800)
    if fault == "ok":
        rule.require_runtime(*args)
        with pytest.raises(ControllerError):
            rule.require_runtime(
                report.model_copy(update={"auth_mode": "codex_subscription"}),
                rule.provider,
                rule.model,
                1800,
            )
        with pytest.raises(ControllerError):
            rule.require_runtime(report, rule.provider, rule.model, 1799)
    else:
        with pytest.raises(ControllerError):
            rule.require_runtime(*args)


if __name__ == "__main__":
    # Explicit opt-in metadata check outside pytest. Never starts a model turn.
    from pathlib import Path

    import aipc
    from aipc.provider_identity import IdentityPolicy

    origin = Path(aipc.__file__).resolve()
    if origin != Path(__file__).resolve().parents[2] / "src/aipc/__init__.py":
        raise RuntimeError("IMPORT_ORIGIN_MISMATCH")
    observed = qualification.qualify_antigravity_subscription_runtime(discover_models=True)
    selector = "gemini-4-hydrogen-medium"
    if not observed.available or not observed.cli_identity:
        raise RuntimeError("No qualified subscription CLI")
    executable, digest = observed.cli_identity
    role_profile = RoleIdentity(
        assurance="SELECTOR_BOUND",
        provider=observed.provider_id,
        executable=executable,
        sha256=digest,
        version=observed.runtime_version,
        model=selector,
        deadline=1800,
    )
    for role_name in ("worker", "reviewer"):
        role_profile.require_runtime(observed, observed.provider_id, selector, 1800, role=role_name)
    print(
        json.dumps(
            {
                "origin": str(origin),
                "sandbox": observed.sandbox_constraints.model_dump(mode="json"),
                "subscription": observed.subscription_auth_present,
                "eligibility": observed.role_eligibility,
                "identity_policy": IdentityPolicy(
                    version="native-cli-v1", worker=role_profile, reviewer=role_profile
                ).model_dump(mode="json"),
                "live_turns": 0,
                "backend_verified": False,
            }
        )
    )
