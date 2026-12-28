# AIPC 2.0 Practical User Guide (Personal-Use Baseline v1.4)

This guide documents only the **actual supported commands and native Python entrypoints** verified in AIPC 2.0 (`codex/aipc-2.0-personal-release`). All examples assume Windows PowerShell 5.1 (`;` command separator, never `&&`) and mandatory environment isolation via `tools.sanitized_exec`.

---

## 1. Installation

For the provisioned Windows environment, start supervision in H:\AIPC\AIPC_Operational_Workspace and load its AGENTS.md or GEMINI.md. Use H:\AIPC\AIPC_Operational_Workspace\projects for project discovery, registration, approvals, Queue, Ledger and recovery. The examples use the existing pinned Stable checkout and Python environment under H:\AIPC\AIPC_Workspace. Run the installation example only when setting up an Engine development checkout.

```powershell
Set-Location H:\000ProjectCode\AI_Project_Controller
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
```

Verify Docker verification images are available locally:

```powershell
docker images --format "{{.Repository}}:{{.Tag}}"
# Expected: aipc-cisl-verify:py313-v1 (and optionally aipc-verify:py313-v1)
```

---

## 2. Provider Configuration (`subscription_only`)

AIPC 2.0 runs strictly in `subscription_only` mode with zero paid API key fallback. Always invoke AIPC through `tools.sanitized_exec` so outer shell API keys never leak into child processes:

```powershell
$env:PYTHONDONTWRITEBYTECODE = '1'
Set-Location -LiteralPath 'H:\AIPC\AIPC_Workspace\stable_c'
$env:PYTHONPATH = 'H:\AIPC\AIPC_Workspace\stable_c\src'
$py = 'H:\AIPC\AIPC_Workspace\.venv_stable\Scripts\python.exe'
& $py -B -m tools.sanitized_exec $py -B -m aipc --providers --container-image aipc-cisl-verify:py313-v1
```

Inspect active Antigravity CLI subscription models (zero AI calls):

```powershell
agy models
# Verified active worker/reviewer model: gemini-4-hydrogen-medium
```

---

## 3. Project Registration & Template Validation (D01)

Initialize an isolated per-project runtime under `H:\AIPC\AIPC_Operational_Workspace\projects\<project-id>` (identifiers must match `^[a-z0-9][a-z0-9-]{0,63}$`):

```powershell
$env:PYTHONDONTWRITEBYTECODE = '1'
Set-Location -LiteralPath 'H:\AIPC\AIPC_Workspace\stable_c'
$env:PYTHONPATH = 'H:\AIPC\AIPC_Workspace\stable_c\src'
$py = 'H:\AIPC\AIPC_Workspace\.venv_stable\Scripts\python.exe'
& $py -B -m tools.sanitized_exec $py -B -m aipc.project.scaffolding init `
  --projects-root H:\AIPC\AIPC_Operational_Workspace\projects `
  --project-id my-project `
  --candidate-root H:\000ProjectCode\my-project `
  --stable-root H:\AIPC\AIPC_Workspace\stable_c
```

Validate `PROJECT.yaml` and `review_governance.yaml` before execution:

```powershell
& $py -B -m tools.sanitized_exec $py -B -m aipc.project.scaffolding validate-templates `
  --project H:\AIPC\AIPC_Operational_Workspace\projects\my-project\PROJECT.yaml `
  --governance H:\AIPC\AIPC_Operational_Workspace\projects\my-project\review_governance.yaml
```

---

## 4. Plan Preparation & HMAC-Authenticated Approval

1. Place a draft plan under `H:\AIPC\AIPC_Operational_Workspace\projects\<id>\runtime\plans\proposals\`.
2. Snapshot the immutable approved plan using `aipc.project.scaffolding.snapshot_approved_plan(...)` into `runtime/plans/approved/plan-v0001/`.
3. Sign the Commander grant using an external operator HMAC key (stored outside both Workspace roots and source checkouts, never committed or passed to Workers/Reviewers) via `aipc.controller.milestone_authorization.sign_approval_record_hmac(...)` and persist it with its `.sha256` sidecar under `runtime/audit/approvals/`.
4. Initialize `DurableRepairBudgetLedger` (`aipc.controller.repair_budget`) and `PersistentTaskQueue` (`aipc.controller.task_queue`) bound to `MilestoneAuthorizationTrustContext` and `PolicyTrustContext`.

---

### External project admission

An external project uses its own project, milestone, phase and task IDs. Historical milestone namespaces and denial rules continue to apply. Register the project with native scaffolding under the active Projects Root.

The immutable approved plan binds the exact IDs, baseline commit, title, objective, write paths, exclusions and verification commands. Its external_project mapping binds projects_root, candidate_root, stable_root, the SHA-256 of PROJECT.yaml and review_governance.yaml, and source_branch. The runtime scaffold and registered phase must agree. Use absolute canonical paths, and place the plan and signed grant in the registered runtime's approved plans and audit approvals directories.

The native Commander grant authenticates the approved plan digest, exact scope and an expiring approval revision. Set the signed budget_limits for initial_worker_invocations, aggregate_worker_invocations, automatic_outer_repairs, cisl_corrections, independent_task_reviews and outer_recovery_worker_invocations. For this initial execution contract, set initial dispatch to one and recovery dispatch to zero. The Queue and Ledger must be initialized with matching native trust contexts for the same registered task.

The Controller must set AIPC_APPROVED_PLAN_TRUST_SHA256 from the operator-approved execution specification before invoking the native runner. Obtain this pin from a trusted operator channel. The runner compares it with the exact specification bytes it uses. Review qualification, subscription identity and network-disabled CISL still apply.

A repeat or an unresolved interruption is rejected at the native entrypoint while the Queue, Ledger and ProjectState preserve prior accounting. A fresh reviewer result must bind to the exact verified Candidate and its retained Worker receipt. The initial execution grant contains no recovery dispatch allowance.

---

## 5. Native Execution

### Complete Approved-Plan Native Lifecycle (Recommended — Single Blocking Command)

Execute an HMAC-approved project plan through the **complete native lifecycle** (plan digest + HMAC grant verification -> atomic Queue/Ledger reservation -> Subscription Worker + C.6 Docker CISL verification & bounded correction -> clean `EvidenceCollector` packaging -> fresh read-only AI `IndependentSubscriptionReviewerGate` -> terminal Queue/Ledger/`ProjectState` + `CURRENT_STATUS.md`) without Supervisor-managed sequencing:

```powershell
$env:PYTHONDONTWRITEBYTECODE = '1'
Set-Location -LiteralPath 'H:\AIPC\AIPC_Workspace\stable_c'
$env:PYTHONPATH = 'H:\AIPC\AIPC_Workspace\stable_c\src'
$py = 'H:\AIPC\AIPC_Workspace\.venv_stable\Scripts\python.exe'
& $py -B -m tools.sanitized_exec $py -B -m aipc --run-approved-plan H:\AIPC\AIPC_Operational_Workspace\projects\my-project\runtime\plans\approved\plan-v0001\execution_spec.json
```

Read the JSON receipt before interpreting the process exit code.

| Receipt | Exit | Meaning |
| --- | --- | --- |
| `gate_outcome=PASS` | 0 | The normal task passed the fresh Reviewer Gate. Check the recorded task and project state for completion. |
| `settlement=SETTLED`, `gate_outcome=NOT_RUN` | 0 | The authorized interruption was settled. No Worker or Reviewer ran in this call. The task has no new review verdict. |
| `settlement=ADMINISTRATIVELY_CLOSED`, `gate_outcome=NOT_RUN` | 1 | A separately authorized administrative closure was recorded. This is a non-success outcome. Preserve the receipt and the original charge. |

For any other non-zero exit, missing receipt or ambiguous outcome, inspect the retained evidence and state before deciding what happened. Never replay the original grant or dispatch on the basis of an exit code. Settlement and closure confer no authority to continue.

For an authenticated external execution specification with `timeout_policy` set to `v1.4.2`, the shared default is 1800 seconds. An explicit `timeout_seconds` replaces that default. Each of `worker_timeout_seconds` and `reviewer_timeout_seconds` takes precedence for its role. Each supplied value must be an integer from 1 through 1800. Without a versioned policy, the legacy shared default is 180 seconds, a signed common override still applies, the Reviewer ceiling is 1200 seconds and role overrides are rejected. Never edit an already approved specification to change these values.

### Single-Phase Operational CLI (Deterministic Reviewer Only)

Run the 10-stage preflight check before live execution:

```powershell
& $py -B -m tools.sanitized_exec $py -B -m aipc `
  --project H:\AIPC\AIPC_Operational_Workspace\projects\my-project\PROJECT.yaml `
  --run-phase phase-01 `
  --provider gemini-antigravity `
  --verification-isolation container `
  --container-image aipc-cisl-verify:py313-v1 `
  --model gemini-4-hydrogen-medium `
  --preflight
```

Execute the phase (blocking single command, no polling loop):

```powershell
& $py -B -m tools.sanitized_exec $py -B -m aipc `
  --project H:\AIPC\AIPC_Operational_Workspace\projects\my-project\PROJECT.yaml `
  --run-phase phase-01 `
  --provider gemini-antigravity `
  --verification-isolation container `
  --container-image aipc-cisl-verify:py313-v1 `
  --model gemini-4-hydrogen-medium
```

### Authenticated Multi-Project Pipeline (Worker + C.6 Docker CISL + Fresh Read-Only Reviewer)

Native Milestone D orchestration uses:
- `PersistentTaskQueue.reserve_and_begin_dispatch(...)` (atomic Ledger + Queue reservation with verified plan bytes, zero TOCTOU re-read)
- `AntigravitySubscriptionWorkerAutomation` (`aipc.adapters.subscription_worker`, `enable_cisl_inner_loop=True`, `cisl_container_image="aipc-cisl-verify:py313-v1"`, `worker_invoker=invoke_antigravity_cli_worker`)
- `IndependentSubscriptionReviewerGate` (`aipc.review.subscription_reviewer_gate`, `independence_policy="prefer_cross_provider"`, fresh read-only session, `workspace_mutated == False`)

---

## 6. Multi-Project Read-Only Status (D02)

Inspect all registered projects without mutating any state:

```powershell
& $py -B -m tools.sanitized_exec $py -B -m aipc --multi-status --projects-root H:\AIPC\AIPC_Operational_Workspace\projects
```

Include cryptographic SHA-256 verification of raw evidence files:

```powershell
& $py -B -m tools.sanitized_exec $py -B -m aipc --multi-status --projects-root H:\AIPC\AIPC_Operational_Workspace\projects --verify-evidence
```

---

## 7. Recovery & Quiescence Checks

Inspect single-project recovery status and recommended action:

```powershell
& $py -B -m tools.sanitized_exec $py -B -m aipc `
  --project H:\AIPC\AIPC_Operational_Workspace\projects\my-project\PROJECT.yaml `
  --state H:\AIPC\AIPC_Operational_Workspace\projects\my-project\runtime\state\project_state.json `
  --inspect-recovery
```

Verify FINAL-04 Workspace Git quiescence before committing a canonical checkpoint:

```powershell
& $py -B -m tools.sanitized_exec $py -B -m aipc.project.workspace_git_checkpoint --workspace-root H:\AIPC\AIPC_Operational_Workspace
```

---

## 8. Evidence Inspection, Closeout Backup & Isolated Restore

- Compact immutable receipts live under `projects/<id>/runtime/audit/receipts/` (`worker_receipt.json`, `b02_reviewer_gate_*.json`, and `collected_evidence/**/manifest.json`).
- Human-readable status is rendered deterministically to `projects/<id>/CURRENT_STATUS.md` via `aipc.project.scaffolding.render_current_status_md(...)`.
- Export a deterministic LF-safe closeout archive + `.sha256` sidecar via `aipc.project.isolation_and_closeout.export_release_closeout_zip(runtime_root, output_zip)`.
- Verify and restore into an isolated directory via `aipc.project.isolation_and_closeout.verify_and_restore_closeout_zip(zip_path, restore_target_dir)`.

---

## 9. Self-Hosting (Pinned Engine Controlling Separate Candidate)

Self-hosting strictly preserves Stable/Candidate separation:
1. Run the controlling engine from a pinned, verified checkout (`H:\AIPC\AIPC_Workspace\stable_c` or a detached pinned release checkout) with `PYTHONPATH=<pinned_engine>\src`.
2. Target a separate Candidate repository/worktree (`candidate_worktree != stable_runner_root`).
3. Verify the controlling engine remained untouched via `aipc.project.isolation_and_closeout.verify_sealed_archive_untouched(pinned_engine_root, baseline_manifest_path)`.

---

## 10. Stable Promotion After Human Commander Approval

Never auto-merge or overwrite `stable_c/` during active runs. After Human Commander (`K.TRITOD`) manually reviews and merges the PR into `master` and post-merge `master` CI passes:

```powershell
git -C H:\AIPC\AIPC_Workspace\stable_c fetch origin master
git -C H:\AIPC\AIPC_Workspace\stable_c status --short
git -C H:\AIPC\AIPC_Workspace\stable_c merge --ff-only origin/master
git -C H:\AIPC\AIPC_Workspace\stable_c rev-parse HEAD
```

Then run a read-only smoke check (`--providers` and `--multi-status`) from `H:\AIPC\AIPC_Workspace\stable_c`.

---

## 11. PTM-3 Engine Release Qualification vs. Runtime Task Review

Under [PTM-3](AIPC_V1_4_1_PERSONAL_TRUSTED_MODE_ADDENDUM_PTM3.md):

- **Engine Release Qualification vs. Runtime Task Review:** Engine release qualification uses deterministic verification (`SelfDevelopmentDogfoodingCoordinator.evaluate_ptm3_deterministic_release`) across 15 exact-source checks plus authenticated Commander HMAC acceptance (`sign_ptm3_commander_acceptance` / `verify_ptm3_commander_acceptance`). Runtime downstream projects executed via `--run-approved-plan` retain mandatory fresh independent Reviewer (`IndependentSubscriptionReviewerGate`), native `PhaseGate`, CISL container verification, and bounded correction budgets.
- **Continuous Development Authorization & Impact-Based Testing:** Within one Commander-approved stabilization plan, Engine stabilization uses L1 Targeted, L2 Impact, and L3 Native Integration testing during development with up to 4 scoped advisory Development Reviews (cross-provider Codex preferred), followed by L4 Final Full Regression on the frozen Candidate SHA. Individual Bootstrap HMAC signing is not used for advisory development reviews; no new Bootstrap Review #12 is authorized.
- **Supported & Unsupported Entry Points:**
  - Supported runtime execution: `python -m aipc --run-approved-plan <SPEC_JSON>` (via `tools.sanitized_exec`), `--run-review-recovery`, `--multi-status --projects-root`, `--inspect-recovery`, and `python -m aipc.project.workspace_git_checkpoint`.
  - Supported release qualification: `SelfDevelopmentDogfoodingCoordinator.evaluate_ptm3_deterministic_release(...)` (`v141-ptm3-release`).
  - Unsupported: bypassing `tools.sanitized_exec`, invoking protected Bootstrap acceptance without Commander authority, or auto-promoting `stable_c/`.
- **Process Cleanup Failure Handling (`CONTAINER_CLEANUP_UNRESOLVED`):** If Docker timeout cleanup (`rm -f` followed by `inspect`) fails or cannot confirm removal, AIPC writes `unresolved_container_cleanup.json` in project state, immediately halts CISL / criterion execution, marks Queue/ProjectState `BLOCKED`, and rejects conflicting execution or phase advancement until Commander reconciliation.
- **Operating Restrictions & Residual Risks:** PTM-3 applies exclusively to Commander-approved private trusted repositories and personal projects; `docker_container` criteria emit `deterministic_isolated_execution_evidence` rather than adversarial in-process sandboxing against malicious Python code.

---

## 12. Windows Compatibility, Runtime Selection & Upgrade Guide

AIPC 2.0 validates provider runtimes by **capability, protocol, sandbox, auth, and binary identity**, rather than rejecting unseen compatible versions.

### Where SDKs and Executables Come From

- **Codex:** Python SDK comes from `openai-codex` in the project `.venv`. By default, `codex.exe` comes from the `openai-codex-cli-bin` wheel (`codex_cli_bin/bin/codex.exe`) verified via its wheel `RECORD` SHA-256 (`runtime_source=wheel_record`, no `PATH` lookup). For an opt-in native npm `codex.exe`, pin the exact canonical `.exe` path and SHA-256 (`runtime_source=trusted_native_npm`); `.cmd`/`.bat`/`.ps1` shims, symlinks, and `PATH` fallbacks are rejected.
- **Antigravity:** Headless CLI uses the local `agy` executable (`runtime_source=agy_cli`).
- **Claude:** Python SDK `claude-agent-sdk` uses its `_bundled\claude.exe`.

### Account Discovery vs. Live Turns

- **Discovery (zero live AI turn):** `--providers`, `agy models`, and `codex debug models` inspect local CLI flags, binary identity, and account-visible model catalogs without running a prompt or claiming `backend_model_verified`.
- **Live Turn:** `--run-approved-plan` dispatches bounded worker/reviewer turns pinned to the signed `RoleIdentity` (`executable`, `sha256`, `version`, `model`, `deadline`). Missing backend model attestation remains `UNVERIFIED` with `backend_model_verified=false`.

### Inspect, Requalify, Sign & Revert (Without Editing Engine or Grants)

1. **Inspect & Requalify:** Run inside the project `.venv` via `tools.sanitized_exec`:

```powershell
$py = 'H:\AIPC\AIPC_Workspace\.venv_stable\Scripts\python.exe'
& $py -B -m tools.sanitized_exec $py -B -m aipc --providers --container-image aipc-cisl-verify:py313-v1
agy models
codex debug models
```

Check `cli_executable`, `cli_identity` (SHA-256), `sdk_version`, `runtime_version`, `runtime_source`, and `supported_model_ids`.

2. **Upgrade in `.venv` & Sign a New Plan Revision:**

```powershell
.\.venv\Scripts\python.exe -m pip install --upgrade "openai-codex==<compatible_version>"
.\.venv\Scripts\python.exe -B -m tools.sanitized_exec .\.venv\Scripts\python.exe -B -m aipc --providers
```

Snapshot a new `plan-vNNNN` with the updated `identity_policy` (`IdentityPolicy` with `RoleIdentity` for `worker` and `reviewer`) and sign a fresh Commander grant (`sign_approval_record_hmac`). Never edit Engine source or rewrite an existing grant.

3. **Revert:** Reinstall the baseline pins in `.venv`, re-run `--providers`, and sign a new plan revision if needed:

```powershell
.\.venv\Scripts\python.exe -m pip install "openai-codex==0.160.0" "claude-agent-sdk==0.2.159"
```

### Independent Explicit Role Selection

Select explicit discovered models per role (`planner`, `worker`, `reviewer`) via `RoleSelectionRequest(role=..., explicit_model_id=...)` on `RoleBasedModelRegistry`, or pin them per role in `IdentityPolicy`. Implicit selectors (`auto`, `default`, `latest`, `flash`, `codex-subscription-default`) and unverified models are rejected fail-closed.
