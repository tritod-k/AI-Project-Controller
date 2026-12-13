"""Authenticated external CLI identity profiles. Never attest an actual backend."""

import hmac
import json
from pathlib import Path
from typing import Literal
from uuid import UUID

from pydantic import Field, model_validator

from aipc.domain.models import CanonicalRecord
from aipc.storage.json_store import _invalid_constant, _unique_object


def frames_from(raw):
    text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
    strict = dict(object_pairs_hook=_unique_object, parse_constant=_invalid_constant)
    frames = [json.loads(line, **strict) for line in text.split("\n") if line.strip(" \t\r")]
    if not frames or not all(isinstance(f, dict) for f in frames):
        raise ValueError("invalid response frames")
    return frames


def checkpoint_tag(auth, grant_digest, data):
    from aipc.controller.milestone_authorization import load_operator_hmac_key

    key = load_operator_hmac_key(auth.hmac_key_path, forbidden_roots=auth.excluded_roots)
    payload = json.dumps([grant_digest, data], sort_keys=True, allow_nan=False).encode()
    return hmac.digest(key, b"AIPC_CISL_IDENTITY_V1:" + payload, "sha256").hex()


def _check_turn(frames, role):
    usage = frames[-1]["usage"]
    required = {"input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens"}
    if not required.issubset(usage) or any(
        type(n) is not int or not 0 <= n < 2**63 for n in usage.values()
    ):
        raise ValueError("invalid usage")
    finished = set()
    messages = 0
    for frame in frames[2:-1]:
        item = frame["item"]
        key = item.get("id")
        kind = item.get("type")
        if (
            not isinstance(key, str)
            or not key.strip()
            or key in finished
            or kind
            not in (
                "agent_message",
                "reasoning",
                "command_execution",
                "file_change",
                "mcp_tool_call",
                "web_search",
                "todo_list",
            )
        ):
            raise ValueError("invalid Codex item")
        if frame["type"] == "item.completed":
            finished.add(key)
            if kind == "agent_message":
                if not isinstance(item.get("text"), str) or not item["text"].strip():
                    raise ValueError("invalid message")
                messages += 1
    if not messages or (role == "reviewer" and messages != 1):
        raise ValueError("ambiguous final message")


class RoleIdentity(CanonicalRecord):
    assurance: Literal["STRICT", "SELECTOR_BOUND"]
    provider: Literal["codex", "gemini-antigravity"]
    model: str
    executable: str
    sha256: str = Field(pattern="^[0-9a-f]{64}$")
    version: str
    deadline: int = Field(strict=True, ge=1)

    @model_validator(mode="after")
    def validate_profile(self):
        codex = self.provider == "codex"
        if (
            not Path(self.executable).is_absolute()
            or self.version != ("0.160.0" if codex else "1.5.30")
            or not codex
            and self.assurance != "STRICT"
            or self.model
            not in (
                ("gpt-5.3-codex", "gpt-5-codex", "o4-mini")
                if codex
                else ("gemini-4-hydrogen-medium", "gemini-3.8-flash-medium")
            )
        ):
            raise ValueError("unassessed identity profile or implicit selector")
        return self

    def require_runtime(self, report, provider, model, seconds):
        from aipc.adapters.subscription_qualification import (
            codex_binary_matches,
            qualified_codex_worker,
        )
        from aipc.controller.errors import ControllerError

        pin = Path(self.executable), self.sha256
        if (
            report is None
            or (provider, model, seconds) != (self.provider, self.model, self.deadline)
            or report.provider_id != provider
            or report.runtime_version != self.version
            or report.cli_identity != (self.executable, self.sha256)
            or report.cli_executable != self.executable
            or not report.available
            or not report.subscription_auth_present
            or not codex_binary_matches(pin)
            or (provider == "codex" and qualified_codex_worker(report, model) != pin)
        ):
            raise ControllerError("Signed identity differs from native capability")

    def reported(self, frames):
        sources = list(frames)
        sources.extend(f["item"] for f in frames if isinstance(f.get("item"), dict))
        if self.provider != "codex":
            sources.extend(f["result"] for f in frames if isinstance(f.get("result"), dict))
        values = [f["model"] for f in sources if "model" in f]
        if any(value != self.model for value in values) or (
            not values and self.assurance == "STRICT"
        ):
            raise ValueError("missing or conflicting model")
        return values[0] if values else "UNVERIFIED"

    def inspect_response(self, frames, role):
        model = self.reported(frames)
        if self.provider == "codex":
            types = [f.get("type") for f in frames]
            if (
                len(types) < 3
                or types[:2] != ["thread.started", "turn.started"]
                or types[-1] != "turn.completed"
                or not isinstance(frames[-1].get("usage"), dict)
                or any(
                    t not in ("item.started", "item.updated", "item.completed") for t in types[2:-1]
                )
                or any(not isinstance(f.get("item"), dict) for f in frames[2:-1])
                or any("error" in f for f in frames)
            ):
                raise ValueError("invalid Codex turn")
            _check_turn(frames, role)
            session = frames[0].get("thread_id")
            if not isinstance(session, str) or str(UUID(session)) != session:
                raise ValueError("invalid thread")
            if any(f.get("thread_id", session) != session for f in frames):
                raise ValueError("conflicting threads")
        else:
            payload = frames[-1]
            if role == "reviewer":
                if (
                    payload.get("event") != "result"
                    or sum(f.get("event") == "result" for f in frames) != 1
                    or any(
                        not isinstance(f.get("event"), str) or f["event"] in ("error", "failed", "")
                        for f in frames
                    )
                ):
                    raise ValueError("ambiguous result")
                payload = payload.get("result")
            elif len(frames) != 1:
                raise ValueError("ambiguous worker response")
            if not isinstance(payload, dict) or payload.get("status") != "SUCCESS":
                raise ValueError("invalid result")
            session = payload.get("conversation_id")
            if any(
                "error" in f
                or f.get("conversation_id", session) != session
                or f.get("status", "SUCCESS") != "SUCCESS"
                for f in [*frames, payload]
            ):
                raise ValueError("conflicting result")
            if not isinstance(session, str) or not session.strip() or session.strip() != session:
                raise ValueError("invalid conversation")
        return session, model

    def codex_options(self):
        # V1 fixes effective model, first-party routing and login, for both CLI roles.
        return [
            "--ignore-user-config",
            "-c",
            'model_provider="openai"',
            "-c",
            'forced_login_method="chatgpt"',
            "-c",
            'approval_policy="never"',
            "-c",
            'web_search="disabled"',
            "-c",
            "features.multi_agent=false",
        ]


class IdentityPolicy(CanonicalRecord):
    version: Literal["native-cli-v1"]
    worker: RoleIdentity
    reviewer: RoleIdentity

    def evidence(self, role, invocation, session, reported):
        rule = getattr(self, role)
        return {
            "version": self.version,
            "role": role,
            "profile": rule.model_dump(mode="json"),
            "invocation": invocation,
            "session": session,
            "reported": reported,
            "backend_verified": False,
        }
