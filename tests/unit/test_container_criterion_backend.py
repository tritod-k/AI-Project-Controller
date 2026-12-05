"""Unit and security negative-control tests for container-isolated criterion execution."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from aipc.review.trusted_acceptance_harness import (
    CriterionExecutionReceipt,
    TrustedAcceptanceHarnessValidator,
    TrustedExecutionKeyring,
    _canonical_container_criterion_command,
    _default_keyring_path,
    build_trusted_harness_manifest,
    record_trusted_criterion_execution,
    verify_authenticated_criterion_execution,
)

IMG_A = "sha256:" + "a" * 64
IMG_B = "sha256:" + "b" * 64


def _init_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "tests" / "acceptance").mkdir(parents=True, exist_ok=True)
    (repo / "tests" / "acceptance" / "test_ok.py").write_bytes(
        b"def test_ok():\n    values = [2, 3]\n    assert sum(values) == 5\n"
    )
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "core.autocrlf", "false"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@e.invalid"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True)
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()


def test_container_manifest_and_receipt_validation_fail_closed(tmp_path):
    repo = tmp_path / "repo"
    sha = _init_repo(repo)
    priv = tmp_path / "priv"
    priv.mkdir()

    # 1. docker_container without approved_container_image is rejected
    with pytest.raises(ValueError, match="approved_container_image"):
        build_trusted_harness_manifest(
            project_id="p-cont",
            milestone_id="milestone-c",
            workspace=repo,
            protected_rel_paths=("tests/acceptance/test_ok.py",),
            required_criterion_ids=("AC-1",),
            criterion_test_nodes={"AC-1": ("tests/acceptance/test_ok.py::test_ok",)},
            trusted_manifest_file=priv / "m_bad1.json",
            execution_backend="docker_container",
            approved_container_image=None,
        )

    # 2. host_sandbox with approved_container_image is rejected
    with pytest.raises(ValueError, match="only valid for docker_container"):
        build_trusted_harness_manifest(
            project_id="p-cont",
            milestone_id="milestone-c",
            workspace=repo,
            protected_rel_paths=("tests/acceptance/test_ok.py",),
            required_criterion_ids=("AC-1",),
            criterion_test_nodes={"AC-1": ("tests/acceptance/test_ok.py::test_ok",)},
            trusted_manifest_file=priv / "m_bad2.json",
            execution_backend="host_sandbox",
            approved_container_image=IMG_A,
        )

    # 3. Receipt validation rejects incomplete docker_container or cross-wired host_sandbox
    with pytest.raises(ValueError, match="container_image_digest and command_executed"):
        CriterionExecutionReceipt(
            criterion_id="AC-1",
            candidate_sha=sha,
            manifest_digest="c" * 64,
            test_node_id="tests/acceptance/test_ok.py::test_ok",
            passed=True,
            exit_code=0,
            execution_backend="docker_container",
        )
    with pytest.raises(ValueError, match="only valid for docker_container"):
        CriterionExecutionReceipt(
            criterion_id="AC-1",
            candidate_sha=sha,
            manifest_digest="c" * 64,
            test_node_id="tests/acceptance/test_ok.py::test_ok",
            passed=True,
            exit_code=0,
            execution_backend="host_sandbox",
            container_image_digest=IMG_A,
        )


def test_container_execution_isolation_flags_and_fail_closed_docker_unavailable(tmp_path):
    repo = tmp_path / "repo"
    sha = _init_repo(repo)
    priv = tmp_path / "priv"
    priv.mkdir()
    node = "tests/acceptance/test_ok.py::test_ok"
    manifest = build_trusted_harness_manifest(
        project_id="p-cont",
        milestone_id="milestone-c",
        workspace=repo,
        protected_rel_paths=("tests/acceptance/test_ok.py",),
        required_criterion_ids=("AC-1",),
        criterion_test_nodes={"AC-1": (node,)},
        trusted_manifest_file=priv / "manifest.json",
        execution_backend="docker_container",
        approved_container_image=IMG_A,
    )

    # 1. Missing docker executable fails closed
    with patch("aipc.review.trusted_acceptance_harness.shutil.which", return_value=None):
        with pytest.raises(ValueError, match="CONTAINER_BACKEND_UNAVAILABLE"):
            TrustedAcceptanceHarnessValidator().execute_and_record_criteria(
                manifest=manifest,
                workspace=repo,
                candidate_sha=sha,
                phase_id="p1",
                task_id="t1",
                attempt=1,
            )

    # 2. Image digest mismatch fails closed
    real_run = subprocess.run

    def _run_wrong_img(argv, *args, **kwargs):
        if argv and str(argv[0]).endswith("docker") and argv[1:3] == ["image", "inspect"]:
            return subprocess.CompletedProcess(argv, 0, stdout=IMG_B + "\n", stderr="")
        return real_run(argv, *args, **kwargs)

    with (
        patch(
            "aipc.review.trusted_acceptance_harness.shutil.which", return_value="/usr/bin/docker"
        ),
        patch("aipc.review.trusted_acceptance_harness.subprocess.run", side_effect=_run_wrong_img),
    ):
        with pytest.raises(ValueError, match="digest mismatch"):
            TrustedAcceptanceHarnessValidator().execute_and_record_criteria(
                manifest=manifest,
                workspace=repo,
                candidate_sha=sha,
                phase_id="p1",
                task_id="t1",
                attempt=1,
            )

    # 3. Valid container execution enforces all hardened isolation flags and authenticates receipt
    captured_cmds: list[list[str]] = []

    def _run_ok(argv, *args, **kwargs):
        if argv and str(argv[0]).endswith("docker"):
            if argv[1:3] == ["image", "inspect"]:
                return subprocess.CompletedProcess(argv, 0, stdout=IMG_A + "\n", stderr="")
            if argv[1] == "run":
                captured_cmds.append(list(argv))
                return subprocess.CompletedProcess(
                    argv, 0, stdout=f"{node} PASSED [100%]\n1 passed in 0.02s\n", stderr=""
                )
        return real_run(argv, *args, **kwargs)

    with (
        patch(
            "aipc.review.trusted_acceptance_harness.shutil.which", return_value="/usr/bin/docker"
        ),
        patch("aipc.review.trusted_acceptance_harness.subprocess.run", side_effect=_run_ok),
    ):
        receipts = TrustedAcceptanceHarnessValidator().execute_and_record_criteria(
            manifest=manifest,
            workspace=repo,
            candidate_sha=sha,
            phase_id="p1",
            task_id="t1",
            attempt=1,
        )

    assert len(captured_cmds) == 1
    cmd = captured_cmds[0]
    for flag in (
        "--network",
        "none",
        "--pull",
        "never",
        "--read-only",
        "--user",
        "65534:65534",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--pids-limit",
        "64",
        "--memory",
        "512m",
    ):
        assert flag in cmd
    assert "--privileged" not in cmd
    mounts = [cmd[i + 1] for i, tok in enumerate(cmd) if tok == "-v"]
    assert len(mounts) == 1 and mounts[0].endswith(":/snapshot:ro")
    assert str(repo.resolve()) not in mounts[0]
    assert str(priv.resolve()) not in mounts[0]
    for env_pair in (
        "HOME=/tmp/scratch",
        "TMPDIR=/tmp/scratch",
        "TEMP=/tmp/scratch",
        "TMP=/tmp/scratch",
        "AIPC_SCRATCH_DIR=/tmp/scratch",
        "PYTHONPATH=/snapshot/src",
    ):
        assert env_pair in cmd
    assert cmd[cmd.index("-w") + 1] == "/snapshot"
    bootstrap_src = cmd[-1]
    assert "copytree" not in bootstrap_src
    assert "/tmp/work" not in bootstrap_src
    assert "pathlib.Path('/snapshot')" in bootstrap_src
    assert "cwd='/snapshot'" in bootstrap_src

    assert manifest.execution_assurance_class == "deterministic_isolated_execution_evidence"
    (rcpt,) = receipts
    assert rcpt.passed is True
    assert rcpt.execution_backend == "docker_container"
    assert rcpt.container_image_digest == IMG_A
    assert rcpt.execution_assurance_class == "deterministic_isolated_execution_evidence"
    assert rcpt.command_executed == _canonical_container_criterion_command(node)

    verified, _ = verify_authenticated_criterion_execution(
        manifest=manifest,
        workspace_root=repo,
        candidate_sha=sha,
        criterion_id="AC-1",
        task_id="t1",
        phase_id="p1",
        attempt=1,
        expected_node=node,
        expected_receipt=rcpt,
    )
    assert verified == rcpt


def test_container_receipt_tamper_and_backend_confusion_rejected(tmp_path):
    repo = tmp_path / "repo"
    sha = _init_repo(repo)
    priv = tmp_path / "priv"
    priv.mkdir()
    node = "tests/acceptance/test_ok.py::test_ok"
    m_docker = build_trusted_harness_manifest(
        project_id="p-cont",
        milestone_id="milestone-c",
        workspace=repo,
        protected_rel_paths=("tests/acceptance/test_ok.py",),
        required_criterion_ids=("AC-1",),
        criterion_test_nodes={"AC-1": (node,)},
        trusted_manifest_file=priv / "m_docker.json",
        execution_backend="docker_container",
        approved_container_image=IMG_A,
    )
    m_host = build_trusted_harness_manifest(
        project_id="p-cont",
        milestone_id="milestone-c",
        workspace=repo,
        protected_rel_paths=("tests/acceptance/test_ok.py",),
        required_criterion_ids=("AC-1",),
        criterion_test_nodes={"AC-1": (node,)},
        trusted_manifest_file=priv / "m_host.json",
        execution_backend="host_sandbox",
    )
    log = f"{node} PASSED [100%]\n1 passed in 0.01s\n"
    tree_sha = "d" * 64
    file_sha = m_docker.pinned_file_sha256["tests/acceptance/test_ok.py"]

    # 1. Host receipt signed against docker manifest is rejected by shared verifier
    record_trusted_criterion_execution(
        m_docker,
        criterion_id="AC-1",
        candidate_sha=sha,
        test_node_id=node,
        passed=True,
        exit_code=0,
        execution_log=log,
        phase_id="p1",
        task_id="t1",
        attempt=1,
        source_tree_sha256=tree_sha,
        test_file_sha256=file_sha,
        execution_backend="host_sandbox",
    )
    with pytest.raises(ValueError, match="backend, container image digest, or command mismatch"):
        verify_authenticated_criterion_execution(
            manifest=m_docker,
            workspace_root=repo,
            candidate_sha=sha,
            criterion_id="AC-1",
            task_id="t1",
            phase_id="p1",
            attempt=1,
            expected_node=node,
            observed_source_tree_sha256=tree_sha,
        )

    # 2. Docker receipt signed against host manifest is rejected (no mislabeling Docker as host)
    record_trusted_criterion_execution(
        m_host,
        criterion_id="AC-1",
        candidate_sha=sha,
        test_node_id=node,
        passed=True,
        exit_code=0,
        execution_log=log,
        phase_id="p1",
        task_id="t1",
        attempt=1,
        source_tree_sha256=tree_sha,
        test_file_sha256=file_sha,
        execution_backend="docker_container",
        container_image_digest=IMG_A,
        command_executed=_canonical_container_criterion_command(node),
    )
    with pytest.raises(ValueError, match="host_sandbox manifest rejected docker_container"):
        verify_authenticated_criterion_execution(
            manifest=m_host,
            workspace_root=repo,
            candidate_sha=sha,
            criterion_id="AC-1",
            task_id="t1",
            phase_id="p1",
            attempt=1,
            expected_node=node,
            observed_source_tree_sha256=tree_sha,
        )

    # 3. Altered command_executed or image digest breaks HMAC or verification
    rcpt_ok, rec_path = record_trusted_criterion_execution(
        m_docker,
        criterion_id="AC-1",
        candidate_sha=sha,
        test_node_id=node,
        passed=True,
        exit_code=0,
        execution_log=log,
        phase_id="p1",
        task_id="t1",
        attempt=1,
        source_tree_sha256=tree_sha,
        test_file_sha256=file_sha,
        execution_backend="docker_container",
        container_image_digest=IMG_A,
        command_executed=_canonical_container_criterion_command(node),
    )
    raw = json.loads(rec_path.read_text(encoding="utf-8"))
    raw["receipt"]["container_image_digest"] = IMG_B
    rec_path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(ValueError, match="HMAC authentication failed"):
        verify_authenticated_criterion_execution(
            manifest=m_docker,
            workspace_root=repo,
            candidate_sha=sha,
            criterion_id="AC-1",
            task_id="t1",
            phase_id="p1",
            attempt=1,
            expected_node=node,
            observed_source_tree_sha256=tree_sha,
        )
    # Re-signing with wrong image digest still fails manifest pin check
    keyring = TrustedExecutionKeyring.load_existing(_default_keyring_path(m_docker))
    assert keyring is not None
    bad_rcpt = rcpt_ok.model_copy(update={"container_image_digest": IMG_B})
    kid, mac = keyring.sign(m_docker, bad_rcpt)
    raw["receipt"] = bad_rcpt.model_dump(mode="json")
    raw["key_id"] = kid
    raw["controller_mac"] = mac
    rec_path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(ValueError, match="backend, container image digest, or command mismatch"):
        verify_authenticated_criterion_execution(
            manifest=m_docker,
            workspace_root=repo,
            candidate_sha=sha,
            criterion_id="AC-1",
            task_id="t1",
            phase_id="p1",
            attempt=1,
            expected_node=node,
            observed_source_tree_sha256=tree_sha,
        )


def test_ptm1_assurance_class_tamper_and_host_compat(tmp_path):
    repo = tmp_path / "repo"
    sha = _init_repo(repo)
    priv = tmp_path / "priv"
    priv.mkdir()
    node = "tests/acceptance/test_ok.py::test_ok"
    m_host = build_trusted_harness_manifest(
        project_id="p-cont",
        milestone_id="milestone-c",
        workspace=repo,
        protected_rel_paths=("tests/acceptance/test_ok.py",),
        required_criterion_ids=("AC-1",),
        criterion_test_nodes={"AC-1": (node,)},
        trusted_manifest_file=priv / "m_host.json",
    )
    assert m_host.execution_assurance_class is None
    assert "execution_assurance_class" not in m_host.model_dump(mode="json")
    with pytest.raises(ValueError, match="docker assurance class is only valid"):
        build_trusted_harness_manifest(
            project_id="p-cont",
            milestone_id="milestone-c",
            workspace=repo,
            protected_rel_paths=("tests/acceptance/test_ok.py",),
            required_criterion_ids=("AC-1",),
            criterion_test_nodes={"AC-1": (node,)},
            trusted_manifest_file=priv / "m_bad_host.json",
            execution_assurance_class="deterministic_isolated_execution_evidence",
        )
    m_docker = build_trusted_harness_manifest(
        project_id="p-cont",
        milestone_id="milestone-c",
        workspace=repo,
        protected_rel_paths=("tests/acceptance/test_ok.py",),
        required_criterion_ids=("AC-1",),
        criterion_test_nodes={"AC-1": (node,)},
        trusted_manifest_file=priv / "m_docker.json",
        execution_backend="docker_container",
        approved_container_image=IMG_A,
    )
    log = f"{node} PASSED [100%]\n1 passed in 0.01s\n"
    tree_sha = "d" * 64
    rcpt_ok, rec_path = record_trusted_criterion_execution(
        m_docker,
        criterion_id="AC-1",
        candidate_sha=sha,
        test_node_id=node,
        passed=True,
        exit_code=0,
        execution_log=log,
        phase_id="p1",
        task_id="t1",
        attempt=1,
        source_tree_sha256=tree_sha,
        test_file_sha256=m_docker.pinned_file_sha256["tests/acceptance/test_ok.py"],
        execution_backend="docker_container",
        container_image_digest=IMG_A,
        command_executed=_canonical_container_criterion_command(node),
    )
    assert rcpt_ok.execution_assurance_class == "deterministic_isolated_execution_evidence"
    for artifact in (m_docker, rcpt_ok):
        unclassified = artifact.model_dump(mode="json")
        del unclassified["execution_assurance_class"]
        if artifact is m_docker:
            unclassified["manifest_digest"] = None
        with pytest.raises(ValueError, match="execution_assurance_class"):
            type(artifact).model_validate(unclassified)
    keyring = TrustedExecutionKeyring.load_existing(_default_keyring_path(m_docker))
    assert keyring is not None
    raw = json.loads(rec_path.read_text(encoding="utf-8"))
    stripped = rcpt_ok.model_copy(update={"execution_assurance_class": None})
    kid, mac = keyring.sign(m_docker, stripped)
    raw["receipt"] = stripped.model_dump(mode="json")
    raw["key_id"] = kid
    raw["controller_mac"] = mac
    rec_path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(ValueError, match="execution_assurance_class"):
        verify_authenticated_criterion_execution(
            manifest=m_docker,
            workspace_root=repo,
            candidate_sha=sha,
            criterion_id="AC-1",
            task_id="t1",
            phase_id="p1",
            attempt=1,
            expected_node=node,
            observed_source_tree_sha256=tree_sha,
        )
