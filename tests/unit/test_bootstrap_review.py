"""Deterministic bootstrap review tests. Provider and signing material are synthetic."""

import hashlib
import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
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
    StableCandidateConfig,
)
from aipc.domain.enums import ChangeType, ReviewVerdict
from aipc.domain.models import FileChange
from aipc.review.bootstrap import (
    BOOTSTRAP_MILESTONE,
    BOOTSTRAP_TASK_TYPE,
    BootstrapReviewAuthority,
    BootstrapReviewTrust,
    bootstrap_review_trust,
    build_bootstrap_evidence,
    load_retained_bootstrap_decision,
    sign_bootstrap_review_authority,
)
from aipc.review.context import checked_context, digest
from aipc.review.errors import PhaseGateError, ReviewContextError
from aipc.review.gate import PhaseGate
from aipc.review.llm.errors import LLMReviewError
from aipc.review.llm.models import LLMReviewRawResult
from aipc.review.models import BootstrapEvidence, BootstrapReviewPreparation, CriterionRule
from aipc.review.reviewer import DeterministicReviewer, bind_review
from aipc.review.subscription_reviewer_gate import (
    EXIT_MALFORMED_JOB,
    EXIT_PASS,
    EXIT_REVISE_OR_BLOCKED,
    C7ReviewJob,
    _codex_bootstrap_output,
    run_subscription_reviewer_job,
)
from aipc.review.trusted_acceptance_harness import (
    _DEFAULT_PROTECTED_HARNESS_GLOBS,
    SelfDevelopmentDogfoodingCoordinator,
    TrustedAcceptanceHarnessValidator,
    build_trusted_harness_manifest,
)

_TASK_QUEUE = "src/aipc/controller/task_queue.py"
_OTHER_PROTECTED_FILE = "src/aipc/approvals/control.py"


def test_bootstrap_authority_requires_a_bounded_window():
    now = datetime.now(UTC)
    fields = {
        "commander_id": "K.TRITOD",
        "approval_id": "approval-bootstrap",
        "project_id": "test",
        "phase_id": "bootstrap",
        "task_id": "review",
        "issued_at": now,
        "expires_at": now + timedelta(hours=2),
        "context_sha256": "a" * 64,
        "job_sha256": "b" * 64,
        "harness_sha256": "c" * 64,
    }
    assert BootstrapReviewAuthority(**fields).commander_id == "K.TRITOD"
    for expiry in (now, now - timedelta(seconds=1), now + timedelta(hours=25)):
        with pytest.raises(ValueError, match="validity window"):
            BootstrapReviewAuthority(**(fields | {"expires_at": expiry}))


@pytest.fixture
def bootstrap_case(tmp_path, review_case, request):
    _, worker_job, workspace, stable = _build_job_bundle(review_case, tmp_path)
    worker = worker_job.review_context
    private = tmp_path / "operator"
    private.mkdir()
    key = private / "synthetic-key.txt"
    key.write_bytes(b"synthetic-local-signing-key")
    package = workspace / "src" / "aipc"
    package.mkdir(parents=True)
    import_file = package / "__init__.py"
    import_file.write_text("def release_marker():\n    return 42\n", encoding="utf-8")
    test_file = workspace / "tests" / "trusted" / "test_scope.py"
    test_file.parent.mkdir(parents=True)
    test_file.write_text(
        "from aipc import release_marker\n\ndef test_scope():\n    assert release_marker() == 42\n",
        encoding="utf-8",
    )
    mode = getattr(request, "param", False)
    ptm2 = mode == "ptm2"
    controller = mode == "controller"
    protected_path = _OTHER_PROTECTED_FILE if mode == "other" else _TASK_QUEUE
    protected_file = workspace / protected_path
    if isinstance(mode, str) and not (controller or ptm2):
        protected_file.parent.mkdir(parents=True, exist_ok=True)
        protected_file.write_bytes(b"baseline = True\n")
    baseline = _init_git_worktree(workspace)
    if ptm2:
        (workspace / "README.md").write_text("Fixture guide.\n", encoding="utf-8")
    if isinstance(mode, str) and not (controller or ptm2):
        protected_file.write_bytes(b"baseline = False\n")
    candidate = _init_git_worktree(workspace, "x = 2\n")
    approved_paths = (
        ("candidate.py", protected_path)
        if isinstance(mode, str) and not (controller or ptm2)
        else ("candidate.py",)
    )
    if ptm2:
        approved_paths += ("README.md",)
    subprocess.run(
        ["git", "clone", "--quiet", "--no-local", str(workspace), str(stable)],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(stable), "checkout", "--quiet", "--detach", baseline],
        check=True,
        capture_output=True,
    )
    stable_sha = baseline
    import_report = CandidateImportOriginReport(
        verified=True,
        expected_candidate_src=str(package),
        actual_imported_file=str(import_file),
    )
    author_session = str(uuid4())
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
        criterion
        for criterion in project["phases"][0]["acceptance_criteria"]
        if criterion["required"]
    ]
    state = worker.state.model_copy(
        update={"current_phase": task.phase_id, "active_task_id": task.task_id}
    )
    receipt = CandidateVerificationReceipt(
        candidate_sha=candidate,
        isolation_mode="isolated_subprocess",
        import_origin_verified=True,
        import_origin_report=import_report,
        sanitized_env_verified=True,
        exit_code=0,
        passed=True,
        status_code="OK",
        summary="Synthetic isolated verification receipt",
    )
    receipt_path = tmp_path / "isolated-verification.json"
    receipt_path.write_text(receipt.model_dump_json(), encoding="utf-8")
    test_log = tmp_path / "native-pytest.log"
    test_log.write_bytes(b"10 passed in 0.1s\n")
    preparation = BootstrapReviewPreparation(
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
        rules=(
            CriterionRule(criterion_id="AC-tests", kind="artifact", target="criterion-AC-tests"),
        ),
        evidence_root=str(tmp_path / "bootstrap-evidence"),
        bootstrap=BootstrapEvidence(
            task_id=task.task_id,
            author_id="fixture-supervisor",
            author_provider="openai",
            author_session_id=author_session,
            baseline_sha=baseline,
            candidate_sha=candidate,
            allowed_paths=approved_paths,
            tests=worker.agent_result.tests,
            review_plan={
                "contract": "PTM-2",
                "groups": [
                    dict(
                        group_id="candidate-control",
                        risk="high",
                        rationale="Changes execution behavior exercised by the release fixture.",
                        paths=("candidate.py",),
                    ),
                    dict(
                        group_id="fixture-guide",
                        risk="focused",
                        rationale="Presentation and navigation in the fixture README.",
                        paths=("README.md",),
                    ),
                ],
            }
            if ptm2
            else None,
        ),
    )
    grant = private / "commander-review.json"
    policy = private / "external-policy.yaml"
    policy.write_bytes(worker_job.trust_context.policy_path.read_bytes())
    pin_queue = mode in ("pinned", "wrong-pin")
    pinned_paths = ("tests/trusted/test_scope.py",)
    if pin_queue:
        pinned_paths += (_TASK_QUEUE,)
    if mode == "wrong-pin":
        protected_file.write_bytes(b"baseline = True\n")
    criterion_file = "tests/trusted/test_scope.py"
    controller_options = {}
    if controller:
        criterion_file = "tests/_aipc_controller/test_contract.py"
        source = private / "test_controller_contract.py"
        source.write_bytes(
            b"from aipc import release_marker\n\n"
            b"def test_scope():\n    assert release_marker() % 7 == 0\n"
        )
        controller_options = dict(
            manifest_authority="stable_controller",
            controller_test_sources={
                criterion_file: (source, "fixture-controller", "synthetic independent inventory")
            },
        )
    manifest = build_trusted_harness_manifest(
        project_id=task.project_id,
        milestone_id=BOOTSTRAP_MILESTONE,
        workspace=workspace,
        protected_rel_paths=pinned_paths,
        protected_harness_globs=tuple(
            path
            for path in _DEFAULT_PROTECTED_HARNESS_GLOBS
            if path != _TASK_QUEUE or mode not in ("pinned", "missing-pin", "wrong-pin")
        ),
        manifest_id="bootstrap-synthetic",
        approval_id="bootstrap-approval",
        approval_evidence_path=grant,
        trusted_manifest_file=private / "trusted-harness.json",
        required_criterion_ids=("AC-tests", "AC-design"),
        criterion_test_nodes={
            "AC-tests": (f"{criterion_file}::test_scope",),
            "AC-design": (f"{criterion_file}::test_scope",),
        },
        **controller_options,
    )
    if mode == "wrong-pin":
        protected_file.write_bytes(b"baseline = False\n")
    criterion_receipts = TrustedAcceptanceHarnessValidator().execute_and_record_criteria(
        manifest=manifest,
        workspace=workspace,
        candidate_sha=candidate,
        phase_id=task.phase_id,
        task_id=task.task_id,
        attempt=task.attempt,
    )
    execution_logs = {}
    for path in private.glob("exec_*.json"):
        record = json.loads(path.read_bytes())
        execution_logs[record["receipt"]["log_sha256"]] = record["execution_log"].encode()
    context = build_bootstrap_evidence(
        context=preparation,
        verification_receipt_path=receipt_path,
        test_log_path=test_log,
        criterion_receipts=criterion_receipts,
        criterion_manifest=manifest,
        criterion_execution_logs=execution_logs,
    )
    job = C7ReviewJob.model_validate(
        worker_job.model_dump(mode="json")
        | {
            "review_context": context.model_dump(mode="json"),
            "expected_candidate_sha": candidate,
            "worker_agent_id": None,
            "worker_provider_family": None,
            "worker_session_id": None,
            "planner_provider_family": None,
            "planner_session_id": None,
            "explicit_binding_id": "reviewer-codex-strict",
            "cli_receipt_path": str(private / "cli.json"),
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
                "expected_approval_id": "bootstrap-approval",
                "expected_milestone_id": BOOTSTRAP_MILESTONE,
            },
            "task_contract": worker_job.task_contract.model_dump(mode="json")
            | {
                "phase_id": task.phase_id,
                "task_id": task.task_id,
                "milestone_id": BOOTSTRAP_MILESTONE,
                "title": "Review authenticated bootstrap",
                "objective": "Review this exact bootstrap",
                "in_scope": approved_paths,
                "approval_id": "bootstrap-approval",
                "approval_evidence_path": str(grant),
                "max_attempts": 1,
            },
        }
    )
    job_path = private / "engine-review-job.json"
    job_path.write_text(job.model_dump_json(), encoding="utf-8")
    now = datetime.now(UTC)
    approval = BootstrapReviewAuthority(
        commander_id="K.TRITOD",
        approval_id="bootstrap-approval",
        project_id=task.project_id,
        phase_id=task.phase_id,
        task_id=task.task_id,
        issued_at=now - timedelta(minutes=1),
        expires_at=now + timedelta(hours=1),
        context_sha256=digest(context),
        job_sha256=digest(job),
        harness_sha256=digest(manifest),
    )
    claim = private / "claim.json"
    gate_receipt = private / f"b02_reviewer_gate_{task.task_id}_att_{task.attempt:02d}.json"

    def establish(grant_override=None, *, corrupt_signature=False):
        signed = sign_bootstrap_review_authority(
            grant_override or approval,
            key,
            forbidden_roots=(workspace, stable),
        )
        if corrupt_signature:
            signed = signed.model_copy(update={"hmac_sha256": "0" * 64})
        raw_grant = signed.model_dump_json().encode()
        grant.write_bytes(raw_grant)
        spec = BootstrapReviewTrust(
            grant_path=grant,
            grant_sha256=hashlib.sha256(raw_grant).hexdigest(),
            hmac_key_path=key,
            expected_commander_id=approval.commander_id,
            gate_receipt_path=gate_receipt,
            cli_receipt_path=Path(job.cli_receipt_path),
            invocation_claim_path=claim,
            excluded_roots=(workspace, stable),
        )
        spec_path = private / "private-trust.json"
        raw_spec = spec.model_dump_json().encode()
        spec_path.write_bytes(raw_spec)
        return spec_path, hashlib.sha256(raw_spec).hexdigest()

    return SimpleNamespace(
        job=job,
        worker_job=worker_job,
        context=context,
        manifest=manifest,
        receipt=receipt,
        approval=approval,
        establish=establish,
        job_path=job_path,
        workspace=workspace,
        claim=claim,
        stable=stable,
        stable_sha=stable_sha,
        import_report=import_report,
        criterion_receipts=criterion_receipts,
    )


def _run(case, trust, *, returned_session=None, calls=None, coverage_case=None):
    async def runner(request, _environment, _session):
        if calls is not None:
            calls.append(request)
        body = json.loads(request.input_json)
        assert "agent_result" not in body and "worker" not in body
        assert body["authorship"]["category"] == "SUPERVISOR_AUTHORED_BOOTSTRAP"
        assert request.config.schema_retries == 0
        evidence_root = Path(body["retained_evidence_directory"])
        expected = {
            item.evidence_id
            for item in case.context.evidence.items
            if item.evidence_id.startswith("criterion-")
        }
        response = proposal(request)
        if "release_review_plan" in body:
            assert not body["bounded_evidence_content"]
            assert "required_review_coverage" not in body
            assert request.manifest.release_contract == "PTM-2"
            entries = body["evidence_selection"]
            assert expected <= {item["evidence_id"] for item in entries}
            for entry in entries:
                if entry["status"] == "retained":
                    raw = (evidence_root / entry["path"]).read_bytes()
                    assert entry["original_digest"] == hashlib.sha256(raw).hexdigest()
            groups = [
                dict(
                    group_id=group["group_id"],
                    sha256="a" * 64 if coverage_case == "wrong-digest" else group["sha256"],
                    inspected="focused"
                    if coverage_case == "partial" or group["risk"] == "focused"
                    else "full",
                    summary="Inspected the exact Candidate behavior.",
                    limitations=["Focused on usage."]
                    if group["risk"] == "focused"
                    else ["Incomplete."]
                    if coverage_case == "limitation"
                    else [],
                )
                for group in body["release_review_plan"]["groups"]
            ]
            if coverage_case == "duplicate":
                groups += groups
            response["coverage"] = dict(
                risk_confirmed=coverage_case != "disagree",
                groups=[] if coverage_case == "omit-group" else groups,
            )
        else:
            retained = body["required_criterion_artifacts"]
            assert {item["evidence_id"] for item in retained} == expected
            for item in body["required_criterion_artifacts"]:
                assert (
                    hashlib.sha256((evidence_root / item["path"]).read_bytes()).hexdigest()
                    == item["sha256"]
                )
            coverage = {
                item["evidence_id"]: item["sha256"]
                for item in body.get("required_review_coverage", [])
            }
            if coverage_case == "missing-diff":
                coverage.pop("git_diff")
            if coverage_case == "missing-artifact":
                coverage.pop("verification_receipt")
            if coverage_case == "wrong-digest":
                coverage["git_diff"] = "a" * 64
            if coverage_case != "absent":
                response["coverage"] = dict(
                    evidence=[dict(evidence_id=name, sha256=pin) for name, pin in coverage.items()],
                    limitations=["incomplete"] if coverage_case == "partial" else [],
                )
        if coverage_case == "wrong-request":
            response["request_id"] = "b" * 64
        for criterion in response["criteria"]:
            if criterion["status"] == "PASS":
                criterion["evidence_ids"] = [f"criterion-{criterion['criterion_id']}"]
        return LLMReviewRawResult(
            request_id=request.request_id,
            provider="openai",
            model=request.config.model,
            response_id=returned_session or str(uuid4()),
            status="completed",
            payload=json.dumps(response),
        )

    return run_subscription_reviewer_job(
        case.job_path,
        bootstrap_trust=trust,
        runtime_probe=lambda: _probe(codex_ok=True, agy_ok=True),
        transport_factory=_truthful_transport_factory(runner),
    )


@pytest.mark.parametrize("bootstrap_case", ["ptm2"], indirect=True)
@pytest.mark.parametrize(
    "coverage_case",
    [None, "omit-group", "wrong-digest", "duplicate", "partial", "limitation", "disagree"],
)
def test_ptm2_bootstrap_requires_bound_high_risk_inspection(bootstrap_case, coverage_case):
    code, receipt = _run(bootstrap_case, bootstrap_case.establish(), coverage_case=coverage_case)
    assert bootstrap_case.claim.is_file()
    if coverage_case is None:
        assert code == EXIT_PASS
        assert receipt.canonical_review.verdict == "PASS"
    else:
        assert code == EXIT_REVISE_OR_BLOCKED
        assert receipt.canonical_review.verdict == "REVISE"
    assert receipt.phase_gate_decision.verdict == receipt.canonical_review.verdict


@pytest.mark.parametrize("bootstrap_case", ["ptm2"], indirect=True)
def test_ptm2_review_plan_change_invalidates_existing_authority(bootstrap_case):
    trust = bootstrap_case.establish()
    job = json.loads(bootstrap_case.job_path.read_bytes())
    plan = job["review_context"]["bootstrap"]["review_plan"]
    plan["groups"][0]["rationale"] = "Tampered rationale."
    bootstrap_case.job_path.write_text(json.dumps(job), encoding="utf-8")
    calls = []
    code, receipt = _run(bootstrap_case, trust, calls=calls)
    assert code == EXIT_MALFORMED_JOB
    assert receipt is None
    assert not calls and not bootstrap_case.claim.exists()


@pytest.mark.parametrize("bootstrap_case", [True], indirect=True)
def test_bootstrap_indexes_exact_criterion_logs(bootstrap_case):
    from aipc.review.bootstrap import check_bootstrap_observations
    from aipc.review.evidence import checked_evidence

    context = bootstrap_case.job.review_context
    evidence = checked_evidence(context)
    for receipt in json.loads(evidence["criterion-AC-tests"]):
        artifact_id = "criterion-execution-" + receipt["log_sha256"]
        assert hashlib.sha256(evidence[artifact_id]).hexdigest() == receipt["log_sha256"]
        with pytest.raises(ValueError, match="criterion execution evidence"):
            check_bootstrap_observations(context, {**evidence, artifact_id: b"truncated"})


@pytest.mark.parametrize(
    "coverage_case",
    ["absent", "missing-diff", "missing-artifact", "wrong-request", "wrong-digest", "partial"],
)
def test_bootstrap_review_rejects_incomplete_declared_coverage(bootstrap_case, coverage_case):
    code, result = _run(bootstrap_case, bootstrap_case.establish(), coverage_case=coverage_case)
    assert code != EXIT_PASS
    assert result is not None and result.gate_outcome != "PASS"


def test_valid_bootstrap_review_uses_native_gate_and_consumes_one_claim(bootstrap_case):
    case = bootstrap_case
    trust = case.establish()
    calls = []
    code, result = _run(case, trust, calls=calls)
    assert result is not None
    assert code == EXIT_PASS, result.reasons
    assert len(calls) == 1
    assert result.session_isolation_audit.worker_session_id is None
    assert (
        result.session_isolation_audit.bootstrap_author_session_id
        == case.context.bootstrap.author_session_id
    )
    assert (
        result.session_isolation_audit.reviewer_session_id
        != case.context.bootstrap.author_session_id
    )
    with bootstrap_review_trust(*trust):
        gate = load_retained_bootstrap_decision(case.context)
        assert PhaseGate().evaluate(gate.bound_review, case.context) == gate.phase_gate_decision
        from aipc.review.bootstrap import native_bootstrap_submission

        review = gate.bound_review.review
        altered = review.model_copy(
            update={
                "metadata": {
                    key: value
                    for key, value in review.metadata.items()
                    if key != "bootstrap_coverage"
                }
            }
        )
        bound = bind_review(
            case.context,
            altered,
            authority=gate.bound_review.authority,
            reviewed=gate.bound_review.provenance,
        )
        with native_bootstrap_submission(bound), pytest.raises(PhaseGateError, match="coverage"):
            PhaseGate().evaluate(bound, case.context)
    rerun, _ = _run(case, trust, calls=calls)
    assert rerun != EXIT_PASS
    assert len(calls) == 1


@pytest.mark.parametrize("bootstrap_case", [False, "missing-pin"], indirect=True)
@pytest.mark.parametrize("which", ["missing", "invalid", "expired", "commander", "job"])
def test_invalid_bootstrap_authority_is_rejected_before_dispatch(bootstrap_case, which):
    case = bootstrap_case
    now = datetime.now(UTC)
    updates = {
        "expired": {"issued_at": now - timedelta(hours=2), "expires_at": now - timedelta(hours=1)},
        "commander": {"commander_id": "different-commander"},
        "job": {"job_sha256": "0" * 64},
    }
    trust = (
        None
        if which == "missing"
        else case.establish(
            case.approval.model_copy(update=updates.get(which, {})),
            corrupt_signature=which == "invalid",
        )
    )

    def unexpected_probe():
        pytest.fail("Native runtime probe executed with invalid Commander authority")

    code, _ = run_subscription_reviewer_job(
        case.job_path, bootstrap_trust=trust, runtime_probe=unexpected_probe
    )
    assert code == EXIT_MALFORMED_JOB
    assert not case.claim.exists()


@pytest.mark.parametrize("bootstrap_case", [False, "missing-pin"], indirect=True)
@pytest.mark.parametrize(
    "field", ["author_session_id", "candidate_sha", "baseline_sha", "allowed_paths"]
)
def test_wrong_bootstrap_subject_rejected(bootstrap_case, field):
    case = bootstrap_case
    trust = case.establish()
    values = {
        "author_session_id": "wrong-session",
        "candidate_sha": "f" * 40,
        "baseline_sha": "f" * 40,
        "allowed_paths": ("another.py",),
    }
    modified = case.context.model_copy(
        update={
            "bootstrap": case.context.bootstrap.model_copy(update={field: values[field]}),
        }
    )
    with bootstrap_review_trust(*trust), pytest.raises(ReviewContextError):
        checked_context(modified)


@pytest.mark.parametrize("file_name", ["git.diff", "candidate-verification.json", "test.log"])
def test_tampered_retained_bootstrap_bytes_rejected(bootstrap_case, file_name):
    case = bootstrap_case
    trust = case.establish()
    path = Path(case.context.evidence_root) / file_name
    path.write_bytes(path.read_bytes() + b"tampered")
    with bootstrap_review_trust(*trust), pytest.raises(ReviewContextError):
        checked_context(case.context)


def test_ordinary_context_cannot_claim_typed_bootstrap_task(bootstrap_case):
    worker = bootstrap_case.worker_job.review_context
    task = worker.task.model_copy(update={"task_type": BOOTSTRAP_TASK_TYPE})
    with pytest.raises(ReviewContextError):
        checked_context(worker.model_copy(update={"task": task}))


def _acceptance(case, context, receipt=None):
    return TrustedAcceptanceHarnessValidator().evaluate_candidate(
        manifest=case.manifest,
        workspace=case.workspace,
        task_id=context.task.task_id,
        candidate_sha=context.bootstrap.candidate_sha,
        changed_files=context.evidence.git.changes,
        tests_summary=context.bootstrap.tests,
        verification_receipt=receipt or case.receipt,
        review_context=context,
    )


@pytest.mark.parametrize("bootstrap_case", [False, "pinned"], indirect=True)
def test_bootstrap_release_requires_native_independent_review_and_consistent_evidence(
    bootstrap_case,
):
    case = bootstrap_case
    trust = case.establish()
    with bootstrap_review_trust(*trust):
        synthetic = DeterministicReviewer().review(case.context)
        synthetic = synthetic.model_copy(
            update={
                "verdict": "PASS",
                "required_fixes": [],
                "next_phase_allowed": True,
                "criteria": [
                    criterion.model_copy(update={"status": "PASS", "evidence": ["git_summary"]})
                    if criterion.criterion_id == "AC-design"
                    else criterion
                    for criterion in synthetic.criteria
                ],
            }
        )
        bound = bind_review(case.context, synthetic, authority="reference")
        with pytest.raises(PhaseGateError, match="independent native bootstrap review"):
            PhaseGate().evaluate(bound, case.context)
        with pytest.raises(ReviewContextError, match="requires native bootstrap Reviewer"):
            _acceptance(case, case.context)
        with pytest.raises(ReviewContextError, match="differ from approved bootstrap evidence"):
            _acceptance(
                case, case.context, case.receipt.model_copy(update={"candidate_sha": "f" * 40})
            )


def test_codex_reviewer_session_collision_fails_closed(bootstrap_case):
    case = bootstrap_case
    code, _ = _run(
        case, case.establish(), returned_session=case.context.bootstrap.author_session_id
    )
    assert case.claim.is_file()
    assert code != EXIT_PASS


def test_codex_bootstrap_uses_actual_jsonl_thread_id():
    actual_session = str(uuid4())
    events = [
        {"type": "thread.started", "thread_id": actual_session},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "{}"}},
        {"type": "turn.completed"},
    ]
    assert _codex_bootstrap_output("\n".join(map(json.dumps, events))) == (actual_session, "{}")
    with pytest.raises(LLMReviewError, match="response_identity"):
        _codex_bootstrap_output("\n".join(map(json.dumps, events[1:])))


@pytest.mark.parametrize("bootstrap_case", [True, "pinned", "controller", "ptm2"], indirect=True)
def test_bootstrap_trusted_acceptance_reaches_only_human_merge_review(bootstrap_case):
    case = bootstrap_case
    trust = case.establish()
    code, result = _run(case, trust)
    assert code == EXIT_PASS, None if result is None else result.reasons
    config = StableCandidateConfig(
        stable_root=str(case.stable),
        candidate_worktree_root=str(case.workspace),
        pinned_stable_sha=case.stable_sha,
        candidate_sha=case.context.bootstrap.candidate_sha,
        verification_isolation="isolated_subprocess",
        allow_auto_promote_stable=False,
    )
    with bootstrap_review_trust(*trust):
        gate = load_retained_bootstrap_decision(case.context)
        bundle = SelfDevelopmentDogfoodingCoordinator().run_dogfooding_audit(
            stable_candidate_config=config,
            manifest=case.manifest,
            task_id=case.context.task.task_id,
            changed_files=case.context.evidence.git.changes,
            tests_summary=case.context.bootstrap.tests,
            import_origin_report=case.import_report,
            verification_receipt=case.receipt,
            review_verdict=ReviewVerdict.PASS,
            gate_verdict="PASS",
            reviewer_gate_decision=gate,
            review_context=case.context,
            criterion_test_nodes=case.manifest.criterion_test_nodes,
            criterion_execution_receipts=case.criterion_receipts,
        )
        assert bundle.next_authorized_action == "HUMAN_MERGE_REVIEW", (
            bundle.blockers,
            bundle.trusted_acceptance.findings,
        )
        assert bundle.trusted_acceptance.passed
        assert not bundle.auto_promote_stable_performed


@pytest.mark.parametrize("bootstrap_case", ["controller"], indirect=True)
def test_controller_inventory_rejects_candidate_namespace_and_blob_substitution(bootstrap_case):
    case = bootstrap_case
    workspace = case.workspace
    manifest = case.manifest
    (test_file,) = manifest.controller_tests
    namespace = (workspace / test_file).parent
    namespace.mkdir()
    validator = TrustedAcceptanceHarnessValidator()
    options = dict(
        manifest=manifest,
        workspace=workspace,
        candidate_sha=case.context.bootstrap.candidate_sha,
        phase_id=case.context.task.phase_id,
        task_id=case.context.task.task_id,
        attempt=case.context.task.attempt,
    )
    with pytest.raises(ValueError, match="Candidate defines Controller test namespace"):
        validator.execute_and_record_criteria(**options)
    namespace.rmdir()
    blob = (
        Path(manifest.trusted_manifest_path).parent
        / "operator-test-blobs"
        / manifest.pinned_file_sha256[test_file]
    )
    blob.chmod(0o600)
    blob.write_bytes(b"changed external test bytes")
    with pytest.raises(ValueError, match="operator test digest mismatch"):
        validator.execute_and_record_criteria(**options)


@pytest.mark.parametrize(
    ("bootstrap_case", "expected"),
    [
        ("missing-pin", None),
        ("wrong-pin", "PINNED_DIGEST_MISMATCH"),
        ("other", "PROTECTED_HARNESS_MODIFIED"),
    ],
    indirect=["bootstrap_case"],
)
def test_bootstrap_protection_requires_exact_pins(bootstrap_case, expected):
    case = bootstrap_case
    trust = case.establish()
    code, result = _run(case, trust)
    assert code == EXIT_PASS, None if result is None else result.reasons
    with bootstrap_review_trust(*trust):
        if expected is None:
            with pytest.raises(ReviewContextError, match="differ from approved bootstrap evidence"):
                _acceptance(case, case.context)
        else:
            evaluation = _acceptance(case, case.context)
            assert not evaluation.passed
            path = (
                _OTHER_PROTECTED_FILE if expected == "PROTECTED_HARNESS_MODIFIED" else _TASK_QUEUE
            )
            assert any(f.rule_id == expected and f.file_path == path for f in evaluation.findings)


@pytest.mark.parametrize("bootstrap_case", ["worker"], indirect=True)
def test_ordinary_worker_cannot_modify_protected_queue(bootstrap_case):
    case = bootstrap_case
    manifest = build_trusted_harness_manifest(
        project_id=case.context.task.project_id,
        milestone_id="milestone-c",
        workspace=case.workspace,
        protected_rel_paths=(_TASK_QUEUE,),
        trusted_manifest_dir=case.job_path.parent,
    )
    evaluation = TrustedAcceptanceHarnessValidator().evaluate_candidate(
        manifest=manifest,
        workspace=case.workspace,
        task_id="task-c03-queue-change",
        candidate_sha=case.context.bootstrap.candidate_sha,
        changed_files=(FileChange(path=_TASK_QUEUE, change_type=ChangeType.MODIFIED),),
        tests_summary=case.context.bootstrap.tests,
    )
    assert not evaluation.passed
    assert any(
        finding.rule_id == "PROTECTED_HARNESS_MODIFIED" and finding.file_path == _TASK_QUEUE
        for finding in evaluation.findings
    )


def test_release_contributions_require_contiguous_attributed_ranges(bootstrap_case):
    from aipc.review.models import ReleaseContribution

    author = bootstrap_case.context.bootstrap
    first = ReleaseContribution(
        parent_sha=author.baseline_sha,
        tip_sha="a" * 40,
        kind="historical_aggregate",
        author_id="historical-supervisor",
        author_provider="openai",
        author_session_id="historical-session",
        changed_paths=author.allowed_paths,
        attribution_sha256="b" * 64,
    )
    second = ReleaseContribution(
        parent_sha=first.tip_sha,
        tip_sha=author.candidate_sha,
        kind="supervisor_maintenance",
        author_id=author.author_id,
        author_provider=author.author_provider,
        author_session_id=author.author_session_id,
        changed_paths=author.allowed_paths,
        attribution_sha256="c" * 64,
    )
    data = author.model_dump(mode="json")
    assert "contributions" not in data
    assert "contribution_manifest_version" not in data
    versioned = {**data, "contribution_manifest_version": "1.0"}
    assert (
        type(author).model_validate({**versioned, "contributions": (first, second)}).contributions
    )
    with pytest.raises(ValueError, match="contiguous"):
        type(author).model_validate({**versioned, "contributions": (second, first)})
    with pytest.raises(ValueError, match="current authorship"):
        forged = second.model_copy(update={"author_session_id": "unattributed"})
        type(author).model_validate({**versioned, "contributions": (first, forged)})


def test_release_provenance_verifies_git_ranges_for_two_author_sessions(bootstrap_case):
    from aipc.review.bootstrap import verify_release_contributions
    from aipc.review.models import ReleaseContribution

    case = bootstrap_case
    historical = case.context.bootstrap
    next_sha = _init_git_worktree(case.workspace, "x = 3\n")
    previous = historical.model_dump_json().encode()
    attestation = dict(
        parent_sha=historical.candidate_sha,
        tip_sha=next_sha,
        kind="supervisor_maintenance",
        author_id="next-supervisor",
        author_provider="openai",
        author_session_id=str(uuid4()),
        changed_paths=["candidate.py"],
    )
    current = json.dumps(attestation).encode()
    first = ReleaseContribution(
        parent_sha=historical.baseline_sha,
        tip_sha=historical.candidate_sha,
        kind="historical_aggregate",
        author_id=historical.author_id,
        author_provider=historical.author_provider,
        author_session_id=historical.author_session_id,
        changed_paths=historical.allowed_paths,
        attribution_sha256=hashlib.sha256(previous).hexdigest(),
    )
    second = ReleaseContribution(
        **attestation, attribution_sha256=hashlib.sha256(current).hexdigest()
    )
    subject = BootstrapEvidence.model_validate(
        historical.model_dump(mode="json")
        | {
            "author_id": second.author_id,
            "author_session_id": second.author_session_id,
            "candidate_sha": next_sha,
            "contribution_manifest_version": "1.0",
            "contributions": (first, second),
        }
    )
    evidence = {"release-contribution-001": previous, "release-contribution-002": current}
    assert len(subject.contributing_sessions) == 2
    verify_release_contributions(case.workspace, subject, evidence)
    forged = json.dumps(attestation | {"author_session_id": str(uuid4())}).encode()
    with pytest.raises(ValueError, match="signed digest"):
        verify_release_contributions(
            case.workspace, subject, evidence | {"release-contribution-002": forged}
        )
    with pytest.raises(ValueError, match="uncorroborated"):
        bad = second.model_copy(update={"attribution_sha256": hashlib.sha256(forged).hexdigest()})
        verify_release_contributions(
            case.workspace,
            subject.model_copy(update={"contributions": (first, bad)}),
            evidence | {"release-contribution-002": forged},
        )
