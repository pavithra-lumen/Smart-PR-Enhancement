# GitHub PR Copilot Helper - Detailed Architecture Diagram

## 1) System Context and Container View

```mermaid
flowchart LR
  %% External actors
  GH[(GitHub Cloud\nPR APIs + Webhooks)]
  JN[(Jenkins)]
  AOAI[(Azure OpenAI)]
  TM[(Microsoft Teams)]
  SMTP[(SMTP / Outlook)]
  ATS[(Azure Table Storage)]

  %% Runtime boundary: local workstation
  subgraph LOCAL[Developer Workstation Runtime Boundary]
    RS[run-resolver.ps1\nPowerShell operator launcher]
    CLI[copilot_pr_comment_resolver.py\nPrimary orchestration engine]
    VW[viewer.py\nLocal HTTP dashboard + action router]
    AUD[(audit/action-log.jsonl\naudit/autofix-audit.jsonl)]
    REP[(copilot-pr-resolution-*.md\nResolution reports)]
    UI[(pr-ui-state.json\nUI state cache)]
  end

  %% Runtime boundary: Azure hosted webhook
  subgraph AZFUNC[Azure Function Runtime Boundary]
    AF[azure_function/function_app.py\nWebhook handler and event orchestrator]
  end

  %% Ingress
  GH -->|REST over HTTPS\nPR metadata, files, review comments| CLI
  GH -->|REST over HTTPS\nDashboard-triggered actions| VW
  GH -->|Webhook POST + HMAC signature| AF

  %% Internal orchestration
  RS --> CLI
  VW -->|subprocess execution| CLI
  CLI -->|Local report generation| REP
  CLI -->|Audit append| AUD
  VW -->|state snapshots| UI

  %% AI inference + CI telemetry
  CLI -->|Prompt payloads over HTTPS| AOAI
  AF -->|Prompt payloads over HTTPS| AOAI
  CLI -->|Build log/health retrieval| JN
  AF -->|check-runs lookup| GH

  %% Output actions
  CLI -->|Issue comments / thread resolutions| GH
  AF -->|Approver alert comments| GH
  CLI -->|Reminder notifications| TM
  CLI -->|Email reminders| SMTP
  AF -->|Incident/summary notifications| TM

  %% Persistence
  AF -->|Upsert run entity| ATS
```

## 2) Primary Data Flow (Control Plane + Data Plane)

```mermaid
sequenceDiagram
  autonumber
  participant Actor as Operator / Event Source
  participant Viewer as viewer.py
  participant Resolver as copilot_pr_comment_resolver.py
  participant GitHub as GitHub API
  participant AI as Azure OpenAI
  participant CI as Jenkins or Check Runs
  participant Store as Local Audit + Reports

  Actor->>Viewer: Trigger analyze/resolve action
  Viewer->>Resolver: Spawn command with safe mode flags
  Resolver->>GitHub: Fetch PR files, review comments, issue comments
  Resolver->>CI: Fetch CI state and failure telemetry
  Resolver->>Resolver: Normalize + classify + de-duplicate comments
  Resolver->>AI: Submit bounded prompt context for suggested fix strategy
  AI-->>Resolver: Structured remediation guidance
  Resolver->>Resolver: Apply governance policy (approval gates, risk scope)
  Resolver->>GitHub: Optional write actions (reply/resolve/reopen)
  Resolver->>Store: Persist markdown report and JSONL audit trail
  Resolver-->>Viewer: Exit status + summary
  Viewer-->>Actor: Render action result and report links
```

## 3) Component Responsibilities (Technical)

1. Ingress and Aggregation Layer
- The resolver ingests PR delta context (file list, hunks, ownership impact) plus review thread bodies.
- The Azure Function receives asynchronous webhook events and translates them into idempotent processing units.
- The viewer acts as a thin control-plane facade that invokes resolver workflows and exposes operational UX.

2. Analysis and Decision Layer
- Comment normalization converts heterogeneous GitHub payloads into typed records for deterministic scoring.
- Heuristics identify duplicate comments, conflicting feedback, and risk categories (security/perf/refactor/tests).
- Governance checks enforce explicit approval before write-path side effects are executed.

3. Inference Layer
- Azure OpenAI is used in inference-only mode for remediation guidance generation.
- Prompt construction is bounded and contextualized by location (path/line), comment intent, and repository policy text.
- Model output is post-processed into structured sections for operator readability and predictable downstream use.

4. Execution and Notification Layer
- Optional write-path actions include posting PR replies and resolving review threads under policy controls.
- Notification fan-out supports Teams and SMTP-based email reminders for aging/pending reviews.
- CI signal integration includes check-run state and Jenkins failure extraction to enrich root-cause context.

5. Persistence and Recovery Layer
- Local markdown reports provide immutable run artifacts for review and sign-off.
- JSONL audit logs track action batches, supporting rollback and forensic traceability.
- Azure Table Storage captures cloud webhook run records for centralized observability in hosted mode.

## 4) Security and Reliability Characteristics

- Trust boundary enforcement: Webhook requests are validated using HMAC-SHA256 signature verification when configured.
- Secret isolation: Tokens and API keys are sourced from environment variables and not hard-coded.
- Least-privilege execution: The system separates recommendation generation from privileged write operations.
- Failure containment: External calls are wrapped with error handling and degraded-mode fallbacks to avoid total pipeline failure.
- Auditability: All mutation-capable actions are serialized into audit trails for traceability and rollback.
- Idempotent event posture: Webhook processing and run records are compatible with retry-safe operation patterns.

## 5) Deployment Topology Options

1. Local interactive topology
- Entry points: run-resolver.ps1, viewer.py, direct CLI execution.
- Persistence: local report files + JSONL audit logs.
- Best for: operator-driven triage and iterative PR assistance.

2. Event-driven cloud topology
- Entry point: Azure Function webhook receiver.
- Persistence: Azure Table Storage + GitHub comments as source-of-truth outcomes.
- Best for: autonomous PR governance and near-real-time reviewer alerting.

## 6) Suggested Diagram Reading Order

1. Start from GitHub ingress edges to understand trigger sources (pull vs push-style events).
2. Follow orchestration transitions into analysis/inference boundaries.
3. Validate the distinction between recommendation path and mutation path.
4. Confirm persistence surfaces for compliance and incident reconstruction.
