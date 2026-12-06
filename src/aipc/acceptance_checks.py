"""Side-effect-free checks shared by Controller decisions and isolated acceptance tests."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Collection


def pending_phase_completion(state, phase, required, attempt, candidate_sha, reservations) -> bool:
    return bool(
        state.status == "RUNNING"
        and (
            state.current_phase == phase
            or (
                state.current_phase is None
                and phase in state.completed_phases
                and all_phases_completed(state.completed_phases, required)
            )
        )
        and attempt.gate_verdict == attempt.review_verdict == "PASS"
        and attempt.candidate_sha == candidate_sha
        and attempt.review_id
        and any(
            row.attempt_id == attempt.attempt_id and row.status == "CONSUMED"
            for row in reservations
        )
    )


def reviewer_invocation_summary(counts):
    launches = counts.get("confirmed_process_launches", counts.get("transport_invocations", 0))
    responses = counts["received_provider_responses"]
    unresolved = max(0, launches - responses)
    unsettled_intents = (
        counts.get("durable_call_intents", 0) - responses - counts.get("pre_launch_failures", 0)
    )
    return {
        **counts,
        "unresolved_transport_invocations": unresolved,
        "ambiguous_or_interrupted_outcomes": max(unresolved, unsettled_intents),
    }


_DOCKER_NODE = re.compile(r"^(\S+::.+?)\s+(PASSED|FAILED|SKIPPED|ERROR)(?:\s|\[|$)", re.M)
_PYTEST_BAD_SUMMARY = re.compile(r"\b[1-9]\d*\s+(?:failed|error|errors|skipped|xfailed)\b", re.I)


def criterion_transcript_corroborates_pass(log_text: str, test_node_id: str) -> bool:
    """Verify the retained pytest transcript explicitly records PASSED for the exact test node."""
    if not log_text or not test_node_id:
        return False
    norm_expected = test_node_id.replace("\\", "/").strip()
    if _PYTEST_BAD_SUMMARY.search(log_text):
        return False
    matched_expected = False
    for raw_node, status in _DOCKER_NODE.findall(log_text):
        norm_obs = raw_node.replace("\\", "/").strip()
        if status != "PASSED":
            return False
        if norm_obs == norm_expected or norm_obs.startswith(norm_expected + "["):
            matched_expected = True
    return matched_expected


def all_phases_completed(completed: Collection[str], required: Collection[str]) -> bool:
    return bool(required) and set(completed) == set(required)


def reviewer_runtime_qualified(observation, *, identity, model, authenticated, eligible) -> bool:
    return (
        (observation.provider_id, observation.provider_family, observation.auth_mode) == identity
        and observation.operating_profile == "subscription_only"
        and authenticated
        and "reviewer" in observation.supported_modes
        and observation.capabilities.get("read_only_review") == "AVAILABLE"
        and model in observation.supported_models
        and observation.model_states.get(model, "QUALIFIED") == "QUALIFIED"
        and eligible
    )


def recovery_settlement_bytes(key: bytes, evidence: dict) -> bytes:
    payload = json.dumps(
        evidence, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode()
    mac = hmac.digest(key, b"AIPC_EXTERNAL_REVIEW_SETTLEMENT_V1\0" + payload, "sha256")
    return mac.hex().encode() + b"\n" + payload


def recovery_response_identity_matches(
    request, expected_request, response, observed_session, excluded
):
    return (
        isinstance(request, str)
        and re.fullmatch(r"[a-f0-9]{64}", request) is not None
        and request == expected_request
        and isinstance(response, str)
        and bool(response)
        and response not in excluded
        and response == observed_session
    )


def criterion_log_matches(log: bytes, expected_digest: str | None) -> bool:
    return (
        bool(log)
        and expected_digest is not None
        and hmac.compare_digest(hashlib.sha256(log).hexdigest(), expected_digest)
    )


def scoped_docker_outcomes(summary, log, requirements):
    observed = _DOCKER_NODE.findall(log)
    nodes = tuple(node for node, _ in observed)
    error = "required named outcomes do not match signed test scope and counts"
    if (
        not summary
        or summary.failed
        or summary.skipped
        or summary.passed != len(nodes)
        or summary.total != len(nodes)
        or len(set(nodes)) != len(nodes)
        or any(status != "PASSED" for _, status in observed)
    ):
        raise ValueError(error)
    results = {}
    for policy in requirements:
        expected = set(policy.expected_nodes)
        paths = set(policy.test_paths)
        matched = tuple(
            node
            for node in nodes
            if node.split("::", 1)[0] in paths and (not expected or node in expected)
        )
        if (
            len(matched) < policy.minimum_passed
            or {node.split("::", 1)[0] for node in matched} != paths
            or (expected and set(matched) != expected)
        ):
            raise ValueError(error)
        results[policy.criterion_id] = matched
    # Overlapping criteria may cite the same observed node without counting it twice.
    if len(results) != len(requirements) or set(nodes) != {
        node for matched in results.values() for node in matched
    }:
        raise ValueError(error)
    return results


_LEGACY_MILESTONES = frozenset(
    {
        "milestone-a",
        "milestone-b",
        "milestone-c",
        "milestone-c5",
        "milestone-c6",
        "milestone-c7",
        "milestone-d",
    }
)


def _norm_milestone_id(milestone_id: str) -> str:
    low = milestone_id.strip().lower().replace("_", "-")
    if low in {"milestone-c5", "milestone-c.5", "c.5"}:
        return "milestone-c5"
    if low in {"milestone-c6", "milestone-c.6", "c.6"}:
        return "milestone-c6"
    return low


def external_ledger_mutation_authorized(
    *,
    state_milestone_id: str,
    trust_context_present: bool,
    is_external: bool | None = None,
    grant_milestone_id: str | None = None,
    grant_task_id: str | None = None,
    effective_policy_id: str | None = None,
    effective_approval_id: str | None = None,
    effective_policy_sha256: str | None = None,
    supplied_policy_matches: bool = True,
    reservation: object | None = None,
) -> bool:
    """Enforce authenticated authority and reservation binding for external Ledger mutations."""
    norm_state = _norm_milestone_id(state_milestone_id)
    external = (
        is_external
        if is_external is not None
        else (
            norm_state not in _LEGACY_MILESTONES
            and not norm_state.startswith(("milestone-", "workstream-", "phase-"))
        )
    )
    if not external:
        return True
    if not trust_context_present or grant_milestone_id is None or grant_task_id is None:
        raise ValueError("External Ledger requires signed policy and milestone trust context")
    if not effective_policy_id or not effective_approval_id or not effective_policy_sha256:
        raise ValueError("External Ledger requires verified effective policy metadata")
    if not supplied_policy_matches:
        raise ValueError("External Ledger policy trust mismatch")
    if _norm_milestone_id(grant_milestone_id) != norm_state:
        raise ValueError("External Ledger grant milestone mismatch")
    if reservation is not None:
        res_ms = _norm_milestone_id(str(getattr(reservation, "milestone_id", "")))
        res_task = getattr(reservation, "task_id", None)
        res_root = getattr(reservation, "root_task", None)
        res_approval = getattr(reservation, "approval_id", None)
        res_sha = getattr(reservation, "policy_sha256", None)
        if (
            res_ms != norm_state
            or res_ms != _norm_milestone_id(grant_milestone_id)
            or res_task != grant_task_id
            or res_root != grant_task_id
            or res_approval != effective_approval_id
            or not isinstance(res_sha, str)
            or not hmac.compare_digest(res_sha, effective_policy_sha256)
        ):
            res_id = getattr(reservation, "reservation_id", "<unknown>")
            raise ValueError(
                f"External Ledger reservation '{res_id}' fails authenticated grant/policy binding"
            )
    return True
