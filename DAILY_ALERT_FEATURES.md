# Daily Open PR Alerts — New Feature Summary

## Overview
Automated daily digest alerts that notify approvers about open PRs via:
- **Microsoft Teams** (via Incoming Webhook)
- **Email** (via Outlook SMTP)

---

## Features Added

### 1. **Build Daily Digest** (`build_daily_open_pr_digest`)
- Fetches all open PRs in a repository
- Generates formatted body for Teams (Markdown) and Email (Plain text)
- Includes per-PR details:
  - Title & author
  - Branch name & creation age
  - Pending reviewers (@mentions)
  - Pending review teams

### 2. **Send Daily Alert** (`send_daily_open_pr_alert`)
- **Teams Channel**: Posts colorful MessageCard via webhook
- **Email**: Resolves recipients from:
  - `OUTLOOK_REMINDER_TO` environment variable
  - `OUTLOOK_REVIEWER_EMAIL_MAP_JSON` (GitHub login → email mapping)
- Sends via SMTP (Office 365 default)

### 3. **Schedule Tracking** (`_daily_alert_due`)
- Checks elapsed time since last digest
- Prevents duplicate sends within 24-hour window
- Persisted in `monitor-state.json` via `last_daily_alert_utc`

### 4. **Continuous Monitor Integration**
- Automatically fires daily digest check at start of each monitor cycle
- Updates timestamp when digest is successfully sent
- Graceful fallback if Teams webhook or email is not configured

### 5. **One-Shot CLI Mode**
- New flag: `--daily-alert`
- Sends digest immediately and exits (non-monitor mode)

---

## Configuration

### Environment Variables Required

```bash
# Microsoft Teams
TEAMS_WEBHOOK_URL=https://outlook.webhook.office.com/webhookb2/...

# Outlook SMTP Settings
OUTLOOK_SMTP_HOST=smtp.office365.com       # Default: smtp.office365.com
OUTLOOK_SMTP_PORT=587                      # Default: 587
OUTLOOK_SMTP_USERNAME=your@company.com
OUTLOOK_SMTP_PASSWORD=your-app-password    # Use app-specific password for MFA accounts
OUTLOOK_EMAIL_FROM=your@company.com

# Default Recipients (comma-separated)
OUTLOOK_REMINDER_TO=approver1@co.com,approver2@co.com

# GitHub Login → Email Mapping (JSON)
OUTLOOK_REVIEWER_EMAIL_MAP_JSON='{"github_login":"email@co.com","bob":"bob@co.com"}'
```

### Local Settings (`.env` file)
Place these in `.env` file in the project root for convenience:
```env
GITHUB_OWNER=myorg
GITHUB_REPO=myrepo
GITHUB_TOKEN=ghp_xxxxx...

TEAMS_WEBHOOK_URL=https://outlook.webhook.office.com/webhookb2/...
OUTLOOK_SMTP_USERNAME=alerts@company.com
OUTLOOK_SMTP_PASSWORD=xxxx-xxxx-xxxx-xxxx
OUTLOOK_EMAIL_FROM=alerts@company.com
OUTLOOK_REMINDER_TO=team@company.com
OUTLOOK_REVIEWER_EMAIL_MAP_JSON='{"alice":"alice@co.com","bob":"bob@co.com"}'
```

---

## Usage Examples

### 1. **One-Shot Daily Digest (Immediate Send)**
```bash
python copilot_pr_comment_resolver.py \
  --owner myorg \
  --repo myrepo \
  --daily-alert
```

**Exit codes:**
- `0` = Successfully sent to at least one channel
- `1` = Failed to deliver to any channel (check webhook/SMTP settings)

### 2. **Continuous Monitor with Daily Digest (Every 24h)**
```bash
python copilot_pr_comment_resolver.py \
  --owner myorg \
  --repo myrepo \
  --monitor \
  --interval 300
```

Features:
- Polls GitHub every 300 seconds
- Sends daily digest automatically once per 24-hour window
- Includes Teams notifications for:
  - New PRs
  - New comments
  - Jenkins CI failures
  - Approver reminders (>24h age)

### 3. **QA Autopilot with Daily Digest**
```bash
python copilot_pr_comment_resolver.py \
  --owner myorg \
  --repo myrepo \
  --qa-autopilot
```

Includes:
- Daily digest alerts ✓
- Full AI code review
- Jenkins failure detection
- Approver notifications

---

## State Persistence

The monitor stores its state in `monitor-state.json`:
```json
{
  "reviewed_prs": [101, 102, 105],
  "alerted_prs": [101, 102],
  "last_daily_alert_utc": "2026-07-10T14:32:15Z",
  "reminded_email_prs": [101],
  "reminded_teams_prs": [101, 102]
}
```

- **`last_daily_alert_utc`** — ISO timestamp of last successful digest send
- Reset with `--reset-monitor-state` flag (clears all state)

---

## Sample Output

### Teams Notification
```
📋 Daily Open PR Digest — myorg/myrepo (3 open)

Generated: 2026-07-10 14:32 UTC
Total open PRs: 3

---
**PR #101:** [Add user authentication](https://github.com/...)
Author: @alice | Branch: `feature/auth` | Age: **42.5h**
Pending reviewers: @bob, @charlie
Pending teams: —

---
**PR #102:** [Fix data validation bug](https://github.com/...)
Author: @bob | Branch: `bugfix/validation` | Age: **18.2h**
Pending reviewers: @alice
Pending teams: @myorg/backend-reviewers

---
**PR #103:** [Update dependencies](https://github.com/...)
Author: @charlie | Branch: `chore/deps` | Age: **3.5h**
Pending reviewers: —
Pending teams: @myorg/devops
```

### Email Notification
```
Daily Open PR Digest — myorg/myrepo
Generated: 2026-07-10 14:32 UTC
Total open PRs: 3

------------------------------------------------------------
PR #101: Add user authentication
  URL       : https://github.com/myorg/myrepo/pull/101
  Author    : alice
  Branch    : feature/auth
  Age       : 42.5h
  Reviewers : bob, charlie
  Teams     : none

[More PRs...]

------------------------------------------------------------
This is an automated daily digest from copilot-pr-monitor.
```

---

## Error Handling

### No Teams Webhook Configured
```
[DailyAlert] Teams webhook not configured (TEAMS_WEBHOOK_URL); skipping.
```
→ Continues with email if configured

### No Email Recipients Resolved
```
[DailyAlert] No email recipients resolved (set OUTLOOK_REMINDER_TO 
or OUTLOOK_REVIEWER_EMAIL_MAP_JSON); skipping email.
```
→ Continues with Teams if configured

### Both Channels Failed
```
[DailyAlert] Digest could not be delivered to any channel.
Check Teams webhook and SMTP settings in .env.
```
→ Exit code 1 (not recorded in state)

---

## Best Practices

1. **Use App-Specific Passwords** for Outlook with MFA enabled
2. **Test Configuration** with `--daily-alert` before running in monitor mode
3. **Map All Reviewers** in `OUTLOOK_REVIEWER_EMAIL_MAP_JSON` for better email targeting
4. **Monitor Logs** for SMTP/Teams errors in stderr
5. **Rotate Credentials** regularly; store in `.env` (git-ignored)

---

## Implementation Details

| Component | Function | Status |
|-----------|----------|--------|
| Digest builder | `build_daily_open_pr_digest()` | ✅ Complete |
| Teams sender | `send_teams_notification()` | ✅ Existing |
| Email sender | `send_outlook_email_notification()` | ✅ Existing |
| Alert orchestrator | `send_daily_open_pr_alert()` | ✅ New |
| Time check | `_daily_alert_due()` | ✅ New |
| Monitor integration | `run_monitor()` | ✅ Updated |
| CLI flag | `--daily-alert` | ✅ New |
| State tracking | `MonitorState.last_daily_alert_utc` | ✅ New |

---

## Future Enhancements

- [ ] Configurable digest interval (e.g., weekly, bi-weekly)
- [ ] Separate digest recipients per team
- [ ] Include PR metrics (comments, commits, age distribution)
- [ ] Slack support (in addition to Teams)
- [ ] HTML email formatting with GitHub styling
