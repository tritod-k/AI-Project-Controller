# Milestone D stabilization and operational acceptance

The Commander directive fixes the acceptance scope. The development baseline is
`104b4e024b189c252cc5dddb8e0f27685f8207e0`. Master and the qualified Stable controller are pinned at
`6671f87c8068f0ff8c937ce1ecab1d2b91ddcbf6`. The development checkpoint and open review inventory
have verified sidecars. The 37 invalidated historical locks remain ineligible. The original D01–D03
criteria, FINAL-01–05, and this directive's final definition of done govern acceptance.

## Traceability and scope

| Cause and package | Existing implementation and allowed source area | Required correction and regression evidence | Acceptance and dependency |
| --- | --- | --- | --- |
| RC-01 / D-S1 | RCE02 `controller/milestone_authorization.py`, Queue, Planner, and `adapters/subscription_worker.py`, with their contract suites | Shared authenticated admission binds project, milestone, task, plan, source, scope, expiry, revision and reuse policy. Test acceptance and rejection at both intake and Worker entry. | D01, FINAL-01. Requires an independent reviewer for the affected source and an authenticated staging grant before live use. |
| RC-02 / D-S2 | `controller/task_queue.py`, `controller/repair_budget.py`, their callers and tests | Reuse shared reservation and reconciliation for project-scoped Worker and Reviewer invocations. Prove concurrent isolation, real contention, crash boundaries, and exact-once resume. | D01/D03, FINAL-02. Depends on D-S1 and signed per-project limits. |
| RC-03 and RC-06 / D-S3 | `evidence/`, `review/context.py`, `review/subscription_reviewer_gate.py`, lifecycle call sites and tests | Generate immutable receipts with trusted runtime identities, exact source and dependency digests, per-test results and isolation. Reject stale, missing, mismatched or tampered evidence before invocation. | D02/D03, FINAL-03. Depends on authenticated D-S1/D-S2 records and D-S5 scope decisions. |
| RC-05 / D-S4 | `review/governance_triage.py`, `controller/repair_coordinator.py`, policy and tests | Route all nine required failure categories. Bind canonical fingerprints to criterion, mechanism and scope. Verify recurrence, oscillation, quota waiting, repair caps and auth/independence stops. | D03 and directive D-S4. Reuse existing policy and counters. Proposed ceilings require authenticated approval. |
| RC-04 / D-S5 | `agents/role_registry.py` and contributor-aware preflight in `agents/`, existing trusted Reviewer Gate, and tests | Reject incomplete contributor scope and choices that exhaust independent reviewers. Check all historical contributors plus the proposed Worker, including fallback, against qualified read-only reviewer bindings. | Cross-provider acceptance. First offline slice is reviewable by AGY for new Codex-authored scope with unchanged accepted registry interfaces. Historical mixed scopes require a separately approved independent route. |
| RC-08 / D-S6 | Existing Controller transitions, recovery, status rendering, and tests | Reuse durable states and terminal reports for waiting, interruption, completion and triage. Test event replay and deterministic resume. | D01–D03. Depends on D-S1–D-S5. |
| RC-07 / D-S7–D-S10 | Existing qualification harness, workspace checkpoints, launcher configuration and Version Manager | Qualify two disposable repositories through intake, dispatch, evidence, review, recovery and restore. Only after acceptance, integrate and activate digest-pinned `stable` with verified rollback. | D03, FINAL-04/05, independent review, exact-SHA CI, approved integration and activation. Preserve historical `stable_c` and `runtime_c`. |

For every implementation slice, resolve contributors from the actual source and dependency closure
before assigning the Worker. Codex and AGY are the only qualified reviewer families in the retained
baseline evidence. Neither can independently review a scope that includes both. Reusing a previously
accepted, unchanged dependency requires its original evidence binding. Package boundaries must
follow acceptance criteria. They cannot be selected to avoid an independence conflict.

## Execution order and authority

1. Freeze this traceability and acceptance plan, then implement and test prospective reviewer routing offline.
2. Qualify an independent review route for affected mixed scopes and admit signed stabilization limits before live execution. The smallest outstanding Commander decision is to designate an independent human reviewer with no implementation or supervision history in scope and authorize qualification of authenticated, exact-SHA human review ingestion through the existing Gate. A genuinely independent qualified third subscription provider is another valid route under the directive. Neither route is active.
3. Proceed D-S1, D-S2, D-S3/D-S4, and D-S6 in dependency order. Keep each attempt source-bound and identify its actual contributors. Stop affected scopes when their reviewer route, authorization, or evidence is unavailable.
4. Qualify D-S7 with two disposable repos, the original acceptance criteria and all directive negative controls. Proposal for authenticated intake includes exact runner and source identities, permitted project/task paths, expiry, one planned initial Worker per demonstration, no automatic fallback outside qualified bindings, at most two repairs per finding, two evidence recoveries per logical job and two rounds per package, plus explicit aggregate Worker and Reviewer ceilings fixed from the approved final inventory. The proposal grants zero live invocations by itself. Historical d33 capacity does not transfer.
5. D-S8 requires the actual frozen dependency inventory and complete criteria traceability. After PASS and exact-SHA CI, apply the Commander’s conditional D-S9 integration authority and repository protections. D-S10 requires separately verified launcher bindings, immutable release digests, activation checks and rollback proof.

## Definition of done and exclusions

Milestone D PASS requires all original and directive criteria, successful Windows and Linux Docker
regressions, trusted acceptance, exact-SHA CI, qualified operational admission and accounting,
immutable provenance and evidence, independent review, convergence and resume, the governed
two-project demonstration, PR and private snapshot, authorized master integration, and verified
permanent Stable activation and rollback. Report open gates individually.

Defer additional providers or integrations beyond the approved independence solution, unrelated
features and cleanup, OS-level tenancy beyond ratified Level A/Level B and honest Level C disclosure,
unattended release, and all Milestone E work.
