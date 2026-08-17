"""
Azure Function — GitHub PR Webhook Handler
===========================================
Receives GitHub `pull_request` webhook events and automatically:
  1. Validates HMAC-SHA256 webhook signature
  2. Fetches PR details + comments
  3. Generates AI resolutions via Azure OpenAI
  4. Checks Jenkins / GitHub Actions CI status
  5. Posts an approver alert comment on GitHub
  6. Sends a Teams notification
  7. Stores the run record in Azure Table Storage

Deployment:
  az functionapp create ...
  func azure functionapp publish <app-name>

GitHub webhook settings:
  Payload URL  : https://<app>.azurewebsites.net/api/pr-webhook?code=<funcKey>
  Content type : application/json
  Events       : Pull requests
  Secret       : same value as GITHUB_WEBHOOK_SECRET app setting
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import azure.functions as func

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logger = logging.getLogger("pr_webhook")

# ---------------------------------------------------------------------------
# Azure Function app (v2 programming model)
# ---------------------------------------------------------------------------
app = func.FunctionApp(http_auth_level=func.AuthLevel.FUNCTION)


# ---------------------------------------------------------------------------
# Config helpers
# ---------------------------------------------------------------------------
def _cfg(key: str, default: str = "") -> str:
    """Read an Application Setting / environment variable."""
    return os.getenv(key, default).strip()


def _reviewer_teams_map() -> Dict[str, str]:
    """Return GitHub-login -> Teams-user-id mapping from JSON config."""
    raw = _cfg("REVIEWER_TEAMS_MAP_JSON", "{}")
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            return {}
        out: Dict[str, str] = {}
        for k, v in data.items():
            if isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip():
                out[k.strip().lower()] = v.strip()
        return out
    except json.JSONDecodeError:
        logger.warning("Invalid REVIEWER_TEAMS_MAP_JSON; expected JSON object.")
        return {}


def _map_reviewers_to_teams_ids(reviewers: List[str], mapping: Dict[str, str]) -> Dict[str, str]:
    """Map GitHub reviewer logins to Teams user IDs using configured mapping."""
    linked: Dict[str, str] = {}
    for reviewer in reviewers:
        if not reviewer:
            continue
        team_id = mapping.get(reviewer.lower())
        if team_id:
            linked[reviewer] = team_id
    return linked


# ---------------------------------------------------------------------------
# GitHub webhook signature validation
# ---------------------------------------------------------------------------
def _verify_signature(body: bytes, header_sig: str, secret: str) -> bool:
    """
    Return True only when the HMAC-SHA256 of *body* matches *header_sig*.
    If no secret is configured, the check is skipped (logs a warning).
    """
    if not secret:
        logger.warning("GITHUB_WEBHOOK_SECRET is not set — signature check skipped.")
        return True
    if not header_sig or not header_sig.startswith("sha256="):
        return False
    mac = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest("sha256=" + mac, header_sig)


# ---------------------------------------------------------------------------
# GitHub API helpers (stdlib only — no extra pip deps for GitHub calls)
# ---------------------------------------------------------------------------
def _gh_get(url: str, token: str) -> Any:
    req = urllib.request.Request(url)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read())


def _gh_post(url: str, body: dict, token: str) -> bool:
    payload = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=payload, method="POST")
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Content-Type", "application/json")
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status in (200, 201)
    except urllib.error.HTTPError as exc:
        logger.warning("GitHub POST failed %d: %s", exc.code, url)
        return False


def _paged_gh_get(base_url: str, token: str, per_page: int = 100) -> List[Dict]:
    items: List[Dict] = []
    page = 1
    while True:
        sep = "&" if "?" in base_url else "?"
        try:
            batch = _gh_get(f"{base_url}{sep}per_page={per_page}&page={page}", token)
        except Exception:
            break
        if not isinstance(batch, list) or not batch:
            break
        items.extend(batch)
        if len(batch) < per_page:
            break
        page += 1
    return items


def _fetch_pr_comments(owner: str, repo: str, pr: int, token: str) -> List[Dict]:
    """Return all review + issue comments for a PR."""
    results: List[Dict] = []
    for base in (
        f"https://api.github.com/repos/{owner}/{repo}/pulls/{pr}/comments",
        f"https://api.github.com/repos/{owner}/{repo}/issues/{pr}/comments",
    ):
        results.extend(_paged_gh_get(base, token))
    return results


def _fetch_ci_status(owner: str, repo: str, sha: str, token: str) -> str:
    """Return a human-readable CI status string for *sha*."""
    try:
        url  = f"https://api.github.com/repos/{owner}/{repo}/commits/{sha}/check-runs"
        data = _gh_get(url, token)
        runs = data.get("check_runs", []) if isinstance(data, dict) else []
        failed  = [r for r in runs if r.get("conclusion") in
                   ("failure", "timed_out", "cancelled", "action_required")]
        passed  = [r for r in runs if r.get("conclusion") == "success"]
        pending = [r for r in runs if r.get("status") in ("queued", "in_progress")]
        if not runs:
            return "no_checks"
        if failed:
            names = ", ".join(r.get("name", "?") for r in failed[:3])
            return f"{len(failed)} failed ({names})"
        if pending:
            return f"in_progress ({len(pending)} running)"
        return f"all_passed ({len(passed)})"
    except Exception as exc:
        logger.warning("CI check-run fetch failed: %s", exc)
        return "fetch_error"


# ---------------------------------------------------------------------------
# Azure OpenAI helper
# ---------------------------------------------------------------------------
def _call_openai(prompt: str) -> str:
    endpoint    = _cfg("AZURE_OPENAI_ENDPOINT")
    deployment  = _cfg("AZURE_OPENAI_DEPLOYMENT", "gpt-4o-mini")
    api_version = _cfg("AZURE_OPENAI_API_VERSION", "2024-12-01-preview")
    api_key     = _cfg("AZURE_OPENAI_API_KEY")
    if not endpoint or not api_key:
        return ""
    url = (
        f"{endpoint.rstrip('/')}/openai/deployments/{deployment}"
        f"/chat/completions?api-version={api_version}"
    )
    payload = json.dumps({
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": 500,
        "temperature": 0.2,
    }).encode("utf-8")
    req = urllib.request.Request(url, data=payload, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("api-key", api_key)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read())
            return data["choices"][0]["message"]["content"].strip()
    except Exception as exc:
        logger.warning("OpenAI call failed: %s", exc)
        return ""


# ---------------------------------------------------------------------------
# Teams notification  (Incoming Webhook / MessageCard)
# ---------------------------------------------------------------------------
def _send_teams(webhook_url: str, title: str, text: str, color: str = "0076D7") -> None:
    if not webhook_url:
        return
    card = {
        "@type":    "MessageCard",
        "@context": "http://schema.org/extensions",
        "themeColor": color,
        "summary":  title,
        "sections": [
            {"activityTitle": title, "activityText": text, "markdown": True}
        ],
    }
    req = urllib.request.Request(
        webhook_url, data=json.dumps(card).encode("utf-8"), method="POST"
    )
    req.add_header("Content-Type", "application/json")
    try:
        urllib.request.urlopen(req, timeout=10)
    except Exception as exc:
        logger.warning("Teams notification failed: %s", exc)


# ---------------------------------------------------------------------------
# Azure Table Storage — persist run records
# ---------------------------------------------------------------------------
def _save_run_record(entity: Dict[str, Any]) -> None:
    """
    Upsert a run record into Azure Table Storage.
    Requires:  azure-data-tables (listed in requirements.txt)
    Settings:  STORAGE_CONNECTION_STRING, STORAGE_TABLE_NAME (default: PrMonitorRuns)
    """
    conn_str   = _cfg("STORAGE_CONNECTION_STRING")
    table_name = _cfg("STORAGE_TABLE_NAME", "PrMonitorRuns")
    if not conn_str:
        logger.info("STORAGE_CONNECTION_STRING not configured — skipping table write.")
        return
    try:
        from azure.data.tables import TableServiceClient  # type: ignore
        svc = TableServiceClient.from_connection_string(conn_str)
        tbl = svc.get_table_client(table_name)
        tbl.create_table_if_not_exists()
        tbl.upsert_entity(entity)
        logger.info("Run record saved: %s / %s", entity["PartitionKey"], entity["RowKey"])
    except Exception as exc:
        logger.warning("Table Storage write failed: %s", exc)


# ---------------------------------------------------------------------------
# QA detection helper
# ---------------------------------------------------------------------------
_QA_KW = (
    "qa", "test", "automation", "selenium", "playwright", "cypress",
    "pytest", "regression", "smoke", "e2e", "testng", "robot", "functional",
)


def _is_qa_pr(pr_data: Dict[str, Any]) -> bool:
    text = " ".join([
        (pr_data.get("title") or "").lower(),
        ((pr_data.get("head") or {}).get("ref") or "").lower(),
        (pr_data.get("body") or "").lower(),
    ])
    return any(kw in text for kw in _QA_KW)


# ---------------------------------------------------------------------------
# Core PR processing logic
# ---------------------------------------------------------------------------
def _process_pr_event(payload: Dict[str, Any]) -> Dict[str, Any]:
    """
    Process a `pull_request` webhook payload end-to-end.
    Returns a summary dict that is sent back as the HTTP response body.
    """
    token     = _cfg("GITHUB_TOKEN")
    teams_wh  = _cfg("TEAMS_WEBHOOK_URL")

    action    = str(payload.get("action", ""))
    pr_data   = payload.get("pull_request") or {}
    repo_data = payload.get("repository") or {}

    owner      = str((repo_data.get("owner") or {}).get("login", ""))
    repo       = str(repo_data.get("name", ""))
    pr_num     = int(pr_data.get("number", 0))
    pr_title   = str(pr_data.get("title") or "(no title)")
    pr_url     = str(pr_data.get("html_url") or "")
    pr_author  = str((pr_data.get("user") or {}).get("login", "unknown"))
    head_sha   = str((pr_data.get("head") or {}).get("sha", ""))
    head_branch = str((pr_data.get("head") or {}).get("ref", "unknown"))
    reviewers = [u.get("login", "") for u in (pr_data.get("requested_reviewers") or [])]
    reviewer_map = _reviewer_teams_map()
    mapped_reviewers = _map_reviewers_to_teams_ids(reviewers, reviewer_map)

    logger.info("Processing %s/%s PR #%d action=%s", owner, repo, pr_num, action)

    if not token or not owner or not repo or not pr_num:
        return {"status": "skipped", "reason": "missing token, owner, repo, or pr_num"}

    # ── 1. Fetch comments ──────────────────────────────────────────────────
    comments = _fetch_pr_comments(owner, repo, pr_num, token)
    logger.info("Fetched %d comment(s) for PR #%d.", len(comments), pr_num)

    # ── 2. AI resolutions (cap at 25 per invocation to stay within timeout) ─
    ai_results: List[Dict] = []
    for c in comments[:25]:
        body   = str(c.get("body") or "").strip()
        author = str((c.get("user") or {}).get("login", ""))
        path   = str(c.get("path") or "(general)")
        line   = c.get("line")
        if not body:
            continue
        loc    = f"{path} line {line}" if line else path
        prompt = (
            f"Senior engineer reviewing a GitHub PR comment.\n"
            f"Author: {author}  Location: {loc}\nComment: {body}\n\n"
            f"Respond with:\n"
            f"**Root cause:** (1 sentence)\n"
            f"**Minimal fix:** (bullets)\n"
            f"**Suggested PR reply:** (1 sentence)\n"
            f"Be concise."
        )
        ai_text = _call_openai(prompt)
        if ai_text:
            ai_results.append({
                "comment_id": c.get("id"),
                "author":     author,
                "path":       path,
                "ai":         ai_text,
            })

    # ── 3. CI / Jenkins status via GitHub check-runs ───────────────────────
    ci_status = _fetch_ci_status(owner, repo, head_sha, token) if head_sha else "no_sha"

    # ── 4. QA detection ───────────────────────────────────────────────────
    is_qa = _is_qa_pr(pr_data)

    # ── 5. Version detection ──────────────────────────────────────────────
    version_str = ""
    _version_files = [
        ("pom.xml",      "xml"),
        ("package.json", "json"),
        ("build.gradle", "regex"),
        ("setup.py",     "regex"),
        ("VERSION",      "raw"),
    ]
    import base64
    import re as _re
    _POM_VER   = _re.compile(r"<version>\s*([^<\s]+)\s*</version>", _re.DOTALL)
    _REGEX_VER = _re.compile(r'version\s*[=:]\s*[\'"]?([0-9][^\s\'">,<]+)', _re.IGNORECASE)
    for _fname, _ftype in _version_files:
        try:
            _url  = f"https://api.github.com/repos/{owner}/{repo}/contents/{_fname}"
            _data = _gh_get(_url, token)
            if isinstance(_data, dict) and _data.get("type") == "file":
                _raw = base64.b64decode(_data["content"]).decode("utf-8", errors="replace")
                if _ftype == "xml":
                    _m = _POM_VER.search(_raw)
                elif _ftype == "json":
                    try:
                        _m_val = json.loads(_raw).get("version")
                        if _m_val:
                            version_str = f"{_fname} → {_m_val}"
                            break
                    except Exception:
                        pass
                    continue
                else:
                    _m = _REGEX_VER.search(_raw)
                if _m:  # type: ignore[possibly-undefined]
                    version_str = f"{_fname} → {_m.group(1)}"
                    break
        except Exception:
            continue

    # ── 6. Post approver alert comment on GitHub ───────────────────────────
    if action in ("opened", "reopened", "ready_for_review"):
        mentions  = " ".join(f"@{r}" for r in reviewers if r)
        qa_line   = "\n> 🧪 **QA / Test Automation PR detected.**\n" if is_qa else ""
        alert_md  = (
            f"## 🤖 Automated PR Alert\n\n{qa_line}"
            f"PR **#{pr_num}: {pr_title}** requires review.\n\n"
            f"| Field | Value |\n|---|---|\n"
            f"| Author | @{pr_author} |\n"
            f"| Branch | `{head_branch}` |\n"
            f"| CI Status | `{ci_status}` |\n"
            f"| Version | `{version_str or 'N/A'}` |\n"
            f"| Comments AI-resolved | {len(ai_results)} / {len(comments)} |\n\n"
            f"[View PR]({pr_url})"
        )
        if mentions:
            alert_md += f"\n\n**Reviewers:** {mentions}"
        alert_md += "\n\n_Posted by copilot-pr-helper (Azure Function)._"
        _gh_post(
            f"https://api.github.com/repos/{owner}/{repo}/issues/{pr_num}/comments",
            {"body": alert_md},
            token,
        )

    # ── 7. Send Teams notification ─────────────────────────────────────────
    _color_map = {
        "opened":          "0076D7",
        "synchronize":     "00B7C3",
        "reopened":        "0076D7",
        "review_requested":"FFA500",
        "closed":          "888888",
    }
    _qa_badge = " 🧪" if is_qa else ""
    _ci_icon  = "❌" if "failed" in ci_status else ("⏳" if "progress" in ci_status else "✅")
    mapped_lines = [f"- {gh}: {tid}" for gh, tid in sorted(mapped_reviewers.items())]
    mapped_text = "\n".join(mapped_lines) if mapped_lines else "- (no reviewer mapping configured)"
    reviewers_text = ", ".join(f"@{r}" for r in reviewers if r) if reviewers else "(none requested)"

    # The requested workflow triggers approver notifications on PR opened.
    if action != "opened":
        mapped_text = "- (mapping shown only for opened events)"

    _send_teams(
        teams_wh,
        f"🔔 PR #{pr_num}{_qa_badge} [{action.upper()}]: {pr_title}",
        (
            f"**Author:** @{pr_author}  \n"
            f"**Reviewers/Approvers:** {reviewers_text}  \n"
            f"**Branch:** `{head_branch}`  \n"
            f"**CI:** {_ci_icon} `{ci_status}`  \n"
            f"**Version:** `{version_str or 'N/A'}`  \n"
            f"**Comments AI-resolved:** {len(ai_results)} / {len(comments)}  \n"
            f"**Reviewer Mapping (GitHub -> Teams):**  \n{mapped_text}  \n"
            f"[View PR]({pr_url})"
        ),
        color=_color_map.get(action, "0076D7"),
    )

    # ── 8. Persist run record to Azure Table Storage ───────────────────────
    _ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    _save_run_record({
        "PartitionKey":   f"{owner}_{repo}",
        "RowKey":         f"PR{pr_num:06d}_{_ts}",
        "pr_number":      pr_num,
        "pr_title":       pr_title[:255],
        "pr_author":      pr_author,
        "action":         action,
        "branch":         head_branch,
        "is_qa":          is_qa,
        "comments_total": len(comments),
        "ai_resolved":    len(ai_results),
        "ci_status":      ci_status,
        "version":        version_str,
        "processed_at":   datetime.now(timezone.utc).isoformat(),
    })

    result = {
        "status":       "ok",
        "pr":           pr_num,
        "action":       action,
        "reviewers":    reviewers,
        "mapped_reviewers": mapped_reviewers,
        "comments":     len(comments),
        "ai_resolved":  len(ai_results),
        "ci_status":    ci_status,
        "version":      version_str,
        "is_qa":        is_qa,
    }
    logger.info("PR #%d processed: %s", pr_num, result)
    return result


# ---------------------------------------------------------------------------
# Azure Function HTTP trigger  —  POST /api/pr-webhook
# ---------------------------------------------------------------------------
@app.route(route="pr-webhook", methods=["POST"])
def pr_webhook(req: func.HttpRequest) -> func.HttpResponse:
    """
    GitHub webhook receiver.

    GitHub → Settings → Webhooks:
      Payload URL  : https://<app>.azurewebsites.net/api/pr-webhook?code=<key>
      Content type : application/json
      Events       : Pull requests
      Secret       : value of GITHUB_WEBHOOK_SECRET app setting
    """
    raw_body = req.get_body()

    # ── Validate GitHub signature ──────────────────────────────────────────
    sig    = req.headers.get("X-Hub-Signature-256", "")
    secret = _cfg("GITHUB_WEBHOOK_SECRET")
    if not _verify_signature(raw_body, sig, secret):
        logger.warning("Invalid webhook signature — request rejected from %s",
                       req.headers.get("X-Forwarded-For", "unknown"))
        return func.HttpResponse("Unauthorized", status_code=401)

    # ── Handle ping ────────────────────────────────────────────────────────
    event_type = req.headers.get("X-GitHub-Event", "")
    if event_type == "ping":
        return func.HttpResponse(
            json.dumps({"msg": "pong"}), mimetype="application/json"
        )

    # ── Only handle pull_request events ───────────────────────────────────
    if event_type != "pull_request":
        return func.HttpResponse(
            json.dumps({"msg": f"Ignored event: {event_type}"}),
            mimetype="application/json",
        )

    # ── Parse payload ─────────────────────────────────────────────────────
    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        return func.HttpResponse(f"Bad request: {exc}", status_code=400)

    # Only these actions trigger processing
    action = payload.get("action", "")
    if action not in (
        "opened", "synchronize", "reopened",
        "review_requested", "ready_for_review",
    ):
        return func.HttpResponse(
            json.dumps({"msg": f"Action '{action}' not handled"}),
            mimetype="application/json",
        )

    # ── Process ───────────────────────────────────────────────────────────
    try:
        result = _process_pr_event(payload)
    except Exception as exc:
        logger.exception("Unhandled error processing PR #%s", payload.get("number"))
        return func.HttpResponse(f"Internal error: {exc}", status_code=500)

    return func.HttpResponse(
        json.dumps(result), mimetype="application/json", status_code=200
    )
