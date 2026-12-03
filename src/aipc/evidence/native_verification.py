"""Validate native Docker observations against independently pinned Git objects."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from pathlib import Path

from aipc.evidence.models import (
    ContainerSnapshotVerificationReceipt,
    DockerCriterion,
    NativeDockerEvidence,
    portable,
)

_DOCKER_NODE = re.compile(r"^(\S+::.+?)\s+(PASSED|FAILED|SKIPPED)(?:\s|\[|$)", re.M)
_SHA = re.compile(r"^[0-9a-f]{40}$")


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def git_read(root: Path, *args: str, data: bytes = b"") -> bytes:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_SYSTEM=os.devnull,
        GIT_OPTIONAL_LOCKS="0",
        GIT_NO_LAZY_FETCH="1",
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_TERMINAL_PROMPT="0",
    )
    try:
        return subprocess.run(
            ["git", "--no-pager", "-c", "core.fsmonitor=false", "-C", str(root), *args],
            input=data,
            capture_output=True,
            check=True,
            timeout=60,
            env=env,
        ).stdout
    except (OSError, subprocess.SubprocessError) as error:
        raise ValueError("could not read pinned Git objects") from error


def git_blob_inventory(root: Path, commit: str) -> dict[str, str]:
    if not _SHA.fullmatch(commit):
        raise ValueError("exact commit SHA required")
    records = git_read(root, "ls-tree", "-rz", "--full-tree", commit)
    tree = {}
    for raw in records.split(b"\0")[:-1]:
        header, name = raw.split(b"\t", 1)
        mode, kind, object_id = header.decode("ascii").split()
        path = portable(name.decode("utf-8"))
        if kind != "blob" or mode not in ("100644", "100755") or path in tree:
            raise ValueError("unsupported candidate tree entry")
        tree[path] = object_id
    if not tree:
        return {}
    blob_ids = tuple(dict.fromkeys(tree.values()))
    raw = git_read(root, "cat-file", "--batch", data=("\n".join(blob_ids) + "\n").encode())
    cursor = 0
    hashes = {}
    for object_id in blob_ids:
        end = raw.index(b"\n", cursor)
        observed_id, kind, size_text = raw[cursor:end].decode("ascii").split()
        size = int(size_text)
        start, cursor = end + 1, end + size + 2
        if observed_id != object_id or kind != "blob" or raw[cursor - 1 : cursor] != b"\n":
            raise ValueError("Git blob batch did not match the pinned tree")
        hashes[object_id] = sha256(raw[start : cursor - 1])
    if cursor != len(raw):
        raise ValueError("unexpected Git blob batch output")
    return {path: hashes[object_id] for path, object_id in tree.items()}


def _aggregate_passed_nodes(receipt: ContainerSnapshotVerificationReceipt) -> tuple[str, ...]:
    summary = receipt.tests_summary
    outcomes = _DOCKER_NODE.findall(receipt.log_text)
    nodes = tuple(node for node, _ in outcomes)
    if (
        not summary
        or summary.failed
        or summary.skipped
        or summary.passed != len(nodes)
        or summary.total != len(nodes)
        or len(set(nodes)) != len(nodes)
        or any(status != "PASSED" for _, status in outcomes)
    ):
        raise ValueError("required named outcomes do not match signed test scope and counts")
    return nodes


def _scoped_passed_nodes(nodes: tuple[str, ...], policy: DockerCriterion) -> tuple[str, ...]:
    expected = set(policy.expected_nodes)
    paths = set(policy.test_paths)
    scoped = tuple(
        node
        for node in nodes
        if node.split("::", 1)[0] in paths and (not expected or node in expected)
    )
    if (
        len(scoped) < policy.minimum_passed
        or {node.split("::", 1)[0] for node in scoped} != paths
        or (expected and set(scoped) != expected)
    ):
        raise ValueError("required named outcomes do not match signed test scope and counts")
    return scoped


def _verified_criterion_outcomes(
    receipt: ContainerSnapshotVerificationReceipt, requirements: tuple[DockerCriterion, ...]
) -> dict[str, tuple[str, ...]]:
    nodes = _aggregate_passed_nodes(receipt)
    outcomes = {policy.criterion_id: _scoped_passed_nodes(nodes, policy) for policy in requirements}
    # A shared test can support several criteria. Its execution counts only once.
    if len(outcomes) != len(requirements) or set(nodes) != {
        node for scoped in outcomes.values() for node in scoped
    }:
        raise ValueError("required named outcomes do not match signed test scope and counts")
    return outcomes


def verify_test_outcomes(
    receipt: ContainerSnapshotVerificationReceipt, policy: DockerCriterion
) -> tuple[str, ...]:
    return _verified_criterion_outcomes(receipt, (policy,))[policy.criterion_id]


def verify_native_docker(
    workspace: Path,
    *,
    baseline: str,
    candidate: str,
    worker_receipt_sha256: str | None,
    receipt: ContainerSnapshotVerificationReceipt,
    expected_commands: tuple[str, ...],
    requirements: tuple[DockerCriterion, ...],
    origin: str = "original_native",
) -> NativeDockerEvidence:
    if not requirements:
        raise ValueError("signed native verification requirements are absent")
    if (worker_receipt_sha256 is None) != (origin == "standalone_deterministic"):
        raise ValueError("native review proof requires original Worker receipt binding")
    if (
        not receipt.passed
        or not receipt.snapshot_immutable
        or not receipt.host_git_diff_check_passed
        or receipt.container_runtime != "docker"
        or receipt.git_mounted_in_container
        or {policy.image for policy in requirements} != {receipt.container_image}
        or receipt.commands_executed != expected_commands
        or receipt.exit_codes != (0,) * len(expected_commands)
    ):
        raise ValueError("native verification image, commands, integrity or status differ")
    worker_tree = git_blob_inventory(workspace, candidate)
    if receipt.pre_snapshot_hashes != worker_tree or receipt.post_snapshot_hashes != worker_tree:
        raise ValueError("native pre/post inventory differs from exact candidate Git bytes")
    inventory_digest = sha256(
        json.dumps(worker_tree, sort_keys=True, separators=(",", ":")).encode()
    )
    if (
        origin != "deterministic_reverification"
        and receipt.copy_inventory_digests != (inventory_digest,) * 2
    ):
        raise ValueError("in-container pre/post inventories differ from exact candidate Git bytes")
    base_tree = git_blob_inventory(workspace, baseline)
    tests = {path for policy in requirements for path in policy.test_paths}
    baseline_tests = {path: base_tree.get(path) for path in sorted(tests)}
    if any(
        expected_sha is None or worker_tree.get(path) != expected_sha
        for path, expected_sha in baseline_tests.items()
    ):
        raise ValueError("candidate tests differ from the exact baseline")
    outcomes = _verified_criterion_outcomes(receipt, requirements)
    native = receipt.model_dump(mode="json")
    return NativeDockerEvidence(
        baseline_sha=baseline,
        candidate_sha=candidate,
        original_worker_receipt_sha256=worker_receipt_sha256,
        verifier_receipt_sha256=sha256(
            json.dumps(native, sort_keys=True, separators=(",", ":")).encode()
        ),
        origin=origin,
        image=receipt.container_image,
        commands=receipt.commands_executed,
        exit_codes=receipt.exit_codes,
        snapshot_sha256=worker_tree,
        baseline_test_sha256=baseline_tests,
        passed_nodes=outcomes,
    )
