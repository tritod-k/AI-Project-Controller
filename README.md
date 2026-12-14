# AIPC 2.0 — AI Project Controller

**Plan once. Let the controller execute. Review the result.**

[![CI](https://github.com/tritod-k/AI-Project-Controller/actions/workflows/ci.yml/badge.svg?branch=master)](https://github.com/tritod-k/AI-Project-Controller/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/Python-3.12%20%7C%203.13-3776AB)
![Release](https://img.shields.io/badge/AIPC%202.0-Personal--use%20MVP-22863a)

AIPC is a Python-based controller for AI-assisted software development. It turns an approved development task into a bounded workflow of implementation, testing, independent-session review, correction and reporting.

Instead of asking an AI assistant to supervise every individual step, the owner approves a plan and lets the native Python orchestrator manage execution. AIPC is designed primarily for a single trusted local user, with separate project workspaces, subscription-backed AI runtimes and recoverable Git-backed development.

**Developed by K.TRITOD.**

[Quick start](#quick-start) · [Guide for AI supervisors](#guide-for-ai-supervisors) · [Self-hosting](#self-hosting) · [Full user guide](docs/USER_GUIDE_AIPC_2_0.md)

## What AIPC does

- Executes approved tasks through a native, blocking Python lifecycle.
- Dispatches subscription-authenticated coding workers within an approved project scope.
- Runs container-based verification and bounded correction loops (CISL).
- Calls a fresh read-only AI reviewer; cross-provider review is preferred when qualified and available.
- Tracks task state, invocation budgets, evidence and terminal outcomes.
- Separates multiple project runtimes and provides read-only status inspection.
- Supports Git checkpoints, recovery, evidence backup and isolated restore.
- Supports self-hosting: a pinned controller can develop a separate AIPC candidate.

AIPC is not a new AI model, a hosted coding service or a guarantee of unlimited AI usage. It coordinates existing AI runtimes using their available subscription capacity.

## How it works

```mermaid
flowchart TD
    H["Human Commander<br/>Goal, scope and budget"] --> S["AI Supervisor<br/>Analyze, prepare plan, launch"]
    S --> A["Human approves plan"]
    A --> Q["Native AIPC / Python<br/>Approved plan, Queue and Ledger"]
    Q --> W["Subscription Worker<br/>Implement in candidate"]
    W --> T["Docker / CISL<br/>Tests and verification"]
    T -->|Tests fail; budget available| W
    T -->|Verified| R["Fresh read-only AI Reviewer"]
    T -->|Cannot proceed| B["Blocked / failed result"]
    R -->|Actionable REVISE; budget available| W
    R -->|PASS| C["Completed result"]
    R -->|Unresolved blocker or exhausted budget| B
    C --> E["State, evidence and report"]
    B --> E
    E --> S2["Supervisor reports to Commander"]
```

| Role | Responsibility |
| --- | --- |
| Human Commander | Approve objectives, scope and budget; authorize consequential actions and final merges. |
| AI Supervisor | Understand requirements, prepare an executable plan, launch AIPC and report results. |
| Python Orchestrator | Own dispatch, verification, bounded correction, review and state transitions. |
| Worker | Implement the assigned change in the authorized candidate workspace. |
| Reviewer | Evaluate the candidate and evidence in a fresh, read-only session. |

The supervisor should not implement its own Worker/Reviewer scheduling loop. Native AIPC owns the execution lifecycle.

## Quick start

### 1. Requirements

- Git and Python 3.11+ (the accepted release CI tested Python 3.12 and 3.13).
- Windows PowerShell for the examples below; adapt paths for your environment.
- Docker with a suitable verification image and any project-specific dependencies.
- A supported, authenticated subscription CLI. The v1.4 live demonstrations used Google Antigravity CLI (agy) and Gemini 4 Hydrogen Medium for both Worker and Reviewer.
- An AI supervisor with local filesystem and terminal access, or an operator able to prepare and approve plans manually.

Provider and model availability can change. Check the actual runtime before spending invocations. Do not use separately billed API-key fallback in the personal-use subscription workflow.

### 2. Install the engine

For a new installation, keep the controller separate from target project source. This example uses a local folder under your home directory; existing installations should reuse their established paths.

```powershell
$workspace = Join-Path $HOME 'AIPC_Workspace'
$stable = Join-Path $workspace 'stable_c'
$projects = Join-Path $workspace 'projects'

New-Item -ItemType Directory -Force $workspace | Out-Null
git clone https://github.com/tritod-k/AI-Project-Controller.git $stable
Set-Location $stable

# Pin the accepted AIPC 2.0 engine (2026-12-01).
git switch --detach cb11fae47eab4a360a5d648b1fbc197d9cff4019

python -m venv .venv
$py = Join-Path $stable '.venv\Scripts\python.exe'
& $py -m pip install -e '.[dev]'

$env:PYTHONDONTWRITEBYTECODE = '1'
& $py -B -m tools.sanitized_exec $py -B -m aipc --help
```

For the existing Commander-designated Windows installation, use these paths instead of the installation example.

```powershell
$workspace = 'H:\AIPC\AIPC_Operational_Workspace'
$projects = Join-Path $workspace 'projects'
$stable = 'H:\AIPC\AIPC_Workspace\stable_c'
$py = 'H:\AIPC\AIPC_Workspace\.venv_stable\Scripts\python.exe'
$env:PYTHONDONTWRITEBYTECODE = '1'
$env:PYTHONPATH = Join-Path $stable 'src'
Set-Location -LiteralPath $stable
```

Start new Outer Supervisor sessions in the active root and load its AGENTS.md or GEMINI.md. Run the Engine commands from the pinned Stable checkout with the explicit Projects Root. The historical Workspace contains the Stable installation and preserved evidence. Do not create or run active projects in it.

Use the existing Stable installation throughout an active run. Use the guarded promotion procedure in the [full user guide](docs/USER_GUIDE_AIPC_2_0.md#10-stable-promotion-after-human-commander-approval).

### 3. Check the runtime

```powershell
docker images
agy models

& $py -B -m tools.sanitized_exec $py -B -m aipc --providers --container-image aipc-cisl-verify:py313-v1
```

The release workflow expects a qualified container image, such as aipc-cisl-verify:py313-v1. The repository includes a [basic Python verification Dockerfile](docker/Dockerfile.verify). Prepare the appropriate image for the target project and confirm readiness before execution. See the [Antigravity integration guide](docs/ANTIGRAVITY_CLI_INTEGRATION_GUIDE.md) for runtime setup.

### 4. Register a project

Choose an existing, separate Git candidate repository. The path below is an example; it must point to your actual target checkout, not the running engine.

```powershell
$projectId = 'my-project'
$candidate = Join-Path $HOME 'Code\my-project'
$project = Join-Path $projects $projectId

& $py -B -m tools.sanitized_exec $py -B -m aipc.project.scaffolding init @(
    '--projects-root', $projects,
    '--project-id', $projectId,
    '--candidate-root', $candidate,
    '--stable-root', $stable
)

# Customize the generated project definition and review governance first.
& $py -B -m tools.sanitized_exec $py -B -m aipc.project.scaffolding validate-templates @(
    '--project', (Join-Path $project 'PROJECT.yaml'),
    '--governance', (Join-Path $project 'review_governance.yaml')
)
```

### 5. Prepare and approve a task

Have the supervisor inspect the target repository and propose a small, testable task with a clear objective, allowed paths, acceptance criteria, validation commands and invocation limits.

After human approval, prepare the immutable plan snapshot, HMAC-authenticated authorization, policy trust context, admitted Queue contract, Ledger and execution_spec.json using the existing native APIs. Keep the operator signing key outside both source and runtime repositories.

External projects bind their registered runtime, configuration and exact Candidate source to the native signed plan. The Controller pins the execution specification independently and checks the Worker, CISL and Reviewer budgets before execution. See [external project admission](docs/USER_GUIDE_AIPC_2_0.md#external-project-admission) for the inputs and interruption behavior.

This preparation is required: project registration alone does not create a runnable approved plan. The execution command consumes an already prepared specification; it does not generate or sign one.

See [plan preparation in the user guide](docs/USER_GUIDE_AIPC_2_0.md#4-plan-preparation--hmac-authenticated-approval), the [native runner](src/aipc/controller/plan_runner.py) and the [deterministic integration fixture](tests/integration/test_run_approved_plan_cli.py) for the actual input structure. The fixture uses fake providers for testing; it is not a production signing or dispatch script.

### 6. Run the approved task

Once the supervisor and operator have prepared the authorized execution specification:

```powershell
$spec = Join-Path $project 'runtime\plans\approved\plan-v0001\execution_spec.json'
& $py -B -m tools.sanitized_exec $py -B -m aipc --run-approved-plan $spec
```

This is the recommended native entrypoint for the approved Worker → verification → fresh AI Reviewer workflow. It blocks until the task returns a result. A non-zero exit or a blocked result requires inspection, not blind re-dispatch.

Do not confuse it with the older --run-phase path, which uses the deterministic reviewer rather than the full subscription-backed review lifecycle.

### 7. Inspect results

```powershell
& $py -B -m tools.sanitized_exec $py -B -m aipc --multi-status --projects-root $projects
```

Add --verify-evidence when evidence hashes need checking. Inspect CURRENT_STATUS.md, canonical Queue/Ledger and audit receipts for the exact task outcome. Do not treat a successful Worker exit as final acceptance.

## Guide for AI supervisors

Codex, Antigravity or another local coding assistant can act as the outer supervisor. Start the session in the active Operational Workspace and read its local policies. On the designated Windows installation use H:\AIPC\AIPC_Operational_Workspace.

Use the following starter prompt (replace the project ID and objective):

```text
Act as the AIPC 2.0 Outer Supervisor.

Read the README, full user guide, applicable AGENTS.md / GEMINI.md,
and the target project's current state. Use the installed, pinned Stable
engine and the current Workspace policies.

Target project: <project-id>
Objective: <describe the requested change>

Inspect the repository and prepare a bounded plan with allowed paths,
acceptance criteria, test commands and Worker/Reviewer budgets.
Ask me to approve the overall plan once.

After approval, prepare the required native authenticated intake and
execution specification. Verify provider, Docker and workspace readiness,
then execute the approved task using AIPC --run-approved-plan.

Let Python own Worker, verification, correction, review and state transitions.
Prefer a qualified cross-provider Reviewer if available; otherwise use
a fresh read-only same-provider session when policy permits.

Do not write target code yourself, invent approval, manually mark PASS,
reset counters, launch duplicate tasks or create a shadow orchestrator.
Keep secrets out of children, logs and Git.

Return one concise report with the actual result, changed files, tests,
review verdict, provider invocation usage, evidence and Git handoff.
Stop for a real unresolved blocker or scope expansion.
Do not automatically merge or deploy.
```

Use the existing signing and intake mechanisms. Do not ask the operator to share a signing secret in chat. A supervisor without local tools can help prepare a plan, but cannot execute local AIPC commands by merely reading this repository.

## Workspace layout

```text
AIPC_Workspace/               # Historical Workspace
  stable_c/                   # Pinned Stable Engine
  .venv_stable/                # Stable Python

AIPC_Operational_Workspace/   # Canonical active Workspace
  projects/
    my-project/
      PROJECT.yaml
      review_governance.yaml
      CURRENT_STATUS.md
      runtime/
        plans/                # Proposals and immutable approved plans
        state/                # ProjectState, Queue and Ledger
        audit/                # Approvals, receipts and evidence

Code/
  my-project/                 # Separate candidate Git repository
```

These are example locations; actual workspace configuration is authoritative. Keep the operator key elsewhere. Back up source and eligible private evidence separately, and publish consistent runtime snapshots only after the appropriate lock/quiescence checks. Never publish credentials or private project data to this public source repository.

## Self-hosting

AIPC can manage development of its own next version without modifying the controller that is currently executing.

```mermaid
flowchart LR
    S["Pinned Stable AIPC"] --> W["Native Worker / Tests / Reviewer"]
    W --> C["Separate AIPC Candidate"]
    C --> P["Verified candidate + PR"]
    P --> H["Human approval"]
    H --> N["Guarded Stable promotion"]
```

If the controlling engine itself is defective, explicitly authorized direct maintenance may repair it. Return ordinary execution to native AIPC once functional. Never overwrite an active Stable engine or auto-promote a candidate.

## Verification and release status

**AIPC 2.0 Personal-use MVP — Milestone D closed under baseline v1.4 (2026-12-01).**

| Evidence | Result |
| --- | --- |
| Release PR | [#11 merged](https://github.com/tritod-k/AI-Project-Controller/pull/11) |
| Accepted Stable engine | [cb11fae](https://github.com/tritod-k/AI-Project-Controller/commit/cb11fae47eab4a360a5d648b1fbc197d9cff4019) |
| Post-merge CI | [Python 3.12 / 3.13 PASS](https://github.com/tritod-k/AI-Project-Controller/actions/runs/46632891845) |
| Live component demonstrations | Two external projects and one isolated self-hosting task; Gemini Workers and fresh Gemini Reviewers |
| Final native runner | Deterministic integration and CI coverage, including bounded review correction and failure handling |
| Workspace | Consistent demonstration state and isolated backup/restore reported verified |

### Current limitations

- The three live demonstrations predate the final native runner integration; the final runner was verified with deterministic tests and CI, not a repeat live provider run at the final SHA.
- Codex was not the Reviewer in the v1.4 live demonstrations. Other provider/model combinations require runtime qualification; provider-neutral interfaces do not imply every combination is live-verified.
- Multi-project separation is demonstrated; concurrent multi-project execution is not required for this personal-use acceptance.
- Reported invocation counts are distinct from provider-billed tokens or remaining subscription quota. Unavailable usage data must remain unknown.
- The release is for trusted single-user operation, not hostile multi-tenant or enterprise production security. Historical strict v1.2/v1.3 acceptance remains deferred.
- A task can still fail or wait for a provider; preserve its state and evidence and inspect recovery rather than resetting counters.

The project designation AIPC 2.0 refers to the accepted engineering release, not a claim that Python package metadata or a distributable package has been versioned as 2.0.

## Documentation

| Document | Start here for |
| --- | --- |
| [Practical user guide](docs/USER_GUIDE_AIPC_2_0.md) | Installation, approval, execution, recovery, self-hosting and promotion |
| [Current state](CURRENT_STATE.md) | Release and engineering handoff |
| [Milestone D v1.4 acceptance checklist](docs/MILESTONE_D_V1_4_ACCEPTANCE_CHECKLIST.md) | Release criteria and demonstration evidence |
| [Architecture](docs/ARCHITECTURE.md) / [Controller](docs/CONTROLLER.md) | Core design and contracts |
| [Dashboard and REST API](docs/DASHBOARD_API.md) | Read-only monitoring interfaces |
| [Recovery Manager](docs/RECOVERY_MANAGER.md) / [Evidence Collector](docs/EVIDENCE_COLLECTOR.md) | Failure diagnosis, checkpoints and evidence |
| [Cost and usage tracking](docs/COST_AND_USAGE_TRACKING.md) | Observability and available usage metrics |
| [AGENTS.md](AGENTS.md) / [SKILL.md](SKILL.md) | Repository development instructions |
| [Master Plan](MASTER_PLAN.md) | Historical roadmap and design background |

The older phase documents describe the architecture as it evolved. For current operation, begin with this README and the AIPC 2.0 user guide, then inspect the actual installed engine and applicable Workspace governance.

---

AIPC 2.0 · Developed by K.TRITOD
