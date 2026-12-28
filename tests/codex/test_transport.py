import asyncio
import importlib
from types import SimpleNamespace

import pytest


def test_denial_guard_never_accepts_provider_escalation():
    module = importlib.import_module("aipc.adapters.codex.transport")
    for method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval"):
        assert module.deny_escalation(method, {"anything": "untrusted"}) == {"decision": "decline"}
    with pytest.raises(module.CodexProtocolError):
        module.deny_escalation("unknown/requestApproval", {})


def test_guard_installed_before_sdk_initialization():
    module = importlib.import_module("aipc.adapters.codex.transport")
    sync = SimpleNamespace(_approval_handler=lambda *args: {"decision": "accept"})
    client = SimpleNamespace(_client=SimpleNamespace(_sync=sync))
    module.install_denial_guard(client)
    assert sync._approval_handler("item/fileChange/requestApproval", {}) == {"decision": "decline"}
    with pytest.raises(module.CodexUnsupportedVersionError):
        module.install_denial_guard(SimpleNamespace())


def test_sdk_options_never_inherit_auto_review(tmp_path, monkeypatch):
    async def exercise():
        module = importlib.import_module("aipc.adapters.codex.transport")
        config_api = importlib.import_module("aipc.adapters.codex.config")
        config = config_api.CodexAdapterConfig(
            primary_workspace=tmp_path, state_root=tmp_path / "state"
        )
        transport = module.SdkCodexTransport(config)
        monkeypatch.setattr(
            transport,
            "_sdk",
            lambda: SimpleNamespace(
                ApprovalMode=SimpleNamespace(deny_all=SimpleNamespace(value="deny_all")),
                Sandbox=SimpleNamespace(workspace_write=SimpleNamespace(value="workspace-write")),
            ),
        )
        options = transport.thread_options(tmp_path)
        assert options["approval_mode"].value == "deny_all"
        assert options["sandbox"].value == "workspace-write"
        assert options["config"]["sandbox_workspace_write"]["network_access"] is False
        assert options["config"]["sandbox_workspace_write"]["writable_roots"] == []

    asyncio.run(exercise())


@pytest.mark.parametrize(
    "change",
    ["approval", "reviewer", "network", "roots", "mcp", "hooks", "tmpdir", "slash_tmp", "web"],
)
def test_effective_runtime_policy_must_not_expand_authority(change):
    module = importlib.import_module("aipc.adapters.codex.transport")
    c = {
        "approval_policy": "never",
        "approvals_reviewer": "user",
        "sandbox_mode": "workspace-write",
        "sandbox_workspace_write": {
            "network_access": False,
            "writable_roots": [],
            "exclude_tmpdir_env_var": True,
            "exclude_slash_tmp": True,
        },
        "web_search": "disabled",
        "mcp_servers": {},
        "hooks": {},
    }
    if change == "approval":
        c["approval_policy"] = "on-request"
    elif change == "reviewer":
        c["approvals_reviewer"] = "auto_review"
    elif change == "network":
        c["sandbox_workspace_write"]["network_access"] = True
    elif change == "roots":
        c["sandbox_workspace_write"]["writable_roots"] = ["/outside"]
    elif change == "mcp":
        c["mcp_servers"] = {"server": {"enabled": True}}
    elif change == "hooks":
        c["hooks"] = {"PreToolUse": [{"command": "external"}]}
    elif change == "web":
        c["web_search"] = "live"
    else:
        key = "exclude_tmpdir_env_var" if change == "tmpdir" else "exclude_slash_tmp"
        c["sandbox_workspace_write"][key] = False
    with pytest.raises(module.CodexProtocolError):
        module.validate_effective_config(c, "workspace_write")


def test_mcp_overrides_use_runtime_key_syntax_and_reject_ambiguous_names():
    module = importlib.import_module("aipc.adapters.codex.transport")
    assert module.mcp_disables({"fixture": {}}) == ("mcp_servers.fixture.enabled=false",)
    for name in ('quoted"key', "dotted.key", "line\nbreak"):
        with pytest.raises(module.CodexProtocolError):
            module.mcp_disables({name: {}})


def test_sdk_transport_accepts_unseen_compatible_version_and_rejects_missing_surface(
    tmp_path, monkeypatch
):
    import importlib.metadata

    module = importlib.import_module("aipc.adapters.codex.transport")
    config_api = importlib.import_module("aipc.adapters.codex.config")
    config = config_api.CodexAdapterConfig(
        primary_workspace=tmp_path, state_root=tmp_path / "state"
    )
    transport = module.SdkCodexTransport(config)

    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.165.0")
    fake_sdk = SimpleNamespace(
        AsyncCodex=object,
        CodexConfig=object,
        ApprovalMode=SimpleNamespace(deny_all=SimpleNamespace(value="deny_all")),
        Sandbox=SimpleNamespace(
            read_only=SimpleNamespace(value="read-only"),
            workspace_write=SimpleNamespace(value="workspace-write"),
        ),
        AsyncTurnHandle=object,
    )
    orig_import = importlib.import_module

    def mock_import(name, *args, **kwargs):
        if name == "openai_codex":
            return fake_sdk
        if name == "openai_codex.generated.v2_all":
            return SimpleNamespace(ConfigReadResponse=object)
        return orig_import(name, *args, **kwargs)

    monkeypatch.setattr(importlib, "import_module", mock_import)
    assert transport._sdk() is fake_sdk
    assert transport.sdk_version == "0.165.0"

    broken_transport = module.SdkCodexTransport(config)
    fake_sdk_missing_turn = SimpleNamespace(
        AsyncCodex=object,
        CodexConfig=object,
        ApprovalMode=SimpleNamespace(deny_all=SimpleNamespace(value="deny_all")),
        Sandbox=SimpleNamespace(
            read_only=SimpleNamespace(value="read-only"),
            workspace_write=SimpleNamespace(value="workspace-write"),
        ),
    )
    monkeypatch.setattr(
        importlib,
        "import_module",
        lambda name, *a, **kw: (
            fake_sdk_missing_turn if name == "openai_codex" else orig_import(name, *a, **kw)
        ),
    )
    with pytest.raises(module.CodexUnsupportedVersionError):
        broken_transport._sdk()


def test_sdk_transport_rejects_shell_shim_runtime_path(tmp_path):
    module = importlib.import_module("aipc.adapters.codex.transport")
    config_api = importlib.import_module("aipc.adapters.codex.config")
    shim = tmp_path / "codex.cmd"
    shim.write_text("@echo off\n", encoding="utf-8")
    config = config_api.CodexAdapterConfig(
        primary_workspace=tmp_path, state_root=tmp_path / "state", runtime_path=shim
    )
    transport = module.SdkCodexTransport(config)
    transport.sdk = SimpleNamespace()
    with pytest.raises(module.CodexUnsupportedVersionError):
        asyncio.run(transport.readiness(tmp_path))


def test_sdk_transport_readiness_accepts_unseen_runtime_version_separately(tmp_path, monkeypatch):
    import importlib.metadata

    module = importlib.import_module("aipc.adapters.codex.transport")
    config_api = importlib.import_module("aipc.adapters.codex.config")
    config = config_api.CodexAdapterConfig(
        primary_workspace=tmp_path, state_root=tmp_path / "state"
    )
    transport = module.SdkCodexTransport(config)

    class FakeClient:
        def __init__(self, cfg):
            self.metadata = SimpleNamespace(
                serverInfo=SimpleNamespace(version="0.167.0 (build 1)")
            )
            self._client = SimpleNamespace(
                _sync=SimpleNamespace(_approval_handler=lambda *a: None)
            )

        async def __aenter__(self):
            return self

        async def account(self, refresh_token=False):
            return SimpleNamespace(account=SimpleNamespace(type="chatgpt"))

        async def close(self):
            pass

    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.165.0")
    fake_sdk = SimpleNamespace(
        AsyncCodex=FakeClient,
        CodexConfig=lambda **kw: SimpleNamespace(**kw),
        ApprovalMode=SimpleNamespace(deny_all=SimpleNamespace(value="deny_all")),
        Sandbox=SimpleNamespace(
            read_only=SimpleNamespace(value="read-only"),
            workspace_write=SimpleNamespace(value="workspace-write"),
        ),
        AsyncTurnHandle=object,
    )
    orig_import = importlib.import_module
    monkeypatch.setattr(
        importlib,
        "import_module",
        lambda name, *a, **kw: (
            fake_sdk
            if name == "openai_codex"
            else SimpleNamespace(ConfigReadResponse=object)
            if name == "openai_codex.generated.v2_all"
            else orig_import(name, *a, **kw)
        ),
    )

    async def fake_effective(_client, _ws):
        return {
            "approval_policy": "never",
            "approvals_reviewer": "user",
            "sandbox_mode": "workspace-write",
            "sandbox_workspace_write": {
                "network_access": False,
                "writable_roots": [],
                "exclude_tmpdir_env_var": True,
                "exclude_slash_tmp": True,
            },
            "web_search": "disabled",
            "mcp_servers": {},
            "hooks": {},
            "features": {},
        }

    monkeypatch.setattr(transport, "_effective", fake_effective)
    info = asyncio.run(transport.readiness(tmp_path))
    assert info == {"sdk_version": "0.165.0", "runtime_version": "0.167.0"}
