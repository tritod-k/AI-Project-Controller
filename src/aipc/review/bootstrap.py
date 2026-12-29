"""Native Commander authority and integrity-bound Supervisor review evidence."""

from __future__ import annotations

import ast
import hashlib
import hmac
import io
import json
import os
import re
import tokenize
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Self

from pydantic import Field, model_validator

from aipc.acceptance_checks import criterion_log_matches
from aipc.domain.models import CanonicalRecord, NonBlank, Timestamp
from aipc.evidence.git_diff import observe_git
from aipc.evidence.models import ArtifactRecord, EvidenceBundle, EvidenceItem, TestEvidence
from aipc.evidence.native_verification import git_read
from aipc.evidence.paths import authorized_root, check_ancestors, exclusive_directory, source_file
from aipc.evidence.test_parser import PytestResultParser
from aipc.review.models import (
    BootstrapEvidence,
    BootstrapReviewContext,
    BootstrapReviewPreparation,
    BoundReview,
    Digest,
    PTM3CommanderReleaseAcceptance,
    PTM3DeterministicReleaseContract,
    SignedPTM3CommanderReleaseAcceptance,
)

if TYPE_CHECKING:
    from aipc.review.trusted_acceptance_harness import (
        CriterionExecutionReceipt,
        TrustedHarnessManifest,
    )

BOOTSTRAP_MILESTONE = "v141-bootstrap-review"
BOOTSTRAP_TASK_TYPE = "supervisor_bootstrap_review"
BOOTSTRAP_AUTHORSHIP = "SUPERVISOR_AUTHORED_BOOTSTRAP"
_MAX_METADATA_BYTES = 128 * 1024


def _canonical(value: CanonicalRecord) -> bytes:
    return json.dumps(
        value.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode()


def _read(path: Path, limit: int) -> bytes:
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("bootstrap paths must be absolute and traversal-free")
    path = source_file(authorized_root(path.parent), path.name)
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("bootstrap input exceeds its byte budget")
    return raw


class BootstrapReviewAuthority(CanonicalRecord):
    """Commander grant dedicated to a single review of one exact bootstrap."""

    purpose: Literal["AIPC_SUPERVISOR_BOOTSTRAP_REVIEW_V1"] = "AIPC_SUPERVISOR_BOOTSTRAP_REVIEW_V1"
    commander_id: NonBlank
    approval_id: NonBlank
    project_id: NonBlank
    phase_id: NonBlank
    task_id: NonBlank
    issued_at: Timestamp
    expires_at: Timestamp
    context_sha256: Digest
    job_sha256: Digest
    harness_sha256: Digest
    reviewer_invocations: Literal[1] = 1

    @model_validator(mode="after")
    def bounded_window(self) -> Self:
        if not timedelta(0) < self.expires_at - self.issued_at <= timedelta(days=1):
            raise ValueError("invalid bootstrap authority validity window")
        return self


class SignedBootstrapReviewAuthority(CanonicalRecord):
    approval: BootstrapReviewAuthority
    hmac_sha256: Digest


class BootstrapReviewTrust(CanonicalRecord):
    """Private Controller input pinned independently of the review job."""

    grant_path: Path
    grant_sha256: Digest
    hmac_key_path: Path
    expected_commander_id: NonBlank
    gate_receipt_path: Path
    cli_receipt_path: Path
    invocation_claim_path: Path
    excluded_roots: tuple[Path, ...] = Field(min_length=2)


class _ActiveTrust:
    def __init__(self, trust: BootstrapReviewTrust, root: Path):
        self.config = trust
        self.root = root


_trust: ContextVar[_ActiveTrust | None] = ContextVar("bootstrap_review_trust", default=None)


def _check_private(path: Path, root: Path) -> None:
    check_ancestors(path)
    if not path.is_absolute() or ".." in path.parts or not path.is_relative_to(root):
        raise ValueError("bootstrap grant, claim and output must use the private Controller root")


@contextmanager
def bootstrap_review_trust(spec_path: Path, expected_sha256: str) -> Iterator[None]:
    """Establish trust from an operator-chosen file and separately pinned digest."""
    raw = _read(spec_path, _MAX_METADATA_BYTES)
    if not hmac.compare_digest(hashlib.sha256(raw).hexdigest(), expected_sha256):
        raise ValueError("bootstrap Controller trust specification digest mismatch")
    config = BootstrapReviewTrust.model_validate_json(raw)
    root = authorized_root(spec_path.parent)
    for excluded in config.excluded_roots:
        if not excluded.is_absolute() or root.is_relative_to(excluded.resolve()):
            raise ValueError("bootstrap trust files cannot reside inside a protected root")
    paths = (
        spec_path,
        config.grant_path,
        config.gate_receipt_path,
        config.cli_receipt_path,
        config.invocation_claim_path,
    )
    if len(set(paths)) != len(paths) or config.hmac_key_path in paths:
        raise ValueError("bootstrap trust files must be distinct")
    for path in paths:
        _check_private(path, root)
    handle = _trust.set(_ActiveTrust(config, root))
    try:
        yield
    finally:
        _trust.reset(handle)


def sign_bootstrap_review_authority(
    approval: BootstrapReviewAuthority, key_path: Path, *, forbidden_roots: tuple[Path, ...]
) -> SignedBootstrapReviewAuthority:
    """Operator-owned signing function. The Controller verifies with the same private key."""
    from aipc.controller.milestone_authorization import load_operator_hmac_key

    approval = BootstrapReviewAuthority.model_validate(approval)
    key = load_operator_hmac_key(key_path, forbidden_roots=forbidden_roots)
    return SignedBootstrapReviewAuthority(
        approval=approval, hmac_sha256=hmac.digest(key, _canonical(approval), "sha256").hex()
    )


def _authenticated_grant() -> BootstrapReviewAuthority:
    from aipc.controller.milestone_authorization import load_operator_hmac_key
    from aipc.domain.errors import StateError

    trust = _trust.get()
    if trust is None:
        raise ValueError("missing independent Controller bootstrap trust")
    raw = _read(trust.config.grant_path, _MAX_METADATA_BYTES)
    if not hmac.compare_digest(hashlib.sha256(raw).hexdigest(), trust.config.grant_sha256):
        raise ValueError("bootstrap authority file digest mismatch")
    signed = SignedBootstrapReviewAuthority.model_validate_json(raw)
    approval = signed.approval
    try:
        key = load_operator_hmac_key(
            trust.config.hmac_key_path, forbidden_roots=trust.config.excluded_roots
        )
    except StateError as exc:
        raise ValueError("bootstrap Controller key policy rejected the key reference") from exc
    authenticated = hmac.digest(key, _canonical(approval), "sha256").hex()
    now = datetime.now(UTC)
    if (
        not hmac.compare_digest(signed.hmac_sha256, authenticated)
        or approval.commander_id != trust.config.expected_commander_id
        or not approval.issued_at <= now < approval.expires_at
    ):
        raise ValueError("invalid, expired or mismatched Commander bootstrap authority")
    return approval


def require_bootstrap_identity(
    *,
    project_id: str | None,
    approval_id: str | None = None,
    approval_path: Path | str | None = None,
    phase_id: str | None = None,
    task_id: str | None = None,
) -> BootstrapReviewAuthority:
    approval = _authenticated_grant()
    trust = _trust.get()
    assert trust is not None
    if (
        project_id is not None
        and project_id != approval.project_id
        or approval_id is not None
        and approval_id != approval.approval_id
        or approval_path is not None
        and Path(approval_path) != trust.config.grant_path
        or phase_id is not None
        and phase_id != approval.phase_id
        or task_id is not None
        and task_id != approval.task_id
    ):
        raise ValueError("bootstrap Commander authority identity mismatch")
    return approval


def require_bootstrap_authority(context: BootstrapReviewContext) -> BootstrapReviewAuthority:
    approval = require_bootstrap_identity(
        project_id=context.task.project_id,
        phase_id=context.task.phase_id,
        task_id=context.task.task_id,
    )
    trust = _trust.get()
    assert trust is not None
    candidate = Path(context.task.workspace).resolve()
    evidence = Path(context.evidence_root).resolve()
    if (
        candidate not in {path.resolve() for path in trust.config.excluded_roots}
        or evidence.is_relative_to(trust.root)
        or trust.root.is_relative_to(evidence)
        or candidate.is_relative_to(trust.root)
        or trust.config.hmac_key_path.resolve().is_relative_to(evidence)
    ):
        raise ValueError("bootstrap trust must isolate the Candidate and reviewer evidence")
    canonical_context = context.model_copy(
        update={"state": context.state.model_copy(update={"last_review": None})}
    )
    if not hmac.compare_digest(
        approval.context_sha256, hashlib.sha256(_canonical(canonical_context)).hexdigest()
    ):
        raise ValueError("Commander bootstrap authority does not match the exact review subject")
    return approval


_job_binding: ContextVar[str | None] = ContextVar("bootstrap_reviewer_job", default=None)


def require_bootstrap_job(
    context: BootstrapReviewContext, job_digest: str, gate_receipt: Path, cli_receipt: Path
) -> None:
    approval = require_bootstrap_authority(context)
    trust = _trust.get()
    assert trust is not None
    if (
        not hmac.compare_digest(approval.job_sha256, job_digest)
        or gate_receipt != trust.config.gate_receipt_path
        or cli_receipt != trust.config.cli_receipt_path
    ):
        raise ValueError("Commander bootstrap authority does not bind this reviewer job")
    _check_private(cli_receipt, trust.root)
    from aipc.review.evidence import checked_evidence

    evidence = checked_evidence(context)
    manifest_bytes = evidence.get("criterion-manifest")
    if manifest_bytes is None or not hmac.compare_digest(
        hashlib.sha256(manifest_bytes).hexdigest(), approval.harness_sha256
    ):
        raise ValueError(
            "Commander bootstrap authority does not bind the indexed criterion manifest"
        )
    _verify_criterion_evidence(context, evidence)


@contextmanager
def bound_bootstrap_job(job_digest: str) -> Iterator[None]:
    handle = _job_binding.set(job_digest)
    try:
        yield
    finally:
        _job_binding.reset(handle)


def claim_bootstrap_review(context: BootstrapReviewContext) -> None:
    approval = require_bootstrap_authority(context)
    if _job_binding.get() != approval.job_sha256:
        raise ValueError("bootstrap invocation requires the admitted native reviewer job")
    trust = _trust.get()
    assert trust is not None
    path = trust.config.invocation_claim_path
    check_ancestors(path)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags, 0o600)
    fd_closed = False
    try:
        with os.fdopen(fd, "wb") as stream:
            fd_closed = True
            stream.write(_canonical(approval))
            stream.flush()
            os.fsync(stream.fileno())
    except OSError:
        if not fd_closed:
            os.close(fd)
        raise


def retained_bootstrap_gate(context: BootstrapReviewContext) -> tuple[bytes, Path, bytes]:
    approval = require_bootstrap_authority(context)
    trust = _trust.get()
    assert trust is not None
    if _read(trust.config.invocation_claim_path, _MAX_METADATA_BYTES) != _canonical(approval):
        raise ValueError("native bootstrap review invocation claim is missing or mismatched")
    path = trust.config.gate_receipt_path
    cli_raw = _read(trust.config.cli_receipt_path, context.max_artifact_bytes)
    sidecar = _read(Path(f"{trust.config.cli_receipt_path}.sha256"), 4096).decode()
    if sidecar.split()[0:1] != [hashlib.sha256(cli_raw).hexdigest()]:
        raise ValueError("native bootstrap CLI receipt integrity failure")
    return _read(path, context.max_artifact_bytes), path, cli_raw


_live_submission: ContextVar[BoundReview | None] = ContextVar("bootstrap_live_review", default=None)


@contextmanager
def native_bootstrap_submission(submission: BoundReview) -> Iterator[None]:
    """Scope a freshly verified Codex result to the native gate's PhaseGate evaluation."""
    handle = _live_submission.set(submission)
    try:
        yield
    finally:
        _live_submission.reset(handle)


def load_retained_bootstrap_decision(context: BootstrapReviewContext):
    from aipc.review.subscription_reviewer_gate import (
        C7ReviewerCliReceipt,
        SubscriptionReviewerGateDecision,
    )

    raw, path, cli_raw = retained_bootstrap_gate(context)
    cli = C7ReviewerCliReceipt.model_validate_json(cli_raw)
    approval = require_bootstrap_authority(context)
    decision = SubscriptionReviewerGateDecision.model_validate_json(raw)
    if (
        decision.gate_outcome != "PASS"
        or cli.gate_outcome != "PASS"
        or cli.exit_code != 0
        or cli.job_digest != approval.job_sha256
        or cli.session_isolation_audit != decision.session_audit
        or cli.phase_gate_decision != decision.phase_gate_decision
        or cli.canonical_review != decision.review_result
        or Path(decision.receipt_path) != path
    ):
        raise ValueError("retained native bootstrap review is missing or inconsistent")
    return decision


def bootstrap_coverage_digests(
    context: BootstrapReviewContext, evidence: Mapping[str, bytes], extra=()
) -> dict[str, str]:
    required = {
        "git_diff",
        "verification_receipt",
        *context.required_review_evidence,
        *extra,
    }
    required.update(
        item.evidence_id
        for item in context.evidence.items
        if item.evidence_id.startswith("criterion-")
    )
    if not required <= evidence.keys():
        raise ValueError("required bootstrap coverage evidence is missing")
    return {name: hashlib.sha256(evidence[name]).hexdigest() for name in sorted(required)}


# Focused inspection is eligible for these bounded workflow and presentation
# surfaces. New or ambiguous paths require full semantic review by default.
_FOCUSED_RELEASE_PATHS = frozenset(
    {
        "CURRENT_STATE.md",
        "README.md",
        "docs/AIPC_V1_4_1_RELEASE_NOTES.md",
        "docs/USER_GUIDE_AIPC_2_0.md",
    }
)


def ptm2_review_groups(context: BootstrapReviewContext) -> dict[str, dict]:
    plan = context.bootstrap.review_plan
    if plan is None:
        raise ValueError("PTM-2 release review plan is required")
    changed = {change.path for change in context.evidence.git.changes}
    if {path for group in plan.groups for path in group.paths} != changed or any(
        group.risk == "focused" and not set(group.paths) <= _FOCUSED_RELEASE_PATHS
        for group in plan.groups
    ):
        raise ValueError("PTM-2 review plan conflicts with the Git inventory or minimum risk")
    return {
        group.group_id: {
            **group.model_dump(mode="json"),
            "sha256": hashlib.sha256(_canonical(group)).hexdigest(),
        }
        for group in plan.groups
    }


def verify_ptm2_coverage(context: BootstrapReviewContext, declaration: object) -> None:
    from aipc.review.llm.models import PTM2Coverage

    groups = ptm2_review_groups(context)
    coverage = PTM2Coverage.model_validate(declaration)
    declared = {group.group_id: group for group in coverage.groups}
    if (
        not coverage.risk_confirmed
        or len(declared) != len(coverage.groups)
        or set(declared) != set(groups)
        or any(
            item.sha256 != groups[group_id]["sha256"]
            or item.inspected == "incomplete"
            or groups[group_id]["risk"] == "high"
            and (item.inspected != "full" or item.limitations)
            for group_id, item in declared.items()
        )
    ):
        raise ValueError("PTM-2 declaration does not establish required semantic inspection")


def verify_bootstrap_review_submission(
    context: BootstrapReviewContext, submission: BoundReview
) -> None:
    review = submission.review
    reviewer_session = review.metadata.get("reviewer_session_id")
    if (
        review.review_id.startswith("reference-")
        or review.metadata.get("reviewer_provider_family") != "openai_codex"
        or review.metadata.get("live_review_status") != "VERIFIED"
        or review.metadata.get("response_id") != reviewer_session
        or not isinstance(reviewer_session, str)
        or not reviewer_session
        or reviewer_session.casefold()
        in {value.casefold() for value in context.bootstrap.contributing_sessions}
    ):
        raise ValueError("bootstrap review does not prove a separate native Codex session")
    if submission == _live_submission.get():
        return
    decision = load_retained_bootstrap_decision(context)
    if (
        decision.bound_review != submission
        or decision.session_audit.bootstrap_author_session_id != context.bootstrap.author_session_id
        or decision.session_audit.reviewer_session_id != reviewer_session
    ):
        raise ValueError("retained native bootstrap review is missing or inconsistent")


def verify_release_contributions(
    workspace: Path, bootstrap: BootstrapEvidence, evidence: Mapping[str, bytes]
) -> None:
    for index, contribution in enumerate(bootstrap.contributions, 1):
        raw = evidence.get(f"release-contribution-{index:03d}", b"")
        if hashlib.sha256(raw).hexdigest() != contribution.attribution_sha256:
            raise ValueError(
                "release contribution attribution is missing or differs from the signed digest"
            )
        attribution = json.loads(raw)
        if contribution.kind == "historical_aggregate":
            previous = BootstrapEvidence.model_validate(attribution)
            if previous.contributions:
                raise ValueError("historical aggregate must retain its original scope and encoding")
            attribution = dict(
                parent_sha=previous.baseline_sha,
                tip_sha=previous.candidate_sha,
                kind="historical_aggregate",
                author_id=previous.author_id,
                author_provider=previous.author_provider,
                author_session_id=previous.author_session_id,
                changed_paths=list(sorted(previous.allowed_paths)),
            )
        expected = contribution.model_dump(mode="json", exclude={"attribution_sha256"})
        if attribution != expected:
            raise ValueError("release contribution identity, session or scope is uncorroborated")
        tip = contribution.tip_sha
        parent = contribution.parent_sha
        history = (
            git_read(workspace, "rev-list", "--reverse", "--parents", f"{parent}..{tip}")
            .decode()
            .splitlines()
        )
        cursor = parent
        for commit in history:
            ancestry = commit.split()
            if len(ancestry) != 2 or ancestry[1] != cursor:
                raise ValueError("release contribution requires a complete linear Git range")
            cursor = ancestry[0]
        changed = git_read(workspace, "diff", "--name-only", "--no-renames", "-z", parent, tip)
        if cursor != tip or set(changed.decode().split("\0")[:-1]) != set(
            contribution.changed_paths
        ):
            raise ValueError("release contribution differs from its exact Git range")


def _verify_criterion_evidence(context: BootstrapReviewContext, evidence: dict[str, bytes]) -> None:
    from aipc.review.trusted_acceptance_harness import (
        CriterionExecutionReceipt,
        TrustedHarnessManifest,
        _observe_candidate_tree,
        verify_authenticated_criterion_execution,
    )

    try:
        manifest = TrustedHarnessManifest.model_validate_json(evidence["criterion-manifest"])
        if manifest.project_id != context.task.project_id or not manifest.required_criterion_ids:
            raise ValueError("missing criterion authority")
        workspace = authorized_root(Path(context.task.workspace))
        _, tree = _observe_candidate_tree(workspace, context.bootstrap.candidate_sha)
        observed_tree = hashlib.sha256(tree).hexdigest()
        seen = set()
        expected_sources = {
            f"criterion-source-{manifest.pinned_file_sha256[name]}"
            for name in manifest.controller_tests
        }
        if expected_sources != {key for key in evidence if key.startswith("criterion-source-")}:
            raise ValueError("Controller criterion source inventory differs")
        if any(
            hashlib.sha256(evidence[key]).hexdigest() != key.removeprefix("criterion-source-")
            for key in expected_sources
        ):
            raise ValueError("Controller criterion source digest differs")
        for criterion in manifest.required_criterion_ids:
            receipts = json.loads(evidence[f"criterion-{criterion}"])
            expected = set(manifest.criterion_test_nodes[criterion])
            observed = set()
            for raw in receipts:
                if raw.pop("status") != "PASS":
                    raise ValueError("criterion status differs")
                receipt = CriterionExecutionReceipt.model_validate(raw)
                log_id = f"criterion-execution-{receipt.log_sha256}"
                log = evidence[log_id]
                if (
                    not criterion_log_matches(log, receipt.log_sha256)
                    or receipt.test_node_id in observed
                ):
                    raise ValueError("criterion log digest or duplicate node mismatch")
                verify_authenticated_criterion_execution(
                    manifest=manifest,
                    workspace_root=workspace,
                    candidate_sha=context.bootstrap.candidate_sha,
                    criterion_id=criterion,
                    task_id=context.task.task_id,
                    phase_id=context.task.phase_id,
                    attempt=context.task.attempt,
                    expected_node=receipt.test_node_id,
                    expected_receipt=receipt,
                    expected_log=log,
                    is_bootstrap=True,
                    require_source_bound_receipts=True,
                    observed_source_tree_sha256=observed_tree,
                )
                observed.add(receipt.test_node_id)
                seen.add(log_id)
            if observed != expected:
                raise ValueError("criterion node scope differs")
        if seen != {key for key in evidence if key.startswith("criterion-execution-")}:
            raise ValueError("unbound criterion execution log")
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise ValueError("missing or mismatched bootstrap criterion execution evidence") from error


def check_bootstrap_observations(
    context: BootstrapReviewContext, evidence: dict[str, bytes]
) -> None:
    from aipc.controller.self_dev_runner import CandidateVerificationReceipt

    for item in context.evidence.items:
        if item.path is not None and item.evidence_id in evidence:
            _scan_retained_bootstrap_bytes(item.path, evidence[item.evidence_id])

    bootstrap = context.bootstrap
    workspace = authorized_root(Path(context.task.workspace))
    verify_release_contributions(workspace, bootstrap, evidence)
    git = observe_git(workspace, bootstrap.baseline_sha, context.max_artifact_bytes)
    receipt = CandidateVerificationReceipt.model_validate_json(evidence["verification_receipt"])
    changed = {change.path for change in git.evidence.changes}
    if (
        context.task.task_type != BOOTSTRAP_TASK_TYPE
        or context.task.allowed_tools
        or len(changed) != len(bootstrap.allowed_paths)
        or changed != set(bootstrap.allowed_paths)
        or any(change.change_type == "renamed" for change in git.evidence.changes)
        or git.evidence.status != "collected"
        or git.evidence.head != bootstrap.candidate_sha
        or git.evidence.baseline != bootstrap.baseline_sha
        or context.checkpoint.git_commit != bootstrap.candidate_sha
        or bootstrap.baseline_sha == bootstrap.candidate_sha
        or git.evidence != context.evidence.git
        or git.status != b""
        or evidence.get("git_status") != git.status
        or evidence.get("git_diff") != git.diff
        or evidence.get("git_summary") != git.summary
        or receipt.candidate_sha != bootstrap.candidate_sha
        or not receipt.passed
        or receipt.exit_code != 0
        or not receipt.import_origin_verified
        or not receipt.sanitized_env_verified
        or receipt.isolation_mode == "blocked"
        or context.evidence.tests.parsed != bootstrap.tests
        or bootstrap.tests.passed == 0
        or bootstrap.tests.failed != 0
    ):
        raise ValueError("bootstrap Git scope, verification receipt or retained evidence mismatch")
    if "criterion-manifest" in evidence:
        _verify_criterion_evidence(context, evidence)
    if bootstrap.review_plan is not None:
        ptm2_review_groups(context)


_RESERVED_EXTRA_IDS = frozenset(
    {
        "task",
        "agent_result",
        "bootstrap_evidence",
        "verification_receipt",
        "git_status",
        "git_diff",
        "git_summary",
        "test_log",
        "commands",
        "artifact_index",
        "raw_output",
        "terminal_log",
        "native_docker",
    }
)
_RESERVED_EXTRA_PREFIXES = ("release-contribution-", "criterion-")
_EXTRA_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_ALLOWED_EXTRA_SUFFIXES = frozenset({".json", ".md", ".txt", ".log", ".yaml", ".yml", ".sha256"})
_FORBIDDEN_EXTRA_FILENAMES = frozenset(
    {
        ".aipc_controller_keyring.json",
        "signed-engine-review.json",
        "engine-review-trust.json",
        "engine-review-call-intent.json",
    }
)
_FORBIDDEN_EXTRA_SUFFIXES = frozenset({".key", ".pem", ".p12", ".pfx"})


def _decode_bootstrap_text(name: str, raw: bytes) -> str:
    from aipc.hardening.errors import SecretExposureError

    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise SecretExposureError(
            f"cannot safely decode retained bootstrap artifact '{name}'"
        ) from None


def _scan_retained_bootstrap_bytes(name: str, raw: bytes) -> None:
    """Reject evidence that cannot be scanned, retaining accepted bytes unchanged."""
    from aipc.hardening.errors import SecretExposureError
    from aipc.hardening.secrets import scan_for_secrets
    from aipc.review.llm.security import redact

    text = _decode_bootstrap_text(name, raw)
    if "\x00" in text:
        raise SecretExposureError(f"cannot safely scan retained bootstrap artifact '{name}'")
    if redact(text) != text:
        raise SecretExposureError(f"credential detected in retained bootstrap artifact '{name}'")
    findings = scan_for_secrets(text)
    if not name.endswith(".py"):
        if findings:
            raise SecretExposureError(
                f"credential detected in retained bootstrap artifact '{name}'"
            )
        return
    try:
        source = text.removeprefix("\ufeff")
        tree = ast.parse(source, filename=name)
        tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    except (SyntaxError, tokenize.TokenError):
        raise SecretExposureError(
            f"cannot safely scan retained bootstrap artifact '{name}'"
        ) from None
    for tok in tokens:
        if tok.type == tokenize.COMMENT and scan_for_secrets(tok.string):
            raise SecretExposureError(
                f"credential detected in retained bootstrap artifact '{name}'"
            )
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant):
            literal_text = (
                node.value
                if isinstance(node.value, str)
                else _decode_bootstrap_text(name, node.value)
                if isinstance(node.value, bytes)
                else None
            )
            if literal_text is not None and (
                redact(literal_text) != literal_text or scan_for_secrets(literal_text)
            ):
                raise SecretExposureError(
                    f"credential detected in retained bootstrap artifact '{name}'"
                )
    if not findings:
        return
    allowed_assign_lines: set[int] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Assign)
            and node.targets
            and all(
                isinstance(target, ast.Name) and target.id == "token" for target in node.targets
            )
            and not (
                isinstance(node.value, ast.Constant) and isinstance(node.value.value, (str, bytes))
            )
        ):
            allowed_assign_lines.add(node.lineno)
    for lineno, line in enumerate(text.splitlines(), 1):
        line_findings = scan_for_secrets(line)
        if not line_findings:
            continue
        if (
            len(line_findings) != 1
            or line_findings[0] != "detected unredacted sensitive credential key-value pair"
            or lineno not in allowed_assign_lines
            or not re.match(r"^\s*token\s*=\s*", line)
        ):
            raise SecretExposureError(
                f"credential detected in retained bootstrap artifact '{name}'"
            )


def build_bootstrap_evidence(
    *,
    context: BootstrapReviewPreparation,
    verification_receipt_path: Path,
    test_log_path: Path,
    criterion_receipts: tuple[CriterionExecutionReceipt, ...] = (),
    criterion_manifest: TrustedHarnessManifest | None = None,
    criterion_execution_logs: Mapping[str, bytes] | None = None,
    contribution_evidence: tuple[Path, ...] = (),
    extra_evidence: Mapping[str, Path] | None = None,
) -> BootstrapReviewContext:
    """Prepare transferable evidence exclusively. Authority is established after packaging."""
    target = authorized_root(Path(context.evidence_root), must_exist=False)
    workspace = authorized_root(Path(context.task.workspace))
    if target.is_relative_to(workspace) or workspace.is_relative_to(target):
        raise ValueError("bootstrap evidence and Candidate roots must be disjoint")
    limit = context.max_artifact_bytes
    git = observe_git(workspace, context.bootstrap.baseline_sha, limit)
    test_log = _read(test_log_path, limit)
    test_summary = PytestResultParser().parse(test_log.decode("utf-8"))
    items: list[EvidenceItem] = []
    artifacts: list[ArtifactRecord] = []
    files: dict[str, bytes] = {}

    def record(kind: str, name: str, raw: bytes) -> None:
        if name in files or kind in {item.evidence_id for item in items}:
            raise ValueError(f"duplicate bootstrap evidence id or path: '{kind}' / '{name}'")
        files[name] = raw
        items.append(EvidenceItem(evidence_id=kind, kind=kind, status="collected", path=name))
        artifacts.append(
            ArtifactRecord(
                artifact_id=kind,
                path=name,
                kind=kind,
                size=len(raw),
                sha256=hashlib.sha256(raw).hexdigest(),
                source="bootstrap",
            )
        )

    record("task", "task.json", _canonical(context.task))
    record("bootstrap_evidence", "bootstrap-author.json", _canonical(context.bootstrap))
    if len(contribution_evidence) != len(context.bootstrap.contributions):
        raise ValueError("each release contribution requires retained attribution bytes")
    for index, path in enumerate(contribution_evidence, 1):
        record(
            f"release-contribution-{index:03d}",
            f"contribution-{index:03d}.json",
            _read(path, limit),
        )
    record(
        "verification_receipt",
        "candidate-verification.json",
        _read(verification_receipt_path, limit),
    )
    record("git_status", "git-status.txt", git.status)
    record("git_diff", "git.diff", git.diff)
    record("git_summary", "git-summary.txt", git.summary)
    record("test_log", "test.log", test_log)
    record("commands", "commands.json", b'{"commands":[],"source":"bootstrap_evidence"}')
    grouped: dict[str, list[dict]] = {}
    for receipt in criterion_receipts:
        if (
            receipt.candidate_sha != context.bootstrap.candidate_sha
            or receipt.task_id != context.task.task_id
            or receipt.phase_id != context.task.phase_id
            or receipt.attempt != context.task.attempt
            or not receipt.passed
            or receipt.exit_code != 0
            or receipt.source_tree_sha256 is None
            or receipt.test_file_sha256 is None
            or receipt.log_sha256 is None
        ):
            raise ValueError(
                "bootstrap criterion receipt must be exact-source, successful and bound"
            )
        grouped.setdefault(receipt.criterion_id, []).append(
            receipt.model_dump(mode="json") | {"status": "PASS"}
        )
    for index, (criterion, summaries) in enumerate(sorted(grouped.items()), 1):
        record(
            f"criterion-{criterion}", f"criterion-{index:03d}.json", json.dumps(summaries).encode()
        )
    if grouped:
        if criterion_manifest is None or criterion_execution_logs is None:
            raise ValueError("bootstrap criterion execution evidence requires manifest and logs")
        record("criterion-manifest", "criterion-manifest.json", _canonical(criterion_manifest))
        from aipc.review.trusted_acceptance_harness import _read_operator_test

        sources = {
            criterion_manifest.pinned_file_sha256[name]: _read_operator_test(
                criterion_manifest, workspace, name
            )
            for name in criterion_manifest.controller_tests
        }
        for index, (source_digest, raw_source) in enumerate(sorted(sources.items()), 1):
            record(
                f"criterion-source-{source_digest}", f"criterion-source-{index:03d}.py", raw_source
            )
        for index, (log_digest, raw_log) in enumerate(sorted(criterion_execution_logs.items()), 1):
            if len(raw_log) > limit or hashlib.sha256(raw_log).hexdigest() != log_digest:
                raise ValueError("bootstrap criterion execution evidence exceeds bound or differs")
            record(
                f"criterion-execution-{log_digest}", f"criterion-execution-{index:03d}.log", raw_log
            )
    extra_items = sorted((extra_evidence or {}).items())
    for index, (eid, raw_path) in enumerate(extra_items, 1):
        if (
            not isinstance(eid, str)
            or not _EXTRA_ID_RE.fullmatch(eid)
            or eid in _RESERVED_EXTRA_IDS
            or eid.startswith(_RESERVED_EXTRA_PREFIXES)
        ):
            raise ValueError(f"invalid or reserved extra bootstrap evidence id: '{eid}'")
        src_path = Path(raw_path)
        if not src_path.is_absolute() or ".." in src_path.parts:
            raise ValueError("extra bootstrap evidence paths must be absolute and traversal-free")
        suffix = src_path.suffix.lower()
        if (
            src_path.name.casefold() in _FORBIDDEN_EXTRA_FILENAMES
            or suffix in _FORBIDDEN_EXTRA_SUFFIXES
            or suffix not in _ALLOWED_EXTRA_SUFFIXES
        ):
            raise ValueError(f"disallowed extra bootstrap evidence file '{src_path.name}'")
        raw_extra = _read(src_path, limit)
        resolved_src = src_path.resolve()
        if (
            resolved_src == target
            or resolved_src.is_relative_to(target)
            or resolved_src == workspace
            or resolved_src.is_relative_to(workspace)
        ):
            raise ValueError(
                "extra bootstrap evidence must be outside Candidate and evidence roots"
            )
        dest_name = f"extra-{index:03d}-{eid}{suffix}"
        record(eid, dest_name, raw_extra)
    record(
        "artifact_index",
        "artifacts.json",
        json.dumps({"artifacts": [a.model_dump(mode="json") for a in artifacts]}).encode(),
    )
    for kind in ("raw_output", "terminal_log"):
        items.append(
            EvidenceItem(
                evidence_id=kind, kind=kind, status="unavailable", reason="no Worker execution"
            )
        )
    bundle = EvidenceBundle(
        project_id=context.task.project_id,
        run_id=context.state.run_id,
        phase_id=context.task.phase_id,
        attempt=context.task.attempt,
        task_id=context.task.task_id,
        status="PARTIAL",
        git=git.evidence,
        tests=TestEvidence(
            structured=context.bootstrap.tests,
            parsed=test_summary,
            parse_status="collected",
            log_ref="test.log",
            agrees=context.bootstrap.tests == test_summary,
        ),
        commands=(),
        items=tuple(items),
        artifacts=tuple(artifacts),
    )
    merged_required = tuple(
        dict.fromkeys((*context.required_review_evidence, *(eid for eid, _ in extra_items)))
    )
    prepared_data = context.model_dump() | {"required_review_evidence": merged_required}
    prepared = BootstrapReviewContext(**prepared_data, evidence=bundle)
    check_bootstrap_observations(prepared, {i.evidence_id: files[i.path] for i in items if i.path})
    files["manifest.json"] = _canonical(bundle)
    if sum(len(raw) for raw in files.values()) > context.max_total_bytes:
        raise ValueError("bootstrap evidence bundle exceeds total byte budget")
    _scan_retained_bootstrap_bytes("manifest.json", files["manifest.json"])
    exclusive_directory(target)
    for name, raw in files.items():
        with (target / name).open("xb") as stream:
            stream.write(raw)
    return prepared


PTM3_MANDATORY_CHECK_IDS: tuple[str, ...] = (
    "clean_candidate_checkout_and_isolation",
    "changed_file_inventory",
    "functional_and_critical_regression_suite",
    "native_supported_workflow_integration",
    "exact_sha_github_ci",
    "docker_py312_verification",
    "docker_py313_verification",
    "windows_regression_verification",
    "controller_authenticated_criteria",
    "historical_d03_and_delta_verification",
    "persistent_queue_ledger_state_and_accounting",
    "credential_and_signing_protection",
    "process_cleanup_ownership",
    "engine_release_isolation",
    "isolated_backup_and_restore",
)


def compute_ptm3_qualification_digest(contract: PTM3DeterministicReleaseContract) -> str:
    """Compute the canonical SHA-256 over the PTM-3 contract excluding the outer digest."""
    payload = contract.model_dump(mode="json")
    payload.pop("release_qualification_digest", None)
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(
        "utf-8"
    )
    return hashlib.sha256(encoded).hexdigest()


def sign_ptm3_commander_acceptance(
    acceptance: PTM3CommanderReleaseAcceptance,
    key_path: Path,
    *,
    forbidden_roots: tuple[Path, ...],
) -> SignedPTM3CommanderReleaseAcceptance:
    """Operator-owned HMAC signing function for final PTM-3 Commander release acceptance."""
    from aipc.controller.milestone_authorization import load_operator_hmac_key

    validated = PTM3CommanderReleaseAcceptance.model_validate(acceptance)
    key = load_operator_hmac_key(key_path, forbidden_roots=forbidden_roots)
    mac = hmac.digest(
        key,
        b"AIPC_PTM3_COMMANDER_RELEASE_ACCEPTANCE_V1\0" + _canonical(validated),
        "sha256",
    ).hex()
    return SignedPTM3CommanderReleaseAcceptance(acceptance=validated, hmac_sha256=mac)


def verify_ptm3_commander_acceptance(
    signed: SignedPTM3CommanderReleaseAcceptance,
    *,
    key_path: Path,
    forbidden_roots: tuple[Path, ...],
    expected_commander_id: str,
    contract: PTM3DeterministicReleaseContract,
    now: datetime | None = None,
) -> PTM3CommanderReleaseAcceptance:
    """Verify Commander HMAC release acceptance against the exact PTM-3 contract."""
    from aipc.controller.errors import ControllerError
    from aipc.controller.milestone_authorization import load_operator_hmac_key
    from aipc.domain.errors import StateError

    parsed = SignedPTM3CommanderReleaseAcceptance.model_validate(signed)
    acceptance = parsed.acceptance
    expected_qual_digest = compute_ptm3_qualification_digest(contract)
    if not hmac.compare_digest(expected_qual_digest, contract.release_qualification_digest):
        raise ValueError("PTM-3 qualification digest does not match canonical contract")
    try:
        key = load_operator_hmac_key(key_path, forbidden_roots=forbidden_roots)
    except (ControllerError, StateError) as exc:
        raise ValueError("PTM-3 acceptance HMAC key rejected by key policy") from exc
    expected_mac = hmac.digest(
        key,
        b"AIPC_PTM3_COMMANDER_RELEASE_ACCEPTANCE_V1\0" + _canonical(acceptance),
        "sha256",
    ).hex()
    check_now = datetime.now(UTC) if now is None else now
    if (
        not hmac.compare_digest(parsed.hmac_sha256, expected_mac)
        or acceptance.commander_id != expected_commander_id
        or not acceptance.accepted_at <= check_now < acceptance.expires_at
        or acceptance.project_id != contract.project_id
        or acceptance.release_id != contract.release_id
        or acceptance.candidate_sha != contract.candidate_sha
        or acceptance.pinned_stable_sha != contract.pinned_stable_sha
        or not hmac.compare_digest(
            acceptance.release_qualification_digest, contract.release_qualification_digest
        )
        or acceptance.allow_auto_promote_stable is not False
    ):
        raise ValueError("invalid, expired, or mismatched PTM-3 Commander release acceptance")
    return acceptance
