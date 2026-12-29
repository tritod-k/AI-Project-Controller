"""Public SDK-shaped client double; no Codex package import or subprocess."""

import asyncio
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from tests.codex.test_adapter import setup

from aipc.adapters.codex import CodexAdapterConfig
from aipc.adapters.codex.errors import (
    CodexAuthenticationError,
    CodexSessionLostError,
    CodexTransportError,
    CodexUnsupportedVersionError,
)
from aipc.adapters.codex.transport import SdkCodexTransport


def sdk_transport(tmp_path, monkeypatch, failure=None, version="0.160.0", authenticated=True):
    calls = []

    class Thread:
        id = "thread"

        async def read(self, **kwargs):
            calls.append(("read", kwargs))
            return NS(
                thread=NS(
                    id=self.id,
                    cwd=NS(root=str(tmp_path)),
                    turns=[NS(id="turn", status=NS(value="completed"))],
                )
            )

        async def turn(self, prompt, **kwargs):
            calls.append(("turn", kwargs))
            if failure == "turn":
                raise RuntimeError("FAKE_ONLY provider error")
            return NS(id="turn", thread_id="thread")

    class Client:
        def __init__(self, config):
            self._client = NS(_sync=NS(_approval_handler=lambda *args: {"decision": "accept"}))
            self.metadata = NS(serverInfo=NS(version=version))

        async def __aenter__(self):
            assert self._client._sync._approval_handler("item/fileChange/requestApproval", {}) == {
                "decision": "decline"
            }
            calls.append(("init", {}))
            if failure == "launch":
                raise FileNotFoundError("FAKE_ONLY")
            return self

        async def account(self, **kwargs):
            return NS(account=NS(root=NS(type="chatgpt")) if authenticated else None)

        async def thread_start(self, **kwargs):
            calls.append(("thread", kwargs))
            if failure == "thread":
                raise RuntimeError("FAKE_ONLY")
            return Thread()

        async def thread_resume(self, thread_id, **kwargs):
            calls.append(("resume", kwargs))
            if failure == "resume":
                raise RuntimeError("FAKE_ONLY")
            return Thread()

        async def close(self):
            calls.append(("close", {}))

    sdk = NS(
        AsyncCodex=Client,
        CodexConfig=lambda **kwargs: NS(**kwargs),
        ApprovalMode=NS(deny_all="deny_all"),
        Sandbox=NS(workspace_write="workspace_write"),
    )
    config = CodexAdapterConfig(primary_workspace=tmp_path, state_root=tmp_path / "unused")
    t = SdkCodexTransport(config)
    monkeypatch.setattr(t, "_sdk", lambda: sdk)

    async def effective(*args):
        return t.safe_config()

    monkeypatch.setattr(t, "_effective", effective)
    return t, calls


def test_public_sdk_start_resume_turn_options(tmp_path, monkeypatch):
    async def exercise():
        t, calls = sdk_transport(tmp_path, monkeypatch)
        await t.readiness(tmp_path)
        thread_id = await t.start_thread(tmp_path)
        turn_id = await t.start_turn("thread", "fixture", tmp_path)
        await t.attach("thread", "turn", tmp_path)
        await t.close()
        return thread_id, turn_id, calls

    thread_id, turn_id, calls = asyncio.run(exercise())
    assert thread_id == "thread"
    assert turn_id == "turn"
    for operation, kwargs in calls:
        if operation in ("thread", "turn", "resume"):
            assert kwargs["approval_mode"] == "deny_all"
            assert kwargs["cwd"] == str(tmp_path)
            if operation == "turn":
                assert "sandbox" not in kwargs  # inherit validated thread policy
            else:
                assert kwargs["sandbox"] == "workspace_write"


@pytest.mark.parametrize("failure", ["launch", "thread", "turn", "resume"])
def test_sdk_failures_are_typed_not_task_failure(failure, tmp_path, monkeypatch):
    from aipc.adapters.codex.errors import CodexUnavailableError

    async def exercise():
        t, _ = sdk_transport(tmp_path, monkeypatch, failure=failure)
        try:
            if failure == "launch":
                with pytest.raises((CodexUnavailableError, CodexTransportError)) as captured:
                    await t.readiness(tmp_path)
                return captured.value
            await t.readiness(tmp_path)
            if failure == "thread":
                with pytest.raises((CodexUnavailableError, CodexTransportError)) as captured:
                    await t.start_thread(tmp_path)
                return captured.value
            thread = await t.start_thread(tmp_path)
            if failure == "turn":
                with pytest.raises((CodexUnavailableError, CodexTransportError)) as captured:
                    await t.start_turn(thread, "fixture", tmp_path)
                return captured.value
            await t.start_turn(thread, "fixture", tmp_path)
            with pytest.raises((CodexUnavailableError, CodexTransportError)) as captured:
                await t.attach(thread, "turn", tmp_path)
            return captured.value
        finally:
            await t.close()

    exc = asyncio.run(exercise())
    assert isinstance(exc, (CodexUnavailableError, CodexTransportError))
    assert "FAKE_ONLY" not in str(exc)


@pytest.mark.parametrize("version", ["0.158.0", "9.0.0"])
def test_compatible_runtime_readiness_preserves_denial_without_thread(
    version, tmp_path, monkeypatch
):
    async def exercise():
        t, calls = sdk_transport(tmp_path, monkeypatch, version=version)
        try:
            info = await t.readiness(tmp_path)
            decision = t.client._client._sync._approval_handler(
                "item/commandExecution/requestApproval", {}
            )
            return info, calls, decision
        finally:
            await t.close()

    info, calls, decision = asyncio.run(exercise())
    assert info["runtime_version"] == version
    assert not any(name == "thread" for name, _ in calls)
    assert not any(name == "turn" for name, _ in calls)
    assert decision == {"decision": "decline"}


@pytest.mark.parametrize("version", ["unknown", "", "   ", None, "not-a-version", "1.2.x"])
def test_unsupported_runtime_never_creates_thread(
    version, tmp_path, monkeypatch, canonical_payloads
):
    observed_calls = []

    async def exercise():
        worker, task, _, _ = setup(tmp_path, canonical_payloads)
        t, calls = sdk_transport(Path(task.workspace), monkeypatch, version=version)
        worker.transport = t
        try:
            with pytest.raises(CodexUnsupportedVersionError) as captured:
                await worker.start(task)
            return captured.value
        finally:
            observed_calls.extend(calls)
            await t.close()

    exc = asyncio.run(exercise())
    assert isinstance(exc, CodexUnsupportedVersionError)
    assert not any(name in ("thread", "turn") for name, _ in observed_calls)


def test_missing_auth_never_creates_thread(tmp_path, monkeypatch):
    t, calls = sdk_transport(tmp_path, monkeypatch, authenticated=False)

    async def exercise():
        await t.readiness(tmp_path)

    with pytest.raises(CodexAuthenticationError):
        asyncio.run(exercise())
    assert not any(name == "thread" for name, _ in calls)


def test_wrong_stored_turn_not_replaced(tmp_path, monkeypatch):
    t, calls = sdk_transport(tmp_path, monkeypatch)

    async def exercise():
        try:
            with pytest.raises(CodexSessionLostError) as captured:
                await t.attach("thread", "other", tmp_path)
            return captured.value
        finally:
            await t.close()

    exc = asyncio.run(exercise())
    assert isinstance(exc, CodexSessionLostError)
    assert not any(name == "turn" for name, _ in calls)


@pytest.mark.parametrize("stage", ["init", "account", "effective"])
def test_readiness_timeout_closes_owned_client(stage, tmp_path, monkeypatch):
    t, calls = sdk_transport(tmp_path, monkeypatch)

    async def blocked(*args, **kwargs):
        calls.append(("spawned", {}))
        await asyncio.sleep(10)

    if stage == "effective":
        monkeypatch.setattr(t, "_effective", blocked)
    else:
        method = "__aenter__" if stage == "init" else "account"
        monkeypatch.setattr(t._sdk().AsyncCodex, method, blocked)

    async def exercise():
        try:
            with pytest.raises(TimeoutError) as captured:
                await asyncio.wait_for(t.readiness(tmp_path), 0.02)
            return captured.value
        finally:
            await t.close()

    exc = asyncio.run(exercise())
    assert isinstance(exc, TimeoutError)
    assert sum(name == "close" for name, _ in calls) == 1


def test_resume_rejects_unowned_active_turn(tmp_path, monkeypatch):
    from aipc.adapters.codex.errors import CodexProtocolError

    t, calls = sdk_transport(tmp_path, monkeypatch)
    reached_attach = False

    async def read(*args, **kwargs):
        return NS(
            thread=NS(
                id="thread",
                cwd=NS(root=str(tmp_path)),
                turns=[
                    NS(id="turn", status=NS(value="completed")),
                    NS(id="human-turn", status=NS(value="inProgress")),
                ],
            )
        )

    async def exercise():
        nonlocal reached_attach
        try:
            await t.start_thread(tmp_path)
            monkeypatch.setattr(type(t.threads["thread"]), "read", read)
            reached_attach = True
            with pytest.raises(CodexProtocolError) as captured:
                await t.attach("thread", "turn", tmp_path)
            return captured.value
        finally:
            await t.close()

    exc = asyncio.run(exercise())
    assert isinstance(exc, CodexProtocolError)
    assert reached_attach
    assert not any(name == "turn" for name, _ in calls)


@pytest.mark.parametrize("operation", ["thread", "turn"])
def test_sdk_never_rebinds_duplicate_provider_identity(operation, tmp_path, monkeypatch):
    from aipc.adapters.codex.errors import CodexProtocolError

    t, _ = sdk_transport(tmp_path, monkeypatch)
    reached_duplicate = False

    async def exercise():
        nonlocal reached_duplicate
        try:
            await t.start_thread(tmp_path)
            if operation == "turn":
                await t.start_turn("thread", "fixture", tmp_path)
            reached_duplicate = True
            with pytest.raises(CodexProtocolError) as captured:
                if operation == "turn":
                    await t.start_turn("thread", "other fixture", tmp_path)
                else:
                    await t.start_thread(tmp_path)
            return captured.value
        finally:
            await t.close()

    exc = asyncio.run(exercise())
    assert isinstance(exc, CodexProtocolError)
    assert reached_duplicate


@pytest.mark.parametrize(
    "account_response",
    [
        NS(account=NS(root=NS(type="chatgpt"))),
        NS(account=NS(type="chatgpt")),
    ],
)
def test_chatgpt_account_shapes_admit_readiness(account_response, tmp_path, monkeypatch):
    t, calls = sdk_transport(tmp_path, monkeypatch)

    async def account(self, **kwargs):
        return account_response

    monkeypatch.setattr(t._sdk().AsyncCodex, "account", account)

    async def exercise():
        try:
            return await t.readiness(tmp_path)
        finally:
            await t.close()

    info = asyncio.run(exercise())
    assert info["runtime_version"] == "0.160.0"
    assert not any(name in ("thread", "turn") for name, _ in calls)


@pytest.mark.parametrize(
    "account_response",
    [
        None,
        NS(),
        NS(account=None),
        NS(account=NS()),
        NS(account=NS(root=None)),
        NS(account=NS(root=NS())),
        NS(account=NS(root=NS(type="apiKey"))),
        NS(account=NS(type="apiKey")),
        NS(account=NS(root=NS(type="bedrock"))),
        NS(account=NS(root=NS(type="unknown"))),
    ],
)
def test_non_chatgpt_or_malformed_account_rejects_and_cleans_up(
    account_response, tmp_path, monkeypatch
):
    t, calls = sdk_transport(tmp_path, monkeypatch)

    async def account(self, **kwargs):
        return account_response

    monkeypatch.setattr(t._sdk().AsyncCodex, "account", account)

    async def exercise():
        await t.readiness(tmp_path)

    with pytest.raises(CodexAuthenticationError):
        asyncio.run(exercise())
    assert t.client is None
    assert sum(name == "close" for name, _ in calls) == 1
    assert not any(name in ("thread", "turn") for name, _ in calls)


@pytest.mark.parametrize(
    ("replacement_account", "should_succeed"),
    [
        (NS(account=NS(root=NS(type="chatgpt"))), True),
        (NS(account=NS(root=NS(type="apiKey"))), False),
        (NS(account=None), False),
    ],
)
def test_mcp_disable_replacement_revalidates_chatgpt_account(
    replacement_account, should_succeed, tmp_path, monkeypatch
):
    t, calls = sdk_transport(tmp_path, monkeypatch)
    account_calls = 0
    effective_calls = 0

    async def account(self, **kwargs):
        nonlocal account_calls
        account_calls += 1
        if account_calls == 1:
            return NS(account=NS(root=NS(type="chatgpt")))
        return replacement_account

    async def effective(*args):
        nonlocal effective_calls
        effective_calls += 1
        cfg = t.safe_config()
        if effective_calls == 1:
            cfg["mcp_servers"] = {"host_srv": {"enabled": True}}
        return cfg

    monkeypatch.setattr(t._sdk().AsyncCodex, "account", account)
    monkeypatch.setattr(t, "_effective", effective)

    async def exercise():
        if should_succeed:
            try:
                info = await t.readiness(tmp_path)
                init_count = sum(name == "init" for name, _ in calls)
                close_count_before_close = sum(name == "close" for name, _ in calls)
                return info, init_count, close_count_before_close
            finally:
                await t.close()
        return await t.readiness(tmp_path)

    if should_succeed:
        info, init_count, close_count_before_close = asyncio.run(exercise())
        assert info["runtime_version"] == "0.160.0"
        assert init_count == 2
        assert close_count_before_close == 1
    else:
        with pytest.raises(CodexAuthenticationError):
            asyncio.run(exercise())
        assert t.client is None
        assert sum(name == "init" for name, _ in calls) == 2
        assert sum(name == "close" for name, _ in calls) == 2
    assert not any(name in ("thread", "turn") for name, _ in calls)


@pytest.mark.parametrize("version", ["0.158.0", "0.169.0", "9.0.0"])
def test_mcp_disable_replacement_accepts_matching_unseen_version(version, tmp_path, monkeypatch):
    t, calls = sdk_transport(tmp_path, monkeypatch, version=version)
    effective_calls = 0

    async def effective(*args):
        nonlocal effective_calls
        effective_calls += 1
        cfg = t.safe_config()
        if effective_calls == 1:
            cfg["mcp_servers"] = {"host_srv": {"enabled": True}}
        return cfg

    monkeypatch.setattr(t, "_effective", effective)

    async def exercise():
        info = await t.readiness(tmp_path)
        close_before = sum(name == "close" for name, _ in calls)
        decision = t.client._client._sync._approval_handler(
            "item/commandExecution/requestApproval", {}
        )
        await t.close()
        return info, close_before, decision

    info, close_before, decision = asyncio.run(exercise())
    assert info["runtime_version"] == version
    assert sum(name == "init" for name, _ in calls) == 2
    assert close_before == 1
    assert not any(name in ("thread", "turn") for name, _ in calls)
    assert decision == {"decision": "decline"}
    assert sum(name == "close" for name, _ in calls) == 2


@pytest.mark.parametrize(
    ("initial_version", "replacement_version"),
    [
        ("0.160.0", "0.169.0"),
        ("0.160.0", None),
        ("0.160.0", ""),
        ("0.160.0", "   "),
        ("0.160.0", "unknown"),
        ("0.160.0", "not-a-version"),
        ("0.160.0", "1.2.x"),
    ],
)
def test_mcp_disable_replacement_rejects_changed_missing_or_malformed_version(
    initial_version, replacement_version, tmp_path, monkeypatch
):
    t, calls = sdk_transport(tmp_path, monkeypatch, version=initial_version)
    client_cls = t._sdk().AsyncCodex
    orig_init = client_cls.__init__
    versions = iter((initial_version, replacement_version))
    effective_calls = 0

    def init_with_version(self, config):
        orig_init(self, config)
        self.metadata = NS(serverInfo=NS(version=next(versions)))

    async def effective(*args):
        nonlocal effective_calls
        effective_calls += 1
        cfg = t.safe_config()
        if effective_calls == 1:
            cfg["mcp_servers"] = {"host_srv": {"enabled": True}}
        return cfg

    monkeypatch.setattr(client_cls, "__init__", init_with_version)
    monkeypatch.setattr(t, "_effective", effective)

    async def exercise():
        await t.readiness(tmp_path)

    with pytest.raises(CodexUnsupportedVersionError):
        asyncio.run(exercise())
    assert t.client is None
    assert t.info is None
    assert sum(name == "init" for name, _ in calls) == 2
    assert sum(name == "close" for name, _ in calls) == 2
    assert not any(name in ("thread", "turn") for name, _ in calls)
