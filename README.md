# GitHub PR Copilot Comment Resolver Helper

> [!IMPORTANT]
> **Azure deployment:** The hosted webhook runtime is deployed as an **Azure Function**. Secrets are stored in **Azure Key Vault** and accessed through the Function App's managed identity. Do not commit tokens, API keys, webhook secrets, or connection strings to this repository.

<p align="center">
  <strong>AI-assisted pull-request review resolution with governance, CI insight, and auditability</strong><br>
  <a href="#architecture-diagram">Architecture</a> ·
  <a href="#process-flow">Process flow</a> ·
  <a href="#utility-screenshot">Screenshot</a> ·
  <a href="#setup">Setup</a>
</p>

## Read Before Running
Before running this project, read [00-READ-FIRST-DEMO-WALKTHROUGH.md](00-READ-FIRST-DEMO-WALKTHROUGH.md).
Also read [run-resolver.ps1](run-resolver.ps1) to understand the pre-checks and required inputs.

This tool fetches PR comments and creates a structured, safety-first resolution report.

## What it does
- Analyzes PR file changes (added/removed/modified lines, impacted modules, dependency/test impact, risk)
- Fetches all PR review comments and issue comments (Copilot + human reviewers)
- Categorizes comments into bug/security/performance/refactor/quality/tests/docs/naming
- Detects duplicate/similar comments and conflicting review feedback
- Generates a markdown resolution report with:
  - Intelligent comment summary and risk level
  - Suggested code changes and expected impact
  - Per-comment AI fix guidance and reply draft
  - Validation section and unresolved/manual follow-up items
- Enforces mandatory confirmation before any auto-resolution actions
- Maintains audit trail and supports rollback of auto-posted replies/thread resolutions

## Requirements
- Python 3.9+
- GitHub token with repo access

## Architecture Diagram

The platform has two runtime boundaries: the local operator experience and the Azure-hosted, event-driven webhook path. Azure Key Vault is the secret boundary for the cloud deployment; Azure OpenAI is used for bounded inference, while GitHub remains the source of truth for pull-request outcomes.

```mermaid
%%{init: {'theme': 'base', 'themeVariables': {
  'primaryColor': '#dbeafe', 'primaryTextColor': '#0f172a', 'primaryBorderColor': '#2563eb',
  'lineColor': '#64748b', 'secondaryColor': '#dcfce7', 'tertiaryColor': '#fef3c7',
  'fontFamily': 'Segoe UI, sans-serif'
}}}%%
flowchart LR
  DEV([Developer / Reviewer]):::actor
  GH[(GitHub Cloud<br/>PRs, comments, webhooks)]:::external
  JN[(Jenkins / Check Runs)]:::external
  AOAI[(Azure OpenAI)]:::ai
  KV[(Azure Key Vault<br/>Secrets)]:::secure
  TEAMS[(Teams / Outlook)]:::notify
  TABLE[(Azure Table Storage)]:::data

  subgraph LOCAL[Operator workstation]
    UI[viewer.py<br/>Dashboard]:::local
    CLI[copilot_pr_comment_resolver.py<br/>Analysis + action engine]:::local
    AUD[(Reports + JSONL audit)]:::data
  end

  subgraph AZURE[Azure cloud]
    FUNC[Azure Function<br/>Webhook orchestrator]:::azure
    MI[Managed identity]:::secure
  end

  DEV --> UI
  DEV --> GH
  UI --> CLI
  GH -->|REST| CLI
  GH -->|Webhook POST| FUNC
  CLI -->|HTTPS inference| AOAI
  FUNC -->|HTTPS inference| AOAI
  CLI --> JN
  FUNC --> GH
  CLI --> GH
  CLI --> AUD
  FUNC --> TABLE
  FUNC --> TEAMS
  MI --> KV
  FUNC -. reads secrets through .-> MI

  classDef actor fill:#fef3c7,stroke:#d97706,color:#78350f,stroke-width:2px;
  classDef external fill:#e0f2fe,stroke:#0284c7,color:#0c4a6e,stroke-width:2px;
  classDef local fill:#ede9fe,stroke:#7c3aed,color:#3b0764,stroke-width:2px;
  classDef azure fill:#dcfce7,stroke:#16a34a,color:#14532d,stroke-width:2px;
  classDef ai fill:#fce7f3,stroke:#db2777,color:#831843,stroke-width:2px;
  classDef secure fill:#fee2e2,stroke:#dc2626,color:#7f1d1d,stroke-width:2px;
  classDef data fill:#f1f5f9,stroke:#475569,color:#1e293b,stroke-width:2px;
  classDef notify fill:#ffedd5,stroke:#ea580c,color:#7c2d12,stroke-width:2px;
```

### How to read this diagram

1. **Start at the edges.** GitHub is the source of PR metadata, changed files, review comments, and webhook events. A developer can also start a run from the local dashboard.
2. **Follow the solid arrows.** They show the normal request path: dashboard or webhook ingress, context collection, analysis, AI guidance, and optional GitHub actions.
3. **Keep the boundaries distinct.** `LOCAL` is the operator-controlled dashboard and CLI. `AZURE` is the hosted Function runtime for asynchronous webhook processing.
4. **Read the security path separately.** The Function's managed identity reads secrets from Azure Key Vault; secrets do not travel through source code or README configuration.
5. **Finish at the outcomes.** Reports and audit logs support review and rollback, Azure Table Storage records hosted runs, and Teams/Outlook provide operational notifications.

## Process Flow

```mermaid
%%{init: {'theme': 'base', 'themeVariables': {
  'primaryColor': '#dbeafe', 'primaryBorderColor': '#2563eb', 'lineColor': '#64748b',
  'fontFamily': 'Segoe UI, sans-serif', 'actorBkg': '#fef3c7', 'actorBorder': '#d97706',
  'signalColor': '#16a34a', 'signalTextColor': '#14532d'
}}}%%
sequenceDiagram
  autonumber
  actor User as Developer / Reviewer
  participant GitHub as GitHub
  participant Entry as Dashboard or Azure Function
  participant Resolver as Resolver engine
  participant CI as Jenkins / Checks
  participant AI as Azure OpenAI
  participant Vault as Azure Key Vault
  participant Store as Reports / Audit / Table Storage

  User->>Entry: Start analysis or PR event arrives
  Entry->>Vault: Resolve runtime secrets via managed identity
  Entry->>Resolver: Start governed workflow
  Resolver->>GitHub: Fetch PR files, diffs, and comments
  Resolver->>CI: Collect build and check-run signals
  Resolver->>Resolver: Normalize, classify, score risk, de-duplicate
  Resolver->>AI: Send bounded code context and review intent
  AI-->>Resolver: Return remediation guidance
  Resolver->>Resolver: Apply approval and code-fix policy
  alt Approved write action
    Resolver->>GitHub: Reply, resolve thread, or update branch
  else Recommendation only
    Resolver-->>Entry: No remote mutation
  end
  Resolver->>Store: Write report, audit trail, and hosted run record
  Entry-->>User: Render result and follow-up actions
```

## Utility Screenshot

The utility is available from the local dashboard at **[http://localhost:8080](http://localhost:8080)**. The dashboard provides report filtering, PR resolution history, Jenkins scan visibility, live refresh, and the Azure OpenAI assistant panel.

![PR Copilot Helper dashboard preview](docs/dashboard-screenshot.svg)

> [!NOTE]
> This repository-local preview reflects the live utility layout. Open **[http://localhost:8080](http://localhost:8080)** for the interactive dashboard and replace the SVG with the supplied PNG screenshot when that attachment is available.

## Azure Deployment and Secret Management

- **Azure Function:** hosts `azure_function/function_app.py` and receives signed GitHub webhook events.
- **Managed identity:** authenticates the Function App to Azure Key Vault without embedding credentials.
- **Azure Key Vault:** stores GitHub, Azure OpenAI, Teams, SMTP, and storage secrets. Use Key Vault references or runtime secret resolution in Function App settings.
- **Azure Table Storage:** stores hosted run metadata for centralized operational history.
- **Local development:** use `local.settings.json` or environment variables only; keep local secret files out of source control.

The local dashboard remains useful for operator-driven analysis, while the Azure Function provides the cloud event path. Both paths use the same resolver and governance controls.

## Setup
1. Create token and set environment variable:
   - PowerShell:
     - `$env:GITHUB_TOKEN = "<your_token>"`
2. Run:
   - `python copilot_pr_comment_resolver.py --owner <org_or_user> --repo <repo> --pr <number>`

## One-click PowerShell runner
Use the interactive runner to avoid typing full command arguments every time.

1. Start in this folder:
  - `cd C:\Users\ac90204\github-pr-copilot-helper`
2. Run interactive mode:
  - `./run-resolver.ps1`
3. Or run with arguments:
  - `./run-resolver.ps1 -Owner <org_or_user> -Repo <repo> -Pr <number>`

Optional flags:
- `-IncludeNonCopilot`
- `-Output <custom_report_name.md>`
- `-TokenEnv <ENV_VAR_NAME>`

## Optional flags
- `--token-env <ENV_VAR_NAME>`: use custom token env var name
- `--include-non-copilot`: include all comments, not only Copilot-authored
- `--output <file>`: custom output markdown path
- `--confirm-resolve ask|yes|no`: confirmation policy for auto-resolution actions (default: ask)
- `--recommendation-only`: force report-only mode; no GitHub write actions
- `--run-validations`: run local validations before finalizing report
- `--validation-commands "<cmd1>" "<cmd2>" ...`: custom validation commands
- `--rollback-batch-id <batch-id>`: undo a previous auto-resolution batch from audit log
- `--comment-control ask|safe|all`: comment-wise action policy after approval
- `--resolve-all-safe`: one-click resolve all safe comments
- `--code-fix-control ask|all|selected|skip`: code-change apply strategy with diff preview

## Viewer speed mode
The web viewer uses a fast analysis mode by default to reduce waiting time for PR actions.

- `VIEWER_FAST_MODE=true` (default): analyze action runs in lightweight mode (`--no-ai`) and uses a shorter timeout.
- `VIEWER_FAST_MODE=false`: analyze action enables deeper context/AI processing, which is slower but richer.

Set it in your shell before starting the viewer:

- PowerShell: `$env:VIEWER_FAST_MODE = "true"`

### Auto-fix speed and quality
Auto-fix is optimized to be non-interactive and reliable on PR actions.

- `VIEWER_FAST_AUTOFIX_MODE=true` (default): fast PR-side auto-fix with bounded runtime.
- `VIEWER_AUTOFIX_MODE=safe` (default): apply only safe/high-confidence comment resolutions.
- `VIEWER_AUTOFIX_MODE=aggressive`: broader coverage (can be slower/riskier).
- `VIEWER_FAST_AUTOFIX_NO_AI=false` (default): keep AI quality.
  Set to `true` only if you need the fastest possible static replies.

## Monitor reminders for aging PRs
The monitor can now send reminders for PRs older than 24 hours when reviewers are still pending.

- Teams reminder: sent once per PR (if webhook is configured)
- Outlook email reminder: sent once per PR (if SMTP + recipients are configured)

Set these environment variables before running monitor mode:

- `TEAMS_WEBHOOK_URL`: Teams Incoming Webhook URL
- `OUTLOOK_SMTP_HOST`: SMTP host (default: `smtp.office365.com`)
- `OUTLOOK_SMTP_PORT`: SMTP port (default: `587`)
- `OUTLOOK_SMTP_USERNAME`: SMTP username
- `OUTLOOK_SMTP_PASSWORD`: SMTP password
- `OUTLOOK_EMAIL_FROM`: optional sender address (defaults to SMTP username)
- `OUTLOOK_REMINDER_TO`: comma-separated default email recipients
- `OUTLOOK_REVIEWER_EMAIL_MAP_JSON`: optional JSON map of GitHub reviewer login to email
  - Example: `{"alice":"alice@contoso.com","bob":"bob@contoso.com"}`

## Output
A markdown report file is created in the current directory, for example:
- `copilot-pr-resolution-123.md`

## Typical workflow
1. Generate report (analysis-first, no code/action changes by default)
2. Review summary: resolvable vs manual, duplicates/conflicts, risk
3. Confirm prompt appears before any auto-resolution actions
4. If approved, tool posts AI replies/resolves threads and records audit batch
5. Run validations (optional), inspect report, and rollback if needed

## Code Fix Preview + Apply Controls
- When `--apply-pr-fixes` is enabled, the tool now shows a proposed diff preview before writing PR branch updates.
- You can choose one of three options before applying fixes:
  - Apply all changes
  - Apply selected changes
  - Skip
- Commit message format for AI-applied fixes:
  - `Auto-resolved PR comment: <short description>`

## Mandatory confirmation behavior
When auto-resolution actions are requested, the tool asks:

`Review comments detected. Do you want the tool to auto-resolve applicable comments?`

- `Yes` -> applies approved remote actions (reply/resolve), logs batch
- `No` -> recommendation-only mode, no write actions

## Revert AI Changes
- Every AI-applied batch now tracks:
  - Posted AI replies
  - Resolved review threads
  - PR branch code updates (with rollback content)
- Revert command:
  - `python copilot_pr_comment_resolver.py --rollback-batch-id <batch-id>`
- On revert, the tool restores original file content and posts this PR comment:
  - `Reverted AI-applied changes as per user request.`

## Comment-wise controls
- `--comment-control ask`: prompt for each comment (Yes/No/Skip)
- `--comment-control safe`: auto-resolve only safe comments (high confidence, low/medium risk, non-conflicting)
- `--comment-control all`: resolve all resolvable comments
