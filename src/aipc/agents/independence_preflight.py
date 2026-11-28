"""Prospective reviewer eligibility for an authenticated contributor scope."""

from dataclasses import dataclass
from typing import Literal

from aipc.agents.role_registry import RoleBasedModelRegistry, RoleModelBinding, RoleSelectionRequest

PreflightStatus = Literal[
    "READY", "INCOMPLETE_PROVENANCE", "WORKER_UNAVAILABLE", "NO_INDEPENDENT_REVIEWER"
]


@dataclass(frozen=True)
class IndependencePreflight:
    status: PreflightStatus
    excluded_families: tuple[str, ...] = ()
    reviewers: tuple[RoleModelBinding, ...] = ()


def preflight_review(
    registry: RoleBasedModelRegistry,
    *,
    contributors: tuple[RoleModelBinding, ...],
    scope_complete: bool,
    proposed_worker_id: str | None = None,
) -> IndependencePreflight:
    """Check role eligibility using bindings from verified provenance and trusted observations.

    Run again before a fallback or dispatch using current observations. A ready
    result does not reserve quota or authorize an invocation.
    """
    if not scope_complete or (not contributors and proposed_worker_id is None):
        return IndependencePreflight("INCOMPLETE_PROVENANCE")

    families = {binding.provider_family.strip().casefold() for binding in contributors}
    if proposed_worker_id is not None:
        decision = registry.resolve(
            RoleSelectionRequest(role="worker", explicit_binding_id=proposed_worker_id)
        )
        if decision.selected_binding is None:
            return IndependencePreflight("WORKER_UNAVAILABLE", tuple(sorted(families)))
        families.add(decision.selected_binding.provider_family.strip().casefold())

    excluded = tuple(sorted(families))
    decision = registry.resolve(
        RoleSelectionRequest(
            role="reviewer",
            worker_provider_family=excluded[0],
            reviewer_independence_policy="cross_provider_required",
            required_capabilities=("read_only_review",),
        )
    )
    if decision.selected_binding is None:
        return IndependencePreflight("NO_INDEPENDENT_REVIEWER", excluded)

    reviewers = tuple(
        binding
        for binding in (decision.selected_binding, *decision.fallback_chain)
        if binding.provider_family.strip().casefold() not in families
    )
    return IndependencePreflight(
        "READY" if reviewers else "NO_INDEPENDENT_REVIEWER", excluded, reviewers
    )
