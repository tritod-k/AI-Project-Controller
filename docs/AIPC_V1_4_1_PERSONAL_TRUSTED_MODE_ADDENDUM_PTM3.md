# AIPC v1.4.1 — Personal Trusted Mode Addendum (PTM-3)

- **Status:** Ratified by Human Commander `K.TRITOD`
- **Effective Date:** `2026-12-07`
- **Applies To:** AIPC v1.4.1 private single-owner release (`codex/aipc-v1.4.1-external-admission`)
- **Governance Lineage:** Supplements `AIPC_2_0_PERSONAL_USE_BASELINE_V1_4.md`, `AIPC_V1_4_1_PERSONAL_TRUSTED_MODE_ADDENDUM.md` (PTM-1), and `AIPC_V1_4_1_PERSONAL_TRUSTED_MODE_ADDENDUM_PTM2.md` (PTM-2)

---

## 1. Strategic Decision & Scope

AIPC is a private single-owner engineering tool operated solely by Human Commander `K.TRITOD` on trusted private repositories and personal engineering projects. It is not an enterprise multi-tenant platform, commercial product, or hostile-code execution service.

Eleven genuine whole-engine Bootstrap review claims (`11/11`) were consumed without release acceptance under PTM-1/PTM-2. PTM-3 ends the mandatory whole-engine AI `PASS` release loop and restores the original intent of Personal-Use Governance Baseline v1.4 (§2 item 3 and §4): **Engine release qualification is deterministic**, while **Runtime Task Review remains mandatory for downstream project execution**.

---

## 2. Explicit Supersession of Conflicting PTM-1 / PTM-2 Clauses

PTM-3 preserves all historical PTM-1/PTM-2 signed records, Review #10 (`REVISE`, 10 claims), Review #11 (`REVISE`, 11/11 claims), audit receipts, and authoring ledger balances unchanged. It supersedes **only** the following conflicting clauses for AIPC v1.4.1 Engine release closure:

| Prior Clause | Superseded Scope | PTM-3 Replacement |
| --- | --- | --- |
| PTM-1 §3.3 & §5; PTM-2 *Precedence* & *Release* item 3 | Mandatory whole-engine AI `PASS` / exhaustive cumulative semantic review and native `PhaseGate` PASS over a signed Bootstrap review before Engine Trusted Acceptance | Deterministic Engine Release Qualification (`SelfDevelopmentDogfoodingCoordinator.evaluate_ptm3_deterministic_release`) verifying 15 exact-source checks, controller-authenticated criteria, clean isolation, finding dispositions, and authenticated Commander HMAC acceptance (`PTM3CommanderReleaseAcceptance`). |
| PTM-1 §3.1 (per-operation bootstrap signing); PTM-2 per-review HMAC gate | Individual interactive Bootstrap HMAC signing per Engine development review pass | One Commander-approved bounded stabilization plan authorizes continuous implementation, Impact-Based Testing, up to 4 fresh advisory Development Reviews, scoped re-reviews, and deterministic qualification; final release acceptance retains explicit Commander HMAC signing. |
| PTM-2 incomplete historical coverage blocker | Blocking release solely because exhaustive semantic inspection of cumulative historical diff is incomplete | Incomplete cumulative historical inspection is recorded in audit history and is no longer an independent release blocker; confirmed operational defects affecting supported workflows still block release. |

---

### Commander amendment — 2026-12-08

The original PTM-3 stabilization authorization covered four advisory Development Reviews. All four invocations and their findings remain in the release history. For this bounded v1.4.1 Engine closeout, Commander K.TRITOD ratified a cumulative ceiling of five and authorized one additional scoped re-review, Review #5. The final qualification binds the genuine records for invocations 1 through 5 into the existing digest and Commander acceptance. Runtime Reviewer authority, Worker budgets, PhaseGate, and CISL retain their existing rules. Historical Bootstrap authority remains exhausted.

### Commander decision — practical single-owner release, 2026-12-08

K.TRITOD approved a narrower assurance scope for the existing v1.4.1 PTM-3 release. Actual operational defects still require correction, particularly shared cleanup ownership and recurring Windows Git observation failures. Mandatory functional verification, the independent Runtime Task Reviewer, PhaseGate, CISL, runtime authorization, credential protection, recovery, and manual promotion retain their existing rules.

| Finding group | Release handling |
|---|---|
| A · Mandatory receipt provenance | Retain the native integrity checks and actual CI results, execution logs and verification records. The Commander inspects those sources for acceptance. Generalized provenance infrastructure is deferred. |
| B · Approved criterion inventory | The Commander inspects the exact criterion inventory for the final Candidate and uses the existing authenticated grant and manifest. Missing approval or unsupported criteria block execution. |
| C · Shared cleanup ownership | Operational defect. Correct and verify the shared lock and marker lifecycle for single-phase and multi-phase execution. |
| D · Finding inventory | Maintain all 37 historical findings, their original severities, their current dispositions and their evidence. The Commander inspects the inventory. Generalized automated finding assurance is deferred. |

Deferred work is an explicit residual assurance limitation and does not count as an implemented correction. Qualification still requires actual exact-source execution evidence, native verification, the single remaining scoped advisory review, and authenticated Commander acceptance.

### Commander amendment — Engine release vs. Workspace FINAL-04 separation, 2026-12-29

- `FINAL-04` remains mandatory on the actual active root under `controller.lock` before whole Workspace backup/publication.
- Engine release qualification replaces `active_root_final04` with `engine_release_isolation`, requiring exact-SHA evidence bound to `pinned_stable_sha` for settled development accounting (`development_state_settled`), compatible persisted state (`runtime_compatibility_verified`), and safe installation (`no_active_runtime_conflict`).
- Immediately before switching or promoting Stable, actual active runtime use must be rechecked under `controller.lock` and deferred on any conflict or uncertainty; no active work may be displaced.
- Explicit Commander acceptance, rollback capability, and independent protected gates (`Runtime Task Review`, `PhaseGate`, `CISL`) remain strictly preserved; historical checks and signed records are retained with their original versions.

## 3. Separation of Three Review & Qualification Functions

1. **Development Review (Advisory):** Scoped to approved development changes, defect fixes, regressions, and operational risks. Uses fresh isolated read-only sessions (preferring cross-provider Codex when available; `reduced_independence` recorded if same-provider). Advisory only — reviewers have zero authority to edit files, dispatch Workers, mutate Queue/Ledger/ProjectState, advance phases, accept the release, merge, or promote Stable.
2. **Engine Release Qualification (Deterministic):** Verifies frozen Candidate SHA, clean checkout, changed-file inventory, full regression, Docker Python 3.12/3.13, exact-SHA GitHub CI, Windows regressions, controller-authenticated criteria, D03 applicability + delta demonstration, Queue/Ledger/ProjectState integrity, credential/signing protection, process cleanup ownership, engine release isolation, isolated restore, finding dispositions, and authenticated Commander acceptance (`QUALIFICATION_FAILED` → `READY_FOR_COMMANDER_ACCEPTANCE` → `RELEASE_ACCEPTED` → manual Stable promotion).
3. **Runtime Task Review (Mandatory):** Downstream project execution via `--run-approved-plan` and `IndependentSubscriptionReviewerGate` + `PhaseGate` remains strictly enforced and unchanged. PTM-3 does **not** relax runtime task review or bounded correction controls.

---

## 4. Impact-Based Testing & Final Full Regression

- **Level 1 (Targeted):** Run modified modules, defect regressions, normal/failure paths, lint, and format checks after every substantive change.
- **Level 2 (Impact):** Inspect Git diff, imports, shared utilities, and callers; run affected tests before Development Review and every Re-review.
- **Level 3 (Native Integration):** Exercise actual native entry points (`plan_runner`, `trusted_acceptance_harness`, `antigravity_transport`, `subscription_worker`, `PhaseGate`) on isolated test repos.
- **Level 4 (Final Full Regression):** After freezing the Candidate SHA, run the complete suite, native integration, exact-SHA GitHub CI, Docker Python 3.12 & 3.13, Windows regressions, controller-authenticated criteria, AST inspection, Ruff, secret scan, `git diff --check`, engine release isolation, and isolated restore.

---

## 5. Supported vs. Unsupported Entry Points & Mandatory Controls

- **Supported Release Qualification Entry Point:** `SelfDevelopmentDogfoodingCoordinator.evaluate_ptm3_deterministic_release(...)` paired with `sign_ptm3_commander_acceptance(...)` / `verify_ptm3_commander_acceptance(...)` (`v141-ptm3-release`).
- **Supported Runtime Execution Entry Points:** `python -m aipc --run-approved-plan <execution_spec.json>` (through `tools.sanitized_exec`), `python -m aipc --run-review-recovery ...`, `python -m aipc --multi-status --projects-root ...`, `python -m aipc --inspect-recovery ...`, and `python -m aipc.project.workspace_git_checkpoint`.
- **Unsupported / Restricted:** No new native Bootstrap Review #12 (`0` remaining bootstrap authority); no automatic merge or Stable promotion; no unsigned substitute for protected runtime execution or final Commander acceptance; no `paid_api` fallback (`subscription_only` only).
- **Mandatory Safeguards Retained:** Canonical child environment sanitization (`build_sanitized_child_env` + case-insensitive `GIT_*` stripping in `native_verification.py` and `plan_runner.py`), Docker cleanup ownership verification (`rm -f` + `inspect` with fail-closed `CONTAINER_CLEANUP_UNRESOLVED` marker blocking conflicting dispatch until Commander reconciliation), Queue/Ledger/ProjectState integrity, duplicate-dispatch prevention, and Stable/Candidate/Workspace separation.

---

## 6. Operating Restrictions & Residual Risks

- **Operating Restrictions:** Restricted exclusively to Commander-approved private trusted repositories and personal projects operated by `K.TRITOD`. Must not be applied to untrusted public contributions, multi-tenant environments, or unapproved external execution.
- **Residual Risks:**
  1. `docker_container` criterion execution provides `deterministic_isolated_execution_evidence`, not cryptographic protection against deliberately malicious in-process Candidate Python code (inherited from PTM-1 §4).
  2. Advisory Development Review evaluates scoped development changes rather than re-auditing the entire historical repository diff; deterministic Level 4 qualification and runtime `PhaseGate` provide complementary coverage.
  3. Unconfirmed Docker container cleanup halts execution fail-closed (`CONTAINER_CLEANUP_UNRESOLVED`) and requires manual Commander inspection/reconciliation rather than automatic host process killing.
