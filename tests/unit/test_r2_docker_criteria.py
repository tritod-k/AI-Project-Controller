"""Check aggregate Docker verification and assignment to individual signed criteria."""

import json

import pytest

from aipc.evidence.models import ContainerSnapshotVerificationReceipt, DockerCriterion
from aipc.evidence.native_verification import sha256, verify_native_docker

ONE = "tests/test_one.py::test_one"
TWO = "tests/test_two.py::test_two"
EXTRA = "tests/test_one.py::test_unsigned"
IMAGE = "sha256:" + "a" * 64


def criterion(name, *nodes):
    return DockerCriterion(
        criterion_id=name,
        image=IMAGE,
        test_paths=tuple(dict.fromkeys(node.split("::", 1)[0] for node in nodes)),
        expected_nodes=nodes,
        minimum_passed=len(nodes),
    )


@pytest.mark.parametrize(
    ("results", "total", "valid"),
    [
        (((ONE, "PASSED"), (TWO, "PASSED")), 2, True),
        (((ONE, "PASSED"), (TWO, "PASSED"), (EXTRA, "PASSED")), 3, False),
        (((ONE, "PASSED"), (ONE, "PASSED"), (TWO, "PASSED")), 3, False),
        (((ONE, "PASSED"),), 1, False),
        (((ONE, "PASSED"), (TWO, "PASSED")), 3, False),
        (((ONE, "PASSED"), (TWO, "SKIPPED")), 2, False),
        (((ONE, "PASSED"), (TWO, "FAILED")), 2, False),
    ],
)
def test_docker_verification_scopes_multiple_criteria(tmp_path, monkeypatch, results, total, valid):
    inventory = {node.split("::", 1)[0]: "b" * 64 for node in (ONE, TWO)}
    monkeypatch.setattr(
        "aipc.evidence.native_verification.git_blob_inventory", lambda *_: inventory
    )
    digest = sha256(json.dumps(inventory, sort_keys=True, separators=(",", ":")).encode())
    command = ("python -m pytest -v tests/test_one.py tests/test_two.py",)
    counts = {
        state: sum(actual == state.upper() for _, actual in results)
        for state in ("failed", "skipped")
    }
    receipt = ContainerSnapshotVerificationReceipt(
        passed=True,
        pre_snapshot_hashes=inventory,
        post_snapshot_hashes=inventory,
        copy_inventory_digests=(digest, digest),
        snapshot_immutable=True,
        host_git_diff_check_passed=True,
        container_image=IMAGE,
        exit_codes=(0,),
        commands_executed=command,
        tests_summary={"total": total, "passed": total - sum(counts.values()), **counts},
        log_text="\n".join(f"{node} {status}" for node, status in results),
    )
    options = dict(
        baseline="c" * 40,
        candidate="d" * 40,
        worker_receipt_sha256=None,
        receipt=receipt,
        expected_commands=command,
        requirements=(
            criterion("AC-one", ONE),
            criterion("AC-two", TWO),
            criterion("AC-shared", ONE, TWO),
        ),
        origin="standalone_deterministic",
    )
    if valid:
        assert verify_native_docker(tmp_path, **options).passed_nodes == {
            "AC-one": (ONE,),
            "AC-two": (TWO,),
            "AC-shared": (ONE, TWO),
        }
    else:
        with pytest.raises(ValueError, match="named outcomes"):
            verify_native_docker(tmp_path, **options)
