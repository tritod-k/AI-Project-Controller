"""Bounded R7 durable claim, credential scan, and extra_evidence regressions."""

import hashlib
import json
import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from tests.llm.support import proposal
from tests.review.conftest import review_case as review_case
from tests.unit.test_c7_rce01_reviewer_cli import (
    _build_job_bundle,
    _init_git_worktree,
    _probe,
    _truthful_transport_factory,
)

from aipc.controller.self_dev_runner import (
    CandidateImportOriginReport,
    CandidateVerificationReceipt,
)
from aipc.domain.models import TestSummary
from aipc.hardening.errors import SecretExposureError
from aipc.review.bootstrap import (
    BOOTSTRAP_MILESTONE,
    BOOTSTRAP_TASK_TYPE,
    BootstrapReviewAuthority,
    BootstrapReviewTrust,
    bootstrap_coverage_digests,
    bootstrap_review_trust,
    bound_bootstrap_job,
    build_bootstrap_evidence,
    claim_bootstrap_review,
    sign_bootstrap_review_authority,
)
from aipc.review.context import checked_context, digest
from aipc.review.llm.models import LLMReviewerConfig
from aipc.review.llm.normalize import normalize
from aipc.review.llm.request import build_request
from aipc.review.models import BootstrapEvidence, BootstrapReviewPreparation
from aipc.review.subscription_reviewer_gate import (
    EXIT_PASS,
    C7ReviewJob,
    run_subscription_reviewer_job,
)
from aipc.review.trusted_acceptance_harness import (
    _DEFAULT_PROTECTED_HARNESS_GLOBS,
    TrustedAcceptanceHarnessValidator,
    build_trusted_harness_manifest,
)


def _setup_bootstrap_prep(tmp_path, review_case, *, with_git_file: tuple[str, str] | None = None):
    _, worker_job, workspace, stable = _build_job_bundle(review_case, tmp_path)
    worker = worker_job.review_context
    private = tmp_path / "operator"
    private.mkdir()
    key = private / "synthetic-key.txt"
    key.write_bytes(b"synthetic-local-signing-key")
    package = workspace / "src" / "aipc"
    package.mkdir(parents=True)
    init_file = package / "__init__.py"
    init_file.write_text("def marker():\n    return 42\n", encoding="utf-8")
    baseline = _init_git_worktree(workspace)
    allowed = ["candidate.py"]
    if with_git_file is not None:
        rel, content = with_git_file
        target_f = workspace / rel
        target_f.parent.mkdir(parents=True, exist_ok=True)
        target_f.write_text(content, encoding="utf-8")
        subprocess.run(["git", "-C", str(workspace), "add", rel], check=True, capture_output=True)
        allowed.append(rel)
    candidate = _init_git_worktree(workspace, "x = 2\n")
    subprocess.run(
        ["git", "clone", "--quiet", "--no-local", str(workspace), str(stable)],
        check=True,
        capture_output=True,
    )
    task = worker.task.model_copy(
        update={
            "task_type": BOOTSTRAP_TASK_TYPE,
            "allowed_tools": [],
            "phase_id": "bootstrap-review",
            "task_id": "review-engine-bootstrap",
        }
    )
    project = worker.project.model_dump(mode="json")
    project["phases"][0]["id"] = task.phase_id
    project["phases"][0]["acceptance_criteria"] = [
        c for c in project["phases"][0]["acceptance_criteria"] if c["required"]
    ]
    state = worker.state.model_copy(
        update={"current_phase": task.phase_id, "active_task_id": task.task_id}
    )
    receipt = CandidateVerificationReceipt(
        candidate_sha=candidate,
        isolation_mode="isolated_subprocess",
        import_origin_verified=True,
        import_origin_report=CandidateImportOriginReport(
            verified=True,
            expected_candidate_src=str(package),
            actual_imported_file=str(init_file),
        ),
        sanitized_env_verified=True,
        exit_code=0,
        passed=True,
        status_code="OK",
        summary="1 passed in 0.01s",
    )
    receipt_path = tmp_path / "verify.json"
    receipt_path.write_text(receipt.model_dump_json(), encoding="utf-8")
    test_log = tmp_path / "pytest.log"
    test_log.write_bytes(b"1 passed in 0.01s\n")
    prep = BootstrapReviewPreparation(
        project=project,
        state=state,
        task=task,
        checkpoint=worker.checkpoint.model_copy(
            update={
                "git_commit": candidate,
                "phase_id": task.phase_id,
                "checkpoint_id": f"phase-{task.phase_id}-attempt-01",
                "git_ref": f"refs/tags/aipc/{task.project_id}/phase-{task.phase_id}/attempt-01",
                "parent_checkpoint": f"phase-{task.phase_id}-pre",
            }
        ),
        phase_stage=worker.phase_stage,
        rules=(),
        evidence_root=str(tmp_path / "bootstrap-ev"),
        bootstrap=BootstrapEvidence(
            task_id=task.task_id,
            author_id="fixture-supervisor",
            author_provider="openai",
            author_session_id=str(uuid4()),
            baseline_sha=baseline,
            candidate_sha=candidate,
            allowed_paths=tuple(sorted(allowed)),
            tests=TestSummary(total=1, passed=1, failed=0, skipped=0),
        ),
    )
    return prep, receipt_path, test_log, worker_job, workspace, stable, private, key


def test_r7_f2_claim_bootstrap_review_durability_and_exclusivity(
    tmp_path, monkeypatch, review_case
):
    prep, receipt_path, test_log, worker_job, workspace, stable, private, key = (
        _setup_bootstrap_prep(tmp_path, review_case)
    )
    ctx = build_bootstrap_evidence(
        context=prep,
        verification_receipt_path=receipt_path,
        test_log_path=test_log,
    )
    policy = private / "policy.yaml"
    policy.write_bytes(worker_job.trust_context.policy_path.read_bytes())
    grant = private / "grant.json"
    claim = private / "claim.json"
    cli = private / "cli.json"
    gate_receipt = private / f"b02_reviewer_gate_{ctx.task.task_id}_att_{ctx.task.attempt:02d}.json"
    job = C7ReviewJob.model_validate(
        worker_job.model_dump(mode="json")
        | {
            "review_context": ctx.model_dump(mode="json"),
            "expected_candidate_sha": ctx.bootstrap.candidate_sha,
            "worker_agent_id": None,
            "worker_provider_family": None,
            "worker_session_id": None,
            "planner_provider_family": None,
            "planner_session_id": None,
            "explicit_binding_id": "reviewer-codex-strict",
            "cli_receipt_path": str(cli),
            "gate_config": worker_job.gate_config.model_dump(mode="json")
            | {
                "evidence_output_dir": str(private),
                "independence_policy": "allow_isolated_same_provider_fallback",
            },
            "trust_context": worker_job.trust_context.model_dump(mode="json")
            | {
                "policy_path": str(policy),
                "trusted_external_root": str(private),
                "approval_path": str(grant),
                "expected_approval_id": "bootstrap-f2",
                "expected_milestone_id": BOOTSTRAP_MILESTONE,
            },
            "task_contract": worker_job.task_contract.model_dump(mode="json")
            | {
                "phase_id": ctx.task.phase_id,
                "task_id": ctx.task.task_id,
                "milestone_id": BOOTSTRAP_MILESTONE,
                "title": "F2 durable claim",
                "objective": "Verify fsync durability",
                "in_scope": list(ctx.bootstrap.allowed_paths),
                "approval_id": "bootstrap-f2",
                "approval_evidence_path": str(grant),
                "max_attempts": 1,
            },
        }
    )
    now = datetime.now(UTC)
    approval = BootstrapReviewAuthority(
        commander_id="K.TRITOD",
        approval_id="bootstrap-f2",
        project_id=ctx.task.project_id,
        phase_id=ctx.task.phase_id,
        task_id=ctx.task.task_id,
        issued_at=now - timedelta(minutes=1),
        expires_at=now + timedelta(hours=1),
        context_sha256=digest(ctx),
        job_sha256=digest(job),
        harness_sha256="a" * 64,
    )
    signed = sign_bootstrap_review_authority(approval, key, forbidden_roots=(workspace, stable))
    raw_grant = signed.model_dump_json().encode("utf-8")
    grant.write_bytes(raw_grant)
    trust = BootstrapReviewTrust(
        grant_path=grant,
        grant_sha256=hashlib.sha256(raw_grant).hexdigest(),
        hmac_key_path=key,
        expected_commander_id="K.TRITOD",
        gate_receipt_path=gate_receipt,
        cli_receipt_path=cli,
        invocation_claim_path=claim,
        excluded_roots=(workspace, stable),
    )
    spec_path = private / "trust.json"
    raw_spec = trust.model_dump_json().encode("utf-8")
    spec_path.write_bytes(raw_spec)
    spec_sha = hashlib.sha256(raw_spec).hexdigest()

    fsync_calls = []
    real_fsync = os.fsync

    def spy_fsync(fd):
        fsync_calls.append(fd)
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", spy_fsync)
    with bootstrap_review_trust(spec_path, spec_sha), bound_bootstrap_job(digest(job)):
        claim_bootstrap_review(ctx)
        assert len(fsync_calls) == 1
        assert claim.exists()
        with pytest.raises(FileExistsError):
            claim_bootstrap_review(ctx)

    claim2 = private / "claim2.json"
    trust2 = trust.model_copy(update={"invocation_claim_path": claim2})
    raw_spec2 = trust2.model_dump_json().encode("utf-8")
    spec_path2 = private / "trust2.json"
    spec_path2.write_bytes(raw_spec2)

    def failing_fsync(_fd):
        raise OSError("disk flush failed")

    monkeypatch.setattr(os, "fsync", failing_fsync)
    with bootstrap_review_trust(spec_path2, hashlib.sha256(raw_spec2).hexdigest()):
        with bound_bootstrap_job(digest(job)), pytest.raises(OSError, match="disk flush failed"):
            claim_bootstrap_review(ctx)


def _synthetic_creds() -> tuple[tuple[str, str], ...]:
    return (
        ("bearer", "Bear" + "er synthetic_tok_987654"),
        ("sk", "s" + "k-synthetic1234567890"),
        ("aiza", "AI" + "za" + ("0" * 35)),
        ("kv", "api_" + "key" + "=" + "synthetic_value_123"),
        ("auth", "auth" + "orization" + ": " + "synthetic_hdr_123"),
        ("tok", "tok" + "en" + " = " + '"synthetic_str_val"'),
    )


@pytest.mark.parametrize("target_kind", ["git_diff", "test_log", "extra_evidence"])
@pytest.mark.parametrize("cred_idx", [0, 1, 2, 3, 4, 5])
def test_r7_f3_rejects_credentials_before_retention(tmp_path, review_case, target_kind, cred_idx):
    cred_name, secret_val = _synthetic_creds()[cred_idx]
    git_payload = (
        (f"notes_{cred_name}.txt", f"note: {secret_val}\n") if target_kind == "git_diff" else None
    )
    prep, receipt_path, test_log, _, _, _, _, _ = _setup_bootstrap_prep(
        tmp_path, review_case, with_git_file=git_payload
    )
    if target_kind == "test_log":
        test_log.write_text(f"1 passed in 0.01s\n# {secret_val}\n", encoding="utf-8")
    extra = None
    if target_kind == "extra_evidence":
        ext = tmp_path / "outside_extra.txt"
        ext.write_text(f"data: {secret_val}\n", encoding="utf-8")
        extra = {"release_note": ext}

    with pytest.raises(SecretExposureError) as exc_info:
        build_bootstrap_evidence(
            context=prep,
            verification_receipt_path=receipt_path,
            test_log_path=test_log,
            extra_evidence=extra,
        )
    assert secret_val not in str(exc_info.value)
    assert not Path(prep.evidence_root).exists()


def test_r7_f3_allows_legitimate_contextvar_assignment_and_preserves_exact_bytes(
    tmp_path, review_case
):
    prep, receipt_path, test_log, _, workspace, _, private, _ = _setup_bootstrap_prep(
        tmp_path, review_case
    )
    ctrl_file = "tests/_aipc_controller/test_ctx.py"
    ctrl_src = private / "test_ctx.py"
    tok_ident = "tok" + "en"
    source_bytes = (
        "from contextvars import ContextVar\n"
        "_active = ContextVar('active')\n\n"
        "def test_ok():\n"
        f"    {tok_ident} = _active.set('ok')\n"
        "    observed = _active.get()\n"
        f"    _active.reset({tok_ident})\n"
        "    assert observed == 'ok'\n"
    ).encode()
    ctrl_src.write_bytes(source_bytes)
    manifest = build_trusted_harness_manifest(
        project_id=prep.task.project_id,
        milestone_id=BOOTSTRAP_MILESTONE,
        workspace=workspace,
        protected_rel_paths=("candidate.py",),
        protected_harness_globs=tuple(
            p for p in _DEFAULT_PROTECTED_HARNESS_GLOBS if p != "src/aipc/controller/task_queue.py"
        ),
        manifest_id="r7-f3-ctx",
        approval_id="bootstrap-f3",
        approval_evidence_path=private / "grant.json",
        trusted_manifest_file=private / "harness.json",
        required_criterion_ids=("AC-tests",),
        criterion_test_nodes={"AC-tests": (f"{ctrl_file}::test_ok",)},
        manifest_authority="stable_controller",
        controller_test_sources={ctrl_file: (ctrl_src, "fixture-ctrl", "test contextvar")},
    )
    receipts = TrustedAcceptanceHarnessValidator().execute_and_record_criteria(
        manifest=manifest,
        workspace=workspace,
        candidate_sha=prep.bootstrap.candidate_sha,
        phase_id=prep.task.phase_id,
        task_id=prep.task.task_id,
        attempt=prep.task.attempt,
    )
    logs = {}
    for p in private.glob("exec_*.json"):
        rec = json.loads(p.read_bytes())
        logs[rec["receipt"]["log_sha256"]] = rec["execution_log"].encode("utf-8")
    prepared = build_bootstrap_evidence(
        context=prep.model_copy(
            update={"project": _with_single_criterion(prep.project, "AC-tests")}
        ),
        verification_receipt_path=receipt_path,
        test_log_path=test_log,
        criterion_receipts=receipts,
        criterion_manifest=manifest,
        criterion_execution_logs=logs,
    )
    retained = (Path(prepared.evidence_root) / "criterion-source-001.py").read_bytes()
    assert retained == source_bytes

    # A Python source file with a real credential literal must still fail closed.
    bad_priv = private / "bad"
    bad_priv.mkdir()
    bad_src = bad_priv / "test_bad.py"
    bad_secret = "s" + "k-badpythonliteral123"
    bad_src.write_text(
        f'def test_bad():\n    val = "{bad_secret}"\n    assert val\n', encoding="utf-8"
    )
    bad_manifest = build_trusted_harness_manifest(
        project_id=prep.task.project_id,
        milestone_id=BOOTSTRAP_MILESTONE,
        workspace=workspace,
        protected_rel_paths=("candidate.py",),
        protected_harness_globs=tuple(
            p for p in _DEFAULT_PROTECTED_HARNESS_GLOBS if p != "src/aipc/controller/task_queue.py"
        ),
        manifest_id="r7-f3-bad",
        approval_id="bootstrap-f3-bad",
        approval_evidence_path=bad_priv / "grant2.json",
        trusted_manifest_file=bad_priv / "harness2.json",
        required_criterion_ids=("AC-tests",),
        criterion_test_nodes={"AC-tests": (f"{ctrl_file}::test_bad",)},
        manifest_authority="stable_controller",
        controller_test_sources={ctrl_file: (bad_src, "fixture-ctrl", "test bad literal")},
    )
    bad_receipts = TrustedAcceptanceHarnessValidator().execute_and_record_criteria(
        manifest=bad_manifest,
        workspace=workspace,
        candidate_sha=prep.bootstrap.candidate_sha,
        phase_id=prep.task.phase_id,
        task_id=prep.task.task_id,
        attempt=prep.task.attempt,
    )
    bad_logs = {}
    for p in bad_priv.glob("exec_*.json"):
        rec = json.loads(p.read_bytes())
        bad_logs[rec["receipt"]["log_sha256"]] = rec["execution_log"].encode("utf-8")
    prep2 = prep.model_copy(
        update={
            "evidence_root": str(tmp_path / "bootstrap-ev-bad"),
            "project": _with_single_criterion(prep.project, "AC-tests"),
        }
    )
    with pytest.raises(SecretExposureError):
        build_bootstrap_evidence(
            context=prep2,
            verification_receipt_path=receipt_path,
            test_log_path=test_log,
            criterion_receipts=bad_receipts,
            criterion_manifest=bad_manifest,
            criterion_execution_logs=bad_logs,
        )
    assert not Path(prep2.evidence_root).exists()


def _with_single_criterion(project, cid: str):
    data = project.model_dump(mode="json")
    data["phases"][0]["acceptance_criteria"] = [
        {"id": cid, "statement": "Verify R7 criterion", "required": True}
    ]
    return type(project).model_validate(data)


def test_r7_f5_extra_evidence_validation_and_coverage_binding(tmp_path, review_case):
    prep, receipt_path, test_log, worker_job, workspace, stable, private, key = (
        _setup_bootstrap_prep(tmp_path, review_case)
    )
    ext_dir = tmp_path / "release_docs"
    ext_dir.mkdir()
    good1 = ext_dir / "ci_summary.json"
    good1.write_text('{"run": 47548514727, "status": "SUCCESS"}\n', encoding="utf-8")
    good2 = ext_dir / "final04.json"
    good2.write_text('{"status": "PASS", "violations": []}\n', encoding="utf-8")

    # Negative validations
    bad_key = ext_dir / "signed-engine-review.json"
    bad_key.write_text("{}\n", encoding="utf-8")
    bad_pem = ext_dir / "private.pem"
    bad_pem.write_text("dummy\n", encoding="utf-8")
    inside_ws = workspace / "inside.json"
    inside_ws.write_text("{}\n", encoding="utf-8")
    oversized = ext_dir / "huge.json"
    oversized.write_text("x" * 1024 + "\n", encoding="utf-8")

    for bad_map in (
        {"git_diff": good1},
        {"criterion-extra": good1},
        {"release-contribution-009": good1},
        {"bad/id": good1},
        {"signed_grant": bad_key},
        {"bad_pem": bad_pem},
        {"rel_path": Path("relative.json")},
        {"trav": Path(str(ext_dir) + "/../outside.json")},
        {"in_ws": inside_ws},
    ):
        with pytest.raises(ValueError):
            build_bootstrap_evidence(
                context=prep,
                verification_receipt_path=receipt_path,
                test_log_path=test_log,
                extra_evidence=bad_map,
            )

    small_prep = prep.model_copy(update={"max_artifact_bytes": 512})
    with pytest.raises(ValueError):
        build_bootstrap_evidence(
            context=small_prep,
            verification_receipt_path=receipt_path,
            test_log_path=test_log,
            extra_evidence={"oversized": oversized},
        )
    inside_ws.unlink()

    # Positive integration with full review request, coverage digests, and PhaseGate
    grant = private / "grant.json"
    ctrl_file = "tests/_aipc_controller/test_f5_scope.py"
    ctrl_src = private / "test_f5_scope.py"
    ctrl_src.write_bytes(b"from aipc import marker\n\ndef test_f5():\n    assert marker() == 42\n")
    req_cids = tuple(c.id for c in prep.project.phases[0].acceptance_criteria if c.required)
    manifest = build_trusted_harness_manifest(
        project_id=prep.task.project_id,
        milestone_id=BOOTSTRAP_MILESTONE,
        workspace=workspace,
        protected_rel_paths=("candidate.py",),
        protected_harness_globs=tuple(
            p for p in _DEFAULT_PROTECTED_HARNESS_GLOBS if p != "src/aipc/controller/task_queue.py"
        ),
        manifest_id="r7-f5-manifest",
        approval_id="bootstrap-f5",
        approval_evidence_path=grant,
        trusted_manifest_file=private / "f5-harness.json",
        required_criterion_ids=req_cids,
        criterion_test_nodes={cid: (f"{ctrl_file}::test_f5",) for cid in req_cids},
        manifest_authority="stable_controller",
        controller_test_sources={ctrl_file: (ctrl_src, "fixture-ctrl", "f5 acceptance")},
    )
    criterion_receipts = TrustedAcceptanceHarnessValidator().execute_and_record_criteria(
        manifest=manifest,
        workspace=workspace,
        candidate_sha=prep.bootstrap.candidate_sha,
        phase_id=prep.task.phase_id,
        task_id=prep.task.task_id,
        attempt=prep.task.attempt,
    )
    execution_logs = {}
    for exec_path in private.glob("exec_*.json"):
        record = json.loads(exec_path.read_bytes())
        execution_logs[record["receipt"]["log_sha256"]] = record["execution_log"].encode()

    prepared = build_bootstrap_evidence(
        context=prep,
        verification_receipt_path=receipt_path,
        test_log_path=test_log,
        extra_evidence={"ci_summary": good1, "final04_receipt": good2},
        criterion_receipts=criterion_receipts,
        criterion_manifest=manifest,
        criterion_execution_logs=execution_logs,
    )
    assert prepared.required_review_evidence == ("ci_summary", "final04_receipt")

    policy = private / "policy.yaml"
    policy.write_bytes(worker_job.trust_context.policy_path.read_bytes())
    claim = private / "claim.json"
    cli = private / "cli.json"
    gate_receipt = (
        private / f"b02_reviewer_gate_{prepared.task.task_id}_att_{prepared.task.attempt:02d}.json"
    )
    job = C7ReviewJob.model_validate(
        worker_job.model_dump(mode="json")
        | {
            "review_context": prepared.model_dump(mode="json"),
            "expected_candidate_sha": prepared.bootstrap.candidate_sha,
            "worker_agent_id": None,
            "worker_provider_family": None,
            "worker_session_id": None,
            "planner_provider_family": None,
            "planner_session_id": None,
            "explicit_binding_id": "reviewer-codex-strict",
            "cli_receipt_path": str(cli),
            "gate_config": worker_job.gate_config.model_dump(mode="json")
            | {
                "evidence_output_dir": str(private),
                "independence_policy": "allow_isolated_same_provider_fallback",
                "max_prompt_bytes": 262144,
            },
            "trust_context": worker_job.trust_context.model_dump(mode="json")
            | {
                "policy_path": str(policy),
                "trusted_external_root": str(private),
                "approval_path": str(grant),
                "expected_approval_id": "bootstrap-f5",
                "expected_milestone_id": BOOTSTRAP_MILESTONE,
            },
            "task_contract": worker_job.task_contract.model_dump(mode="json")
            | {
                "phase_id": prepared.task.phase_id,
                "task_id": prepared.task.task_id,
                "milestone_id": BOOTSTRAP_MILESTONE,
                "title": "F5 extra evidence",
                "objective": "Verify extra evidence flow",
                "in_scope": list(prepared.bootstrap.allowed_paths),
                "approval_id": "bootstrap-f5",
                "approval_evidence_path": str(grant),
                "max_attempts": 1,
            },
        }
    )
    job_path = private / "job.json"
    job_path.write_text(job.model_dump_json(), encoding="utf-8")
    now = datetime.now(UTC)
    approval = BootstrapReviewAuthority(
        commander_id="K.TRITOD",
        approval_id="bootstrap-f5",
        project_id=prepared.task.project_id,
        phase_id=prepared.task.phase_id,
        task_id=prepared.task.task_id,
        issued_at=now - timedelta(minutes=1),
        expires_at=now + timedelta(hours=1),
        context_sha256=digest(prepared),
        job_sha256=digest(job),
        harness_sha256=digest(manifest),
    )
    signed = sign_bootstrap_review_authority(approval, key, forbidden_roots=(workspace, stable))
    raw_grant = signed.model_dump_json().encode("utf-8")
    grant.write_bytes(raw_grant)
    trust = BootstrapReviewTrust(
        grant_path=grant,
        grant_sha256=hashlib.sha256(raw_grant).hexdigest(),
        hmac_key_path=key,
        expected_commander_id="K.TRITOD",
        gate_receipt_path=gate_receipt,
        cli_receipt_path=cli,
        invocation_claim_path=claim,
        excluded_roots=(workspace, stable),
    )
    spec_path = private / "trust.json"
    raw_spec = trust.model_dump_json().encode("utf-8")
    spec_path.write_bytes(raw_spec)
    spec_sha = hashlib.sha256(raw_spec).hexdigest()

    cfg = LLMReviewerConfig(
        reviewer_id="reviewer-codex-strict",
        provider="openai",
        model="codex-subscription-default",
        max_request_bytes=262144,
        max_content_bytes=229376,
    )
    from aipc.review.llm.models import LLMReviewRawResult

    with bootstrap_review_trust(spec_path, spec_sha):
        _, evidence = checked_context(prepared)
        cov = bootstrap_coverage_digests(prepared, evidence)
        req = build_request(prepared, cfg)

        # Missing extra evidence in coverage declaration must force REVISE
        prop_incomplete = proposal(req)
        prop_incomplete["coverage"] = {
            "evidence": [
                {"evidence_id": eid, "sha256": sha}
                for eid, sha in cov.items()
                if eid != "ci_summary"
            ],
            "limitations": [],
        }
        for c in prop_incomplete["criteria"]:
            c["evidence_ids"] = sorted(cov)
        revise_res = normalize(
            prepared,
            req,
            LLMReviewRawResult(
                request_id=req.request_id,
                provider="openai",
                response_id=str(uuid4()),
                model=cfg.model,
                status="completed",
                payload=json.dumps(prop_incomplete),
            ),
        )
    assert {"ci_summary", "final04_receipt", "git_diff", "verification_receipt"} <= set(cov)
    assert cov["ci_summary"] == hashlib.sha256(good1.read_bytes()).hexdigest()
    req_body = json.loads(req.input_json)
    cov_ids = {row["evidence_id"] for row in req_body["required_review_coverage"]}
    assert cov_ids == set(cov)
    assert revise_res.verdict == "REVISE"

    # Full end-to-end native job with complete coverage passes

    async def runner(request, _env, _sess):
        body = json.loads(request.input_json)
        ev_root = Path(body["retained_evidence_directory"])
        cov_map = {r["evidence_id"]: r["sha256"] for r in body["required_review_coverage"]}
        assert "ci_summary" in cov_map and "final04_receipt" in cov_map
        for r in body["required_review_coverage"]:
            assert hashlib.sha256((ev_root / r["path"]).read_bytes()).hexdigest() == r["sha256"]
        resp = proposal(request)
        resp["coverage"] = {
            "evidence": [{"evidence_id": k, "sha256": v} for k, v in cov_map.items()],
            "limitations": [],
        }
        for c in resp["criteria"]:
            c["evidence_ids"] = list(cov_map)
        return LLMReviewRawResult(
            request_id=request.request_id,
            provider="openai",
            model=request.config.model,
            response_id=str(uuid4()),
            status="completed",
            payload=json.dumps(resp),
        )

    code, cli_rec = run_subscription_reviewer_job(
        job_path,
        bootstrap_trust=(spec_path, hashlib.sha256(raw_spec).hexdigest()),
        runtime_probe=lambda: _probe(codex_ok=True, agy_ok=True),
        transport_factory=_truthful_transport_factory(runner),
    )
    assert code == EXIT_PASS
    assert cli_rec is not None and cli_rec.gate_outcome == "PASS"
