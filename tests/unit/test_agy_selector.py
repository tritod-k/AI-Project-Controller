import pytest

from aipc.controller.errors import ControllerError
from aipc.provider_identity import RoleIdentity, frames_from

MODEL = "gemini-4-hydrogen-medium"
RESULT = dict(status="SUCCESS", response="model: other", conversation_id="observed")


@pytest.fixture
def profile(tmp_path):
    return dict(
        provider="gemini-antigravity",
        assurance="SELECTOR_BOUND",
        model=MODEL,
        deadline=1800,
        executable=str(tmp_path / "agy.exe"),
        version="1.5.30",
        sha256="5e7a6620d8b46f020381b7e0b39b40eb962714e6c41f603dbb3311085c8efd66",
    )


def test_approved_profile_only(profile, monkeypatch):
    from types import SimpleNamespace

    rule = RoleIdentity(**profile)
    for change in (
        dict(version="1.5.31"),
        dict(deadline=600),
        dict(executable="agy.exe"),
        dict(sha256="a" * 64),
        dict(model="gemini-3.8-flash-medium"),
        dict(model=""),
    ):
        with pytest.raises(ValueError):
            RoleIdentity(**(profile | change))
    report = dict(
        provider_id=rule.provider,
        runtime_version=rule.version,
        cli_identity=(rule.executable, rule.sha256),
        cli_executable=rule.executable,
        auth_mode="antigravity_subscription",
        available=True,
        subscription_auth_present=True,
    )
    with pytest.raises(ControllerError):
        rule.require_runtime(SimpleNamespace(**report), rule.provider, MODEL, 1800)
    monkeypatch.setattr(
        "aipc.adapters.subscription_qualification.codex_binary_matches", lambda _: True
    )
    rule.require_runtime(SimpleNamespace(**report), rule.provider, MODEL, 1800)
    for change in (
        dict(auth_mode="codex_subscription"),
        dict(cli_executable="wrong"),
        dict(runtime_version="wrong"),
        dict(cli_identity=(rule.executable, "a" * 64)),
        dict(subscription_auth_present=False),
    ):
        with pytest.raises(ControllerError):
            rule.require_runtime(SimpleNamespace(**(report | change)), rule.provider, MODEL, 1800)


def test_worker_terminal_only(profile):
    strict = RoleIdentity(**(profile | dict(assurance="STRICT")))
    with pytest.raises(ValueError):
        strict.inspect_response([RESULT], "worker")
    rule = RoleIdentity(**profile)
    assert rule.inspect_response([RESULT], "worker") == ("observed", "UNVERIFIED")
    assert rule.inspect_response([RESULT | dict(model=MODEL)], "worker") == ("observed", MODEL)
    for change in (
        dict(status="FAILED"),
        dict(error="failed"),
        dict(model="other"),
        dict(model=None),
        dict(conversation_id=None),
        dict(response=[]),
        dict(event="failed"),
        dict(init=dict(model=MODEL)),
    ):
        with pytest.raises(ValueError):
            rule.inspect_response([RESULT | change], "worker")
    with pytest.raises(ValueError):
        frames_from('{"model":null,"model":"other"}')


def test_init_is_only_a_constraint(profile):
    rule = RoleIdentity(**profile)
    strict = RoleIdentity(**(profile | dict(assurance="STRICT")))
    terminal = dict(event="result", result=RESULT)
    matched = dict(event="result", result=RESULT | dict(model=MODEL))
    init = dict(event="init", init=dict(model=MODEL))
    for start in (init, dict(event="init", model=MODEL)):
        with pytest.raises(ValueError):
            strict.inspect_response([start, terminal], "reviewer")
        assert rule.inspect_response([start, terminal], "reviewer") == ("observed", "UNVERIFIED")
        assert rule.inspect_response([start, matched], "reviewer") == ("observed", MODEL)
    for frames in (
        [init, init, terminal],
        [dict(event="init", init=None), terminal],
        [dict(event="init", init=dict(model="other")), matched],
        [dict(event="init", init=dict(conversation_id="other")), terminal],
        [init | dict(conversation_id="other"), terminal],
        [dict(event="progress", model=MODEL), terminal],
        [init, terminal, terminal],
        [init, dict(event="result", result=RESULT | dict(model="other"))],
    ):
        with pytest.raises(ValueError):
            rule.inspect_response(frames, "reviewer")
