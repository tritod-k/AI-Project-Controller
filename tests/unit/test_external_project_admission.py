"""External milestone identity and filesystem boundary regressions."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from aipc.controller.errors import ControllerError
from aipc.controller.milestone_authorization import (
    MilestoneAuthorizationError,
    require_external_path,
)
from aipc.controller.task_queue import ApprovedTaskContract, PersistentTaskQueue


@pytest.mark.parametrize(
    "milestone", ["milestone-e", "phase-25", "workstream-d", "milestone-c7", "d01"]
)
def test_reserved_identity_cannot_fall_through_to_external(tmp_path: Path, milestone: str) -> None:
    with pytest.raises(ValidationError):
        ApprovedTaskContract(
            milestone_id=milestone,
            phase_id="phase-s0",
            task_id="sample-aipc-001",
            title="Synthetic task",
            objective="Verify admission",
            in_scope=("src/app.py",),
            validation_commands=("python -m pytest -q",),
            approval_id="sample-grant",
            approval_evidence_path=str(tmp_path / "unsigned.json"),
        )


@pytest.mark.parametrize("relative", ["../project/config.json", "../external.json"])
def test_external_paths_reject_parent_traversal(tmp_path: Path, relative: str) -> None:
    with pytest.raises(MilestoneAuthorizationError):
        require_external_path(tmp_path / relative, label="test")


def test_external_paths_reject_symlink_ancestors(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(target, target_is_directory=True)
    assert alias.is_symlink() and alias.resolve(strict=True) == target.resolve(strict=True)
    with pytest.raises(MilestoneAuthorizationError):
        require_external_path(alias / "not-created.json", label="test")


def test_structurally_valid_external_contract_cannot_create_unsigned_queue(tmp_path: Path) -> None:
    queue_path = tmp_path / "canonical_queue.json"
    ledger_path = tmp_path / "repair_budget_ledger.json"
    grant = str(tmp_path / "synthetic-unsigned.json")
    contract = ApprovedTaskContract(
        milestone_id="catalog-validation",
        phase_id="phase-sample",
        task_id="catalog-aipc-001",
        title="Synthetic task",
        objective="Verify structural admission separation",
        in_scope=("src/app.py",),
        validation_commands=("python -m pytest -q",),
        approval_id="sample-grant",
        approval_evidence_path=grant,
    )
    with pytest.raises(ControllerError, match="trust context is required"):
        PersistentTaskQueue(queue_path, repair_budget_path=ledger_path).initialize(
            project_id="sample-catalog",
            milestone_id=contract.milestone_id,
            contracts=(contract,),
            approval_id=contract.approval_id,
            approval_evidence_path=grant,
        )
    assert not queue_path.exists()
    assert not ledger_path.exists()


def test_review_recovery_claim_is_exclusive_and_durable(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    from aipc.controller.review_recovery import claim_reviewer_call

    path = tmp_path / "review-intent.json"

    def claim():
        try:
            claim_reviewer_call(path, approval_id="signed-recovery", request_id="a" * 64)
        except FileExistsError:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(lambda _: claim(), range(2))) == [False, True]
    assert not claim()
