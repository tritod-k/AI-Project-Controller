# AIPC v1.4.1 — External Project Admission & PTM-3 Deterministic Release

Status: DEVELOPMENT / PTM-3 STABILIZATION IN PROGRESS (AWAITING FROZEN FULL REGRESSION & COMMANDER ACCEPTANCE)
Branch: codex/aipc-v1.4.1-external-admission
Installed Stable baseline (rollback point): 22b827cf18290266a1615fd6e7cbc4467ec68e60

- **PTM-3 Governance Ratified:** [PTM-3 Addendum](AIPC_V1_4_1_PERSONAL_TRUSTED_MODE_ADDENDUM_PTM3.md) replaces the mandatory whole-engine AI PASS loop with deterministic Engine release qualification (`evaluate_ptm3_deterministic_release`) + authenticated Commander HMAC acceptance, while preserving mandatory independent Runtime Task Review, native `PhaseGate`, CISL verification, and all historical Review #1–#11 records (`11/11` bootstrap claims consumed, `0` remaining).
- **Review #11 Operational Fixes:**
  - `PTM2-11-01` (Git Credential Boundary): `native_verification.git_read` and `plan_runner._git_clean_run` now use minimal allowlisted Git child environments (`build_git_child_env`), strip `GIT_*` case-insensitively plus `GH_TOKEN`/`GITHUB_TOKEN`/unknown vars, and enforce `assert_child_env_isolated`.
  - `PTM2-11-02` (Docker Cleanup Ownership): Criterion containers (`trusted_acceptance_harness.py`) and CISL containers (`antigravity_transport.py`, `subscription_worker.py`, `plan_runner.py`) record pre-launch ownership under lock, verify removal via `docker inspect`, distinguish confirmed removal from `CONTAINER_CLEANUP_UNRESOLVED`, persist `unresolved_container_cleanup.json` across shared state roots, halt CISL immediately without extra Worker reservations, and block conflicting execution or recovery until Commander reconciliation.
- **User Documentation:** Updated [User Guide](USER_GUIDE_AIPC_2_0.md#11-ptm-3-engine-release-qualification-vs-runtime-task-review) with PTM-3 qualification vs. runtime review separation, Impact-Based Testing, supported/unsupported entry points, operating restrictions, and residual risks.

---

# AIPC v1.4.1 External Project Admission Compatibility

Status: DEVELOPMENT / NOT QUALIFIED / NOT ACCEPTED

- External project milestones are structurally supported through native registration, signed admission and exact project, phase, task, source and path binding.
- External dispatch shares the authenticated Queue, Ledger, Worker, CISL and Reviewer lifecycle. Initial execution rejects unresolved reservations and duplicate runs.
- The external approved-plan runner requires an operator-pinned execution specification. Historical milestone behavior and reserved namespaces retain their prior guards.
- The prior accepted Stable baseline is 22b827cf18290266a1615fd6e7cbc4467ec68e60. Keep it available for the guarded rollback described in the [user guide](USER_GUIDE_AIPC_2_0.md#10-stable-promotion-after-human-commander-approval).
- Release gates include genuine authenticated and budgeted subscription qualification, independent exact-source review, full required regression and CI verification, and Commander merge approval.
