# AIPC 2.0 — Milestone D Personal-Use Acceptance Checklist (v1.4)

**Classification:** `AIPC 2.0 — MILESTONE D CLOSED — PERSONAL-USE MVP ACCEPTED — v1.4`
**Ratified Baseline:** `AIPC_2_0_PERSONAL_USE_BASELINE_V1_4.md` (SHA-256 `fcb283c67018305a0008f3f77e785fcec6ef5db79b566092371251e37ac4f13e`)
**Verified Executable Engine SHA:** `2d973069bb1c72c8fae7949fe4f82301ced27518`
**Historical Strict v1.2/v1.3 Status:** Preserved untouched as `DEFERRED / NOT ACCEPTED` (`canonical_queue.json`: `RUNNING`; `repair_budget_ledger.json`: `1` consumed of `3` limit).

---

## Acceptance Criteria Matrix

| Area | Criterion | Status | Verified Evidence |
| :--- | :--- | :---: | :--- |
| **Engine Auth Fix** | Close `reserve_and_begin_dispatch` plan-read TOCTOU gap + regression tests | **PASS** | `src/aipc/controller/task_queue.py` (`_admit_authenticated_recovery_with_plan`); 2 new regression tests in `tests/unit/test_native_worker_recovery.py` |
| **Full Docker CI (Py 3.12)** | Offline `--network none` full suite on `2d973069` | **PASS** | `1807 passed, 0 failed, 5 skipped` (`v14-docker-ci-receipt-2d973069.json`, SHA-256 `7cdc48f1b90171e3f41c385a4cc995654ef44c56f880c978bcf9deaf35fcbf72`) |
| **Full Docker CI (Py 3.13)** | Offline `--network none` full suite on `2d973069` | **PASS** | `1807 passed, 0 failed, 5 skipped` (`v14-docker-ci-receipt-2d973069.json`) |
| **Exact-Source GitHub CI** | GitHub Actions Python 3.12 & 3.13 on `2d973069` | **PASS** | Run `46613128355` (`https://github.com/tritod-k/AI-Project-Controller/actions/runs/46613128355`) |
| **D01 — Native Intake** | Project registration, approved plan snapshot, HMAC-SHA256 grant, persistent Queue/Ledger, duplicate dispatch rejection | **PASS** | `v14-offline-preflight-receipt.json` (`preflight_passed: true`, `duplicate_dispatch_rejected: true`, 0 live AI calls) |
| **D02 — Multi-Project** | Separate repos/runtimes (`demo-alpha`, `demo-beta`, `aipc-self-host`), read-only `aipc --multi-status`, zero mutation of Project B during Project A | **PASS** | `d02_project_b_untouched_during_project_a: true`; `aipc --multi-status` exit `0` |
| **D03 — External Project A (`demo-alpha`)** | Real subscription Worker (`gemini-4-hydrogen-medium`) + Docker CISL + fresh read-only Reviewer Gate | **PASS** | Candidate commit `b1d96278af`, `3 passed, 0 failed`, Reviewer Gate `PASS` (`reduced_independence` recorded truthfully) |
| **D03 — External Project B (`demo-beta`)** | Real subscription Worker (`gemini-4-hydrogen-medium`) + Docker CISL + fresh read-only Reviewer Gate | **PASS** | Candidate commit `1c4309a647`, `5 passed, 0 failed`, Reviewer Gate `PASS` (`reduced_independence` recorded truthfully) |
| **D03 — Isolated Self-Hosting (`aipc-self-host`)** | Pinned release engine (`2d973069`) controlling separate Candidate (`src/aipc/dashboard/health_summary.py` + tests) + Docker pytest + fresh read-only Reviewer Gate + controlling engine untouched | **PASS** | Candidate commit `630fc248b9`, `3 passed, 0 failed`, Reviewer Gate `PASS` (`reduced_independence`), `pinned_engine_untouched_after_self_host: true` |
| **Invocation Budget** | Within Section 9 ceilings (`<= 6` Workers, `<= 9` Reviewers, zero refunded charges) | **PASS** | `5` of `6` Workers used (`1` preserved failed deprecated-model attempt + `1` alpha + `1` beta + `2` self-host); `5` of `9` Reviewers used (`2` alpha + `2` beta + `1` self-host) |
| **Recovery Verification** | Deterministic fault-injection, interruption, duplicate dispatch, D02/D03 suites | **PASS** | `169 passed, 0 failed, 0 skipped` (`v14-recovery-and-backup-restore-receipt.json`, SHA-256 `6f7c0669ed722b8a0b3772399f0c9dae8f453c60da29b4ae34dc054d59f52d3b`) |
| **Backup & Isolated Restore** | Lock-coordinated closeout ZIP export + `.sha256` + isolated restore + readable `--multi-status` + original runtime untouched | **PASS** | `all_verified: true`, `original_workspace_unchanged: true`, all 3 restored projects `COMPLETED` |
| **Historical V5 Preservation** | Original V5 Queue (`RUNNING`) and Ledger (`1` of `3`) untouched | **PASS** | `historical_v5_preserved: true` |
| **Documentation & User Guide** | `CURRENT_STATE.md` + `docs/USER_GUIDE_AIPC_2_0.md` match actual supported commands | **PASS** | Committed on `codex/aipc-2.0-personal-release` with executable code unchanged from `2d973069` |
