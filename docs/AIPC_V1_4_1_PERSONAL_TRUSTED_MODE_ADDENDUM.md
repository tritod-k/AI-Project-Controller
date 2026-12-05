# AIPC v1.4.1 — Personal Trusted Mode Addendum (PTM-1)

- **Status:** Ratified by Human Commander `K.TRITOD`
- **Effective Date:** `2026-12-05`
- **Applies To:** AIPC v1.4.1 private single-owner release (`codex/aipc-v1.4.1-external-admission`)
- **Governance Lineage:** Supplements `AIPC_2_0_PERSONAL_USE_BASELINE_V1_4.md`

---

## 1. Purpose and Scope

AIPC is a personal AI project orchestration system operated exclusively by its Human Commander (`K.TRITOD`). Enterprise multi-tenant security and high-assurance adversarial Candidate execution are not objectives of the AIPC v1.4.1 private single-owner release.

This addendum formally revises the AIPC v1.4.1 release contract by ratifying **Option PTM-1 (Personal Trusted Mode)** and clarifying the exact boundary between mandatory operational controls and deferred high-assurance adversarial guarantees. It does not authorize bypassing native acceptance gates or misrepresenting verification evidence.

---

## 2. Superseded High-Assurance Requirements (Deferred)

The following high-assurance requirement from earlier adversarial threat modeling is **explicitly superseded and deferred** for the AIPC v1.4.1 private single-owner release:

1. **Adversarial In-Process Container Test Attestation:**
   - The `docker_container` criterion execution backend is **not** required to implement an adversarial in-process vault or provide cryptographic tamper-proof attestation against deliberately malicious Candidate Python code executing inside the same Python process as `pytest`.
   - Container-based criterion receipts are explicitly classified as **`deterministic_isolated_execution_evidence`** (`execution_assurance_class: "deterministic_isolated_execution_evidence"` on `TrustedHarnessManifest` and `CriterionExecutionReceipt`, covered by `manifest_digest` and Controller HMAC), **not** tamper-proof adversarial attestation.

---

## 3. Mandatory Controls Retained Unchanged

All of the following operational, governance, and practical security controls remain **strictly mandatory** and are **not** relaxed by PTM-1:

1. **Human Commander HMAC Authority:** Authenticated Commander HMAC grants remain required for protected execution and genuine Reviewer dispatch.
2. **Invocation & Authoring Budgets:** Truthful cumulative invocation accounting, authenticated settlement, and gross Python authoring ceilings remain mandatory.
3. **Fresh Independent Read-Only Reviewer:** Independent read-only review with complete diff, verification evidence, and explicit PTM-1 contract context remains mandatory.
4. **Native PhaseGate & CISL Correction:** Native acceptance gating and inner self-correction boundaries remain enforced.
5. **Persistent Queue, Ledger & Crash Recovery:** Durable Queue, Ledger, and authenticated same-attempt recovery remain mandatory.
6. **Exact-SHA Verification & Clean Checkout Validation:** All verification, CI, and review artifacts remain bound to exact frozen Git SHAs and exclusive sealed checkouts.
7. **Stable, Candidate & Workspace Separation:** Strict isolation across Installed Stable, Candidate maintenance worktrees, and Operational Workspace remains mandatory.
8. **Credential & Signing Material Protection:** Secret scanning, environment isolation (`tools.sanitized_exec`), and exclusion of API keys, HMAC keys, and credentials from evidence, containers, and repositories remain mandatory.
9. **Container Host, Network & Resource Isolation:** `--network none`, `--pull never`, `--read-only`, `--tmpfs /tmp:rw,exec,nosuid,size=256m`, `--user 65534:65534`, `--cap-drop ALL`, `--security-opt no-new-privileges`, `--pids-limit 64`, `--memory 512m`, and pinned immutable container image digests remain mandatory.
10. **Read-Only Controller-Owned Test Hygiene:** Controller-owned test source and the Candidate snapshot are mounted read-only (`/snapshot:ro`) and executed directly from `/snapshot` without copying test files into writable storage; legitimate test operations use separate writable scratch (`/tmp/scratch`, `--basetemp=/tmp/pytest`).
11. **Host Sandbox Controls:** Existing Host Sandbox restrictions (`_winapi`, `ctypes`, `_posixsubprocess`, import/path isolation) remain preserved untouched.
12. **Manual Merge & Stable Promotion Authority:** Only the Human Commander may authorize merge, Stable promotion, or downstream external-project execution.

---

## 4. Accepted Residual Risk and Operating Restrictions

- **Accepted Residual Risk:** The personal-use `docker_container` criterion backend is not designed to provide complete protection against deliberately malicious Candidate code interfering with its own in-process test execution (for example, monkeypatching test internals or mutating in-process `pytest` state within the same Python interpreter). Independent code review, read-only `/snapshot:ro` test mounting, and pinned dependencies reduce this risk but do not eliminate it.
- **Operating Restrictions:**
  - PTM-1 is restricted exclusively to **Commander-approved private trusted repositories and authorized personal projects**.
  - PTM-1 MUST NOT be extended automatically to public untrusted contributions, hostile code, external tenants, or unknown third-party projects.
  - Credential protection, live-service safeguards, and operational authorization boundaries MUST NOT be weakened.

---

## 5. Independent Reviewer Evaluation Notice

This addendum is bound into the exact final qualification and independent Reviewer context so the Reviewer can evaluate compliance against the ratified PTM-1 contract with full visibility of the `deterministic_isolated_execution_evidence` classification, known limitations, and accepted residual risks.

This addendum **does not** instruct the Reviewer to return `PASS` or suppress legitimate findings. The Reviewer must independently evaluate compliance with every mandatory requirement in Section 3 and report any genuine operational correctness, governance, accounting, provenance, or security defect.
