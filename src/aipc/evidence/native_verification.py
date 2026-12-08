"""Validate native Docker observations against independently pinned Git objects."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from pathlib import Path

from aipc.acceptance_checks import scoped_docker_outcomes
from aipc.evidence.models import (
    ContainerSnapshotVerificationReceipt,
    DockerCriterion,
    NativeDockerEvidence,
    portable,
)

_SHA = re.compile(r"^[0-9a-f]{40}$")


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


_ALLOWED_GIT_ENV_KEYS: frozenset[str] = frozenset(
    {
        "COMSPEC",
        "HOME",
        "HOMEDRIVE",
        "HOMEPATH",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "PATH",
        "PATHEXT",
        "SYSTEMDRIVE",
        "SYSTEMROOT",
        "TEMP",
        "TERM",
        "TMP",
        "TMPDIR",
        "USERPROFILE",
        "WINDIR",
    }
)


def build_git_child_env(*, read_standard_config: bool = False) -> dict[str, str]:
    """Allowlist the child environment and optionally keep ordinary Git config files."""
    from aipc.hardening.env_isolation import assert_child_env_isolated, build_sanitized_child_env

    sanitized = build_sanitized_child_env(os.environ)
    env = {key: value for key, value in sanitized.items() if key.upper() in _ALLOWED_GIT_ENV_KEYS}
    env.update(
        GIT_OPTIONAL_LOCKS="0",
        GIT_NO_LAZY_FETCH="1",
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_TERMINAL_PROMPT="0",
    )
    if not read_standard_config:
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)
    elif "XDG_CONFIG_HOME" in sanitized:
        env["XDG_CONFIG_HOME"] = sanitized["XDG_CONFIG_HOME"]
    assert_child_env_isolated(env)
    return env


def git_read(root: Path, *args: str, data: bytes = b"") -> bytes:
    env = build_git_child_env()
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


def verify_clean_git_checkout(
    root: Path,
    *,
    expected_sha: str | None = None,
    expected_branch: str | None = None,
) -> str:
    """Verify exact clean Git checkout including masked index entries without mutating it."""
    resolved_root = Path(root).resolve()
    toplevel = git_read(resolved_root, "rev-parse", "--show-toplevel").decode().rstrip("\r\n")
    if Path(toplevel).resolve() != resolved_root:
        raise ValueError("checkout root does not match Git toplevel")
    if expected_branch is not None:
        branch = git_read(resolved_root, "symbolic-ref", "--short", "HEAD").decode().strip()
        if branch != expected_branch:
            raise ValueError("checkout branch differs from authorized branch")
    head = git_read(resolved_root, "rev-parse", "--verify", "HEAD").decode().strip()
    if expected_sha is not None and head != expected_sha:
        raise ValueError("checkout HEAD differs from expected SHA")
    status = git_read(
        resolved_root,
        "status",
        "--porcelain=v1",
        "-z",
        "-uall",
        "--ignore-submodules=none",
    )
    index_files = git_read(resolved_root, "ls-files", "-v", "-z")
    if status or any(
        entry[:1] == b"S" or entry[:1].islower() for entry in index_files.split(b"\0") if entry
    ):
        raise ValueError("checkout is dirty or contains masked index entries")
    return head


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


def _verified_criterion_outcomes(
    receipt: ContainerSnapshotVerificationReceipt, requirements: tuple[DockerCriterion, ...]
) -> dict[str, tuple[str, ...]]:
    return scoped_docker_outcomes(receipt.tests_summary, receipt.log_text, requirements)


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


def canonical_cleanup_state_dirs(*candidate_dirs: Path) -> tuple[Path, ...]:
    """Order authoritative runtime/state roots before approvals/other dirs and include phases."""
    primary: list[Path] = []
    other: list[Path] = []
    phase_subdirs: list[Path] = []
    for raw_dir in candidate_dirs:
        d = Path(raw_dir).resolve()
        if d.parent.name == "phases" and d.parent.parent.name == "state":
            state_dir = d.parent.parent
            primary.append(state_dir)
            phase_subdirs.append(d)
        elif d.name == "approvals" and d.parent.name == "audit":
            primary.append((d.parent.parent / "state").resolve())
            other.append(d)
        elif d.name == "state":
            primary.append(d)
        else:
            other.append(d)
    for state_dir in tuple(dict.fromkeys(primary)):
        phases_root = state_dir / "phases"
        if phases_root.is_dir():
            phase_subdirs.extend(sorted(p.resolve() for p in phases_root.iterdir() if p.is_dir()))
    return tuple(dict.fromkeys([*primary, *other, *phase_subdirs]))
