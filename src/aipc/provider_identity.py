"""Authenticated external CLI identity profiles. Never attest an actual backend."""

import hmac
import json
import re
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
    started = {}
    messages = 0
    for frame in frames[2:-1]:
        item = frame["item"]
        key = item.get("id")
        kind = item.get("type")
        if (
            not isinstance(key, str)
            or not key.strip()
            or key in finished
            or started.get(key, kind) != kind
            or (key in started and frame["type"] == "item.started")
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
        started[key] = kind
        if frame["type"] == "item.completed":
            finished.add(key)
            if kind == "agent_message":
                if not isinstance(item.get("text"), str) or not item["text"].strip():
                    raise ValueError("invalid message")
                messages += 1
    if started.keys() != finished or not messages or (role == "reviewer" and messages != 1):
        raise ValueError("ambiguous final message")


def reported_model(frames, provider, *, require_terminal: bool = True, expected: str | None = None):
    """Only inspect provider metadata, never parse model names from message text."""
    fields = ("item",) if provider == "codex" else ("result", "init")
    foreign = (
        ("result", "init", "conversation_id", "event")
        if provider == "codex"
        else ("item", "thread_id")
    )
    if any(key in frame for frame in frames for key in foreign):
        raise ValueError("mixed provider envelopes")
    if provider != "codex" and any(
        "init" in frame and not isinstance(frame["init"], dict) for frame in frames
    ):
        raise ValueError("invalid init metadata")
    sources = [
        record
        for frame in frames
        for record in [frame, *(frame.get(field) for field in fields)]
        if isinstance(record, dict)
    ]
    values = [record["model"] for record in sources if "model" in record]
    if not values:
        return None
    if any(not isinstance(v, str) or v.strip() != v or not v or v != values[0] for v in values):
        raise ValueError("invalid or conflicting model")
    if values[0] == "UNVERIFIED":
        raise ValueError("literal UNVERIFIED is not a model")
    if expected is not None and values[0] != expected:
        raise ValueError("missing or conflicting model")
    if provider != "codex":
        last = frames[-1]
        has_terminal = "model" in last or (
            isinstance(last.get("result"), dict) and "model" in last["result"]
        )
        if not has_terminal:
            if require_terminal:
                raise ValueError("model not bound to terminal result")
            return None
    return values[0]


def legacy_worker_session(frames, provider):
    """Preserve compact legacy turns, require one session and one terminal response."""
    first = frames[0]
    if provider == "codex":
        types = [frame.get("type") for frame in frames]
        if types == ["thread.started", "turn.completed"]:
            if any(k in f for f in frames for k in ("item", "result", "conversation_id", "event")):
                raise ValueError("ambiguous compact turn")
            session = first.get("thread_id")
            if frames[1].get("thread_id", session) != session or any("error" in f for f in frames):
                raise ValueError("conflicting compact turn")
        else:
            return RoleIdentity.turn_session(frames, "worker", provider)
    else:
        return RoleIdentity.turn_session(frames, "worker", provider)
    if not isinstance(session, str) or not session.strip() or session.strip() != session:
        raise ValueError("invalid thread")
    return session


_IMPLICIT_OR_RESERVED_SELECTORS: frozenset[str] = frozenset(
    {
        "auto",
        "default",
        "latest",
        "unverified",
        "codex-subscription-default",
        "flash",
    }
)
_EXPLICIT_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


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
        from aipc.adapters.codex.transport import (
            RUNTIME_VERSIONS as CODEX_QUALIFIED_RUNTIME_VERSIONS,
        )
        from aipc.adapters.gemini.doctor import is_compatible_agy_version

        codex = self.provider == "codex"
        version_ok = (
            self.version in CODEX_QUALIFIED_RUNTIME_VERSIONS
            if codex
            else is_compatible_agy_version(self.version)
        )
        model_ok = (
            isinstance(self.model, str)
            and bool(self.model)
            and self.model.strip() == self.model
            and not any(ch.isspace() for ch in self.model)
            and ".." not in self.model
            and _EXPLICIT_MODEL_RE.fullmatch(self.model) is not None
            and self.model.lower() not in _IMPLICIT_OR_RESERVED_SELECTORS
        )
        if not Path(self.executable).is_absolute() or not version_ok or not model_ok:
            raise ValueError("unassessed identity profile or implicit selector")
        return self

    def require_runtime(self, report, provider, model, seconds, *, role="worker"):
        from aipc.adapters.subscription_qualification import (
            codex_binary_matches,
            evaluate_runtime_eligibility,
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
            or not evaluate_runtime_eligibility(report, role=role, requested_model=model).eligible
            or (role == "worker" and not report.surfaces.headless_worker_supported)
            or (role == "reviewer" and not report.surfaces.headless_reviewer_supported)
            or (role == "planner" and not report.surfaces.headless_planner_supported)
            or not codex_binary_matches(pin)
            or (provider == "codex" and qualified_codex_worker(report, model, role=role) != pin)
        ):
            raise ControllerError("Signed identity differs from native capability")

    def reported(self, frames):
        value = reported_model(
            frames,
            self.provider,
            require_terminal=(self.assurance == "STRICT"),
            expected=self.model,
        )
        if (value is None and self.assurance == "STRICT") or value not in (None, self.model):
            raise ValueError("missing or conflicting model")
        return value or "UNVERIFIED"

    def inspect_response(self, frames, role):
        session = self.turn_session(frames, role, self.provider)
        if self.provider == "gemini-antigravity" and self.assurance == "SELECTOR_BOUND":
            if role == "reviewer":
                if any(
                    (f.get("event") == "init" and idx != 0)
                    or ("init" in f and f.get("event") != "init")
                    for idx, f in enumerate(frames)
                ):
                    raise ValueError("invalid init metadata")
            else:
                payload = frames[0]
                if "event" in payload or "init" in payload:
                    raise ValueError("ambiguous worker response")
                if not isinstance(payload.get("response"), str) or not payload["response"].strip():
                    raise ValueError("missing worker response")
        return session, self.reported(frames)

    @staticmethod
    def turn_session(frames, role, provider):
        if provider == "codex":
            types = [f.get("type") for f in frames]
            if any("result" in f or "conversation_id" in f or "event" in f for f in frames):
                raise ValueError("conflicting Codex envelope")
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
            if any(
                f.get("thread_id", session) != session
                or ("item" in f and not f["type"].startswith("item."))
                or f.get("item", {}).get("thread_id", session) != session
                for f in frames
            ):
                raise ValueError("conflicting threads")
        else:
            payload = frames[-1]
            if role == "reviewer":
                if (
                    payload.get("event") != "result"
                    or any("result" in f for f in frames[:-1])
                    or sum(f.get("event") == "result" for f in frames) != 1
                    or any(
                        not isinstance(f.get("event"), str) or f["event"] in ("error", "failed", "")
                        for f in frames
                    )
                ):
                    raise ValueError("ambiguous result")
                payload = payload.get("result")
            elif len(frames) != 1 or "result" in payload:
                raise ValueError("ambiguous worker response")
            if not isinstance(payload, dict) or payload.get("status") != "SUCCESS":
                raise ValueError("invalid result")
            if role == "reviewer" and (
                not isinstance(payload.get("response"), str) or not payload["response"].strip()
            ):
                raise ValueError("missing reviewer response")
            if any("init" in f and not isinstance(f["init"], dict) for f in frames):
                raise ValueError("invalid init metadata")
            nested_inits = [f["init"] for f in frames if "init" in f]
            session = payload.get("conversation_id")
            if any(
                "error" in f
                or "thread_id" in f
                or "item" in f
                or f.get("conversation_id", session) != session
                or f.get("status", "SUCCESS") != "SUCCESS"
                for f in [*frames, payload, *nested_inits]
            ):
                raise ValueError("conflicting result")
            if not isinstance(session, str) or not session.strip() or session.strip() != session:
                raise ValueError("invalid conversation")
        return session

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
