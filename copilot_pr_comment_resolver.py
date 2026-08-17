#!/usr/bin/env python3
"""Generate a practical resolution report for GitHub PR comments."""

from __future__ import annotations

import argparse
import base64
import concurrent.futures
import difflib
import email.message
import getpass
import hashlib
import json
import os
import re
import smtplib
import ssl
import subprocess
import sys
import textwrap
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
import time
from typing import Any, Dict, Iterable, List, Optional, Set

COPILOT_LOGIN_PATTERNS = (
    "copilot",
    "github-copilot",
    "copilot-swe-agent",
)

RESOLUTION_POLICY_TEXT = (
    "Policy requirements:\n"
    "1) Analyze full PR context before proposing a fix.\n"
    "2) Compare with existing implementation patterns and reusable utilities already in the repository/module.\n"
    "3) Prefer minimal-impact changes; avoid broad refactors unless explicitly required.\n"
    "4) Do not resolve comments blindly; if context is insufficient, mark as manual follow-up."
)


# ---------------------------------------------------------------------------
# .env loader
# ---------------------------------------------------------------------------

def load_dotenv(path: str) -> None:
    """Load KEY=VALUE pairs from *path* into os.environ (skips already-set keys)."""
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                key = key.strip()
                value = value.strip()
                if key and key not in os.environ:
                    os.environ[key] = value
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Azure OpenAI helpers
# ---------------------------------------------------------------------------

def build_ai_prompt(comment: Comment) -> str:
    location = f"{comment.path} line {comment.line}" if comment.line else comment.path
    return (
        f"You are a senior software engineer reviewing a GitHub PR comment.\n\n"
        f"Comment by '{comment.author}' on {location}:\n"
        f"{comment.body}\n\n"
        f"Provide a concise, practical resolution plan using exactly these headings:\n"
        f"**Root cause:** (one sentence)\n"
        f"**Minimal safe change:** (bullet points)\n"
        f"**Tests to add/update:** (bullet points)\n"
        f"**Regression risks:** (bullet points)\n"
        f"**Suggested PR reply:** (one sentence the developer can post as a comment)\n\n"
        f"{RESOLUTION_POLICY_TEXT}\n\n"
        f"Be direct. No preamble."
    )


def call_azure_openai(
    prompt: str,
    endpoint: str,
    deployment: str,
    api_version: str,
    api_key: str,
) -> str:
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
        with urllib.request.urlopen(req) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return data["choices"][0]["message"]["content"].strip()
    except urllib.error.HTTPError as exc:
        err = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Azure OpenAI error {exc.code}: {err}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Azure OpenAI network error: {exc}") from exc


@dataclass
class Comment:
    source: str
    id: int
    author: str
    body: str
    path: str
    line: Optional[int]
    url: str
    created_at: str


@dataclass
class PRFileChange:
    filename: str
    status: str
    additions: int
    deletions: int
    changes: int
    patch: str


@dataclass
class CommentInsight:
    comment: Comment
    category: str
    confidence: float
    risk: str
    resolvable: bool
    requires_manual: bool
    priority: int
    duplicate_of: Optional[int] = None
    conflicts_with: List[int] = field(default_factory=list)


@dataclass
class ValidationResult:
    name: str
    passed: bool
    output: str


@dataclass
class GovernanceVerdict:
    risk_score: int
    severity: str
    recommendation: str
    auto_fix_scope: str
    reasons: List[str] = field(default_factory=list)


@dataclass
class ActionBatch:
    batch_id: str
    owner: str
    repo: str
    pr: int
    created_at: str
    approved: bool
    mode: str
    posted_review_comment_ids: List[int] = field(default_factory=list)
    posted_issue_comment_ids: List[int] = field(default_factory=list)
    resolved_thread_ids: List[str] = field(default_factory=list)
    updated_files: List[str] = field(default_factory=list)
    code_updates: List[Dict[str, str]] = field(default_factory=list)
    fixed_comment_ids: List[int] = field(default_factory=list)
    skipped_comment_ids: List[int] = field(default_factory=list)
    reopened_comment_ids: List[int] = field(default_factory=list)
    applied_comment_actions: List[Dict[str, Any]] = field(default_factory=list)
    draft_pr_url: str = ""
    draft_pr_number: int = 0
    draft_pr_head: str = ""
    draft_pr_base: str = ""


@dataclass
class FailureHit:
    """One pinpointed failure inside a Jenkins console log."""
    line_no: int          # 1-based line number inside the Jenkins console
    kind: str             # category: BUILD_FAILURE | TEST_FAILURE | EXCEPTION | etc.
    headline: str         # the exact triggering line
    context: List[str]    # numbered surrounding lines (before + after)


@dataclass
class JenkinsFailure:
    check_name: str
    jenkins_login_url: str
    build_url: str
    conclusion: str
    failure_hits: List[FailureHit] = field(default_factory=list)
    error_summary: str = ""


@dataclass
class MonitorState:
    """Persisted state for the continuous monitoring loop."""
    reviewed_prs: set = field(default_factory=set)        # PRs that got a full first-pass review
    alerted_prs: set = field(default_factory=set)         # PRs that got an approver alert
    processed_comments: Dict[str, set] = field(default_factory=dict)  # {pr_num: {comment_id}}
    reported_failures: Dict[str, set] = field(default_factory=dict)   # {pr_num: {check_name}}
    reminded_email_prs: set = field(default_factory=set)  # PRs with 24h Outlook reminder sent
    reminded_teams_prs: set = field(default_factory=set)  # PRs with 24h Teams reminder sent
    last_daily_alert_utc: str = ""                        # ISO timestamp of last daily digest


# ---------------------------------------------------------------------------
# Jenkins / CI failure helpers
# ---------------------------------------------------------------------------

# Ordered from most specific to most generic so the first match wins.
_KIND_PATTERNS: List[tuple] = [
    ("BUILD_FAILURE",     re.compile(r"BUILD\s+(FAILURE|FAILED)", re.IGNORECASE)),
    ("VERSION_OUTDATED",  re.compile(
        r"(version\s+(file\s+)?(is\s+)?(outdated|behind|mismatch|conflict|stale)"
        r"|version\s+already\s+exists"
        r"|please\s+(bump|update)\s+(the\s+)?version"
        r"|version\s+bump\s+required"
        r"|tag\s+already\s+exists"
        r"|version\s+not\s+incremented"
        r"|expected\s+version\s+>"
        r"|SNAPSHOT\s+version\s+not\s+allowed"
        r"|version\s+must\s+be\s+greater)",
        re.IGNORECASE,
    )),
    ("TEST_FAILURE",      re.compile(
        r"(Tests run:\s*\d+.*(?:Failures|Errors):\s*[1-9]"
        r"|<<<\s*FAILURE!"
        r"|<<<\s*ERROR!"
        r"|FAILED\s+\S+::\S+"
        r"|^FAIL:\s)",
        re.IGNORECASE,
    )),
    ("COMPILATION_ERROR", re.compile(
        r"(cannot find symbol"
        r"|incompatible types"
        r"|\[ERROR\].*\.java:\[\d+"
        r"|error:.*\.java\b)",
        re.IGNORECASE,
    )),
    ("EXCEPTION",         re.compile(
        r"(Exception in thread"
        r"|Caused by:\s+\S+Exception"
        r"|Traceback \(most recent call last\)"
        r"|java\.lang\.\w+Exception"
        r"|NullPointerException)",
        re.IGNORECASE,
    )),
    ("ASSERTION",         re.compile(
        r"(AssertionError"
        r"|ComparisonFailure"
        r"|expected:.*but was:"
        r"|assert\s+False)",
        re.IGNORECASE,
    )),
    ("BUILD_ERROR",       re.compile(r"^\s*\[ERROR\]\s+.{5,}", re.IGNORECASE)),
    ("GENERAL_ERROR",     re.compile(r"(?:^|\s)ERROR[:\s]", re.IGNORECASE)),
]


def _classify_line(line: str) -> Optional[str]:
    """Return the highest-priority failure kind for *line*, or None."""
    for kind, pat in _KIND_PATTERNS:
        if pat.search(line):
            return kind
    return None


def _make_ssl_ctx(verify: bool = False) -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    if not verify:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


def fetch_pr_head_sha(owner: str, repo: str, pr: int, token: str) -> Optional[str]:
    """Return the HEAD commit SHA for a PR."""
    url = f"https://api.github.com/repos/{owner}/{repo}/pulls/{pr}"
    data = gh_api_get_object(url, token)
    head = data.get("head") or {}
    return head.get("sha") or None


def fetch_check_runs(owner: str, repo: str, sha: str, token: str) -> List[Dict[str, Any]]:
    """Return all check-runs for a commit SHA (handles pagination)."""
    url = f"https://api.github.com/repos/{owner}/{repo}/commits/{sha}/check-runs"
    req = urllib.request.Request(url)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    try:
        with urllib.request.urlopen(req) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return data.get("check_runs", [])
    except (urllib.error.HTTPError, urllib.error.URLError) as exc:
        print(f"  [Jenkins] Warning: could not fetch check-runs: {exc}", file=sys.stderr)
        return []


def _jenkins_build_url(base_url: str, job_path_tpl: str, pr: int) -> str:
    """Resolve the lastBuild URL for the PR job."""
    path = job_path_tpl.format(pr=pr).rstrip("/")
    return f"{base_url.rstrip('/')}{path}/lastBuild"


def _jenkins_login_url(base_url: str, job_path_tpl: str, pr: int) -> str:
    """Return the browser-friendly Jenkins login redirect URL for the PR build."""
    job_path = job_path_tpl.format(pr=pr).rstrip("/") + "/lastBuild/display/redirect"
    return f"{base_url.rstrip('/')}/login?from={urllib.parse.quote(job_path, safe='')}"


def fetch_jenkins_console(build_url: str, user: str, token: str) -> str:
    """Fetch raw console text from Jenkins using Basic Auth (SSL not verified for internal CAs)."""
    console_url = build_url.rstrip("/") + "/consoleText"
    credentials = base64.b64encode(f"{user}:{token}".encode()).decode()
    req = urllib.request.Request(console_url)
    req.add_header("Authorization", f"Basic {credentials}")
    try:
        with urllib.request.urlopen(req, context=_make_ssl_ctx(verify=False), timeout=30) as resp:
            return resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            raise RuntimeError(
                "Jenkins HTTP 401 (unauthorized). "
                "Verify JENKINS_USER/JENKINS_TOKEN are valid and use a Jenkins API token "
                "(not an SSO/password login), and ensure the account has at least Job/Read + View/Read "
                f"for this pipeline: {console_url}"
            ) from exc
        if exc.code == 403:
            raise RuntimeError(
                "Jenkins HTTP 403 (forbidden). Credentials were accepted but this user lacks permission "
                f"to read the build console: {console_url}"
            ) from exc
        raise RuntimeError(f"Jenkins HTTP {exc.code} at {console_url}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Jenkins network error: {exc}") from exc


def extract_console_failures(
    console_text: str,
    max_hits: int = 20,
    context_before: int = 3,
    context_after: int = 6,
) -> List[FailureHit]:
    """
    Parse Jenkins console output into structured FailureHit objects.

    Each hit records:
      - line_no   : exact 1-based line number where the failure was detected
      - kind      : failure category (BUILD_FAILURE, TEST_FAILURE, EXCEPTION …)
      - headline  : the verbatim triggering line
      - context   : numbered surrounding lines so the reader sees exactly where
                    the failure is inside the full console log
    """
    raw = console_text.splitlines()
    hits: List[FailureHit] = []
    seen_headlines: set = set()
    covered_until = 0          # skip lines already captured as context

    for i, line in enumerate(raw):
        if len(hits) >= max_hits:
            break
        if i < covered_until:
            continue
        kind = _classify_line(line)
        if not kind:
            continue
        headline = line.strip()
        if headline in seen_headlines:
            continue
        seen_headlines.add(headline)

        start = max(0, i - context_before)
        end   = min(len(raw), i + context_after + 1)
        # Prefix each context line with its 1-based console line number
        ctx = [
            f"  [{start + j + 1:>6}]  {raw[start + j]}"
            for j in range(end - start)
        ]

        hits.append(FailureHit(
            line_no=i + 1,
            kind=kind,
            headline=headline,
            context=ctx,
        ))
        covered_until = end

    return hits


def detect_jenkins_failures(
    owner: str,
    repo: str,
    pr: int,
    github_token: str,
    jenkins_base_url: str,
    jenkins_job_path: str,
    jenkins_user: str,
    jenkins_api_token: str,
) -> List[JenkinsFailure]:
    """Detect failed CI checks and retrieve Jenkins failure details."""
    failures: List[JenkinsFailure] = []

    sha = fetch_pr_head_sha(owner, repo, pr, github_token)
    if not sha:
        print("  [Jenkins] Could not resolve PR HEAD SHA — skipping CI check", file=sys.stderr)
        return failures

    print(f"  [Jenkins] Checking CI status for commit {sha[:10]}...", file=sys.stderr)
    check_runs = fetch_check_runs(owner, repo, sha, github_token)

    failed = [
        cr for cr in check_runs
        if cr.get("conclusion") in ("failure", "timed_out", "cancelled", "action_required")
    ]

    if not failed:
        print("  [Jenkins] All CI checks passed (or no checks found).", file=sys.stderr)
        return failures

    print(f"  [Jenkins] {len(failed)} failed check(s) detected.", file=sys.stderr)

    build_url    = _jenkins_build_url(jenkins_base_url, jenkins_job_path, pr)
    login_url    = _jenkins_login_url(jenkins_base_url, jenkins_job_path, pr)
    has_creds    = bool(jenkins_user and jenkins_api_token)

    for cr in failed:
        check_name = cr.get("name", "unknown check")
        conclusion = cr.get("conclusion", "failure")
        print(f"  [Jenkins] Fetching console for '{check_name}' ({conclusion})...", file=sys.stderr)

        failure_hits: List[FailureHit] = []
        error_summary = ""

        if has_creds:
            try:
                raw = fetch_jenkins_console(build_url, jenkins_user, jenkins_api_token)
                failure_hits = extract_console_failures(raw)
                if failure_hits:
                    # Compact one-liner per hit for error_summary (used in text contexts)
                    error_summary = "\n".join(
                        f"[line {h.line_no}] ({h.kind}) {h.headline}"
                        for h in failure_hits
                    )
                    print(
                        f"  [Jenkins] {len(failure_hits)} failure hit(s) pinpointed in console.",
                        file=sys.stderr,
                    )
                else:
                    error_summary = "(No failure-pattern lines matched in the Jenkins console)"
            except RuntimeError as exc:
                print(f"  [Jenkins] Warning: {exc}", file=sys.stderr)
                error_summary = f"(Could not retrieve Jenkins console: {exc})"
        else:
            error_summary = (
                "(Jenkins credentials not configured — "
                "set JENKINS_USER and JENKINS_TOKEN in .env)"
            )

        failures.append(JenkinsFailure(
            check_name=check_name,
            jenkins_login_url=login_url,
            build_url=build_url,
            conclusion=conclusion,
            failure_hits=failure_hits,
            error_summary=error_summary,
        ))

    return failures


# ---------------------------------------------------------------------------
# Open-PR scan helpers
# ---------------------------------------------------------------------------

@dataclass
class PRScanResult:
    pr_number: int
    pr_title: str
    pr_url: str
    pr_author: str
    branch: str
    jenkins_failures: List[JenkinsFailure]


def fetch_open_prs(owner: str, repo: str, token: str) -> List[Dict[str, Any]]:
    """Return all currently open PRs for *owner/repo*, newest first."""
    url = (
        f"https://api.github.com/repos/{owner}/{repo}"
        f"/pulls?state=open&sort=created&direction=desc"
    )
    try:
        return paged_get(url, token)
    except RuntimeError as exc:
        print(f"  [Scan] Warning: could not fetch open PRs: {exc}", file=sys.stderr)
        return []


def scan_open_pr_failures(
    owner: str,
    repo: str,
    token: str,
    jenkins_base_url: str,
    jenkins_job_path: str,
    jenkins_user: str,
    jenkins_api_token: str,
) -> List[PRScanResult]:
    """Find every open PR that has a failed Jenkins check and capture the failure reason."""
    open_prs = fetch_open_prs(owner, repo, token)
    if not open_prs:
        print("  [Scan] No open PRs found in this repo.", file=sys.stderr)
        return []

    print(
        f"  [Scan] {len(open_prs)} open PR(s) found — checking CI status for each...",
        file=sys.stderr,
    )

    results: List[PRScanResult] = []
    for pr_data in open_prs:
        pr_num    = int(pr_data.get("number", 0))
        pr_title  = str(pr_data.get("title") or "(no title)")
        pr_url    = str(pr_data.get("html_url") or "")
        pr_author = str((pr_data.get("user") or {}).get("login", "unknown"))
        branch    = str((pr_data.get("head") or {}).get("ref", "unknown"))

        label = pr_title[:70] + ("..." if len(pr_title) > 70 else "")
        print(f"  [Scan] Checking PR #{pr_num}: {label}", file=sys.stderr)

        failures = detect_jenkins_failures(
            owner, repo, pr_num, token,
            jenkins_base_url, jenkins_job_path,
            jenkins_user, jenkins_api_token,
        )

        if failures:
            results.append(PRScanResult(
                pr_number=pr_num,
                pr_title=pr_title,
                pr_url=pr_url,
                pr_author=pr_author,
                branch=branch,
                jenkins_failures=failures,
            ))

    return results


def render_scan_report(results: List[PRScanResult], owner: str, repo: str) -> str:
    """Produce a markdown report for the open-PR Jenkins scan."""
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")
    lines: List[str] = [
        "# Jenkins CI Failure Scan — Open PRs",
        "",
        f"- Repository: {owner}/{repo}",
        f"- Scanned at (UTC): {now}",
        f"- Open PRs with CI failures: **{len(results)}**",
        "",
        "---",
        "",
    ]

    if not results:
        lines += [
            "## All Clear",
            "",
            "No open PRs with Jenkins CI failures were found.",
        ]
        return "\n".join(lines)

    for scan in results:
        lines += [
            f"## PR #{scan.pr_number}: {scan.pr_title}",
            f"- **Author:** {scan.pr_author}",
            f"- **Branch:** `{scan.branch}`",
            f"- **GitHub:** {scan.pr_url}",
            f"- **Failed checks:** {len(scan.jenkins_failures)}",
            "",
        ]
        for idx, f in enumerate(scan.jenkins_failures, 1):
            lines += [
                f"### Failed Check {idx}: `{f.check_name}`",
                f"- Conclusion : `{f.conclusion}`",
                f"- Build URL  : {f.build_url}",
                f"- Browser    : [{f.jenkins_login_url}]({f.jenkins_login_url})",
                f"- Hits found : {len(f.failure_hits)}",
                "",
            ]
            if f.failure_hits:
                for hidx, hit in enumerate(f.failure_hits, 1):
                    lines += [
                        f"#### Hit {hidx} — `{hit.kind}` at console line **{hit.line_no}**",
                        "",
                        f"> **Failing line:** `{hit.headline}`",
                        "",
                        "```text",
                        *hit.context,
                        "```",
                        "",
                    ]
            else:
                lines += [
                    "**Why it failed:**",
                    "",
                    "```text",
                    f.error_summary or "(no failure lines captured)",
                    "```",
                    "",
                ]
        lines += ["---", ""]

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Teams notification helper
# ---------------------------------------------------------------------------

def send_teams_notification(
    webhook_url: str,
    title: str,
    body_md: str,
    color: str = "0076D7",
) -> bool:
    """Post a MessageCard to Microsoft Teams via an Incoming Webhook URL."""
    if not webhook_url:
        return False
    card = {
        "@type": "MessageCard",
        "@context": "http://schema.org/extensions",
        "themeColor": color,
        "summary": title,
        "sections": [
            {"activityTitle": title, "activityText": body_md, "markdown": True}
        ],
    }
    payload = json.dumps(card).encode("utf-8")
    req = urllib.request.Request(webhook_url, data=payload, method="POST")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status in (200, 201, 202)
    except (urllib.error.HTTPError, urllib.error.URLError) as exc:
        print(f"  [Teams] Notification failed: {exc}", file=sys.stderr)
        return False


def _load_reviewer_email_map() -> Dict[str, str]:
    """Load reviewer->email mapping from OUTLOOK_REVIEWER_EMAIL_MAP_JSON."""
    raw = os.getenv("OUTLOOK_REVIEWER_EMAIL_MAP_JSON", "").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            return {}
        return {
            str(k).strip().lower(): str(v).strip()
            for k, v in data.items()
            if str(k).strip() and str(v).strip()
        }
    except json.JSONDecodeError:
        print(
            "  [Reminder] Invalid OUTLOOK_REVIEWER_EMAIL_MAP_JSON; ignoring reviewer email map.",
            file=sys.stderr,
        )
        return {}


def _resolve_outlook_recipients(pending_reviewers: List[str]) -> List[str]:
    """Resolve reminder recipients from default list + reviewer email map."""
    recipients: set[str] = set()
    default_to = os.getenv("OUTLOOK_REMINDER_TO", "").strip()
    if default_to:
        recipients.update(x.strip() for x in default_to.split(",") if x.strip())

    reviewer_map = _load_reviewer_email_map()
    for reviewer in pending_reviewers:
        mail = reviewer_map.get(str(reviewer).strip().lower(), "").strip()
        if mail:
            recipients.add(mail)

    return sorted(recipients)


def send_outlook_email_notification(
    subject: str,
    body_text: str,
    recipients: List[str],
) -> bool:
    """Send a plaintext email through Outlook SMTP settings from environment vars."""
    if not recipients:
        return False

    smtp_host = os.getenv("OUTLOOK_SMTP_HOST", "smtp.office365.com").strip()
    smtp_port_raw = os.getenv("OUTLOOK_SMTP_PORT", "587").strip()
    smtp_user = os.getenv("OUTLOOK_SMTP_USERNAME", "").strip()
    smtp_pass = os.getenv("OUTLOOK_SMTP_PASSWORD", "").strip()
    sender = os.getenv("OUTLOOK_EMAIL_FROM", smtp_user).strip()

    try:
        smtp_port = int(smtp_port_raw)
    except ValueError:
        smtp_port = 587

    if not smtp_host or not smtp_user or not smtp_pass or not sender:
        print(
            "  [Reminder] Outlook SMTP not fully configured; skipping email reminder.",
            file=sys.stderr,
        )
        return False

    msg = email.message.EmailMessage()
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = ", ".join(recipients)
    msg.set_content(body_text)

    try:
        with smtplib.SMTP(smtp_host, smtp_port, timeout=20) as smtp:
            smtp.starttls()
            smtp.login(smtp_user, smtp_pass)
            smtp.send_message(msg)
        return True
    except (smtplib.SMTPException, OSError) as exc:
        print(f"  [Reminder] Outlook email send failed: {exc}", file=sys.stderr)
        return False


# ---------------------------------------------------------------------------
# Daily open-PR digest alert (Teams + email)
# ---------------------------------------------------------------------------

def build_daily_open_pr_digest(
    open_prs: List[Dict[str, Any]],
    owner: str,
    repo: str,
    pr_details_map: Optional[Dict[int, Dict[str, Any]]] = None,
) -> Dict[str, str]:
    """
    Build Teams markdown and plain-text email bodies for the daily open-PR digest.

    Returns a dict with keys ``teams_md`` and ``email_text``.
    *pr_details_map* maps PR number → details dict (includes _requested_reviewers);
    pass ``None`` to skip reviewer info.
    """
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    repo_label = f"{owner}/{repo}"

    # ── Teams card body (Markdown) ──────────────────────────────────────────
    teams_lines: List[str] = [
        f"**Daily Open PR Digest — {repo_label}**  ",
        f"*Generated: {now_str}*  ",
        f"**Total open PRs: {len(open_prs)}**",
        "",
    ]

    # ── Plain-text email body ───────────────────────────────────────────────
    email_lines: List[str] = [
        f"Daily Open PR Digest — {repo_label}",
        f"Generated: {now_str}",
        f"Total open PRs: {len(open_prs)}",
        "",
        "-" * 60,
    ]

    if not open_prs:
        teams_lines.append("✅ No open PRs at this time.")
        email_lines.append("No open PRs at this time.")
    else:
        for pr_data in open_prs:
            pr_num   = int(pr_data.get("number", 0))
            title    = str(pr_data.get("title") or "(no title)")
            author   = str((pr_data.get("user") or {}).get("login", "unknown"))
            pr_url   = str(pr_data.get("html_url") or "")
            branch   = str((pr_data.get("head") or {}).get("ref", "unknown"))
            age_h    = _calc_pr_age_hours(pr_data)
            age_str  = f"{age_h:.1f}h" if age_h < 48 else f"{age_h / 24:.1f}d"

            details = (pr_details_map or {}).get(pr_num, {})
            reviewers = details.get("_requested_reviewers") or []
            teams_str = details.get("_requested_teams") or []

            reviewers_label = (
                ", ".join(f"@{r}" for r in reviewers) if reviewers else "—"
            )
            teams_label = (
                ", ".join(f"@{owner}/{t}" for t in teams_str) if teams_str else "—"
            )

            # Teams entry
            teams_lines += [
                f"---",
                f"**PR #{pr_num}:** [{title}]({pr_url})  ",
                f"Author: @{author} | Branch: `{branch}` | Age: **{age_str}**  ",
                f"Pending reviewers: {reviewers_label}  ",
                f"Pending teams: {teams_label}",
                "",
            ]

            # Email entry
            email_lines += [
                f"PR #{pr_num}: {title}",
                f"  URL       : {pr_url}",
                f"  Author    : {author}",
                f"  Branch    : {branch}",
                f"  Age       : {age_str}",
                f"  Reviewers : {', '.join(reviewers) if reviewers else 'none'}",
                f"  Teams     : {', '.join(teams_str) if teams_str else 'none'}",
                "",
            ]

    email_lines += [
        "-" * 60,
        "This is an automated daily digest from copilot-pr-monitor.",
    ]

    return {
        "teams_md": "\n".join(teams_lines),
        "email_text": "\n".join(email_lines),
    }


def send_daily_open_pr_alert(
    owner: str,
    repo: str,
    token: str,
    teams_webhook: str = "",
    fetch_reviewer_details: bool = True,
) -> bool:
    """
    Fetch all open PRs and send a daily digest to Microsoft Teams and/or email.

    * Teams: posts via *teams_webhook* (env ``TEAMS_WEBHOOK_URL``) if configured.
    * Email: resolves recipients from ``OUTLOOK_REMINDER_TO`` plus
      ``OUTLOOK_REVIEWER_EMAIL_MAP_JSON`` and sends via SMTP.

    Returns ``True`` if at least one notification channel succeeded.
    """
    open_prs = fetch_open_prs(owner, repo, token)

    # Optionally fetch pending reviewers for each PR (one API call per PR)
    pr_details_map: Dict[int, Dict[str, Any]] = {}
    if fetch_reviewer_details:
        for pr_data in open_prs:
            pr_num = int(pr_data.get("number", 0))
            if not pr_num:
                continue
            try:
                pr_details_map[pr_num] = fetch_pr_details(owner, repo, pr_num, token)
            except RuntimeError as exc:
                print(
                    f"  [DailyAlert] Could not fetch details for PR #{pr_num}: {exc}",
                    file=sys.stderr,
                )

    digest = build_daily_open_pr_digest(open_prs, owner, repo, pr_details_map)

    any_sent = False

    # ── Teams ───────────────────────────────────────────────────────────────
    _wh = (teams_webhook or os.getenv("TEAMS_WEBHOOK_URL", "")).strip()
    if _wh:
        ok = send_teams_notification(
            _wh,
            f"📋 Daily Open PR Digest — {owner}/{repo} ({len(open_prs)} open)",
            digest["teams_md"],
            color="0076D7",
        )
        if ok:
            any_sent = True
            print(
                f"  [DailyAlert] Teams digest sent ({len(open_prs)} open PR(s)).",
                file=sys.stderr,
            )
        else:
            print("  [DailyAlert] Teams digest send failed.", file=sys.stderr)
    else:
        print(
            "  [DailyAlert] Teams webhook not configured (TEAMS_WEBHOOK_URL); skipping.",
            file=sys.stderr,
        )

    # ── Email ───────────────────────────────────────────────────────────────
    # Collect all unique pending reviewers across every open PR for recipient resolution
    all_reviewers: List[str] = []
    for det in pr_details_map.values():
        all_reviewers.extend(det.get("_requested_reviewers") or [])
    recipients = _resolve_outlook_recipients(list(set(all_reviewers)))

    if recipients:
        subject = (
            f"[Daily Digest] {len(open_prs)} Open PR(s) awaiting review — {owner}/{repo}"
        )
        ok = send_outlook_email_notification(subject, digest["email_text"], recipients)
        if ok:
            any_sent = True
            print(
                f"  [DailyAlert] Email digest sent to {len(recipients)} recipient(s).",
                file=sys.stderr,
            )
        else:
            print("  [DailyAlert] Email digest send failed.", file=sys.stderr)
    else:
        print(
            "  [DailyAlert] No email recipients resolved (set OUTLOOK_REMINDER_TO "
            "or OUTLOOK_REVIEWER_EMAIL_MAP_JSON); skipping email.",
            file=sys.stderr,
        )

    return any_sent


def _daily_alert_due(last_utc: str, interval_hours: float = 24.0) -> bool:
    """Return True when *interval_hours* have elapsed since *last_utc* (ISO string)."""
    if not last_utc:
        return True
    try:
        dt = datetime.strptime(last_utc, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        elapsed = (datetime.now(timezone.utc) - dt).total_seconds() / 3600.0
        return elapsed >= interval_hours
    except ValueError:
        return True


# ---------------------------------------------------------------------------
# Continuous monitor: state persistence + polling loop
# ---------------------------------------------------------------------------

_MONITOR_STATE_FILE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "monitor-state.json"
)


def load_monitor_state() -> MonitorState:
    """Load persisted monitor state from disk; return a fresh state on any error."""
    try:
        with open(_MONITOR_STATE_FILE, encoding="utf-8") as fh:
            raw = json.load(fh)
        return MonitorState(
            reviewed_prs=set(raw.get("reviewed_prs", [])),
            alerted_prs=set(raw.get("alerted_prs", [])),
            processed_comments={
                k: set(v) for k, v in (raw.get("processed_comments") or {}).items()
            },
            reported_failures={
                k: set(v) for k, v in (raw.get("reported_failures") or {}).items()
            },
            reminded_email_prs=set(raw.get("reminded_email_prs", [])),
            reminded_teams_prs=set(raw.get("reminded_teams_prs", [])),
            last_daily_alert_utc=str(raw.get("last_daily_alert_utc", "")),
        )
    except (OSError, json.JSONDecodeError, KeyError):
        return MonitorState()


def save_monitor_state(state: MonitorState) -> None:
    """Persist monitor state to disk."""
    raw = {
        "reviewed_prs":        sorted(state.reviewed_prs),
        "alerted_prs":         sorted(state.alerted_prs),
        "processed_comments":  {k: sorted(v) for k, v in state.processed_comments.items()},
        "reported_failures":   {k: sorted(v) for k, v in state.reported_failures.items()},
        "reminded_email_prs":  sorted(state.reminded_email_prs),
        "reminded_teams_prs":  sorted(state.reminded_teams_prs),
        "last_daily_alert_utc": state.last_daily_alert_utc,
    }
    try:
        with open(_MONITOR_STATE_FILE, "w", encoding="utf-8") as fh:
            json.dump(raw, fh, indent=2)
    except OSError as exc:
        print(f"  [Monitor] Warning: could not save state: {exc}", file=sys.stderr)


def run_monitor(
    owner: str,
    repo: str,
    token: str,
    ai_config: Optional[Dict[str, str]],
    interval: int,
    post_replies: bool,
    resolve_threads: bool,
    notify_approvers: bool,
    with_code_context: bool,
    resolve_all: bool,
    jenkins_enabled: bool,
    jenkins_url: str,
    jenkins_job_path: str,
    jenkins_user: str,
    jenkins_token_val: str,
    teams_webhook: str = "",
    qa_only: bool = False,
) -> int:
    """Continuous PR monitoring loop — polls GitHub every *interval* seconds."""
    state = load_monitor_state()
    cycle = 0
    _upstream_owner = os.getenv("GITHUB_UPSTREAM_OWNER", "").strip()
    _upstream_repo  = os.getenv("GITHUB_UPSTREAM_REPO",  "").strip()

    print(f"\n{'='*64}", file=sys.stderr)
    print(f"  PR MONITOR STARTED — {owner}/{repo}", file=sys.stderr)
    print(f"  Poll interval   : {interval}s", file=sys.stderr)
    print(f"  Post replies    : {post_replies}", file=sys.stderr)
    print(f"  Notify approvers: {notify_approvers}", file=sys.stderr)
    print(f"  AI enabled      : {bool(ai_config)}", file=sys.stderr)
    print(f"  Jenkins         : {jenkins_enabled}", file=sys.stderr)
    print(f"  Teams webhook   : {'configured' if teams_webhook else 'not set'}", file=sys.stderr)
    print(
        f"  Outlook SMTP    : {'configured' if os.getenv('OUTLOOK_SMTP_USERNAME', '').strip() and os.getenv('OUTLOOK_SMTP_PASSWORD', '').strip() else 'not set'}",
        file=sys.stderr,
    )
    print(f"  State file      : {_MONITOR_STATE_FILE}", file=sys.stderr)
    print(f"  Press Ctrl+C to stop.", file=sys.stderr)
    print(f"{'='*64}\n", file=sys.stderr)

    try:
        while True:
            cycle += 1
            now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")
            print(f"\n[Monitor] ── Cycle {cycle} at {now_str} ──", file=sys.stderr)

            # Determine active repo: fork first, then upstream fallback
            open_prs = fetch_open_prs(owner, repo, token)
            _active_owner, _active_repo = owner, repo
            if not open_prs and _upstream_owner and _upstream_repo:
                _up = fetch_open_prs(_upstream_owner, _upstream_repo, token)
                if _up:
                    open_prs = _up
                    _active_owner, _active_repo = _upstream_owner, _upstream_repo

            print(
                f"[Monitor] {len(open_prs)} open PR(s) in {_active_owner}/{_active_repo}",
                file=sys.stderr,
            )

            # ── Daily open-PR digest alert (Teams + email) ──────────────────
            if _daily_alert_due(state.last_daily_alert_utc):
                print("[Monitor] Daily open-PR digest alert due — sending now...", file=sys.stderr)
                sent = send_daily_open_pr_alert(
                    _active_owner, _active_repo, token,
                    teams_webhook=teams_webhook,
                    fetch_reviewer_details=True,
                )
                if sent:
                    state.last_daily_alert_utc = datetime.now(timezone.utc).strftime(
                        "%Y-%m-%dT%H:%M:%SZ"
                    )
                    save_monitor_state(state)
                    print(
                        "[Monitor] Daily digest sent and timestamp recorded.",
                        file=sys.stderr,
                    )
                else:
                    print(
                        "[Monitor] Daily digest could not be delivered to any channel.",
                        file=sys.stderr,
                    )

            try:
                version_info = detect_version(_active_owner, _active_repo, token)
            except RuntimeError:
                version_info = None

            new_prs = new_comments_total = new_failures = 0

            for pr_data in open_prs:
                pr_num = int(pr_data.get("number", 0))
                if not pr_num:
                    continue
                if qa_only and not is_qa_automation_pr(pr_data):
                    continue
                _key     = str(pr_num)
                pr_title = str(pr_data.get("title") or "(no title)")
                pr_url   = str(pr_data.get("html_url") or "")

                # ── NEW PR: full review + approver alert ────────────────────────
                if pr_num not in state.reviewed_prs:
                    print(f"  [Monitor] NEW PR #{pr_num}: {pr_title}", file=sys.stderr)
                    new_prs += 1

                    # Approver alert (GitHub comment)
                    if notify_approvers and pr_num not in state.alerted_prs:
                        try:
                            pr_details = fetch_pr_details(_active_owner, _active_repo, pr_num, token)
                            post_approver_alert(
                                _active_owner, _active_repo, pr_num,
                                pr_details, len(open_prs), version_info, token,
                            )
                            state.alerted_prs.add(pr_num)
                            print(
                                f"  [Monitor] Approver alert posted for PR #{pr_num}.",
                                file=sys.stderr,
                            )
                        except RuntimeError as exc:
                            print(f"  [Monitor] Alert failed PR #{pr_num}: {exc}", file=sys.stderr)

                    # Teams notification for new PR
                    if teams_webhook:
                        _author  = str((pr_data.get("user") or {}).get("login", "unknown"))
                        _branch  = str((pr_data.get("head") or {}).get("ref", "unknown"))
                        _ver_str = (
                            f"`{version_info['file']}` → **{version_info['version']}**"
                            if version_info else "N/A"
                        )
                        _qa_flag = " 🧪 QA" if is_qa_automation_pr(pr_data) else ""
                        send_teams_notification(
                            teams_webhook,
                            f"🔔 New PR #{pr_num}{_qa_flag}: {pr_title}",
                            f"**Author:** @{_author}  \n**Branch:** `{_branch}`  \n"
                            f"**Version:** {_ver_str}  \n**Open PRs:** {len(open_prs)}  \n"
                            f"[View PR]({pr_url})",
                        )

                    # Full AI code review for the new PR
                    try:
                        all_comments = fetch_comments(_active_owner, _active_repo, pr_num, token)
                        _pr_branch = ""
                        if with_code_context:
                            _pr_branch = fetch_pr_branch(_active_owner, _active_repo, pr_num, token) or ""
                        _j_hits: List[JenkinsFailure] = []
                        if jenkins_enabled:
                            _j_hits = detect_jenkins_failures(
                                _active_owner, _active_repo, pr_num, token,
                                jenkins_url, jenkins_job_path, jenkins_user, jenkins_token_val,
                            )
                        open_summary = fetch_open_prs_summary(
                            _active_owner, _active_repo, token, include_pr_version=True
                        )
                        report = generate_report(
                            _active_owner, _active_repo, pr_num, all_comments,
                            ai_config, {"version": version_info}, _j_hits,
                            token=token,
                            post_replies=post_replies,
                            resolve_threads=resolve_threads,
                            with_code_context=with_code_context,
                            pr_branch=_pr_branch,
                            open_prs_data=open_summary,
                            resolve_all=resolve_all,
                        )
                        _ts  = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
                        _out = os.path.join(
                            os.path.dirname(os.path.abspath(__file__)),
                            f"monitor-pr-{pr_num}-{_ts}.md",
                        )
                        with open(_out, "w", encoding="utf-8") as fh:
                            fh.write(report)
                        print(f"  [Monitor] Full review saved: {os.path.basename(_out)}", file=sys.stderr)
                        state.processed_comments.setdefault(_key, set())
                        for c in all_comments:
                            state.processed_comments[_key].add(c.id)
                    except (RuntimeError, OSError) as exc:
                        print(f"  [Monitor] Review failed PR #{pr_num}: {exc}", file=sys.stderr)

                    state.reviewed_prs.add(pr_num)

                else:
                    # ── KNOWN PR: check for new comments ────────────────────────
                    try:
                        all_comments = fetch_comments(_active_owner, _active_repo, pr_num, token)
                    except RuntimeError as exc:
                        print(
                            f"  [Monitor] Cannot fetch PR #{pr_num} comments: {exc}",
                            file=sys.stderr,
                        )
                        all_comments = []

                    state.processed_comments.setdefault(_key, set())
                    new_here = [
                        c for c in all_comments
                        if c.id not in state.processed_comments[_key]
                    ]

                    if new_here:
                        print(
                            f"  [Monitor] PR #{pr_num}: {len(new_here)} new comment(s).",
                            file=sys.stderr,
                        )
                        new_comments_total += len(new_here)
                        _pr_branch = ""
                        if with_code_context:
                            _pr_branch = fetch_pr_branch(
                                _active_owner, _active_repo, pr_num, token
                            ) or ""
                        thread_map: Dict[int, str] = {}
                        if post_replies and resolve_threads:
                            thread_map = fetch_pr_thread_map(
                                _active_owner, _active_repo, pr_num, token
                            )

                        for c in new_here:
                            ai_analysis = ""
                            if ai_config:
                                try:
                                    _has_file = (
                                        with_code_context and _pr_branch
                                        and c.path not in ("(general)", "(unknown file)")
                                    )
                                    snippet = None
                                    if _has_file:
                                        snippet = fetch_file_snippet(
                                            _active_owner, _active_repo, _pr_branch,
                                            c.path, c.line, token=token,
                                        )
                                    prompt = (
                                        (
                                            build_code_fix_prompt(c, snippet)
                                            if _has_file else build_ai_prompt(c)
                                        )
                                        if is_copilot_author(c.author)
                                        else build_reviewer_comment_prompt(c)
                                    )
                                    ai_analysis = call_azure_openai(
                                        prompt,
                                        ai_config["endpoint"],
                                        ai_config["deployment"],
                                        ai_config["api_version"],
                                        ai_config["api_key"],
                                    )
                                    print(
                                        f"  [Monitor] AI resolved comment {c.id} "
                                        f"(PR #{pr_num}, @{c.author})",
                                        file=sys.stderr,
                                    )
                                except RuntimeError as exc:
                                    print(
                                        f"  [Monitor] AI failed comment {c.id}: {exc}",
                                        file=sys.stderr,
                                    )

                            if post_replies and ai_analysis and (
                                is_copilot_author(c.author) or resolve_all
                            ):
                                reply_text = extract_suggested_reply(ai_analysis) or (
                                    "Resolution applied — please re-review."
                                    if is_copilot_author(c.author)
                                    else f"Thank you @{c.author}. Addressed — please re-review."
                                )
                                posted = (
                                    post_review_comment_reply(
                                        _active_owner, _active_repo, pr_num,
                                        c.id, reply_text, token,
                                    )
                                    if c.source == "review"
                                    else post_issue_comment(
                                        _active_owner, _active_repo, pr_num,
                                        f"Addressing @{c.author} ([view]({c.url})):\n\n{reply_text}",
                                        token,
                                    )
                                )
                                if posted and resolve_threads and c.source == "review":
                                    tid = thread_map.get(c.id)
                                    if tid:
                                        resolve_review_thread(tid, token)

                            state.processed_comments[_key].add(c.id)

                        # Teams notification for new comments
                        if teams_webhook:
                            send_teams_notification(
                                teams_webhook,
                                f"💬 {len(new_here)} new comment(s) on PR #{pr_num}",
                                f"**PR:** [{pr_title}]({pr_url})  \n"
                                f"**Authors:** {', '.join(sorted({c.author for c in new_here}))}  \n"
                                f"**AI resolutions generated:** "
                                f"{sum(1 for _ in new_here) if ai_config else 0}",
                                color="00B7C3",
                            )

                        # Save delta report for new comments only
                        _ts  = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
                        _out = os.path.join(
                            os.path.dirname(os.path.abspath(__file__)),
                            f"monitor-pr-{pr_num}-delta-{_ts}.md",
                        )
                        try:
                            _delta = generate_report(
                                _active_owner, _active_repo, pr_num, new_here,
                                ai_config, {"version": version_info}, [],
                                token=token,
                                post_replies=False,
                                resolve_threads=False,
                                with_code_context=with_code_context,
                                pr_branch=_pr_branch,
                                open_prs_data=None,
                                resolve_all=resolve_all,
                            )
                            with open(_out, "w", encoding="utf-8") as fh:
                                fh.write(_delta)
                            print(
                                f"  [Monitor] Delta report saved: {os.path.basename(_out)}",
                                file=sys.stderr,
                            )
                        except OSError as exc:
                            print(f"  [Monitor] Delta report not saved: {exc}", file=sys.stderr)

                # ── Aging reminders (>24h): Outlook email + Teams pending reviewers ──
                pr_age_hours = _calc_pr_age_hours(pr_data)
                email_unsent = pr_num not in state.reminded_email_prs
                teams_unsent = pr_num not in state.reminded_teams_prs
                reminder_due = pr_age_hours >= 24.0 and (email_unsent or teams_unsent)

                if reminder_due:
                    try:
                        pr_details = fetch_pr_details(_active_owner, _active_repo, pr_num, token)
                    except RuntimeError as exc:
                        print(
                            f"  [Monitor] Reminder context failed PR #{pr_num}: {exc}",
                            file=sys.stderr,
                        )
                        pr_details = {}

                    pending_reviewers = [
                        r for r in (pr_details.get("_requested_reviewers") or []) if r
                    ]
                    pending_teams = [
                        t for t in (pr_details.get("_requested_teams") or []) if t
                    ]
                    has_pending = bool(pending_reviewers or pending_teams)

                    if has_pending:
                        reviewers_md = (
                            ", ".join(f"@{r}" for r in pending_reviewers)
                            if pending_reviewers else "none"
                        )
                        teams_md = (
                            ", ".join(f"@{_active_owner}/{t}" for t in pending_teams)
                            if pending_teams else "none"
                        )

                        if teams_webhook and teams_unsent:
                            teams_ok = send_teams_notification(
                                teams_webhook,
                                f"⏰ Pending review reminder: PR #{pr_num}",
                                f"**PR:** [{pr_title}]({pr_url})  \n"
                                f"**Age:** {pr_age_hours:.1f}h  \n"
                                f"**Pending reviewers:** {reviewers_md}  \n"
                                f"**Pending teams:** {teams_md}",
                                color="FF8C00",
                            )
                            if teams_ok:
                                state.reminded_teams_prs.add(pr_num)
                                print(
                                    f"  [Monitor] Teams review reminder sent for PR #{pr_num}.",
                                    file=sys.stderr,
                                )

                        if email_unsent:
                            recipients = _resolve_outlook_recipients(pending_reviewers)
                            if recipients:
                                subject = f"PR #{pr_num} pending review for {pr_age_hours:.0f}h"
                                body = (
                                    f"PR #{pr_num}: {pr_title}\n"
                                    f"Repository: {_active_owner}/{_active_repo}\n"
                                    f"URL: {pr_url}\n"
                                    f"Age: {pr_age_hours:.1f} hours\n"
                                    f"Pending reviewers: {', '.join(pending_reviewers) if pending_reviewers else 'none'}\n"
                                    f"Pending teams: {', '.join(pending_teams) if pending_teams else 'none'}\n"
                                )
                                email_ok = send_outlook_email_notification(subject, body, recipients)
                                if email_ok:
                                    state.reminded_email_prs.add(pr_num)
                                    print(
                                        f"  [Monitor] Outlook reminder sent for PR #{pr_num} to {len(recipients)} recipient(s).",
                                        file=sys.stderr,
                                    )
                            else:
                                print(
                                    f"  [Monitor] No Outlook recipients resolved for PR #{pr_num}; set OUTLOOK_REMINDER_TO or OUTLOOK_REVIEWER_EMAIL_MAP_JSON.",
                                    file=sys.stderr,
                                )

                # ── Jenkins: detect and report new failures ──────────────────────
                if jenkins_enabled:
                    state.reported_failures.setdefault(_key, set())
                    try:
                        jf_list = detect_jenkins_failures(
                            _active_owner, _active_repo, pr_num, token,
                            jenkins_url, jenkins_job_path, jenkins_user, jenkins_token_val,
                        )
                        for jf in jf_list:
                            if jf.check_name not in state.reported_failures[_key]:
                                new_failures += 1
                                _body = (
                                    f"## 🔴 Jenkins CI Failure Detected\n\n"
                                    f"**Check:** `{jf.check_name}`  \n"
                                    f"**Conclusion:** `{jf.conclusion}`  \n"
                                    f"**Build URL:** {jf.build_url}  \n"
                                    f"**Browser:** [{jf.jenkins_login_url}]"
                                    f"({jf.jenkins_login_url})\n\n"
                                )
                                if jf.failure_hits:
                                    _body += "**Top failure hits:**\n```text\n"
                                    for hit in jf.failure_hits[:5]:
                                        _body += f"[{hit.line_no}] ({hit.kind}) {hit.headline}\n"
                                    _body += "```\n"
                                elif jf.error_summary:
                                    _body += f"```text\n{jf.error_summary[:800]}\n```\n"
                                _body += "\n_Auto-detected by copilot-pr-monitor._"
                                post_issue_comment(
                                    _active_owner, _active_repo, pr_num, _body, token
                                )
                                state.reported_failures[_key].add(jf.check_name)
                                if teams_webhook:
                                    send_teams_notification(
                                        teams_webhook,
                                        f"❌ Jenkins Failure: PR #{pr_num}",
                                        f"**Check:** `{jf.check_name}`  \n"
                                        f"**Status:** `{jf.conclusion}`  \n"
                                        f"**PR:** [{pr_title}]({pr_url})  \n"
                                        f"[Open Build]({jf.build_url})",
                                        color="FF0000",
                                    )
                                print(
                                    f"  [Monitor] Jenkins failure reported: "
                                    f"PR #{pr_num} / {jf.check_name}",
                                    file=sys.stderr,
                                )

                        # ── Auto-fix version file if CI is failing for that reason ──
                        if jf_list:
                            all_hits = [hit for jf in jf_list for hit in jf.failure_hits]
                            _head_sha_mon = fetch_pr_head_sha(
                                _active_owner, _active_repo, pr_num, token
                            ) or ""
                            _cr_mon = (
                                fetch_check_runs(_active_owner, _active_repo, _head_sha_mon, token)
                                if _head_sha_mon else []
                            )
                            if is_version_outdated_ci_failure(_cr_mon, all_hits):
                                _mon_pr_data = pr_data  # already in scope from outer for-loop
                                _mon_base = (
                                    ((_mon_pr_data.get("base") or {}).get("ref") or "master")
                                    .strip() or "master"
                                )
                                _mon_pr_branch = str(
                                    (_mon_pr_data.get("head") or {}).get("ref") or ""
                                ).strip()
                                if _mon_pr_branch:
                                    print(
                                        f"  [Monitor] Version-outdated CI failure detected "
                                        f"on PR #{pr_num}. Attempting auto-sync...",
                                        file=sys.stderr,
                                    )
                                    _mon_drift = evaluate_pr_version_drift(
                                        owner=_active_owner,
                                        repo=_active_repo,
                                        base_branch=_mon_base,
                                        pr_branch=_mon_pr_branch,
                                        token=token,
                                    )
                                    _mon_master_ver = _master_version_txt_snapshot(
                                        _active_owner, _active_repo, "master", token
                                    )
                                    if _mon_master_ver:
                                        _mon_drift["base"] = _mon_master_ver
                                        _mon_drift["outdated"] = True
                                        _mon_pr_ver = detect_version_for_ref(
                                            _active_owner, _active_repo, _mon_pr_branch, token
                                        )
                                        _mon_drift["pr"] = _mon_pr_ver
                                        _mon_drift["target_owner"] = _active_owner
                                        _mon_drift["target_repo"] = _active_repo
                                    if _mon_drift.get("outdated"):
                                        _mon_sync = sync_latest_version_file_to_pr_branch(
                                            drift=_mon_drift,
                                            owner=_active_owner,
                                            repo=_active_repo,
                                            base_branch="master",
                                            pr_branch=_mon_pr_branch,
                                            token=token,
                                            increment_minor_from_master=True,
                                        )
                                        if _mon_sync.get("applied"):
                                            _synced_ver = (
                                                _mon_sync.get("target_version")
                                                or (_mon_sync.get("base") or _mon_master_ver or {}).get("version")
                                                or "?"
                                            )
                                            print(
                                                f"  [Monitor] Version file synced on PR #{pr_num} "
                                                f"→ {_synced_ver}.",
                                                file=sys.stderr,
                                            )
                                            post_issue_comment(
                                                _active_owner, _active_repo, pr_num,
                                                "## ✅ Version File Auto-Synced\n\n"
                                                "CI checks were failing because the version file "
                                                "was outdated. Synced from master version.txt + minor bump on "
                                                f"`{_mon_base}`.\n\n"
                                                f"- **Version file:** "
                                                f"`{(_mon_drift.get('base') or {}).get('file', '?')}`\n"
                                                f"- **New version:** `{_synced_ver}`\n"
                                                f"- **Commit:** {_mon_sync.get('commit_sha', 'N/A')}\n\n"
                                                "_Auto-fixed by copilot-pr-monitor. "
                                                "Re-run CI to verify._",
                                                token,
                                            )
                                            if teams_webhook:
                                                send_teams_notification(
                                                    teams_webhook,
                                                    f"🔧 Version File Auto-Synced: PR #{pr_num}",
                                                    f"**PR:** [{pr_title}]({pr_url})  \n"
                                                    f"**New version:** `{_synced_ver}`  \n"
                                                    f"CI was failing due to outdated version file — "
                                                    f"auto-synced from `{_mon_base}`.",
                                                    color="00B050",
                                                )
                                        else:
                                            print(
                                                f"  [Monitor] Version sync failed PR #{pr_num}: "
                                                f"{_mon_sync.get('reason', 'unknown')}",
                                                file=sys.stderr,
                                            )
                    except RuntimeError as exc:
                        print(
                            f"  [Monitor] Jenkins check failed PR #{pr_num}: {exc}",
                            file=sys.stderr,
                        )

            save_monitor_state(state)
            print(
                f"[Monitor] Cycle {cycle} complete — "
                f"new PRs: {new_prs}, new comments: {new_comments_total}, "
                f"new Jenkins failures: {new_failures}. "
                f"Sleeping {interval}s...",
                file=sys.stderr,
            )
            time.sleep(interval)

    except KeyboardInterrupt:
        save_monitor_state(state)
        print(
            f"\n[Monitor] Stopped after {cycle} cycle(s). "
            f"State saved to {_MONITOR_STATE_FILE}",
            file=sys.stderr,
        )
        return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Fetch GitHub PR comments and produce a structured resolution report."
    )
    parser.add_argument("--owner", required=False, help="GitHub repository owner")
    parser.add_argument("--repo", required=False, help="GitHub repository name")
    parser.add_argument("--pr", required=False, type=int, help="Pull request number")
    parser.add_argument(
        "--token-env",
        default="GITHUB_TOKEN",
        help="Environment variable containing GitHub token (default: GITHUB_TOKEN)",
    )
    parser.add_argument(
        "--include-non-copilot",
        action="store_true",
        help="Compatibility flag. Generic comments are included by default.",
    )
    parser.add_argument(
        "--copilot-only",
        action="store_true",
        help="Include only Copilot-authored comments",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Output markdown file path (default: copilot-pr-resolution-<pr>.md)",
    )
    parser.add_argument(
        "--dummy",
        action="store_true",
        help="Run in dummy mode with sample comments (no GitHub API call)",
    )
    parser.add_argument(
        "--no-ai",
        action="store_true",
        help="Disable Azure OpenAI resolution generation and produce a static template report",
    )
    # Copilot comment auto-reply
    parser.add_argument(
        "--post-replies",
        action="store_true",
        help="Post AI-generated reply back to GitHub for actionable PR review comments",
    )
    parser.add_argument(
        "--resolve-threads",
        action="store_true",
        help=(
            "After posting a reply, mark the review thread as resolved on GitHub "
            "(requires --post-replies; uses GitHub GraphQL API)"
        ),
    )
    parser.add_argument(
        "--jenkins-url",
        default=None,
        help="Jenkins base URL, e.g. https://jenkins.corp:8443  (env: JENKINS_URL)",
    )
    parser.add_argument(
        "--jenkins-job-path",
        default=None,
        help="Jenkins job path template with {pr} placeholder  (env: JENKINS_JOB_PATH)",
    )
    parser.add_argument(
        "--jenkins-user",
        default=None,
        help="Jenkins username for Basic Auth  (env: JENKINS_USER)",
    )
    parser.add_argument(
        "--jenkins-token",
        default=None,
        help="Jenkins API token or password  (env: JENKINS_TOKEN)",
    )
    parser.add_argument(
        "--no-jenkins",
        action="store_true",
        help="Skip Jenkins CI failure detection entirely",
    )
    parser.add_argument(
        "--scan-open",
        action="store_true",
        help=(
            "Scan ALL open PRs in the repo for Jenkins failures and produce a "
            "jenkins-scan-report.md (no --pr required)"
        ),
    )
    parser.add_argument(
        "--auto-resolve",
        action="store_true",
        help=(
            "Shorthand for --post-replies --resolve-threads --resolve-all-comments: "
            "analyze Copilot and reviewer comments, post AI replies, and mark threads resolved."
        ),
    )
    parser.add_argument(
        "--with-code-context",
        action="store_true",
        help=(
            "Fetch the actual file content from GitHub for each actionable comment and "
            "embed it in the AI prompt for richer, code-aware resolutions."
        ),
    )
    parser.add_argument(
        "--apply-pr-fixes",
        action="store_true",
        help=(
            "Apply AI-generated code fixes directly to PR branch files via GitHub API. "
            "Requires --with-code-context and explicit auto-resolution approval."
        ),
    )
    parser.add_argument(
        "--resolve-all-comments",
        action="store_true",
        help=(
            "Post AI-generated replies for ALL reviewer comments (Copilot and human), "
            "not just Copilot-authored ones. Requires --post-replies."
        ),
    )
    parser.add_argument(
        "--notify-approvers",
        action="store_true",
        help=(
            "Post a structured alert comment on the PR tagging all requested reviewers "
            "with PR metadata, version info, and open-PR count."
        ),
    )
    parser.add_argument(
        "--show-open-prs",
        action="store_true",
        help="Include an open-PRs summary table (with QA labels) in the report.",
    )
    parser.add_argument(
        "--full-check",
        action="store_true",
        help=(
            "All-in-one mode: open-PRs summary + version + code context + "
            "resolve ALL comments (Copilot + reviewers) + notify approvers."
        ),
    )
    # ── Continuous monitor mode ────────────────────────────────────────────
    parser.add_argument(
        "--monitor",
        action="store_true",
        help=(
            "Continuous monitoring mode: poll GitHub every --interval seconds. "
            "Auto-detects new PRs, new comments, and Jenkins failures. "
            "Acts on each automatically (AI resolve, alerts, Teams notifications)."
        ),
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=120,
        help="Polling interval in seconds for --monitor mode (default: 120, minimum: 30).",
    )
    parser.add_argument(
        "--reset-monitor-state",
        action="store_true",
        help="Delete monitor-state.json and start fresh (use with --monitor).",
    )
    parser.add_argument(
        "--teams-webhook",
        default=None,
        help=(
            "Microsoft Teams Incoming Webhook URL for alert notifications "
            "(env: TEAMS_WEBHOOK_URL). Used by --monitor and --notify-approvers."
        ),
    )
    parser.add_argument(
        "--daily-alert",
        action="store_true",
        help=(
            "Send a one-shot daily open-PR digest to Microsoft Teams and/or email, "
            "then exit. Reads Teams webhook from --teams-webhook / TEAMS_WEBHOOK_URL "
            "and email settings from OUTLOOK_* environment variables."
        ),
    )
    parser.add_argument(
        "--chat",
        action="store_true",
        help=(
            "Start an interactive AI chatbot session in the terminal. "
            "Ask questions about PRs, code reviews, CI failures, and more. "
            "Requires Azure OpenAI to be configured in .env."
        ),
    )
    parser.add_argument(
        "--qa-autopilot",
        action="store_true",
        help=(
            "QA autopilot mode: monitor QA PRs continuously, include version/open PR details, "
            "auto-resolve comments with code context, detect Jenkins failures, and notify approvers."
        ),
    )
    parser.add_argument(
        "--qa-only",
        action="store_true",
        help="In monitor mode, process only PRs that look like QA/test automation work.",
    )
    parser.add_argument(
        "--confirm-resolve",
        choices=["ask", "yes", "no"],
        default="ask",
        help=(
            "Confirmation strategy when auto-resolution actions are requested: "
            "ask (default), yes (approve), no (deny)."
        ),
    )
    parser.add_argument(
        "--recommendation-only",
        action="store_true",
        help="Force recommendation-only mode (never post replies or resolve review threads).",
    )
    parser.add_argument(
        "--run-validations",
        action="store_true",
        help="Run local validation commands (build, test, lint) before finalizing report.",
    )
    parser.add_argument(
        "--no-validation-retry",
        action="store_true",
        help="Disable one-time retry for failed validation commands.",
    )
    parser.add_argument(
        "--validation-commands",
        nargs="*",
        default=None,
        help="Validation commands to run when --run-validations is set.",
    )
    parser.add_argument(
        "--rollback-batch-id",
        default="",
        help="Rollback a previous auto-resolution batch by batch ID from audit log.",
    )
    parser.add_argument(
        "--rollback-comment-ids",
        default="",
        help=(
            "Comma-separated original PR comment IDs to rollback from the selected batch. "
            "If omitted, the entire batch is rolled back."
        ),
    )
    parser.add_argument(
        "--auto-fix",
        choices=["yes", "no"],
        default="",
        help=(
            "Explicit auto-fix intent. yes: apply auto-fix workflow to resolvable comments. "
            "no: recommendation-only mode with no code/comment mutations."
        ),
    )
    parser.add_argument(
        "--comment-control",
        choices=["ask", "safe", "all"],
        default="ask",
        help=(
            "Comment-wise resolution policy when auto-resolution is approved: "
            "ask (prompt per comment), safe (resolve only safe comments), all (resolve all resolvable)."
        ),
    )
    parser.add_argument(
        "--resolve-all-safe",
        action="store_true",
        help="One-click mode: resolve all safe comments (same as --comment-control safe).",
    )
    parser.add_argument(
        "--code-fix-control",
        choices=["ask", "all", "selected", "skip"],
        default="ask",
        help=(
            "Control how AI-generated PR code fixes are applied after preview: "
            "ask (prompt for Apply all / Apply selected / Skip), all, selected, or skip."
        ),
    )
    parser.add_argument(
        "--sync-version-file",
        action="store_true",
        help=(
            "Directly sync the latest version file from the base branch into the PR branch "
            "without running a full analysis. Useful when CI fails because the version file "
            "is outdated (root cause: pipeline-reported failure in changed modules). "
            "Requires --owner, --repo, --pr."
        ),
    )
    return parser.parse_args()


def prompt_required_text(prompt: str) -> str:
    while True:
        value = input(f"{prompt}: ").strip()
        if value:
            return value
        print("Value is required.", file=sys.stderr)


def prompt_required_pr(prompt: str) -> int:
    while True:
        value = input(f"{prompt}: ").strip()
        try:
            parsed = int(value)
        except ValueError:
            parsed = 0
        if parsed > 0:
            return parsed
        print("Enter a valid positive number.", file=sys.stderr)


def gh_api_get(url: str, token: str) -> List[Dict[str, Any]]:
    req = urllib.request.Request(url)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("X-GitHub-Api-Version", "2022-11-28")

    try:
        with urllib.request.urlopen(req) as resp:
            body = resp.read().decode("utf-8")
            data = json.loads(body)
            if not isinstance(data, list):
                return []
            return data
    except urllib.error.HTTPError as exc:
        err = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"GitHub API error {exc.code} for {url}: {err}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Network error for {url}: {exc}") from exc


def paged_get(base_url: str, token: str, per_page: int = 100) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    page = 1
    while True:
        sep = "&" if "?" in base_url else "?"
        url = f"{base_url}{sep}per_page={per_page}&page={page}"
        batch = gh_api_get(url, token)
        if not batch:
            break
        items.extend(batch)
        if len(batch) < per_page:
            break
        page += 1
    return items


def normalize_text(text: str) -> str:
    text = text.replace("\r\n", "\n").strip()
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text


_AUDIT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "audit")
_AUDIT_LOG_FILE = os.path.join(_AUDIT_DIR, "action-log.jsonl")

_CATEGORY_RULES: List[tuple] = [
    ("Security", re.compile(r"\b(xss|csrf|injection|sql|auth|token|credential|secret|encrypt|decrypt|vulnerab)\b", re.IGNORECASE)),
    ("Bug Fix", re.compile(r"\b(null|none|nil|crash|exception|bug|incorrect|wrong|fail|broken|defect)\b", re.IGNORECASE)),
    ("Performance", re.compile(r"\b(performance|slow|latency|optimi[sz]e|cache|n\+1|expensive|memory leak)\b", re.IGNORECASE)),
    ("Code Quality", re.compile(r"\b(readability|clean|quality|style|maintain|duplica)\b", re.IGNORECASE)),
    ("Refactoring", re.compile(r"\b(refactor|extract|reuse|simplify|modular)\b", re.IGNORECASE)),
    ("Naming Conventions", re.compile(r"\b(rename|naming|name should|variable name|method name)\b", re.IGNORECASE)),
    ("Test Case Updates", re.compile(r"\b(test|unit test|integration test|e2e|regression test|coverage)\b", re.IGNORECASE)),
    ("Documentation Updates", re.compile(r"\b(doc|readme|comment|javadoc|docstring|documentation)\b", re.IGNORECASE)),
]


def ensure_audit_dir() -> None:
    os.makedirs(_AUDIT_DIR, exist_ok=True)


def _risk_from_category(category: str) -> str:
    if category == "Security":
        return "high"
    if category in ("Bug Fix", "Performance"):
        return "medium"
    return "low"


def _category_confidence(body: str, category: str) -> float:
    if not body.strip():
        return 0.2
    lowered = body.lower()
    if category == "Security" and any(k in lowered for k in ("token", "secret", "auth", "injection")):
        return 0.9
    if category == "Bug Fix" and any(k in lowered for k in ("null", "exception", "crash", "broken")):
        return 0.85
    if category == "Test Case Updates" and "test" in lowered:
        return 0.82
    return 0.72


def categorize_comment(body: str) -> str:
    for cat, pat in _CATEGORY_RULES:
        if pat.search(body or ""):
            return cat
    return "Code Quality"


def _comment_fingerprint(comment: Comment) -> str:
    normalized = re.sub(r"\s+", " ", (comment.body or "").strip().lower())
    key = f"{comment.path}|{comment.line}|{normalized}"
    return hashlib.sha1(key.encode("utf-8")).hexdigest()


def _is_conflict_text(a: str, b: str) -> bool:
    pairs = [
        ("use", "remove"),
        ("inline", "extract"),
        ("sync", "async"),
        ("allow", "disallow"),
        ("rename", "keep"),
    ]
    low_a = (a or "").lower()
    low_b = (b or "").lower()
    for left, right in pairs:
        if left in low_a and right in low_b:
            return True
        if right in low_a and left in low_b:
            return True
    return False


def build_comment_insights(comments: List[Comment]) -> List[CommentInsight]:
    insights: List[CommentInsight] = []
    first_by_fp: Dict[str, int] = {}

    for c in comments:
        category = categorize_comment(c.body)
        confidence = _category_confidence(c.body, category)
        risk = _risk_from_category(category)
        from_human = not is_copilot_author(c.author)
        requires_manual = from_human and risk == "high"
        resolvable = not requires_manual
        priority = 1 if from_human else 2

        insight = CommentInsight(
            comment=c,
            category=category,
            confidence=confidence,
            risk=risk,
            resolvable=resolvable,
            requires_manual=requires_manual,
            priority=priority,
        )

        fp = _comment_fingerprint(c)
        if fp in first_by_fp:
            insight.duplicate_of = first_by_fp[fp]
            insight.resolvable = False
            insight.requires_manual = True
        else:
            first_by_fp[fp] = c.id

        insights.append(insight)

    for i, left in enumerate(insights):
        for j, right in enumerate(insights):
            if i >= j:
                continue
            same_spot = (
                left.comment.path == right.comment.path
                and left.comment.line == right.comment.line
            )
            similar = difflib.SequenceMatcher(
                None,
                (left.comment.body or "").lower(),
                (right.comment.body or "").lower(),
            ).ratio() > 0.8
            if same_spot and (similar or _is_conflict_text(left.comment.body, right.comment.body)):
                if _is_conflict_text(left.comment.body, right.comment.body):
                    left.conflicts_with.append(right.comment.id)
                    right.conflicts_with.append(left.comment.id)
                    left.resolvable = False
                    right.resolvable = False
                    left.requires_manual = True
                    right.requires_manual = True

    return insights


def fetch_pr_files(owner: str, repo: str, pr: int, token: str) -> List[PRFileChange]:
    url = f"https://api.github.com/repos/{owner}/{repo}/pulls/{pr}/files"
    raw = paged_get(url, token)
    out: List[PRFileChange] = []
    for item in raw:
        out.append(PRFileChange(
            filename=str(item.get("filename") or ""),
            status=str(item.get("status") or "modified"),
            additions=int(item.get("additions") or 0),
            deletions=int(item.get("deletions") or 0),
            changes=int(item.get("changes") or 0),
            patch=str(item.get("patch") or ""),
        ))
    return out


def analyze_pr_files(files: List[PRFileChange]) -> Dict[str, Any]:
    modules = sorted({f.filename.split("/")[0] if "/" in f.filename else "root" for f in files})
    added = [f for f in files if f.status == "added"]
    removed = [f for f in files if f.status == "removed"]
    modified = [f for f in files if f.status == "modified"]
    test_touched = [
        f for f in files
        if re.search(r"(^|/)(test|tests|__tests__)/|(_test\.|\.spec\.)", f.filename, re.IGNORECASE)
    ]
    dependency_touched = [
        f for f in files
        if os.path.basename(f.filename) in (
            "package.json", "package-lock.json", "requirements.txt", "pom.xml", "build.gradle",
            "build.gradle.kts", "pyproject.toml", "Pipfile", "poetry.lock"
        )
    ]
    total_changes = sum(f.changes for f in files)
    risk = "low"
    if total_changes > 1200 or any(f.filename.startswith("security/") for f in files):
        risk = "high"
    elif total_changes > 350 or dependency_touched:
        risk = "medium"
    return {
        "total_files": len(files),
        "total_changes": total_changes,
        "added": len(added),
        "removed": len(removed),
        "modified": len(modified),
        "modules": modules,
        "file_paths": [f.filename for f in files if f.filename],
        "dependency_files": [f.filename for f in dependency_touched],
        "test_files": [f.filename for f in test_touched],
        "risk": risk,
    }


def summarize_insights(insights: List[CommentInsight]) -> Dict[str, Any]:
    cat_counts: Dict[str, int] = defaultdict(int)
    dupes = 0
    conflicts = 0
    resolvable = 0
    manual = 0
    high_risk = 0

    for ins in insights:
        cat_counts[ins.category] += 1
        if ins.duplicate_of is not None:
            dupes += 1
        if ins.conflicts_with:
            conflicts += 1
        if ins.resolvable:
            resolvable += 1
        if ins.requires_manual:
            manual += 1
        if ins.risk == "high":
            high_risk += 1

    overall_risk = "low"
    if high_risk > 0 or conflicts > 0:
        overall_risk = "high"
    elif manual > 0:
        overall_risk = "medium"

    return {
        "total": len(insights),
        "resolvable": resolvable,
        "manual": manual,
        "duplicates": dupes,
        "conflicts": conflicts,
        "category_counts": dict(sorted(cat_counts.items())),
        "risk": overall_risk,
    }


def _calc_pr_age_hours(pr_data: Dict[str, Any]) -> float:
    created = str(pr_data.get("created_at") or "").strip()
    if not created:
        return 0.0
    try:
        dt = datetime.strptime(created, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        delta = datetime.now(timezone.utc) - dt
        return round(max(0.0, delta.total_seconds() / 3600.0), 2)
    except ValueError:
        return 0.0


def build_governance_verdict(
    insight_summary: Dict[str, Any],
    pr_analysis: Dict[str, Any],
    jenkins_failures: List[JenkinsFailure],
    validations: List[ValidationResult],
) -> GovernanceVerdict:
    score = 0
    reasons: List[str] = []

    risk = str((insight_summary or {}).get("risk", "low")).lower()
    if risk == "high":
        score += 45
        reasons.append("High-risk review comments detected")
    elif risk == "medium":
        score += 22
        reasons.append("Medium-risk review comments detected")

    conflicts = int((insight_summary or {}).get("conflicts", 0) or 0)
    if conflicts:
        score += 20
        reasons.append(f"Conflicting reviewer guidance ({conflicts})")

    manual = int((insight_summary or {}).get("manual", 0) or 0)
    if manual:
        score += min(20, manual * 3)
        reasons.append(f"Manual-review-required comments ({manual})")

    pr_risk = str((pr_analysis or {}).get("risk", "low")).lower()
    if pr_risk == "high":
        score += 18
        reasons.append("Large/high-impact PR diff")
    elif pr_risk == "medium":
        score += 10
        reasons.append("Moderate-impact PR diff")

    if jenkins_failures:
        score += min(25, 10 + len(jenkins_failures) * 3)
        reasons.append(f"CI/Jenkins failures detected ({len(jenkins_failures)})")

    if validations:
        failed = [v for v in validations if not v.passed]
        if failed:
            score += min(25, 10 + len(failed) * 4)
            reasons.append(f"Validation failures detected ({len(failed)})")

    score = max(0, min(100, score))
    if score >= 70:
        severity = "high"
        recommendation = "Block merge"
        auto_fix_scope = "suggest-only"
    elif score >= 40:
        severity = "medium"
        recommendation = "Needs manual review"
        auto_fix_scope = "safe-only"
    else:
        severity = "low"
        recommendation = "Safe to merge"
        auto_fix_scope = "safe-only"

    return GovernanceVerdict(
        risk_score=score,
        severity=severity,
        recommendation=recommendation,
        auto_fix_scope=auto_fix_scope,
        reasons=reasons,
    )


def render_executive_section(
    verdict: GovernanceVerdict,
    pr_data: Dict[str, Any],
    open_pr_count: int,
    pending_reviewers: List[str],
) -> str:
    pr_title = str(pr_data.get("title") or "(no title)")
    pr_owner = str((pr_data.get("user") or {}).get("login") or "unknown")
    changed_files = str(pr_data.get("changed_files") or "?")
    age_hours = _calc_pr_age_hours(pr_data)

    lines = [
        "## Executive Summary",
        "",
        f"- PR title: {pr_title}",
        f"- PR owner: @{pr_owner}",
        f"- Changed files: {changed_files}",
        f"- Open PRs in repository: {open_pr_count}",
        f"- Aging duration: {age_hours}h",
        f"- Pending reviewers: {', '.join('@' + r for r in pending_reviewers) if pending_reviewers else 'none'}",
        f"- Risk score: {verdict.risk_score}/100 ({verdict.severity.upper()})",
        f"- Auto-fix policy: {verdict.auto_fix_scope}",
        f"- Recommendation: **{verdict.recommendation}**",
        "",
        "### Decision Drivers",
    ]
    if verdict.reasons:
        lines.extend(f"- {r}" for r in verdict.reasons)
    else:
        lines.append("- No major risk drivers detected")
    return "\n".join(lines)


def run_validations_with_retry(commands: List[str], retry_once: bool = True) -> tuple[List[ValidationResult], bool, bool]:
    first = run_validations(commands)
    if all(v.passed for v in first):
        return first, False, True

    if not retry_once:
        return first, False, False

    failed_cmds = [v.name for v in first if not v.passed]
    retry = run_validations(failed_cmds)
    retry_map = {r.name: r for r in retry}

    merged: List[ValidationResult] = []
    for v in first:
        if v.passed:
            merged.append(v)
            continue
        r = retry_map.get(v.name)
        if r is None:
            merged.append(v)
            continue
        merged.append(ValidationResult(
            name=v.name,
            passed=r.passed,
            output=(
                f"[attempt-1]\n{v.output or '(no output)'}\n\n"
                f"[attempt-2]\n{r.output or '(no output)'}"
            )[:4000],
        ))

    return merged, True, all(v.passed for v in merged)


def rollback_action_batch_objects(batch: ActionBatch, token: str) -> bool:
    """Rollback currently tracked AI actions without requiring persisted batch-completed event."""
    ok = True
    for cid in batch.posted_review_comment_ids:
        url = f"https://api.github.com/repos/{batch.owner}/{batch.repo}/pulls/comments/{cid}"
        ok = _gh_delete(url, token) and ok
    for cid in batch.posted_issue_comment_ids:
        url = f"https://api.github.com/repos/{batch.owner}/{batch.repo}/issues/comments/{cid}"
        ok = _gh_delete(url, token) and ok
    for tid in batch.resolved_thread_ids:
        ok = undo_resolve_review_thread(tid, token) and ok

    for upd in reversed(batch.code_updates):
        path = str(upd.get("path") or "")
        branch = str(upd.get("branch") or "")
        old_b64 = str(upd.get("old_content_b64") or "")
        if not (path and branch and old_b64):
            ok = False
            continue
        try:
            old_content = base64.b64decode(old_b64.encode("ascii")).decode("utf-8", errors="replace")
        except (ValueError, UnicodeDecodeError):
            ok = False
            continue
        restored = restore_file_content_on_branch(
            owner=batch.owner,
            repo=batch.repo,
            path=path,
            branch=branch,
            old_content=old_content,
            token=token,
            commit_message=f"Revert AI changes for {path} ({batch.batch_id})",
        )
        ok = restored and ok

    post_issue_comment(
        batch.owner,
        batch.repo,
        batch.pr,
        "Reverted AI-applied changes as per user request.",
        token,
    )
    return ok


def _is_yes(text: str) -> bool:
    return text.strip().lower() in ("y", "yes")


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    val = raw.strip().lower()
    if val in ("1", "true", "yes", "y", "on"):
        return True
    if val in ("0", "false", "no", "n", "off"):
        return False
    return default


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        return float(raw.strip())
    except ValueError:
        return default


def _short_comment_summary(body: str, path: str, comment_id: int) -> str:
    first = (body or "").strip().splitlines()
    text = first[0] if first else "requested fix"
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > 64:
        text = text[:61].rstrip() + "..."
    if not text:
        text = f"comment {comment_id} on {path}"
    return text


def build_diff_preview(path: str, original: str, updated: str, max_lines: int = 180) -> str:
    diff_lines = list(difflib.unified_diff(
        original.splitlines(),
        updated.splitlines(),
        fromfile=f"a/{path}",
        tofile=f"b/{path}",
        lineterm="",
    ))
    if len(diff_lines) > max_lines:
        keep = diff_lines[:max_lines]
        keep.append(f"... diff truncated ({len(diff_lines) - max_lines} more line(s))")
        diff_lines = keep
    return "\n".join(diff_lines)


def resolve_code_fix_control_mode(requested_mode: str) -> str:
    if requested_mode in ("all", "selected", "skip"):
        return requested_mode
    if not sys.stdin.isatty():
        print(
            "[Code Fix] Non-interactive run detected. Defaulting to 'skip' for PR branch code updates.",
            file=sys.stderr,
        )
        return "skip"
    print(
        "\nCode-fix apply strategy (after diff preview):\n"
        "  1) Apply all changes\n"
        "  2) Apply selected changes\n"
        "  3) Skip code changes",
        file=sys.stderr,
    )
    while True:
        ans = input("Choose [1/2/3]: ").strip().lower()
        if ans in ("1", "all", "a"):
            return "all"
        if ans in ("2", "selected", "s"):
            return "selected"
        if ans in ("3", "skip", "k", "n", "no"):
            return "skip"
        print("Please enter 1, 2, or 3.", file=sys.stderr)


def resolve_user_confirmation(
    auto_actions_requested: bool,
    confirm_mode: str,
    insight_summary: Dict[str, Any],
) -> bool:
    if not auto_actions_requested:
        return False
    if confirm_mode == "yes":
        return True
    if confirm_mode == "no":
        return False
    # Ask interactively when possible; otherwise default to safe no.
    if not sys.stdin.isatty():
        print(
            "[Confirm] Non-interactive run detected. Auto-resolution disabled unless --confirm-resolve yes is provided.",
            file=sys.stderr,
        )
        return False

    print(
        "Review comments detected. Do you want the tool to auto-resolve applicable comments?",
        file=sys.stderr,
    )
    print(
        f"  Total={insight_summary.get('total', 0)} | Resolvable={insight_summary.get('resolvable', 0)} "
        f"| Manual={insight_summary.get('manual', 0)} | Risk={insight_summary.get('risk', 'low').upper()}",
        file=sys.stderr,
    )
    ans = input("Type Yes or No: ").strip()
    return _is_yes(ans)


def _is_safe_comment(insight: CommentInsight) -> bool:
    return bool(
        insight.resolvable
        and not insight.requires_manual
        and insight.risk != "high"
        and insight.confidence >= 0.75
        and not insight.conflicts_with
        and insight.duplicate_of is None
    )


def prompt_comment_action(insight: CommentInsight) -> str:
    c = insight.comment
    location = f"{c.path}:{c.line}" if c.line else c.path
    print("\n[Comment Decision]", file=sys.stderr)
    print(f"  ID         : {c.id}", file=sys.stderr)
    print(f"  Author     : {c.author}", file=sys.stderr)
    print(f"  Location   : {location}", file=sys.stderr)
    print(f"  Category   : {insight.category}", file=sys.stderr)
    print(f"  Confidence : {insight.confidence:.2f}", file=sys.stderr)
    print(f"  Risk       : {insight.risk.upper()}", file=sys.stderr)
    print(f"  Safe       : {'yes' if _is_safe_comment(insight) else 'no'}", file=sys.stderr)
    print(f"  Comment    : {(c.body or '').splitlines()[0][:180]}", file=sys.stderr)
    while True:
        ans = input("Resolve this comment? [y]es / [n]o / [s]kip: ").strip().lower()
        if ans in ("y", "yes"):
            return "resolve"
        if ans in ("n", "no", "s", "skip"):
            return "skip"
        print("Please enter y, n, or s.", file=sys.stderr)


def decide_comment_actions(
    insights: List[CommentInsight],
    auto_resolution_approved: bool,
    mode: str,
) -> Dict[int, str]:
    """
    Return per-comment action map {comment_id: 'resolve'|'skip'}.
    mode: ask | safe | all
    """
    decisions: Dict[int, str] = {}

    if not auto_resolution_approved:
        for ins in insights:
            decisions[ins.comment.id] = "skip"
        return decisions

    if mode == "all":
        for ins in insights:
            decisions[ins.comment.id] = "resolve" if ins.resolvable else "skip"
        return decisions

    if mode == "safe":
        for ins in insights:
            decisions[ins.comment.id] = "resolve" if _is_safe_comment(ins) else "skip"
        return decisions

    interactive = sys.stdin.isatty()
    if not interactive:
        print(
            "[Comment Control] Non-interactive run detected. Falling back to safe mode.",
            file=sys.stderr,
        )
        for ins in insights:
            decisions[ins.comment.id] = "resolve" if _is_safe_comment(ins) else "skip"
        return decisions

    for ins in insights:
        decisions[ins.comment.id] = prompt_comment_action(ins)
    return decisions


def enforce_context_requirements_for_actions(
    decisions: Dict[int, str],
    insights: List[CommentInsight],
    pr_analysis: Dict[str, Any],
    owner: str,
    repo: str,
    pr_branch: str,
    token: str,
    with_code_context: bool,
    is_dummy: bool,
    head_owner: str = "",
    head_repo: str = "",
) -> tuple[Dict[int, str], List[str]]:
    """Downgrade resolve decisions to skip when complete PR/file context is not available."""
    warnings: List[str] = []
    out = dict(decisions)
    insight_by_id = {i.comment.id: i for i in insights}

    if is_dummy:
        warnings.append("Dummy mode: complete PR context validation is simulated; no remote actions are executed.")
        return out, warnings

    total_files = int(pr_analysis.get("total_files") or 0)
    if total_files <= 0:
        warnings.append("PR file diff context unavailable; auto-resolution downgraded to recommendation-only.")
        for cid, action in out.items():
            if action == "resolve":
                out[cid] = "skip"
        return out, warnings

    if not with_code_context or not pr_branch:
        warnings.append("File code-context was not available; comments requiring file-level fixes were skipped.")
        for cid, action in list(out.items()):
            ins = insight_by_id.get(cid)
            if not ins or action != "resolve":
                continue
            if ins.comment.path not in ("(general)", "(unknown file)"):
                out[cid] = "skip"
        return out, warnings

    for cid, action in list(out.items()):
        if action != "resolve":
            continue
        ins = insight_by_id.get(cid)
        if not ins:
            out[cid] = "skip"
            continue
        c = ins.comment
        if c.path in ("(general)", "(unknown file)"):
            continue
        snippet = fetch_file_snippet(head_owner or owner, head_repo or repo, pr_branch, c.path, c.line, token=token)
        if not snippet:
            out[cid] = "skip"
            warnings.append(f"Comment {cid}: skipped because code snippet/context could not be fetched.")

    return out, warnings


def append_audit_event(event: Dict[str, Any]) -> None:
    ensure_audit_dir()
    with open(_AUDIT_LOG_FILE, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(event, ensure_ascii=True) + "\n")


def create_action_batch(owner: str, repo: str, pr: int, approved: bool, mode: str) -> ActionBatch:
    batch = ActionBatch(
        batch_id=str(uuid.uuid4()),
        owner=owner,
        repo=repo,
        pr=pr,
        created_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        approved=approved,
        mode=mode,
    )
    append_audit_event({
        "event": "batch-created",
        "batch_id": batch.batch_id,
        "owner": owner,
        "repo": repo,
        "pr": pr,
        "approved": approved,
        "mode": mode,
        "timestamp": batch.created_at,
    })
    return batch


def close_action_batch(batch: ActionBatch) -> None:
    append_audit_event({
        "event": "batch-completed",
        "batch_id": batch.batch_id,
        "owner": batch.owner,
        "repo": batch.repo,
        "pr": batch.pr,
        "posted_review_comment_ids": batch.posted_review_comment_ids,
        "posted_issue_comment_ids": batch.posted_issue_comment_ids,
        "resolved_thread_ids": batch.resolved_thread_ids,
        "updated_files": batch.updated_files,
        "code_updates": batch.code_updates,
        "fixed_comment_ids": batch.fixed_comment_ids,
        "skipped_comment_ids": batch.skipped_comment_ids,
        "reopened_comment_ids": batch.reopened_comment_ids,
        "applied_comment_actions": batch.applied_comment_actions,
        "draft_pr_url": batch.draft_pr_url,
        "draft_pr_number": batch.draft_pr_number,
        "draft_pr_head": batch.draft_pr_head,
        "draft_pr_base": batch.draft_pr_base,
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    })


def _parse_csv_ints(raw: str) -> Set[int]:
    values: Set[int] = set()
    for token in (raw or "").split(","):
        part = token.strip()
        if not part:
            continue
        try:
            parsed = int(part)
        except ValueError as exc:
            raise RuntimeError(f"Invalid numeric ID '{part}' in CSV list.") from exc
        if parsed > 0:
            values.add(parsed)
    return values


def run_validations(commands: List[str]) -> List[ValidationResult]:
    results: List[ValidationResult] = []
    for cmd in commands:
        proc = subprocess.run(
            cmd,
            shell=True,
            check=False,
            capture_output=True,
            text=True,
        )
        output = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
        results.append(ValidationResult(
            name=cmd,
            passed=(proc.returncode == 0),
            output=output.strip()[:2000],
        ))
    return results


def _gh_delete(url: str, token: str) -> bool:
    req = urllib.request.Request(url, method="DELETE")
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status in (200, 202, 204)
    except (urllib.error.HTTPError, urllib.error.URLError):
        return False


def undo_resolve_review_thread(thread_id: str, token: str) -> bool:
    mutation = """
    mutation($threadId:ID!){
      unresolveReviewThread(input:{threadId:$threadId}){
        thread{isResolved}
      }
    }
    """
    payload = json.dumps(
        {"query": mutation, "variables": {"threadId": thread_id}}
    ).encode("utf-8")
    req = urllib.request.Request(
        "https://api.github.com/graphql", data=payload, method="POST"
    )
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return bool(
            (data.get("data") or {})
            .get("unresolveReviewThread", {})
            .get("thread", {})
            .get("isResolved", True)
            is False
        )
    except (urllib.error.HTTPError, urllib.error.URLError, json.JSONDecodeError):
        return False


def rollback_batch(batch_id: str, token: str, selected_comment_ids: Optional[Set[int]] = None) -> bool:
    if not os.path.exists(_AUDIT_LOG_FILE):
        raise RuntimeError("No audit log found. Nothing to rollback.")

    target: Optional[Dict[str, Any]] = None
    with open(_AUDIT_LOG_FILE, encoding="utf-8") as fh:
        for line in fh:
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if event.get("event") == "batch-completed" and event.get("batch_id") == batch_id:
                target = event

    if not target:
        raise RuntimeError(f"Batch {batch_id} not found in audit log.")

    owner = str(target.get("owner") or "")
    repo = str(target.get("repo") or "")
    if not owner or not repo:
        raise RuntimeError("Batch metadata is incomplete.")

    applied_actions = list(target.get("applied_comment_actions", []) or [])

    # Backward-compatible behavior for old batches without per-comment audit mapping.
    if selected_comment_ids and not applied_actions:
        raise RuntimeError(
            "Selective rollback is unavailable for this batch because per-comment audit mapping was not recorded. "
            "Use full batch rollback instead."
        )

    ok = True
    reopened_ids: Set[int] = set()

    if applied_actions:
        action_entries = applied_actions
        if selected_comment_ids:
            action_entries = [
                a for a in applied_actions
                if int((a or {}).get("source_comment_id") or 0) in selected_comment_ids
            ]

        for action in action_entries:
            src_comment_id = int((action or {}).get("source_comment_id") or 0)
            review_reply_id = int((action or {}).get("posted_review_comment_id") or 0)
            issue_reply_id = int((action or {}).get("posted_issue_comment_id") or 0)
            thread_id = str((action or {}).get("resolved_thread_id") or "")

            if review_reply_id > 0:
                url = f"https://api.github.com/repos/{owner}/{repo}/pulls/comments/{review_reply_id}"
                ok = _gh_delete(url, token) and ok
            if issue_reply_id > 0:
                url = f"https://api.github.com/repos/{owner}/{repo}/issues/comments/{issue_reply_id}"
                ok = _gh_delete(url, token) and ok
            if thread_id:
                ok = undo_resolve_review_thread(thread_id, token) and ok
            if src_comment_id > 0:
                reopened_ids.add(src_comment_id)
    else:
        for cid in target.get("posted_review_comment_ids", []):
            url = f"https://api.github.com/repos/{owner}/{repo}/pulls/comments/{cid}"
            ok = _gh_delete(url, token) and ok
        for cid in target.get("posted_issue_comment_ids", []):
            url = f"https://api.github.com/repos/{owner}/{repo}/issues/comments/{cid}"
            ok = _gh_delete(url, token) and ok
        for tid in target.get("resolved_thread_ids", []):
            ok = undo_resolve_review_thread(tid, token) and ok

    pr_num = int(target.get("pr") or 0)
    code_updates = list(target.get("code_updates", []) or [])
    if selected_comment_ids:
        code_updates = [
            upd for upd in code_updates
            if int((upd or {}).get("source_comment_id") or 0) in selected_comment_ids
        ]

    for upd in reversed(code_updates):
        path = str((upd or {}).get("path") or "")
        branch = str((upd or {}).get("branch") or "")
        old_b64 = str((upd or {}).get("old_content_b64") or "")
        if not (path and branch and old_b64):
            ok = False
            continue
        try:
            old_content = base64.b64decode(old_b64.encode("ascii")).decode("utf-8", errors="replace")
        except (ValueError, UnicodeDecodeError):
            ok = False
            continue
        restored = restore_file_content_on_branch(
            owner=owner,
            repo=repo,
            path=path,
            branch=branch,
            old_content=old_content,
            token=token,
            commit_message=f"Revert AI changes for {path} ({batch_id})",
        )
        ok = restored and ok

    if pr_num > 0:
        reopen_suffix = ""
        if reopened_ids:
            reopen_suffix = " Reopened by User: " + ", ".join(str(x) for x in sorted(reopened_ids)) + "."
        post_issue_comment(
            owner,
            repo,
            pr_num,
            "Reverted AI-applied changes as per user request." + reopen_suffix,
            token,
        )

    append_audit_event({
        "event": "batch-rollback",
        "batch_id": batch_id,
        "selected_comment_ids": sorted(selected_comment_ids) if selected_comment_ids else [],
        "reopened_comment_ids": sorted(reopened_ids),
        "success": ok,
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    })
    return ok


def is_copilot_author(login: str) -> bool:
    low = (login or "").lower()
    return any(pattern in low for pattern in COPILOT_LOGIN_PATTERNS)


def to_comment_from_review(item: Dict[str, Any]) -> Comment:
    user = item.get("user") or {}
    return Comment(
        source="review",
        id=int(item.get("id", 0)),
        author=str(user.get("login", "unknown")),
        body=normalize_text(str(item.get("body") or "")),
        path=str(item.get("path") or "(unknown file)"),
        line=item.get("line") if isinstance(item.get("line"), int) else None,
        url=str(item.get("html_url") or ""),
        created_at=str(item.get("created_at") or ""),
    )


def to_comment_from_issue(item: Dict[str, Any]) -> Comment:
    user = item.get("user") or {}
    return Comment(
        source="issue",
        id=int(item.get("id", 0)),
        author=str(user.get("login", "unknown")),
        body=normalize_text(str(item.get("body") or "")),
        path="(general)",
        line=None,
        url=str(item.get("html_url") or ""),
        created_at=str(item.get("created_at") or ""),
    )


def fetch_comments(owner: str, repo: str, pr: int, token: str) -> List[Comment]:
    review_url = f"https://api.github.com/repos/{owner}/{repo}/pulls/{pr}/comments"
    issue_url = f"https://api.github.com/repos/{owner}/{repo}/issues/{pr}/comments"

    review_items = paged_get(review_url, token)
    issue_items = paged_get(issue_url, token)

    comments = [to_comment_from_review(i) for i in review_items]
    comments.extend(to_comment_from_issue(i) for i in issue_items)
    return comments


# ---------------------------------------------------------------------------
# GitHub comment reply & thread resolution helpers
# ---------------------------------------------------------------------------

def extract_suggested_reply(ai_analysis: str) -> str:
    """
    Pull the 'Suggested PR reply' sentence from the AI analysis text.
    Returns an empty string when the section is not found.
    """
    m = re.search(
        r"\*\*Suggested PR reply:\*\*\s*(.+?)(?:\n\n|\Z)",
        ai_analysis,
        re.DOTALL | re.IGNORECASE,
    )
    if m:
        reply = m.group(1).strip()
        # Strip leading quote markers the model sometimes adds
        reply = re.sub(r"^>\s*", "", reply, flags=re.MULTILINE).strip()
        return reply
    return ""


def _gh_post(url: str, body: str, token: str) -> bool:
    """POST *body* (JSON string) to *url* with GitHub auth. Returns True on success."""
    payload = body.encode("utf-8")
    req = urllib.request.Request(url, data=payload, method="POST")
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Content-Type", "application/json")
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status in (200, 201)
    except urllib.error.HTTPError as exc:
        err = exc.read().decode("utf-8", errors="replace")
        print(f"  [GitHub] POST failed {exc.code} → {err[:200]}", file=sys.stderr)
        return False
    except urllib.error.URLError as exc:
        print(f"  [GitHub] Network error: {exc}", file=sys.stderr)
        return False


def _gh_post_json(url: str, body: str, token: str) -> Optional[Dict[str, Any]]:
    payload = body.encode("utf-8")
    req = urllib.request.Request(url, data=payload, method="POST")
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Content-Type", "application/json")
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    try:
        with urllib.request.urlopen(req) as resp:
            raw = resp.read().decode("utf-8")
            if resp.status not in (200, 201):
                return None
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        err = exc.read().decode("utf-8", errors="replace")
        print(f"  [GitHub] POST failed {exc.code} -> {err[:300]}", file=sys.stderr)
        return None
    except urllib.error.URLError as exc:
        print(f"  [GitHub] Network error: {exc}", file=sys.stderr)
        return None
    except json.JSONDecodeError as exc:
        print(f"  [GitHub] Invalid JSON response: {exc}", file=sys.stderr)
        return None


def post_review_comment_reply(
    owner: str, repo: str, pr: int, comment_id: int, body: str, token: str
) -> bool:
    """Reply to an inline PR review comment."""
    url = (
        f"https://api.github.com/repos/{owner}/{repo}"
        f"/pulls/{pr}/comments/{comment_id}/replies"
    )
    return _gh_post(url, json.dumps({"body": body}), token)


def post_review_comment_reply_detailed(
    owner: str, repo: str, pr: int, comment_id: int, body: str, token: str
) -> Optional[int]:
    url = (
        f"https://api.github.com/repos/{owner}/{repo}"
        f"/pulls/{pr}/comments/{comment_id}/replies"
    )
    data = _gh_post_json(url, json.dumps({"body": body}), token)
    if not data:
        return None
    try:
        return int(data.get("id"))
    except (TypeError, ValueError):
        return None


def post_issue_comment(
    owner: str, repo: str, pr: int, body: str, token: str
) -> bool:
    """Post a general comment on a PR (used for issue-sourced comments)."""
    url = f"https://api.github.com/repos/{owner}/{repo}/issues/{pr}/comments"
    return _gh_post(url, json.dumps({"body": body}), token)


def post_issue_comment_detailed(
    owner: str, repo: str, pr: int, body: str, token: str
) -> Optional[int]:
    url = f"https://api.github.com/repos/{owner}/{repo}/issues/{pr}/comments"
    data = _gh_post_json(url, json.dumps({"body": body}), token)
    if not data:
        return None
    try:
        return int(data.get("id"))
    except (TypeError, ValueError):
        return None


def fetch_pr_thread_map(owner: str, repo: str, pr: int, token: str) -> Dict[int, str]:
    """
    Return {comment_database_id: thread_node_id} by querying GitHub GraphQL.
    Used to resolve review threads after posting a reply.
    """
    query = """
    query($owner:String!,$repo:String!,$pr:Int!,$cursor:String){
      repository(owner:$owner,name:$repo){
        pullRequest(number:$pr){
          reviewThreads(first:50,after:$cursor){
            pageInfo{hasNextPage endCursor}
            nodes{
              id isResolved
              comments(first:1){nodes{databaseId}}
            }
          }
        }
      }
    }
    """
    result: Dict[int, str] = {}
    cursor: Optional[str] = None
    while True:
        payload = json.dumps({
            "query": query,
            "variables": {"owner": owner, "repo": repo, "pr": pr, "cursor": cursor},
        }).encode("utf-8")
        req = urllib.request.Request(
            "https://api.github.com/graphql", data=payload, method="POST"
        )
        req.add_header("Authorization", f"Bearer {token}")
        req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except (urllib.error.HTTPError, urllib.error.URLError) as exc:
            print(f"  [GitHub] Warning: thread map fetch failed: {exc}", file=sys.stderr)
            break
        threads = (
            (data.get("data") or {})
            .get("repository", {})
            .get("pullRequest", {})
            .get("reviewThreads", {})
        )
        for node in threads.get("nodes", []):
            thread_id = node.get("id")
            comments = node.get("comments", {}).get("nodes", [])
            if thread_id and comments:
                db_id = comments[0].get("databaseId")
                if db_id:
                    result[int(db_id)] = thread_id
        page = threads.get("pageInfo", {})
        if page.get("hasNextPage"):
            cursor = page.get("endCursor")
        else:
            break
    return result


def resolve_review_thread(thread_id: str, token: str) -> bool:
    """Resolve a GitHub PR review thread via the GraphQL API."""
    mutation = """
    mutation($threadId:ID!){
      resolveReviewThread(input:{threadId:$threadId}){
        thread{isResolved}
      }
    }
    """
    payload = json.dumps(
        {"query": mutation, "variables": {"threadId": thread_id}}
    ).encode("utf-8")
    req = urllib.request.Request(
        "https://api.github.com/graphql", data=payload, method="POST"
    )
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return bool(
            (data.get("data") or {})
            .get("resolveReviewThread", {})
            .get("thread", {})
            .get("isResolved", False)
        )
    except (urllib.error.HTTPError, urllib.error.URLError) as exc:
        print(f"  [GitHub] Warning: thread resolve failed: {exc}", file=sys.stderr)
        return False


# ---------------------------------------------------------------------------
# Repo snapshot: latest PR + version file
# ---------------------------------------------------------------------------

def gh_api_get_object(url: str, token: str) -> Dict[str, Any]:
    """GET a single JSON object from the GitHub API (not a list)."""
    req = urllib.request.Request(url)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return {}
        err = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"GitHub API error {exc.code} for {url}: {err}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Network error for {url}: {exc}") from exc


_VERSION_CANDIDATES = [
    ("package.json",     "json"),
    ("pom.xml",          "xml"),
    ("build.gradle",     "regex"),
    ("build.gradle.kts", "regex"),
    ("setup.py",         "regex"),
    ("pyproject.toml",   "regex"),
    ("VERSION",          "raw"),
    ("version.txt",      "raw"),
]

_VERSION_REGEX = re.compile(r'version\s*[=:]\s*[\'"]?([0-9][^\s\'">,<]+)', re.IGNORECASE)
_POM_VERSION_RE = re.compile(r'<version>\s*([^<\s]+)\s*</version>', re.DOTALL)


def _parse_version(content: str, file_type: str) -> Optional[str]:
    if file_type == "json":
        try:
            return json.loads(content).get("version")
        except (json.JSONDecodeError, AttributeError):
            return None
    if file_type == "xml":
        m = _POM_VERSION_RE.search(content)
        return m.group(1) if m else None
    if file_type == "regex":
        m = _VERSION_REGEX.search(content)
        return m.group(1) if m else None
    if file_type == "raw":
        first = content.strip().splitlines()
        return first[0].strip() if first else None
    return None


def detect_version(owner: str, repo: str, token: str) -> Optional[Dict[str, str]]:
    """Probe common version files and return {file, version} for the first hit."""
    import base64
    for filename, ftype in _VERSION_CANDIDATES:
        url = f"https://api.github.com/repos/{owner}/{repo}/contents/{filename}"
        try:
            data = gh_api_get_object(url, token)
            if not data or data.get("type") != "file":
                continue
            raw = base64.b64decode(data["content"]).decode("utf-8", errors="replace")
            ver = _parse_version(raw, ftype)
            if ver:
                return {"file": filename, "version": ver}
        except (RuntimeError, KeyError):
            continue
    return None


def detect_version_for_ref(
    owner: str, repo: str, ref: str, token: str
) -> Optional[Dict[str, str]]:
    """Probe common version files on a specific ref/branch and return {file, version, ref}."""
    import base64
    for filename, ftype in _VERSION_CANDIDATES:
        url = (
            f"https://api.github.com/repos/{owner}/{repo}/contents/{filename}"
            f"?ref={urllib.parse.quote(ref)}"
        )
        try:
            data = gh_api_get_object(url, token)
            if not data or data.get("type") != "file":
                continue
            raw = base64.b64decode(data["content"]).decode("utf-8", errors="replace")
            ver = _parse_version(raw, ftype)
            if ver:
                return {"file": filename, "version": ver, "ref": ref}
        except (RuntimeError, KeyError):
            continue
    return None


def _version_key(version: str) -> Optional[tuple[List[int], int]]:
    """Build a comparable key for common semantic-like version strings."""
    raw = str(version or "").strip().lower()
    if not raw:
        return None
    if raw.startswith("v"):
        raw = raw[1:]

    nums = [int(x) for x in re.findall(r"\d+", raw)]
    if not nums:
        return None

    # Pre-release should sort lower than stable release.
    prerelease_markers = ("alpha", "beta", "rc", "snapshot", "preview")
    prerelease_rank = 0 if any(m in raw for m in prerelease_markers) else 1
    return nums, prerelease_rank


def compare_versions(current: str, latest: str) -> Optional[int]:
    """Compare versions: -1 current<latest, 0 equal, 1 current>latest, None unknown."""
    left = _version_key(current)
    right = _version_key(latest)
    if not left or not right:
        return None

    l_nums, l_rank = left
    r_nums, r_rank = right
    size = max(len(l_nums), len(r_nums))
    l_pad = l_nums + [0] * (size - len(l_nums))
    r_pad = r_nums + [0] * (size - len(r_nums))

    if l_pad < r_pad:
        return -1
    if l_pad > r_pad:
        return 1
    if l_rank < r_rank:
        return -1
    if l_rank > r_rank:
        return 1
    return 0


def evaluate_pr_version_drift(
    owner: str,
    repo: str,
    base_branch: str,
    pr_branch: str,
    token: str,
    head_owner: str = "",
    head_repo: str = "",
) -> Dict[str, Any]:
    """Check whether PR branch version is behind the base branch version."""
    result: Dict[str, Any] = {
        "checked": False,
        "outdated": False,
        "comparable": False,
        "base": None,
        "pr": None,
        "reason": "",
        "target_owner": head_owner or owner,
        "target_repo": head_repo or repo,
    }

    if not base_branch or not pr_branch:
        result["reason"] = "Missing base/pr branch context"
        return result

    base_ver = detect_version_for_ref(owner, repo, base_branch, token)
    pr_owner = head_owner or owner
    pr_repo = head_repo or repo
    pr_ver = detect_version_for_ref(pr_owner, pr_repo, pr_branch, token)

    result["checked"] = True
    result["base"] = base_ver
    result["pr"] = pr_ver

    if not base_ver:
        result["reason"] = "Base branch version file not found"
        return result
    if not pr_ver:
        result["outdated"] = True
        result["reason"] = "PR branch version file missing"
        return result

    cmp = compare_versions(str(pr_ver.get("version") or ""), str(base_ver.get("version") or ""))
    if cmp is None:
        result["reason"] = "Version format not comparable"
        return result

    result["comparable"] = True
    result["outdated"] = cmp < 0
    result["reason"] = "PR version is behind base version" if cmp < 0 else "PR version is up-to-date"
    return result


def fetch_latest_merged_pr_version(
    owner: str,
    repo: str,
    base_branch: str,
    token: str,
) -> Optional[Dict[str, str]]:
    """Return the version from the most recently merged PR into *base_branch*.

    Checks up to the last 20 merged PRs and returns the highest (latest) version
    found in any of their merge commits' version files. Falls back to reading the
    version file directly from *base_branch* HEAD if no merged-PR version is found.
    """
    import base64

    # Fetch recently merged PRs for the base branch.
    url = (
        f"https://api.github.com/repos/{owner}/{repo}"
        f"/pulls?state=closed&base={urllib.parse.quote(base_branch)}"
        f"&sort=updated&direction=desc&per_page=20"
    )
    try:
        merged_prs = gh_api_get(url, token)
    except RuntimeError:
        merged_prs = []

    best_version: Optional[Dict[str, str]] = None

    for pr_data in merged_prs:
        # Only consider actually merged PRs (not just closed ones).
        if not pr_data.get("merged_at"):
            continue
        merge_sha = str((pr_data.get("merge_commit_sha") or "")).strip()
        if not merge_sha:
            continue
        for filename, ftype in _VERSION_CANDIDATES:
            ver_url = (
                f"https://api.github.com/repos/{owner}/{repo}/contents/{filename}"
                f"?ref={merge_sha}"
            )
            try:
                data = gh_api_get_object(ver_url, token)
                if not data or data.get("type") != "file":
                    continue
                raw = base64.b64decode(data["content"]).decode("utf-8", errors="replace")
                ver = _parse_version(raw, ftype)
                if ver:
                    candidate = {"file": filename, "version": ver, "ref": merge_sha}
                    if best_version is None:
                        best_version = candidate
                    else:
                        cmp = compare_versions(ver, best_version["version"])
                        if cmp is not None and cmp > 0:
                            best_version = candidate
                    break  # found a version file for this PR — move to next PR
            except (RuntimeError, KeyError):
                continue
        if best_version:
            # Return the version from the most recent merged PR that has one.
            break

    if best_version:
        return best_version

    # Fallback: read directly from the base branch HEAD.
    return detect_version_for_ref(owner, repo, base_branch, token)


def is_version_outdated_ci_failure(
    check_runs: List[Dict[str, Any]],
    failure_hits: List[FailureHit],
) -> bool:
    """Return True if any failed CI check or Jenkins failure hit is about a version file.

    Inspects:
    - check-run names / output titles / output summaries for version-related language
    - Jenkins console failure hits whose kind is VERSION_OUTDATED
    """
    version_hint_re = re.compile(
        r"(version\s+(outdated|behind|mismatch|conflict|stale|bump)"
        r"|version\s+already\s+exists"
        r"|please\s+(bump|update)\s+(the\s+)?version"
        r"|version\s+not\s+incremented"
        r"|tag\s+already\s+exists"
        r"|version\s+must\s+be\s+greater"
        r"|SNAPSHOT\s+version\s+not\s+allowed"
        r"|expected\s+version\s+>)",
        re.IGNORECASE,
    )

    for cr in check_runs:
        if cr.get("conclusion") not in ("failure", "timed_out", "action_required"):
            continue
        # Check name
        name = str(cr.get("name") or "")
        if version_hint_re.search(name):
            return True
        # Check output title / summary
        output = cr.get("output") or {}
        for field in ("title", "summary"):
            if version_hint_re.search(str(output.get(field) or "")):
                return True

    for hit in failure_hits:
        if hit.kind == "VERSION_OUTDATED":
            return True
        # Also scan headline text for version language
        if version_hint_re.search(hit.headline):
            return True

    return False


def upsert_file_content_on_branch(
    owner: str,
    repo: str,
    path: str,
    branch: str,
    new_content: str,
    token: str,
    commit_message: str,
    sha: Optional[str] = None,
) -> Optional[Dict[str, str]]:
    """Create or update file contents on a branch via GitHub Contents API."""
    url = f"https://api.github.com/repos/{owner}/{repo}/contents/{urllib.parse.quote(path)}"
    body: Dict[str, Any] = {
        "message": commit_message,
        "content": base64.b64encode(new_content.encode("utf-8")).decode("ascii"),
        "branch": branch,
    }
    if sha:
        body["sha"] = sha
    payload = json.dumps(body).encode("utf-8")

    req = urllib.request.Request(url, data=payload, method="PUT")
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Content-Type", "application/json")
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    try:
        with urllib.request.urlopen(req) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            content = data.get("content") or {}
            commit = data.get("commit") or {}
            new_sha = str(content.get("sha") or "").strip()
            if not new_sha:
                return None
            return {
                "new_sha": new_sha,
                "commit_sha": str(commit.get("sha") or "").strip(),
            }
    except (urllib.error.HTTPError, urllib.error.URLError, json.JSONDecodeError):
        return None


def _bump_minor_version_content(raw_content: str) -> Optional[Dict[str, str]]:
    """Return bumped minor version content from the first version token in text.

    Example: 2.69.0 -> 2.70.0 (patch and lower components reset to 0)
    """
    if not raw_content:
        return None

    lines = raw_content.splitlines(keepends=True)
    if not lines:
        return None

    for idx, line in enumerate(lines):
        match = re.search(r"\d+(?:\.\d+)+", line)
        if not match:
            continue

        old_version = match.group(0)
        parts = [int(part) for part in old_version.split(".")]
        if len(parts) < 2:
            return None

        parts[1] += 1
        for pos in range(2, len(parts)):
            parts[pos] = 0

        new_version = ".".join(str(part) for part in parts)
        lines[idx] = line[:match.start()] + new_version + line[match.end():]
        return {
            "old_version": old_version,
            "new_version": new_version,
            "content": "".join(lines),
        }

    return None


def _master_version_txt_snapshot(
    owner: str,
    repo: str,
    base_branch: str,
    token: str,
) -> Optional[Dict[str, str]]:
    """Return version metadata from master version.txt for sync workflows."""
    src = fetch_file_content_and_sha(owner, repo, base_branch, "version.txt", token)
    if not src:
        return None
    bumped = _bump_minor_version_content(src["content"])
    if not bumped:
        return None
    return {
        "file": "version.txt",
        "version": bumped["new_version"],
        "ref": base_branch,
        "master_version": bumped["old_version"],
    }


def sync_latest_version_file_to_pr_branch(
    drift: Dict[str, Any],
    owner: str,
    repo: str,
    base_branch: str,
    pr_branch: str,
    token: str,
    action_batch: Optional[ActionBatch] = None,
    increment_minor_from_master: bool = False,
) -> Dict[str, Any]:
    """Sync version file to PR branch, optionally bumping minor from master version.txt."""
    result = dict(drift)
    result["applied"] = False
    result["commit_sha"] = ""

    base = drift.get("base") or {}
    base_path = str(base.get("file") or "").strip()
    target_owner = str(drift.get("target_owner") or owner).strip()
    target_repo = str(drift.get("target_repo") or repo).strip()
    if not base_path:
        result["reason"] = "Cannot sync: base version file path unavailable"
        return result

    src = fetch_file_content_and_sha(owner, repo, base_branch, base_path, token)
    if not src:
        result["reason"] = "Cannot sync: unable to read base version file content"
        return result

    existing = fetch_file_content_and_sha(target_owner, target_repo, pr_branch, base_path, token)
    old_content = existing["content"] if existing else ""
    old_sha = existing["sha"] if existing else None

    new_content = src["content"]
    commit_message = f"Sync latest version file from {base_branch}: {base_path}"

    if increment_minor_from_master and base_path.lower().replace("\\", "/") == "version.txt":
        bumped = _bump_minor_version_content(src["content"])
        if not bumped:
            result["reason"] = "Cannot sync: failed to parse master version.txt for minor bump"
            return result
        new_content = bumped["content"]
        result["base"] = {
            "file": base_path,
            "version": bumped["new_version"],
            "ref": base_branch,
        }
        result["master_version"] = bumped["old_version"]
        result["target_version"] = bumped["new_version"]
        commit_message = (
            f"Bump version.txt from master {bumped['old_version']} to {bumped['new_version']}"
        )

    if old_content == new_content:
        result["reason"] = "Version file already up to date"
        return result

    updated = upsert_file_content_on_branch(
        owner=target_owner,
        repo=target_repo,
        path=base_path,
        branch=pr_branch,
        new_content=new_content,
        token=token,
        commit_message=commit_message,
        sha=old_sha,
    )
    if not updated:
        result["reason"] = "Cannot sync: GitHub file update failed"
        return result

    result["applied"] = True
    result["commit_sha"] = str(updated.get("commit_sha") or "")
    if increment_minor_from_master:
        result["reason"] = "Version file updated from master version + minor bump"
    else:
        result["reason"] = "Version file synced from base branch"

    if action_batch is not None:
        action_batch.updated_files.append(base_path)
        action_batch.code_updates.append({
            "source_comment_id": "0",
            "path": base_path,
            "branch": pr_branch,
            "old_sha": old_sha or "",
            "new_sha": updated.get("new_sha", ""),
            "old_content_b64": base64.b64encode(old_content.encode("utf-8")).decode("ascii"),
            "new_content_b64": base64.b64encode(new_content.encode("utf-8")).decode("ascii"),
            "commit_sha": result["commit_sha"],
        })

    return result


def fetch_latest_pr(owner: str, repo: str, token: str) -> Optional[Dict[str, Any]]:
    """Return the most recently created PR (any state) or None."""
    url = (
        f"https://api.github.com/repos/{owner}/{repo}"
        f"/pulls?state=all&sort=created&direction=desc&per_page=1"
    )
    try:
        items = gh_api_get(url, token)
        return items[0] if items else None
    except RuntimeError:
        return None


def fetch_repo_snapshot(owner: str, repo: str, token: str) -> Dict[str, Any]:
    """Return latest-PR and version-file info for a repo."""
    print(f"  [Snapshot] Fetching repo info for {owner}/{repo} ...", file=sys.stderr)
    latest_pr = fetch_latest_pr(owner, repo, token)
    version   = detect_version(owner, repo, token)
    return {"latest_pr": latest_pr, "version": version}


# ---------------------------------------------------------------------------
# Code-context helpers for Copilot comment auto-resolution
# ---------------------------------------------------------------------------

def fetch_pr_branch(owner: str, repo: str, pr: int, token: str) -> Optional[str]:
    """Return the head branch name for a PR."""
    data = gh_api_get_object(
        f"https://api.github.com/repos/{owner}/{repo}/pulls/{pr}", token
    )
    return (data.get("head") or {}).get("ref") or None


def fetch_branch_head_sha(owner: str, repo: str, branch: str, token: str) -> Optional[str]:
    """Return the commit SHA for refs/heads/<branch>."""
    ref = urllib.parse.quote(f"heads/{branch}", safe="/")
    url = f"https://api.github.com/repos/{owner}/{repo}/git/ref/{ref}"
    data = gh_api_get_object(url, token)
    obj = data.get("object") or {}
    sha = str(obj.get("sha") or "").strip()
    return sha or None


def create_branch_from_sha(
    owner: str,
    repo: str,
    branch: str,
    sha: str,
    token: str,
) -> bool:
    """Create refs/heads/<branch> at *sha*. Returns True if created or already exists."""
    url = f"https://api.github.com/repos/{owner}/{repo}/git/refs"
    payload = json.dumps({
        "ref": f"refs/heads/{branch}",
        "sha": sha,
    }).encode("utf-8")
    req = urllib.request.Request(url, data=payload, method="POST")
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Content-Type", "application/json")
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status in (200, 201)
    except urllib.error.HTTPError as exc:
        try:
            err = exc.read().decode("utf-8", errors="replace")
        except Exception:
            err = ""
        # Already exists is fine for idempotency.
        if exc.code == 422 and "Reference already exists" in err:
            return True
        return False
    except urllib.error.URLError:
        return False


def ensure_stacked_autofix_branch(
    owner: str,
    repo: str,
    source_branch: str,
    pr: int,
    token: str,
) -> Dict[str, Any]:
    """Create an AI autofix child branch from source_branch for stacked draft PR workflow."""
    result: Dict[str, Any] = {
        "ok": False,
        "branch": source_branch,
        "source_branch": source_branch,
        "created": False,
        "reason": "",
    }
    sha = fetch_branch_head_sha(owner, repo, source_branch, token)
    if not sha:
        result["reason"] = "Could not resolve source branch SHA"
        return result

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    child = f"copilot/autofix-pr-{pr}-{stamp}"
    if not create_branch_from_sha(owner, repo, child, sha, token):
        result["reason"] = "Failed to create child autofix branch"
        return result

    result["ok"] = True
    result["branch"] = child
    result["created"] = True
    result["reason"] = "Created stacked autofix branch"
    return result


def ensure_draft_pr_for_autofix(
    owner: str,
    repo: str,
    head_branch: str,
    base_branch: str,
    title: str,
    body: str,
    token: str,
) -> Dict[str, Any]:
    """Create or reuse an open draft PR from head_branch to base_branch in the same repo."""
    query = urllib.parse.urlencode({
        "state": "open",
        "head": f"{owner}:{head_branch}",
        "base": base_branch,
        "per_page": "1",
    })
    search_url = f"https://api.github.com/repos/{owner}/{repo}/pulls?{query}"
    try:
        existing = gh_api_get(search_url, token)
    except RuntimeError:
        existing = []
    if existing:
        pr_obj = existing[0]
        return {
            "ok": True,
            "created": False,
            "number": int(pr_obj.get("number") or 0),
            "url": str(pr_obj.get("html_url") or ""),
            "reason": "Open PR already exists for this head/base pair",
        }

    create_url = f"https://api.github.com/repos/{owner}/{repo}/pulls"
    payload = json.dumps({
        "title": title,
        "head": head_branch,
        "base": base_branch,
        "body": body,
        "draft": True,
    }).encode("utf-8")
    req = urllib.request.Request(create_url, data=payload, method="POST")
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Content-Type", "application/json")
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    try:
        with urllib.request.urlopen(req) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return {
                "ok": resp.status in (200, 201),
                "created": True,
                "number": int(data.get("number") or 0),
                "url": str(data.get("html_url") or ""),
                "reason": "Draft PR created",
            }
    except (urllib.error.HTTPError, urllib.error.URLError, json.JSONDecodeError):
        return {
            "ok": False,
            "created": False,
            "number": 0,
            "url": "",
            "reason": "Failed to create draft PR",
        }


def fetch_file_snippet(
    owner: str,
    repo: str,
    branch: str,
    path: str,
    line: Optional[int],
    context_lines: int = 12,
    token: str = "",
) -> Optional[str]:
    """
    Fetch a numbered code snippet around *line* from *path* on *branch*.
    Returns a formatted string ready to embed in an AI prompt, or None on failure.
    """
    url = (
        f"https://api.github.com/repos/{owner}/{repo}/contents/"
        f"{urllib.parse.quote(path)}?ref={urllib.parse.quote(branch)}"
    )
    try:
        data = gh_api_get_object(url, token)
        if data.get("type") != "file" or not data.get("content"):
            return None
        raw = base64.b64decode(data["content"]).decode("utf-8", errors="replace")
    except (RuntimeError, KeyError, ValueError):
        return None

    all_lines = raw.splitlines()
    if line and 1 <= line <= len(all_lines):
        start = max(0, line - context_lines - 1)
        end = min(len(all_lines), line + context_lines)
    else:
        start = 0
        end = min(len(all_lines), context_lines * 2)

    return "\n".join(f"{i + 1:>5}: {all_lines[i]}" for i in range(start, end))


def fetch_file_content_and_sha(
    owner: str,
    repo: str,
    ref: str,
    path: str,
    token: str,
) -> Optional[Dict[str, str]]:
    """Fetch full file content and blob SHA at a given ref."""
    url = (
        f"https://api.github.com/repos/{owner}/{repo}/contents/"
        f"{urllib.parse.quote(path)}?ref={urllib.parse.quote(ref)}"
    )
    try:
        data = gh_api_get_object(url, token)
        if data.get("type") != "file" or not data.get("content"):
            return None
        raw = base64.b64decode(data["content"]).decode("utf-8", errors="replace")
        sha = str(data.get("sha") or "").strip()
        if not sha:
            return None
        return {"content": raw, "sha": sha}
    except (RuntimeError, KeyError, ValueError):
        return None


def update_file_content_on_branch(
    owner: str,
    repo: str,
    path: str,
    branch: str,
    new_content: str,
    sha: str,
    token: str,
    commit_message: str,
) -> Optional[Dict[str, str]]:
    """Update file contents on a branch via GitHub Contents API."""
    url = f"https://api.github.com/repos/{owner}/{repo}/contents/{urllib.parse.quote(path)}"
    payload = json.dumps({
        "message": commit_message,
        "content": base64.b64encode(new_content.encode("utf-8")).decode("ascii"),
        "sha": sha,
        "branch": branch,
    }).encode("utf-8")
    req = urllib.request.Request(url, data=payload, method="PUT")
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Content-Type", "application/json")
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    try:
        with urllib.request.urlopen(req) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            content = data.get("content") or {}
            new_sha = str(content.get("sha") or "").strip()
            commit = data.get("commit") or {}
            commit_sha = str(commit.get("sha") or "").strip()
            if not new_sha:
                return None
            return {
                "new_sha": new_sha,
                "commit_sha": commit_sha,
            }
    except (urllib.error.HTTPError, urllib.error.URLError, json.JSONDecodeError):
        return None


def restore_file_content_on_branch(
    owner: str,
    repo: str,
    path: str,
    branch: str,
    old_content: str,
    token: str,
    commit_message: str,
) -> bool:
    current = fetch_file_content_and_sha(owner, repo, branch, path, token)
    if not current:
        return False
    result = update_file_content_on_branch(
        owner=owner,
        repo=repo,
        path=path,
        branch=branch,
        new_content=old_content,
        sha=current["sha"],
        token=token,
        commit_message=commit_message,
    )
    return result is not None


def extract_before_after_codeblocks(ai_analysis: str) -> Optional[tuple[str, str]]:
    """Extract before/after code blocks from the '**Code fix:**' section."""
    m = re.search(r"\*\*Code fix:\*\*(.+?)(?:\n\*\*|\Z)", ai_analysis, re.DOTALL | re.IGNORECASE)
    if not m:
        return None
    section = m.group(1)
    blocks = re.findall(r"```(?:[\w.+-]+)?\n(.*?)```", section, re.DOTALL)
    if len(blocks) < 2:
        return None
    before = blocks[0].strip("\n")
    after = blocks[1].strip("\n")
    if not before or before == after:
        return None
    return before, after


def _extract_json_patch(ai_text: str) -> Optional[tuple[str, str]]:
    """Extract a {before, after} patch object from raw text or a json code fence."""
    candidates: List[str] = []
    fence = re.search(r"```json\s*(\{.*?\})\s*```", ai_text, re.DOTALL | re.IGNORECASE)
    if fence:
        candidates.append(fence.group(1))
    raw_obj = re.search(r"(\{\s*\"before\"\s*:.*?\})", ai_text, re.DOTALL)
    if raw_obj:
        candidates.append(raw_obj.group(1))

    for cand in candidates:
        try:
            obj = json.loads(cand)
        except json.JSONDecodeError:
            continue
        before = str(obj.get("before") or "").strip("\n")
        after = str(obj.get("after") or "").strip("\n")
        if before and after and before != after:
            return before, after
    return None


def extract_patch_candidates(ai_text: str) -> Optional[tuple[str, str]]:
    """Try all supported patch formats and return a usable before/after pair."""
    direct = extract_before_after_codeblocks(ai_text)
    if direct:
        return direct
    return _extract_json_patch(ai_text)


def _window_around_line(file_content: str, line: Optional[int], radius: int = 70) -> str:
    """Return a bounded line window around a 1-based line number."""
    if not line or line < 1:
        return file_content
    lines = file_content.splitlines()
    if not lines:
        return ""
    idx = min(max(line - 1, 0), len(lines) - 1)
    start = max(0, idx - radius)
    end = min(len(lines), idx + radius + 1)
    return "\n".join(lines[start:end])


def build_patch_repair_prompt(
    comment: Comment,
    current_window: str,
    previous_ai_analysis: str,
) -> str:
    """Ask the model for a machine-applicable patch derived from current file text."""
    location = f"{comment.path} line {comment.line}" if comment.line else comment.path
    return (
        "Return ONLY valid JSON with keys before and after. No markdown. "
        "The before text MUST be copied verbatim from CURRENT_FILE_WINDOW. "
        "Keep fix minimal.\n\n"
        f"File: {comment.path}\n"
        f"Location: {location}\n"
        f"Review comment: {comment.body}\n\n"
        "CURRENT_FILE_WINDOW:\n"
        f"{current_window}\n\n"
        "PREVIOUS_ANALYSIS:\n"
        f"{previous_ai_analysis}\n\n"
        "Output schema:\n"
        "{\"before\":\"exact old code\",\"after\":\"new code\"}"
    )


def _strip_line_number_prefix(block: str) -> str:
    """Remove optional '<line>: ' prefixes that models may include in code blocks."""
    cleaned: List[str] = []
    for line in block.splitlines():
        cleaned.append(re.sub(r"^\s*\d+\s*:\s?", "", line))
    return "\n".join(cleaned)


def _normalize_repo_path(path: str) -> str:
    """Normalize path hints from comments to repository-style relative paths."""
    p = (path or "").strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    if p.startswith("/"):
        p = p[1:]
    if p.startswith("a/") or p.startswith("b/"):
        p = p[2:]
    return p


def _candidate_existing_pr_paths(comment_path: str, pr_analysis: Dict[str, Any]) -> List[str]:
    """Return best candidate file paths on the PR for a comment path."""
    candidates: List[str] = []

    def _add(val: str) -> None:
        v = (val or "").strip()
        if v and v not in candidates:
            candidates.append(v)

    raw = (comment_path or "").strip()
    norm = _normalize_repo_path(raw)
    _add(raw)
    _add(norm)

    file_paths = [
        _normalize_repo_path(str(p))
        for p in (pr_analysis or {}).get("file_paths", [])
        if str(p).strip()
    ]
    if not file_paths or not norm:
        return candidates

    exact_map = {p.lower(): p for p in file_paths}
    exact = exact_map.get(norm.lower())
    if exact:
        _add(exact)

    # If comment path contains extra prefixes, a suffix match often resolves it.
    suffix_hits = [
        p for p in file_paths
        if p.lower().endswith("/" + norm.lower())
    ]
    if len(suffix_hits) == 1:
        _add(suffix_hits[0])

    # As a last deterministic fallback, use basename only when unique.
    base = os.path.basename(norm).lower()
    if base:
        base_hits = [p for p in file_paths if os.path.basename(p).lower() == base]
        if len(base_hits) == 1:
            _add(base_hits[0])

    return candidates


def _normalize_block_lines(block: str) -> List[str]:
    """Normalize a model-provided snippet for line-wise matching."""
    lines = _strip_line_number_prefix(block).splitlines()
    # Keep indentation meaningful, but ignore trailing-space drift.
    return [ln.rstrip() for ln in lines]


def _apply_line_span_replacement(
    file_content: str,
    before_lines_norm: List[str],
    after_text: str,
) -> Optional[str]:
    """Replace a contiguous normalized line span and preserve surrounding content."""
    if not before_lines_norm:
        return None
    file_lines = file_content.splitlines(keepends=True)
    file_lines_norm = [ln.rstrip("\r\n").rstrip() for ln in file_lines]
    n = len(before_lines_norm)
    if n == 0 or n > len(file_lines_norm):
        return None

    start = -1
    for idx in range(0, len(file_lines_norm) - n + 1):
        if file_lines_norm[idx:idx + n] == before_lines_norm:
            start = idx
            break
    if start < 0:
        return None

    end = start + n
    after_lines = after_text.splitlines()
    keeps_trailing_newline = bool(file_lines[end - 1].endswith("\n")) if end - 1 < len(file_lines) else False
    rebuilt_after: List[str] = []
    for i, ln in enumerate(after_lines):
        if i < len(after_lines) - 1:
            rebuilt_after.append(ln + "\n")
        else:
            rebuilt_after.append(ln + ("\n" if keeps_trailing_newline else ""))

    return "".join(file_lines[:start] + rebuilt_after + file_lines[end:])


def _apply_fuzzy_anchor_patch(
    file_content: str,
    before: str,
    after: str,
    min_ratio: float = 0.78,
) -> Optional[str]:
    """
    Fuzzy fallback: find the closest contiguous window to *before* and replace it.
    Guardrails:
      - compare using normalized lines
      - require sufficient similarity
      - require first/last non-blank anchor lines to align
    """
    before_norm = _normalize_block_lines(before)
    if not before_norm:
        return None

    file_lines = file_content.splitlines(keepends=True)
    file_lines_norm = [ln.rstrip("\r\n").rstrip() for ln in file_lines]
    n = len(before_norm)
    if n == 0 or n > len(file_lines_norm):
        return None

    before_non_blank = [ln.strip().lower() for ln in before_norm if ln.strip()]
    if not before_non_blank:
        return None
    first_anchor = before_non_blank[0]
    last_anchor = before_non_blank[-1]

    best_ratio = 0.0
    best_start = -1
    for idx in range(0, len(file_lines_norm) - n + 1):
        window = file_lines_norm[idx:idx + n]
        window_non_blank = [ln.strip().lower() for ln in window if ln.strip()]
        if not window_non_blank:
            continue
        if first_anchor not in "\n".join(window_non_blank) and last_anchor not in "\n".join(window_non_blank):
            continue
        ratio = difflib.SequenceMatcher(None, "\n".join(before_norm), "\n".join(window)).ratio()
        if ratio > best_ratio:
            best_ratio = ratio
            best_start = idx

    if best_start < 0 or best_ratio < min_ratio:
        return None

    end = best_start + n
    after_lines = _strip_line_number_prefix(after).splitlines()
    keeps_trailing_newline = bool(file_lines[end - 1].endswith("\n")) if end - 1 < len(file_lines) else False
    rebuilt_after: List[str] = []
    for i, ln in enumerate(after_lines):
        if i < len(after_lines) - 1:
            rebuilt_after.append(ln + "\n")
        else:
            rebuilt_after.append(ln + ("\n" if keeps_trailing_newline else ""))
    return "".join(file_lines[:best_start] + rebuilt_after + file_lines[end:])


def apply_before_after_patch(file_content: str, before: str, after: str) -> Optional[str]:
    """Apply a single before/after replacement once. Returns new content or None."""
    if not before.strip() or not after.strip():
        return None

    # Attempt 1: exact block replacement.
    updated = file_content.replace(before, after, 1)
    if updated != file_content:
        return updated

    # Attempt 2: tolerate line-numbered snippets.
    before_clean = _strip_line_number_prefix(before)
    after_clean = _strip_line_number_prefix(after)
    updated = file_content.replace(before_clean, after_clean, 1)
    if updated != file_content:
        return updated

    # Attempt 3: normalized line-span replacement (ignores trailing spaces only).
    before_lines_norm = _normalize_block_lines(before_clean)
    updated = _apply_line_span_replacement(file_content, before_lines_norm, after_clean)
    if updated is not None and updated != file_content:
        return updated

    # Attempt 4: guarded fuzzy replacement when snippets drift slightly.
    updated = _apply_fuzzy_anchor_patch(file_content, before_clean, after_clean)
    if updated is not None and updated != file_content:
        return updated

    return None


def _apply_patch_at_line(
    file_content: str,
    after: str,
    target_line: int,
    before: str = "",
) -> Optional[str]:
    """
    Fallback patch strategy: replace the block of lines around *target_line*
    (1-based) with *after* when before-block exact matching has failed.
    Validates that at least one non-blank line from *before* appears in the
    target region to avoid clobbering unrelated code.
    """
    if not after or target_line < 1:
        return None
    all_lines = file_content.splitlines(keepends=True)
    after_lines = after.splitlines()
    n = len(after_lines)
    if n == 0 or not all_lines:
        return None
    # Map 1-based target_line to 0-based anchor index
    anchor = min(target_line - 1, len(all_lines) - 1)
    start = max(0, anchor - n // 2)
    end = min(len(all_lines), start + n)
    # Adjust start if we hit the end of file
    if end - start < n:
        start = max(0, end - n)
    if end - start != n:
        return None
    # Sanity check: at least one non-blank line from before must appear in the region
    if before:
        region = "".join(all_lines[start:end]).lower()
        before_lines_clean = [
            _strip_line_number_prefix(ln).strip().lower()
            for ln in before.splitlines()
            if _strip_line_number_prefix(ln).strip()
        ]
        if before_lines_clean and not any(
            bl in region for bl in before_lines_clean[:3]
        ):
            return None
    # Rebuild the region with the after-block, preserving trailing newlines
    orig_last = all_lines[end - 1] if end <= len(all_lines) else ""
    new_after_lines: List[str] = []
    for i, al in enumerate(after_lines):
        if i < len(after_lines) - 1:
            new_after_lines.append(al + "\n")
        else:
            new_after_lines.append(al + ("\n" if orig_last.endswith("\n") else ""))
    return "".join(all_lines[:start] + new_after_lines + all_lines[end:])


def build_code_fix_prompt(
    comment: Comment,
    code_snippet: Optional[str] = None,
    base_snippet: Optional[str] = None,
    base_branch: str = "master",
) -> str:
    """
    AI prompt focused on generating a concrete code fix for a Copilot review comment.
    When *code_snippet* is provided it is embedded so the model can produce an exact diff.
    """
    location = f"{comment.path} line {comment.line}" if comment.line else comment.path
    snippet_section = (
        f"\nRelevant code:\n```\n{code_snippet}\n```\n" if code_snippet else ""
    )
    base_section = (
        f"\nBaseline code from {base_branch}:\n```\n{base_snippet}\n```\n"
        if base_snippet else ""
    )
    return (
        f"You are a senior software engineer. A GitHub Copilot automated review left "
        f"the following comment and you must resolve it.\n\n"
        f"File: {comment.path}\n"
        f"Location: {location}\n"
        f"Copilot comment: {comment.body}\n"
        f"{snippet_section}\n"
        f"{base_section}\n"
        f"Provide a precise, minimal resolution using exactly these headings:\n"
        f"**Root cause:** (one sentence)\n"
        f"**Code fix:** (show the exact change as a before/after code block)\n"
        f"**Tests to add/update:** (bullet points)\n"
        f"**Regression risks:** (bullet points)\n"
        f"**Suggested PR reply:** (one sentence confirming the fix — "
        f"ready to post as a GitHub comment)\n\n"
        f"{RESOLUTION_POLICY_TEXT}\n"
        f"Also explicitly call out which existing utility/helper/pattern you reused to keep the change minimal.\n\n"
        f"Be direct. No preamble."
    )


# ---------------------------------------------------------------------------
# QA automation detection, PR metadata, open-PR summary, approver alert
# ---------------------------------------------------------------------------

_QA_KEYWORDS = (
    "qa", "test", "automation", "selenium", "playwright", "cypress",
    "pytest", "unittest", "e2e", "end-to-end", "regression", "smoke",
    "integration-test", "functional", "testng", "robot",
)


def is_qa_automation_pr(pr_data: Dict[str, Any]) -> bool:
    """Return True if the PR appears to be QA / test-automation work."""
    title  = (pr_data.get("title") or "").lower()
    branch = ((pr_data.get("head") or {}).get("ref") or "").lower()
    body   = (pr_data.get("body") or "").lower()
    labels = [(lbl.get("name") or "").lower() for lbl in (pr_data.get("labels") or [])]
    text   = " ".join([title, branch, body, *labels])
    return any(kw in text for kw in _QA_KEYWORDS)


def fetch_pr_details(owner: str, repo: str, pr: int, token: str) -> Dict[str, Any]:
    """Return full PR metadata including requested reviewers, labels, and file counts."""
    pr_data = gh_api_get_object(
        f"https://api.github.com/repos/{owner}/{repo}/pulls/{pr}", token
    )
    rev_url = (
        f"https://api.github.com/repos/{owner}/{repo}/pulls/{pr}/requested_reviewers"
    )
    try:
        rev_data = gh_api_get_object(rev_url, token)
    except RuntimeError:
        rev_data = {}
    pr_data["_requested_reviewers"] = [
        u.get("login", "") for u in (rev_data.get("users") or [])
    ]
    pr_data["_requested_teams"] = [
        t.get("slug", "") for t in (rev_data.get("teams") or [])
    ]
    return pr_data


def fetch_open_prs_summary(
    owner: str,
    repo: str,
    token: str,
    include_pr_version: bool = False,
) -> List[Dict[str, Any]]:
    """Return key fields for every open PR, sorted by number ascending."""
    raw = fetch_open_prs(owner, repo, token)
    summaries = []
    for p in raw:
        branch = str((p.get("head") or {}).get("ref", "unknown"))
        pr_version: Optional[Dict[str, str]] = None
        if include_pr_version and branch and branch != "unknown":
            try:
                pr_version = detect_version_for_ref(owner, repo, branch, token)
            except RuntimeError:
                pr_version = None

        summaries.append({
            "number":     int(p.get("number", 0)),
            "title":      str(p.get("title") or "(no title)"),
            "author":     str((p.get("user") or {}).get("login", "unknown")),
            "branch":     branch,
            "url":        str(p.get("html_url") or ""),
            "created_at": str(p.get("created_at") or ""),
            "is_qa":      is_qa_automation_pr(p),
            "labels":     [str(lbl.get("name") or "") for lbl in (p.get("labels") or [])],
            "pr_version": pr_version,
        })
    return sorted(summaries, key=lambda x: x["number"])


def render_open_prs_section(
    open_prs: List[Dict[str, Any]],
    repo_version: Optional[Dict[str, str]] = None,
) -> str:
    """Render an open-PRs summary markdown section for embedding in the report."""
    lines = [
        "## Open PRs Summary",
        "",
        f"**Total open PRs: {len(open_prs)}**",
    ]
    if repo_version:
        lines.append(
            f"**Repo version:** `{repo_version['file']}` → **{repo_version['version']}**"
        )
    lines.append("")
    if not open_prs:
        lines.append("_No open PRs found._")
        return "\n".join(lines)

    lines.append("| PR # | Title | Author | Branch | Version | QA? | Created |")
    lines.append("|------|-------|--------|--------|---------|-----|---------|")
    for p in open_prs:
        qa_badge   = "✅ QA" if p["is_qa"] else ""
        title_link = f"[{p['title'][:55]}]({p['url']})"
        pver = p.get("pr_version")
        pver_text = (
            f"`{pver['file']}` {pver['version']}"
            if isinstance(pver, dict) and pver.get("version") else "-"
        )
        lines.append(
            f"| #{p['number']} | {title_link} | {p['author']} "
            f"| `{p['branch']}` | {pver_text} | {qa_badge} | {p['created_at'][:10]} |"
        )
    return "\n".join(lines)


def post_approver_alert(
    owner: str,
    repo: str,
    pr: int,
    pr_data: Dict[str, Any],
    open_pr_count: int,
    version_info: Optional[Dict[str, str]],
    token: str,
) -> bool:
    """
    Post a structured alert comment on the PR tagging all requested reviewers.
    Returns True if the comment was posted successfully.
    """
    reviewers = pr_data.get("_requested_reviewers") or []
    teams     = pr_data.get("_requested_teams") or []
    author    = (pr_data.get("user") or {}).get("login", "unknown")
    title     = pr_data.get("title") or "(no title)"
    branch    = (pr_data.get("head") or {}).get("ref", "unknown")
    pr_url    = pr_data.get("html_url") or ""
    changed   = pr_data.get("changed_files", "?")
    additions = pr_data.get("additions", "?")
    deletions = pr_data.get("deletions", "?")
    labels    = [lbl.get("name", "") for lbl in (pr_data.get("labels") or [])]
    is_qa     = is_qa_automation_pr(pr_data)

    user_mentions = " ".join(f"@{r}" for r in reviewers if r)
    team_mentions = " ".join(f"@{owner}/{t}" for t in teams if t)
    all_mentions  = " ".join(filter(None, [user_mentions, team_mentions]))

    qa_note = "\n> 🧪 **This PR contains QA / Test Automation work.**\n" if is_qa else ""

    table_rows = [
        f"| **Author** | @{author} |",
        f"| **Branch** | `{branch}` |",
        f"| **Files changed** | {changed} (+{additions} / -{deletions}) |",
        f"| **Open PRs in repo** | {open_pr_count} |",
    ]
    if version_info:
        table_rows.append(
            f"| **Version** | `{version_info['file']}` → **{version_info['version']}** |"
        )
    if labels:
        table_rows.append(
            f"| **Labels** | {', '.join(f'`{lbl}`' for lbl in labels)} |"
        )

    body_parts = [
        "## 🤖 Automated PR Alert",
        "",
        qa_note,
        f"PR **#{pr}: {title}** has been raised and requires your review.",
        "",
        "| Field | Value |",
        "|-------|-------|",
        *table_rows,
        "",
        f"**PR URL:** {pr_url}",
    ]
    if all_mentions:
        body_parts += ["", f"**Reviewers requested:** {all_mentions}"]
    body_parts += [
        "",
        "---",
        "_Automated alert by copilot-pr-helper. "
        "Run with `--full-check` to auto-resolve all comments and get a full AI report._",
    ]

    return post_issue_comment(owner, repo, pr, "\n".join(body_parts), token)


def post_applied_changes_notification(
    owner: str,
    repo: str,
    pr: int,
    batch: ActionBatch,
    token: str,
) -> bool:
    resolved_count = len(batch.posted_review_comment_ids) + len(batch.posted_issue_comment_ids)
    body = "\n".join([
        "## AI PR Resolution Update",
        "",
        f"- Changes applied: **{len(batch.code_updates)}** file update(s)",
        f"- Comments resolved: **{resolved_count}**",
        f"- Review threads resolved: **{len(batch.resolved_thread_ids)}**",
        (
            f"- Stacked draft PR: {batch.draft_pr_url}"
            if batch.draft_pr_url
            else "- Stacked draft PR: not created"
        ),
        f"- Revert AI Changes: `python copilot_pr_comment_resolver.py --rollback-batch-id {batch.batch_id}`",
    ])
    return post_issue_comment(owner, repo, pr, body, token)


def build_reviewer_comment_prompt(comment: Comment) -> str:
    """AI prompt for resolving a human reviewer's comment (non-Copilot)."""
    location = f"{comment.path} line {comment.line}" if comment.line else comment.path
    return (
        f"You are a senior software engineer addressing a human code reviewer's feedback.\n\n"
        f"Reviewer '{comment.author}' left this comment on {location}:\n"
        f"{comment.body}\n\n"
        f"Provide a concise, actionable resolution using exactly these headings:\n"
        f"**Understanding:** (one sentence — what the reviewer is asking for)\n"
        f"**Minimal safe change:** (bullet points)\n"
        f"**Tests to add/update:** (bullet points)\n"
        f"**Regression risks:** (bullet points)\n"
        f"**Suggested PR reply:** (one polite sentence to post back to the reviewer)\n\n"
        f"{RESOLUTION_POLICY_TEXT}\n"
        f"Prefer smallest safe patch and mention any reusable helper/pattern used.\n\n"
        f"Be direct. No preamble."
    )


def build_dummy_comments() -> List[Comment]:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return [
        Comment(
            source="review",
            id=1001,
            author="github-copilot[bot]",
            body="Potential None access on `response['data']`; add guard before dereference.",
            path="src/api/client.py",
            line=42,
            url="https://example.com/dummy/comment/1001",
            created_at=now,
        ),
        Comment(
            source="review",
            id=1002,
            author="copilot-swe-agent[bot]",
            body="This loop performs repeated lookups. Consider caching to improve performance.",
            path="src/services/report_service.py",
            line=88,
            url="https://example.com/dummy/comment/1002",
            created_at=now,
        ),
        Comment(
            source="issue",
            id=1003,
            author="github-copilot[bot]",
            body="Please add a regression test for empty payload behavior.",
            path="(general)",
            line=None,
            url="https://example.com/dummy/comment/1003",
            created_at=now,
        ),
        Comment(
            source="review",
            id=1004,
            author="reviewer-user",
            body="Please rename this variable for readability and update one unit test name.",
            path="src/utils/parser.py",
            line=23,
            url="https://example.com/dummy/comment/1004",
            created_at=now,
        ),
    ]


def render_comment_block(
    comment: Comment,
    index: int,
    ai_analysis: str = "",
    reply_status: str = "",
) -> str:
    body = comment.body if comment.body else "(empty comment body)"
    location = f"{comment.path}:{comment.line}" if comment.line else comment.path
    created = comment.created_at or "unknown"

    if ai_analysis:
        resolution = ai_analysis.strip()
    else:
        resolution = (
            "Resolution plan:\n"
            "- Root cause:\n"
            "- Minimal safe change:\n"
            "- Tests to add/update:\n"
            "- Regression risks:\n\n"
            f"Suggested PR reply:\n"
            f"> Implemented fix in {comment.path}. Root cause was <cause>. "
            "Added/updated tests for <scenario>. Please re-review."
        )

    quoted_body = "> " + body.replace("\n", "\n> ")
    status_line = [f"- Reply status: {reply_status}"] if reply_status else []

    return "\n".join([
        f"### Comment {index}",
        f"- Source: {comment.source}",
        f"- Author: {comment.author}",
        f"- Location: {location}",
        f"- Created: {created}",
        f"- URL: {comment.url}",
        *status_line,
        "",
        "Comment text:",
        quoted_body,
        "",
        resolution,
    ])


def render_jenkins_section(failures: List[JenkinsFailure]) -> str:
    """Render the Jenkins CI failure section for the markdown report."""
    if not failures:
        return "## CI / Jenkins Status\n\nAll checks passed. No Jenkins failures detected."

    lines = ["## CI / Jenkins Status", "",
             f"> **{len(failures)} CI check(s) failed.** See details below.", ""]

    for idx, f in enumerate(failures, 1):
        lines += [
            f"### Failed Check {idx}: `{f.check_name}`",
            f"- Conclusion : `{f.conclusion}`",
            f"- Build URL  : {f.build_url}",
            f"- Browser    : [{f.jenkins_login_url}]({f.jenkins_login_url})",
            f"- Hits found : {len(f.failure_hits)}",
            "",
        ]
        if f.failure_hits:
            for hidx, hit in enumerate(f.failure_hits, 1):
                lines += [
                    f"#### Hit {hidx} — `{hit.kind}` at console line **{hit.line_no}**",
                    "",
                    f"> **Failing line:** `{hit.headline}`",
                    "",
                    "```text",
                    *hit.context,
                    "```",
                    "",
                ]
        else:
            lines += [
                "**Failure details:**",
                "",
                "```text",
                f.error_summary or "(no details captured)",
                "```",
                "",
            ]

    return "\n".join(lines)


def render_pr_analysis_section(pr_analysis: Dict[str, Any]) -> str:
    if not pr_analysis:
        return "## Initial PR Analysis\n\n_No PR file diff analysis was available._"
    modules = ", ".join(pr_analysis.get("modules") or []) or "none"
    dep_files = pr_analysis.get("dependency_files") or []
    test_files = pr_analysis.get("test_files") or []
    lines = [
        "## Initial PR Analysis",
        "",
        f"- Total files changed: {pr_analysis.get('total_files', 0)}",
        f"- Lines changed (add+del): {pr_analysis.get('total_changes', 0)}",
        f"- Added/Modified/Removed: {pr_analysis.get('added', 0)}/{pr_analysis.get('modified', 0)}/{pr_analysis.get('removed', 0)}",
        f"- Impacted modules: {modules}",
        f"- Estimated risk level: {str(pr_analysis.get('risk', 'low')).upper()}",
    ]
    if dep_files:
        lines.append(f"- Dependency files touched: {', '.join(dep_files)}")
    else:
        lines.append("- Dependency files touched: none")
    if test_files:
        lines.append(f"- Test files touched: {', '.join(test_files[:10])}")
    else:
        lines.append("- Test files touched: none detected")
    return "\n".join(lines)


def render_intelligence_section(insight_summary: Dict[str, Any]) -> str:
    if not insight_summary:
        return "## Intelligent Review Processing\n\n_No comment intelligence was generated._"
    lines = [
        "## Intelligent Review Processing",
        "",
        f"- Total comments: {insight_summary.get('total', 0)}",
        f"- Resolvable comments: {insight_summary.get('resolvable', 0)}",
        f"- Manual intervention required: {insight_summary.get('manual', 0)}",
        f"- Duplicate/similar comments: {insight_summary.get('duplicates', 0)}",
        f"- Conflicting comments: {insight_summary.get('conflicts', 0)}",
        f"- Risk level: {str(insight_summary.get('risk', 'low')).upper()}",
        "",
        "### Category Breakdown",
        "",
    ]
    category_counts = insight_summary.get("category_counts") or {}
    if category_counts:
        for cat in sorted(category_counts):
            lines.append(f"- {cat}: {category_counts[cat]}")
    else:
        lines.append("- No categories detected")
    return "\n".join(lines)


def render_validation_section(validations: List[ValidationResult]) -> str:
    if not validations:
        return "## Validation Results\n\n_Not executed in this run._"
    lines = ["## Validation Results", ""]
    for v in validations:
        lines += [
            f"### {v.name}",
            f"- Status: {'PASS' if v.passed else 'FAIL'}",
            "```text",
            v.output or "(no output)",
            "```",
            "",
        ]
    return "\n".join(lines).strip()


def render_structured_outcome_section(
    action_batch: Optional[ActionBatch],
    fixed_paths: Iterable[str],
    insight_summary: Optional[Dict[str, Any]],
) -> str:
    fixed_path_list = sorted(set(fixed_paths))
    total_comments = int((insight_summary or {}).get("total") or 0)
    resolved_comments = len(action_batch.fixed_comment_ids) if action_batch else 0
    skipped_comments = len(action_batch.skipped_comment_ids) if action_batch else 0
    reopened_comments = len(action_batch.reopened_comment_ids) if action_batch else 0

    if action_batch and reopened_comments > 0:
        action_taken = "Reverted"
    elif action_batch and action_batch.approved and (resolved_comments > 0 or fixed_path_list):
        action_taken = "Auto-fixed"
    else:
        action_taken = "Skipped"

    lines = [
        "## Structured Output",
        "",
        f"- Action taken: {action_taken}",
        "- Files modified: " + (", ".join(fixed_path_list) if fixed_path_list else "None"),
        (
            f"- Summary of changes: total={total_comments}, fixed-by-ai={resolved_comments}, "
            f"skipped={skipped_comments}, reopened={reopened_comments}"
        ),
    ]
    if action_batch and action_batch.batch_id:
        lines.append(
            "- Revert option: "
            f"python copilot_pr_comment_resolver.py --rollback-batch-id {action_batch.batch_id}"
        )
    else:
        lines.append("- Revert option: Not applicable (no AI-applied mutations)")
    return "\n".join(lines)


def render_smart_resolution_section(
    insights: List[CommentInsight],
    pr_analysis: Dict[str, Any],
) -> str:
    if not insights:
        return "## Smart Resolution Suggestions\n\n_No comments to suggest changes for._"
    files = sorted({i.comment.path for i in insights if i.comment.path not in ("(general)", "(unknown file)")})
    resolvable = [i for i in insights if i.resolvable]
    manual = [i for i in insights if i.requires_manual]
    lines = [
        "## Smart Resolution Suggestions",
        "",
        f"- Suggested code modifications (count): {len(resolvable)}",
        f"- Manual intervention required (count): {len(manual)}",
        f"- Expected impact: {str((pr_analysis or {}).get('risk', 'low')).upper()} risk with minimal safe changes",
        f"- Files affected: {', '.join(files[:20]) if files else 'general discussion comments only'}",
        "",
        "Human reviewer comments are prioritized over Copilot suggestions.",
    ]
    return "\n".join(lines)


def generate_report(
    owner: str,
    repo: str,
    pr: int,
    comments: Iterable[Comment],
    ai_config: Optional[Dict[str, str]] = None,
    repo_snapshot: Optional[Dict[str, Any]] = None,
    jenkins_failures: Optional[List[JenkinsFailure]] = None,
    token: str = "",
    post_replies: bool = False,
    resolve_threads: bool = False,
    with_code_context: bool = False,
    pr_branch: str = "",
    open_prs_data: Optional[List[Dict[str, Any]]] = None,
    resolve_all: bool = False,
    pr_analysis: Optional[Dict[str, Any]] = None,
    comment_insights: Optional[List[CommentInsight]] = None,
    insight_summary: Optional[Dict[str, Any]] = None,
    validations: Optional[List[ValidationResult]] = None,
    auto_resolution_approved: bool = False,
    action_batch: Optional[ActionBatch] = None,
    comment_actions: Optional[Dict[int, str]] = None,
    context_warnings: Optional[List[str]] = None,
    executive_summary: str = "",
    apply_pr_fixes: bool = False,
    base_branch: str = "master",
    code_fix_control: str = "skip",
    head_owner: str = "",
    head_repo: str = "",
    version_sync_result: Optional[Dict[str, Any]] = None,
    strict_code_first: bool = True,
) -> str:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")
    comments = list(comments)
    # Use fork's owner/repo for file operations when the PR is from a fork,
    # so commits land on the PR branch and do not create a new PR.
    _file_owner = head_owner or owner
    _file_repo = head_repo or repo

    grouped: Dict[str, List[Comment]] = defaultdict(list)
    for c in comments:
        grouped[c.path].append(c)

    # Build header lines dynamically so repo snapshot info slots in cleanly
    header_lines = [
        "# Copilot PR Comment Resolution Report",
        "",
        f"- Repository: {owner}/{repo}",
        f"- PR: #{pr}",
        f"- Generated at (UTC): {now}",
        f"- Total comments in report: {len(comments)}",
    ]

    if repo_snapshot:
        lpr = repo_snapshot.get("latest_pr")
        ver = repo_snapshot.get("version")
        if lpr:
            user = (lpr.get("user") or {}).get("login", "unknown")
            state = (lpr.get("state") or "").upper()
            header_lines.append(
                f"- Latest PR in repo: #{lpr.get('number')} by **{user}**"
                f" — {lpr.get('title', '')} `[{state}]`"
            )
            header_lines.append(f"- Latest PR created: {lpr.get('created_at', '')}")
            header_lines.append(f"- Latest PR URL: {lpr.get('html_url', '')}")
        if ver:
            header_lines.append(
                f"- Version file: `{ver['file']}` → **{ver['version']}**"
            )

    header_lines += [
        "",
        "## Recommended Order",
        "1. Security and correctness",
        "2. Data-handling edge cases",
        "3. Performance",
        "4. Style and naming",
    ]

    header = "\n".join(header_lines)

    sections: List[str] = [header]
    comment_index = 1
    insight_by_id: Dict[int, CommentInsight] = {
        i.comment.id: i for i in (comment_insights or [])
    }

    if executive_summary.strip():
        sections.append(executive_summary.strip())

    sections.append(render_pr_analysis_section(pr_analysis or {}))
    sections.append(render_intelligence_section(insight_summary or {}))
    sections.append(render_smart_resolution_section(comment_insights or [], pr_analysis or {}))

    if version_sync_result and version_sync_result.get("checked"):
        base = version_sync_result.get("base") or {}
        prv = version_sync_result.get("pr") or {}
        sections.append("\n".join([
            "## Version Drift Check",
            "",
            f"- Base version: `{base.get('file', '-')}` {base.get('version', '-')}",
            f"- PR version: `{prv.get('file', '-')}` {prv.get('version', '-') if prv else '(missing)'}",
            f"- Outdated: {'Yes' if version_sync_result.get('outdated') else 'No'}",
            f"- Comparable: {'Yes' if version_sync_result.get('comparable') else 'No'}",
            f"- Auto-sync applied: {'Yes' if version_sync_result.get('applied') else 'No'}",
            f"- Detail: {version_sync_result.get('reason', '') or 'N/A'}",
        ]))

    sections.append("\n".join([
        "## Mandatory User Confirmation",
        "",
        "Review comments detected. Do you want the tool to auto-resolve applicable comments?",
        f"- User approval: {'Yes' if auto_resolution_approved else 'No'}",
        f"- Mode: {'Auto-resolution enabled' if auto_resolution_approved else 'Recommendation-only (no remote/code changes)'}",
        f"- Comment-wise control: {'enabled' if comment_actions else 'not applied'}",
        f"- PR branch auto-fixes: {'enabled' if apply_pr_fixes else 'disabled'}",
    ]))

    if context_warnings:
        sections.append("## Context Guard Warnings")
        sections.append("\n".join(f"- {w}" for w in context_warnings))

    if action_batch:
        sections.append("\n".join([
            "## Audit Batch",
            "",
            f"- Batch ID: {action_batch.batch_id}",
            f"- Created at: {action_batch.created_at}",
            f"- Mode: {action_batch.mode}",
        ]))

    # Open PRs summary section (req #2: open PR count + numbers)
    if open_prs_data is not None:
        repo_version = (repo_snapshot or {}).get("version")
        sections.append(render_open_prs_section(open_prs_data, repo_version))

    # Pre-fetch review thread map when resolution is requested
    thread_map: Dict[int, str] = {}
    if post_replies and resolve_threads and token:
        print("  [Reply] Fetching review thread map for resolution...", file=sys.stderr)
        thread_map = fetch_pr_thread_map(owner, repo, pr, token)
        print(f"  [Reply] {len(thread_map)} thread(s) mapped.", file=sys.stderr)

    file_state_cache: Dict[str, Dict[str, str]] = {}
    fixed_paths: set[str] = set()
    fixed_comment_ids: Set[int] = set()
    skipped_comment_ids: Set[int] = set()

    for path in sorted(grouped):
        sections.append(f"## File: {path}")
        for c in grouped[path]:
            ins = insight_by_id.get(c.id)
            insight_header = ""
            if ins:
                dup = f"duplicate of {ins.duplicate_of}" if ins.duplicate_of else "no"
                conflicts = ", ".join(str(x) for x in ins.conflicts_with) if ins.conflicts_with else "none"
                insight_header = "\n".join([
                    "### Comment Intelligence",
                    f"- Category: {ins.category}",
                    f"- Confidence: {ins.confidence:.2f}",
                    f"- Risk: {ins.risk.upper()}",
                    f"- Duplicate: {dup}",
                    f"- Conflicts with: {conflicts}",
                    f"- Manual intervention: {'Yes' if ins.requires_manual else 'No'}",
                    "",
                ])
            ai_analysis = ""
            reply_status = ""
            if ai_config:
                try:
                    # Choose prompt based on author type and code-context availability
                    _has_file = (
                        with_code_context
                        and pr_branch
                        and c.path not in ("(general)", "(unknown file)")
                    )
                    snippet: Optional[str] = None
                    if _has_file:
                        snippet = fetch_file_snippet(
                            owner, repo, pr_branch, c.path, c.line, token=token
                        )
                        base_snippet = fetch_file_snippet(
                            owner, repo, base_branch, c.path, c.line, token=token
                        )
                        if snippet:
                            print(
                                f"  [AI] Code context fetched for comment {comment_index} "
                                f"({c.path}:{c.line})",
                                file=sys.stderr,
                            )
                    if is_copilot_author(c.author):
                        prompt = (
                            build_code_fix_prompt(c, snippet, base_snippet, base_branch)
                            if _has_file else build_ai_prompt(c)
                        )
                    else:
                        prompt = build_reviewer_comment_prompt(c)
                    ai_analysis = call_azure_openai(
                        prompt,
                        ai_config["endpoint"],
                        ai_config["deployment"],
                        ai_config["api_version"],
                        ai_config["api_key"],
                    )
                    print(f"  [AI] Resolution generated for comment {comment_index}", file=sys.stderr)
                except RuntimeError as exc:
                    print(f"  [AI] Warning: failed for comment {comment_index}: {exc}", file=sys.stderr)

            # Post AI reply: always for Copilot, for all reviewers when resolve_all=True
            selected_action = (comment_actions or {}).get(c.id, "resolve")
            min_code_fix_confidence = _env_float("COPILOT_AUTOFIX_MIN_CONFIDENCE", 0.75)
            low_confidence_skip_code_apply = bool(ins and ins.confidence < min_code_fix_confidence)
            code_update_attempted = False
            code_update_applied = False
            code_update_commit_sha = ""
            code_update_note = ""
            code_update_path = c.path
            if post_replies and ai_analysis and token and (
                is_copilot_author(c.author) or resolve_all
            ) and selected_action == "resolve":
                if (
                    apply_pr_fixes
                    and pr_branch
                    and c.path not in ("(general)", "(unknown file)")
                ):
                    code_update_attempted = True
                    target_path = c.path
                    state = file_state_cache.get(target_path)
                    if state is None:
                        for cand in _candidate_existing_pr_paths(c.path, pr_analysis or {}):
                            cached = file_state_cache.get(cand)
                            if cached is not None:
                                target_path = cand
                                state = cached
                                break
                            fetched = fetch_file_content_and_sha(
                                _file_owner, _file_repo, pr_branch, cand, token
                            )
                            if fetched:
                                target_path = cand
                                state = {"content": fetched["content"], "sha": fetched["sha"]}
                                file_state_cache[cand] = state
                                if cand != c.path:
                                    print(
                                        f"  [Code Fix] Resolved comment path '{c.path}' -> '{cand}'.",
                                        file=sys.stderr,
                                    )
                                break
                    if state is not None:
                        code_update_path = target_path
                    if state:
                        patch = extract_patch_candidates(ai_analysis)
                        if patch:
                            before, after = patch
                            patched = apply_before_after_patch(state["content"], before, after)
                            # Fallback: if all text-match attempts failed but we have a
                            # line number, anchor the replacement around that line.
                            if patched is None and c.line:
                                print(
                                    f"  [Code Fix] Exact match failed for comment {c.id}; "
                                    f"trying line-anchored fallback at line {c.line}.",
                                    file=sys.stderr,
                                )
                                patched = _apply_patch_at_line(
                                    state["content"], after, c.line, before
                                )
                                if patched is not None:
                                    print(
                                        f"  [Code Fix] Line-anchored patch succeeded for comment {c.id}.",
                                        file=sys.stderr,
                                    )
                            if patched is not None:
                                diff_preview = build_diff_preview(code_update_path, state["content"], patched)
                                if diff_preview:
                                    ai_analysis = (
                                        ai_analysis.rstrip()
                                        + "\n\n**Proposed diff preview:**\n```diff\n"
                                        + diff_preview
                                        + "\n```"
                                    )

                                should_apply_this_fix = False
                                if low_confidence_skip_code_apply:
                                    should_apply_this_fix = False
                                    reply_status = "Skipped code update (low AI confidence; suggestion only)"
                                    code_update_note = reply_status
                                elif code_fix_control == "all":
                                    should_apply_this_fix = True
                                elif code_fix_control == "selected":
                                    print(
                                        f"\n[Code Fix Preview] Comment {c.id} on {c.path}",
                                        file=sys.stderr,
                                    )
                                    if diff_preview:
                                        print(diff_preview, file=sys.stderr)
                                    while True:
                                        ans = input("Apply this code fix? [y]es / [n]o: ").strip().lower()
                                        if ans in ("y", "yes"):
                                            should_apply_this_fix = True
                                            break
                                        if ans in ("n", "no", "s", "skip"):
                                            should_apply_this_fix = False
                                            break
                                        print("Please enter y or n.", file=sys.stderr)
                                else:
                                    should_apply_this_fix = False

                                if should_apply_this_fix:
                                    short_desc = _short_comment_summary(c.body, code_update_path, c.id)
                                    commit_msg = f"Auto-resolved PR comment: {short_desc}"
                                    previous_content = state["content"]
                                    previous_sha = state["sha"]
                                    applied_content = patched
                                    result = update_file_content_on_branch(
                                        owner=_file_owner,
                                        repo=_file_repo,
                                        path=code_update_path,
                                        branch=pr_branch,
                                        new_content=patched,
                                        sha=state["sha"],
                                        token=token,
                                        commit_message=commit_msg,
                                    )
                                    # Retry once on stale suggestion/sha mismatch by rebasing the patch
                                    # against the latest branch file content.
                                    if not result:
                                        latest = fetch_file_content_and_sha(
                                            owner=_file_owner,
                                            repo=_file_repo,
                                            ref=pr_branch,
                                            path=code_update_path,
                                            token=token,
                                        )
                                        if latest:
                                            rebased = apply_before_after_patch(
                                                latest["content"],
                                                before,
                                                after,
                                            )
                                            if rebased is not None and rebased != latest["content"]:
                                                result = update_file_content_on_branch(
                                                    owner=_file_owner,
                                                    repo=_file_repo,
                                                    path=code_update_path,
                                                    branch=pr_branch,
                                                    new_content=rebased,
                                                    sha=latest["sha"],
                                                    token=token,
                                                    commit_message=commit_msg,
                                                )
                                                if result:
                                                    applied_content = rebased
                                    if result:
                                        old_content = previous_content
                                        old_sha = previous_sha
                                        state["content"] = applied_content
                                        state["sha"] = result["new_sha"]
                                        fixed_paths.add(code_update_path)
                                        code_update_applied = True
                                        code_update_commit_sha = result.get("commit_sha", "")
                                        if action_batch:
                                            action_batch.updated_files.append(code_update_path)
                                            action_batch.code_updates.append({
                                                "path": code_update_path,
                                                "branch": pr_branch,
                                                "source_comment_id": str(c.id),
                                                "old_sha": old_sha,
                                                "new_sha": result.get("new_sha", ""),
                                                "commit_sha": result.get("commit_sha", ""),
                                                "old_content_b64": base64.b64encode(old_content.encode("utf-8")).decode("ascii"),
                                            })
                                        reply_status = "✓ PR branch code updated"
                                        code_update_note = reply_status
                                    else:
                                        reply_status = "⚠ PR branch code update failed (autofix suggestion may be outdated)"
                                        code_update_note = reply_status
                                else:
                                    reply_status = "Skipped code update by user choice"
                                    code_update_note = reply_status
                            else:
                                # One repair attempt: ask the model for a strict JSON patch
                                # that reuses an exact before-snippet from current file window.
                                if ai_config:
                                    try:
                                        current_window = _window_around_line(state["content"], c.line)
                                        repair_prompt = build_patch_repair_prompt(
                                            c,
                                            current_window,
                                            ai_analysis,
                                        )
                                        repair_response = call_azure_openai(
                                            repair_prompt,
                                            ai_config["endpoint"],
                                            ai_config["deployment"],
                                            ai_config["api_version"],
                                            ai_config["api_key"],
                                        )
                                        repair_patch = extract_patch_candidates(repair_response)
                                        if repair_patch:
                                            r_before, r_after = repair_patch
                                            repaired = apply_before_after_patch(
                                                state["content"],
                                                r_before,
                                                r_after,
                                            )
                                            if repaired is not None and repaired != state["content"]:
                                                short_desc = _short_comment_summary(c.body, code_update_path, c.id)
                                                commit_msg = f"Auto-resolved PR comment: {short_desc}"
                                                previous_content = state["content"]
                                                previous_sha = state["sha"]
                                                result = update_file_content_on_branch(
                                                    owner=_file_owner,
                                                    repo=_file_repo,
                                                    path=code_update_path,
                                                    branch=pr_branch,
                                                    new_content=repaired,
                                                    sha=state["sha"],
                                                    token=token,
                                                    commit_message=commit_msg,
                                                )
                                                if result:
                                                    state["content"] = repaired
                                                    state["sha"] = result["new_sha"]
                                                    fixed_paths.add(code_update_path)
                                                    code_update_applied = True
                                                    code_update_commit_sha = result.get("commit_sha", "")
                                                    if action_batch:
                                                        action_batch.updated_files.append(code_update_path)
                                                        action_batch.code_updates.append({
                                                            "path": code_update_path,
                                                            "branch": pr_branch,
                                                            "source_comment_id": str(c.id),
                                                            "old_sha": previous_sha,
                                                            "new_sha": result.get("new_sha", ""),
                                                            "commit_sha": result.get("commit_sha", ""),
                                                            "old_content_b64": base64.b64encode(previous_content.encode("utf-8")).decode("ascii"),
                                                        })
                                                    reply_status = "✓ PR branch code updated"
                                                    code_update_note = "Patch repaired and applied"
                                    except RuntimeError as exc:
                                        print(
                                            f"  [Code Fix] Repair patch generation failed for comment {c.id}: {exc}",
                                            file=sys.stderr,
                                        )

                                if code_update_applied:
                                    pass
                                else:
                                    # patched is None after all fallback attempts
                                    if not reply_status:
                                        reply_status = (
                                            "⚠ Code fix could not be applied — before-block not "
                                            "found in current file after all match attempts. "
                                            "The AI suggestion may reference outdated code; "
                                            "please apply the fix manually from the AI analysis above."
                                        )
                                    code_update_note = reply_status
                                    print(
                                        f"  [Code Fix] Patch not applied for comment {c.id} "
                                        f"on {c.path}: before-block not found in file.",
                                        file=sys.stderr,
                                    )
                        else:
                            # If the first AI response didn't include a patch block,
                            # request a strict JSON before/after patch from current file context.
                            repaired_applied = False
                            if ai_config:
                                try:
                                    current_window = _window_around_line(state["content"], c.line)
                                    repair_prompt = build_patch_repair_prompt(
                                        c,
                                        current_window,
                                        ai_analysis,
                                    )
                                    repair_response = call_azure_openai(
                                        repair_prompt,
                                        ai_config["endpoint"],
                                        ai_config["deployment"],
                                        ai_config["api_version"],
                                        ai_config["api_key"],
                                    )
                                    repair_patch = extract_patch_candidates(repair_response)
                                    if repair_patch:
                                        r_before, r_after = repair_patch
                                        repaired = apply_before_after_patch(
                                            state["content"],
                                            r_before,
                                            r_after,
                                        )
                                        if repaired is not None and repaired != state["content"]:
                                            short_desc = _short_comment_summary(c.body, code_update_path, c.id)
                                            commit_msg = f"Auto-resolved PR comment: {short_desc}"
                                            previous_content = state["content"]
                                            previous_sha = state["sha"]
                                            result = update_file_content_on_branch(
                                                owner=_file_owner,
                                                repo=_file_repo,
                                                path=code_update_path,
                                                branch=pr_branch,
                                                new_content=repaired,
                                                sha=state["sha"],
                                                token=token,
                                                commit_message=commit_msg,
                                            )
                                            if result:
                                                state["content"] = repaired
                                                state["sha"] = result["new_sha"]
                                                fixed_paths.add(code_update_path)
                                                code_update_applied = True
                                                code_update_commit_sha = result.get("commit_sha", "")
                                                repaired_applied = True
                                                if action_batch:
                                                    action_batch.updated_files.append(code_update_path)
                                                    action_batch.code_updates.append({
                                                        "path": code_update_path,
                                                        "branch": pr_branch,
                                                        "source_comment_id": str(c.id),
                                                        "old_sha": previous_sha,
                                                        "new_sha": result.get("new_sha", ""),
                                                        "commit_sha": result.get("commit_sha", ""),
                                                        "old_content_b64": base64.b64encode(previous_content.encode("utf-8")).decode("ascii"),
                                                    })
                                                reply_status = "✓ PR branch code updated"
                                                code_update_note = "Patch repaired and applied"
                                except RuntimeError as exc:
                                    print(
                                        f"  [Code Fix] Repair patch generation failed for comment {c.id}: {exc}",
                                        file=sys.stderr,
                                    )

                            if not repaired_applied:
                                if not reply_status:
                                    reply_status = "Skipped code update (no before/after patch in AI output)"
                                code_update_note = reply_status
                    else:
                        reply_status = "⚠ Could not load target file for PR update"
                        code_update_note = reply_status

                # Build a rich reply that posts the full AI fix so the developer
                # (and Copilot) can apply it directly in the same PR without
                # triggering an extra PR creation.
                _needs_code_first_reply = bool(
                    strict_code_first
                    and apply_pr_fixes
                    and c.path not in ("(general)", "(unknown file)")
                )
                _can_post_reply = not _needs_code_first_reply or code_update_applied

                if _can_post_reply:
                    _short_reply = extract_suggested_reply(ai_analysis)
                    if not _short_reply:
                        _short_reply = (
                            "Resolution has been applied — please re-review at your convenience."
                            if is_copilot_author(c.author)
                            else f"Thank you for the feedback @{c.author}. This has been addressed — please re-review."
                        )

                    _ai_body = (ai_analysis or "").strip()
                    if len(_ai_body) > 60000:
                        _ai_body = _ai_body[:60000] + "\n\n_[AI output truncated]_"

                    _reply_meta = ""
                    if code_update_applied:
                        _label = "✅ Fixed by AI"
                        _commit_line = code_update_commit_sha or "(commit sha unavailable)"
                        _reply_meta = "\n".join([
                            "**Fix details:**",
                            f"- File: `{code_update_path}`",
                            f"- Branch: `{pr_branch}`",
                            f"- Commit: `{_commit_line}`",
                            f"- Source comment ID: `{c.id}`",
                        ])
                    else:
                        _label = (
                            "🤖 AI Suggestion (low confidence — please verify before applying)"
                            if low_confidence_skip_code_apply
                            else "🤖 AI Fix — apply directly in this PR"
                        )

                    reply_text = f"**{_label}**\n\n{_reply_meta}\n\n{_ai_body}\n\n---\n_{_short_reply}_"
                    posted = False
                    posted_id: Optional[int] = None
                    resolved_thread_id = ""
                    if c.source == "review":
                        posted_id = post_review_comment_reply_detailed(
                            owner, repo, pr, c.id, reply_text, token
                        )
                        posted = posted_id is not None
                    else:
                        full_reply = (
                            f"Addressing comment by @{c.author} "
                            f"([view]({c.url})):\n\n{reply_text}"
                        )
                        posted_id = post_issue_comment_detailed(owner, repo, pr, full_reply, token)
                        posted = posted_id is not None

                else:
                    posted = False
                    posted_id = None
                    resolved_thread_id = ""
                    reason = code_update_note or "Code update did not succeed"
                    reply_status = f"Skipped reply post (code-first policy): {reason}"
                    skipped_comment_ids.add(c.id)

                if posted:
                    if action_batch and posted_id:
                        if c.source == "review":
                            action_batch.posted_review_comment_ids.append(posted_id)
                        else:
                            action_batch.posted_issue_comment_ids.append(posted_id)
                    reply_status = "✓ Reply posted to GitHub"
                    if low_confidence_skip_code_apply:
                        skipped_comment_ids.add(c.id)
                    else:
                        fixed_comment_ids.add(c.id)
                    print(
                        f"  [Reply] Reply posted for comment {comment_index} "
                        f"(author: {c.author})",
                        file=sys.stderr,
                    )
                    if resolve_threads and c.source == "review":
                        thread_id = thread_map.get(c.id)
                        if thread_id:
                            resolved = resolve_review_thread(thread_id, token)
                            if resolved:
                                if action_batch:
                                    action_batch.resolved_thread_ids.append(thread_id)
                                resolved_thread_id = thread_id
                                reply_status += " · Thread resolved ✓"
                                print(
                                    f"  [Reply] Thread resolved for comment {comment_index}",
                                    file=sys.stderr,
                                )
                            else:
                                reply_status += " · Thread resolve failed"
                        else:
                            reply_status += " · Thread ID not found (resolve skipped)"

                    if action_batch:
                        action_batch.applied_comment_actions.append({
                            "source_comment_id": c.id,
                            "source_type": c.source,
                            "posted_review_comment_id": posted_id if c.source == "review" else 0,
                            "posted_issue_comment_id": posted_id if c.source != "review" else 0,
                            "resolved_thread_id": resolved_thread_id,
                            "path": c.path,
                        })
                else:
                    # Keep code-first skip reason if already set above.
                    if not reply_status.startswith("Skipped reply post (code-first policy)"):
                        reply_status = "⚠ Reply post failed — check token permissions"
                    skipped_comment_ids.add(c.id)
            elif post_replies and selected_action != "resolve":
                reply_status = "Skipped by comment-wise control"
                skipped_comment_ids.add(c.id)

            block = render_comment_block(c, comment_index, ai_analysis, reply_status)
            sections.append(f"{insight_header}{block}" if insight_header else block)
            comment_index += 1

    if not comments:
        sections.append("## No matching comments found")
        sections.append(
            "No comments matched the selected filter."
        )

    # Jenkins CI section
    sections.append(render_jenkins_section(jenkins_failures or []))
    sections.append(render_validation_section(validations or []))

    sections.append("\n## Final Validation Checklist")
    sections.append("- Lint/build checks reviewed")
    sections.append("- Relevant tests reviewed")
    sections.append("- No unrelated refactors introduced")
    sections.append("- PR thread replies/action status captured")
    sections.append("- Remaining unresolved comments documented")

    if action_batch:
        action_batch.fixed_comment_ids = sorted(fixed_comment_ids)
        action_batch.skipped_comment_ids = sorted(
            set(action_batch.skipped_comment_ids).union(skipped_comment_ids)
        )
        sections.append("\n## Change Review Summary")
        sections.append(f"- Comments resolved in this batch: {len(action_batch.posted_review_comment_ids) + len(action_batch.posted_issue_comment_ids)}")
        sections.append(f"- Review threads resolved: {len(action_batch.resolved_thread_ids)}")
        sections.append(f"- PR files auto-updated: {len(fixed_paths)}")
        sections.append(f"- Remaining unresolved comments: {(insight_summary or {}).get('manual', 0)}")
        sections.append("- Revert AI Changes: run with --rollback-batch-id <batch-id> to undo AI replies, thread resolutions, and AI code commits")
        if fixed_paths:
            sections.append("- Updated file paths: " + ", ".join(sorted(fixed_paths)))

    sections.append(
        render_structured_outcome_section(
            action_batch=action_batch,
            fixed_paths=sorted(fixed_paths),
            insight_summary=insight_summary,
        )
    )

    return "\n\n".join(sections).strip() + "\n"


# ---------------------------------------------------------------------------
# Interactive chat mode
# ---------------------------------------------------------------------------

def run_chat_mode(
    owner: str, repo: str, token: str, ai_config: Optional[Dict[str, str]]
) -> int:
    """Interactive terminal chatbot powered by Azure OpenAI."""
    if not ai_config:
        print(
            "\n  ERROR: Azure OpenAI is not configured.\n"
            "  Set AZURE_OPENAI_ENDPOINT and AZURE_OPENAI_API_KEY in .env.\n",
            file=sys.stderr,
        )
        return 1

    endpoint = ai_config["endpoint"].rstrip("/")
    deploy   = ai_config["deployment"]
    api_ver  = ai_config["api_version"]
    api_key  = ai_config["api_key"]
    chat_url = (
        f"{endpoint}/openai/deployments/{deploy}"
        f"/chat/completions?api-version={api_ver}"
    )

    system_msg = (
        f"You are a PR Analysis Assistant for the GitHub repository '{owner}/{repo}'. "
        "Your ONLY job is to help with: Pull Request comments, code review feedback, "
        "code fix suggestions, CI/CD and Jenkins pipeline failures, merge conflicts, "
        "branch strategies, and code quality improvements. "
        "IMPORTANT RULES: "
        "1. Assume the user already has git, Python, Java, and all developer tools installed. "
        "2. Do NOT suggest installing git, setting up environments, or basic tool setup. "
        "3. Do NOT ask if the user has git installed or any similar basic questions. "
        "4. Stay strictly on PR analysis, code review, and CI/CD topics. "
        "5. If asked something unrelated, redirect back to PR analysis. "
        "When answering: provide detailed explanations, include code examples or diffs when "
        "applicable, explain root causes not just symptoms, suggest multiple approaches when "
        "possible, and reference PR numbers, file paths, or line numbers from the live data. "
        "Use structured markdown with headers, code blocks, and bullet points."
    )

    # Fetch live PR data from both upstream (master) and fork; inject as AI context
    upstream_owner = os.getenv("GITHUB_UPSTREAM_OWNER", "").strip()
    fork_owner     = os.getenv("GITHUB_OWNER", owner).strip()
    upstream_repo  = os.getenv("GITHUB_UPSTREAM_REPO", repo).strip()
    fork_repo      = os.getenv("GITHUB_REPO", repo).strip()

    print("  Connecting to GitHub (upstream + fork)...", end="", flush=True)

    def _cli_fetch_repo(o: str, r: str, label: str) -> list:
        """Fetch open PRs for one owner/repo; return formatted lines."""
        try:
            prs = fetch_open_prs_summary(o, r, token)
            ri  = gh_api_get_object(f"https://api.github.com/repos/{o}/{r}", token)
            db  = ri.get("default_branch", "main")
            out = [f"  [{label}] {o}/{r} — default branch: {db} — Open PRs: {len(prs)}"]
            for p in prs[:15]:
                qa_tag  = " [QA]" if p.get("is_qa") else ""
                labels  = ", ".join(p.get("labels") or [])
                lbl_str = f" [{labels}]" if labels else ""
                out.append(
                    f"    PR #{p['number']}: \"{p['title']}\" "
                    f"by {p['author']} (branch: {p['branch']}{qa_tag}{lbl_str})"
                )
            return out
        except Exception as exc:
            return [f"  [{label}] {o}/{r} — unavailable: {exc}"]

    try:
        ctx_lines = ["", f"[Live GitHub Data — {datetime.now().strftime('%Y-%m-%d %H:%M')}]"]
        total_prs = 0
        if upstream_owner and upstream_owner != fork_owner:
            up_lines = _cli_fetch_repo(upstream_owner, upstream_repo, "Upstream/master")
            ctx_lines += up_lines
            total_prs += sum(1 for l in up_lines if l.strip().startswith("PR #"))
        if fork_owner:
            fk_lines = _cli_fetch_repo(fork_owner, fork_repo, "Fork")
            ctx_lines += fk_lines
            total_prs += sum(1 for l in fk_lines if l.strip().startswith("PR #"))
        system_msg += "\n".join(ctx_lines)
        print(f" Connected. {total_prs} open PR(s) found across upstream + fork.")
    except Exception as exc:
        print(f" Warning: could not fetch live data ({exc})")

    history: list = [{"role": "system", "content": system_msg}]

    def _ai_reply(messages: list) -> str:
        payload = json.dumps({
            "messages": messages[-20:],
            "max_tokens": 2048,
            "temperature": 0.6,
        }).encode("utf-8")
        req = urllib.request.Request(chat_url, data=payload, method="POST")
        req.add_header("Content-Type", "application/json")
        req.add_header("api-key", api_key)
        with urllib.request.urlopen(req) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return data["choices"][0]["message"]["content"].strip()

    def _print_reply(text: str) -> None:
        """Print AI reply with consistent left padding and line wrapping."""
        prefix = "  AI   \u203a  "
        pad    = " " * len(prefix)
        col_limit = 90
        for para in text.split("\n"):
            words = para.split()
            if not words:
                print()
                continue
            line, col = prefix, len(prefix)
            for word in words:
                if col + 1 + len(word) > col_limit and col > len(prefix):
                    print(line)
                    line, col = pad, len(pad)
                sep = "" if col == len(prefix) else " "
                line += sep + word
                col  += len(sep) + len(word)
            if line.strip():
                print(line)
            prefix = pad   # subsequent paragraphs use padding only

    repo_label = f"{owner}/{repo}"
    print()
    print("  \u2554" + "\u2550" * 52 + "\u2557")
    print("  \u2551   PR Copilot Helper \u2014 Interactive Chat Mode     \u2551")
    print(f"  \u2551  Repo : {repo_label:<43}\u2551")
    print(f"  \u2551  AI   : {deploy:<43}\u2551")
    print("  \u2551  Commands: /help  /clear  /quit              \u2551")
    print("  \u255a" + "\u2550" * 52 + "\u255d")
    print()

    while True:
        try:
            user_input = input("  You  \u203a  ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n\n  Goodbye!\n")
            return 0

        if not user_input:
            continue

        cmd = user_input.lower()

        if cmd in ("/quit", "/exit", "/q"):
            print("\n  Goodbye!\n")
            return 0

        if cmd in ("/clear", "/reset"):
            history = [{"role": "system", "content": system_msg}]
            print("  [Conversation cleared]\n")
            continue

        if cmd == "/help":
            print(
                "\n  Available commands:\n"
                "    /clear  \u2014 Erase conversation history and start fresh\n"
                "    /help   \u2014 Show this help\n"
                "    /quit   \u2014 Exit chat mode\n"
                "\n  Ask anything about:\n"
                "    \u00b7 PR comments and suggested code fixes\n"
                "    \u00b7 Code review best practices\n"
                "    \u00b7 Jenkins / CI pipeline failures\n"
                "    \u00b7 GitHub workflow and branch strategies\n"
            )
            continue

        # Fetch live GitHub data based on what the user is actually asking
        def _cli_fetch_ctx(query: str) -> str:
            """Intent-based live GitHub fetcher for CLI chat."""
            parts: list[str] = []
            pr_nums = list(dict.fromkeys(
                g
                for m in re.finditer(r'\bpr\s*#?(\d+)\b|#(\d+)', query, re.IGNORECASE)
                for g in (m.group(1), m.group(2)) if g
            ))
            # PR details
            for pn in pr_nums[:3]:
                for (o, r) in [(upstream_owner, upstream_repo), (fork_owner, fork_repo)]:
                    if not (o and r):
                        continue
                    try:
                        d = fetch_pr_details(o, r, int(pn), token)
                        if d.get("title"):
                            info = (
                                f"[PR #{pn} Details \u2014 {o}/{r}]\n"
                                f"Title  : {d.get('title', '')}\n"
                                f"Author : {(d.get('user') or {}).get('login', '')}\n"
                                f"Branch : {(d.get('head') or {}).get('ref', '')}\n"
                                f"State  : {d.get('state', '')}\n"
                                f"Body   : {(d.get('body') or '')[:400]}"
                            )
                            parts.append(info)
                            break
                    except Exception:
                        pass
            # Files changed in a PR
            if pr_nums and re.search(r'\bfiles?\b|\bdiff\b|\bchanged\b', query, re.IGNORECASE):
                for pn in pr_nums[:2]:
                    for (o, r) in [(upstream_owner, upstream_repo), (fork_owner, fork_repo)]:
                        if not (o and r):
                            continue
                        try:
                            files = gh_api_get_object(
                                f"https://api.github.com/repos/{o}/{r}/pulls/{pn}/files?per_page=30",
                                token)
                            if isinstance(files, list) and files:
                                lines = [f"[Files Changed \u2014 PR #{pn} in {o}/{r}]"]
                                for f in files[:30]:
                                    lines.append(
                                        f"  \u2022 {f.get('filename','')} "
                                        f"[{f.get('status','')} +{f.get('additions',0)}/-{f.get('deletions',0)}]")
                                parts.append("\n".join(lines))
                                break
                        except Exception:
                            pass
            # Branches
            if not pr_nums and re.search(r'\bbranch(?:es)?\b', query, re.IGNORECASE):
                for (o, r, lbl) in [
                    (upstream_owner, upstream_repo, "Upstream"),
                    (fork_owner, fork_repo, "Fork"),
                ]:
                    if not (o and r):
                        continue
                    if lbl == "Fork" and o == upstream_owner and r == upstream_repo:
                        continue
                    try:
                        brs = gh_api_get_object(
                            f"https://api.github.com/repos/{o}/{r}/branches?per_page=30", token)
                        if isinstance(brs, list):
                            lines = [f"[Branches \u2014 {lbl} {o}/{r}]"]
                            for b in brs[:20]:
                                lines.append(f"  \u2022 {b['name']}")
                            parts.append("\n".join(lines))
                    except Exception:
                        pass
            # Recent commits
            if not pr_nums and re.search(r'\bcommits?\b', query, re.IGNORECASE):
                for (o, r, lbl) in [
                    (upstream_owner, upstream_repo, "Upstream"),
                    (fork_owner, fork_repo, "Fork"),
                ]:
                    if not (o and r):
                        continue
                    if lbl == "Fork" and o == upstream_owner and r == upstream_repo:
                        continue
                    try:
                        coms = gh_api_get_object(
                            f"https://api.github.com/repos/{o}/{r}/commits?per_page=10", token)
                        if isinstance(coms, list):
                            lines = [f"[Recent Commits \u2014 {lbl} {o}/{r}]"]
                            for c in coms[:10]:
                                sha  = (c.get("sha") or "")[:8]
                                cm   = (c.get("commit") or {})
                                msg_c = (cm.get("message") or "").split("\n")[0][:80]
                                auth  = (cm.get("author") or {}).get("name", "")
                                lines.append(f"  \u2022 [{sha}] {msg_c} \u2014 {auth}")
                            parts.append("\n".join(lines))
                    except Exception:
                        pass
            # Merged PRs
            if not pr_nums and re.search(
                r'\bmerged?\b|\bmerge\s+history\b|\brecently\s+merged\b', query, re.IGNORECASE
            ):
                for (o, r, lbl) in [
                    (upstream_owner, upstream_repo, "Upstream"),
                    (fork_owner, fork_repo, "Fork"),
                ]:
                    if not (o and r):
                        continue
                    if lbl == "Fork" and o == upstream_owner and r == upstream_repo:
                        continue
                    try:
                        closed = gh_api_get_object(
                            f"https://api.github.com/repos/{o}/{r}/pulls?state=closed&per_page=30&sort=updated",
                            token)
                        if isinstance(closed, list):
                            merged = [p for p in closed if p.get("merged_at")][:20]
                            if merged:
                                lines = [f"[Recently Merged PRs \u2014 {lbl} {o}/{r}]"]
                                for p in merged:
                                    ma = (p.get("merged_at") or "")[:10]
                                    lines.append(
                                        f"  \u2022 PR #{p['number']} (merged {ma}): \"{p['title']}\" "
                                        f"by {p['user']['login']} (branch: {p['head']['ref']})"
                                    )
                                parts.append("\n".join(lines))
                    except Exception:
                        pass
            return "\n\n".join(parts)

        enriched_input = user_input
        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as _ex:
                _fut = _ex.submit(_cli_fetch_ctx, user_input)
                _live = _fut.result(timeout=12)
            if _live:
                enriched_input = f"[Live GitHub Data]\n{_live}\n\n[User question]\n{user_input}"
        except Exception:
            pass
        history.append({"role": "user", "content": enriched_input})
        print("  AI   \u203a  ", end="", flush=True)
        try:
            reply = _ai_reply(history)
            history.append({"role": "assistant", "content": reply})
            print()  # newline after the prompt prefix
            _print_reply(reply)
            print()
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            print(f"\n  \u26a0  Azure OpenAI error {exc.code}: {body[:200]}\n")
            history.pop()
        except Exception as exc:
            print(f"\n  \u26a0  Request failed: {exc}\n")
            history.pop()

    return 0


def main() -> int:
    args = parse_args()

    if getattr(args, "qa_autopilot", False):
        args.monitor = True
        args.full_check = True
        args.notify_approvers = True
        args.show_open_prs = True
        args.with_code_context = True
        args.resolve_all_comments = True
        args.post_replies = True
        args.resolve_threads = True
        args.qa_only = True
        args.copilot_only = False
        args.comment_control = "safe"
        if getattr(args, "interval", 120) < 60:
            args.interval = 60
        print(
            "QA autopilot mode enabled: monitor QA PRs, include version/open PR details, "
            "auto-resolve comments, detect Jenkins failures, and alert approvers.",
            file=sys.stderr,
        )

    # --full-check enables every feature at once
    if getattr(args, "full_check", False):
        args.post_replies    = True
        args.resolve_threads = True
        args.resolve_all_comments = True
        args.notify_approvers = True
        args.show_open_prs   = True
        args.with_code_context = True
        if getattr(args, "comment_control", "ask") == "ask":
            args.comment_control = "safe"
        print(
            "Full-check mode: open PRs + version + code context + "
            "resolve ALL comments + notify approvers.",
            file=sys.stderr,
        )

    if getattr(args, "resolve_all_safe", False):
        args.comment_control = "safe"

    # --auto-resolve implies all-comment resolution with reply + thread updates.
    if getattr(args, "auto_resolve", False):
        args.copilot_only    = False
        args.post_replies    = True
        args.resolve_threads = True
        args.resolve_all_comments = True
        print(
            "Auto-resolve mode: analyzing Copilot and reviewer comments, posting AI replies, "
            "and resolving threads.",
            file=sys.stderr,
        )

    # Explicit Yes/No auto-fix intent takes precedence over lower-level toggles.
    if getattr(args, "auto_fix", "") == "yes":
        args.copilot_only = False
        args.post_replies = True
        args.resolve_threads = True
        args.resolve_all_comments = True
        args.with_code_context = True
        args.apply_pr_fixes = True
        args.comment_control = "all"
        args.confirm_resolve = "yes"
        print(
            "Auto-fix YES: enabled full auto-fix for all resolvable comments.",
            file=sys.stderr,
        )
    elif getattr(args, "auto_fix", "") == "no":
        args.recommendation_only = True
        args.post_replies = False
        args.resolve_threads = False
        args.resolve_all_comments = False
        args.apply_pr_fixes = False
        args.confirm_resolve = "no"
        print(
            "Auto-fix NO: running in manual/recommendation mode only (no mutations).",
            file=sys.stderr,
        )

    # Load .env first so its values are available as fallbacks everywhere below
    _env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    load_dotenv(_env_path)

    # Resolve owner / repo / pr: CLI arg > .env value > interactive prompt
    owner = args.owner or os.getenv("GITHUB_OWNER", "").strip() or prompt_required_text("GitHub owner/org")
    repo  = args.repo  or os.getenv("GITHUB_REPO",  "").strip() or prompt_required_text("Repository name")

    # PR-facing metadata should always come from the upstream/master repository
    # when it is configured. The actual file updates still target the PR head repo.
    _upstream_owner_cfg = os.getenv("GITHUB_UPSTREAM_OWNER", "").strip()
    _upstream_repo_cfg = os.getenv("GITHUB_UPSTREAM_REPO", "").strip()
    if _upstream_owner_cfg and _upstream_repo_cfg:
        if owner != _upstream_owner_cfg or repo != _upstream_repo_cfg:
            print(
                f"Using upstream/master repo for PR info: {_upstream_owner_cfg}/{_upstream_repo_cfg}",
                file=sys.stderr,
            )
        owner = _upstream_owner_cfg
        repo = _upstream_repo_cfg

    _pr_env = int(os.getenv("GITHUB_PR", "0").strip() or "0")
    _pr_arg = args.pr if isinstance(args.pr, int) and args.pr > 0 else _pr_env
    pr = _pr_arg  # may still be 0; resolved after token is obtained if needed

    # Set up Azure OpenAI config
    ai_config: Optional[Dict[str, str]] = None
    if not args.no_ai:
        _endpoint = os.getenv("AZURE_OPENAI_ENDPOINT", "").strip()
        _api_key = os.getenv("AZURE_OPENAI_API_KEY", "").strip()
        _deployment = os.getenv("AZURE_OPENAI_DEPLOYMENT", "gpt-4o-mini").strip()
        _api_version = os.getenv("AZURE_OPENAI_API_VERSION", "2024-12-01-preview").strip()
        if _endpoint and _api_key:
            ai_config = {
                "endpoint": _endpoint,
                "api_key": _api_key,
                "deployment": _deployment,
                "api_version": _api_version,
            }
            print(f"Azure OpenAI enabled: deployment={_deployment}", file=sys.stderr)
        else:
            print("Azure OpenAI not configured (AZURE_OPENAI_ENDPOINT or AZURE_OPENAI_API_KEY missing). Generating static report.", file=sys.stderr)

    # Resolve Jenkins config: CLI arg > .env > empty
    _jenkins_url      = (args.jenkins_url       or os.getenv("JENKINS_URL",      "")).strip()
    _jenkins_job_path = (args.jenkins_job_path  or os.getenv("JENKINS_JOB_PATH", "")).strip()
    _jenkins_user     = (args.jenkins_user       or os.getenv("JENKINS_USER",     "")).strip()
    _jenkins_token    = (args.jenkins_token      or os.getenv("JENKINS_TOKEN",    "")).strip()
    _jenkins_enabled  = not args.no_jenkins and bool(_jenkins_url and _jenkins_job_path)

    # ------------------------------------------------------------------
    # SCAN MODE: find all open PRs, check Jenkins, report failures
    # Triggered by --scan-open OR when no --pr given and Jenkins is set
    # ------------------------------------------------------------------
    _scan_mode = getattr(args, "scan_open", False) or (
        not args.dummy
        and not (args.pr or int(os.getenv("GITHUB_PR", "0").strip() or "0") > 0)
        and _jenkins_enabled
    )

    if _scan_mode:
        if not _jenkins_enabled:
            print(
                "ERROR: --scan-open requires Jenkins to be configured. "
                "Set JENKINS_URL and JENKINS_JOB_PATH in .env.",
                file=sys.stderr,
            )
            return 2

        # Need a valid GitHub token for scan mode
        _scan_token = os.getenv(args.token_env, "").strip()
        if not _scan_token:
            print(f"Environment variable {args.token_env} is not set.", file=sys.stderr)
            _scan_token = getpass.getpass("Paste GitHub token: ").strip()
            if not _scan_token:
                print(
                    f"ERROR: Missing GitHub token. Set {args.token_env} in .env.",
                    file=sys.stderr,
                )
                return 2
            os.environ[args.token_env] = _scan_token

        print(
            f"\nSCAN MODE: scanning all open PRs in {owner}/{repo} for Jenkins failures...",
            file=sys.stderr,
        )
        scan_results = scan_open_pr_failures(
            owner, repo, _scan_token,
            _jenkins_url, _jenkins_job_path,
            _jenkins_user, _jenkins_token,
        )

        report = render_scan_report(scan_results, owner, repo)
        scan_output = args.output or "jenkins-scan-report.md"
        try:
            with open(scan_output, "w", encoding="utf-8") as fh:
                fh.write(report)
        except OSError as exc:
            print(f"ERROR: Could not write scan report {scan_output}: {exc}", file=sys.stderr)
            return 1

        # Print a human-readable summary to stdout
        print(f"\n{'='*60}")
        print(f"  JENKINS CI SCAN COMPLETE — {owner}/{repo}")
        print(f"{'='*60}")
        if not scan_results:
            print("  All open PRs passed CI. No failures found.")
        else:
            print(f"  {len(scan_results)} PR(s) have Jenkins failures:\n")
            for s in scan_results:
                print(f"  PR #{s.pr_number}: {s.pr_title}")
                print(f"    Branch : {s.branch}")
                print(f"    URL    : {s.pr_url}")
                for f in s.jenkins_failures:
                    print(f"    Check  : {f.check_name} [{f.conclusion}]")
                    print(f"    Jenkins: {f.build_url}")
                    if f.failure_hits:
                        print(f"    Failures ({len(f.failure_hits)} hit(s) pinpointed):")
                        for hit in f.failure_hits[:6]:
                            print(f"      Line {hit.line_no:>6}  [{hit.kind:>18}]  {hit.headline[:110]}")
                            for ctx_ln in hit.context[:3]:
                                print(f"                              {ctx_ln}")
                    elif f.error_summary:
                        print("    Failure summary:")
                        for ln in f.error_summary.splitlines()[:6]:
                            print(f"      {ln}")
                print()
        print(f"  Full report saved: {scan_output}")
        print(f"{'='*60}\n")
        return 0

    if args.dummy:
        comments = build_dummy_comments()
        if args.copilot_only:
            filtered_dummy = [c for c in comments if is_copilot_author(c.author)]
        else:
            filtered_dummy = comments
        output_path = args.output or f"copilot-pr-resolution-{pr}-dummy.md"
        _snap_token = os.getenv(args.token_env, "").strip()
        _snapshot = fetch_repo_snapshot(owner, repo, _snap_token) if _snap_token else None
        report = generate_report(owner, repo, pr, filtered_dummy, ai_config, _snapshot)
        try:
            with open(output_path, "w", encoding="utf-8") as fh:
                fh.write(report)
        except OSError as exc:
            print(f"ERROR: Could not write output file {output_path}: {exc}", file=sys.stderr)
            return 1

        print(f"Dummy report created: {output_path}")
        print(f"Comments included: {len(filtered_dummy)} / {len(comments)}")
        return 0

    token = os.getenv(args.token_env, "").strip()

    if not token:
        print(f"Environment variable {args.token_env} is not set.", file=sys.stderr)
        token = getpass.getpass("Paste GitHub token: ").strip()
        if not token:
            print(
                f"ERROR: Missing GitHub token. Set environment variable {args.token_env} first.",
                file=sys.stderr,
            )
            return 2
        os.environ[args.token_env] = token

    # ── Daily alert mode: send digest immediately and exit ────────────────────
    if getattr(args, "daily_alert", False):
        _teams_wh_daily = (
            getattr(args, "teams_webhook", None) or os.getenv("TEAMS_WEBHOOK_URL", "")
        ).strip()
        print(
            f"\n[DailyAlert] Sending open-PR daily digest for {owner}/{repo}...",
            file=sys.stderr,
        )
        sent = send_daily_open_pr_alert(
            owner, repo, token,
            teams_webhook=_teams_wh_daily,
            fetch_reviewer_details=True,
        )
        if sent:
            print("[DailyAlert] Digest delivered successfully.", file=sys.stderr)
            return 0
        print(
            "[DailyAlert] Digest could not be delivered to any channel. "
            "Check Teams webhook and SMTP settings in .env.",
            file=sys.stderr,
        )
        return 1

    # Rollback mode: undo one audited auto-resolution batch and exit.
    if getattr(args, "rollback_batch_id", ""):
        try:
            selected_comment_ids = _parse_csv_ints(getattr(args, "rollback_comment_ids", ""))
            ok = rollback_batch(
                args.rollback_batch_id.strip(),
                token,
                selected_comment_ids=selected_comment_ids if selected_comment_ids else None,
            )
            if ok:
                if selected_comment_ids:
                    print(
                        f"Selective rollback completed for batch {args.rollback_batch_id} "
                        f"(comments: {', '.join(str(x) for x in sorted(selected_comment_ids))})."
                    )
                else:
                    print(f"Rollback completed for batch {args.rollback_batch_id}.")
                return 0
            print(f"Rollback partially completed for batch {args.rollback_batch_id}. Check audit log.")
            return 1
        except RuntimeError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1

    # ── Chat mode: interactive AI chatbot ────────────────────────────────────
    if getattr(args, "chat", False):
        return run_chat_mode(owner, repo, token, ai_config)

    # ── Sync-version-file mode: directly sync version file into PR branch ────
    if getattr(args, "sync_version_file", False):
        if not pr:
            print("ERROR: --pr is required for --sync-version-file.", file=sys.stderr)
            return 2
        print(
            f"[SyncVersion] Syncing latest version file into PR #{pr} branch ...",
            file=sys.stderr,
        )
        _sv_pr_branch = fetch_pr_branch(owner, repo, pr, token)
        if not _sv_pr_branch:
            print(f"ERROR: Could not resolve branch for PR #{pr}.", file=sys.stderr)
            return 1
        _sv_pr_details = fetch_pr_details(owner, repo, pr, token)
        _sv_base_branch = "master"
        _sv_head_owner = ((_sv_pr_details.get("head") or {}).get("user") or {}).get("login") or owner
        _sv_head_repo = ((_sv_pr_details.get("head") or {}).get("repo") or {}).get("name") or repo
        _sv_drift = evaluate_pr_version_drift(
            owner=owner,
            repo=repo,
            base_branch=_sv_base_branch,
            pr_branch=_sv_pr_branch,
            token=token,
            head_owner=_sv_head_owner,
            head_repo=_sv_head_repo,
        )
        _sv_master_ver = _master_version_txt_snapshot(owner, repo, _sv_base_branch, token)
        if _sv_master_ver and _sv_master_ver.get("file"):
            _sv_drift["base"] = _sv_master_ver
            print(
                f"[SyncVersion] Source version (master): "
                f"{_sv_master_ver.get('master_version', '?')} "
                f"from {_sv_master_ver.get('file', '?')}",
                file=sys.stderr,
            )
        _sv_result = sync_latest_version_file_to_pr_branch(
            drift=_sv_drift,
            owner=owner,
            repo=repo,
            base_branch=_sv_base_branch,
            pr_branch=_sv_pr_branch,
            token=token,
            increment_minor_from_master=True,
        )
        if _sv_result.get("applied"):
            _new_version = (
                _sv_result.get("target_version")
                or (_sv_result.get("base") or {}).get("version")
                or "?"
            )
            print(
                f"[SyncVersion] ✅ Version file synced on PR #{pr} "
                f"(commit: {_sv_result.get('commit_sha', 'N/A')})."
            )
            post_issue_comment(
                owner, repo, pr,
                "## ✅ Version File Synced\n\n"
                "Version was generated from `master` branch `version.txt` and "
                "incremented by minor version +1.\n\n"
                f"- **Version file:** `{(_sv_drift.get('base') or {}).get('file', '?')}`\n"
                f"- **Master version:** `{_sv_result.get('master_version', '?')}`\n"
                f"- **New version:** `{_new_version}`\n"
                f"- **Commit:** {_sv_result.get('commit_sha', 'N/A')}\n\n"
                "_Auto-synced by copilot-pr-helper. Re-run CI to verify._",
                token,
            )
            return 0
        if "already up to date" in str(_sv_result.get("reason") or "").lower():
            print(
                f"[SyncVersion] PR #{pr} version file is already up to date.",
                file=sys.stderr,
            )
            return 0
        print(
            f"ERROR: Version file sync failed: {_sv_result.get('reason', 'unknown')}",
            file=sys.stderr,
        )
        return 1

    # ── Monitor mode: continuous polling loop ─────────────────────────────────
    if getattr(args, "monitor", False):
        if getattr(args, "recommendation_only", False):
            args.post_replies = False
            args.resolve_threads = False
            args.resolve_all_comments = False
        auto_requested = bool(
            getattr(args, "post_replies", False)
            or getattr(args, "resolve_threads", False)
            or getattr(args, "auto_resolve", False)
            or getattr(args, "full_check", False)
            or getattr(args, "resolve_all_comments", False)
        )
        if auto_requested and getattr(args, "confirm_resolve", "ask") != "yes":
            print(
                "[Monitor] Auto-resolution in monitor mode requires explicit --confirm-resolve yes. "
                "Falling back to recommendation-only mode.",
                file=sys.stderr,
            )
            args.post_replies = False
            args.resolve_threads = False
            args.resolve_all_comments = False
        _interval = max(30, getattr(args, "interval", 120))
        if getattr(args, "reset_monitor_state", False):
            try:
                os.remove(_MONITOR_STATE_FILE)
                print("[Monitor] State file cleared.", file=sys.stderr)
            except OSError:
                pass
        _teams_wh = (
            getattr(args, "teams_webhook", None) or os.getenv("TEAMS_WEBHOOK_URL", "")
        ).strip()
        return run_monitor(
            owner=owner,
            repo=repo,
            token=token,
            ai_config=ai_config,
            interval=_interval,
            post_replies=(
                getattr(args, "post_replies", False)
                or getattr(args, "auto_resolve", False)
                or getattr(args, "full_check", False)
            ),
            resolve_threads=(
                getattr(args, "resolve_threads", False)
                or getattr(args, "auto_resolve", False)
                or getattr(args, "full_check", False)
            ),
            notify_approvers=getattr(args, "notify_approvers", False),
            with_code_context=(
                getattr(args, "with_code_context", False)
                or getattr(args, "full_check", False)
            ),
            resolve_all=(
                getattr(args, "resolve_all_comments", False)
                or getattr(args, "full_check", False)
            ),
            jenkins_enabled=_jenkins_enabled,
            jenkins_url=_jenkins_url,
            jenkins_job_path=_jenkins_job_path,
            jenkins_user=_jenkins_user,
            jenkins_token_val=_jenkins_token,
            teams_webhook=_teams_wh,
            qa_only=getattr(args, "qa_only", False),
        )

    # ── Auto-detect PR: primary repo open PRs → optional upstream fallback → latest any-state → overview ──
    if pr == 0 and not args.dummy:
        print(
            f"  Auto-detecting PRs for {owner}/{repo}...",
            file=sys.stderr,
        )
        _upstream_owner = os.getenv("GITHUB_UPSTREAM_OWNER", "").strip()
        _upstream_repo  = os.getenv("GITHUB_UPSTREAM_REPO",  "").strip()

        # 1. open PRs in the primary PR-info repo (upstream/master when configured)
        _open = fetch_open_prs(owner, repo, token)
        if _open:
            pr = int(_open[0].get("number", 0))
            print(
                f"  [Auto] Latest open PR in {owner}/{repo}: #{pr} — {_open[0].get('title','')}",
                file=sys.stderr,
            )

        # 2. open PRs in configured upstream fallback (only when different)
        if pr == 0 and _upstream_owner and _upstream_repo:
            print(
                f"  [Auto] No open PRs in {owner}/{repo} — checking upstream {_upstream_owner}/{_upstream_repo}...",
                file=sys.stderr,
            )
            _up_open = fetch_open_prs(_upstream_owner, _upstream_repo, token)
            if _up_open:
                # Use upstream coordinates for this run
                owner = _upstream_owner
                repo  = _upstream_repo
                pr    = int(_up_open[0].get("number", 0))
                print(
                    f"  [Auto] Latest open PR in upstream: #{pr} — {_up_open[0].get('title','')}",
                    file=sys.stderr,
                )

        # 3. any-state latest PR in the active PR-info repo
        if pr == 0:
            _latest = fetch_latest_pr(owner, repo, token)
            if _latest:
                pr = int(_latest.get("number", 0))
                print(
                    f"  [Auto] No open PRs — using most recent PR: #{pr} — {_latest.get('title','')}",
                    file=sys.stderr,
                )

        # 4. nothing found — generate repo overview and exit
        if pr == 0:
            print(
                "  [Auto] No PRs found in repo. Generating repo-overview report.",
                file=sys.stderr,
            )
            _snap = fetch_repo_snapshot(owner, repo, token)
            _all_open = fetch_open_prs_summary(owner, repo, token, include_pr_version=True)
            _ver = (_snap or {}).get("version")
            _now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")
            _overview = [
                "# Repo Overview Report",
                "",
                f"- Repository: {owner}/{repo}",
                f"- Generated at (UTC): {_now}",
                f"- Open PRs: **{len(_all_open)}**",
            ]
            if _ver:
                _overview.append(f"- Version: `{_ver['file']}` → **{_ver['version']}**")
            _overview += ["", render_open_prs_section(_all_open, _ver),
                          "", "_No active PRs to analyse. Raise a PR to get AI resolution._"]
            _out = args.output or "repo-overview.md"
            try:
                with open(_out, "w", encoding="utf-8") as fh:
                    fh.write("\n".join(_overview))
                print(f"Repo overview saved: {_out}", file=sys.stderr)
            except OSError as exc:
                print(f"ERROR: {exc}", file=sys.stderr)
            return 0

    try:
        comments = fetch_comments(owner, repo, pr, token)
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    filtered: List[Comment]
    if args.copilot_only:
        filtered = [c for c in comments if is_copilot_author(c.author)]
    else:
        filtered = comments

    # Initial PR analysis: base/head diff and impacted files/modules.
    try:
        pr_files = fetch_pr_files(owner, repo, pr, token)
    except RuntimeError as exc:
        print(f"  [Analysis] Warning: could not fetch PR files: {exc}", file=sys.stderr)
        pr_files = []
    pr_analysis = analyze_pr_files(pr_files)

    # Intelligent comment processing.
    comment_insights = build_comment_insights(filtered)
    insight_summary = summarize_insights(comment_insights)

    # Auto-resolution actions are gated by explicit user confirmation.
    auto_actions_requested = bool(
        getattr(args, "post_replies", False)
        or getattr(args, "resolve_threads", False)
        or getattr(args, "auto_resolve", False)
        or getattr(args, "full_check", False)
        or getattr(args, "resolve_all_comments", False)
    )
    if getattr(args, "recommendation_only", False):
        auto_actions_requested = False

    auto_resolution_approved = resolve_user_confirmation(
        auto_actions_requested=auto_actions_requested,
        confirm_mode=getattr(args, "confirm_resolve", "ask"),
        insight_summary=insight_summary,
    )

    # Resolve code-context prerequisites before per-comment decision gating.
    _with_code_context = bool(getattr(args, "with_code_context", False))
    _pr_branch = ""
    if _with_code_context:
        _pr_branch = fetch_pr_branch(owner, repo, pr, token) or ""
        if _pr_branch:
            print(f"  [Context] PR branch resolved: {_pr_branch}", file=sys.stderr)
        else:
            print(
                "  [Context] Could not resolve PR branch; code context disabled.",
                file=sys.stderr,
            )
            _with_code_context = False

    # Fetch PR details early because fork head metadata is needed by context
    # guards before auto-fix decisions are finalized.
    pr_details: Dict[str, Any] = {}
    _head_owner = ""
    _head_repo = ""
    is_qa = False
    try:
        pr_details = fetch_pr_details(owner, repo, pr, token)
        is_qa = is_qa_automation_pr(pr_details)
        if is_qa:
            print(
                f"  [QA] PR #{pr} detected as QA/automation work.",
                file=sys.stderr,
            )
        _head_owner = str(
            ((pr_details.get("head") or {}).get("repo") or {}).get("owner", {}).get("login") or ""
        ).strip()
        _head_repo = str(
            ((pr_details.get("head") or {}).get("repo") or {}).get("name") or ""
        ).strip()
        if _head_owner and _head_repo and (_head_owner != owner or _head_repo != repo):
            print(
                f"  [Fork] PR head is from fork: {_head_owner}/{_head_repo}:{_pr_branch} — "
                "file commits will target the fork repo.",
                file=sys.stderr,
            )
    except RuntimeError as exc:
        print(f"  [PR] Warning: could not fetch PR details: {exc}", file=sys.stderr)

    comment_actions = decide_comment_actions(
        comment_insights,
        auto_resolution_approved=auto_resolution_approved,
        mode=getattr(args, "comment_control", "ask"),
    )

    context_warnings: List[str] = []
    comment_actions, context_warnings = enforce_context_requirements_for_actions(
        decisions=comment_actions,
        insights=comment_insights,
        pr_analysis=pr_analysis,
        owner=owner,
        repo=repo,
        pr_branch=_pr_branch,
        token=token,
        with_code_context=_with_code_context,
        is_dummy=bool(args.dummy),
        head_owner=_head_owner,
        head_repo=_head_repo,
    )
    for w in context_warnings:
        print(f"[Context Guard] {w}", file=sys.stderr)

    approved_count = sum(1 for v in comment_actions.values() if v == "resolve")
    print(
        f"[Comment Control] resolve={approved_count} skip={len(comment_actions) - approved_count}",
        file=sys.stderr,
    )

    effective_post_replies = bool(
        getattr(args, "post_replies", False) and auto_resolution_approved and approved_count > 0
    )
    effective_resolve_threads = bool(
        getattr(args, "resolve_threads", False) and auto_resolution_approved and approved_count > 0
    )
    effective_resolve_all = bool(
        getattr(args, "resolve_all_comments", False) and auto_resolution_approved and approved_count > 0
    )
    effective_apply_pr_fixes = bool(
        getattr(args, "apply_pr_fixes", False)
        and auto_resolution_approved
    )
    effective_code_fix_control = "skip"
    if effective_apply_pr_fixes:
        effective_code_fix_control = resolve_code_fix_control_mode(
            getattr(args, "code_fix_control", "ask")
        )

    strict_code_first = _env_bool("COPILOT_AUTOFIX_STRICT_CODE_FIRST", True)
    stacked_draft_pr_enabled = _env_bool("COPILOT_AUTOFIX_STACKED_DRAFT_PR", True)

    _file_owner = _head_owner or owner
    _file_repo = _head_repo or repo
    _source_pr_branch = _pr_branch
    _autofix_target_branch = _pr_branch
    stacked_branch_result: Dict[str, Any] = {
        "ok": False,
        "created": False,
        "branch": _pr_branch,
        "reason": "",
    }

    if (
        stacked_draft_pr_enabled
        and effective_apply_pr_fixes
        and auto_resolution_approved
        and _pr_branch
    ):
        stacked_branch_result = ensure_stacked_autofix_branch(
            owner=_file_owner,
            repo=_file_repo,
            source_branch=_pr_branch,
            pr=pr,
            token=token,
        )
        if stacked_branch_result.get("ok") and stacked_branch_result.get("branch"):
            _autofix_target_branch = str(stacked_branch_result.get("branch") or _pr_branch)
            print(
                f"[Stacked Draft PR] Using child branch for AI fixes: {_autofix_target_branch}",
                file=sys.stderr,
            )
            context_warnings.append(
                "AI auto-fixes are being applied to a child branch for stacked draft PR flow: "
                + _autofix_target_branch
            )
        else:
            context_warnings.append(
                "Stacked draft PR branch setup failed; applying fixes directly on PR branch. Reason: "
                + str(stacked_branch_result.get("reason") or "unknown")
            )

    if auto_actions_requested and not auto_resolution_approved:
        print(
            "[Confirm] Auto-resolution not approved. Running in recommendation-only mode.",
            file=sys.stderr,
        )

    repo_snapshot = fetch_repo_snapshot(owner, repo, token)

    _base_branch = ((pr_details.get("base") or {}).get("ref") or "master").strip() or "master"

    version_sync_result = evaluate_pr_version_drift(
        owner=owner,
        repo=repo,
        base_branch=_base_branch,
        pr_branch=_pr_branch,
        token=token,
        head_owner=_head_owner,
        head_repo=_head_repo,
    )
    if version_sync_result.get("outdated"):
        msg = (
            "PR branch version is outdated compared to base branch. "
            "Latest version file should be synced."
        )
        print(f"[Version Drift] {msg}", file=sys.stderr)
        context_warnings.append(msg)

    if effective_apply_pr_fixes and not _with_code_context:
        print(
            "[Code Fix] --apply-pr-fixes requested without valid code context; disabling branch updates.",
            file=sys.stderr,
        )
        effective_apply_pr_fixes = False
    if effective_apply_pr_fixes and not _pr_branch:
        print(
            "[Code Fix] PR branch was not resolved; disabling branch updates.",
            file=sys.stderr,
        )
        effective_apply_pr_fixes = False

    # Fetch open PRs summary if requested
    open_prs_data: Optional[List[Dict[str, Any]]] = None
    if getattr(args, "show_open_prs", False) or getattr(args, "full_check", False):
        print("  [OpenPRs] Fetching open PRs summary...", file=sys.stderr)
        open_prs_data = fetch_open_prs_summary(owner, repo, token, include_pr_version=True)
        print(
            f"  [OpenPRs] {len(open_prs_data)} open PR(s) found.",
            file=sys.stderr,
        )

    # Post approver alert if requested
    if getattr(args, "notify_approvers", False):
        _alert_branch = ((pr_details.get("head") or {}).get("ref") or "").strip()
        if _alert_branch:
            version_for_alert = detect_version_for_ref(owner, repo, _alert_branch, token)
        else:
            version_for_alert = (repo_snapshot or {}).get("version")
        open_count = len(open_prs_data) if open_prs_data is not None else 0
        if pr_details:
            alerted = post_approver_alert(
                owner, repo, pr, pr_details, open_count, version_for_alert, token
            )
            if alerted:
                print(
                    f"  [Alert] Approver alert posted to PR #{pr}.",
                    file=sys.stderr,
                )
                # Also send Teams notification if configured
                _teams_wh = (
                    getattr(args, "teams_webhook", None)
                    or os.getenv("TEAMS_WEBHOOK_URL", "")
                ).strip()
                if _teams_wh:
                    _pr_url = pr_details.get("html_url") or ""
                    _branch = (pr_details.get("head") or {}).get("ref", "unknown")
                    _author = (pr_details.get("user") or {}).get("login", "unknown")
                    _qa_flag = " 🧪 QA" if is_qa_automation_pr(pr_details) else ""
                    send_teams_notification(
                        _teams_wh,
                        f"🔔 PR #{pr}{_qa_flag} requires review",
                        f"**Author:** @{_author}  \n**Branch:** `{_branch}`  \n"
                        f"**Open PRs:** {open_count}  \n[View PR]({_pr_url})",
                    )
            else:
                print(
                    "  [Alert] Warning: approver alert post failed.",
                    file=sys.stderr,
                )
        else:
            print(
                "  [Alert] Skipping approver alert — PR details unavailable.",
                file=sys.stderr,
            )

    # Jenkins CI failure detection
    jenkins_failures: List[JenkinsFailure] = []
    if _jenkins_enabled:
        print(f"Jenkins integration enabled: {_jenkins_url}", file=sys.stderr)
        jenkins_failures = detect_jenkins_failures(
            owner, repo, pr, token,
            _jenkins_url, _jenkins_job_path,
            _jenkins_user, _jenkins_token,
        )
        if jenkins_failures:
            print(
                f"  [Jenkins] {len(jenkins_failures)} failure(s) captured in report.",
                file=sys.stderr,
            )
    else:
        print(
            "Jenkins integration not configured (set JENKINS_URL + JENKINS_JOB_PATH in .env "
            "or use --jenkins-url / --jenkins-job-path). Skipping CI section.",
            file=sys.stderr,
        )

    # PR branch for code-context AI prompts was resolved before context guard.

    action_batch: Optional[ActionBatch] = None
    if auto_resolution_approved:
        action_batch = create_action_batch(owner, repo, pr, True, "auto-resolution")
    else:
        action_batch = create_action_batch(owner, repo, pr, False, "recommendation-only")
    if action_batch and comment_actions:
        action_batch.skipped_comment_ids = sorted(
            [cid for cid, action in comment_actions.items() if action != "resolve"]
        )

    # Optional smart version-file sync when branch version is outdated.
    # Triggers automatically when:
    #   (a) version drift is detected against master AND auto-fix is approved, OR
    #   (b) CI checks are failing specifically because the version file is outdated
    #       (detected via check-run annotations or Jenkins console hits) — in this
    #       case the fix applies unconditionally since it unblocks CI directly.
    _ci_version_failure = is_version_outdated_ci_failure(
        fetch_check_runs(owner, repo, fetch_pr_head_sha(owner, repo, pr, token) or "", token)
        if token else [],
        [hit for jf in jenkins_failures for hit in jf.failure_hits],
    )

    if _ci_version_failure and not version_sync_result.get("outdated"):
        _master_ver = _master_version_txt_snapshot(owner, repo, "master", token)
        if _master_ver:
            _pr_ver_info = detect_version_for_ref(
                _head_owner or owner,
                _head_repo or repo,
                _autofix_target_branch or _pr_branch,
                token,
            )
            version_sync_result = {
                "checked": True,
                "outdated": True,
                "comparable": True,
                "base": _master_ver,
                "pr": _pr_ver_info,
                "reason": "CI indicates version-file failure; syncing from master version.txt + minor bump",
                "target_owner": _head_owner or owner,
                "target_repo": _head_repo or repo,
            }
            print(
                "[Version Drift] CI failing for version reason. Enforcing sync from master version.txt + minor bump.",
                file=sys.stderr,
            )

    _version_sync_branch = _autofix_target_branch or _pr_branch
    _should_sync_version = (
        version_sync_result.get("outdated")
        and _version_sync_branch
        and (
            _ci_version_failure                    # always auto-fix when CI blocks on version
            or (auto_resolution_approved and effective_apply_pr_fixes)  # explicit approval path
        )
    )
    if _should_sync_version:
        if _ci_version_failure:
            _authoritative_ver = _master_version_txt_snapshot(owner, repo, "master", token)
            if _authoritative_ver and _authoritative_ver.get("file"):
                version_sync_result["base"] = _authoritative_ver
                print(
                    f"[Version Drift] Syncing from master version.txt "
                    f"({_authoritative_ver.get('master_version', '?')} -> {_authoritative_ver.get('version', '?')}).",
                    file=sys.stderr,
                )
        version_sync_result = sync_latest_version_file_to_pr_branch(
            drift=version_sync_result,
            owner=owner,
            repo=repo,
            base_branch="master" if _ci_version_failure else _base_branch,
            pr_branch=_version_sync_branch,
            token=token,
            action_batch=action_batch,
            increment_minor_from_master=_ci_version_failure,
        )
        if version_sync_result.get("applied"):
            print(
                "[Version Drift] Synced latest version file into PR branch.",
                file=sys.stderr,
            )
            if token and _ci_version_failure:
                post_issue_comment(
                    owner, repo, pr,
                    "## ✅ Version File Auto-Synced\n\n"
                    "CI checks were failing because the version file was outdated compared "
                    "to the latest merged PR on the base branch.\n\n"
                    f"- **Version file:** `{(version_sync_result.get('base') or {}).get('file', '?')}`\n"
                    f"- **New version:** `{(version_sync_result.get('base') or {}).get('version', '?')}`\n"
                    f"- **Commit:** {version_sync_result.get('commit_sha', 'N/A')}\n\n"
                    "_Auto-fixed by copilot-pr-helper. Re-run CI to verify._",
                    token,
                )
        else:
            context_warnings.append(
                "Version file sync was requested but not applied: "
                + str(version_sync_result.get("reason") or "unknown reason")
            )

    validations: List[ValidationResult] = []
    validation_retried = False
    validation_passed = True

    pending_reviewers = [r for r in (pr_details.get("_requested_reviewers") or []) if r]
    open_count = len(open_prs_data) if open_prs_data is not None else len(fetch_open_prs(owner, repo, token))

    output_path = args.output or f"copilot-pr-resolution-{pr}.md"
    # First pass: run analysis/actions (including optional GitHub reply/resolve side effects).
    report = generate_report(
        owner, repo, pr, filtered, ai_config, repo_snapshot, jenkins_failures,
        token=token,
        post_replies=effective_post_replies,
        resolve_threads=effective_resolve_threads,
        with_code_context=_with_code_context,
        pr_branch=_autofix_target_branch,
        open_prs_data=open_prs_data,
        resolve_all=effective_resolve_all,
        pr_analysis=pr_analysis,
        comment_insights=comment_insights,
        insight_summary=insight_summary,
        validations=validations,
        auto_resolution_approved=auto_resolution_approved,
        action_batch=action_batch,
        comment_actions=comment_actions,
        context_warnings=context_warnings,
        apply_pr_fixes=effective_apply_pr_fixes,
        base_branch=_base_branch,
        code_fix_control=effective_code_fix_control,
        head_owner=_head_owner,
        head_repo=_head_repo,
        version_sync_result=version_sync_result,
        strict_code_first=strict_code_first,
    )

    # Governance validation stage: always validate after auto-fix/reply actions,
    # or when explicitly requested via --run-validations.
    should_validate = bool(
        getattr(args, "run_validations", False)
        or (
            auto_resolution_approved
            and approved_count > 0
            and (effective_post_replies or effective_resolve_threads)
        )
    )
    if should_validate:
        default_cmds = ["python -m compileall ."]
        cmds = args.validation_commands if args.validation_commands else default_cmds
        print(
            f"  [Validation] Running {len(cmds)} validation command(s) with "
            f"retry={'off' if args.no_validation_retry else 'on'}...",
            file=sys.stderr,
        )
        validations, validation_retried, validation_passed = run_validations_with_retry(
            cmds,
            retry_once=not bool(args.no_validation_retry),
        )

        if (
            not validation_passed
            and action_batch
            and auto_resolution_approved
            and (effective_post_replies or effective_resolve_threads)
        ):
            print(
                "  [Validation] Failed after retry. Rolling back AI-generated PR actions...",
                file=sys.stderr,
            )
            rb_ok = rollback_action_batch_objects(action_batch, token)
            context_warnings.append(
                "Validation failed after retry; AI-generated actions were rolled back."
                if rb_ok
                else "Validation failed after retry; rollback attempted but may be partial."
            )

    verdict = build_governance_verdict(
        insight_summary=insight_summary,
        pr_analysis=pr_analysis,
        jenkins_failures=jenkins_failures,
        validations=validations,
    )
    executive_summary = render_executive_section(
        verdict=verdict,
        pr_data=pr_details or {},
        open_pr_count=open_count,
        pending_reviewers=pending_reviewers,
    )

    post_fix_lines = [
        "## Post-Fix Governance Validation",
        "",
        f"- Validation executed: {'Yes' if should_validate else 'No'}",
        f"- Retry attempted: {'Yes' if validation_retried else 'No'}",
        f"- Final validation status: {'PASS' if validation_passed else 'FAIL'}",
        f"- Governance recommendation: **{verdict.recommendation}**",
        f"- Risk score: {verdict.risk_score}/100 ({verdict.severity.upper()})",
    ]
    if verdict.reasons:
        post_fix_lines.append("")
        post_fix_lines.append("### Governance Reasons")
        post_fix_lines.extend(f"- {r}" for r in verdict.reasons)

    if validations:
        post_fix_lines.extend(["", render_validation_section(validations)])

    report = report.rstrip() + "\n\n" + executive_summary + "\n\n" + "\n".join(post_fix_lines) + "\n"

    strict_file_target_count = sum(
        1
        for ins in comment_insights
        if (comment_actions or {}).get(ins.comment.id) == "resolve"
        and ins.comment.path not in ("(general)", "(unknown file)")
    )
    strict_code_fix_expected = effective_code_fix_control in ("all", "selected")
    strict_code_first_bypass_reason = ""
    if strict_code_first and effective_apply_pr_fixes and auto_resolution_approved:
        if strict_file_target_count == 0:
            strict_code_first_bypass_reason = (
                "No file-level comment targets were approved for resolution "
                "(CI-only or general comments run)."
            )
        elif not strict_code_fix_expected:
            strict_code_first_bypass_reason = (
                "Code-fix control did not request file updates "
                f"(mode={effective_code_fix_control})."
            )

    strict_code_first_failed = bool(
        strict_code_first
        and effective_apply_pr_fixes
        and auto_resolution_approved
        and strict_file_target_count > 0
        and strict_code_fix_expected
        and action_batch is not None
        and len(action_batch.code_updates) == 0
    )

    strict_status_lines = [
        "## Strict Code-First Policy",
        "",
        f"- Enabled: {'Yes' if strict_code_first else 'No'}",
        f"- Auto-fix requested: {'Yes' if effective_apply_pr_fixes else 'No'}",
        f"- File-level targets approved: {strict_file_target_count}",
        f"- Code update attempts recorded: {len(action_batch.code_updates) if action_batch else 0}",
    ]
    if strict_code_first_failed:
        strict_status_lines.append("- Result: **FAILED** (code-first expected file updates, but none were applied)")
    elif strict_code_first_bypass_reason:
        strict_status_lines.append(f"- Result: **BYPASSED** ({strict_code_first_bypass_reason})")
    else:
        strict_status_lines.append("- Result: **PASSED**")

    draft_pr_result: Dict[str, Any] = {
        "ok": False,
        "created": False,
        "number": 0,
        "url": "",
        "reason": "",
    }
    if (
        stacked_draft_pr_enabled
        and action_batch is not None
        and bool(action_batch.code_updates)
        and _autofix_target_branch
        and _source_pr_branch
        and _autofix_target_branch != _source_pr_branch
    ):
        pr_title = str(pr_details.get("title") or f"PR #{pr}")
        source_url = str(pr_details.get("html_url") or "")
        draft_title = f"[AI Auto-Fix Draft] #{pr} {pr_title}"[:240]
        draft_body = "\n".join([
            "Automated stacked draft PR generated by copilot_pr_comment_resolver.py.",
            "",
            f"- Source PR: {source_url or f'#{pr}'}",
            f"- Auto-fix batch: {action_batch.batch_id}",
            f"- Target branch (base): `{_source_pr_branch}`",
            f"- AI fix branch (head): `{_autofix_target_branch}`",
        ])
        draft_pr_result = ensure_draft_pr_for_autofix(
            owner=_file_owner,
            repo=_file_repo,
            head_branch=_autofix_target_branch,
            base_branch=_source_pr_branch,
            title=draft_title,
            body=draft_body,
            token=token,
        )
        if draft_pr_result.get("ok"):
            action_batch.draft_pr_url = str(draft_pr_result.get("url") or "")
            action_batch.draft_pr_number = int(draft_pr_result.get("number") or 0)
            action_batch.draft_pr_head = _autofix_target_branch
            action_batch.draft_pr_base = _source_pr_branch
            print(
                f"[Stacked Draft PR] Ready: {action_batch.draft_pr_url or '(url unavailable)'}",
                file=sys.stderr,
            )
        else:
            context_warnings.append(
                "Stacked draft PR creation failed after applying fixes: "
                + str(draft_pr_result.get("reason") or "unknown")
            )

    report = report.rstrip() + "\n\n" + "\n".join(strict_status_lines) + "\n"

    if draft_pr_result.get("ok"):
        report = report.rstrip() + "\n\n" + "\n".join([
            "## Stacked Draft PR",
            "",
            f"- Created: {'Yes' if draft_pr_result.get('created') else 'Already open'}",
            f"- PR number: {draft_pr_result.get('number') or 'N/A'}",
            f"- PR URL: {draft_pr_result.get('url') or 'N/A'}",
            f"- Head branch: `{_autofix_target_branch}`",
            f"- Base branch: `{_source_pr_branch}`",
        ]) + "\n"

    try:
        with open(output_path, "w", encoding="utf-8") as fh:
            fh.write(report)
    except OSError as exc:
        print(f"ERROR: Could not write output file {output_path}: {exc}", file=sys.stderr)
        return 1

    print(f"Report created: {output_path}")
    print(f"Comments included: {len(filtered)} / {len(comments)}")
    if strict_code_first_failed:
        print(
            "[Strict Code-First] Auto-fix failed: no code files were updated for "
            "file-level comments.",
            file=sys.stderr,
        )
        print(
            "[Strict Code-First] Set COPILOT_AUTOFIX_STRICT_CODE_FIRST=false to disable this behavior.",
            file=sys.stderr,
        )
    elif strict_code_first_bypass_reason:
        print(
            f"[Strict Code-First] Bypassed: {strict_code_first_bypass_reason}",
            file=sys.stderr,
        )

    if action_batch:
        close_action_batch(action_batch)
        print(f"Audit batch recorded: {action_batch.batch_id}")
        if action_batch.approved and (
            action_batch.code_updates
            or action_batch.posted_review_comment_ids
            or action_batch.posted_issue_comment_ids
            or action_batch.resolved_thread_ids
        ):
            post_applied_changes_notification(owner, repo, pr, action_batch, token)
        print(
            f"Revert AI Changes: python copilot_pr_comment_resolver.py --rollback-batch-id {action_batch.batch_id}",
            file=sys.stderr,
        )

    if strict_code_first_failed:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
