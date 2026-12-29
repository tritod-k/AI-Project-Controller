"""Regression and contract tests for AIPC v1.4.1 PTM-3 closure."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import secrets
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml

import aipc.controller as ctrl
from aipc.adapters import subscription_qualification as sq
from aipc.adapters import subscription_worker as sw
from aipc.adapters.gemini import antigravity_transport as at
from aipc.adapters.gemini import doctor as gdoc
from aipc.controller import milestone_authorization as ma
from aipc.controller import plan_runner as pr
from aipc.controller import repair_budget as rb
from aipc.controller import self_dev_runner as sdr
from aipc.controller import task_queue as tq
from aipc.controller.errors import ControllerError
from aipc.domain import enums as de
from aipc.domain import models as dm
from aipc.evidence.native_verification import git_read
from aipc.hardening.env_isolation import build_sanitized_child_env
from aipc.project import scaffolding as scaf
from aipc.review import bootstrap as rboot
from aipc.review import gate as rgate
from aipc.review import governance_policy as gp
from aipc.review import models as rmod
from aipc.review import reviewer as rrev
from aipc.review import trusted_acceptance_harness as tah


def test_cleanup_owner_is_stable_for_the_admitted_attempt() -> None:
    first = SimpleNamespace(attempt_id="attempt-01", operation_id="repair-01")
    second = SimpleNamespace(attempt_id="attempt-02", operation_id="repair-02")
    owner = sw._cleanup_owner_turn("approval-01", "task-01", first)
    assert owner == sw._cleanup_owner_turn("approval-01", "task-01", first)
    assert owner != sw._cleanup_owner_turn("approval-01", "task-01", second)
    assert owner != sw._cleanup_owner_turn("approval-02", "task-01", first)


def test_ptm3_execution_nodes_match_the_complete_manifest() -> None:
    first, second = "tests/unit/check.py::test_first", "tests/unit/check.py::test_second"
    approved = {"AC-first": (first,), "AC-second": (second,)}
    assert tah._ptm3_criterion_execution_nodes(approved, None) == approved
    assert (
        tah._ptm3_criterion_execution_nodes(approved, {"AC-second": [second], "AC-first": first})
        == approved
    )
    for selected in (
        {},
        {"AC-first": first},
        {"AC-first": second, "AC-second": second},
        {**approved, "AC-other": (first,)},
    ):
        with pytest.raises(ValueError, match="criterion_test_nodes"):
            tah._ptm3_criterion_execution_nodes(approved, selected)


@pytest.mark.parametrize(
    ("execution", "expected"),
    [
        ({}, True),
        ({"exit_code": 0, "failed": 0, "errors": 0}, True),
        ({"exit_code": 1}, False),
        ({"failed": 1}, False),
        ({"errors": 1}, False),
        ({"exit_code": False}, False),
        ({"failed": "0"}, False),
    ],
)
def test_ptm3_delta_execution_fields_must_be_consistent(execution, expected) -> None:
    assert (
        tah._ptm3_delta_json_passed({"status": "PASS", "verified": True, **execution}) is expected
    )


def _fixture_advisory_records(revision: str) -> tuple[rmod.PTM3AdvisoryReviewRecord, ...]:
    return tuple(
        rmod.PTM3AdvisoryReviewRecord(
            invocation_number=number,
            provider="fixture-provider",
            model="fixture-model",
            session_id=f"fixture-session-{number}",
            independence_level="reduced_independence",
            reviewed_revision=revision,
            review_scope="Synthetic PTM-3 advisory evidence",
            outcome="FINDINGS_REPORTED",
            receipt_sha256=hashlib.sha256(f"fixture-review-{number}".encode()).hexdigest(),
        )
        for number in range(1, 6)
    )


def test_ptm3_advisory_record_coverage_requires_one_through_five() -> None:
    reviews = _fixture_advisory_records("a" * 40)
    assert tah._ptm3_advisory_review_blocker(reviews) is None
    assert tah._ptm3_advisory_review_blocker(tuple(reversed(reviews))) is None
    for incomplete in ((), reviews[:-1], (*reviews[:2], *reviews[3:])):
        assert tah._ptm3_advisory_review_blocker(incomplete) == "ADVISORY_REVIEW_RECORDS_INCOMPLETE"
    assert (
        tah._ptm3_advisory_review_blocker((*reviews, reviews[0]))
        == "ADVISORY_REVIEW_BUDGET_EXCEEDED"
    )


@pytest.mark.parametrize("field", ["receipt_sha256", "session_id"])
def test_ptm3_advisory_record_coverage_rejects_reused_identity(field: str) -> None:
    reviews = _fixture_advisory_records("a" * 40)
    reused = _up(reviews[-1], **{field: getattr(reviews[0], field)})
    assert (
        tah._ptm3_advisory_review_blocker((*reviews[:-1], reused))
        == "ADVISORY_REVIEW_IDENTITY_DUPLICATE"
    )


def _git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull, GIT_TERMINAL_PROMPT="0")
    return env


def _git(cwd: Path, *args: str, env: dict[str, str] | None = None) -> str:
    return subprocess.check_output(
        ["git", *args], cwd=cwd, env=env or _git_env(), text=True
    ).strip()


def _git_init_commit(repo: Path, files: dict[str, str]) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        (t := repo / rel).parent.mkdir(parents=True, exist_ok=True)
        t.write_bytes(content.replace("\r\n", "\n").encode("utf-8"))
    env = _git_env()
    for a in (
        ("init", "-b", "main"),
        ("config", "core.autocrlf", "false"),
        ("config", "user.name", "Test Owner"),
        ("config", "user.email", "owner@example.invalid"),
    ):
        _git(repo, *a, env=env)
    return _git_commit_all(repo, "initial", env=env)


def _git_commit_all(repo: Path, msg: str, *, env: dict[str, str] | None = None) -> str:
    re = env or _git_env()
    _git(repo, "add", ".", env=re)
    _git(repo, "commit", "-m", msg, env=re)
    return _git(repo, "rev-parse", "HEAD", env=re)


def _jw(p: Path, obj: object) -> str:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj), encoding="utf-8")
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _make_project_yaml(
    p_id: str, ws: Path, ph: str = "p1", ac: str = "ac-1", ret: int = 0
) -> bytes:
    return (
        f"schema_version: '1.0'\nproject:\n  id: {p_id}\n  name: {p_id}\n"
        f"  workspace: {json.dumps(str(ws))}\ncontroller:\n  max_phase_retries: {ret}\n"
        "  stop_on_blocked: true\nagents:\n  planner: codex-planner\n"
        "  worker: aipc-implementation-worker\n  reviewer: aipc-native-fresh-readonly-reviewer\n"
        f"phases:\n- id: {ph}\n  name: {ph}\n  objective: Do work\n  depends_on: []\n"
        f"  acceptance_criteria:\n  - id: {ac}\n    statement: pass\n    required: true\n"
    ).encode()


def _task_req(task_id: str, proj: str, phase: str, ws: Path, **kw) -> dm.TaskRequest:
    d = {"schema_version": "1.0", "task_id": task_id, "project_id": proj, "phase_id": phase}
    d.update(attempt=1, task_type="implementation", prompt="work", workspace=str(ws))
    d.update(allowed_tools=["filesystem"], forbidden_actions=kw.pop("forbidden_actions", ["shell"]))
    return dm.TaskRequest(timeout_seconds=60, **{**d, **kw})


def _policy_ctx(
    pol_p, raw_pol, ext, ex, app_p, app_id, p_id, m_id, auth=None
) -> gp.PolicyTrustContext:
    d = {"policy_path": pol_p.resolve(), "expected_sha256": hashlib.sha256(raw_pol).hexdigest()}
    d.update(trusted_external_root=ext.resolve(), excluded_roots=tuple(p.resolve() for p in ex))
    d.update(approval_path=app_p.resolve(), expected_approval_id=app_id, expected_owner="K.TRITOD")
    return gp.PolicyTrustContext(
        expected_project_id=p_id, expected_milestone_id=m_id, milestone_trust_context=auth, **d
    )


def _setup_cisl_ledger(tmp_path: Path, *, per_task: int = 3, per_milestone: int = 8):
    (ext := tmp_path / "ext_cisl").mkdir(parents=True, exist_ok=True)
    cand = tmp_path / "cand_repo"
    tm = "from src.mod import add\n\ndef test_add() -> None:\n    assert add(1, 2) == 3\n"
    _git_init_commit(
        cand,
        {
            "src/mod.py": "def add(a: int, b: int) -> int:\n    return a + b\n",
            "tests/test_mod.py": tm,
        },
    )
    pol = gp.default_review_governance_policy(owner="K.TRITOD").model_dump(mode="json")
    pol["repair_budget"].update(
        default_auto_code_repairs_per_task=per_task,
        total_auto_code_repairs_per_milestone=per_milestone,
    )
    raw_pol = yaml.safe_dump(pol, sort_keys=False).encode("utf-8")
    (pol_p := ext / "policy.yaml").write_bytes(raw_pol)
    ev_d = {
        "approval_id": "c6-ptm3-001",
        "project_id": "aipc",
        "milestone_id": "milestone-c6",
        "decision": "APPROVED",
    }
    ev_d.update(
        authorized_by="K.TRITOD", baseline_commit_sha="a66d19f2dbf3fe806317472c5599b2e0a381175e"
    )
    ev_obj = ctrl.MilestoneAuthorizationEvidence(
        authorized_workstreams=("cisl01", "cisl02", "cisl03"), **ev_d
    )
    ctrl.persist_milestone_authorization_evidence(app_p := ext / "approval.json", ev_obj)
    t_ctx = _policy_ctx(pol_p, raw_pol, ext, (cand,), app_p, "c6-ptm3-001", "aipc", "milestone-c6")
    rb.DurableRepairBudgetLedger(lp := ext / "ledger.json").initialize(
        loaded_policy=rb.load_policy_trust_context(t_ctx),
        registered_roots=["task-cisl"],
        trust_context=t_ctx,
    )
    return t_ctx, lp, cand, ext / "state"


def _qual_report(*, for_plan: bool = False) -> sq.ProviderRuntimeQualificationReport:
    r = gdoc.AntigravityQualificationResult(
        qualified=True,
        version="1.5.20",
        reason="ok",
        cli_compatible=True,
        sandbox_verified=False,
        effective_security_verified=True,
    )
    q = sq.qualify_antigravity_subscription_runtime(
        oauth_present_override=True, qualification_override=r
    )
    if not for_plan:
        return q
    return _up(
        q,
        supported_model_ids=("gemini-4-hydrogen-medium",),
        model_eligibility={"gemini-4-hydrogen-medium": "QUALIFIED"},
    )


def _docker_stub(mode: str, *, img: str = "", real_run=None, ok_out: str = ""):
    def _stub(cmd, *args, **kwargs):
        if ok_out and mode == "ok":
            return subprocess.CompletedProcess(cmd, 0, stdout=ok_out, stderr="")
        if not cmd or cmd[0] != "docker":
            return real_run(cmd, *args, **kwargs)
        if cmd[1:3] == ["image", "inspect"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=img + "\n", stderr="")
        if cmd[1] == "run":
            if mode == "kb":
                raise KeyboardInterrupt("simulated interrupt")
            if mode == "oserror":
                raise OSError("container pipe lost")
            if mode in ("rc125", "sig9"):
                return subprocess.CompletedProcess(
                    cmd, 125 if mode == "rc125" else -9, stdout="", stderr="fail"
                )
            raise subprocess.TimeoutExpired(cmd, 1)
        if cmd[1] == "rm":
            if mode == "unresolved_err":
                raise OSError("docker daemon hung during rm")
            return subprocess.CompletedProcess(
                cmd, 0 if mode == "confirmed" else 1, stdout="", stderr="rm err"
            )
        if cmd[1] == "inspect":
            if mode == "unresolved_err":
                raise subprocess.TimeoutExpired(cmd, 10)
            ok = mode == "confirmed"
            return subprocess.CompletedProcess(
                cmd,
                1 if ok else 0,
                stdout="" if ok else "running\n",
                stderr="No such object" if ok else "",
            )
        raise AssertionError(f"unexpected docker command: {cmd}")

    return _stub


def test_ptm2_11_01_git_helpers_sanitize_credentials_and_case_insensitive_git_vars(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    head_sha = _git_init_commit(repo, {"README.md": "clean\n"})
    seen_envs: list[dict[str, str]] = []

    def _cap(ret):
        return lambda cmd, **kw: (seen_envs.append(dict(kw.get("env") or {})), ret(cmd))[1]

    bad = (
        "GEMINI_API_KEY",
        "OPENAI_API_KEY",
        "AIPC_HMAC_KEY",
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "EXTRA_UNRELATED_VAR",
        "GIT_DIR",
        "GIT_INDEX_FILE",
    )
    cred_env = {
        **dict.fromkeys(bad[:6], "x"),
        "git_config_global": "/tmp/a-gc",
        "Git_Dir": "/tmp/a-gd",
        "GIT_INDEX_FILE": "/tmp/a-idx",
    }
    p_run = _cap(
        lambda c: subprocess.CompletedProcess(c, 0, stdout=(head_sha + "\n").encode(), stderr=b"")
    )
    with patch.dict(os.environ, cred_env, clear=False):
        with patch("aipc.evidence.native_verification.subprocess.run", side_effect=p_run):
            assert git_read(repo, "rev-parse", "HEAD").decode().strip() == head_sha
        with patch(
            "aipc.controller.plan_runner.subprocess.check_output",
            side_effect=_cap(lambda _c: head_sha + "\n"),
        ):
            assert pr._git_clean_run(repo, "rev-parse", "HEAD") == head_sha
    assert len(seen_envs) == 2
    for env in seen_envs:
        upper = {k.upper() for k in env}
        assert all(k not in upper for k in bad)
        assert env["GIT_CONFIG_GLOBAL"] == os.devnull
        assert env["GIT_CONFIG_SYSTEM"] == os.devnull and env["GIT_TERMINAL_PROMPT"] == "0"
    with patch.dict(os.environ, cred_env, clear=False):
        assert git_read(repo, "rev-parse", "HEAD").decode().strip() == head_sha
        assert pr._git_clean_run(repo, "rev-parse", "HEAD") == head_sha


@contextlib.contextmanager
def _mock_docker_harness(side_effect):
    with (
        patch("aipc.review.trusted_acceptance_harness.shutil.which", return_value="docker"),
        patch("aipc.review.trusted_acceptance_harness.subprocess.run", side_effect=side_effect),
    ):
        yield


def test_ptm2_11_02_criterion_timeout_distinguishes_confirmed_removal_from_unresolved(
    tmp_path: Path,
) -> None:
    repo, priv = tmp_path / "repo", tmp_path / "priv"
    priv.mkdir()
    node = "tests/acceptance/test_ok.py::test_ok"
    sha = _git_init_commit(
        repo,
        {"tests/acceptance/test_ok.py": "def test_ok() -> None:\n    assert sum([1, 2]) == 3\n"},
    )
    img = "sha256:" + "a" * 64
    md = {"project_id": "p-cont", "milestone_id": "milestone-c", "workspace": repo}
    md.update(
        protected_rel_paths=("tests/acceptance/test_ok.py",), required_criterion_ids=("AC-1",)
    )
    md.update(criterion_test_nodes={"AC-1": (node,)}, trusted_manifest_file=priv / "manifest.json")
    manifest = tah.build_trusted_harness_manifest(
        execution_backend="docker_container", approved_container_image=img, **md
    )
    san, real_run = build_sanitized_child_env(), subprocess.run
    t_rel = "tests/acceptance/test_ok.py"
    call_kw = {"execution_root": repo, "norm_test_file": t_rel, "test_node_id": node}
    call_kw.update(
        test_file_sha256=manifest.pinned_file_sha256[t_rel], approved_container_image=img
    )
    call_kw.update(sanitized_env=san, timeout_seconds=1, criterion_id="AC-1", candidate_sha=sha)

    with _mock_docker_harness(_docker_stub("confirmed", img=img, real_run=real_run)):
        rc, log, _, _, cstatus, uname = tah._run_container_criterion_node(**call_kw)
    assert rc == 124 and cstatus == "confirmed_removed" and uname is None
    assert "CONTAINER_CRITERION_TIMEOUT" in log and "CLEANUP_CONFIRMED_REMOVED" in log

    validator = tah.TrustedAcceptanceHarnessValidator()
    crit_kw = {"manifest": manifest, "workspace": repo, "candidate_sha": sha}
    crit_kw.update(phase_id="p1", task_id="t1")
    with _mock_docker_harness(_docker_stub("unresolved", img=img, real_run=real_run)):
        receipts = validator.execute_and_record_criteria(**crit_kw, attempt=1)
    assert len(receipts) == 1 and not receipts[0].passed and receipts[0].exit_code == 125
    assert receipts[0].cleanup_status == "unresolved_cleanup"
    marker = priv / "unresolved_container_cleanup.json"
    m_data = json.loads(marker.read_text(encoding="utf-8"))
    assert m_data["container_name"] == receipts[0].unresolved_container_name
    assert m_data["requires_commander_reconciliation"]
    with pytest.raises(ValueError, match="CONTAINER_CLEANUP_UNRESOLVED"):
        validator.execute_and_record_criteria(**crit_kw, attempt=1)
    marker.unlink()
    with _mock_docker_harness(_docker_stub("kb", img=img, real_run=real_run)):
        with pytest.raises(KeyboardInterrupt):
            tah._run_container_criterion_node(marker_dirs=(priv,), **call_kw)
    assert marker.is_file()
    for mode in ("rc125", "sig9"):
        marker.unlink()
        with _mock_docker_harness(_docker_stub(mode, img=img, real_run=real_run)):
            out_r = tah._run_container_criterion_node(marker_dirs=(priv,), **call_kw)
        assert (out_r[0], out_r[4]) == (125, "unresolved_cleanup") and marker.is_file()
    marker.unlink()

    keyring = tah.TrustedExecutionKeyring.load_or_create(priv / "keyring.json")
    ld = {"criterion_id": "AC-1", "candidate_sha": sha, "manifest_digest": manifest.manifest_digest}
    ld["test_node_id"] = node
    legacy_rec = tah.CriterionExecutionReceipt(
        passed=False, exit_code=124, phase_id="p1", task_id="t1", attempt=1, **ld
    )
    assert "cleanup_status" not in legacy_rec.model_dump(mode="json")
    key_id, mac = keyring.sign(manifest, legacy_rec)
    assert keyring.verify(manifest, legacy_rec, key_id=key_id, controller_mac=mac) is True
    for fld, val in (
        ("cleanup_status", "unresolved_cleanup"),
        ("unresolved_container_name", "aipc-crit-x"),
    ):
        assert (
            keyring.verify(
                manifest, _up(legacy_rec, **{fld: val}), key_id=key_id, controller_mac=mac
            )
            is False
        )


def test_ptm2_11_02_cisl_timeout_confirmed_vs_unresolved_and_no_extra_worker_or_reservation(
    tmp_path: Path,
) -> None:
    trust_ctx, ledger_path, repo, state_root = _setup_cisl_ledger(tmp_path, per_task=3)
    ok_out = (
        "__AIPC_COPY_OVERHEAD_MS__=12.0\ntests/test_mod.py::test_add PASSED\n"
        "1 passed\n__AIPC_EXIT_CODES__=[0]\n"
    )

    def _cisl(cmds, turn_id: str, mode: str):
        return at.run_cisl_container_snapshot_verifier(
            repo,
            cmds,
            turn_id=turn_id,
            state_root=state_root,
            subprocess_runner=_docker_stub(mode, ok_out=ok_out),
            docker_checker=lambda **_kw: {"qualified": True, "executable": "docker"},
        )

    confirmed = _cisl(["python3 -m pytest -q"], "turn-ok-timeout", "confirmed")
    assert not confirmed.passed and confirmed.error_code == "CONTAINER_TIMEOUT"
    assert "cleanup confirmed removed" in confirmed.log_text
    assert not (state_root / "unresolved_container_cleanup.json").exists()
    worker_calls = 0

    async def invoker(_task, _cfg, _env, model):
        nonlocal worker_calls
        worker_calls += 1
        (repo / "src" / "mod.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b + 0\n",
            encoding="utf-8",
            newline="\n",
        )
        return sw.WorkerInvocationResponse(session_id=f"s-{worker_calls}", model_used=model)

    cd = {"candidate_worktree": str(repo), "evidence_output_dir": str(tmp_path / "ev")}
    cd.update(in_scope_paths=("src/",), enable_cisl_inner_loop=True, max_inner_correction_passes=2)
    cd.update(validation_commands=("python3 -m pytest -q",), budget_ledger_path=str(ledger_path))
    cd.update(
        policy_trust_context=trust_ctx.model_dump(mode="json"), explicit_root_task="task-cisl"
    )
    cfg = sw.SubscriptionWorkerConfig(**cd)
    auto = sw.AntigravitySubscriptionWorkerAutomation(
        cfg,
        qualification_report=_qual_report(),
        worker_invoker=invoker,
        cisl_verifier=lambda _ws, cmds, **_kw: _cisl(cmds, "turn-stuck-01", "unresolved_err"),
    )
    cisl_task = _task_req(
        "task-cisl", "aipc", "cisl02", repo, forbidden_actions=["shell", "git", "network", "mcp"]
    )
    outcome = asyncio.run(auto.execute_worker_task(cisl_task))
    assert worker_calls == 1 and outcome.agent_result.status == de.AgentStatus.FAILED
    assert outcome.agent_result.metadata["error_code"] == "CONTAINER_CLEANUP_UNRESOLVED"
    assert outcome.receipt.inner_halt_reason == "CONTAINER_CLEANUP_UNRESOLVED"
    assert (
        outcome.receipt.worker_invocations_count == 1
        and len(outcome.receipt.inner_verifier_receipts) == 1
    )
    assert (
        "aipc-cisl-verify-turn-stuck-01" in outcome.receipt.inner_verifier_receipts[0]["log_text"]
    )
    snap = (ledger := rb.DurableRepairBudgetLedger(ledger_path)).load()
    assert (
        len(snap.reservations) == 1 and next(iter(snap.reservations.values())).status == "CONSUMED"
    )
    marker = state_root / "unresolved_container_cleanup.json"
    assert (
        marker.is_file()
        and json.loads(marker.read_text(encoding="utf-8"))["container_name"]
        == "aipc-cisl-verify-turn-stuck-01"
    )
    with pytest.raises(ControllerError, match="CONTAINER_CLEANUP_UNRESOLVED"):
        asyncio.run(auto.execute_worker_task(cisl_task))
    assert worker_calls == 1 and len(ledger.load().reservations) == 1
    for err_kind in ("oserror", "rc125", "sig9"):
        marker.unlink()
        res_err = _cisl(["python3 -m pytest -q"], f"turn-{err_kind}", err_kind)
        assert res_err.error_code == "CONTAINER_CLEANUP_UNRESOLVED" and marker.is_file()
    marker.unlink()
    ok_r = _cisl(["python3 -m pytest -q"], "turn-ok-02", "ok")
    assert ok_r.passed is True and ok_r.error_code is None


def _sign_external_grant(
    rec_path: Path,
    hmac_key: Path,
    trusted_root: Path,
    excluded_roots: tuple[Path, ...],
    project_id: str,
    milestone_id: str,
    approval_id: str,
    workstreams: tuple[str, ...],
    prefixes: tuple[str, ...],
    task_ids: tuple[str, ...],
    **opt,
) -> ma.MilestoneAuthorizationTrustContext:
    plan_p = opt.get("plan_path")
    p_sha = hashlib.sha256(plan_p.read_bytes()).hexdigest() if plan_p else None
    app_d, now = opt.get("approval_digest") or p_sha or ("a" * 64), datetime.now(UTC)
    sc = ma.ApprovedMilestoneScope(
        workstreams=workstreams,
        allowed_path_prefixes=prefixes,
        task_ids=task_ids,
        baseline_commit_sha=opt.get("baseline_sha"),
        plan_sha256=p_sha,
    )
    raw = ma.ControllerMilestoneAuthorizationRecord(
        record_id=f"rec-{approval_id}",
        approval_id=approval_id,
        project_id=project_id,
        milestone_id=milestone_id,
        commander_id="K.TRITOD",
        decision="APPROVED",
        approved_scope=sc,
        approval_digest=app_d,
        issued_at=now - timedelta(minutes=2),
        expires_at=now + timedelta(hours=4),
    ).model_dump(mode="json")
    for k in ("revision", "budget_limits"):
        if opt.get(k) is not None:
            raw[k] = opt[k]
    rec_path.parent.mkdir(parents=True, exist_ok=True)
    signed = ma.sign_approval_record_hmac(raw, hmac_key, forbidden_roots=excluded_roots)
    rec_bytes = (json.dumps(signed, sort_keys=True) + "\n").encode("utf-8")
    rec_path.write_bytes(rec_bytes)
    rec_sha = hashlib.sha256(rec_bytes).hexdigest()
    Path(f"{rec_path}.sha256").write_bytes(f"{rec_sha}  {rec_path.name}\n".encode())
    return ma.MilestoneAuthorizationTrustContext(
        record_path=rec_path.resolve(),
        expected_record_sha256=rec_sha,
        expected_approval_digest=app_d,
        expected_project_id=project_id,
        expected_milestone_id=milestone_id,
        expected_commander_id="K.TRITOD",
        expected_approval_id=approval_id,
        expected_revision=opt.get("revision"),
        trusted_external_root=trusted_root.resolve(),
        hmac_key_path=hmac_key.resolve(),
        excluded_roots=tuple(p.resolve() for p in excluded_roots),
        approved_plan_path=plan_p.resolve() if plan_p else None,
        required_phase_id=opt.get("phase_id"),
        required_in_scope_paths=opt.get("in_scope", ()),
    )


@pytest.mark.parametrize(
    "cleanup_not_owner", [False, True, None], ids=["failure", "not-owner", "busy"]
)
def test_ptm2_11_02_outer_controller_and_restart_block_conflicting_redispatch(
    tmp_path: Path,
    cleanup_not_owner: bool | None,
) -> None:
    ws_root, repo, st = tmp_path / "workspace", tmp_path / "app_repo", tmp_path / "stable_c"
    st.mkdir(parents=True, exist_ok=True)
    env_txt = (Path(__file__).resolve().parents[2] / ".env.example").read_text(encoding="utf-8")
    t_app = "from src.app import add\n\ndef test_add() -> None:\n    assert add(1, 2) == 3\n"
    src_a = "def add(a: int, b: int) -> int:\n    return a + b\n"
    base = _git_init_commit(
        repo, {"src/app.py": src_a, "tests/test_app.py": t_app, ".env.example": env_txt}
    )
    e_sha = hashlib.sha256((repo / ".env.example").read_bytes()).hexdigest()
    assert e_sha == at.VERIFIED_ENV_TEMPLATE_SHA256
    p_id, m_id, a_id = "ptm3-outer-test", "milestone-d", "grant-ptm3-outer"
    meta, scope = {"project_id": p_id, "milestone_id": m_id}, ("src/", "tests/")
    rt = {"projects_root": ws_root / "projects", "project_id": p_id, "candidate_root": repo}
    rt["stable_root"] = st
    scaf.initialize_project_runtime(**rt)
    lay = scaf.build_project_runtime_layout(**rt)
    (lay.project_root / "PROJECT.yaml").write_bytes(
        _make_project_yaml(p_id, repo, ph="d03", ac="ac-01", ret=2)
    )
    pol_d = gp.default_review_governance_policy(owner="K.TRITOD").model_dump(mode="json")
    pol_b = yaml.safe_dump(pol_d, sort_keys=False).encode("utf-8")
    (lay.project_root / "review_governance.yaml").write_bytes(pol_b)
    (hk := tmp_path / "private_keys" / "operator.key").parent.mkdir()
    hk.write_bytes(secrets.token_bytes(32))
    pl = {"governance_version": "1.4", "schema_version": "1.0", **meta, "phase_id": "d03"}
    pl.update(task_id="task-01", base_commit_sha=base, title="Outer", objective="Add")
    pl.update(in_scope=["src/", "tests/"], validation_commands=["python3 -m pytest -q"])
    _jw(prop_p := lay.runtime_root / "plans" / "proposals" / "plan.json", pl)
    sn = {"plan_version": "plan-v0001", "source_plan_path": prop_p, "approved_by": "K.TRITOD"}
    snap = scaf.snapshot_approved_plan(lay.runtime_root, **sn, **meta)
    app_p = lay.audit_dir / "approvals" / "grant.json"
    b_l = {"initial_worker_invocations": 1, "cisl_corrections": 2, "independent_task_reviews": 3}
    b_l.update(automatic_outer_repairs=1, aggregate_worker_invocations=4)
    gk = {"baseline_sha": base, "plan_path": Path(snap.master_plan_path), "phase_id": "d03"}
    gk.update(in_scope=scope, revision=1, budget_limits=b_l)
    auth_c = _sign_external_grant(
        app_p,
        hk,
        lay.project_root,
        (repo, st),
        p_id,
        m_id,
        a_id,
        ("d01", "d02", "d03"),
        scope,
        ("task-01",),
        **gk,
    )
    pol_c = _policy_ctx(
        lay.project_root / "review_governance.yaml",
        pol_b,
        lay.project_root,
        (repo, st),
        app_p,
        a_id,
        p_id,
        m_id,
        auth_c,
    )
    ld = {"loaded_policy": gp.load_review_governance_policy(pol_c), "registered_roots": ["task-01"]}
    ld.update(
        trusted_external_root=lay.project_root.resolve(),
        excluded_roots=(repo.resolve(), st.resolve()),
    )
    rb.DurableRepairBudgetLedger(lay.budget_ledger_path).initialize(**ld)
    app_s = str(app_p.resolve())
    ck = {"task_id": "task-01", "phase_id": "d03", "title": "Outer", "objective": "Add"}
    ck.update(in_scope=scope, validation_commands=("python3 -m pytest -q",), max_attempts=3)
    ck.update(approval_id=a_id, approval_evidence_path=app_s, milestone_id=m_id)
    tq_k = {"repair_budget_path": lay.budget_ledger_path, "policy_trust_context": pol_c}
    tq_k["milestone_trust_context"] = auth_c
    tq.PersistentTaskQueue(lay.queue_path, **tq_k).initialize(
        approval_id=a_id,
        approval_evidence_path=app_s,
        contracts=(ctrl.ApprovedTaskContract(**ck),),
        **meta,
    )
    sp = {"projects_root": str(ws_root / "projects"), "project_id": p_id, "task_id": "task-01"}
    sp.update(candidate_repo=str(repo), stable_root=str(st), enable_cisl=True)
    sp.update(max_inner_correction_passes=2, cisl_container_image=gdoc.DEFAULT_CISL_VERIFIER_IMAGE)
    sp.update(milestone_trust_context=auth_c.model_dump(mode="json"))
    sp.update(policy_trust_context=pol_c.model_dump(mode="json"))
    _jw(spec_p := tmp_path / "execution_spec.json", sp)
    w_calls, r_calls = 0, 0
    cleanup_code = (
        "CONTAINER_CLEANUP_NOT_OWNER" if cleanup_not_owner else "CONTAINER_CLEANUP_UNRESOLVED"
    )

    async def fake_w(_t, _c, _e, model):
        nonlocal w_calls
        w_calls += 1
        src_m = src_a + "\ndef multiply(a: int, b: int) -> int:\n    return a * b\n"
        (repo / "src" / "app.py").write_text(src_m, encoding="utf-8", newline="\n")
        return sw.WorkerInvocationResponse(session_id="w-outer-01", model_used=model)

    def fake_cisl(_ws, cmds, **_kw):
        msg = "CONTAINER_CLEANUP_UNRESOLVED: container=aipc-cisl-verify-outer-99; detail=rm failed"
        if cleanup_not_owner:
            msg = "Cleanup was not owned by this verification."
        cd = {"passed": False, "error_code": cleanup_code}
        cd.update(pre_snapshot_hashes={}, post_snapshot_hashes={}, snapshot_immutable=True)
        cd.update(host_git_diff_check_passed=True, container_image=gdoc.DEFAULT_CISL_VERIFIER_IMAGE)
        cd.update(exit_codes=(125,), commands_executed=tuple(str(c) for c in cmds), log_text=msg)
        return sw.ContainerSnapshotVerificationReceipt(**cd)

    class _FailRev:
        async def review(self, _req):
            nonlocal r_calls
            r_calls += 1
            raise AssertionError("Reviewer must not be called")

    def _run():
        rk = {"qualification_report": _qual_report(for_plan=True), "worker_invoker": fake_w}
        rk.update(cisl_verifier=fake_cisl, reviewer_transport_factory=lambda *_a, **_k: _FailRev())
        return pr.run_approved_plan_lifecycle(spec_p, **rk)

    if cleanup_not_owner is None:
        paths = (lay.queue_path, lay.budget_ledger_path, lay.project_state_path)
        before = tuple(p.read_bytes() if p.exists() else None for p in paths)
        with at._reserve_cisl_cleanup(lay.state_dir):
            with pytest.raises(ControllerError, match="CONTAINER_CLEANUP_ADMISSION_UNAVAILABLE"):
                _run()
        assert tuple(p.read_bytes() if p.exists() else None for p in paths) == before
        assert w_calls == r_calls == 0
        assert not (lay.state_dir / "unresolved_container_cleanup.json").exists()
        return
    rep = _run()
    assert w_calls == 1 and r_calls == 0
    got = (rep["gate_outcome"], rep["terminal_blocker"], rep["queue_status"], rep["project_status"])
    assert got == ("BLOCKED", cleanup_code, "BLOCKED", "FAILED")
    assert (
        lay.queue_path.parent / "unresolved_container_cleanup.json"
    ).is_file() is not cleanup_not_owner
    assert (lay.state_dir / "unresolved_container_cleanup.json").is_file() is not cleanup_not_owner
    if not cleanup_not_owner:
        with pytest.raises(ControllerError, match="CONTAINER_CLEANUP_UNRESOLVED"):
            _run()
    assert w_calls == 1
    (lay.queue_path.parent / "unresolved_container_cleanup.json").unlink(missing_ok=True)
    (lay.state_dir / "unresolved_container_cleanup.json").unlink(missing_ok=True)
    with pytest.raises(ControllerError, match="Blocked task cannot redispatch"):
        _run()
    assert w_calls == 1


def _up(obj, **kw):
    return obj.model_copy(update=kw)


def _build_ptm3_fixture(tmp_path: Path) -> SimpleNamespace:
    stable, cand, priv = tmp_path / "stable_c", tmp_path / "candidate_c", tmp_path / "priv"
    priv.mkdir()
    st_f = {
        "src/aipc/__init__.py": '"""s"""\n',
        "src/aipc/sample.py": "def ok() -> int:\n    return 1\n",
    }
    st_f["tests/trusted/test_c03.py"] = "def test_ok() -> None:\n    assert sum([1, 2]) == 3\n"
    stable_sha, env = _git_init_commit(stable, st_f), _git_env()
    cl_a = ("clone", "-c", "core.autocrlf=false", str(stable), str(cand))
    for a in (
        cl_a,
        ("-C", str(cand), "config", "user.name", "Test Owner"),
        ("-C", str(cand), "config", "user.email", "owner@example.invalid"),
    ):
        subprocess.run(["git", *a], env=env, check=True, capture_output=True)
    (cand / "src" / "aipc" / "sample.py").write_bytes(b"def ok() -> int:\n    return 2\n")
    cs = _git_commit_all(cand, "Candidate PTM-3 delta", env=env)
    (hmac_key := tmp_path / "keys" / "commander.key").parent.mkdir()
    hmac_key.write_bytes(secrets.token_bytes(32))
    img, app_path = "sha256:" + "a" * 64, priv / "approval.json"
    app_d = ma.compute_approval_digest(b'{"commander":"K.TRITOD","grant":"ptm3"}\n')
    m_id, t_id, ph_id = tah.PTM3_RELEASE_MILESTONE, "release-v141-ptm3", "ptm3-release"

    def mk_g(p: Path, aid: str) -> ma.MilestoneAuthorizationTrustContext:
        gk = {"approval_digest": app_d, "phase_id": ph_id, "baseline_sha": stable_sha}
        g_a = (p, hmac_key, priv, (cand, stable), "v141-ptm3-test", m_id, aid)
        return _sign_external_grant(*g_a, (ph_id,), ("src/", "tests/"), (t_id,), **gk)

    def mk_m(m_file: Path, ctx, aid: str = "ptm3-rel-001", ap: Path = app_path):
        md = {"project_id": "v141-ptm3-test", "milestone_id": m_id, "workspace": cand}
        md.update(protected_rel_paths=("tests/trusted/test_c03.py",))
        md.update(required_criterion_ids=("AC-ptm3",), trusted_manifest_file=m_file)
        md.update(criterion_test_nodes={"AC-ptm3": ("tests/trusted/test_c03.py::test_ok",)})
        md.update(approval_id=aid, approval_evidence_path=ap, milestone_trust_context=ctx)
        md["execution_backend"] = "docker_container"
        return tah.build_trusted_harness_manifest(approved_container_image=img, **md)

    manifest, real_run = (
        mk_m(priv / "trusted-harness.json", mk_g(app_path, "ptm3-rel-001")),
        subprocess.run,
    )

    def fake_docker(argv, *args, **kwargs):
        if argv and argv[0] == "docker":
            if argv[1:3] == ["image", "inspect"]:
                return subprocess.CompletedProcess(argv, 0, stdout=img + "\n", stderr="")
            if argv[1] == "run":
                out = "tests/trusted/test_c03.py::test_ok PASSED\n1 passed\n"
                return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")
        return real_run(argv, *args, **kwargs)

    def run_crit(m_obj: tah.TrustedHarnessManifest, sha_v: str):
        with _mock_docker_harness(fake_docker):
            ck = {"manifest": m_obj, "workspace": cand, "candidate_sha": sha_v}
            ck.update(phase_id=ph_id, task_id=t_id, attempt=1)
            return tah.TrustedAcceptanceHarnessValidator().execute_and_record_criteria(**ck)

    exec_receipts = run_crit(manifest, cs)
    s10, s11, p10 = "c" * 40, "e" * 40, "d" * 64
    r10_s = _jw(
        r10_f := priv / "r10.json",
        {"candidate_sha": s10, "packet_sha256": p10, "verdict": "REVISE"},
    )
    r11_s = _jw(
        r11_f := priv / "r11.json",
        {"candidate_sha": s11, "verdict": "REVISE", "audit_sha256": "f" * 64},
    )
    l11 = {"candidate_sha": s11, "previous_review10": "REVISE", "stage_c_sha256": r11_s}
    l11.update(cumulative_genuine_claims=11, executable_reviewer_authority=0)
    l11_s = _jw(l11_f := priv / "l11.json", l11)
    h10 = {"review_number": 10, "candidate_sha": s10}
    h10.update(receipt_path=str(r10_f), receipt_sha256=r10_s)
    h11 = {"review_number": 11, "candidate_sha": s11}
    h11.update(receipt_path=str(r11_f), receipt_sha256=r11_s)
    h11.update(ledger_path=str(l11_f), ledger_sha256=l11_s)
    hist_reviews, Pin = (h10, h11), rmod.PTM3HistoricalReviewPin
    hist_pins = (
        Pin(review_number=10, candidate_sha=s10, receipt_sha256=r10_s, anchor_sha256=p10),
        Pin(review_number=11, candidate_sha=s11, receipt_sha256=r11_s, anchor_sha256=l11_s),
    )
    s_ok = {"exit_code": 0, "passed": 10, "failed": 0, "errors": 0}
    suites = ("functional_and_critical_regression_suite", "native_supported_workflow_integration")
    suites += ("docker_py312_verification", "docker_py313_verification")
    suites += ("windows_regression_verification",)
    d03_p = {
        "restore_verified": True,
        "archives": [{"project": "d", "archive": "d.zip", "sha256": "a" * 64}],
    }
    d03_sha = _jw(d03_m := priv / "archive_manifest.json", d03_p)
    del_sha = _jw(
        del_m := priv / "delta_receipt.json",
        {"candidate_sha": cs, "status": "PASS", "verified": True},
    )
    hd = {"historical_d03_verified": True, "delta_verified": True, "d03_manifest_path": str(d03_m)}
    hd.update(d03_manifest_sha256=d03_sha, delta_candidate_sha=cs, delta_receipt_path=str(del_m))
    hd["delta_receipt_sha256"] = del_sha
    z_k = ("exact_sha_github_ci", "engine_release_isolation", "isolated_backup_and_restore")
    extra = {**dict.fromkeys(suites, s_ok), **dict.fromkeys(z_k, {"exit_code": 0})}
    extra["engine_release_isolation"] = {
        "exit_code": 0,
        "pinned_stable_sha": stable_sha,
        "development_state_settled": True,
        "runtime_compatibility_verified": True,
        "no_active_runtime_conflict": True,
    }
    extra["changed_file_inventory"] = {"changed_files": ["src/aipc/sample.py"]}
    extra["controller_authenticated_criteria"] = {"verified_criterion_ids": ["AC-ptm3"]}
    extra["historical_d03_and_delta_verification"] = hd
    checks = []
    for cid in rboot.PTM3_MANDATORY_CHECK_IDS:
        pay = {"check_id": cid, "candidate_sha": cs, "status": "PASS", "verified": True}
        pay.update(extra.get(cid, {}))
        ck = {"check_id": cid, "status": "PASS", "exact_sha_bound": True, "candidate_sha": cs}
        ck.update(artifact_path=str(art := priv / f"{cid}.json"), artifact_sha256=_jw(art, pay))
        checks.append(rmod.PTM3DeterministicCheckRecord(summary=f"{cid} ok", **ck))
    disps = []
    f_pairs = (
        ("PTM2-11-01", "OPERATIONAL_CREDENTIAL_BOUNDARY_DEFECT"),
        ("PTM2-11-02", "OPERATIONAL_PROCESS_OWNERSHIP_DEFECT"),
    )
    for fid, cn in f_pairs:
        ep_s = _jw(
            ep := priv / f"ev_{fid}.json",
            {"finding_id": fid, "candidate_sha": cs, "status": "PASS", "verified": True},
        )
        dk = {"finding_id": fid, "classification": cn, "source": "review11", "blocking": True}
        dk.update(disposition="RESOLVED", resolution_summary="ok", evidence_ref=str(ep))
        disps.append(rmod.PTM3FindingDisposition(evidence_sha256=ep_s, **dk))
    dc = {"project_id": "v141-ptm3-test", "release_id": "rel-v141-ptm3", "candidate_sha": cs}
    dc.update(pinned_stable_sha=stable_sha, source_branch="main")
    dc.update(historical_review_outcomes_preserved=True, historical_review_pins=hist_pins)
    dc.update(
        required_finding_ids=("PTM2-11-01", "PTM2-11-02"), changed_files=("src/aipc/sample.py",)
    )
    dc.update(mandatory_checks=tuple(checks), finding_dispositions=tuple(disps))
    dc["advisory_reviews"] = _fixture_advisory_records(cs)
    dc.update(release_qualification_digest="0" * 64, operating_restrictions=("Owner.",))
    draft = rmod.PTM3DeterministicReleaseContract(residual_risks=("Docker.",), **dc)
    contract = _up(
        draft, release_qualification_digest=rboot.compute_ptm3_qualification_digest(draft)
    )
    id_d = {"verified": True, "status_code": "OK", "expected_candidate_src": str(cand / "src")}
    id_d["actual_imported_file"] = str(cand / "src" / "aipc" / "__init__.py")
    import_report = sdr.CandidateImportOriginReport(**id_d)
    vd = {"passed": True, "exit_code": 0, "status_code": "OK", "summary": "ok"}
    vd.update(isolation_mode="container", candidate_sha=cs, import_origin_verified=True)
    vd.update(sanitized_env_verified=True, import_origin_report=import_report)
    verif_receipt = sdr.CandidateVerificationReceipt(**vd)
    cf = {"stable_root": str(stable), "candidate_worktree_root": str(cand)}
    cf.update(pinned_stable_sha=stable_sha, candidate_sha=cs, allow_auto_promote_stable=False)
    cfg = sdr.StableCandidateConfig(**cf)
    return SimpleNamespace(**locals())


def test_ptm3_deterministic_release_contract_and_commander_acceptance(tmp_path: Path) -> None:
    fx = _build_ptm3_fixture(tmp_path)
    contract, priv, cand, stable, hist = fx.contract, fx.priv, fx.cand, fx.stable, fx.hist_reviews
    coord, cs = tah.SelfDevelopmentDogfoodingCoordinator(), contract.candidate_sha
    bk = {"stable_candidate_config": fx.cfg, "manifest": fx.manifest}
    bk.update(task_id="release-v141-ptm3", criterion_execution_receipts=fx.exec_receipts)
    bk.update(import_origin_report=fx.import_report, verification_receipt=fx.verif_receipt)
    bk.update(tests_summary=dm.TestSummary(total=10, passed=10, failed=0, skipped=0))
    bk.update(historical_review_records=hist, required_finding_ids=("PTM2-11-01", "PTM2-11-02"))
    ready = coord.evaluate_ptm3_deterministic_release(contract=contract, **bk)
    assert ready.deterministic_qualification_passed and not ready.commander_acceptance_verified
    assert ready.release_state == "READY_FOR_COMMANDER_ACCEPTANCE"
    assert ready.next_authorized_action == "COMMANDER_RELEASE_ACCEPTANCE"
    assert not ready.mandatory_whole_engine_ai_pass_required
    assert not ready.auto_promote_stable_performed and ready.blockers == ()
    assert "engine_release_isolation" in ready.verified_check_ids
    assert "active_root_final04" not in ready.verified_check_ids

    bm = {"project_id": "v141-ptm3-test", "milestone_id": tah.PTM3_RELEASE_MILESTONE}
    bm.update(workspace=cand, protected_rel_paths=("tests/trusted/test_c03.py",))
    bm.update(required_criterion_ids=("AC-ptm3",), approval_id="ptm3-rel-001")
    bm.update(criterion_test_nodes={"AC-ptm3": ("tests/trusted/test_c03.py::test_ok",)})
    bm.update(trusted_manifest_file=priv / "bad-manifest.json")
    bm["approval_evidence_path"] = priv / "approval.json"
    with pytest.raises(ValueError, match="milestone_trust_context"):
        tah.build_trusted_harness_manifest(**bm)

    def _redigest(**upd):
        c2 = _up(contract, **upd)
        return _up(c2, release_qualification_digest=rboot.compute_ptm3_qualification_digest(c2))

    def _blk(c2, **ex):
        return coord.evaluate_ptm3_deterministic_release(contract=c2, **{**bk, **ex}).blockers

    # These records are test fixtures and never enter the operational review history.
    reviews = contract.advisory_reviews
    outside_ceiling = _up(reviews[-1], invocation_number=6)
    five = _redigest(advisory_reviews=reviews)
    assert _blk(five) == ()
    budget_error = "ADVISORY_REVIEW_BUDGET_EXCEEDED"
    for unauthorized in (
        (*reviews, outside_ceiling),
        (*reviews[:4], reviews[0]),
        (outside_ceiling,),
    ):
        assert budget_error in _blk(_redigest(advisory_reviews=unauthorized))
    updated_review = _up(reviews[4], session_id="different-fixture-session")
    assert "PTM3_QUALIFICATION_DIGEST_MISMATCH" in _blk(
        _up(five, advisory_reviews=(*reviews[:4], updated_review))
    )

    def _art_c(cid: str, payload: dict[str, object]):
        sha_p = _jw(p := priv / f"bad_{cid}.json", payload)
        up = [
            _up(c, artifact_path=str(p), artifact_sha256=sha_p) if c.check_id == cid else c
            for c in contract.mandatory_checks
        ]
        return _redigest(mandatory_checks=tuple(up))

    d0, d1 = contract.finding_dispositions
    of = {"finding_id": "PTM3-OPEN", "source": "adv-1", "classification": "BUG", "blocking": True}
    open_f = rmod.PTM3FindingDisposition(disposition="OPEN_BLOCKING", resolution_summary="x", **of)
    (unrel := priv / "unrel.txt").write_text("unrelated PTM2-11-01 mention\n", encoding="utf-8")
    unrel_sha = hashlib.sha256(unrel.read_bytes()).hexdigest()
    bev_p = {
        "notes": "mentions PTM2-11-01",
        "candidate_sha": cs,
        "status": "PASS",
        "verified": True,
    }
    bad_ev = _jw(bad_j := priv / "bad_ev.json", bev_p)
    mev = "MISSING_FINDING_RESOLUTION_EVIDENCE:PTM2-11-01"
    cases = [
        ((d0, d1, open_f), "UNRESOLVED_FINDING:PTM3-OPEN"),
        ((_up(d0, disposition="PRESERVED_CHRONOLOGY"), d1), "UNRESOLVED_FINDING:PTM2-11-01"),
        ((_up(d0, evidence_ref=str(priv / "nope.json")), d1), mev),
        ((_up(d0, evidence_ref=str(unrel), evidence_sha256=unrel_sha), d1), mev),
        ((_up(d0, evidence_ref=str(bad_j), evidence_sha256=bad_ev), d1), mev),
        ((_up(d0, evidence_sha256="0" * 64), d1), mev),
    ]
    for ds, exp in cases:
        assert exp in _blk(_redigest(finding_dispositions=ds))
    assert "MISSING_REQUIRED_FINDING_INVENTORY" in _blk(contract, required_finding_ids=())
    inv_c = _redigest(required_finding_ids=("PTM2-11-01",))
    assert "FINDING_INVENTORY_MISMATCH" in _blk(
        inv_c, required_finding_ids=("PTM2-11-01", "PTM2-11-02")
    )
    b_ev = _blk(_redigest(finding_dispositions=(_up(d0, evidence_ref=None),)))
    assert mev in b_ev and "MISSING_REQUIRED_FINDING_DISPOSITION:PTM2-11-02" in b_ev
    assert "MISSING_HISTORICAL_REVIEW_PINS" in _blk(_redigest(historical_review_pins=()))
    assert "MISSING_HISTORICAL_REVIEW_RECORDS" in _blk(contract, historical_review_records=())
    h1_d = {**hist[1], "receipt_path": hist[0]["receipt_path"]}
    h1_d["receipt_sha256"] = hist[0]["receipt_sha256"]
    assert "DUPLICATE_HISTORICAL_REVIEW_RECEIPT" in _blk(
        contract, historical_review_records=(hist[0], h1_d)
    )
    h_swap = ({**hist[1], "review_number": 10}, hist[0])
    assert "HISTORICAL_REVIEW_IDENTITY_MISMATCH:10" in _blk(
        contract, historical_review_records=h_swap
    )
    bad_l = _jw(fx.l11_f, {**fx.l11, "stage_c_sha256": "0" * 64})
    h_bad_l = (hist[0], {**hist[1], "ledger_sha256": bad_l})
    assert "HISTORICAL_REVIEW_IDENTITY_MISMATCH:11" in _blk(
        contract, historical_review_records=h_bad_l
    )
    _jw(fx.l11_f, fx.l11)

    no_fin = tuple(c for c in contract.mandatory_checks if c.check_id != "engine_release_isolation")
    assert "MISSING_MANDATORY_CHECK:engine_release_isolation" in _blk(
        _redigest(mandatory_checks=no_fin)
    )
    old_ws_art = _jw(
        priv / "active_root_final04.json",
        {
            "check_id": "active_root_final04",
            "candidate_sha": cs,
            "status": "PASS",
            "verified": True,
            "exit_code": 0,
        },
    )
    old_ws_rec = rmod.PTM3DeterministicCheckRecord(
        check_id="active_root_final04",
        status="PASS",
        exact_sha_bound=True,
        candidate_sha=cs,
        artifact_path=str(priv / "active_root_final04.json"),
        artifact_sha256=old_ws_art,
        summary="old workspace check",
    )
    assert "MISSING_MANDATORY_CHECK:engine_release_isolation" in _blk(
        _redigest(mandatory_checks=(*no_fin, old_ws_rec))
    )
    stale = [
        _up(c, exact_sha_bound=False, candidate_sha=None)
        if c.check_id == "engine_release_isolation"
        else c
        for c in contract.mandatory_checks
    ]
    assert "STALE_MANDATORY_CHECK:engine_release_isolation" in _blk(
        _redigest(mandatory_checks=tuple(stale))
    )
    h_id, c_fn, c_ci = (
        "historical_d03_and_delta_verification",
        "engine_release_isolation",
        "exact_sha_github_ci",
    )
    iso_ok = {
        "check_id": c_fn,
        "candidate_sha": cs,
        "status": "PASS",
        "verified": True,
        "exit_code": 0,
        "pinned_stable_sha": fx.stable_sha,
        "development_state_settled": True,
        "runtime_compatibility_verified": True,
        "no_active_runtime_conflict": True,
    }
    d03_b = {
        "check_id": h_id,
        "candidate_sha": cs,
        "status": "PASS",
        "historical_d03_verified": True,
    }
    d03_b.update(delta_verified=True, delta_candidate_sha=cs, d03_manifest_path=str(fx.d03_m))
    d03_b.update(d03_manifest_sha256=fx.d03_sha, delta_receipt_path=str(fx.del_m))
    d03_b["delta_receipt_sha256"] = fx.del_sha
    bad_d03 = f"INVALID_CHECK_ARTIFACT:{h_id}"
    b_a1 = _jw(priv / "arc.json", {"restore_verified": True, "archives": "yes"})
    b_a2 = _jw(priv / "arc2.json", {"restore_verified": True, "archives": [{"project": "x"}]})
    b_dl = _jw(priv / "del2.json", {"candidate_sha": "0" * 40, "status": "PASS", "verified": True})
    assert f"FAILED_MANDATORY_CHECK:{c_fn}" in _blk(
        _art_c(c_fn, {"check_id": c_fn, "candidate_sha": cs})
    )
    for bad_cmd in (
        {k: v for k, v in iso_ok.items() if k != "exit_code"},
        {**iso_ok, "exit_code": 1},
        {**iso_ok, "exit_code": False},
    ):
        assert f"FAILED_MANDATORY_CHECK:{c_fn}" in _blk(_art_c(c_fn, bad_cmd))
    for bad_iso in (
        {**iso_ok, "pinned_stable_sha": "0" * 40},
        {k: v for k, v in iso_ok.items() if k != "pinned_stable_sha"},
        {k: v for k, v in iso_ok.items() if k != "verified"},
        {**iso_ok, "verified": False},
        {**iso_ok, "verified": 1},
        {k: v for k, v in iso_ok.items() if k != "development_state_settled"},
        {**iso_ok, "development_state_settled": False},
        {**iso_ok, "development_state_settled": 1},
        {k: v for k, v in iso_ok.items() if k != "runtime_compatibility_verified"},
        {**iso_ok, "runtime_compatibility_verified": False},
        {**iso_ok, "runtime_compatibility_verified": 1},
        {k: v for k, v in iso_ok.items() if k != "no_active_runtime_conflict"},
        {**iso_ok, "no_active_runtime_conflict": False},
        {**iso_ok, "no_active_runtime_conflict": 1},
    ):
        assert f"INVALID_CHECK_ARTIFACT:{c_fn}" in _blk(_art_c(c_fn, bad_iso))
    c_ci_p = {"check_id": c_ci, "candidate_sha": cs, "status": "PASS", "verified": True}
    assert f"FAILED_MANDATORY_CHECK:{c_ci}" in _blk(_art_c(c_ci, c_ci_p))
    for upd in [
        {"d03_manifest_path": str(priv / "missing_d03.json")},
        {"d03_manifest_sha256": "0" * 64},
        {"d03_manifest_path": str(priv / "arc.json"), "d03_manifest_sha256": b_a1},
        {"d03_manifest_path": str(priv / "arc2.json"), "d03_manifest_sha256": b_a2},
        {"delta_receipt_path": str(priv / "no_del.json")},
        {"delta_receipt_path": str(priv / "del2.json"), "delta_receipt_sha256": b_dl},
    ]:
        assert bad_d03 in _blk(_art_c(h_id, {**d03_b, **upd}))
    saved_art = (priv / "engine_release_isolation.json").read_bytes()
    (priv / "engine_release_isolation.json").write_bytes(b"tampered\n")
    assert "CHECK_ARTIFACT_DIGEST_MISMATCH:engine_release_isolation" in _blk(contract)
    (priv / "engine_release_isolation.json").write_bytes(saved_art)

    now = datetime.now(UTC)
    ac = {
        "commander_id": "K.TRITOD",
        "acceptance_id": "acc-ptm3-001",
        "project_id": contract.project_id,
    }
    ac.update(release_id=contract.release_id, candidate_sha=cs)
    ac.update(pinned_stable_sha=contract.pinned_stable_sha)
    ac.update(release_qualification_digest=contract.release_qualification_digest)
    ac.update(accepted_at=now - timedelta(minutes=1), expires_at=now + timedelta(hours=2))
    signed = rboot.sign_ptm3_commander_acceptance(
        rmod.PTM3CommanderReleaseAcceptance(**ac), fx.hmac_key, forbidden_roots=(cand, stable)
    )
    ack = {"signed_acceptance": signed, "commander_hmac_key_path": fx.hmac_key}
    ack["expected_commander_id"] = "K.TRITOD"
    accepted = coord.evaluate_ptm3_deterministic_release(contract=contract, **ack, **bk)
    assert accepted.release_state == "RELEASE_ACCEPTED" and accepted.commander_acceptance_verified
    assert not accepted.auto_promote_stable_performed
    vk = {"key_path": fx.hmac_key, "forbidden_roots": (cand, stable)}
    vk["expected_commander_id"] = "K.TRITOD"
    with pytest.raises(ValueError, match="digest"):
        wk_c = _up(contract, operating_restrictions=("weakened",))
        rboot.verify_ptm3_commander_acceptance(signed, contract=wk_c, **vk)
    (other_key := tmp_path / "keys" / "other.key").write_bytes(secrets.token_bytes(32))
    assert "COMMANDER_TRUST_MISMATCH" in _blk(
        contract, **{**ack, "commander_hmac_key_path": other_key}
    )
    assert "INVALID_COMMANDER_ACCEPTANCE" in _blk(
        contract, signed_acceptance=_up(signed, hmac_sha256="f" * 64)
    )
    unrelated = rboot.sign_ptm3_commander_acceptance(
        signed.acceptance, other_key, forbidden_roots=(cand, stable)
    )
    assert "INVALID_COMMANDER_ACCEPTANCE" in _blk(contract, signed_acceptance=unrelated)
    assert "COMMANDER_TRUST_MISMATCH" in _blk(
        contract, signed_acceptance=signed, expected_commander_id="fixture-other-commander"
    )
    assert "INVALID_COMMANDER_ACCEPTANCE" in _blk(
        contract, signed_acceptance=signed, now=signed.acceptance.expires_at
    )
    k_ctx = _up(fx.manifest.milestone_trust_context, hmac_key_path=None)
    k_rec = fx.run_crit(k_m := fx.mk_m(priv / "k-harness.json", k_ctx), cs)
    keyless = {"manifest": k_m, "criterion_execution_receipts": k_rec}
    readiness = coord.evaluate_ptm3_deterministic_release(contract=contract, **{**bk, **keyless})
    assert readiness.release_state == "READY_FOR_COMMANDER_ACCEPTANCE"
    assert (
        not readiness.commander_acceptance_verified and not readiness.auto_promote_stable_performed
    )
    with patch.object(tah, "verify_ptm3_commander_acceptance") as verifier:
        blockers = _blk(contract, **keyless, **ack)
        verifier.assert_not_called()
    assert "MISSING_COMMANDER_VERIFICATION_KEY" in blockers
    assert "MISSING_COMMANDER_VERIFICATION_KEY" in _blk(
        contract, signed_acceptance=signed, **keyless
    )
    assert "MISSING_COMMANDER_VERIFICATION_KEY" in _blk(
        contract, signed_acceptance=unrelated, commander_hmac_key_path=other_key, **keyless
    )
    forbidden_ctx = _up(
        fx.manifest.milestone_trust_context, hmac_key_path=cand / "src" / "aipc" / "sample.py"
    )
    assert "INVALID_COMMANDER_GRANT_KEY" in _blk(
        contract,
        signed_acceptance=signed,
        manifest=_up(fx.manifest, milestone_trust_context=forbidden_ctx),
    )

    assert "CANDIDATE_WORKTREE_DIRTY_OR_SHA_MISMATCH" in _blk(
        _redigest(source_branch="wrong-branch")
    )
    with pytest.raises(ValueError, match="PTM-3 grant"):
        coord.evaluate_ptm3_deterministic_release(
            contract=contract, **{**bk, "task_id": "wrong-task"}
        )
    with pytest.raises(ValueError, match="outside PTM-3 approved milestone scope"):
        coord.evaluate_ptm3_deterministic_release(
            contract=_redigest(changed_files=("docs/outside.md",)), **bk
        )

    rt_app = priv / "rt/runtime/audit/approvals/g.json"
    rt_m = fx.mk_m(priv / "rt-m.json", fx.mk_g(rt_app, "g-rt"), "g-rt", rt_app)
    cisl_m = priv / "rt/runtime/state/unresolved_container_cleanup.json"
    for m_p in (cisl_m, priv / "rt/runtime/state/phases/p1/unresolved_container_cleanup.json"):
        _jw(m_p, {"container_name": "c1"})
        assert "CONTAINER_CLEANUP_UNRESOLVED" in _blk(contract, manifest=rt_m)
        with pytest.raises(ValueError, match="CONTAINER_CLEANUP_UNRESOLVED"):
            fx.run_crit(rt_m, cs)
        m_p.unlink()
    pd = {"candidate_worktree": str(cand), "evidence_output_dir": str(priv / "rt/ev")}
    pd.update(
        in_scope_paths=("src/",),
        runtime_queue_path=priv / "rt/runtime/state/phases/p1/canonical_queue.json",
    )
    pd["budget_ledger_path"] = str(priv / "rt/runtime/state/phases/p1/repair_budget_ledger.json")
    assert (
        sw._canonical_cleanup_state_dirs_for_config(sw.SubscriptionWorkerConfig(**pd))[0]
        == cisl_m.parent.resolve()
    )

    c_app = fx.manifest.milestone_trust_context.record_path.resolve()
    orig_rb, reads = Path.read_bytes, 0

    def _cnt_rb(self_p: Path) -> bytes:
        nonlocal reads
        reads += int(self_p.resolve() == c_app)
        return orig_rb(self_p)

    with patch.object(Path, "read_bytes", _cnt_rb):
        fx.run_crit(fx.manifest, cs)
    assert reads == 2 and not hasattr(tah, "_ptm3_criterion_scope_paths")

    rt_cisl, crit_seen = cisl_m.parent, False
    _jw(cisl_m, {"status": "in_flight", "container_name": "active-cisl"})
    with pytest.raises(ValueError, match="CONTAINER_CLEANUP_UNRESOLVED"):
        fx.run_crit(rt_m, cs)
    assert cisl_m.is_file()
    cisl_m.unlink()

    def _crit_with_concurrent_cisl(argv, *a, **kw):
        nonlocal crit_seen
        if argv and argv[0] == "docker" and argv[1] == "run":
            crit_seen = True
            for root in (rt_cisl, rt_cisl / "phases" / "phase-01"):
                ck = {"turn_id": "t-overlap", "state_root": root}
                ck.update(docker_checker=lambda **_: {"qualified": True})
                ck["subprocess_runner"] = _docker_stub("ok", ok_out="1 passed\n")
                res_c = at.run_cisl_container_snapshot_verifier(
                    cand, ["python3 -m pytest -q"], **ck
                )
                assert res_c.error_code == "CONTAINER_CLEANUP_NOT_OWNER" and cisl_m.is_file()
        return fx.fake_docker(argv, *a, **kw)

    ek = {"manifest": rt_m, "workspace": cand, "candidate_sha": cs, "phase_id": "ptm3-release"}
    ek.update(task_id="release-v141-ptm3", attempt=1)
    with _mock_docker_harness(_crit_with_concurrent_cisl):
        tah.TrustedAcceptanceHarnessValidator().execute_and_record_criteria(**ek)
    assert crit_seen and not cisl_m.exists()

    (tmp_gk := tmp_path / "keys" / "tg.key").write_bytes(fx.hmac_key.read_bytes())
    miss_ctx = _up(fx.manifest.milestone_trust_context, hmac_key_path=tmp_gk)
    g_m = fx.mk_m(priv / "mk-h.json", miss_ctx)
    tmp_gk.unlink()
    assert "INVALID_COMMANDER_GRANT_KEY" in _blk(contract, manifest=g_m)
    _git(cand, "branch", "bad_scope")
    (cand / "docs").mkdir(exist_ok=True)
    (cand / "docs" / "bad.md").write_text("x\n", encoding="utf-8")
    with pytest.raises(ValueError, match="outside PTM-3 approved milestone scope"):
        fx.run_crit(fx.manifest, _git_commit_all(cand, "out of scope"))
    _git(cand, "reset", "--hard", cs)
    _git(stable, "update-index", "--assume-unchanged", "src/aipc/sample.py")
    (stable / "src" / "aipc" / "sample.py").write_bytes(b"def ok() -> int:\n    return 99\n")
    assert "STABLE_WORKTREE_MUTATED_OR_SHA_MISMATCH" in _blk(contract)


def test_ptm3_preserves_runtime_phase_gate_enforcement(tmp_path: Path) -> None:
    from aipc.evidence import collector as ecol
    from aipc.evidence import models as emod
    from aipc.project import project_loader as pl
    from aipc.project import state_manager as smod
    from aipc.project import state_models as sm_m
    from aipc.review.context import review_provenance
    from aipc.version import models as vmod

    repo, ev_dir = tmp_path / "rt_repo", tmp_path / "ev_rt"
    h_sha = _git_init_commit(
        repo, {"src/m.py": "def fn() -> int:\n    return 1\n", "test.log": "1 passed\n"}
    )
    (pf := tmp_path / "PROJECT.yaml").write_bytes(_make_project_yaml("rt-proj", repo))
    pdef, sm = pl.load_project(pf), smod.StateManager(tmp_path / "state.json")
    sm.initialize(pdef, "run-rt")
    sm.transition(pdef, sm_m.ProjectStatus.READY)
    sm.transition(pdef, sm_m.ProjectStatus.RUNNING)
    st = sm._update(pdef, sm.begin_phase(pdef, "p1"), active_task_id="t1")
    t_req, now = _task_req("t1", "rt-proj", "p1", repo), datetime.now(UTC)
    ad = {"schema_version": "1.0", "task_id": "t1", "status": "COMPLETED", "summary": "done"}
    ad.update(agent_id="aipc-implementation-worker", provider="google", raw_output_ref="test.log")
    for _k in ("files_changed", "commands", "artifacts", "warnings", "errors", "approval_requests"):
        ad[_k] = []
    ev_r = dm.EvidenceReferences(
        test_log_path="test.log", git_diff_path=None, terminal_log_path=None, screenshots=[]
    )
    ad.update(started_at=now, completed_at=now, evidence=ev_r, worker_claimed_complete=True)
    ar = dm.AgentResult(tests=dm.TestSummary(total=1, passed=1, failed=0, skipped=0), **ad)
    bnd = ecol.EvidenceCollector(
        emod.EvidenceContext(run_id="run-rt", last_stable_checkpoint=h_sha)
    ).collect(t_req, ar, repo, ev_dir)
    a_id, a_ref = vmod.checkpoint_identity("rt-proj", "p1", vmod.CheckpointType.ATTEMPT, 1)
    pre_id = vmod.checkpoint_identity("rt-proj", "p1", vmod.CheckpointType.PRE_PHASE, None)[0]
    cd = {"checkpoint_id": a_id, "checkpoint_type": vmod.CheckpointType.ATTEMPT, "git_ref": a_ref}
    cd.update(git_commit=h_sha, source_branch="main", created_at=now, project_id="rt-proj")
    ckpt = vmod.CheckpointMetadata(phase_id="p1", attempt=1, parent_checkpoint=pre_id, **cd)
    ev_r = str(next(ev_dir.rglob("manifest.json")).parent)
    cx = {"project": pdef, "state": st, "task": t_req, "agent_result": ar, "evidence": bnd}
    cx.update(
        checkpoint=ckpt, evidence_root=ev_r, phase_stage=rmod.PhaseReviewStage.AWAITING_REVIEW
    )
    ctx = rmod.ReviewContext(
        rules=(rmod.CriterionRule(criterion_id="ac-1", kind="tests", minimum_passed=1),), **cx
    )
    crit = dm.CriterionResult(
        criterion_id="ac-1", status=de.CriterionStatus.PASS, evidence=[], notes="x"
    )
    bd = {"schema_version": "1.0", "review_id": "rev-01", "task_id": "t1", "criteria": [crit]}
    bd.update(verdict=de.ReviewVerdict.PASS, failed_criteria=[], required_fixes=[], risks=[])
    bad = dm.ReviewResult(confidence=1.0, next_phase_allowed=True, **bd)
    au = "aipc-native-fresh-readonly-reviewer"
    with pytest.raises(Exception, match="collected evidence citations"):
        rgate.PhaseGate().evaluate(
            rrev.bind_review(ctx, bad, authority=au, reviewed=review_provenance(ctx)), ctx
        )
