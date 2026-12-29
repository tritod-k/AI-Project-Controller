"""Deterministic integration tests for native `aipc --run-approved-plan` lifecycle."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import subprocess
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path

import pytest
import yaml

from aipc.adapters.gemini import antigravity_transport as cisl_transport
from aipc.adapters.gemini.antigravity_transport import VERIFIED_ENV_TEMPLATE_SHA256
from aipc.adapters.gemini.doctor import DEFAULT_CISL_VERIFIER_IMAGE, check_docker
from aipc.adapters.subscription_qualification import (
    ProviderRuntimeQualificationReport,
    SandboxConstraintSummary,
    SurfaceCapabilitySummary,
)
from aipc.adapters.subscription_worker import (
    ContainerSnapshotVerificationReceipt,
    WorkerInvocationResponse,
)
from aipc.cli import main as cli_main
from aipc.controller.errors import ControllerError
from aipc.controller.milestone_authorization import (
    ApprovedMilestoneScope,
    ControllerMilestoneAuthorizationRecord,
    MilestoneAuthorizationError,
    MilestoneAuthorizationTrustContext,
    sign_approval_record_hmac,
)
from aipc.controller.plan_runner import run_approved_plan_lifecycle
from aipc.controller.repair_budget import DurableRepairBudgetLedger, RepairBudgetError
from aipc.controller.task_queue import ApprovedTaskContract, PersistentTaskQueue
from aipc.domain.models import TestSummary as DomainTestSummary
from aipc.project.scaffolding import (
    build_project_runtime_layout,
    initialize_project_runtime,
    snapshot_approved_plan,
)
from aipc.project.workspace_git_checkpoint import verify_workspace_git_quiescence
from aipc.review.governance_policy import (
    PolicyTrustContext,
    default_review_governance_policy,
    load_review_governance_policy,
)
from aipc.review.llm.models import LLMReviewRawResult


def _git(repo: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_SYSTEM=os.devnull,
        GIT_TERMINAL_PROMPT="0",
    )
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True, env=env).strip()


def _write_lf(path: Path, text: str) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = text.replace("\r\n", "\n").encode("utf-8")
    path.write_bytes(raw)
    return raw


def _make_fake_qual_report() -> ProviderRuntimeQualificationReport:
    return ProviderRuntimeQualificationReport(
        provider_id="gemini-antigravity",
        provider_family="google_antigravity",
        operating_profile="subscription_only",
        auth_mode="antigravity_subscription",
        eligibility_state="QUALIFIED",
        available=True,
        cli_executable="agy",
        runtime_version="1.5.20",
        sdk_version=None,
        subscription_auth_present=True,
        supported_model_ids=("gemini-4-hydrogen-medium",),
        unverified_or_unavailable_model_ids=(),
        account_independent_metadata={"secret_read_performed": False, "sanitized_child_env": True},
        surfaces=SurfaceCapabilitySummary(
            desktop_ui_present=False,
            desktop_ui_callable_headlessly=False,
            cli_headless_present=True,
            sdk_present=False,
            headless_worker_supported=True,
            headless_reviewer_supported=True,
            headless_planner_supported=True,
        ),
        sandbox_constraints=SandboxConstraintSummary(
            os_kernel_sandbox_verified=False,
            workspace_isolation_mode="filesystem_only_deny_rules",
            allowed_modes=("plan", "accept-edits"),
            shell_execution="BLOCKED",
            git_execution="BLOCKED",
            network_access="BLOCKED",
            verification_isolation_default="blocked",
        ),
        capability_evidence={
            "filesystem_read": "AVAILABLE",
            "filesystem_write": "AVAILABLE",
            "streaming_json": "AVAILABLE",
            "readonly_plan_mode": "AVAILABLE",
            "shell": "BLOCKED",
            "git": "BLOCKED",
            "network": "BLOCKED",
        },
        role_eligibility={
            "planner": "QUALIFIED",
            "worker": "QUALIFIED",
            "reviewer": "QUALIFIED",
        },
        model_eligibility={"gemini-4-hydrogen-medium": "QUALIFIED"},
        reasons=("Deterministic offline test qualification",),
    )


def test_external_reviewer_registry_rejects_unobserved_model():
    from aipc.controller.errors import ControllerError
    from aipc.controller.plan_runner import _build_role_registry

    report = _make_fake_qual_report()
    compatibility = report.model_copy(update={"model_eligibility": {}})
    assert _build_role_registry(
        reviewer_provider=report.provider_id,
        reviewer_family=report.provider_family,
        reviewer_auth_mode=report.auth_mode,
        reviewer_model=report.supported_model_ids[0],
        binding_id="reviewer-native-strict",
        qualification=compatibility,
    )
    with pytest.raises(ControllerError, match="qualified Reviewer"):
        _build_role_registry(
            reviewer_provider=report.provider_id,
            reviewer_family=report.provider_family,
            reviewer_auth_mode=report.auth_mode,
            reviewer_model="unobserved-model",
            binding_id="reviewer-native-strict",
            qualification=report,
        )


def _setup_fixture(
    tmp_path: Path,
    *,
    max_attempts: int = 1,
    external_aggregate_limit: int | None = None,
    external_identity: tuple[str, str, str, str] | None = None,
    monkeypatch: pytest.MonkeyPatch | None = None,
    strict_docker_image: str | None = None,
    multi_phase: bool = False,
    continuation: bool = False,
    test_limits: dict[str, int] | None = None,
    commander_digest: str | None = None,
    attempt_cap: int | None = None,
    identity_policy=None,
) -> tuple[Path, Path, Path]:
    repo = tmp_path / "repo"
    if not continuation:
        repo.mkdir()
        _git(repo, "init", "-b", "main")
        _git(repo, "config", "user.name", "Test")
        _git(repo, "config", "user.email", "test@local")
        _write_lf(repo / "src" / "app.py", "def add(a: int, b: int) -> int:\n    return a + b\n")
        _write_lf(
            repo / "tests" / "test_app.py",
            "from src.app import add\n\ndef test_add() -> None:\n    assert add(1, 2) == 3\n",
        )
        if strict_docker_image:
            (repo / ".env.example").write_bytes(
                (Path(__file__).resolve().parents[2] / ".env.example").read_bytes()
            )
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "initial")
    base_sha = _git(repo, "rev-parse", "HEAD")

    stable_root = tmp_path / "stable_engine"
    stable_root.mkdir(exist_ok=continuation)
    projects_root = tmp_path / "workspace" / "projects"
    projects_root.mkdir(parents=True, exist_ok=continuation)
    hmac_key_path = tmp_path / "operator" / "hmac.key"
    if not continuation:
        hmac_key_path.parent.mkdir(parents=True)
        hmac_key_path.write_bytes(secrets.token_bytes(32))

    project_id, milestone_id, phase_id, task_id = external_identity or (
        "demo-native",
        "milestone-d",
        "d03",
        "task-native-01",
    )
    approval_id = "grant-native-02" if continuation else "grant-native-01"
    in_scope = ("src/app.py", "tests/test_app.py")

    layout_factory = build_project_runtime_layout if continuation else initialize_project_runtime
    layout = layout_factory(
        projects_root=projects_root,
        project_id=project_id,
        candidate_root=repo,
        stable_root=stable_root,
    )
    proj_dir = layout.project_root
    proj_yaml = {
        "schema_version": "1.0",
        "project": {"id": project_id, "name": "Demo Native", "workspace": str(repo)},
        "controller": {"max_phase_retries": 2, "stop_on_blocked": True},
        "agents": {"planner": "p", "worker": "aipc-implementation-worker", "reviewer": "r"},
        "phases": [
            {
                "id": phase_id if external_identity else "phase-01",
                "name": "Add multiply",
                "objective": "Add multiply(a, b) to src/app.py and test it.",
                "depends_on": [],
                "acceptance_criteria": [
                    {"id": "ac-01", "statement": "Tests pass", "required": True}
                ],
            }
        ],
    }
    if multi_phase and not continuation:
        proj_yaml["phases"].append(
            {
                **proj_yaml["phases"][0],
                "id": "phase-next",
                "depends_on": [phase_id],
            }
        )
    if not continuation:
        _write_lf(proj_dir / "PROJECT.yaml", yaml.safe_dump(proj_yaml, sort_keys=False))

    gov = default_review_governance_policy(owner="K.TRITOD").model_dump(mode="json")
    policy_path = proj_dir / "review_governance.yaml"
    gov_bytes = (
        policy_path.read_bytes()
        if continuation
        else _write_lf(policy_path, yaml.safe_dump(gov, sort_keys=False))
    )
    gov_sha = hashlib.sha256(gov_bytes).hexdigest()

    validation_commands = (
        ("python3 -m pytest -vv tests/test_app.py",)
        if strict_docker_image
        else ("python3 -m pytest -q",)
    )
    plan_payload = {
        "governance_version": "1.4",
        "project_id": project_id,
        "milestone_id": milestone_id,
        "phase_id": phase_id,
        "task_id": task_id,
        "title": "Add multiply helper",
        "objective": "Add multiply(a, b) to src/app.py and test it.",
        "base_commit_sha": base_sha,
        "in_scope": list(in_scope),
        "validation_commands": validation_commands,
    }
    if identity_policy is not None:
        plan_payload["identity_policy"] = identity_policy
    if external_identity:
        plan_payload["external_project"] = {
            "projects_root": str(projects_root.resolve()),
            "candidate_root": str(repo.resolve()),
            "stable_root": str(stable_root.resolve()),
            "project_sha256": hashlib.sha256((proj_dir / "PROJECT.yaml").read_bytes()).hexdigest(),
            "policy_sha256": gov_sha,
            "source_branch": "main",
        }
        if strict_docker_image:
            plan_payload.update(
                environment_template_sha256=VERIFIED_ENV_TEMPLATE_SHA256,
                docker_criteria=[
                    {
                        "criterion_id": "ac-01",
                        "image": strict_docker_image,
                        "test_paths": ["tests/test_app.py"],
                        "minimum_passed": 1,
                        "expected_nodes": ["tests/test_app.py::test_add"],
                    }
                ],
            )
    if continuation:
        plan_payload["prior_project_state_sha256"] = hashlib.sha256(
            layout.project_state_path.read_bytes()
        ).hexdigest()
    proposal = (
        layout.runtime_root
        / "plans"
        / "proposals"
        / ("plan-next.json" if continuation else "plan.json")
    )
    _write_lf(proposal, json.dumps(plan_payload, indent=2) + "\n")
    snap = snapshot_approved_plan(
        layout.runtime_root,
        plan_version="plan-v0002" if continuation else "plan-v0001",
        source_plan_path=proposal,
        approved_by="K.TRITOD",
        project_id=project_id,
        milestone_id=milestone_id,
    )
    approved_plan = Path(snap.master_plan_path)
    plan_sha = hashlib.sha256(approved_plan.read_bytes()).hexdigest()

    now = datetime.now(UTC)
    approvals_dir = layout.audit_dir / "approvals"
    approvals_dir.mkdir(parents=True, exist_ok=True)
    record_path = approvals_dir / f"{approval_id}.signed.json"
    raw_rec = ControllerMilestoneAuthorizationRecord(
        record_id="auth-native-01",
        approval_id=approval_id,
        project_id=project_id,
        milestone_id=milestone_id,
        commander_id="K.TRITOD",
        decision="APPROVED",
        approved_scope=ApprovedMilestoneScope(
            workstreams=(phase_id,) if external_identity else ("d01", "d02", "d03"),
            allowed_path_prefixes=in_scope,
            baseline_commit_sha=base_sha,
            task_ids=(task_id,),
            plan_sha256=plan_sha,
        ),
        approval_digest=commander_digest or plan_sha,
        issued_at=now,
        expires_at=now + timedelta(days=7),
    ).model_dump(mode="json")
    raw_rec["revision"] = 1
    raw_rec["budget_limits"] = {
        "initial_worker_invocations": 1,
        "cisl_corrections": 1,
        "independent_task_reviews": 3,
        "automatic_outer_repairs": 1,
        "aggregate_worker_invocations": 2,
    }
    if external_identity:
        raw_rec["budget_limits"].update(
            outer_recovery_worker_invocations=0,
            independent_task_reviews=max_attempts,
            automatic_outer_repairs=max_attempts - 1,
            aggregate_worker_invocations=(
                max_attempts * 2 if external_aggregate_limit is None else external_aggregate_limit
            ),
        )
        raw_rec["budget_limits"].update(test_limits or {})
    signed = sign_approval_record_hmac(
        raw_rec, hmac_key_path, forbidden_roots=(repo.resolve(), stable_root.resolve())
    )
    rec_bytes = _write_lf(record_path, json.dumps(signed, indent=2, sort_keys=True) + "\n")
    rec_sha = hashlib.sha256(rec_bytes).hexdigest()
    _write_lf(Path(f"{record_path}.sha256"), f"{rec_sha}  {record_path.name}\n")

    auth_ctx = MilestoneAuthorizationTrustContext(
        record_path=record_path.resolve(),
        expected_record_sha256=rec_sha,
        expected_approval_digest=commander_digest or plan_sha,
        expected_project_id=project_id,
        expected_milestone_id=milestone_id,
        expected_commander_id="K.TRITOD",
        expected_approval_id=approval_id,
        expected_revision=1,
        trusted_external_root=proj_dir.resolve(),
        excluded_roots=(repo.resolve(), stable_root.resolve()),
        hmac_key_path=hmac_key_path.resolve(),
        approved_plan_path=approved_plan.resolve(),
        required_phase_id=phase_id,
        required_in_scope_paths=in_scope,
    )
    policy_ctx = PolicyTrustContext(
        policy_path=(proj_dir / "review_governance.yaml").resolve(),
        expected_sha256=gov_sha,
        trusted_external_root=proj_dir.resolve(),
        excluded_roots=(repo.resolve(), stable_root.resolve()),
        approval_path=record_path.resolve(),
        expected_approval_id=approval_id,
        expected_owner="K.TRITOD",
        expected_project_id=project_id,
        expected_milestone_id=milestone_id,
        milestone_trust_context=auth_ctx,
    )
    loaded_policy = load_review_governance_policy(policy_ctx)
    slot = layout.state_dir / "phases" / phase_id if multi_phase else layout.state_dir
    ledger = DurableRepairBudgetLedger(slot / "repair_budget_ledger.json")
    ledger.initialize(
        loaded_policy=loaded_policy,
        registered_roots=[task_id],
        trust_context=policy_ctx if external_identity else None,
        trusted_external_root=proj_dir.resolve(),
        excluded_roots=(repo.resolve(), stable_root.resolve()),
    )
    queue = PersistentTaskQueue(
        slot / "canonical_queue.json",
        repair_budget_path=ledger.path,
        policy_trust_context=policy_ctx,
        milestone_trust_context=auth_ctx,
    )
    queue.initialize(
        project_id=project_id,
        milestone_id=milestone_id,
        contracts=(
            ApprovedTaskContract(
                task_id=task_id,
                phase_id=phase_id,
                milestone_id=milestone_id,
                title="Add multiply helper",
                objective="Add multiply(a, b) to src/app.py and test it.",
                in_scope=in_scope,
                validation_commands=validation_commands,
                max_attempts=max_attempts if attempt_cap is None else attempt_cap,
                approval_id=approval_id,
                approval_evidence_path=str(record_path.resolve()),
            ),
        ),
        approval_id=approval_id,
        approval_evidence_path=str(record_path.resolve()),
    )

    spec_path = tmp_path / ("phase_next_spec.json" if continuation else "execution_spec.json")
    spec_payload = {
        "projects_root": str(projects_root),
        "project_id": project_id,
        "candidate_repo": str(repo),
        "stable_root": str(stable_root),
        "task_id": task_id,
        "milestone_trust_context": auth_ctx.model_dump(mode="json"),
        "policy_trust_context": policy_ctx.model_dump(mode="json"),
    }
    _write_lf(spec_path, json.dumps(spec_payload, indent=2) + "\n")
    if external_identity and monkeypatch is not None:
        monkeypatch.setenv(
            "AIPC_APPROVED_PLAN_TRUST_SHA256", hashlib.sha256(spec_path.read_bytes()).hexdigest()
        )
    return spec_path, repo, approved_plan


_EXTERNAL_IDENTITIES = (
    ("gas-okx", "storage-recovery-s0", "phase-s0", "gas-aipc-001"),
    ("sample-catalog", "catalog-validation", "phase-sample", "catalog-aipc-001"),
)


@pytest.mark.parametrize(
    (
        "external_identity",
        "real_docker",
        "stale_review",
        "strict_docker",
        "interrupt_completion",
        "multi_phase",
        "callback_mode",
    ),
    [
        (None, False, False, False, False, False, "custom"),
        *(
            (identity, False, False, False, False, False, "custom")
            for identity in _EXTERNAL_IDENTITIES
        ),
        (_EXTERNAL_IDENTITIES[0], True, False, False, False, False, "custom"),
        (_EXTERNAL_IDENTITIES[0], False, True, False, False, False, "custom"),
        (_EXTERNAL_IDENTITIES[1], True, False, True, False, False, "custom"),
        (_EXTERNAL_IDENTITIES[0], False, False, False, True, False, "custom"),
        (_EXTERNAL_IDENTITIES[0], False, False, False, True, True, "custom"),
        (_EXTERNAL_IDENTITIES[0], False, False, False, False, True, "custom"),
        (_EXTERNAL_IDENTITIES[0], False, False, False, False, False, "native-partial"),
        (_EXTERNAL_IDENTITIES[1], False, False, False, False, True, "native-direct"),
        (_EXTERNAL_IDENTITIES[1], False, False, False, False, True, "v142-recovery"),
        (_EXTERNAL_IDENTITIES[1], True, False, False, False, True, "v142-docker"),
        (_EXTERNAL_IDENTITIES[1], False, False, False, True, True, "v142-completion"),
        (_EXTERNAL_IDENTITIES[1], False, False, False, True, True, "ordinary-completion"),
    ],
)
def test_run_approved_plan_end_to_end_and_replay_rejection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    external_identity: tuple[str, str, str, str] | None,
    real_docker: bool,
    stale_review: bool,
    strict_docker: bool,
    interrupt_completion: bool,
    multi_phase: bool,
    callback_mode: str,
) -> None:
    """Native approved-plan lifecycle with simulated provider transports."""
    if real_docker:
        docker = check_docker(image=DEFAULT_CISL_VERIFIER_IMAGE)
        assert docker["qualified"], "The mandatory lifecycle case requires the CISL Docker image"
        image_id = docker["image_id"]
        assert isinstance(image_id, str) and image_id.startswith("sha256:")
        assert image_id == os.environ.get("AIPC_TEST_CISL_IMAGE_ID", image_id)
    spec_path, repo, _ = _setup_fixture(
        tmp_path,
        external_identity=external_identity,
        monkeypatch=monkeypatch,
        strict_docker_image=image_id if strict_docker else None,
        max_attempts=2 if callback_mode.startswith("v142") else 1,
        multi_phase=multi_phase,
    )
    if real_docker:
        spec = json.loads(spec_path.read_bytes())
        spec["cisl_container_image"] = image_id
        spec_bytes = _write_lf(spec_path, json.dumps(spec) + "\n")
        monkeypatch.setenv(
            "AIPC_APPROVED_PLAN_TRUST_SHA256", hashlib.sha256(spec_bytes).hexdigest()
        )

    async def _fake_worker(task, config, env, resolved_model):
        if recovered and task.phase_id != "phase-next":
            assert config.provider_id == "codex" and task.timeout_seconds == 1800
            assert (repo / "src/app.py").read_bytes() == b"# pending\n"
        _write_lf(
            repo / "src" / "app.py",
            "def add(a: int, b: int) -> int:\n    return a + b\n\n"
            "def multiply(a: int, b: int) -> int:\n    return a * b\n"
            + (
                "\ndef square(a: int) -> int:\n    return a * a\n"
                if task.phase_id == "phase-next"
                else ""
            ),
        )
        if not strict_docker:
            _write_lf(
                repo / "tests" / "test_app.py",
                "from src.app import add, multiply\n\n"
                "def test_add() -> None:\n    assert add(1, 2) == 3\n\n"
                "def test_multiply() -> None:\n    assert multiply(3, 4) == 12\n",
            )
        return WorkerInvocationResponse(
            session_id="sess-worker-01",
            model_used=resolved_model,
            summary="Added multiply helper and unit test.",
        )

    def _fake_cisl(*_args, **kwargs):
        assert "cleanup_lease" not in kwargs
        return ContainerSnapshotVerificationReceipt(
            container_image=kwargs.get("container_image", "aipc-cisl-verify:py313-v1"),
            container_runtime=kwargs.get("container_runtime", "docker"),
            commands_executed=tuple(kwargs.get("commands", ("python3 -m pytest -q",))),
            exit_codes=(0,),
            passed=True,
            log_text="2 passed in 0.05s\n",
            tests_summary=DomainTestSummary(total=2, passed=2, failed=0, skipped=0),
            host_git_diff_check_passed=True,
            host_git_diff_output="",
            pre_snapshot_hashes={},
            post_snapshot_hashes={},
            snapshot_immutable=True,
        )

    class _FakeReviewerTransport:
        async def review(self, request):
            if stale_review:
                _git(repo, "commit", "--allow-empty", "-m", "Synthetic stale review")
            if strict_docker:
                request_data = json.loads(request.input_json)
                items = {row["evidence_id"]: row for row in request_data["evidence_selection"]}
                content = {
                    row["evidence_id"]: row["content"]
                    for row in request_data["bounded_evidence_content"]
                }
                for name in ("git_diff", "test_log", "native_docker"):
                    assert items[name]["status"] == "included" and not items[name]["redacted"]
                    assert (
                        items[name]["original_digest"]
                        == hashlib.sha256(content[name].encode()).hexdigest()
                    )
                assert "def multiply" in content["git_diff"]
                assert "tests/test_app.py::test_add PASSED" in content["test_log"]
                proof = json.loads(content["native_docker"])
                assert proof["passed_nodes"]["ac-01"] == ["tests/test_app.py::test_add"]
                assert proof["candidate_sha"] == request_data["git_commit"]
                assert proof["origin"] == "original_native"
                assert request.config.schema_retries == 0
            payload = {
                "request_id": request.request_id,
                "verdict": "PASS",
                "criteria": [
                    {
                        "criterion_id": "ac-01",
                        "status": "PASS",
                        "reason": "Verified the supplied named Docker outcomes.",
                        "evidence_ids": ["native_docker", "test_log"]
                        if strict_docker
                        else ["test_log"],
                        "required_fix": None,
                    }
                ],
                "risks": [],
                "blocker": None,
            }
            return LLMReviewRawResult(
                request_id=request.request_id,
                provider="gemini",
                response_id="resp-native-01",
                model="gemini-4-hydrogen-medium",
                status="completed",
                payload=json.dumps(payload),
                usage={},
            )

    def _fake_transport_factory(*args, **kwargs):
        if recovered and not outcomes:
            assert args[1].llm_config.timeout_seconds == 1800
        return _FakeReviewerTransport()

    # Patch run_approved_plan_lifecycle defaults inside cli dispatch to use offline fakes
    import aipc.controller.plan_runner as pr_mod

    orig_run = pr_mod.run_approved_plan_lifecycle
    native_calls, outcomes = [], []
    callback = None if real_docker else _fake_cisl
    if callback_mode.startswith("native-"):
        native = cisl_transport.run_cisl_container_snapshot_verifier
        real_run = subprocess.run
        fake_docker = "package-e-fake-docker"

        def _native_docker_check(**_kwargs):
            return {"qualified": True, "executable": fake_docker}

        def _native_runner(argv, *args, **kwargs):
            if argv and argv[0] == fake_docker:
                assert argv[1] == "run"
                native_calls.append(kwargs["timeout"])
                return subprocess.CompletedProcess(
                    argv, 0, "2 passed in 0.05s\n__AIPC_EXIT_CODES__=[0]\n", ""
                )
            return real_run(argv, *args, **kwargs)

        if callback_mode == "native-partial":
            original = json.loads(spec_path.read_bytes())["milestone_trust_context"]
            state_root = Path(original["trusted_external_root"]) / "runtime" / "state"
            callback = partial(
                native,
                state_root=state_root,
                timeout_seconds=43,
                docker_checker=_native_docker_check,
                subprocess_runner=_native_runner,
            )
        else:
            monkeypatch.setattr(cisl_transport, "check_docker", _native_docker_check)
            monkeypatch.setattr(cisl_transport.subprocess, "run", _native_runner)
            callback = native

    recovered = callback_mode.startswith("v142")
    if recovered:
        spec_path, original_slot = _interrupt_owned(spec_path, monkeypatch)
        workspace = tmp_path / "workspace"
        _git(workspace, "init", "-b", "main")
        _git(workspace, "config", "user.name", "Offline")
        _git(workspace, "config", "user.email", "offline@local")
        _write_lf(workspace / ".gitattributes", "* text=auto eol=lf\n")
        _write_lf(workspace / ".gitignore", "stable_c/\nworktrees/\nlogs/\n*.lock\n*.key\n.env*\n")
        before = verify_workspace_git_quiescence(workspace)
        assert not before.passed and not before.checks["queue_quiescence"]
        if real_docker:
            spec_path = _recovery_revision(spec_path, original_slot, monkeypatch, action="settle")
            settled = orig_run(spec_path)
            assert settled["settlement"] == "SETTLED"
            intent = original_slot / "timeout-recovery/operations/settle-01.json"
            extra = {"previous_settlement_sha256": hashlib.sha256(intent.read_bytes()).hexdigest()}
        else:
            extra = {}
        spec_path = _recovery_revision(spec_path, original_slot, monkeypatch, changes=extra)
        _synthetic_providers(monkeypatch)

    def _bound_run(path):
        report = orig_run(
            path,
            qualification_report=None if recovered else _make_fake_qual_report(),
            worker_invoker=_fake_worker,
            cisl_verifier=callback,
            reviewer_transport_factory=_fake_transport_factory,
        )
        outcomes.append(report)
        return report

    monkeypatch.setattr(pr_mod, "run_approved_plan_lifecycle", _bound_run)

    if interrupt_completion:

        def interrupted(*args, **kwargs):
            raise OSError("injected interruption before ProjectState completion")

        with monkeypatch.context() as injection:
            injection.setattr(pr_mod, "_transition_project_terminal", interrupted)
            with pytest.raises(OSError, match="injected interruption"):
                _bound_run(spec_path)
        workspace_root = Path(json.loads(spec_path.read_bytes())["projects_root"]).parent
        interrupted_check = verify_workspace_git_quiescence(workspace_root)
        assert not interrupted_check.checks["queue_quiescence"]
        with monkeypatch.context() as offline:
            offline.setattr(pr_mod, "qualify_all_subscription_runtimes", _unexpected_qualification)
            recovered = orig_run(spec_path)
        assert recovered["reconciled_completion"]
        assert recovered["queue_status"] == "COMPLETED"
        assert recovered["project_status"] == ("RUNNING" if multi_phase else "COMPLETED")
        assert recovered["worker_invocations"] == recovered["reviewer_invocations"] == 0
        resumed_check = verify_workspace_git_quiescence(workspace_root)
        assert resumed_check.checks["queue_quiescence"]
        assert cli_main(["--run-approved-plan", str(spec_path)]) == 1
        return

    rc = cli_main(["--run-approved-plan", str(spec_path)])
    if callback_mode.startswith("native-"):
        assert outcomes and outcomes[0]["gate_outcome"] == "PASS", (
            outcomes[0].get("terminal_blocker") if outcomes else "no lifecycle outcome"
        )
        assert native_calls == ([43] if callback_mode == "native-partial" else [120])
    if stale_review:
        assert rc == 1
        assert "clean authorized Candidate" in capsys.readouterr().err
        assert _git(repo, "log", "-1", "--format=%s") == "Synthetic stale review"
        root = Path(json.loads(spec_path.read_bytes())["projects_root"]) / "gas-okx"
        queue_state = json.loads((root / "runtime/state/canonical_queue.json").read_bytes())
        assert queue_state["tasks"][0]["status"] == "RUNNING"
        ledger = DurableRepairBudgetLedger(root / "runtime/state/repair_budget_ledger.json")
        assert ledger.load().milestone_worker_invocations_consumed == 1
        return
    assert rc == 0
    report = json.loads(capsys.readouterr().out)
    assert report["gate_outcome"] == "PASS"
    assert report["queue_status"] == "COMPLETED"
    if multi_phase:
        assert report["project_status"] == "RUNNING"
        project_id, milestone_id, first_phase, _ = external_identity
        state_dir = tmp_path / "workspace" / "projects" / project_id / "runtime" / "state"
        state_path = state_dir / "project_state.json"
        first_state = state_path.read_bytes()
        prior_queue = state_dir / "phases" / first_phase / "canonical_queue.json"
        prior_ledger = prior_queue.with_name("repair_budget_ledger.json")
        prior = (prior_queue.read_bytes(), prior_ledger.read_bytes())
        assert json.loads(first_state)["completed_phases"] == [first_phase]
        if recovered:
            _assert_recovered(original_slot, spec_path, monkeypatch)
            assert report["attempt"] == 2
            assert report["reviewer_invocations"] == 1
            from aipc.project.workspace_git_checkpoint import acquire_controller_lock

            checkpoint = verify_workspace_git_quiescence(workspace)
            assert checkpoint.passed, checkpoint.violations
            with acquire_controller_lock(workspace / "controller.lock"):
                for filename in (prior_queue, prior_ledger, state_path):
                    _git(workspace, "add", "--", filename.relative_to(workspace).as_posix())
                _git(workspace, "commit", "-m", "Isolated recovered phase")
                assert _git(workspace, "rev-parse", "HEAD")
            assert verify_workspace_git_quiescence(workspace).passed
        next_spec, _, _ = _setup_fixture(
            tmp_path,
            external_identity=(project_id, milestone_id, "phase-next", "task-next-01"),
            monkeypatch=monkeypatch,
            multi_phase=True,
            continuation=True,
        )
        state_path.write_bytes(first_state + b"\n")
        assert cli_main(["--run-approved-plan", str(next_spec)]) == 1
        assert "signed and eligible ProjectState" in capsys.readouterr().err
        state_path.write_bytes(first_state)
        result = _bound_run(next_spec)
        assert result["gate_outcome"] == "PASS" and result["project_status"] == "COMPLETED"
        assert json.loads(state_path.read_bytes())["completed_phases"] == [
            first_phase,
            "phase-next",
        ]
        assert prior == (prior_queue.read_bytes(), prior_ledger.read_bytes())
        return
    assert report["project_status"] == "COMPLETED"
    assert report["candidate_sha"] != report["base_sha"]
    assert report["candidate_sha"] == _git(repo, "rev-parse", "HEAD")
    assert report["worker_invocations"] == report["reviewer_invocations"] == 1
    assert Path(report["status_md_path"]).is_file()

    # Re-running the same completed plan must fail closed (no duplicate dispatch)
    rc_replay = cli_main(["--run-approved-plan", str(spec_path)])
    assert rc_replay == 1


@pytest.mark.parametrize(
    "mutation",
    [
        "missing_controller_pin",
        "unregistered",
        "project_drift",
        "policy_drift",
        "missing_hmac",
        "invalid_hmac",
        "expired_hmac",
        "approval_id",
        "project_id",
        "milestone_id",
        "phase_id",
        "task_id",
        "baseline",
        "plan_drift",
        "scope_drift",
        "budget",
        "runtime_root",
        "ledger_reuse",
        "queue_reuse",
        "inner_override",
        "cisl_override",
        "interruption",
    ],
)
def test_external_admission_rejects_without_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mutation: str
) -> None:
    spec_path, repo, approved_plan = _setup_fixture(
        tmp_path, external_identity=_EXTERNAL_IDENTITIES[0], monkeypatch=monkeypatch
    )
    spec = json.loads(spec_path.read_bytes())
    auth = spec["milestone_trust_context"]
    root = Path(auth["trusted_external_root"])
    project = root / "PROJECT.yaml"
    queue_path = root / "runtime/state/canonical_queue.json"
    ledger_path = root / "runtime/state/repair_budget_ledger.json"
    state_path = root / "runtime/state/project_state.json"
    if mutation == "missing_controller_pin":
        monkeypatch.delenv("AIPC_APPROVED_PLAN_TRUST_SHA256")
    elif mutation == "unregistered":
        (root / "runtime/audit/scaffold_manifest.json").unlink()
    elif mutation == "project_drift":
        project.write_bytes(project.read_bytes() + b"# changed\n")
    elif mutation == "policy_drift":
        policy_path = root / "review_governance.yaml"
        policy_path.write_bytes(policy_path.read_bytes() + b"# changed\n")
        spec["policy_trust_context"]["expected_sha256"] = hashlib.sha256(
            policy_path.read_bytes()
        ).hexdigest()
    elif mutation in ("missing_hmac", "invalid_hmac", "expired_hmac", "budget"):
        record_path = Path(auth["record_path"])
        record = json.loads(record_path.read_bytes())
        if mutation == "missing_hmac":
            del record["hmac_sha256"]
        elif mutation == "invalid_hmac":
            record["hmac_sha256"] = "a" * 64
        else:
            if mutation == "expired_hmac":
                record["expires_at"] = (datetime.now(UTC) - timedelta(days=1)).isoformat()
            else:
                record["budget_limits"]["aggregate_worker_invocations"] = 0
            record = sign_approval_record_hmac(record, Path(auth["hmac_key_path"]))
        raw = _write_lf(record_path, json.dumps(record) + "\n")
        auth["expected_record_sha256"] = hashlib.sha256(raw).hexdigest()
    elif mutation == "approval_id":
        auth["expected_approval_id"] = "wrong-approval"
    elif mutation == "project_id":
        auth["expected_project_id"] = "wrong-project"
    elif mutation == "milestone_id":
        auth["expected_milestone_id"] = "wrong-milestone"
    elif mutation == "phase_id":
        auth["required_phase_id"] = "phase-wrong"
    elif mutation == "task_id":
        spec["task_id"] = "wrong-task"
    elif mutation == "baseline":
        _git(repo, "commit", "--allow-empty", "-m", "Unauthorized descendant")
    elif mutation == "plan_drift":
        approved_plan.write_bytes(approved_plan.read_bytes() + b"\n")
    elif mutation in ("scope_drift", "queue_reuse"):
        queue = json.loads(queue_path.read_bytes())
        if mutation == "scope_drift":
            queue["tasks"][0]["contract"]["in_scope"] = ["README.md"]
        else:
            queue["project_id"] = "wrong-project"
        _write_lf(queue_path, json.dumps(queue) + "\n")
    elif mutation == "runtime_root":
        spec["projects_root"] = str(tmp_path / "alternate" / "projects")
    elif mutation == "ledger_reuse":
        peer_root = tmp_path / "peer"
        peer_root.mkdir()
        peer_spec, _, _ = _setup_fixture(
            peer_root, external_identity=_EXTERNAL_IDENTITIES[1], monkeypatch=monkeypatch
        )
        peer_config = json.loads(peer_spec.read_bytes())["milestone_trust_context"]
        other_ledger = (
            Path(peer_config["trusted_external_root"]) / "runtime/state/repair_budget_ledger.json"
        )
        ledger_path.write_bytes(other_ledger.read_bytes())
    elif mutation == "inner_override":
        spec["max_inner_correction_passes"] = 2
    elif mutation == "cisl_override":
        spec["enable_cisl"] = False
    elif mutation == "interruption":
        ctx = MilestoneAuthorizationTrustContext.model_validate(auth)
        policy = PolicyTrustContext.model_validate(spec["policy_trust_context"])
        queue_store = PersistentTaskQueue(
            queue_path,
            repair_budget_path=ledger_path,
            milestone_trust_context=ctx,
            policy_trust_context=policy,
        )
        contract = queue_store.load().tasks[0].contract
        queue_store.reserve_and_begin_dispatch(
            contract.task_id,
            ledger=DurableRepairBudgetLedger(ledger_path),
            worker_id="aipc-implementation-worker",
            provider="gemini-antigravity",
            operation_id="synthetic-interrupted",
            candidate_sha=_git(repo, "rev-parse", "HEAD"),
            route="INITIAL_WORKER_DISPATCH",
            target_paths=contract.in_scope,
        )
        before = queue_path.read_bytes()
        with pytest.raises(ControllerError, match="requires native Worker and Reviewer receipts"):
            queue_store.record_attempt_outcome(
                contract.task_id,
                candidate_sha=_git(repo, "rev-parse", "HEAD"),
                checkpoint_id="synthetic",
                evidence_root=str(root),
                review_id="missing-review",
                review_verdict="PASS",
                gate_verdict="PASS",
            )
        assert queue_path.read_bytes() == before
    spec["policy_trust_context"]["milestone_trust_context"] = auth
    raw_spec = _write_lf(spec_path, json.dumps(spec) + "\n")
    if mutation != "missing_controller_pin":
        monkeypatch.setenv("AIPC_APPROVED_PLAN_TRUST_SHA256", hashlib.sha256(raw_spec).hexdigest())
    before = (queue_path.read_bytes(), ledger_path.read_bytes())

    async def no_invocation(*_args, **_kwargs):
        pytest.fail("A rejected external plan reached transport")

    with pytest.raises((ControllerError, RepairBudgetError)):
        run_approved_plan_lifecycle(
            spec_path,
            qualification_report=_make_fake_qual_report(),
            worker_invoker=no_invocation,
        )
    assert (queue_path.read_bytes(), ledger_path.read_bytes()) == before
    assert not state_path.exists()


@pytest.mark.parametrize(
    "binding", ["position", "workspace", "wrong-root", "lease", "subclass", "noncallable"]
)
def test_native_cisl_callback_rejects_conflict_before_dispatch(tmp_path, monkeypatch, binding):
    spec_path, repo, _ = _setup_fixture(
        tmp_path, external_identity=_EXTERNAL_IDENTITIES[0], monkeypatch=monkeypatch
    )
    native = cisl_transport.run_cisl_container_snapshot_verifier

    class NativePartial(partial):
        pass

    callbacks = {
        "position": partial(native, repo),
        "workspace": partial(native, workspace=repo),
        "wrong-root": partial(native, state_root=tmp_path / "other-project"),
        "lease": partial(native, cleanup_lease=object()),
        "subclass": NativePartial(native),
        "noncallable": "not-a-verifier",
    }
    auth = json.loads(spec_path.read_bytes())["milestone_trust_context"]
    state = Path(auth["trusted_external_root"]) / "runtime" / "state"
    paths = tuple(
        state / n
        for n in ("canonical_queue.json", "repair_budget_ledger.json", "project_state.json")
    )

    def snapshot():
        return tuple(path.read_bytes() if path.exists() else None for path in paths)

    before = snapshot()

    async def no_invocation(*_args, **_kwargs):
        pytest.fail("Invalid callback reached Worker transport")

    with pytest.raises(ControllerError, match="CISL_CALLBACK_INCOMPATIBLE"):
        run_approved_plan_lifecycle(
            spec_path,
            qualification_report=_make_fake_qual_report(),
            worker_invoker=no_invocation,
            cisl_verifier=callbacks[binding],
        )
    assert snapshot() == before


def test_run_approved_plan_rejects_tampered_plan_bytes(tmp_path: Path) -> None:
    """Tampering approved plan bytes on disk fails closed before dispatch."""
    spec_path, _, approved_plan = _setup_fixture(tmp_path)
    tampered = json.loads(approved_plan.read_bytes())
    tampered["objective"] = "TAMPERED OBJECTIVE"
    _write_lf(approved_plan, json.dumps(tampered, indent=2) + "\n")

    with pytest.raises((ControllerError, MilestoneAuthorizationError)):
        run_approved_plan_lifecycle(
            spec_path,
            qualification_report=_make_fake_qual_report(),
        )


@pytest.mark.parametrize("external_identity", (None, *_EXTERNAL_IDENTITIES))
def test_run_approved_plan_handles_revise_with_bounded_correction_then_pass(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    external_identity: tuple[str, str, str, str] | None,
) -> None:
    """Actionable REVIEW REVISE triggers bounded attempt 2 correction and reaches PASS."""
    spec_path, repo, _ = _setup_fixture(
        tmp_path, max_attempts=2, external_identity=external_identity, monkeypatch=monkeypatch
    )
    prompts_seen: list[str] = []
    correct_each = external_identity == _EXTERNAL_IDENTITIES[1]
    observed_attempts = []

    async def _worker(task, config, env, resolved_model):
        prompts_seen.append(task.prompt)
        observed_attempts.append(task.attempt)
        if correct_each and len(observed_attempts) in (1, 3):
            _write_lf(
                repo / "src" / "app.py", "def add(a: int, b: int) -> int:\n    return a - b\n"
            )
        elif task.attempt == 1:
            _write_lf(
                repo / "src" / "app.py",
                "def add(a: int, b: int) -> int:\n    return a + b\n\n"
                "def multiply(a: int, b: int) -> int:\n    return a * b\n",
            )
        else:
            _write_lf(
                repo / "src" / "app.py",
                "def add(a: int, b: int) -> int:\n    return a + b\n\n"
                'def multiply(a: int, b: int) -> int:\n    """Multiply two ints."""\n'
                "    return a * b\n",
            )
            _write_lf(
                repo / "tests" / "test_app.py",
                "from src.app import add, multiply\n\n"
                "def test_add() -> None:\n    assert add(1, 2) == 3\n\n"
                "def test_multiply() -> None:\n    assert multiply(3, 4) == 12\n",
            )
        return WorkerInvocationResponse(
            session_id=f"sess-worker-{len(prompts_seen):02d}",
            model_used=resolved_model,
            summary=f"Attempt {task.attempt} edit.",
        )

    def _cisl(*_args, **kwargs):
        if correct_each and len(observed_attempts) in (1, 3):
            return ContainerSnapshotVerificationReceipt(
                passed=False,
                error_code="VERIFICATION_FAILED",
                container_image=kwargs.get("container_image", DEFAULT_CISL_VERIFIER_IMAGE),
                commands_executed=tuple(kwargs.get("commands", ("python3 -m pytest -q",))),
                exit_codes=(1,),
                log_text="1 failed in 0.04s\n",
                host_git_diff_check_passed=True,
                snapshot_immutable=True,
                pre_snapshot_hashes={},
                post_snapshot_hashes={},
            )
        return ContainerSnapshotVerificationReceipt(
            container_image=kwargs.get("container_image", "aipc-cisl-verify:py313-v1"),
            container_runtime=kwargs.get("container_runtime", "docker"),
            commands_executed=tuple(kwargs.get("commands", ("python3 -m pytest -q",))),
            exit_codes=(0,),
            passed=True,
            log_text="2 passed in 0.04s\n",
            tests_summary=DomainTestSummary(total=2, passed=2, failed=0, skipped=0),
            host_git_diff_check_passed=True,
            host_git_diff_output="",
            pre_snapshot_hashes={},
            post_snapshot_hashes={},
            snapshot_immutable=True,
        )

    review_calls = 0

    class _ReviseThenPassTransport:
        async def review(self, request):
            nonlocal review_calls
            review_calls += 1
            if review_calls == 1:
                payload = {
                    "request_id": request.request_id,
                    "verdict": "REVISE",
                    "criteria": [
                        {
                            "criterion_id": "ac-01",
                            "status": "FAIL",
                            "reason": "Missing multiply unit test.",
                            "evidence_ids": ["test_log"],
                            "required_fix": "Add test_multiply in tests/test_app.py.",
                        }
                    ],
                    "risks": [],
                    "blocker": None,
                }
            else:
                payload = {
                    "request_id": request.request_id,
                    "verdict": "PASS",
                    "criteria": [
                        {
                            "criterion_id": "ac-01",
                            "status": "PASS",
                            "reason": "All 2 tests pass.",
                            "evidence_ids": ["test_log"],
                            "required_fix": None,
                        }
                    ],
                    "risks": [],
                    "blocker": None,
                }
            return LLMReviewRawResult(
                request_id=request.request_id,
                provider="gemini",
                response_id=f"resp-{review_calls:02d}",
                model="gemini-4-hydrogen-medium",
                status="completed",
                payload=json.dumps(payload),
                usage={},
            )

    report = run_approved_plan_lifecycle(
        spec_path,
        qualification_report=_make_fake_qual_report(),
        worker_invoker=_worker,
        cisl_verifier=_cisl,
        reviewer_transport_factory=lambda *a, **kw: _ReviseThenPassTransport(),
    )
    assert report["gate_outcome"] == "PASS"
    assert report["attempt"] == 2
    assert observed_attempts == ([1, 1, 2, 2] if correct_each else [1, 2])
    assert report["worker_invocations"] == len(observed_attempts)
    assert report["reviewer_invocations"] == 2
    assert report["queue_status"] == "COMPLETED"
    assert report["project_status"] == "COMPLETED"
    assert "Add test_multiply in tests/test_app.py." in prompts_seen[2 if correct_each else 1]


@pytest.mark.parametrize("external_identity", (None, _EXTERNAL_IDENTITIES[0]))
def test_run_approved_plan_revise_budget_exhausted_keeps_queue_and_state_consistent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    external_identity: tuple[str, str, str, str] | None,
) -> None:
    """Exhaustion of the outer or signed aggregate budget prevents a second attempt."""
    spec_path, repo, _ = _setup_fixture(
        tmp_path,
        max_attempts=2 if external_identity else 1,
        external_aggregate_limit=1 if external_identity else None,
        external_identity=external_identity,
        monkeypatch=monkeypatch,
    )

    async def _worker(task, config, env, resolved_model):
        _write_lf(
            repo / "src" / "app.py",
            "def add(a: int, b: int) -> int:\n    return a + b\n\n"
            "def multiply(a: int, b: int) -> int:\n    return a * b\n",
        )
        return WorkerInvocationResponse(
            session_id="sess-exhaust-01",
            model_used=resolved_model,
            summary="Edited app.py only.",
        )

    def _cisl(*_args, **kwargs):
        return ContainerSnapshotVerificationReceipt(
            container_image=kwargs.get("container_image", "aipc-cisl-verify:py313-v1"),
            container_runtime=kwargs.get("container_runtime", "docker"),
            commands_executed=tuple(kwargs.get("commands", ("python3 -m pytest -q",))),
            exit_codes=(0,),
            passed=True,
            log_text="1 passed in 0.03s\n",
            tests_summary=DomainTestSummary(total=1, passed=1, failed=0, skipped=0),
            host_git_diff_check_passed=True,
            host_git_diff_output="",
            pre_snapshot_hashes={},
            post_snapshot_hashes={},
            snapshot_immutable=True,
        )

    class _AlwaysReviseTransport:
        async def review(self, request):
            payload = {
                "request_id": request.request_id,
                "verdict": "REVISE",
                "criteria": [
                    {
                        "criterion_id": "ac-01",
                        "status": "FAIL",
                        "reason": "Missing multiply unit test.",
                        "evidence_ids": ["test_log"],
                        "required_fix": "Add test_multiply.",
                    }
                ],
                "risks": [],
                "blocker": None,
            }
            return LLMReviewRawResult(
                request_id=request.request_id,
                provider="gemini",
                response_id="resp-revise-01",
                model="gemini-4-hydrogen-medium",
                status="completed",
                payload=json.dumps(payload),
                usage={},
            )

    report = run_approved_plan_lifecycle(
        spec_path,
        qualification_report=_make_fake_qual_report(),
        worker_invoker=_worker,
        cisl_verifier=_cisl,
        reviewer_transport_factory=lambda *a, **kw: _AlwaysReviseTransport(),
    )
    assert report["gate_outcome"] == "REVISE"
    assert report["terminal_blocker"] == "REVIEW_REVISE_BUDGET_EXHAUSTED"
    assert report["queue_status"] == "BLOCKED"
    assert report["project_status"] == "FAILED"
    assert report["worker_invocations"] == report["reviewer_invocations"] == 1


def test_run_approved_plan_fails_closed_when_real_verification_log_missing(
    tmp_path: Path,
) -> None:
    """Missing real verification log fails closed without synthesizing pytest stdout."""
    spec_path, repo, _ = _setup_fixture(tmp_path, max_attempts=1)

    async def _worker(task, config, env, resolved_model):
        _write_lf(
            repo / "src" / "app.py",
            "def add(a: int, b: int) -> int:\n    return a + b\n\n"
            "def multiply(a: int, b: int) -> int:\n    return a * b\n",
        )
        return WorkerInvocationResponse(
            session_id="sess-nolog-01",
            model_used=resolved_model,
            summary="Edited app.py.",
        )

    def _empty_log_cisl(*_args, **kwargs):
        return ContainerSnapshotVerificationReceipt(
            container_image=kwargs.get("container_image", "aipc-cisl-verify:py313-v1"),
            container_runtime=kwargs.get("container_runtime", "docker"),
            commands_executed=tuple(kwargs.get("commands", ("python3 -m pytest -q",))),
            exit_codes=(0,),
            passed=True,
            log_text="",
            tests_summary=DomainTestSummary(total=2, passed=2, failed=0, skipped=0),
            host_git_diff_check_passed=True,
            host_git_diff_output="",
            pre_snapshot_hashes={},
            post_snapshot_hashes={},
            snapshot_immutable=True,
        )

    report = run_approved_plan_lifecycle(
        spec_path,
        qualification_report=_make_fake_qual_report(),
        worker_invoker=_worker,
        cisl_verifier=_empty_log_cisl,
    )
    assert report["gate_outcome"] == "BLOCKED"
    assert report["terminal_blocker"] == "MISSING_VERIFICATION_LOG"
    assert report["reviewer_invocations"] == 0
    assert report["queue_status"] == "BLOCKED"
    assert report["project_status"] == "FAILED"


@pytest.mark.parametrize(
    ("settings", "expected"),
    [
        ({}, (180, 180)),
        ({"timeout_seconds": 73}, (73, 73)),
        ({"timeout_policy": "v1.4.2"}, (1800, 1800)),
        ({"timeout_policy": "v1.4.2", "worker_timeout_seconds": 11}, (11, 1800)),
        (
            {"timeout_policy": "v1.4.2", "timeout_seconds": 75, "reviewer_timeout_seconds": 92},
            (75, 92),
        ),
    ],
)
def test_v142_role_deadlines(settings, expected):
    from aipc.controller import plan_runner
    from aipc.review.llm.models import LLMReviewerConfig
    from aipc.review.subscription_reviewer_gate import SubscriptionReviewerGateConfig

    before = json.dumps(settings)
    assert plan_runner.operational_timeouts(settings) == expected
    assert json.dumps(settings) == before
    assert SubscriptionReviewerGateConfig.model_fields["timeout_seconds"].default == 60
    assert (
        LLMReviewerConfig(reviewer_id="review", provider="codex", model="m").timeout_seconds == 60
    )


@pytest.mark.parametrize("value", [0, 1801, -1, True, 1.5, "1800", None])
def test_v142_invalid_deadlines(value):
    from aipc.controller import plan_runner

    with pytest.raises(ControllerError):
        plan_runner.operational_timeouts({"timeout_policy": "v1.4.2", "timeout_seconds": value})


def _pin_v142(path, data, monkeypatch):
    raw = _write_lf(path, json.dumps(data, sort_keys=True) + "\n")
    monkeypatch.setenv("AIPC_APPROVED_PLAN_TRUST_SHA256", hashlib.sha256(raw).hexdigest())


@pytest.mark.parametrize("partial", [False, True])
def test_v142_timeout_interruption(tmp_path, monkeypatch, partial):
    from aipc.domain.errors import AgentTimeoutError

    path, repo, _ = _setup_fixture(
        tmp_path, external_identity=_EXTERNAL_IDENTITIES[1], max_attempts=2, monkeypatch=monkeypatch
    )
    spec = json.loads(path.read_bytes())
    spec.update(timeout_policy="v1.4.2", worker_timeout_seconds=1)
    _pin_v142(path, spec, monkeypatch)
    root = Path(spec["milestone_trust_context"]["trusted_external_root"])
    state = root / "runtime/state"

    async def stall(task, *_args):
        import asyncio

        assert task.timeout_seconds == 1
        if partial:
            (repo / "src/app.py").write_bytes(b"# retained\n")
        await asyncio.sleep(5)
        pytest.fail("watchdog did not fire")

    with pytest.raises(AgentTimeoutError):
        run_approved_plan_lifecycle(
            path, qualification_report=_make_fake_qual_report(), worker_invoker=stall
        )
    ledger = json.loads((state / "repair_budget_ledger.json").read_bytes())
    assert ledger["milestone_worker_invocations_consumed"] == 1
    assert {r["status"] for r in ledger["reservations"].values()} == {"RESERVED", "INTERRUPTED"}
    incident = json.loads((state / "interruption-01.json").read_bytes())
    assert incident["cause"] == "TIMEOUT"
    assert incident["termination"] == "UNKNOWN"
    assert bool(incident["partial"]) == partial
    with pytest.raises(ControllerError, match="replay"):
        run_approved_plan_lifecycle(path, worker_invoker=stall)


def _synthetic_providers(monkeypatch):
    from types import SimpleNamespace

    import aipc.controller.plan_runner as runner

    primary = _make_fake_qual_report()
    name = "codex-subscription-default"
    replacement = primary.model_copy(
        update={
            "provider_id": "codex",
            "provider_family": "openai_codex",
            "auth_mode": "codex_subscription",
            "supported_model_ids": (name,),
            "model_eligibility": {name: "QUALIFIED"},
        }
    )
    suite = SimpleNamespace(providers={"gemini-antigravity": primary, "codex": replacement})
    monkeypatch.setattr(runner, "qualify_all_subscription_runtimes", lambda **_: suite)


def _interrupt_owned(path, monkeypatch, *, write=True, report=None):
    import sys

    from aipc.adapters.subscription_worker import _owned_worker_cli
    from aipc.domain.errors import AgentTimeoutError

    spec = json.loads(path.read_bytes())
    spec.update(timeout_policy="v1.4.2", worker_timeout_seconds=2)
    _pin_v142(path, spec, monkeypatch)
    auth = spec["milestone_trust_context"]
    state = Path(auth["trusted_external_root"]) / "runtime/state/phases" / auth["required_phase_id"]
    child = (
        "import time,subprocess,sys,pathlib\n"
        "subprocess.Popen([sys.executable,'-B','-c','import time; time.sleep(60)'])\n"
        + ("pathlib.Path('src/app.py').write_bytes(b'# pending\\n')\n" if write else "")
        + "time.sleep(60)\n"  # No provider response before the owned deadline.
    )

    async def invoke(task, config, env, model):
        ev = Path(config.evidence_output_dir) / task.task_id
        ev.mkdir(parents=True, exist_ok=True)
        argv = [sys.executable, "-B", "-c", child]
        return await _owned_worker_cli(task, config, env, model, argv, ev)

    with pytest.raises(AgentTimeoutError):
        run_approved_plan_lifecycle(
            path, qualification_report=report or _make_fake_qual_report(), worker_invoker=invoke
        )
    incident = json.loads((state / "interruption-01.json").read_bytes())
    assert incident["termination"] == "REAPED"
    assert incident["scope"] == "VERIFIED"
    assert bool(incident["partial"]) == write
    assert any(p.endswith("interrupted-stdout.bin") for p in incident["output"])
    if write:
        assert (state / "rollback-01/src/app.py").read_bytes() == b"# pending\n"
    return path, state


def _recovery_revision(path, state, monkeypatch, *, action="recover", changes=None, limit=None):
    spec = json.loads(path.read_bytes())
    auth = spec["milestone_trust_context"]
    original = Path(auth["record_path"])
    previous = json.loads(original.read_bytes())
    previous.pop("hmac_sha256")
    plan = json.loads(Path(auth["approved_plan_path"]).read_bytes())
    raw = (state / "interruption-01.json").read_bytes()
    incident = json.loads(raw)
    recovery = {
        "action": action,
        "attempt_id": incident["attempt_id"],
        "original_grant_sha256": incident["grant"],
        "incident_sha256": hashlib.sha256(raw).hexdigest(),
        "partial": incident["partial"],
        "worker_provider": "codex",
        "worker_model": "codex-subscription-default",
        "reviewer_provider": "gemini-antigravity",
        "reviewer_model": "gemini-4-hydrogen-medium",
        "worker_timeout_seconds": 1800,
        "reviewer_timeout_seconds": 1800,
    }
    recovery.update(changes or {})
    plan["timeout_recovery"] = recovery
    revision = previous["revision"] + 1
    root = Path(auth["trusted_external_root"]) / "runtime"
    proposal = root / "plans/proposals" / f"revision-{revision}.json"
    _write_lf(proposal, json.dumps(plan) + "\n")
    snap = snapshot_approved_plan(
        root,
        plan_version=f"plan-v{revision + 50:04d}",
        source_plan_path=proposal,
        approved_by="K.TRITOD",
        project_id=plan["project_id"],
        milestone_id=plan["milestone_id"],
    )
    approved = Path(snap.master_plan_path)
    plan_hash = hashlib.sha256(approved.read_bytes()).hexdigest()
    identifier = f"grant-timeout-{revision}"
    previous.update(
        revision=revision,
        approval_id=identifier,
        record_id=f"revision-{revision}",
        approval_digest=plan_hash,
        issued_at=datetime.now(UTC).isoformat(),
    )
    previous["approved_scope"]["plan_sha256"] = plan_hash
    previous["budget_limits"]["outer_recovery_worker_invocations"] = (
        int(action == "recover") if limit is None else limit
    )
    signed = sign_approval_record_hmac(
        previous,
        Path(auth["hmac_key_path"]),
        forbidden_roots=tuple(Path(p) for p in auth["excluded_roots"]),
    )
    record = original.with_name(f"{identifier}.signed.json")
    record_hash = hashlib.sha256(_write_lf(record, json.dumps(signed) + "\n")).hexdigest()
    _write_lf(Path(f"{record}.sha256"), f"{record_hash}  {record.name}\n")
    auth.update(
        expected_record_sha256=record_hash,
        expected_approval_digest=plan_hash,
        expected_approval_id=identifier,
        expected_revision=revision,
        record_path=str(record),
        approved_plan_path=str(approved),
    )
    spec["policy_trust_context"].update(
        approval_path=str(record), expected_approval_id=identifier, milestone_trust_context=auth
    )
    spec.update(
        worker_provider="codex",
        worker_model="codex-subscription-default",
        reviewer_provider="gemini-antigravity",
        reviewer_model="gemini-4-hydrogen-medium",
        worker_timeout_seconds=1800,
        reviewer_timeout_seconds=1800,
    )
    revised = path.with_name(f"recovery-{revision}.json")
    _pin_v142(revised, spec, monkeypatch)
    return revised


def _assert_recovered(slot, spec, monkeypatch):
    task = json.loads((slot / "canonical_queue.json").read_bytes())["tasks"][0]
    first, second = task["attempts"]
    assert first["dispatch_stage"] == "INTERRUPTED" and first["worker_receipt_sha256"] is None
    assert first["provider"] == "gemini-antigravity" and second["provider"] == "codex"
    assert second["gate_verdict"] == "PASS" and second["review_id"]
    assert first["attempt_id"] != second["attempt_id"]
    ledger = json.loads((slot / "repair_budget_ledger.json").read_bytes())
    assert ledger["milestone_worker_invocations_consumed"] == 2
    assert ledger["milestone_consumed"] == 0
    buckets = [r["bucket"] for r in ledger["reservations"].values()]
    assert buckets.count("RECOVERY_DISPATCH") == 1
    assert buckets.count("INITIAL_INVOCATION") == buckets.count("RECOVERY_INVOCATION") == 1
    assert not any(r["status"] == "RESERVED" for r in ledger["reservations"].values())
    assert (slot / "rollback-01/src/app.py").read_bytes() == b"# pending\n"
    with pytest.raises(ControllerError):
        run_approved_plan_lifecycle(spec, worker_invoker=lambda *_: pytest.fail("replay"))


def test_v142_settlement_crash(tmp_path, monkeypatch):
    from aipc.controller import task_queue

    path, _, _ = _setup_fixture(
        tmp_path,
        external_identity=_EXTERNAL_IDENTITIES[1],
        max_attempts=2,
        multi_phase=True,
        monkeypatch=monkeypatch,
    )
    path, slot = _interrupt_owned(path, monkeypatch, write=False)
    revised = _recovery_revision(path, slot, monkeypatch, action="settle")
    with monkeypatch.context() as crash:

        def fail(*_args):
            raise OSError("injected queue write loss")

        crash.setattr(task_queue.PersistentTaskQueue, "_save", fail)
        with pytest.raises(OSError, match="injected queue"):
            run_approved_plan_lifecycle(revised)
    ledger = (slot / "repair_budget_ledger.json").read_bytes()
    assert all(r["status"] != "RESERVED" for r in json.loads(ledger)["reservations"].values())
    import sys

    command = [
        sys.executable,
        "-B",
        "-m",
        "tools.sanitized_exec",
        sys.executable,
        "-B",
        "-m",
        "aipc",
        "--run-approved-plan",
        str(revised),
    ]
    child = subprocess.run(command, capture_output=True, timeout=60, check=False)
    assert child.returncode == 0, child.stderr
    result = json.loads(child.stdout)
    assert result["settlement"] == "SETTLED" and result["worker_invocations"] == 0
    assert run_approved_plan_lifecycle(revised) == result
    assert (slot / "repair_budget_ledger.json").read_bytes() == ledger
    assert json.loads(ledger)["milestone_worker_invocations_consumed"] == 1
    assert verify_workspace_git_quiescence(tmp_path / "workspace").checks["queue_quiescence"]


@pytest.mark.parametrize(
    "violation",
    [
        "partial",
        "extra",
        "authority",
        "limit",
        "scope",
        "cap",
        "missing",
        "link",
        "index",
        "rollback",
        "pin",
        "unknown",
    ],
)
def test_v142_recovery_boundaries(tmp_path, monkeypatch, violation):
    path, repo, _ = _setup_fixture(
        tmp_path,
        external_identity=_EXTERNAL_IDENTITIES[1],
        max_attempts=2,
        multi_phase=True,
        monkeypatch=monkeypatch,
        external_aggregate_limit=1 if violation == "cap" else 4,
    )
    if violation == "unknown":
        import asyncio

        from aipc.domain.errors import AgentTimeoutError

        spec = json.loads(path.read_bytes())
        spec.update(timeout_policy="v1.4.2", worker_timeout_seconds=1)
        _pin_v142(path, spec, monkeypatch)
        auth = spec["milestone_trust_context"]
        slot = (
            Path(auth["trusted_external_root"]) / "runtime/state/phases" / auth["required_phase_id"]
        )

        async def stall(*_args):
            (repo / "src/app.py").write_bytes(b"# pending\n")
            await asyncio.sleep(10)

        with pytest.raises(AgentTimeoutError):
            run_approved_plan_lifecycle(
                path, qualification_report=_make_fake_qual_report(), worker_invoker=stall
            )
    else:
        path, slot = _interrupt_owned(path, monkeypatch)
    revised = _recovery_revision(
        path,
        slot,
        monkeypatch,
        changes={"worker_provider": "gemini-antigravity"} if violation == "scope" else None,
        limit=0 if violation == "limit" else None,
    )
    if violation == "partial":
        (repo / "src/app.py").write_bytes(b"# changed after interruption\n")
    elif violation == "extra":
        (repo / "unlisted").write_bytes(b"x")
    elif violation == "missing":
        (repo / "src/app.py").unlink()
    elif violation == "link":
        os.link(repo / "src/app.py", tmp_path / "linked")
    elif violation == "index":
        _git(repo, "add", "src/app.py")
    elif violation == "rollback":
        (slot / "rollback-01/src/app.py").write_bytes(b"drift")
    elif violation == "pin":
        monkeypatch.setenv("AIPC_APPROVED_PLAN_TRUST_SHA256", "b" * 64)
    elif violation == "authority":
        spec = json.loads(revised.read_bytes())
        auth = spec["milestone_trust_context"]
        record = Path(auth["record_path"])
        raw = json.loads(record.read_bytes())
        raw.pop("hmac_sha256")
        changed = _write_lf(record, json.dumps(raw) + "\n")
        pin = hashlib.sha256(changed).hexdigest()
        _write_lf(Path(f"{record}.sha256"), f"{pin}  {record.name}\n")
        auth.update(expected_record_sha256=pin)
        spec["policy_trust_context"]["milestone_trust_context"] = auth
        _pin_v142(revised, spec, monkeypatch)
    files = [
        slot / "canonical_queue.json",
        slot / "repair_budget_ledger.json",
        slot.parents[1] / "project_state.json",
    ]
    before = [f.read_bytes() for f in files]
    with pytest.raises((ControllerError, RepairBudgetError)):
        run_approved_plan_lifecycle(revised, worker_invoker=lambda *_: pytest.fail("unauthorized"))
    assert before == [f.read_bytes() for f in files]
    expected = b"drift" if violation == "rollback" else b"# pending\n"
    assert (slot / "rollback-01/src/app.py").read_bytes() == expected


def test_v142_codex_transport_is_explicit(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from aipc.adapters import subscription_worker as worker

    runtime = tmp_path / "runtime"
    executable = runtime / "bin" / ("codex.exe" if os.name == "nt" else "codex")
    executable.parent.mkdir(parents=True)
    executable.touch()
    executable.chmod(0o755)
    binding = (executable, hashlib.sha256(b"").hexdigest())

    calls = []

    async def owned(task, config, env, model, argv, folder, *, codex):
        calls.append(argv)
        assert task.timeout_seconds == 1800 and codex
        assert "--ephemeral" in argv and argv[-1] == "-"
        assert "workspace-write" in argv
        assert "sandbox_workspace_write.network_access=false" in argv
        assert 'forced_login_method="chatgpt"' in argv
        assert str(executable) == argv[0] and "agy" not in argv
        return worker.WorkerInvocationResponse(session_id="fresh", model_used=model)

    monkeypatch.setattr(worker, "_owned_worker_cli", owned)
    config = SimpleNamespace(
        candidate_worktree=str(tmp_path),
        evidence_output_dir=str(tmp_path / "evidence"),
        auth_mode="codex_subscription",
    )
    task = SimpleNamespace(task_id="synthetic", timeout_seconds=1800)
    invoke = partial(worker.invoke_codex_cli_worker, binding=binding)
    response = asyncio.run(invoke(task, config, {}, "codex-subscription-default"))
    assert response.session_id == "fresh" and len(calls) == 1
    assert "-m" not in calls[0]
    executable.write_bytes(b"changed")
    with pytest.raises(worker.ProviderInterruption):
        asyncio.run(invoke(task, config, {}, "codex-subscription-default"))
    executable.unlink()
    with pytest.raises(worker.ProviderInterruption):
        asyncio.run(invoke(task, config, {}, "codex-subscription-default"))
    assert len(calls) == 1


@pytest.mark.parametrize("point", ["ledger", "queue", "project", "after"])
def test_v142_recovery_crash_unavailable(tmp_path, monkeypatch, point):
    from types import SimpleNamespace

    from aipc.controller import plan_runner
    from aipc.project.state_manager import StateManager
    from aipc.recovery import external_timeout

    path, _, _ = _setup_fixture(
        tmp_path,
        external_identity=_EXTERNAL_IDENTITIES[1],
        max_attempts=2,
        multi_phase=True,
        monkeypatch=monkeypatch,
    )
    path, slot = _interrupt_owned(path, monkeypatch)
    revised = _recovery_revision(path, slot, monkeypatch)
    unavailable = SimpleNamespace(providers={})
    monkeypatch.setattr(plan_runner, "qualify_all_subscription_runtimes", lambda **_: unavailable)
    target, method = {
        "ledger": (external_timeout, "write_json_atomic"),
        "queue": (plan_runner.PersistentTaskQueue, "_save"),
        "project": (StateManager, "save"),
        "after": (plan_runner, "verify_external_checkout"),
    }[point]

    def halt(*_args, **_kwargs):
        raise OSError("injected write boundary")

    with monkeypatch.context() as crash:
        crash.setattr(target, method, halt)
        run = partial(
            plan_runner.run_approved_plan_lifecycle,
            worker_invoker=lambda *_: pytest.fail("unavailable"),
        )
        with pytest.raises(OSError, match="injected write"):
            run(revised)
    intent = slot / "timeout-recovery/operations/recover-01.json"
    retained = intent.read_bytes()
    for _ in range(2):
        with pytest.raises(ControllerError, match="unqualified worker provider"):
            run(revised)
        assert retained == intent.read_bytes()
        files = [
            slot / "repair_budget_ledger.json",
            slot / "canonical_queue.json",
            slot.parents[1] / "project_state.json",
        ]
        assert [hashlib.sha256(p.read_bytes()).hexdigest() for p in files] == json.loads(retained)[
            "after"
        ]
        assert json.loads(files[0].read_bytes())["milestone_worker_invocations_consumed"] == 1
        assert json.loads(files[2].read_bytes())["current_attempt"] == 2


def test_v142_antigravity_transport_is_explicit(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from aipc.adapters import subscription_worker as worker

    exe = tmp_path / "agy"
    exe.touch()
    monkeypatch.setattr(worker, "find_agy_executable", lambda: exe)

    async def owned(task, config, env, model, argv, folder, *, codex=False):
        assert not codex and argv[0] == str(exe)
        assert argv[argv.index("--print-timeout") + 1] == "1800s"
        assert argv[argv.index("--model") + 1] == model
        return worker.WorkerInvocationResponse(session_id="fresh", model_used=model)

    monkeypatch.setattr(worker, "_owned_worker_cli", owned)
    task = SimpleNamespace(task_id="synthetic", timeout_seconds=1800, prompt="fixture")
    config = SimpleNamespace(evidence_output_dir=str(tmp_path), reasoning_effort=None)
    invoke = worker.invoke_antigravity_cli_worker
    result = asyncio.run(invoke(task, config, {}, "gemini-4-hydrogen-medium"))
    assert result.session_id == "fresh"


@pytest.mark.parametrize("problem", ["missing", "mismatch", "tampered"])
def test_v142_codex_binary_required_before_settlement(tmp_path, monkeypatch, problem):
    from aipc.adapters import subscription_qualification as qualification
    from aipc.controller import plan_runner

    path, _, _ = _setup_fixture(
        tmp_path,
        external_identity=_EXTERNAL_IDENTITIES[1],
        max_attempts=2,
        multi_phase=True,
        monkeypatch=monkeypatch,
    )
    path, slot = _interrupt_owned(path, monkeypatch)
    revised = _recovery_revision(path, slot, monkeypatch)
    _synthetic_providers(monkeypatch)
    provider = plan_runner.qualify_all_subscription_runtimes().providers["codex"]
    exe = tmp_path / "codex.exe"
    other = tmp_path / "unqualified.exe"
    other.touch()
    if problem != "missing":
        exe.write_bytes(b"changed" if problem == "tampered" else b"")
        exe.chmod(0o755)
    report = provider.model_copy(
        update={
            "cli_executable": str(other if problem == "mismatch" else exe),
            "sdk_version": qualification.CODEX_PINNED_SDK_VERSION,
            "runtime_version": qualification.CODEX_PINNED_SDK_VERSION,
        }
    )
    monkeypatch.setattr(
        qualification, "_codex_package_binding", lambda: (exe, hashlib.sha256(b"").hexdigest())
    )
    monkeypatch.setattr(
        "aipc.adapters.subscription_worker.invoke_codex_cli_worker",
        lambda *_a, **_k: pytest.fail("launch"),
    )
    files = [
        slot / "canonical_queue.json",
        slot / "repair_budget_ledger.json",
        slot.parents[1] / "project_state.json",
    ]
    before = [p.read_bytes() for p in files]
    with pytest.raises(ControllerError, match="Codex Worker executable"):
        plan_runner.run_approved_plan_lifecycle(revised, qualification_report=report)
    assert [p.read_bytes() for p in files] == before
    assert not (slot / "timeout-recovery/operations/recover-01.json").exists()


@pytest.mark.parametrize("provider", ["codex", "gemini-antigravity"])
def test_v142_codex_cisl_outputs_are_per_invocation(tmp_path, provider):
    import asyncio
    import sys
    from types import SimpleNamespace

    from aipc.adapters import subscription_worker as worker

    codex = provider == "codex"
    root = tmp_path / "evidence"
    folder = root / "fixture"
    folder.mkdir(parents=True)
    config = worker.SubscriptionWorkerConfig(
        auth_mode="codex_subscription" if codex else "antigravity_subscription",
        candidate_worktree=str(tmp_path),
        evidence_output_dir=str(root),
        provider_id=provider,
        model_requested="codex-subscription-default" if codex else "gemini-4-hydrogen-medium",
    )
    task = SimpleNamespace(prompt="fixture", timeout_seconds=15)
    invoker = (
        partial(worker.invoke_codex_cli_worker, binding=None)
        if codex
        else worker.invoke_antigravity_cli_worker
    )
    adapter = worker.AntigravitySubscriptionWorkerAutomation
    owner = adapter(config, worker_invoker=invoker)
    outputs = []
    for index in range(2):
        sid, model = f"fixture-{index}", config.model_requested
        events = (
            json.dumps(dict(type="thread.started", thread_id=sid, model=model))
            + "\n"
            + json.dumps({"type": "turn.completed"})
            + "\n"
        )
        if not codex:
            row = dict(status="SUCCESS", conversation_id=sid, model=model)
            events = json.dumps(row) + "\n"
        argv = [
            sys.executable,
            "-B",
            "-c",
            f"import sys; sys.stdout.buffer.write({events.encode()!r})",
        ]
        result = asyncio.run(
            worker._owned_worker_cli(
                task,
                config,
                dict(os.environ),
                "codex-subscription-default" if codex else "gemini-4-hydrogen-medium",
                argv,
                folder,
                codex=codex,
            )
        )
        adapter._save_cisl_pass_checkpoint(
            owner,
            worktree=tmp_path,
            task_id="fixture",
            pass_idx=index,
            inv_res=result,
            files_changed=[],
            reservation_id=f"r-{index}",
            dispatch_claim_id=f"d-{index}",
        )
        outputs.append((result, events.encode()))
    for index, (result, raw) in enumerate(outputs):
        restored = adapter._restore_cisl_pass_checkpoint(
            owner,
            worktree=tmp_path,
            task_id="fixture",
            pass_idx=index,
            validate_only=True,
            expected_reservation_id=f"r-{index}",
            expected_claim_id=f"d-{index}",
        )
        assert restored == result
        assert Path(restored.raw_output_ref).read_bytes() == raw
    assert outputs[0][0].raw_output_ref != outputs[1][0].raw_output_ref
    checkpoint = folder / "cisl_pass_01_checkpoint.json"
    original = json.loads(checkpoint.read_bytes())
    for mutation in ("reference", "hash", "provider"):
        invalid = json.loads(json.dumps(original))
        if mutation == "reference":
            invalid["invocation_response"]["raw_output_ref"] = None
        elif mutation == "hash":
            invalid.pop("output_sha256")
        else:
            invalid["output_provider"] = "gemini-antigravity" if codex else "codex"
        checkpoint.write_bytes(json.dumps(invalid).encode())
        with pytest.raises(ControllerError, match="CISL output"):
            adapter._restore_cisl_pass_checkpoint(
                owner,
                worktree=tmp_path,
                task_id="fixture",
                pass_idx=1,
                validate_only=True,
                expected_reservation_id="r-1",
                expected_claim_id="d-1",
            )
    sentinel = tmp_path / "unchanged.txt"
    sentinel.write_bytes(b"retained")
    for fake_marker in (False, True):
        stripped = json.loads(json.dumps(original))
        for field in ("output_ref", "output_sha256", "output_provider", "codex_output_sha256"):
            stripped.pop(field, None)
        stripped["invocation_response"].pop("raw_output_ref")
        if fake_marker:
            stripped["injected_transport"] = True
        stripped["saved_files"] = {sentinel.name: None}
        checkpoint.write_bytes(json.dumps(stripped).encode())
        for validate in (True, False):
            with pytest.raises(ControllerError, match="WAITING_HUMAN.*CISL output"):
                adapter._restore_cisl_pass_checkpoint(
                    owner,
                    worktree=tmp_path,
                    task_id="fixture",
                    pass_idx=1,
                    validate_only=validate,
                    expected_reservation_id="r-1",
                    expected_claim_id="d-1",
                )
            assert sentinel.read_bytes() == b"retained"
    checkpoint.write_bytes(json.dumps(original).encode())

    Path(outputs[0][0].raw_output_ref).write_bytes(b"drift")
    with pytest.raises(ControllerError, match="CISL output"):
        adapter._restore_cisl_pass_checkpoint(
            owner,
            worktree=tmp_path,
            task_id="fixture",
            pass_idx=0,
            validate_only=True,
            expected_reservation_id="r-0",
            expected_claim_id="d-0",
        )


def test_v142_codex_package_metadata(tmp_path, monkeypatch):
    import base64
    from types import SimpleNamespace

    from aipc.adapters import subscription_qualification as qualification
    from aipc.controller import plan_runner

    _synthetic_providers(monkeypatch)
    provider = plan_runner.qualify_all_subscription_runtimes().providers["codex"]
    version = qualification.CODEX_PINNED_SDK_VERSION
    model = "codex-subscription-default"
    name = "codex.exe" if os.name == "nt" else "codex"
    record = qualification.importlib.metadata.PackagePath(f"codex_cli_bin/bin/{name}")
    path = tmp_path / str(record)
    path.parent.mkdir(parents=True)
    path.write_bytes(b"offline fixture")
    path.chmod(0o755)
    digest = hashlib.sha256(path.read_bytes())
    record.hash = SimpleNamespace(
        mode="sha256", value=base64.urlsafe_b64encode(digest.digest()).decode().rstrip("=")
    )
    record.dist = SimpleNamespace(locate_file=lambda f: tmp_path / str(f))
    package = SimpleNamespace(version=version, files=[record])
    monkeypatch.setattr(qualification.importlib.metadata, "distribution", lambda _: package)
    report = provider.model_copy(
        update={
            "cli_executable": str(path),
            "cli_identity": (str(path), digest.hexdigest()),
            "sdk_version": version,
            "runtime_version": version,
        }
    )
    assert qualification.qualified_codex_worker(report, model) == (path, digest.hexdigest())
    package.version = "0.999.0"
    assert qualification.qualified_codex_worker(report, model) == (path, digest.hexdigest())
    mismatched = report.model_copy(update={"cli_identity": (str(path), "0" * 64)})
    assert qualification.qualified_codex_worker(mismatched, model) is None
    package.version = version
    package.files = []
    assert qualification.qualified_codex_worker(report, model) is None
    package.files = [record]
    path.write_bytes(b"drifted")
    assert qualification.qualified_codex_worker(report, model) is None


def _catalog_v142(tmp_path, monkeypatch, **options):
    path, repo, _ = _setup_fixture(
        tmp_path,
        external_identity=_EXTERNAL_IDENTITIES[1],
        max_attempts=2,
        multi_phase=True,
        monkeypatch=monkeypatch,
        **options,
    )
    _synthetic_providers(monkeypatch)
    return path, repo


def _race_recovery(path, role):
    import time

    from aipc.project.workspace_git_checkpoint import WorkspaceGitQuiescenceError

    _synthetic_providers(pytest.MonkeyPatch())
    started = path.with_suffix(".started")
    rejected = path.with_suffix(".rejected")

    def wait_for(flag):
        deadline = time.monotonic() + 75
        while not flag.exists():
            if time.monotonic() >= deadline:
                raise AssertionError(f"barrier timeout {flag}")
            time.sleep(0.05)

    async def stop_after_claim(task, config, env, model):
        assert role == "owner" and config.provider_id == "codex"
        started.touch(exist_ok=False)
        wait_for(rejected)
        raise RuntimeError("controlled stop after claim")

    if role == "contender":
        wait_for(started)
        with pytest.raises(WorkspaceGitQuiescenceError, match="exclusive controller lock"):
            run_approved_plan_lifecycle(path, worker_invoker=stop_after_claim)
        rejected.touch(exist_ok=False)
    else:
        from aipc.domain.errors import AgentError

        with pytest.raises(AgentError, match="Non-retryable operational execution failure"):
            run_approved_plan_lifecycle(path, worker_invoker=stop_after_claim)


def test_v142_two_process_recovery_single_claim(tmp_path, monkeypatch):
    import sys

    path, _ = _catalog_v142(tmp_path, monkeypatch)
    path, slot = _interrupt_owned(path, monkeypatch)
    revision = _recovery_revision(path, slot, monkeypatch)
    command = [
        sys.executable,
        "-B",
        "-m",
        "tools.sanitized_exec",
        sys.executable,
        "-B",
        "-c",
        "import runpy, sys\nfrom pathlib import Path\n"
        "runpy.run_path(sys.argv[1])['_race_recovery'](Path(sys.argv[2]),sys.argv[3])",
        str(Path(__file__).resolve()),
        str(revision),
    ]
    with (
        subprocess.Popen([*command, "contender"], stderr=subprocess.PIPE) as contender,
        subprocess.Popen([*command, "owner"], stderr=subprocess.PIPE) as owner,
    ):
        errors = [child.communicate(timeout=135)[1] for child in (contender, owner)]
        assert (owner.returncode, contender.returncode) == (0, 0), errors
    ledger = slot / "repair_budget_ledger.json"
    before = ledger.read_bytes()
    state = json.loads(before)
    assert state["milestone_worker_invocations_consumed"] == 2
    calls = [r for r in state["reservations"].values() if r["bucket"] == "RECOVERY_INVOCATION"]
    assert len(calls) == 1 and calls[0]["dispatch_claim_id"]
    attempts = json.loads((slot / "canonical_queue.json").read_bytes())["tasks"][0]["attempts"]
    assert [row["provider"] for row in attempts] == ["gemini-antigravity", "codex"]
    with pytest.raises(ControllerError):
        run_approved_plan_lifecycle(revision, worker_invoker=lambda *_: pytest.fail("duplicate"))
    assert ledger.read_bytes() == before


def test_v142_independent_recovery_counters(tmp_path, monkeypatch):
    from aipc.controller import plan_runner, repair_budget

    path, _ = _catalog_v142(tmp_path, monkeypatch)
    path, slot = _interrupt_owned(path, monkeypatch)
    revision = _recovery_revision(path, slot, monkeypatch)
    spec = json.loads(revision.read_bytes())
    grant = plan_runner.load_and_verify_milestone_authorization(
        MilestoneAuthorizationTrustContext.model_validate(spec["milestone_trust_context"])
    )
    policy = plan_runner.load_policy_trust_context(
        PolicyTrustContext.model_validate(spec["policy_trust_context"])
    )
    raw = slot / "repair_budget_ledger.json"
    before = raw.read_bytes()
    ledger = DurableRepairBudgetLedger(raw)
    incident = json.loads((slot / "interruption-01.json").read_bytes())
    project = partial(
        ledger._timeout_postimage, grant=grant, interruption=incident, policy=policy, settled=False
    )
    # Positive control on the same interrupted operation. Never replace the persisted ledger.
    state = repair_budget.RepairBudgetLedgerState.model_validate_json(before)
    assert project(state).milestone_worker_invocations_consumed == 1
    for cap in ("root", "global", "aggregate"):
        data = json.loads(before)
        root = data["registered_roots"][spec["task_id"]]
        assert (
            min(
                root["worker_invocations_limit"],
                data["milestone_worker_invocations_limit"],
                data["global_worker_invocations_limit"],
            )
            > 1
        )
        if cap == "root":
            root.update(
                base_limit=0,
                effective_limit=0,
                max_inner_corrections_per_outer_attempt=0,
                worker_invocations_limit=1,
            )
        elif cap == "global":
            data["global_worker_invocations_consumed"] = data["global_worker_invocations_limit"]
        else:
            data["milestone_worker_invocations_limit"] = 1
        data["state_digest"] = None
        bounded = repair_budget._with_digest(
            repair_budget.RepairBudgetLedgerState.model_validate(data)
        )
        with pytest.raises(RepairBudgetError, match="retained charge conflict"):
            project(bounded)
        assert raw.read_bytes() == before


def test_v142_attempt_exhausted_without_other_exhaustion(tmp_path, monkeypatch):
    path, _ = _catalog_v142(tmp_path, monkeypatch, attempt_cap=1)
    path, slot = _interrupt_owned(path, monkeypatch)
    revision = _recovery_revision(path, slot, monkeypatch)
    ledger = slot / "repair_budget_ledger.json"
    before = ledger.read_bytes()
    with pytest.raises(ControllerError, match="attempt budget conflict"):
        run_approved_plan_lifecycle(
            revision, worker_invoker=lambda *_: pytest.fail("extra attempt")
        )
    assert before == ledger.read_bytes()


@pytest.mark.parametrize(
    "limits",
    [{"independent_task_reviews": 1}, {"automatic_outer_repairs": 0}, {"cisl_corrections": 0}],
)
def test_v142_independent_role_admission(tmp_path, monkeypatch, limits):
    # Native admission bounds every planned attempt before even the initial call.
    if "cisl_corrections" not in limits:
        with pytest.raises(ControllerError, match="External Queue differs from signed plan"):
            _catalog_v142(tmp_path, monkeypatch, test_limits=limits)
        assert not list(tmp_path.rglob("canonical_queue.json"))
        return
    path, _ = _catalog_v142(tmp_path, monkeypatch, test_limits=limits)
    spec = json.loads(path.read_bytes())
    spec.update(timeout_policy="v1.4.2")
    if "cisl_corrections" in limits:
        spec.update(max_inner_correction_passes=1)
    _pin_v142(path, spec, monkeypatch)
    with pytest.raises(ControllerError, match="signed limits"):
        run_approved_plan_lifecycle(path, worker_invoker=lambda *_: pytest.fail("over budget"))
    auth = spec["milestone_trust_context"]
    slot = Path(auth["trusted_external_root"]) / "runtime/state/phases" / auth["required_phase_id"]
    assert not json.loads((slot / "repair_budget_ledger.json").read_bytes())["reservations"]


@pytest.mark.parametrize(
    "target,exhausted",
    [("gemini-antigravity", False), ("gemini-antigravity", True), ("codex", False)],
)
def test_v142_bound_target_recovery(tmp_path, monkeypatch, target, exhausted):
    import asyncio

    from aipc.adapters import subscription_qualification as qualification
    from aipc.adapters import subscription_worker as worker
    from aipc.controller import plan_runner
    from aipc.review import subscription_reviewer_gate as gate
    from aipc.review.llm.models import LLMReviewerConfig

    path, repo = _catalog_v142(tmp_path, monkeypatch)
    providers = plan_runner.qualify_all_subscription_runtimes().providers
    models = {
        "codex": "codex-subscription-default",
        "gemini-antigravity": "gemini-4-hydrogen-medium",
    }
    origin = next(name for name in models if name != target)
    spec = json.loads(path.read_bytes())
    spec.update(worker_provider=origin, worker_model=models[origin])
    _pin_v142(path, spec, monkeypatch)
    path, slot = _interrupt_owned(path, monkeypatch, report=providers[origin])
    route = dict(
        worker_provider=target,
        worker_model=models[target],
        reviewer_provider=origin,
        reviewer_model=models[origin],
    )
    revision = _recovery_revision(path, slot, monkeypatch, changes=route)
    _pin_v142(revision, {**json.loads(revision.read_bytes()), **route}, monkeypatch)
    exe = tmp_path / "offline.exe"
    exe.touch()
    exe.chmod(0o755)
    monkeypatch.setattr(worker, "find_agy_executable", lambda: exe)
    monkeypatch.setattr(
        qualification, "_codex_package_binding", lambda: (exe, hashlib.sha256(b"").hexdigest())
    )
    metadata = {
        "cli_executable": str(exe),
        "cli_identity": (str(exe), hashlib.sha256(b"").hexdigest()),
    }
    if target == "codex":
        metadata.update(
            sdk_version=qualification.CODEX_PINNED_SDK_VERSION,
            runtime_version=qualification.CODEX_PINNED_SDK_VERSION,
        )
    if exhausted:
        metadata.update(model_eligibility={models[target]: "QUOTA_EXHAUSTED"})
    providers[target] = providers[target].model_copy(update=metadata)
    launches, deadlines = [], []

    async def offline(task, config, env, model, argv, ev_dir, *, codex=False):
        launches.append((config.provider_id, model))
        assert Path(argv[0]) == exe and task.timeout_seconds == 1800
        assert codex == (target == "codex")
        if not codex:
            assert argv[argv.index("--print-timeout") + 1] == "1800s"
        assert (repo / "src/app.py").read_bytes() == b"# pending\n"
        _write_lf(
            repo / "src/app.py",
            "def add(a, b):\n    return a+b\n\ndef multiply(a, b):\n    return a*b\n",
        )
        raw = ev_dir / ("codex-offline.jsonl" if codex else "agy-offline.json")
        _write_lf(raw, json.dumps({"model": model}) + "\n")
        return WorkerInvocationResponse(
            session_id="sess-recovered",
            model_used=model,
            summary="Added multiply helper.",
            raw_output_ref=str(raw),
        )

    monkeypatch.setattr(worker, "_owned_worker_cli", offline)
    ledger = slot / "repair_budget_ledger.json"
    if exhausted:
        before = ledger.read_bytes()
        with pytest.raises(ControllerError, match="Unqualified Antigravity"):
            run_approved_plan_lifecycle(revision)
        assert not launches and ledger.read_bytes() == before
        assert not (slot / "timeout-recovery/operations/recover-01.json").exists()
        return

    def verify(*args, **kwargs):
        return ContainerSnapshotVerificationReceipt(
            container_image=kwargs["container_image"],
            container_runtime="docker",
            commands_executed=tuple(args[1]),
            exit_codes=(0,),
            passed=True,
            log_text="2 passed in 0.05s\n",
            tests_summary=DomainTestSummary(total=2, passed=2, failed=0, skipped=0),
            host_git_diff_check_passed=True,
            host_git_diff_output="",
            pre_snapshot_hashes={},
            post_snapshot_hashes={},
            snapshot_immutable=True,
        )

    real_wait = asyncio.wait_for

    async def observed_wait(fut, timeout):
        if getattr(fut, "__qualname__", "").endswith("Reviewer.review"):
            deadlines.append(timeout)
        return await real_wait(fut, timeout=timeout)

    monkeypatch.setattr(asyncio, "wait_for", observed_wait)
    cli = []

    class Reviewer:
        def __init__(self, config):
            self.cfg = config

        async def review(self, request):
            config = self.cfg.llm_config
            assert config.model == models[origin] and config.timeout_seconds == 1800
            if origin == "gemini-antigravity":

                async def probe(argv, cwd, env, stdin, timeout):
                    cli.append((argv[argv.index("--print-timeout") + 1], timeout))
                    return 0, json.dumps({"event": "result", "result": {"response": "ok"}}), ""

                runner = gate._build_agy_cli_runner(
                    self.cfg, subprocess_exec=probe, agy_executable=exe
                )
                await runner(request, {}, "offline")
            payload = dict(
                request_id=request.request_id,
                verdict="PASS",
                risks=[],
                blocker=None,
                criteria=[
                    dict(
                        criterion_id="ac-01",
                        status="PASS",
                        reason="Verified multiply.",
                        evidence_ids=["test_log"],
                        required_fix=None,
                    )
                ],
            )
            return LLMReviewRawResult(
                request_id=request.request_id,
                provider=config.provider,
                response_id="resp-offline",
                model=config.model,
                status="completed",
                payload=json.dumps(payload),
                usage={},
            )

    result = run_approved_plan_lifecycle(
        revision,
        cisl_verifier=verify,
        reviewer_transport_factory=lambda *args, **kw: Reviewer(args[1]),
    )
    assert result["gate_outcome"] == "PASS", result.get("terminal_blocker")
    assert launches == [(target, models[target])] and deadlines == [1800]
    if target == "codex":
        assert cli == [("1800s", 1800)]
    assert all(result[k] == v for k, v in route.items())
    attempts = json.loads((slot / "canonical_queue.json").read_bytes())["tasks"][0]["attempts"]
    assert [a["provider"] for a in attempts] == [origin, target]
    assert attempts[0]["dispatch_stage"] == "INTERRUPTED" and attempts[1]["gate_verdict"] == "PASS"
    assert json.loads(ledger.read_bytes())["milestone_worker_invocations_consumed"] == 2
    with pytest.raises(ValueError):
        LLMReviewerConfig(reviewer_id="review", provider="codex", model="m", timeout_seconds=1800)


@pytest.mark.parametrize("fault", ["internal", "pin", "scope", "expiry", "legacy", "oversize"])
def test_v142_version_is_not_authority(tmp_path, monkeypatch, fault):
    if fault == "internal":
        path, _, _ = _setup_fixture(tmp_path)
    else:
        path, _ = _catalog_v142(tmp_path, monkeypatch)
    spec = json.loads(path.read_bytes())
    auth = spec["milestone_trust_context"]
    spec.update(timeout_policy="v1.4.2")
    if fault == "scope":
        spec["task_id"] = "outside-the-plan"
    if fault == "legacy":
        del spec["timeout_policy"]
        spec.update(timeout_seconds=1201)
    if fault == "oversize":
        spec.update(reviewer_timeout_seconds=1801)
    if fault == "expiry":
        record_path = Path(auth["record_path"])
        record = json.loads(record_path.read_bytes())
        record["expires_at"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
        signed = sign_approval_record_hmac(record, Path(auth["hmac_key_path"]))
        digest = hashlib.sha256(_write_lf(record_path, json.dumps(signed) + "\n")).hexdigest()
        _write_lf(Path(f"{record_path}.sha256"), f"{digest}  {record_path.name}\n")
        auth["expected_record_sha256"] = digest
        spec["policy_trust_context"]["milestone_trust_context"] = auth
    _pin_v142(path, spec, monkeypatch)
    if fault == "pin":
        path.write_bytes(path.read_bytes() + b"\n")
    files = [
        p
        for name in ("canonical_queue.json", "repair_budget_ledger.json")
        for p in tmp_path.rglob(name)
    ]
    before = [p.read_bytes() for p in files]
    with pytest.raises((ControllerError, MilestoneAuthorizationError)) as refusal:
        run_approved_plan_lifecycle(path, worker_invoker=lambda *_: pytest.fail("unauthorized"))
    expected = {
        "internal": "authenticated external",
        "pin": "independent Controller pin",
        "legacy": "Legacy Reviewer",
        "expiry": "expired",
        "oversize": "operational timeout",
    }
    if fault in expected:
        assert expected[fault] in str(refusal.value)
    assert len(files) >= 2 and before == [p.read_bytes() for p in files]


def test_v142_qualified_executable_cannot_be_replaced(tmp_path, monkeypatch):
    import asyncio

    from aipc.adapters import subscription_worker as worker
    from aipc.controller.errors import ProviderInterruption

    exe = tmp_path / "offline.exe"
    exe.touch()
    exe.chmod(0o755)
    monkeypatch.setattr(worker, "find_agy_executable", lambda: exe)
    report = _make_fake_qual_report().model_copy(update={"cli_executable": str(exe)})
    model = "gemini-4-hydrogen-medium"
    invoke = worker.bind_subscription_worker("gemini-antigravity", model, report)
    exe.write_bytes(b"replacement")
    with pytest.raises(ProviderInterruption):
        asyncio.run(invoke(None, None, {}, model))
    with pytest.raises(ControllerError, match="Unsupported"):
        worker.bind_subscription_worker("unknown", model, report)


def _unexpected_qualification(**kwargs):
    pytest.fail("completion must not probe or launch a provider")


def test_v142_m04_reject_fresh_model_mismatch(tmp_path, monkeypatch):
    path, _ = _catalog_v142(tmp_path, monkeypatch)
    spec = json.loads(path.read_bytes())
    spec.update(timeout_policy="v1.4.2")
    _pin_v142(path, spec, monkeypatch)
    calls = []
    raw = tmp_path / "reported.json"

    async def mismatch(task, config, env, model):
        calls.append(model)
        _write_lf(raw, '{"model":"unexpected"}\n')
        return WorkerInvocationResponse(
            session_id="wrong-session", model_used="unexpected", raw_output_ref=str(raw)
        )

    with pytest.raises(ControllerError, match="Worker model"):
        run_approved_plan_lifecycle(
            path, worker_invoker=mismatch, cisl_verifier=lambda *_a, **_k: pytest.fail("CISL")
        )
    assert calls == ["gemini-4-hydrogen-medium"] and raw.read_bytes() == b'{"model":"unexpected"}\n'
    auth = spec["milestone_trust_context"]
    slot = Path(auth["trusted_external_root"]) / "runtime/state/phases" / auth["required_phase_id"]
    ledger = json.loads((slot / "repair_budget_ledger.json").read_bytes())
    assert ledger["milestone_worker_invocations_consumed"] == 1
    assert {r["status"] for r in ledger["reservations"].values()} == {"RESERVED", "INTERRUPTED"}
    attempts = json.loads((slot / "canonical_queue.json").read_bytes())["tasks"][0]["attempts"]
    assert len(attempts) == 1 and not attempts[0]["worker_receipt_sha256"]
    assert not list(tmp_path.rglob("cisl_pass_00_checkpoint.json"))


@pytest.mark.parametrize("provider", ["codex", "gemini-antigravity"])
@pytest.mark.parametrize("fault", ["reported", "raw", "missing", "conflict"])
def test_v142_m04_checkpoint_model(tmp_path, provider, fault):
    from functools import partial
    from types import SimpleNamespace

    from aipc.adapters import subscription_worker as worker

    folder = tmp_path / "task"
    folder.mkdir()
    codex = provider == "codex"
    model = "gpt-5-codex" if codex else "gemini-4-hydrogen-medium"
    raw = folder / ("codex-output.jsonl" if codex else "agy-output.json")
    frames = [{"model": model}]
    if fault == "missing":
        frames = [{}]
    if fault == "raw":
        frames = [{"model": "other"}]
    if fault == "conflict":
        frames.insert(0, {"model": "other"})
    raw.write_bytes(("\n".join(map(json.dumps, frames)) + "\n").encode())
    expected = raw.read_bytes()
    config = SimpleNamespace(
        evidence_output_dir=str(tmp_path), provider_id=provider, model_requested=model
    )
    native = worker.invoke_codex_cli_worker if codex else worker.invoke_antigravity_cli_worker
    owner = SimpleNamespace(_config=config, _worker_invoker=native)
    response = WorkerInvocationResponse(
        session_id="restored",
        raw_output_ref=str(raw),
        model_used="other" if fault == "reported" else model,
    )
    payload = dict(
        invocation_response=response.model_dump(),
        output_provider=provider,
        output_ref=str(raw),
        output_sha256=hashlib.sha256(expected).hexdigest(),
        pass_index=0,
        outer_attempt=1,
        reservation_id="rid",
        dispatch_claim_id="claim",
        saved_files={"src/app.py": "YQ=="},
    )
    checkpoint = folder / "cisl_pass_00_checkpoint.json"
    _write_lf(checkpoint, json.dumps(payload))
    restore = partial(
        worker.AntigravitySubscriptionWorkerAutomation._restore_cisl_pass_checkpoint,
        owner,
        worktree=tmp_path,
        task_id="task",
        pass_idx=0,
        expected_outer_attempt=1,
        expected_reservation_id="rid",
        expected_claim_id="claim",
    )
    for validate_only in (True, False):
        with pytest.raises(ControllerError, match="Worker model"):
            restore(validate_only=validate_only)
        assert raw.read_bytes() == expected and not (tmp_path / "src/app.py").exists()


@pytest.mark.parametrize("seconds", [1, 29, 30, 1800])
def test_v142_m04_worker_deadline(tmp_path, monkeypatch, seconds):
    import asyncio
    from types import SimpleNamespace

    from aipc.adapters import subscription_worker as worker
    from aipc.controller.plan_runner import operational_timeouts

    exe = tmp_path / "offline.exe"
    exe.touch()
    exe.chmod(0o755)
    monkeypatch.setattr(worker, "find_agy_executable", lambda: exe)
    report = _make_fake_qual_report().model_copy(update={"cli_executable": str(exe)})
    model = "gemini-4-hydrogen-medium"
    invoke = worker.bind_subscription_worker("gemini-antigravity", model, report)
    approved, _ = operational_timeouts(
        dict(timeout_policy="v1.4.2", worker_timeout_seconds=seconds)
    )
    task = SimpleNamespace(task_id="short", timeout_seconds=approved, prompt="offline")
    cfg = SimpleNamespace(evidence_output_dir=str(tmp_path), reasoning_effort=None)
    observed = []
    real = asyncio.wait_for

    async def watch(future, timeout):
        observed.append(timeout)
        return await real(future, timeout)

    async def capture(task, config, env, resolved, argv, folder):
        observed.append(argv[argv.index("--print-timeout") + 1])
        return WorkerInvocationResponse(session_id="fresh", model_used=resolved)

    monkeypatch.setattr(asyncio, "wait_for", watch)
    monkeypatch.setattr(worker, "_owned_worker_cli", capture)
    owner = SimpleNamespace(_worker_invoker=invoke, _config=cfg, _active_tasks={}, _identity=None)
    asyncio.run(
        worker.AntigravitySubscriptionWorkerAutomation._invoke_worker_with_guards(
            owner,
            task=task,
            worktree=tmp_path,
            sanitized_env={},
            resolved_model=model,
            pre_changes=[],
            pre_snap={},
            base_sha="a" * 40,
        )
    )
    assert observed == [seconds, f"{seconds}s"]


@pytest.mark.parametrize("provider", ["codex", "gemini-antigravity"])
def test_v142_m04_default_reviewer_binding(tmp_path, monkeypatch, provider):
    import asyncio
    from types import SimpleNamespace

    from aipc.adapters import subscription_qualification as qualification
    from aipc.controller import plan_runner
    from aipc.review import subscription_reviewer_gate as gate
    from aipc.review.llm.errors import LLMReviewError

    _synthetic_providers(monkeypatch)
    original = plan_runner.qualify_all_subscription_runtimes().providers[provider]
    exe = tmp_path / "qualified.exe"
    other = tmp_path / "other.exe"
    for item in (exe, other):
        item.write_bytes(b"qualified")
        item.chmod(0o755)
    codex = provider == "codex"
    identity = qualification._cli_identity(exe)
    assert identity == (str(exe), hashlib.sha256(exe.read_bytes()).hexdigest())
    report = original.model_copy(update={"cli_executable": str(exe), "cli_identity": identity})
    with pytest.raises(LLMReviewError):
        gate.qualified_reviewer_transport_factory(
            report.model_copy(update={"cli_executable": str(other)})
        )
    factory = gate.qualified_reviewer_transport_factory(report)
    binding = SimpleNamespace(
        provider_id=report.provider_id,
        provider_family=report.provider_family,
        model_id=report.supported_model_ids[0],
        auth_mode=report.auth_mode,
    )
    config = gate.SubscriptionReviewerConfig(
        llm_config=gate.LLMReviewerConfig(
            reviewer_id="offline", provider="codex" if codex else "gemini", model=binding.model_id
        ),
        expected_candidate_sha="a" * 40,
        auth_mode=report.auth_mode,
        candidate_workspace=str(tmp_path),
    )
    transport = factory(binding, config)
    argv_seen = []

    async def capture(*argv, **kwargs):
        argv_seen.append(argv)
        raise RuntimeError("offline launch boundary")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", capture)
    monkeypatch.setattr(gate, "_assemble_defensive_reviewer_prompt", lambda _: "offline")
    monkeypatch.setattr(gate, "_reviewer_proposal_schema", lambda _: {})
    monkeypatch.setattr(gate.shutil, "which", lambda *_a, **_k: str(other))
    monkeypatch.setattr("aipc.adapters.gemini.doctor.find_agy_executable", lambda: other)
    with pytest.raises(RuntimeError, match="offline launch boundary"):
        asyncio.run(transport._runner(None, {}, "fresh"))
    assert argv_seen[0][0] == str(exe)
    if codex:
        assert {"read-only", "--ephemeral", "--json"} <= set(argv_seen[0])
    else:
        assert {"plan", "--sandbox", "--disable-slash-commands"} <= set(argv_seen[0])
    exe.write_bytes(b"untrusted")
    with pytest.raises(LLMReviewError):
        asyncio.run(transport._runner(None, {}, "fresh"))
    exe.unlink()
    with pytest.raises(LLMReviewError):
        asyncio.run(transport._runner(None, {}, "fresh"))
    assert len(argv_seen) == 1


@pytest.mark.parametrize("codex", [False, True])
def test_v142_m04_qualification_seals_reviewer_path_and_bytes(tmp_path, monkeypatch, codex):
    from types import SimpleNamespace

    from aipc.adapters import subscription_qualification as qualification
    from aipc.review import subscription_reviewer_gate as gate
    from aipc.review.llm.errors import LLMReviewError

    exe = tmp_path / "fixture.exe"
    exe.write_bytes(b"approved")
    exe.chmod(0o755)
    digest = hashlib.sha256(exe.read_bytes()).hexdigest()
    if codex:
        version = qualification.CODEX_PINNED_SDK_VERSION
        monkeypatch.setattr(qualification, "_codex_package_binding", lambda: (exe, digest))
        monkeypatch.setattr(
            qualification, "_probe_codex_sdk_and_bundled_binary", lambda: (True, version, str(exe))
        )
        report = qualification.qualify_codex_subscription_runtime(
            runtime_version_override=version, auth_present_override=True
        )
    else:
        probe = SimpleNamespace(
            cli_compatible=True, effective_security_verified=True, version="1.5.20"
        )
        report = qualification.qualify_antigravity_subscription_runtime(
            executable=exe, qualification_override=probe, oauth_present_override=True
        )
    assert report.available and report.cli_identity == (str(exe), digest)
    assert callable(gate.qualified_reviewer_transport_factory(report))
    exe.write_bytes(b"replaced")
    with pytest.raises(LLMReviewError):
        gate.qualified_reviewer_transport_factory(report)


@pytest.mark.parametrize("codex", [False, True])
@pytest.mark.parametrize("reported", [None, "different", "approved"])
def test_v142_m04_native_model_provenance(tmp_path, codex, reported):
    import asyncio
    import sys
    from types import SimpleNamespace

    from aipc.adapters import subscription_worker as worker

    frames = (
        [dict(type="thread.started", thread_id="fresh"), dict(type="turn.completed")]
        if codex
        else [dict(status="SUCCESS", conversation_id="fresh")]
    )
    if reported is not None:
        frames[0]["model"] = reported
    raw = ("\n".join(map(json.dumps, frames)) + "\n").encode()
    argv = [sys.executable, "-B", "-c", f"import sys; sys.stdout.buffer.write({raw!r})"]
    task = SimpleNamespace(prompt="fixture", timeout_seconds=29)
    config = SimpleNamespace(candidate_worktree=str(tmp_path))
    result = asyncio.run(
        worker._owned_worker_cli(
            task, config, dict(os.environ), "approved", argv, tmp_path, codex=codex
        )
    )
    assert Path(result.raw_output_ref).read_bytes() == raw
    assert result.model_used == (reported if reported else "UNVERIFIED")
    if reported == "approved":
        worker._check_worker_model(result, "approved", raw=raw)
    else:
        with pytest.raises(ControllerError, match="Worker model"):
            worker._check_worker_model(result, "approved", raw=raw)


def _v142a_rule(path, **changes):
    values = dict(
        assurance="SELECTOR_BOUND",
        provider="codex",
        version="0.160.0",
        model="gpt-5.3-codex",
        executable=str(path),
        sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
        deadline=600,
    )
    return values | changes


def _v142a_events():
    return [
        {"type": "thread.started", "thread_id": "00000000-0000-4000-8000-000000000001"},
        {"type": "turn.started"},
        {"type": "item.completed", "item": {"type": "agent_message", "id": "x", "text": "ok"}},
        {
            "type": "turn.completed",
            "usage": dict(
                input_tokens=2,
                cached_input_tokens=0,
                reasoning_output_tokens=0,
                output_tokens=1,
            ),
        },
    ]


@pytest.mark.parametrize(
    "fault",
    [
        "missing",
        "strict",
        "present",
        "wrong",
        "null",
        "conflict",
        "default",
        "alias",
        "version",
        "provider",
        "literal",
        "missing-session",
        "duplicate",
        "post",
        "no-turn",
        "mixed",
        "failed",
        "truncated",
        "wrong-session",
        "unknown-mode",
        "bad-usage",
        "bad-item",
        "extra-message",
        "item-model",
    ],
)
def test_v142a_policy_contract(tmp_path, fault):
    from aipc.provider_identity import RoleIdentity

    exe = tmp_path / "cli"
    exe.write_bytes(b"fixture")
    exe.chmod(0o755)
    rule = _v142a_rule(exe)
    frames = _v142a_events()
    if fault in ("default", "alias", "unknown-mode"):
        key, value = {
            "default": ("model", "codex-subscription-default"),
            "alias": ("model", "latest"),
            "unknown-mode": ("assurance", "AUTO"),
        }[fault]
        with pytest.raises(ValueError):
            RoleIdentity.model_validate(rule | {key: value})
        return
    if fault in ("version", "provider"):
        override = (
            {"version": "0.159.0"} if fault == "version" else {"provider": "gemini-antigravity"}
        )
        obj = RoleIdentity.model_validate(rule | override)
        is_codex = obj.provider == "codex"
        matching = ProviderRuntimeQualificationReport(
            provider_id=obj.provider,
            provider_family="openai_codex" if is_codex else "google_antigravity",
            operating_profile="subscription_only",
            auth_mode="codex_subscription" if is_codex else "antigravity_subscription",
            eligibility_state="QUALIFIED",
            available=True,
            cli_executable=obj.executable,
            cli_identity=(obj.executable, obj.sha256),
            runtime_version=obj.version,
            sdk_version=obj.version if is_codex else None,
            subscription_auth_present=True,
            supported_model_ids=(obj.model,),
            model_eligibility={obj.model: "QUALIFIED"},
            account_independent_metadata=(
                {"runtime_source": "trusted_native_npm", "secret_read_performed": False}
                if is_codex
                else {"secret_read_performed": False}
            ),
            surfaces=SurfaceCapabilitySummary(
                desktop_ui_present=False,
                desktop_ui_callable_headlessly=False,
                cli_headless_present=True,
                sdk_present=is_codex,
                headless_worker_supported=True,
                headless_reviewer_supported=True,
                headless_planner_supported=True,
            ),
            sandbox_constraints=SandboxConstraintSummary(
                os_kernel_sandbox_verified=is_codex,
                workspace_isolation_mode=(
                    "codex_sdk_workspace_write_or_read_only"
                    if is_codex
                    else "filesystem_only_deny_rules"
                ),
                allowed_modes=("read_only", "workspace_write")
                if is_codex
                else ("plan", "accept-edits"),
                shell_execution="SANDBOXED" if is_codex else "BLOCKED",
                git_execution="SANDBOXED" if is_codex else "BLOCKED",
                network_access="BLOCKED",
            ),
            capability_evidence={"filesystem_read": "AVAILABLE"},
            role_eligibility={
                "planner": "QUALIFIED",
                "worker": "QUALIFIED",
                "reviewer": "QUALIFIED",
            },
        )
        obj.require_runtime(matching, obj.provider, obj.model, obj.deadline, role="worker")
        if fault == "version":
            mismatched = matching.model_copy(update={"runtime_version": "0.160.0"})
            with pytest.raises(ControllerError):
                obj.require_runtime(
                    mismatched, obj.provider, obj.model, obj.deadline, role="worker"
                )
        else:
            mismatched = matching.model_copy(
                update={
                    "provider_id": "codex",
                    "provider_family": "openai_codex",
                    "auth_mode": "codex_subscription",
                }
            )
            with pytest.raises(ControllerError):
                obj.require_runtime(mismatched, "codex", obj.model, obj.deadline, role="worker")
        return
    if fault == "strict":
        rule["assurance"] = "STRICT"
    obj = RoleIdentity.model_validate(rule)
    if fault == "bad-usage":
        frames[-1]["usage"]["input_tokens"] = True
    if fault == "bad-item":
        frames[2]["item"] = {}
    if fault == "item-model":
        frames[2]["item"]["model"] = "other"
    if fault == "extra-message":
        frames.insert(2, frames[2])
    if fault in ("present", "conflict"):
        frames[0]["model"] = obj.model
    if fault in ("wrong", "conflict"):
        frames[1]["model"] = "other"
    if fault == "literal":
        frames[1]["model"] = "UNVERIFIED"
    if fault == "null":
        frames[0]["model"] = None
    if fault == "missing-session":
        frames[0].pop("thread_id")
    if fault == "wrong-session":
        frames[0]["thread_id"] = "synthetic"
    if fault == "duplicate":
        frames.insert(1, frames[0])
    if fault == "post":
        frames.append(frames[-1])
    if fault == "no-turn":
        frames.pop(1)
    if fault == "mixed":
        frames.insert(2, {"status": "SUCCESS"})
    if fault == "failed":
        frames.insert(2, {"type": "turn.failed"})
    if fault == "truncated":
        frames.pop()
    if fault in ("missing", "present"):
        assert obj.inspect_response(frames, "worker") == (
            frames[0]["thread_id"],
            "UNVERIFIED" if fault == "missing" else obj.model,
        )
    else:
        with pytest.raises(ValueError):
            obj.inspect_response(frames, "worker")


def _v142a_signed(tmp_path, monkeypatch, *, reviewer="codex", assurance="SELECTOR_BOUND"):
    from aipc.adapters import subscription_qualification as qual
    from aipc.controller import plan_runner

    exe = tmp_path / "codex.exe"
    agy = tmp_path / "agy.exe"
    for binary in (exe, agy):
        binary.write_bytes(binary.name.encode())
        binary.chmod(0o755)
    _synthetic_providers(monkeypatch)
    providers = plan_runner.qualify_all_subscription_runtimes().providers
    worker = _v142a_rule(exe, assurance=assurance)
    other = _v142a_rule(
        agy,
        assurance="STRICT",
        provider="gemini-antigravity",
        model="gemini-4-hydrogen-medium",
        version="1.5.30",
    )
    review = other if reviewer != "codex" else worker
    for rule in (worker, other):
        provider = rule["provider"]
        providers[provider] = providers[provider].model_copy(
            update=dict(
                runtime_version=rule["version"],
                sdk_version=rule["version"] if provider == "codex" else None,
                cli_executable=rule["executable"],
                cli_identity=(rule["executable"], rule["sha256"]),
                model_eligibility={rule["model"]: "QUALIFIED"},
                supported_model_ids=(rule["model"],),
            )
        )
    monkeypatch.setattr(qual, "_codex_package_binding", lambda: (exe, worker["sha256"]))
    policy = dict(version="native-cli-v1", worker=worker, reviewer=review)
    path, repo, plan = _setup_fixture(
        tmp_path,
        external_identity=_EXTERNAL_IDENTITIES[1],
        monkeypatch=monkeypatch,
        identity_policy=None if assurance == "legacy" else policy,
    )
    spec = json.loads(path.read_bytes())
    spec.update(
        worker_model=worker["model"],
        worker_provider=worker["provider"],
        reviewer_provider=reviewer,
        reviewer_model=review["model"],
        timeout_seconds=600,
    )
    _pin_v142(path, spec, monkeypatch)
    return path, repo, plan, policy


@pytest.mark.parametrize(
    "fault", ["plan", "selector", "spec", "default", "reviewer", "deadline", "digest", "injection"]
)
def test_v142a_signed_before_spend(tmp_path, monkeypatch, fault):
    import asyncio

    from aipc.controller.milestone_authorization import MilestoneAuthorizationError

    path, repo, plan, policy = _v142a_signed(tmp_path, monkeypatch)
    spec = json.loads(path.read_bytes())
    kw = {}
    if fault == "plan":
        plan.write_bytes(plan.read_bytes().replace(b"SELECTOR_BOUND", b"STRICT"))
    if fault == "selector":
        spec["worker_model"] = "gpt-5-codex"
    if fault == "spec":
        spec["identity_policy"] = policy
    if fault == "default":
        spec.pop("worker_model")
    if fault == "reviewer":
        spec["reviewer_model"] = "codex-subscription-default"
    if fault == "deadline":
        spec["timeout_seconds"] = 599
    if fault == "digest":
        Path(policy["worker"]["executable"]).write_bytes(b"replaced")
    if fault == "injection":
        kw["worker_invoker"] = object()
    _pin_v142(path, spec, monkeypatch)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", lambda *a, **k: pytest.fail("dispatch"))
    with pytest.raises((ControllerError, MilestoneAuthorizationError)):
        run_approved_plan_lifecycle(path, **kw)
    assert not list(repo.rglob("worker_receipt.json"))
    for ledger in tmp_path.rglob("repair_budget_ledger.json"):
        assert json.loads(ledger.read_bytes())["milestone_worker_invocations_consumed"] == 0


def _v142a_verify(*args, **kwargs):
    return ContainerSnapshotVerificationReceipt(
        container_image=kwargs["container_image"],
        container_runtime="docker",
        commands_executed=tuple(kwargs.get("commands", ("python3 -m pytest -q",))),
        exit_codes=(0,),
        passed=True,
        log_text="2 passed in 0.05s\n",
        tests_summary=DomainTestSummary(total=2, passed=2, failed=0, skipped=0),
        host_git_diff_check_passed=True,
        host_git_diff_output="",
        pre_snapshot_hashes={},
        post_snapshot_hashes={},
        snapshot_immutable=True,
    )


@pytest.mark.parametrize(
    "fault",
    [
        "ok",
        "agy",
        "strict",
        "wrong",
        "review-wrong",
        "review-missing",
        "legacy-codex-ok",
        "legacy-codex-missing",
        "legacy-codex-wrong",
        "legacy-codex-conflict",
        "legacy-agy-ok",
        "legacy-agy-missing",
        "legacy-agy-wrong",
        "legacy-agy-conflict",
        "legacy-agy-two-results",
        "legacy-agy-unrelated",
        "legacy-agy-session",
        "legacy-codex-two-turns",
        "legacy-codex-extra-message",
        "legacy-codex-session",
        "legacy-codex-worker-conflict",
        "signed-nested",
        "multi-pass",
        "multi-reused",
    ],
)
def test_v142a_native_policy(tmp_path, monkeypatch, fault):
    import asyncio
    import sys

    from aipc.review import subscription_reviewer_gate as gate

    legacy = fault.startswith("legacy-")
    multi = fault.startswith("multi-")
    agy = fault in ("agy", "review-missing") or "-agy-" in fault
    path, repo, _, policy = _v142a_signed(
        tmp_path,
        monkeypatch,
        reviewer="gemini-antigravity" if agy else "codex",
        assurance="legacy" if legacy else "STRICT" if fault == "strict" else "SELECTOR_BOUND",
    )
    calls = []
    request_ids = []
    real_exec = asyncio.create_subprocess_exec
    assemble = gate._assemble_defensive_reviewer_prompt

    def prompt(req):
        request_ids.append(req.request_id)
        return assemble(req)

    monkeypatch.setattr(gate, "_assemble_defensive_reviewer_prompt", prompt)

    async def fixture(*argv, **kwargs):
        role = "worker" if not calls or (multi and len(calls) == 1) else "reviewer"
        calls.append(role)
        rule = policy[role]
        assert len(calls) <= 2 + int(multi) and argv[0] == rule["executable"]
        flag = "--model" if rule["provider"] != "codex" else "-m"
        assert argv[argv.index(flag) + 1] == rule["model"]
        if flag == "-m":
            assert ("--ignore-user-config" in argv) == (not legacy)
        frames = _v142a_events()
        if role == "worker":
            _write_lf(repo / "src/app.py", "def add(a, b):\n    return a + b\n")
            if legacy:
                frames[0]["model"] = rule["model"]
            if fault.endswith("-worker-conflict"):
                frames[2]["item"]["model"] = "other"
            if fault == "signed-nested":
                frames[2]["item"]["model"] = rule["model"]
            if multi and len(calls) == 1:
                _write_lf(repo / "src/app.py", "def add(a, b):\n    return b\n")
            if multi and len(calls) == 2:
                frames[0]["thread_id"] = "00000000-0000-4000-8000-000000000003"
            if fault == "wrong":
                frames[0]["model"] = "gpt-5-codex"
        else:
            answer = json.dumps(
                dict(
                    request_id=request_ids[-1],
                    verdict="PASS",
                    criteria=[
                        dict(
                            criterion_id="ac-01",
                            status="PASS",
                            reason="Verified fixture.",
                            evidence_ids=["test_log"],
                            required_fix=None,
                        )
                    ],
                    risks=[],
                    blocker=None,
                )
            )
            frames[0]["thread_id"] = "00000000-0000-4000-8000-000000000002"
            if fault == "multi-reused":
                frames[0]["thread_id"] = _v142a_events()[0]["thread_id"]
            frames[2]["item"]["text"] = answer
            if agy:
                result = dict(status="SUCCESS", conversation_id="agy-actual", response=answer)
                if fault == "agy":
                    result["model"] = rule["model"]
                frames = [dict(event="result", result=result)]
            if legacy and not fault.endswith("-missing"):
                target = frames[0]["result"] if agy else frames[1]
                target["model"] = "other" if fault.endswith("-wrong") else rule["model"]
                if fault.endswith("-conflict"):
                    frames[0]["model"] = "conflict"
            if fault == "legacy-agy-two-results":
                frames.insert(0, dict(event="result", result=result | {"conversation_id": "other"}))
                del result["model"]
            if fault == "legacy-agy-unrelated":
                frames.insert(0, dict(event="progress", model=result.pop("model")))
            if fault == "legacy-agy-session":
                frames.insert(0, dict(event="progress", conversation_id="other"))
            if fault == "legacy-codex-two-turns":
                frames.extend(frames[1:-1])
            if fault == "legacy-codex-extra-message":
                frames.insert(2, frames[2] | {"item": frames[2]["item"] | {"id": "previous"}})
            if fault == "legacy-codex-session":
                frames[1]["thread_id"] = _v142a_events()[0]["thread_id"]
            if fault == "review-wrong":
                frames[1]["model"] = "different"
        data = "\n".join(map(json.dumps, frames)).encode()
        return await real_exec(
            sys.executable, "-B", "-c", f"import sys;sys.stdout.buffer.write({data!r})", **kwargs
        )

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fixture)
    if fault in ("strict", "wrong", "legacy-codex-worker-conflict"):
        with pytest.raises(ControllerError, match="Worker model"):
            run_approved_plan_lifecycle(path, cisl_verifier=_v142a_verify)
        assert calls == ["worker"]
        return

    def verify(*args, **kwargs):
        receipt = _v142a_verify(*args, **kwargs)
        if multi and len(calls) == 1:
            return receipt.model_copy(
                update={
                    "exit_codes": (1,),
                    "passed": False,
                    "log_text": "FAILED add\n",
                    "tests_summary": DomainTestSummary(total=1, passed=0, failed=1, skipped=0),
                }
            )
        return receipt

    result = run_approved_plan_lifecycle(path, cisl_verifier=verify)
    assert calls == ["worker"] * (1 + int(multi)) + ["reviewer"]
    if fault == "signed-nested":
        assert result["gate_outcome"] == "PASS"
        assert result["worker_model"] == policy["worker"]["model"]
        checkpoint = next(tmp_path.rglob("cisl_pass_00_checkpoint.json"))
        _test_signed_checkpoint(path, policy, repo, checkpoint, policy["worker"]["model"])
        return
    if legacy:
        assert result["worker_model"] == policy["worker"]["model"]
        assert (result["gate_outcome"] == "PASS") == fault.endswith("-ok")
        if fault.endswith("-ok"):
            assert result["reviewer_model"] == policy["reviewer"]["model"]
        return
    if multi:
        assert result["cisl_passes"] == 1
        assert (result["gate_outcome"] == "PASS") == (fault == "multi-pass")
        return
    assert result["worker_model"] == "UNVERIFIED"
    assert result["backend_model_verified"] is False
    if fault.startswith("review-"):
        assert result["gate_outcome"] != "PASS"
        return
    assert result["gate_outcome"] == "PASS"
    assert result["reviewer_model"] == (
        rule_name := (policy["reviewer"]["model"] if agy else "UNVERIFIED")
    )
    receipt = json.loads(Path(result["gate_receipt_path"]).read_bytes())
    evidence = receipt["review_result"]["metadata"]["provider_identity"]
    assert evidence["reported"] == rule_name
    assert evidence["profile"] == policy["reviewer"]
    assert evidence["invocation"] == request_ids[-1] and not evidence["backend_verified"]
    checkpoint = next(tmp_path.rglob("cisl_pass_00_checkpoint.json"))
    assert json.loads(checkpoint.read_bytes())["identity_tag"]
    if fault == "ok":
        _test_signed_checkpoint(path, policy, repo, checkpoint)


def _test_signed_checkpoint(path, policy, repo, checkpoint, expected="UNVERIFIED"):
    from types import SimpleNamespace

    from aipc.adapters import subscription_worker as worker
    from aipc.controller import plan_runner
    from aipc.provider_identity import RoleIdentity

    ctx = MilestoneAuthorizationTrustContext.model_validate(
        json.loads(path.read_bytes())["milestone_trust_context"]
    )
    rule = RoleIdentity.model_validate(policy["worker"])
    owner = SimpleNamespace(
        _identity=rule,
        _grant_digest=plan_runner.load_and_verify_milestone_authorization(ctx).record_sha256,
        _config=SimpleNamespace(
            provider_id=rule.provider,
            model_requested=rule.model,
            evidence_output_dir=checkpoint.parent.parent,
            milestone_trust_context=ctx,
        ),
    )
    data = json.loads(checkpoint.read_bytes())
    restore = worker.AntigravitySubscriptionWorkerAutomation._restore_cisl_pass_checkpoint

    def replay():
        return restore(
            owner,
            worktree=repo,
            task_id=checkpoint.parent.name,
            pass_idx=0,
            expected_reservation_id=data["reservation_id"],
            expected_claim_id=data["dispatch_claim_id"],
            validate_only=True,
        )

    assert replay().model_used == expected
    forged = rule.model if expected == "UNVERIFIED" else "UNVERIFIED"
    for key, value in (
        ("identity_tag", None),
        ("saved_files", {"src/app.py": "YWJj"}),
        ("invocation_response", data["invocation_response"] | {"model_used": forged}),
        ("invocation_response", data["invocation_response"] | {"session_id": "stale"}),
    ):
        checkpoint.write_text(json.dumps(data | {key: value}), encoding="utf-8")
        with pytest.raises(ControllerError, match="checkpoint identity"):
            replay()
    checkpoint.write_text(json.dumps(data), encoding="utf-8")
    owner._grant_digest = "a" * 64
    with pytest.raises(ControllerError, match="checkpoint identity"):
        replay()


def test_v142a_agy_pin_between_qualification_and_binding(tmp_path, monkeypatch):
    from aipc.adapters import subscription_worker as worker

    exe = tmp_path / "agy.exe"
    exe.write_bytes(b"qualified")
    exe.chmod(0o755)
    monkeypatch.setattr(worker, "find_agy_executable", lambda: exe)
    digest = hashlib.sha256(exe.read_bytes()).hexdigest()
    report = _make_fake_qual_report().model_copy(
        update={
            "cli_executable": str(exe),
            "cli_identity": (str(exe), digest),
        }
    )
    args = ("gemini-antigravity", "gemini-4-hydrogen-medium", report)
    assert worker.bind_subscription_worker(*args).keywords["binding"] == (exe, digest)
    exe.write_bytes(b"replacement")
    with pytest.raises(ControllerError):
        worker.bind_subscription_worker(*args)


@pytest.mark.parametrize("provider", ["codex", "gemini-antigravity"])
@pytest.mark.parametrize("issue", ["incomplete", "conflict", "other-session", "wrong-kind", "ok"])
def test_v142a_bound_response(provider, issue):
    from aipc.provider_identity import RoleIdentity, reported_model

    if provider == "codex":
        frames = _v142a_events()
        frames[2]["item"]["model"] = "declared"
        if issue == "conflict":
            frames[1]["model"] = "other"
        if issue == "other-session":
            frames[2]["item"]["thread_id"] = "other"
        if issue == "incomplete":
            frames.insert(2, dict(type="item.started", item=dict(id="open", type="reasoning")))
        if issue == "wrong-kind":
            frames[1]["result"] = {"model": "other"}
    else:
        answer = dict(model="declared", status="SUCCESS", conversation_id="actual", response="ok")
        frames = [dict(event="result", result=answer)]
        if issue == "conflict":
            frames[0]["model"] = "other"
        if issue == "other-session":
            frames[0]["conversation_id"] = "other"
        if issue == "incomplete":
            del answer["response"]
        if issue == "wrong-kind":
            frames[0]["item"] = {"model": "declared", "conversation_id": "other"}

    def inspect():
        assert RoleIdentity.turn_session(frames, "reviewer", provider)
        assert reported_model(frames, provider) == "declared"

    if issue == "ok":
        inspect()
    else:
        with pytest.raises(ValueError):
            inspect()


def _legacy_b14(tmp_path, monkeypatch):
    from aipc.domain.errors import AgentTimeoutError
    from aipc.recovery import external_timeout

    path, repo, _ = _setup_fixture(
        tmp_path,
        external_identity=_EXTERNAL_IDENTITIES[0],
        max_attempts=2,
        multi_phase=True,
        test_limits={"cisl_corrections": 2},
        commander_digest=hashlib.sha256(b"independent Commander decision").hexdigest(),
        monkeypatch=monkeypatch,
    )
    _synthetic_providers(monkeypatch)
    spec = json.loads(path.read_bytes())
    spec.update(worker_model="gemini-4-hydrogen-medium", max_inner_correction_passes=1)
    _pin_v142(path, spec, monkeypatch)
    partial = repo / "src/app.py"

    async def interrupted(*args):
        partial.write_bytes(b"# legacy partial\n")
        raise AgentTimeoutError("interrupted legacy execution")

    from aipc.controller import repair_budget as budget

    native_digest = budget._with_digest

    def old_format(state):
        # The legacy serializer had no interruption_kind. Produce those bytes at source.
        rows = {
            k: v.model_copy(update={"interruption_kind": None})
            for k, v in state.reservations.items()
        }
        return native_digest(state.model_copy(update={"reservations": rows}))

    with monkeypatch.context() as old:
        old.setattr(budget, "_with_digest", old_format)
        old.setattr(external_timeout, "retain_interruption", lambda *_: None)
        with pytest.raises(AgentTimeoutError):
            run_approved_plan_lifecycle(
                path, worker_invoker=interrupted, qualification_report=_make_fake_qual_report()
            )
    slot = tmp_path / "workspace/projects/gas-okx/runtime/state/phases/phase-s0"
    assert not (slot / "interruption-01.json").exists()
    outputs = slot.parents[2] / "audit/receipts/gas-aipc-001-worker-att-01"
    _write_lf(outputs / "gas-aipc-001/agy_worker_settings.json", "{}\n")
    # Model a maintenance window, never modify permissions on operational files.
    backup = tmp_path / "vault/src/app.py"
    backup.parent.mkdir(parents=True)
    backup.write_bytes(partial.read_bytes())
    for f in (backup, partial):
        f.chmod(0o444)
    return path, slot


def _b14_state(slot):
    return (
        slot.parents[1] / "project_state.json",
        slot / "canonical_queue.json",
        slot / "repair_budget_ledger.json",
    )


def _b14_read(slot):
    return tuple(json.loads(f.read_bytes()) for f in _b14_state(slot))


def _b14_digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _b14_grant(original, slot, monkeypatch, *, previous=None, modify=None, actor=None):
    from aipc.recovery import administrative as admin
    from aipc.recovery.inspection import tree_facts

    monkeypatch.setattr(admin, "engine_identity", lambda: {"root": "pinned-fixture"})

    tmp = original.parent
    spec = json.loads(original.read_bytes())
    auth = spec["milestone_trust_context"]
    first = Path(auth["record_path"])
    record = json.loads(first.read_bytes())
    record.pop("hmac_sha256")
    source = Path(auth["approved_plan_path"])
    plan = json.loads(source.read_bytes())
    binding = plan["external_project"]
    root = Path(auth["trusted_external_root"]) / "runtime"
    origin = Path(spec["candidate_repo"])
    backup = tmp / "vault"
    now = datetime.now(UTC)
    revision = 3 if previous else 2
    identifier = f"b14-grant-{revision}"
    if previous:
        repo = tmp / "successor"
        _git(tmp, "clone", "--no-local", str(origin), str(repo))
        _git(repo, "config", "user.name", "Test")
        _git(repo, "config", "user.email", "test@local")
        _git(repo, "switch", "-c", "clean-s0")
        _write_lf(repo / ".git/info/exclude", ".aipc_cisl_test.log\n")
        binding.update(candidate_root=str(repo), source_branch="clean-s0")
        spec["candidate_repo"] = str(repo)
        spec["source_branch"] = "clean-s0"
        record["budget_limits"]["outer_recovery_worker_invocations"] = 1
        rule = actor or _b14_actor(tmp, monkeypatch)
        plan["identity_policy"] = dict(version="native-cli-v1", worker=rule, reviewer=rule)
        spec.update(
            timeout_policy="v1.4.2",
            timeout_seconds=600,
            worker_provider="codex",
            worker_model=rule["model"],
            reviewer_provider="codex",
            reviewer_model=rule["model"],
            max_inner_correction_passes=2,
        )
        for ctx in (auth, spec["policy_trust_context"]):
            ctx["excluded_roots"].append(str(repo))
    state, queue, budget = _b14_read(slot)
    call = next(r for r in budget["reservations"].values() if r["bucket"] == "INITIAL_INVOCATION")
    attempt = queue["tasks"][0]["attempts"][0]
    evidence = tmp / f"window-{revision}.json"
    report = evidence.with_suffix(".report")
    observed = dict(
        host=admin.host_identity(),
        observed=now.isoformat(),
        valid_until=(now + timedelta(minutes=10)).isoformat(),
        purpose=admin.CONTINUE if previous else admin.CLOSE,
        nonce=secrets.token_hex(16),
        original_root=str(origin),
        projects_root=spec["projects_root"],
        run_id=state["run_id"],
        source=admin.engine_identity(),
        controls={key: "VERIFIED" for key in admin.CONTROLS},
        inventory=admin.inventory(origin),
        prior_outputs=tree_facts(root / "audit/receipts/gas-aipc-001-worker-att-01"),
        partial=tree_facts(backup),
        observer="offline-test-operator",
        successor=admin.inventory(repo) if previous else None,
    )
    measurement = dict(
        observer=observed["observer"],
        nonce=observed["nonce"],
        observed=observed["observed"],
        host=observed["host"],
        quarantine=str(backup),
        first_inventory=observed["inventory"],
        second_inventory=admin.inventory(origin),
        partial={
            name: [digest, (origin / name).stat().st_size]
            for name, digest in observed["partial"].items()
        },
        measurements=dict.fromkeys(admin.CONTROLS, "VERIFIED"),
    )
    _write_lf(report, json.dumps(measurement))
    observed["report_sha256"] = _b14_digest(report)
    decision = dict(
        purpose=observed["purpose"],
        historical_termination="UNKNOWN",
        historical_effects="UNKNOWN",
        residual_risk="EXPLICITLY_ACCEPTED",
        original_root=str(origin),
        original_spec=str(original),
        original_spec_sha256=_b14_digest(original),
        original_grant_sha256=_b14_digest(first),
        incident_sha256="",
        evidence=str(evidence),
        nonce=observed["nonce"],
        quarantine=str(backup),
        before=[_b14_digest(f) for f in _b14_state(slot)],
        attempt_id=attempt["attempt_id"],
        claim=call["dispatch_claim_id"],
        operation=attempt["operation_id"],
        reservation=attempt["reservation_id"],
        partial=observed["partial"].copy(),
        previous_closure_sha256=_b14_digest(previous) if previous else None,
    )
    plan["administrative"] = decision
    if modify:
        modify(plan, observed, record)
    _write_lf(evidence, json.dumps(observed) + "\n")
    decision["incident_sha256"] = _b14_digest(evidence)
    proposal = root / "plans/proposals" / f"b14-{revision}.json"
    _write_lf(proposal, json.dumps(plan) + "\n")
    snap = snapshot_approved_plan(
        root,
        plan_version=f"plan-v{revision + 60:04d}",
        source_plan_path=proposal,
        approved_by="K.TRITOD",
        project_id=plan["project_id"],
        milestone_id=plan["milestone_id"],
    )
    approved = Path(snap.master_plan_path)
    plan_hash = _b14_digest(approved)
    record.update(
        revision=revision,
        approval_id=identifier,
        record_id=f"administrative-{revision}",
        approval_digest=plan_hash,
        issued_at=datetime.now(UTC).isoformat(),
        expires_at=(now + timedelta(minutes=15)).isoformat(),
    )
    record["approved_scope"]["plan_sha256"] = plan_hash
    signed = sign_approval_record_hmac(
        record,
        Path(auth["hmac_key_path"]),
        forbidden_roots=tuple(map(Path, auth["excluded_roots"])),
    )
    target = first.with_name(f"{identifier}.signed.json")
    _write_lf(target, json.dumps(signed) + "\n")
    _write_lf(Path(f"{target}.sha256"), f"{_b14_digest(target)}  {target.name}\n")
    auth.update(
        expected_record_sha256=_b14_digest(target),
        expected_approval_digest=plan_hash,
        expected_approval_id=identifier,
        expected_revision=revision,
        record_path=str(target),
        approved_plan_path=str(approved),
    )
    spec["policy_trust_context"].update(
        approval_path=str(target), expected_approval_id=identifier, milestone_trust_context=auth
    )
    path = tmp / f"spec-{revision}.json"
    _pin_v142(path, spec, monkeypatch)
    return path


def test_b14_administrative_closure(tmp_path, monkeypatch):
    original, slot = _legacy_b14(tmp_path, monkeypatch)
    initial, old, prior = _b14_read(slot)
    path = _b14_grant(original, slot, monkeypatch)
    assert not verify_workspace_git_quiescence(tmp_path / "workspace").checks["queue_quiescence"]
    result = run_approved_plan_lifecycle(path)
    assert result == dict(
        settlement="ADMINISTRATIVELY_CLOSED",
        gate_outcome="NOT_RUN",
        worker_invocations=0,
        reviewer_invocations=0,
    )
    state, queue, ledger = _b14_read(slot)
    assert state["status"] == "WAITING_HUMAN" and state["current_attempt"] == 1
    assert not state["completed_phases"] and not state["active_task_id"]
    assert state["run_id"] == initial["run_id"] and state["retries"] == initial["retries"]
    assert state["completed_phases"] == initial["completed_phases"]
    task = queue["tasks"][0]
    assert task["status"] == "BLOCKED" and task["recovery_cleared_for_attempt"] is None
    (attempt,) = task["attempts"]
    assert attempt == old["tasks"][0]["attempts"][0] | {
        "dispatch_stage": "INTERRUPTED",
        "failure_reason": "ADMINISTRATIVE_CLOSURE_UNKNOWN",
    }
    assert ledger["milestone_worker_invocations_consumed"] == 1
    assert ledger["milestone_worker_invocations_limit"] == 4
    for key, row in prior["reservations"].items():
        if row["bucket"] == "INITIAL_INVOCATION":
            assert row == ledger["reservations"][key]
        else:
            assert ledger["reservations"][key]["status"] == "CONSUMED"
    assert not (slot / "interruption-01.json").exists()
    assert verify_workspace_git_quiescence(tmp_path / "workspace").checks["queue_quiescence"]
    assert run_approved_plan_lifecycle(path) == result
    assert _b14_read(slot) == (state, queue, ledger)


def _b14_actor(tmp, monkeypatch):
    from aipc.adapters import subscription_qualification as qual
    from aipc.controller import plan_runner

    exe = tmp / "codex.exe"
    exe.write_bytes(b"stand-in")
    exe.chmod(0o755)
    rule = _v142a_rule(exe)
    providers = plan_runner.qualify_all_subscription_runtimes().providers
    providers["codex"] = providers["codex"].model_copy(
        update=dict(
            runtime_version=rule["version"],
            sdk_version=rule["version"],
            cli_executable=str(exe),
            cli_identity=(str(exe), rule["sha256"]),
            model_eligibility={rule["model"]: "QUALIFIED"},
            supported_model_ids=(rule["model"],),
        )
    )
    monkeypatch.setattr(qual, "_codex_package_binding", lambda: (exe, rule["sha256"]))
    return rule


def _b14_closed(tmp_path, monkeypatch):
    original, slot = _legacy_b14(tmp_path, monkeypatch)
    path = _b14_grant(original, slot, monkeypatch)
    assert run_approved_plan_lifecycle(path)["settlement"] == "ADMINISTRATIVELY_CLOSED"
    previous = slot / "administrative-01/operations/close.json"
    assert previous.is_file()
    return original, slot, previous


def _b14_cli(tmp, monkeypatch, behavior):
    import asyncio
    import sys

    from aipc.controller import plan_runner
    from aipc.review import subscription_reviewer_gate as gate

    monkeypatch.setattr(plan_runner, "run_cisl_container_snapshot_verifier", _v142a_verify)
    calls = []
    launcher = asyncio.create_subprocess_exec
    prompt = gate._assemble_defensive_reviewer_prompt
    ids = []

    def capture(request):
        ids.append(request.request_id)
        return prompt(request)

    async def execute(*argv, **kwargs):
        assert Path(argv[0]) == tmp / "codex.exe"
        assert argv[argv.index("-m") + 1] == "gpt-5.3-codex"
        frames = _v142a_events()
        if "--output-schema" in argv:
            calls.append("reviewer")
            frames[0]["thread_id"] = "00000000-0000-4000-8000-000000000004"
            revise = behavior == "revise"
            frames[2]["item"]["text"] = json.dumps(
                dict(
                    request_id=ids[-1],
                    verdict="REVISE" if revise else "PASS",
                    criteria=[
                        dict(
                            criterion_id="ac-01",
                            status="FAIL" if revise else "PASS",
                            reason="Reviewed synthetic work.",
                            evidence_ids=["test_log"],
                            required_fix="Revise add." if revise else None,
                        )
                    ],
                    risks=[],
                    blocker=None,
                )
            )
        else:
            calls.append("worker")
            assert Path(kwargs["cwd"]) == tmp / "successor"
            target = tmp / "successor/src/app.py"
            assert b"legacy partial" not in target.read_bytes()
            if behavior == "missing":
                frames[0]["model"] = "wrong"
            frames[0]["thread_id"] = f"00000000-0000-4000-8000-{len(calls):012d}"
            _write_lf(target, f"def add(a, b):\n    return a + b  # pass {len(calls)}\n")
        assert len(calls) <= 4
        data = "\n".join(map(json.dumps, frames)).encode()
        return await launcher(
            sys.executable, "-B", "-c", f"import sys;sys.stdout.buffer.write({data!r})", **kwargs
        )

    monkeypatch.setattr(gate, "_assemble_defensive_reviewer_prompt", capture)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", execute)
    return calls


def test_b14_continuation(tmp_path, monkeypatch):
    original, slot, previous = _b14_closed(tmp_path, monkeypatch)
    state, queue, prior = _b14_read(slot)
    path = _b14_grant(original, slot, monkeypatch, previous=previous)
    calls = _b14_cli(tmp_path, monkeypatch, "pass")
    result = run_approved_plan_lifecycle(path)
    assert calls == ["worker", "reviewer"]
    assert result["gate_outcome"] == "PASS"
    after, final, ledger = _b14_read(slot)
    assert state["run_id"] == after["run_id"]
    assert "phase-s0" in after["completed_phases"]
    first, second = final["tasks"][0]["attempts"]
    assert first == queue["tasks"][0]["attempts"][0]
    assert second["attempt"] == 2 and second["gate_verdict"] == "PASS"
    assert ledger["milestone_worker_invocations_consumed"] == 2
    assert len(ledger["authority_history"]) == 2
    for k, value in prior["reservations"].items():
        assert value == ledger["reservations"][k]
    assert (tmp_path / "repo/src/app.py").read_bytes() == b"# legacy partial\n"
    with pytest.raises(ControllerError):
        run_approved_plan_lifecycle(path)
    assert calls == ["worker", "reviewer"]


@pytest.mark.parametrize(
    "fault",
    [
        "unknown-termination",
        "signer",
        "nonce",
        "expired",
        "wrong-claim",
        "wrong-store",
        "host",
        "source",
        "other-operation",
        "missing-file",
        "extra",
        "writable",
        "hardlink",
        "stale",
        "worker-output",
        "trust-pin",
        "original",
        "scope",
        "forged",
        "normal",
        "approval",
        "tampered-report",
        "escaped",
        "drift",
        "sidecar",
        "empty-dir",
        "foreign",
    ],
)
def test_b14_invalid_intake(tmp_path, monkeypatch, fault):
    from aipc.controller.milestone_authorization import MilestoneAuthorizationError

    original, slot = _legacy_b14(tmp_path, monkeypatch)

    def alter(plan, window, record):
        d = plan["administrative"]
        if fault == "unknown-termination":
            d["historical_termination"] = "REAPED"
        if fault == "signer":
            record["commander_id"] = "not-the-signer"
        if fault == "nonce":
            d["nonce"] = "a" * 32
        if fault == "expired":
            window["valid_until"] = window["observed"]
        if fault == "wrong-claim":
            d["claim"] = "wrong"
        if fault == "wrong-store":
            d["before"][1] = "b" * 64
        if fault == "host":
            window["host"] = "another"
        if fault == "source":
            window["source"] = {"root": "other"}
        if fault == "other-operation":
            d["operation"] = "unrelated"
        if fault == "stale":
            window["observed"] = (datetime.now(UTC) - timedelta(days=2)).isoformat()
        if fault == "scope":
            plan["objective"] = "changed"
        if fault == "escaped":
            d["quarantine"] = str(tmp_path / "repo")
        if fault == "approval":
            d["original_grant_sha256"] = "b" * 64

    path = _b14_grant(original, slot, monkeypatch, modify=alter)
    vault = tmp_path / "vault"
    first = vault / "src/app.py"
    if fault == "writable":
        first.chmod(0o644)
    if fault == "missing-file":
        first.chmod(0o644)
        first.unlink()
    if fault == "hardlink":
        os.link(first, tmp_path / "second")
    if fault == "extra":
        _write_lf(vault / "hidden", "unlisted")
    if fault == "drift":
        _write_lf(tmp_path / "repo/.git/info/unapproved", "unapproved")
    if fault == "normal":
        _write_lf(slot / "interruption-01.json", "{}")
    if fault == "worker-output":
        _write_lf(
            slot.parents[2] / "audit/receipts/gas-aipc-001-worker-att-01/worker_receipt.json", "{}"
        )
    if fault == "trust-pin":
        monkeypatch.setenv("AIPC_APPROVED_PLAN_TRUST_SHA256", "a" * 64)
    if fault == "original":
        original.write_bytes(original.read_bytes() + b"\n")
    if fault == "empty-dir":
        (vault / "unexpected").mkdir()
    if fault == "foreign":
        _write_lf(slot.parents[2] / "audit/receipts/gas-aipc-001-worker-att-01/result", "{}")
    if fault == "sidecar":
        first_grant = json.loads(original.read_bytes())["milestone_trust_context"]["record_path"]
        _write_lf(Path(f"{first_grant}.sha256"), "broken")
    if fault == "tampered-report":
        _write_lf(tmp_path / "window-2.report", "changed")
    if fault == "forged":
        auth = json.loads(path.read_bytes())["milestone_trust_context"]
        record = Path(auth["record_path"])
        record.write_bytes(record.read_bytes() + b"\n")
    before = _b14_read(slot)
    with pytest.raises((ControllerError, MilestoneAuthorizationError, FileNotFoundError)):
        run_approved_plan_lifecycle(path)
    assert before == _b14_read(slot)
    assert not (slot / "administrative-01/operations/close.json").exists()


def test_b14_unresolved_controls(tmp_path, monkeypatch):
    from aipc.controller.milestone_authorization import ExternalProjectPlan
    from aipc.recovery import administrative as admin

    original, slot = _legacy_b14(tmp_path, monkeypatch)
    path = _b14_grant(original, slot, monkeypatch)
    auth = json.loads(path.read_bytes())["milestone_trust_context"]
    plan = ExternalProjectPlan.model_validate_json(Path(auth["approved_plan_path"]).read_bytes())
    proof = plan.administrative.evidence
    evidence = json.loads(proof.read_bytes())
    for key in admin.CONTROLS:
        changed = evidence | {"controls": evidence["controls"] | {key: "UNKNOWN"}}
        _write_lf(proof, json.dumps(changed))
        decision = plan.administrative.model_copy(update={"incident_sha256": _b14_digest(proof)})
        with pytest.raises(ControllerError, match="containment"):
            admin.check_window(plan.model_copy(update={"administrative": decision}))


@pytest.mark.parametrize("cut", ["before", "intent", "project", "queue", "ledger"])
def test_b14_resume_closure(tmp_path, monkeypatch, cut):
    from aipc.controller import task_queue
    from aipc.recovery import administrative as admin

    original, slot = _legacy_b14(tmp_path, monkeypatch)
    path = _b14_grant(original, slot, monkeypatch)
    target, name = {
        "before": (admin.RecoveryJournal, "write"),
        "intent": (admin.RecoveryJournal, "write"),
        "project": (admin.StateManager, "save"),
        "queue": (task_queue.PersistentTaskQueue, "_save"),
        "ledger": (admin, "write_json_atomic"),
    }[cut]
    real = getattr(target, name)

    def interrupt(*args, **kwargs):
        if cut != "before":
            real(*args, **kwargs)
        raise OSError("interrupted write")

    with monkeypatch.context() as stop:
        stop.setattr(target, name, interrupt)
        with pytest.raises(OSError, match="interrupted write"):
            run_approved_plan_lifecycle(path)
    workspace = tmp_path / "workspace"
    check = verify_workspace_git_quiescence(workspace)
    assert check.checks["queue_quiescence"] == (cut == "ledger")
    assert _b14_read(slot)[2]["milestone_worker_invocations_consumed"] == 1
    if cut == "queue":
        # Backup and restore only disposable files on the same signed paths.
        import shutil

        snapshot = tmp_path / "snapshot"
        shutil.copytree(workspace, snapshot)
        proof = tmp_path / "window-2.report"
        old = proof.read_bytes()
        proof.write_bytes(b"changed")
        saved = _b14_read(slot)
        with pytest.raises(ControllerError):
            run_approved_plan_lifecycle(path)
        assert saved == _b14_read(slot)
        proof.write_bytes(old)
        retained = tmp_path / "interrupted"
        workspace.rename(retained)
        shutil.copytree(snapshot, workspace)
    result = run_approved_plan_lifecycle(path)
    assert result["settlement"] == "ADMINISTRATIVELY_CLOSED"
    assert verify_workspace_git_quiescence(workspace).checks["queue_quiescence"]
    state, queue, ledger = _b14_read(slot)
    assert ledger["milestone_worker_invocations_consumed"] == 1
    assert len(ledger["authority_history"]) == 1
    assert queue["tasks"][0]["status"] == "BLOCKED"
    assert state["status"] == "WAITING_HUMAN"
    if cut == "intent":
        unrelated = workspace / "projects/other/runtime/state/canonical_queue.json"
        _write_lf(unrelated, json.dumps({"tasks": [{"task_id": "other", "status": "RUNNING"}]}))
        assert not verify_workspace_git_quiescence(workspace).checks["queue_quiescence"]


def test_b14_exclusive_process(tmp_path, monkeypatch):
    import sys

    from aipc.project.workspace_git_checkpoint import acquire_controller_lock

    original, slot = _legacy_b14(tmp_path, monkeypatch)
    path = _b14_grant(original, slot, monkeypatch)
    before = _b14_read(slot)
    with acquire_controller_lock(tmp_path / "workspace/controller.lock"):
        child = subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "tools.sanitized_exec",
                sys.executable,
                "-B",
                "-m",
                "aipc",
                "--run-approved-plan",
                str(path),
            ],
            timeout=90,
            capture_output=True,
            check=False,
        )
        assert child.returncode != 0
        assert b"exclusive controller lock" in child.stdout + child.stderr
        assert before == _b14_read(slot)
    assert run_approved_plan_lifecycle(path)["worker_invocations"] == 0
    assert _b14_read(slot)[2]["milestone_worker_invocations_consumed"] == 1


@pytest.mark.parametrize("behavior", ["revise", "missing", "cisl", "quota", "timeout", "pending"])
def test_b14_second_and_last_attempt(tmp_path, monkeypatch, behavior):
    from aipc.adapters import subscription_worker as worker
    from aipc.controller import plan_runner

    original, slot, previous = _b14_closed(tmp_path, monkeypatch)
    first = _b14_read(slot)[1]["tasks"][0]["attempts"][0]
    path = _b14_grant(original, slot, monkeypatch, previous=previous)
    calls = _b14_cli(tmp_path, monkeypatch, behavior)

    def verify(*args, **kwargs):
        receipt = _v142a_verify(*args, **kwargs)
        if behavior == "cisl" and len(calls) < 3:
            return receipt.model_copy(
                update=dict(
                    exit_codes=(1,),
                    passed=False,
                    log_text=f"FAILED test_{len(calls)} - AssertionError\n1 failed\n",
                    tests_summary=DomainTestSummary(total=1, passed=0, failed=1, skipped=0),
                )
            )
        return receipt

    monkeypatch.setattr(plan_runner, "run_cisl_container_snapshot_verifier", verify)

    def run():
        return run_approved_plan_lifecycle(path)

    if behavior in {"timeout", "quota"}:

        async def stop(*args, **kwargs):
            calls.append("worker")
            if behavior == "timeout":
                raise TimeoutError("fixture")
            raise worker.ProviderInterruption(worker.ProviderCondition.QUOTA_EXHAUSTED)

        monkeypatch.setattr(worker, "_owned_worker_cli", stop)
        error = worker.AgentTimeoutError if behavior == "timeout" else worker.ProviderInterruption
        with pytest.raises(error):
            run()
        assert calls == ["worker"]
    elif behavior == "pending":

        def crash(*args, **kwargs):
            raise OSError("cut after review")

        with monkeypatch.context() as interruption:
            interruption.setattr(plan_runner, "_transition_project_terminal", crash)
            with pytest.raises(OSError, match="cut after review"):
                run()
        assert not verify_workspace_git_quiescence(tmp_path / "workspace").checks[
            "queue_quiescence"
        ]
        result = run()
        assert result["reconciled_completion"] and result["worker_invocations"] == 0
        assert calls == ["worker", "reviewer"]
    elif behavior == "missing":
        with pytest.raises(ControllerError, match="Worker model"):
            run()
        assert calls == ["worker"]
    else:
        result = run()
        assert calls == ["worker"] * (3 if behavior == "cisl" else 1) + ["reviewer"]
        if behavior == "revise":
            assert result["gate_outcome"] != "PASS"
            assert _b14_read(slot)[1]["tasks"][0]["attempts"][1]["review_verdict"] == "REVISE"
        else:
            assert result["gate_outcome"] == "PASS"
    state, queue, budget = _b14_read(slot)
    one, two = queue["tasks"][0]["attempts"]
    assert one == first and two["attempt"] == 2
    charged = 1 + calls.count("worker")
    assert budget["milestone_worker_invocations_consumed"] == charged <= 4
    saved = list(calls)
    with pytest.raises(ControllerError):
        run()
    assert calls == saved
    assert _b14_read(slot) == (state, queue, budget)


@pytest.mark.parametrize("cut", ["queue", "project", "ledger"])
def test_b14_resume_continuation(tmp_path, monkeypatch, cut):
    from aipc.controller import task_queue
    from aipc.recovery import administrative as admin

    original, slot, previous = _b14_closed(tmp_path, monkeypatch)
    path = _b14_grant(original, slot, monkeypatch, previous=previous)
    calls = _b14_cli(tmp_path, monkeypatch, "pass")
    target, name = {
        "queue": (task_queue.PersistentTaskQueue, "_save"),
        "project": (admin.StateManager, "save"),
        "ledger": (admin, "write_json_atomic"),
    }[cut]
    real = getattr(target, name)

    def interrupt(*args, **kwargs):
        real(*args, **kwargs)
        raise OSError("before dispatch")

    def run():
        return run_approved_plan_lifecycle(path)

    with monkeypatch.context() as stop:
        stop.setattr(target, name, interrupt)
        with pytest.raises(OSError, match="before dispatch"):
            run()
    assert not verify_workspace_git_quiescence(tmp_path / "workspace").checks["queue_quiescence"]
    saved = _b14_read(slot)
    assert saved[2]["milestone_worker_invocations_consumed"] == 1
    assert calls == []
    if cut == "project":
        witness = tmp_path / "window-2.report"
        data = witness.read_bytes()
        witness.write_bytes(b"tampered")
        with pytest.raises(ControllerError):
            run()
        assert _b14_read(slot) == saved and calls == []
        witness.write_bytes(data)
    assert run()["gate_outcome"] == "PASS"
    assert calls == ["worker", "reviewer"]


@pytest.mark.parametrize("change", ["nonce", "quarantine", "digest", "budget", "model", "intent"])
def test_b14_reject_other_grant(tmp_path, monkeypatch, change):
    from aipc.controller.milestone_authorization import MilestoneAuthorizationError

    original, slot, previous = _b14_closed(tmp_path, monkeypatch)
    saved = _b14_read(slot)

    def alter(plan, window, record):
        decision = plan["administrative"]
        if change == "nonce":
            prior = json.loads((tmp_path / "window-2.json").read_bytes())
            window["nonce"] = decision["nonce"] = prior["nonce"]
            report = tmp_path / "window-3.report"
            body = json.loads(report.read_bytes())
            _write_lf(report, json.dumps(body | {"nonce": prior["nonce"]}))
            window["report_sha256"] = _b14_digest(report)
        if change == "quarantine":
            _write_lf(tmp_path / "vault/extra", "unexpected")
        if change == "digest":
            decision["previous_closure_sha256"] = "b" * 64
        if change == "budget":
            record["budget_limits"]["outer_recovery_worker_invocations"] = 0
        if change == "model":
            plan["identity_policy"]["worker"]["model"] = "unqualified"
        if change == "intent":
            old = json.loads(previous.read_bytes())
            _write_lf(previous, json.dumps(old | {"authentication": "a" * 64}))
            decision["previous_closure_sha256"] = _b14_digest(previous)

    calls = _b14_cli(tmp_path, monkeypatch, "pass")
    with pytest.raises((ControllerError, MilestoneAuthorizationError, ValueError)):
        path = _b14_grant(original, slot, monkeypatch, previous=previous, modify=alter)
        run_approved_plan_lifecycle(path)
    assert saved == _b14_read(slot) and calls == []
    assert not previous.with_name("continue.json").exists()


def test_b14_clean_successor_only(tmp_path, monkeypatch):
    original, slot, previous = _b14_closed(tmp_path, monkeypatch)
    path = _b14_grant(original, slot, monkeypatch, previous=previous)
    calls = _b14_cli(tmp_path, monkeypatch, "pass")
    saved = _b14_read(slot)
    spec = json.loads(path.read_bytes())
    repo = tmp_path / "successor"

    def reject():
        return run_approved_plan_lifecycle(path)

    for key, replacement in (
        ("worker_model", ""),
        ("reviewer_model", "unauthorized"),
        ("source_branch", "unauthorized"),
        ("enable_cisl", False),
        ("max_inner_correction_passes", 3),
        ("timeout_seconds", 601),
    ):
        _pin_v142(path, spec | {key: replacement}, monkeypatch)
        with pytest.raises((ControllerError, ValueError)):
            reject()
        assert saved == _b14_read(slot) and not calls
        assert not previous.with_name("continue.json").exists()
    _pin_v142(path, spec, monkeypatch)
    for name in (".git/hooks/extra", "extra", "src/app.py"):
        member = repo / name
        old = member.read_bytes() if member.is_file() else None
        _write_lf(member, "unexpected")
        try:
            with pytest.raises((ControllerError, ValueError)):
                reject()
            assert saved == _b14_read(slot) and not calls
            assert not previous.with_name("continue.json").exists()
        finally:
            if old is None:
                member.unlink()
            else:
                member.write_bytes(old)
    (tmp_path / "codex.exe").write_bytes(b"substitution")
    with pytest.raises((ControllerError, ValueError)):
        reject()
    assert saved == _b14_read(slot) and not calls
    assert not previous.with_name("continue.json").exists()


def test_b14_engine_identity(tmp_path, monkeypatch):
    from aipc.recovery import administrative as admin

    root = tmp_path / "controller"
    module = root / "src/aipc/recovery/administrative.py"
    _write_lf(module, "# inert\n")
    _git(root, "init")
    _git(root, "add", "src")
    _git(root, "-c", "user.name=Test", "-c", "user.email=test@local", "commit", "-m", "fixture")
    monkeypatch.setattr(admin, "__file__", str(module))
    proof = admin.engine_identity()
    assert proof["commit"] == _git(root, "rev-parse", "HEAD")
    assert proof["tree"] == _git(root, "rev-parse", "HEAD^{tree}")
    _write_lf(module, "# dirty\n")
    with pytest.raises(ValueError):
        admin.engine_identity()
    _git(root, "update-index", "--assume-unchanged", "src/aipc/recovery/administrative.py")
    with pytest.raises(ValueError):
        admin.engine_identity()


def test_b15_independent_controls(tmp_path, monkeypatch):
    from aipc.controller.milestone_authorization import ExternalProjectPlan
    from aipc.recovery import administrative as admin

    original, slot = _legacy_b14(tmp_path, monkeypatch)
    path = _b14_grant(original, slot, monkeypatch)
    auth = json.loads(path.read_bytes())["milestone_trust_context"]
    plan = ExternalProjectPlan.model_validate_json(Path(auth["approved_plan_path"]).read_bytes())
    proof = plan.administrative.evidence
    report = proof.with_suffix(".report")
    data = json.loads(proof.read_bytes())
    facts = json.loads(report.read_bytes())
    before = _b14_read(slot)
    admin.check_window(plan)
    for key in admin.CONTROLS:
        for unresolved in ("UNKNOWN", {"status": "UNKNOWN", "evidence": "unverified"}):
            changed = facts["measurements"] | {key: unresolved}
            _write_lf(report, json.dumps(facts | {"measurements": changed}))
            _write_lf(proof, json.dumps(data | {"report_sha256": _b14_digest(report)}))
            decision = plan.administrative.model_copy(
                update={"incident_sha256": _b14_digest(proof)}
            )
            with pytest.raises(ControllerError, match="measurements"):
                admin.check_window(plan.model_copy(update={"administrative": decision}))
    assert before == _b14_read(slot)


@pytest.mark.parametrize("fault", ["missing", "empty", "changed", "callback", "fraction"])
def test_b15_before_intent(tmp_path, monkeypatch, fault):
    from aipc.controller import plan_runner

    if fault in {"missing", "empty"}:
        original, slot = _legacy_b14(tmp_path, monkeypatch)
        previous = None
    else:
        original, slot, previous = _b14_closed(tmp_path, monkeypatch)
    before = _b14_read(slot)
    receipt = slot.parents[2] / "audit/receipts/gas-aipc-001-worker-att-01"
    settings = receipt / "gas-aipc-001/agy_worker_settings.json"
    if fault == "missing":
        settings.unlink()
    elif fault == "empty":
        settings.write_bytes(b"")
    elif fault == "changed":
        _write_lf(settings, '{"different": true}\n')
    path = _b14_grant(original, slot, monkeypatch, previous=previous)
    if fault == "fraction":
        spec = json.loads(path.read_bytes()) | {"max_inner_correction_passes": 2.0}
        _pin_v142(path, spec, monkeypatch)
    calls = _b14_cli(tmp_path, monkeypatch, "pass")
    monkeypatch.setattr(plan_runner, "run_cisl_container_snapshot_verifier", _v142a_verify)
    callbacks = (lambda *a, **kw: _v142a_verify(*a, **kw),) if fault == "callback" else (None,)
    for callback in callbacks:
        with pytest.raises(ControllerError):
            run_approved_plan_lifecycle(path, cisl_verifier=callback)
    assert not calls
    assert before == _b14_read(slot)
    name = "continue" if previous else "close"
    assert not (slot / f"administrative-01/operations/{name}.json").exists()


@pytest.mark.parametrize("cut", ["review", "settlement", "queue"])
def test_b15_expiry_during_pass(tmp_path, monkeypatch, cut):
    from aipc.controller import plan_runner, review_recovery
    from aipc.recovery import administrative as admin

    original, slot, previous = _b14_closed(tmp_path, monkeypatch)
    path = _b14_grant(original, slot, monkeypatch, previous=previous)
    calls = _b14_cli(tmp_path, monkeypatch, "pass")
    monkeypatch.setattr(plan_runner, "run_cisl_container_snapshot_verifier", _v142a_verify)
    root = slot.parents[3]
    assert not list(root.glob("phase-completion-*.json"))
    target, name = {
        "review": (plan_runner.IndependentSubscriptionReviewerGate, "evaluate"),
        "settlement": (review_recovery, "_write_settlement"),
        "queue": (plan_runner.PersistentTaskQueue, "record_attempt_outcome"),
    }[cut]
    real = getattr(target, name)

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(minutes=11)

    def expire(*args, **kwargs):
        result = real(*args, **kwargs)
        monkeypatch.setattr(admin, "datetime", Later)
        return result

    monkeypatch.setattr(target, name, expire)
    with pytest.raises(ControllerError, match="containment"):
        run_approved_plan_lifecycle(path)
    assert calls == ["worker", "reviewer"]
    state, queue, ledger = _b14_read(slot)
    assert not state["completed_phases"]
    assert ledger["milestone_worker_invocations_consumed"] == 2
    assert bool(list(root.glob("phase-completion-*.json"))) == (cut != "review")
    assert (queue["tasks"][0]["status"] == "COMPLETED") == (cut == "queue")
    with pytest.raises(ControllerError):
        run_approved_plan_lifecycle(path)
    assert calls == ["worker", "reviewer"]
    assert (state, queue, ledger) == _b14_read(slot)


def test_b16_conflicting_runtime_before_continuation(tmp_path, monkeypatch):
    original, slot, previous = _b14_closed(tmp_path, monkeypatch)
    path = _b14_grant(original, slot, monkeypatch, previous=previous)
    spec = json.loads(path.read_bytes())
    calls = _b14_cli(tmp_path, monkeypatch, "pass")
    before = _b14_read(slot)
    for field in (
        "reviewer_provider_family",
        "reviewer_auth_mode",
        "worker_provider_family",
        "worker_auth_mode",
    ):
        for wrong in ("other", "", None, False):
            _pin_v142(path, spec | {field: wrong}, monkeypatch)
            with pytest.raises(ControllerError, match="identity"):
                run_approved_plan_lifecycle(path)
            assert _b14_read(slot) == before and not calls
            assert not previous.with_name("continue.json").exists()


@pytest.mark.parametrize("cut", ["worker", "cisl", "add", "inner"])
def test_b16_execution_expiry(tmp_path, monkeypatch, cut):
    from aipc.adapters import subscription_worker as worker
    from aipc.controller import plan_runner
    from aipc.recovery import administrative as admin

    original, slot, previous = _b14_closed(tmp_path, monkeypatch)
    path = _b14_grant(original, slot, monkeypatch, previous=previous)
    repo = tmp_path / "successor"
    base = _git(repo, "rev-parse", "HEAD")
    calls = _b14_cli(tmp_path, monkeypatch, "pass")
    adapter = worker.AntigravitySubscriptionWorkerAutomation
    native = adapter._invoke_worker_with_guards
    git = worker._run_git
    verifications = []

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(minutes=11)

    async def invoke(*args, **kwargs):
        result = await native(*args, **kwargs)
        if cut == "worker" or (cut == "inner" and len(calls) == 2):
            monkeypatch.setattr(admin, "datetime", Later)
        return result

    def verify(*args, **kwargs):
        verifications.append("verify")
        receipt = _v142a_verify(*args, **kwargs)
        if cut == "inner" and len(calls) == 1:
            return receipt.model_copy(
                update=dict(
                    exit_codes=(1,),
                    passed=False,
                    log_text="FAILED test_fixture - AssertionError\n1 failed\n",
                    tests_summary=DomainTestSummary(total=1, passed=0, failed=1, skipped=0),
                )
            )
        if cut == "cisl":
            monkeypatch.setattr(admin, "datetime", Later)
        return receipt

    def stage(root, args, *rest, **kwargs):
        result = git(root, args, *rest, **kwargs)
        if cut == "add" and args[0] == "add":
            monkeypatch.setattr(admin, "datetime", Later)
        return result

    monkeypatch.setattr(adapter, "_invoke_worker_with_guards", invoke)
    monkeypatch.setattr(worker, "_run_git", stage)
    monkeypatch.setattr(plan_runner, "run_cisl_container_snapshot_verifier", verify)
    with pytest.raises(ControllerError, match="containment"):
        run_approved_plan_lifecycle(path)
    assert verifications == ([] if cut == "worker" else ["verify"])
    assert calls == ["worker"] * (2 if cut == "inner" else 1)
    assert _git(repo, "rev-parse", "HEAD") == base
    assert b"return a + b" in (repo / "src/app.py").read_bytes()
    retained = slot.parents[2] / "audit/receipts/gas-aipc-001-worker-att-02/gas-aipc-001"
    assert len(list(retained.glob("cisl_pass_*_checkpoint.json"))) == len(calls)
    state, queue, ledger = _b14_read(slot)
    assert ledger["milestone_worker_invocations_consumed"] == 1 + len(calls)
    assert not state["completed_phases"]
    assert not queue["tasks"][0]["attempts"][-1]["gate_verdict"]
    with pytest.raises(ControllerError):
        run_approved_plan_lifecycle(path)
    assert _b14_read(slot) == (state, queue, ledger)
    assert len(calls) == (2 if cut == "inner" else 1)


@pytest.mark.parametrize("continuing", [False, True])
def test_b17_prior_evidence(tmp_path, monkeypatch, continuing):
    if continuing:
        original, slot, previous = _b14_closed(tmp_path, monkeypatch)
    else:
        original, slot = _legacy_b14(tmp_path, monkeypatch)
        previous = None
    path = _b14_grant(original, slot, monkeypatch, previous=previous)
    calls = _b14_cli(tmp_path, monkeypatch, "pass")
    receipts = slot.parents[2] / "audit/receipts"
    saved = _b14_read(slot)
    intent = slot / "administrative-01/operations" / ("continue.json" if previous else "close.json")
    for name in ("review-att-01", "worker-att-02", "review-att-02"):
        root = receipts / f"gas-aipc-001-{name}"
        member = root / "gas-aipc-001/cisl_pass_00_checkpoint.json"
        _write_lf(member, "pre-existing")
        with pytest.raises(ControllerError, match="evidence"):
            run_approved_plan_lifecycle(path)
        assert member.read_bytes() == b"pre-existing"
        assert not intent.exists() and saved == _b14_read(slot) and not calls
        root.rename(tmp_path / name)


@pytest.mark.parametrize("kind", ["grant", "containment"])
@pytest.mark.parametrize("cut", [1, 2, 3, 4])
def test_b17_slow_inventory(tmp_path, monkeypatch, kind, cut):
    from aipc.recovery import administrative as admin

    original, slot = _legacy_b14(tmp_path, monkeypatch)
    path = _b14_grant(original, slot, monkeypatch)
    before = _b14_read(slot)
    partial_check = admin._partial
    verify = admin.load_and_verify_milestone_authorization
    visits = []

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(minutes=11)

    def expired(auth):
        return verify(auth, now=datetime.now(UTC) + timedelta(minutes=20))

    def delay(plan):
        result = partial_check(plan)
        visits.append(1)
        if len(visits) == cut:
            if kind == "grant":
                monkeypatch.setattr(admin, "load_and_verify_milestone_authorization", expired)
            else:
                monkeypatch.setattr(admin, "datetime", Later)
        return result

    monkeypatch.setattr(admin, "_partial", delay)
    with pytest.raises(ControllerError):
        run_approved_plan_lifecycle(path)
    assert len(visits) == cut
    assert (slot / "administrative-01/operations/close.json").exists() == (cut > 1)
    after = _b14_read(slot)
    assert [a != b for a, b in zip(after, before, strict=True)] == [cut > 2, cut > 3, False]
    assert after[2]["milestone_worker_invocations_consumed"] == 1


@pytest.mark.parametrize("failure", [False, True])
def test_b17_cisl_expiry_receipt(tmp_path, monkeypatch, failure):
    from aipc.controller import plan_runner
    from aipc.recovery import administrative as admin

    original, slot, previous = _b14_closed(tmp_path, monkeypatch)
    path = _b14_grant(original, slot, monkeypatch, previous=previous)
    calls = _b14_cli(tmp_path, monkeypatch, "pass")
    returned = []

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(minutes=11)

    def expire(*args, **kwargs):
        receipt = _v142a_verify(*args, **kwargs)
        if failure:
            receipt = receipt.model_copy(
                update=dict(
                    passed=False,
                    exit_codes=(1,),
                    error_code="CONTAINER_CLEANUP_UNRESOLVED",
                    log_text="fixture cleanup incomplete",
                )
            )
        returned.append(receipt.model_dump(mode="json"))
        monkeypatch.setattr(admin, "datetime", Later)
        return receipt

    monkeypatch.setattr(plan_runner, "run_cisl_container_snapshot_verifier", expire)
    with pytest.raises(ControllerError, match="containment"):
        run_approved_plan_lifecycle(path)
    folder = slot.parents[2] / "audit/receipts/gas-aipc-001-worker-att-02/gas-aipc-001"
    artifact = folder / "cisl_pass_00_verification.json"
    payload = artifact.read_bytes()
    data = json.loads(payload)
    auth = MilestoneAuthorizationTrustContext.model_validate(
        json.loads(path.read_bytes())["milestone_trust_context"]
    )
    assert data.pop("authentication") == admin._mac(auth, data)
    assert data["receipt"] == returned[0]
    assert data["grant"] == auth.expected_record_sha256
    assert data["checkpoint"] == _b14_digest(folder / "cisl_pass_00_checkpoint.json")
    saved = _b14_read(slot)
    assert saved[2]["milestone_worker_invocations_consumed"] == 2
    with pytest.raises(ControllerError):
        run_approved_plan_lifecycle(path)
    assert calls == ["worker"] and saved == _b14_read(slot)
    assert artifact.read_bytes() == payload


@pytest.mark.parametrize("fault", ["race", "grant", "containment"])
def test_b17_before_dispatch(tmp_path, monkeypatch, fault):
    from aipc.recovery import administrative as admin

    original, slot, previous = _b14_closed(tmp_path, monkeypatch)
    path = _b14_grant(original, slot, monkeypatch, previous=previous)
    calls = _b14_cli(tmp_path, monkeypatch, "pass")
    real_dispatch = admin.dispatch_guard
    verify = admin.verify_successor
    load = admin.load_and_verify_milestone_authorization
    unexpected = slot.parents[2] / "audit/receipts/gas-aipc-001-review-att-02"
    snapshots = []

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(minutes=11)

    def delay(plan):
        verify(plan)
        if fault == "race":
            _write_lf(unexpected / "foreign", "untouched")
        elif fault == "grant":

            def expired(auth):
                return load(auth, now=datetime.now(UTC) + timedelta(minutes=20))

            patch.setattr(admin, "load_and_verify_milestone_authorization", expired)
        else:
            patch.setattr(admin, "datetime", Later)

    def dispatch(*args):
        snapshots.append(_b14_read(slot))
        patch.setattr(admin, "verify_successor", delay)
        return real_dispatch(*args)

    with monkeypatch.context() as patch:
        patch.setattr(admin, "dispatch_guard", dispatch)
        with pytest.raises(ControllerError):
            run_approved_plan_lifecycle(path)
    assert snapshots == [_b14_read(slot)]
    assert not calls and snapshots[0][2]["milestone_worker_invocations_consumed"] == 1
    if fault == "race":
        with pytest.raises(ControllerError, match="evidence"):
            run_approved_plan_lifecycle(path)
        assert not calls and snapshots == [_b14_read(slot)]
        assert (unexpected / "foreign").read_bytes() == b"untouched"
        unexpected.rename(tmp_path / "foreign")
        assert run_approved_plan_lifecycle(path)["gate_outcome"] == "PASS"
        assert calls == ["worker", "reviewer"]


def test_b17_worker_checkpoint_race(tmp_path, monkeypatch):
    from aipc.adapters import subscription_worker as worker
    from aipc.review.subscription_reviewer_gate import SubscriptionReviewerGateError

    original, slot, previous = _b14_closed(tmp_path, monkeypatch)
    path = _b14_grant(original, slot, monkeypatch, previous=previous)
    calls = _b14_cli(tmp_path, monkeypatch, "pass")
    adapter = worker.AntigravitySubscriptionWorkerAutomation
    write = adapter._save_cisl_pass_checkpoint
    folder = slot.parents[2] / "audit/receipts/gas-aipc-001-worker-att-02/gas-aipc-001"
    artifact = folder / "cisl_pass_00_checkpoint.json"

    def race(*args, **kwargs):
        _write_lf(artifact, "immutable")
        return write(*args, **kwargs)

    monkeypatch.setattr(adapter, "_save_cisl_pass_checkpoint", race)
    with pytest.raises(SubscriptionReviewerGateError, match="overwrite"):
        run_approved_plan_lifecycle(path)
    assert artifact.read_bytes() == b"immutable" and calls == ["worker"]
    assert _b14_read(slot)[2]["milestone_worker_invocations_consumed"] == 2
    with pytest.raises(ControllerError):
        run_approved_plan_lifecycle(path)
    assert artifact.read_bytes() == b"immutable" and calls == ["worker"]


@pytest.mark.parametrize("cut", ["ledger", "queue", "reviewer"])
@pytest.mark.parametrize("kind", ["containment", "grant"])
def test_b19_expiry_during_dispatch(tmp_path, monkeypatch, cut, kind):
    from aipc.controller import plan_runner, repair_budget, task_queue
    from aipc.recovery import administrative as admin
    from aipc.review import subscription_reviewer_gate as gate

    original, slot, previous = _b14_closed(tmp_path, monkeypatch)
    path = _b14_grant(original, slot, monkeypatch, previous=previous)
    calls = _b14_cli(tmp_path, monkeypatch, "pass")
    load_grant = admin.load_and_verify_milestone_authorization
    checkout = plan_runner.verify_external_checkout
    binary_matches = gate.codex_binary_matches
    before = []

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(minutes=11)

    def expire():
        assert not before
        before.append(_b14_read(slot))
        if kind == "containment":
            monkeypatch.setattr(admin, "datetime", Later)
        else:
            monkeypatch.setattr(
                admin,
                "load_and_verify_milestone_authorization",
                lambda auth: load_grant(auth, now=datetime.now(UTC) + timedelta(minutes=20)),
            )

    def slow_checkout(*args, **kwargs):
        result = checkout(*args, **kwargs)
        if not before:
            expire()
        return result

    def slow_digest(pin):
        result = binary_matches(pin)
        assert result
        if not before:
            expire()
        return result

    if cut == "reviewer":
        prompt = gate._assemble_defensive_reviewer_prompt

        def prepare(request):
            result = prompt(request)
            monkeypatch.setattr(gate, "codex_binary_matches", slow_digest)
            return result

        monkeypatch.setattr(gate, "_assemble_defensive_reviewer_prompt", prepare)
    else:
        owner, method = (
            (repair_budget.DurableRepairBudgetLedger, "reserve_attempt_budget")
            if cut == "ledger"
            else (task_queue.PersistentTaskQueue, "begin_dispatch")
        )
        native = getattr(owner, method)

        def prepare_dispatch(*args, **kwargs):
            monkeypatch.setattr(plan_runner, "verify_external_checkout", slow_checkout)
            return native(*args, **kwargs)

        monkeypatch.setattr(owner, method, prepare_dispatch)

    with pytest.raises(ControllerError):
        run_approved_plan_lifecycle(path)
    assert calls == (["worker"] if cut == "reviewer" else [])
    assert before == [_b14_read(slot)]
    _, queue, ledger = before[0]
    assert queue["tasks"][0]["current_attempt"] == (2 if cut == "reviewer" else 1)
    assert ledger["milestone_worker_invocations_consumed"] == (2 if calls else 1)


def _b20_expire(patch, grant):
    from aipc.recovery import administrative as admin

    if grant:
        load = admin.load_and_verify_milestone_authorization
        patch.setattr(
            admin,
            "load_and_verify_milestone_authorization",
            lambda auth: load(auth, now=datetime.now(UTC) + timedelta(minutes=20)),
        )
    else:

        class Later(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.now(tz) + timedelta(minutes=11)

        patch.setattr(admin, "datetime", Later)


@pytest.mark.parametrize(
    "target,ordinal,grant",
    [
        ("close", 1, True),
        ("project", 1, False),
        ("queue", 1, True),
        ("ledger", 1, False),
        ("continue", 1, False),
        ("dispatch", 2, True),
        ("running", 3, False),
        ("invocation", 3, False),
        ("invocation", 3, True),
        ("review_state", 2, False),
    ],
)
def test_b20_atomic_expiry(tmp_path, monkeypatch, target, ordinal, grant):
    from aipc.storage import json_store

    resume = target not in {"close", "project", "queue", "ledger"}
    if resume:
        original, slot, previous = _b14_closed(tmp_path, monkeypatch)
    else:
        original, slot = _legacy_b14(tmp_path, monkeypatch)
        previous = None
    path = _b14_grant(original, slot, monkeypatch, previous=previous)
    calls = _b14_cli(tmp_path, monkeypatch, "pass")
    project, queue, ledger = _b14_state(slot)
    destination = {
        "project": project,
        "review_state": project,
        "queue": queue,
        "running": queue,
        "ledger": ledger,
        "dispatch": ledger,
        "invocation": ledger,
    }.get(target, slot / "administrative-01/operations" / f"{target}.json")
    paths = {*_b14_state(slot), destination}

    def snapshot():
        return {p: p.read_bytes() if p.exists() else None for p in paths}

    temporary = json_store.tempfile.NamedTemporaryFile
    sync = json_store.os.fsync
    owned = []
    before = []

    def prepare(*args, **kwargs):
        stream = temporary(*args, **kwargs)
        if (
            kwargs.get("prefix") == f".{destination.name}."
            and Path(kwargs["dir"]) == destination.parent
        ):
            owned.append(stream)
            if len(owned) == ordinal and grant:
                before.append(snapshot())
                _b20_expire(patch, True)
        return stream

    def flush(fd):
        sync(fd)
        if len(owned) == ordinal and not owned[-1].closed and owned[-1].fileno() == fd:
            assert Path(owned[-1].name).stat().st_size
            if not grant:
                before.append(snapshot())
                _b20_expire(patch, False)

    with monkeypatch.context() as patch:
        patch.setattr(json_store.tempfile, "NamedTemporaryFile", prepare)
        patch.setattr(json_store.os, "fsync", flush)
        with pytest.raises(ControllerError):
            run_approved_plan_lifecycle(path)
    assert before == [snapshot()]
    assert len(owned) == ordinal
    assert all(not Path(file.name).exists() for file in owned)
    assert calls == (["worker"] if target == "review_state" else [])
    assert _b14_read(slot)[2]["milestone_worker_invocations_consumed"] == 1 + len(calls)
    if target == "project":
        assert run_approved_plan_lifecycle(path)["settlement"] == "ADMINISTRATIVELY_CLOSED"
        assert not calls


@pytest.mark.parametrize("point", ["reserved", "digest", "grant"])
def test_b20_denied_before_worker_launch(tmp_path, monkeypatch, point):
    from aipc.adapters import subscription_qualification
    from aipc.controller.repair_budget import DurableRepairBudgetLedger

    original, slot, previous = _b14_closed(tmp_path, monkeypatch)
    path = _b14_grant(original, slot, monkeypatch, previous=previous)
    calls = _b14_cli(tmp_path, monkeypatch, "pass")
    native = DurableRepairBudgetLedger.reserve_worker_invocation
    matches = subscription_qualification.codex_binary_matches
    snapshots = []
    checked = []

    def digest(binding):
        verified = matches(binding)
        assert verified
        checked.append(verified)
        if len(checked) == 2:
            _b20_expire(patch, point == "grant")
        return verified

    def reserve(*args, **kwargs):
        decision = native(*args, **kwargs)
        assert decision.allowed and not decision.idempotent_replay
        snapshots.append(_b14_read(slot))
        if point == "reserved":
            _b20_expire(patch, False)
        else:
            patch.setattr(subscription_qualification, "codex_binary_matches", digest)
        return decision

    with monkeypatch.context() as patch:
        patch.setattr(DurableRepairBudgetLedger, "reserve_worker_invocation", reserve)
        with pytest.raises(ControllerError):
            run_approved_plan_lifecycle(path)
    assert point == "reserved" or len(checked) == 2
    assert not calls and snapshots == [_b14_read(slot)]
    ledger = snapshots[0][2]
    assert ledger["milestone_worker_invocations_consumed"] == 2
    entry = ledger["reservations"][
        ledger["event_to_reservation"]["cisl-inv-gas-aipc-001-att-02-pass-00"]
    ]
    assert entry["status"] == "RESERVED" and entry["consumed_at"] is None
    with pytest.raises(ControllerError):
        run_approved_plan_lifecycle(path)
    assert not calls and snapshots == [_b14_read(slot)]


def test_b20_launched_failure_keeps_charge(tmp_path, monkeypatch):
    original, slot, previous = _b14_closed(tmp_path, monkeypatch)
    path = _b14_grant(original, slot, monkeypatch, previous=previous)
    calls = _b14_cli(tmp_path, monkeypatch, "missing")
    with pytest.raises(ControllerError, match="Worker model"):
        run_approved_plan_lifecycle(path)
    ledger = _b14_read(slot)[2]
    assert calls == ["worker"] and ledger["milestone_worker_invocations_consumed"] == 2
    key = ledger["event_to_reservation"]["cisl-inv-gas-aipc-001-att-02-pass-00"]
    assert ledger["reservations"][key]["status"] == "INTERRUPTED"
    assert ledger["reservations"][key]["consumed_at"] is not None


@pytest.mark.parametrize("pending", [False, True])
@pytest.mark.parametrize("grant", [False, True])
def test_b21_terminal_expiry(tmp_path, monkeypatch, pending, grant):
    from aipc.controller import plan_runner
    from aipc.storage import json_store

    original, slot, previous = _b14_closed(tmp_path, monkeypatch)
    path = _b14_grant(original, slot, monkeypatch, previous=previous)
    calls = _b14_cli(tmp_path, monkeypatch, "pass")
    project = _b14_state(slot)[0]
    if pending:

        def stop(*args, **kwargs):
            raise OSError("before phase completion")

        with monkeypatch.context() as patch:
            patch.setattr(plan_runner, "_transition_project_terminal", stop)
            with pytest.raises(OSError, match="before phase completion"):
                run_approved_plan_lifecycle(path)

    temporary = json_store.tempfile.NamedTemporaryFile
    sync = json_store.os.fsync
    prepared = []
    before = []

    def open_temp(*args, **kwargs):
        stream = temporary(*args, **kwargs)
        if (
            len(calls) == 2
            and kwargs.get("prefix") == f".{project.name}."
            and Path(kwargs["dir"]) == project.parent
        ):
            prepared.append(stream)
        return stream

    def expire(fd):
        sync(fd)
        if len(prepared) == 1 and not prepared[-1].closed and prepared[-1].fileno() == fd:
            before.append([f.read_bytes() for f in _b14_state(slot)])
            _b20_expire(patch, grant)

    with monkeypatch.context() as patch:
        patch.setattr(json_store.tempfile, "NamedTemporaryFile", open_temp)
        patch.setattr(json_store.os, "fsync", expire)
        with pytest.raises(ControllerError):
            run_approved_plan_lifecycle(path)
    assert before == [[f.read_bytes() for f in _b14_state(slot)]]
    assert all(not Path(f.name).exists() for f in prepared)
    assert not json_store._replacement_checks.get()
    assert len(prepared) == 1
    result = run_approved_plan_lifecycle(path)
    assert result["reconciled_completion"] and result["project_status"] == "RUNNING"
    assert _b14_read(slot)[0]["completed_phases"] == ["phase-s0"]
    assert not json_store._replacement_checks.get()
    assert calls == ["worker", "reviewer"]
    assert _b14_read(slot)[2]["milestone_worker_invocations_consumed"] == 2


def test_b21_execution_local_guard(tmp_path):
    import asyncio
    from contextvars import Context, copy_context

    from aipc.domain.errors import StateError
    from aipc.storage import json_store

    path = tmp_path / "project_state.json"
    other = tmp_path / "other" / path.name
    write = json_store.write_json_atomic
    calls = []

    def reject():
        calls.append("guard")
        raise ControllerError("denied")

    contexts = []
    guard_errors = []

    def cancel_inside_guard():
        with json_store.guard_replacement(path, reject):
            contexts.append(copy_context())
            write(other, {})
            Context().run(write, path, {"old": True})
            try:
                write(path, {}, before_replace=lambda: calls.append("explicit"))
            except ControllerError as exc:
                guard_errors.append(exc)
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        cancel_inside_guard()
    assert len(guard_errors) == 1 and "denied" in str(guard_errors[0])
    assert calls == ["explicit", "guard"]
    assert json_store.load_json(path) == {"old": True}
    assert not json_store._replacement_checks.get()
    with pytest.raises(StateError):
        contexts[0].run(write, path, {})
    write(path, {"new": True})
    assert json_store.load_json(path) == {"new": True}
    assert not list(tmp_path.rglob("*.tmp"))


@pytest.mark.parametrize("launched", [False, True])
def test_b22_administrative_worker_cancel(tmp_path, monkeypatch, launched):
    import asyncio
    import sys

    from aipc.controller import plan_runner

    original, slot, previous = _b14_closed(tmp_path, monkeypatch)
    path = _b14_grant(original, slot, monkeypatch, previous=previous)
    native = asyncio.create_subprocess_exec
    work = tmp_path / "successor/src/app.py"
    initial = work.read_bytes()
    children = []
    entered = []

    async def spawn(*argv, **kwargs):
        assert "--output-schema" not in argv and not entered
        entered.append(True)
        if not launched:
            raise asyncio.CancelledError
        owner = asyncio.current_task()
        child = (
            "import sys,time,pathlib;sys.stdin.buffer.read();"
            "pathlib.Path('src/app.py').write_bytes(b'# partial');"
            "print('edited', flush=True);time.sleep(15)"
        )
        proc = await native(sys.executable, "-B", "-c", child, **kwargs)
        children.append(proc)
        feed = proc.stdout.feed_data

        def edited(data):
            feed(data)
            if not owner.cancelling():
                owner.cancel()

        proc.stdout.feed_data = edited
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(plan_runner, "run_cisl_container_snapshot_verifier", _v142a_verify)
    with pytest.raises(asyncio.CancelledError):
        run_approved_plan_lifecycle(path)
    assert entered == [True] and len(children) == int(launched)
    assert all(child.returncode is not None for child in children)
    state, queue, ledger = saved = _b14_read(slot)
    assert not state["completed_phases"] and not queue["tasks"][0]["attempts"][-1]["gate_verdict"]
    assert ledger["milestone_worker_invocations_consumed"] == 2
    key = ledger["event_to_reservation"]["cisl-inv-gas-aipc-001-att-02-pass-00"]
    row = ledger["reservations"][key]
    assert row["status"] == "RESERVED" and row["consumed_at"] is None
    root = slot.parents[2] / "audit/receipts/gas-aipc-001-worker-att-02"
    evidence = {f.name: f.read_bytes() for f in root.rglob("*") if f.is_file()}
    if launched:
        assert evidence["interrupted-stdout.bin"].strip() == b"edited"
        assert evidence["interrupted-stderr.bin"] == b""
    assert all(b"CANCELLED" not in raw for raw in evidence.values())
    with pytest.raises(ControllerError):
        run_approved_plan_lifecycle(path)
    assert saved == _b14_read(slot) and entered == [True]
    assert evidence == {f.name: f.read_bytes() for f in root.rglob("*") if f.is_file()}
    assert work.read_bytes() == (b"# partial" if launched else initial)
