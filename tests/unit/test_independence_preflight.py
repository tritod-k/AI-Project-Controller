"""Offline tests for contributor-aware reviewer selection."""

from aipc.agents.independence_preflight import preflight_review
from aipc.agents.role_registry import (
    ProviderRuntimeObservation,
    RoleBasedModelRegistry,
    RoleModelBinding,
)


def _registry(
    *, agy_read_only: bool = True
) -> tuple[RoleBasedModelRegistry, RoleModelBinding, RoleModelBinding]:
    observations = []
    bindings = []
    for provider, family, auth in (
        ("codex", "openai_codex", "codex_subscription"),
        ("gemini-antigravity", "google_antigravity", "antigravity_subscription"),
    ):
        observations.append(
            ProviderRuntimeObservation(
                provider_id=provider,
                provider_family=family,
                auth_mode=auth,
                runtime_state="QUALIFIED",
                supported_models=("test-model",),
                supported_modes=("worker", "reviewer"),
                capabilities={
                    "read_only_review": (
                        "AVAILABLE" if provider == "codex" or agy_read_only else "BLOCKED"
                    )
                },
            )
        )
        for role in ("worker", "reviewer"):
            bindings.append(
                RoleModelBinding(
                    binding_id=f"{provider}-{role}",
                    role=role,
                    provider_id=provider,
                    provider_family=family,
                    model_id="test-model",
                    model_tier="review_strict" if role == "reviewer" else "fast_worker",
                    execution_mode=role,
                    auth_mode=auth,
                )
            )
    registry = RoleBasedModelRegistry(observations=lambda: tuple(observations))
    for binding in bindings:
        registry.register(binding)
    return registry, bindings[0], bindings[2]


def test_preserves_an_independent_reviewer_for_the_approved_worker() -> None:
    registry, codex, _ = _registry()
    result = preflight_review(
        registry, contributors=(codex,), scope_complete=True, proposed_worker_id=codex.binding_id
    )
    assert result.status == "READY"
    assert [binding.provider_family for binding in result.reviewers] == ["google_antigravity"]


def test_worker_fallback_and_mixed_history_exhaust_independent_reviewers() -> None:
    registry, codex, agy = _registry()
    prospective = preflight_review(
        registry, contributors=(codex,), scope_complete=True, proposed_worker_id=agy.binding_id
    )
    historical = preflight_review(registry, contributors=(codex, agy), scope_complete=True)
    assert prospective == historical
    assert prospective.status == "NO_INDEPENDENT_REVIEWER"
    assert prospective.reviewers == ()
    assert prospective.excluded_families == ("google_antigravity", "openai_codex")


def test_incomplete_attribution_and_unavailable_worker_fail_closed() -> None:
    registry, codex, _ = _registry()
    incomplete = preflight_review(registry, contributors=(codex,), scope_complete=False)
    unbound = preflight_review(registry, contributors=(), scope_complete=True)
    unavailable = preflight_review(
        registry, contributors=(codex,), scope_complete=True, proposed_worker_id="unknown"
    )
    assert incomplete.status == unbound.status == "INCOMPLETE_PROVENANCE"
    assert unavailable.status == "WORKER_UNAVAILABLE"
    assert incomplete.reviewers == unbound.reviewers == unavailable.reviewers == ()


def test_available_provider_without_read_only_review_is_ineligible() -> None:
    registry, codex, _ = _registry(agy_read_only=False)
    result = preflight_review(registry, contributors=(codex,), scope_complete=True)
    assert result.status == "NO_INDEPENDENT_REVIEWER"
    assert result.reviewers == ()
