"""Exercise the Controller's settled recovery evidence boundary."""

import pytest

from aipc.controller.errors import ControllerError


def test_recovery_settlement_reuse_requires_the_same_authenticated_evidence(tmp_path):
    from aipc.controller.review_recovery import _verify_settlement, _write_settlement

    target = tmp_path / "controller-result.json"
    key = b"synthetic-nondispatch-controller-test"
    observed = {"authority": "baseline", "gate": "decision", "claim": "request"}
    with pytest.raises(ControllerError, match="unavailable"):
        _verify_settlement(target, key, observed)
    _write_settlement(target, key, observed)
    _verify_settlement(target, key, observed)
    for field in observed:
        with pytest.raises(ControllerError, match="authentication"):
            _verify_settlement(target, key, {**observed, field: "different"})
    with pytest.raises(ControllerError, match="authentication"):
        _verify_settlement(target, b"unrelated-test-material", observed)
    with pytest.raises(ControllerError, match="already exists"):
        _write_settlement(target, key, observed)
