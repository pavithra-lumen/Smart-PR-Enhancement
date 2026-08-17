# Dataset Inventory - Copilot PR Helper

## 1. Dataset Overview

This project does not use a static ML training corpus stored in the repository.
It uses operational runtime data from GitHub, Jenkins, Azure OpenAI responses, Teams notifications, and locally generated report/state files.

### AI usage type
- Inference-only: Azure OpenAI is called at runtime to generate comment-resolution suggestions.
- No in-repo model training, fine-tuning, validation split, or test split datasets are maintained.

## 2. Data Sources and Characteristics

### A) GitHub API data (primary runtime source)
- Pull request metadata (id, title, author, branch, timestamps, URLs)
- Review comments (inline comments: file path, line, body, author, thread context)
- Issue comments (general PR comments)
- Requested reviewers / teams
- CI check-run status and conclusions
- PR file list and file contents (for context snippets)
- Branches, commits, merged/open PR summary

### B) Jenkins CI data (optional)
- Console logs from PR build jobs
- Parsed failure hits, line numbers, categorized failure kinds

### C) Azure OpenAI data (inference input/output)
- Prompt text built from PR comments, code snippets, and review context
- Assistant completions used to generate remediation plans and suggested replies

### D) Teams webhook payloads (outbound notifications)
- Notification cards with PR metadata, CI status, and links

### E) Storage and local files
- Azure Table Storage run records (in Azure Function mode)
- Local markdown reports (resolution and monitor reports)
- Local monitoring state file: monitor-state.json

### F) Synthetic data (test mode)
- Built-in dummy comments for dry-run/testing mode

## 3. Training, Testing, Validation Datasets

- Training dataset: Not used
- Testing dataset (ML evaluation): Not used
- Validation dataset (ML evaluation): Not used

Notes:
- Project testing here refers to software behavior and CI checks, not ML model training/validation datasets.

## 4. Data Attributes and Schemas

## 4.1 Core normalized comment record

Used internally by the resolver.

| Attribute | Type | Description |
|---|---|---|
| source | string | Comment source: review or issue |
| id | integer | GitHub comment ID |
| author | string | GitHub login |
| body | string | Comment body text |
| path | string | File path, or (general) |
| line | integer/null | File line number for inline comments |
| url | string | Comment URL |
| created_at | string (ISO-8601) | Creation timestamp |

Example schema (JSON):

```json
{
  "source": "review",
  "id": 123456789,
  "author": "github-copilot[bot]",
  "body": "Potential null dereference...",
  "path": "src/module/file.py",
  "line": 42,
  "url": "https://github.com/org/repo/pull/123#discussion_r...",
  "created_at": "2026-06-08T10:15:30Z"
}
```

## 4.2 Jenkins failure hit schema

| Attribute | Type | Description |
|---|---|---|
| line_no | integer | 1-based line in console log |
| kind | string | Failure category (BUILD_FAILURE, TEST_FAILURE, etc.) |
| headline | string | Triggering log line |
| context | array[string] | Nearby numbered log lines |

## 4.3 Monitor state schema (local file)

| Attribute | Type | Description |
|---|---|---|
| reviewed_prs | array[integer] | PRs fully reviewed |
| alerted_prs | array[integer] | PRs with approver alerts sent |
| processed_comments | object | Map of PR to processed comment IDs |
| reported_failures | object | Map of PR to reported CI check names |

## 4.4 Azure Table Storage entity (function mode)

Representative fields (actual entity may include additional metadata):

| Attribute | Type | Description |
|---|---|---|
| PartitionKey | string | Logical partition (for example repo or date bucket) |
| RowKey | string | Unique event/run key |
| owner | string | GitHub owner/org |
| repo | string | Repository name |
| pr_number | integer | Pull request number |
| action | string | Triggering webhook action |
| processed_at | string | Processing timestamp |
| ci_status | string | CI summary |
| comments_count | integer | Number of comments processed |
| ai_results_count | integer | Number of AI outputs generated |

## 5. Data Flow

```mermaid
flowchart LR
    A[GitHub PR Event or CLI Trigger] --> B[Data Collection Layer]
    B --> B1[GitHub REST/GraphQL: PR metadata + comments + checks + files]
    B --> B2[Jenkins Console API optional]

    B1 --> C[Processing Layer]
    B2 --> C

    C --> C1[Normalize comment objects]
    C --> C2[Filter Copilot or all reviewers]
    C --> C3[Optional code snippet retrieval]
    C --> C4[Prompt builder]

    C4 --> D[Azure OpenAI Inference]
    D --> E[Resolution output + suggested replies]

    E --> F[Outputs]
    F --> F1[Markdown reports local]
    F --> F2[GitHub comment replies + thread resolution optional]
    F --> F3[Teams notification optional]
    F --> F4[Azure Table Storage run record optional]

    F --> G[Viewer Dashboard]
```

## 6. Data Collection, Processing, Storage, Utilization

### Collection
- Pull-based via GitHub API endpoints and optional Jenkins API.
- Event-based via GitHub webhook in Azure Function deployment.

### Processing
- Text normalization and comment consolidation.
- Classification/filtering (Copilot-authored comments or all).
- CI failure extraction from logs using regex patterns.
- Prompt construction for AI resolution generation.

### Storage
- Local: markdown reports and monitor-state.json.
- Cloud (optional): Azure Table Storage run records.
- No vector database or relational OLTP database used by default.

### Utilization
- Human-readable PR remediation reports.
- Automated PR replies and optional review-thread resolution.
- Operational alerts for approvers and teams.

## 7. Data Generation and Management

### Data generation methods
- GitHub and Jenkins generate source operational data.
- The tool generates derived artifacts:
  - AI-generated remediation text
  - Aggregated markdown reports
  - State and telemetry-style run records

### Management controls
- Environment-variable-based secrets (GitHub token, Azure OpenAI key, Jenkins credentials, Teams webhook URL).
- Optional webhook signature validation for GitHub webhook requests in Azure Function mode.
- Scope-limited API token usage is recommended.
- State persistence for idempotent monitoring (avoid duplicate processing).

### Quality and reliability practices
- Structured dataclasses for comment and failure records.
- Error handling around API/network failures.
- Optional no-AI and dummy modes for safe local testing.

## 8. Security and Monitoring Points

Critical monitoring points:
- API rate limits and HTTP errors (GitHub/Jenkins/Azure OpenAI)
- Prompt/response failure handling
- Duplicate event suppression via monitor-state.json
- Webhook signature validation failures

Recommended security posture:
- Keep secrets out of committed files.
- Rotate API keys/tokens periodically.
- Restrict token scopes to minimum required permissions.

## 9. Attachment

This file can be attached as dataset documentation for governance/compliance reviews.
