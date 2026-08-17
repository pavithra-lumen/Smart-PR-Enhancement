#!/usr/bin/env python3
"""
viewer.py — Local web dashboard for copilot-pr-helper markdown reports.

Run:  python viewer.py
Then: http://localhost:8080
"""

from __future__ import annotations

import http.server
import base64
import subprocess
import csv
import io
import json
import os
import re
import ssl
import sys
import threading
import time
import uuid
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
import concurrent.futures
from datetime import datetime, timezone
from pathlib import Path

WORKSPACE = Path(__file__).parent
PORT = int(os.getenv("VIEWER_PORT", "8080"))

# ---------------------------------------------------------------------------
# .env loader & Azure OpenAI chat helper
# ---------------------------------------------------------------------------

def _load_env() -> dict:
    """Load key=value pairs from .env if present."""
    env: dict = {}
    env_file = WORKSPACE / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            env[k.strip()] = v.strip().strip('"').strip("'")
    return env


_ENV = _load_env()


def _env_bool(name: str, default: bool = False) -> bool:
  """Parse a boolean environment variable with a safe default."""
  raw = _ENV.get(name)
  if raw is None:
    return default
  return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def _autofix_preference() -> str:
  """Resolve auto-fix preference: direct | prompt | disabled."""
  raw = str(_ENV.get("VIEWER_AUTOFIX_PREFERENCE", "prompt")).strip().lower()
  if raw in {"direct", "prompt", "disabled"}:
    return raw
  return "prompt"


def _autofix_permission_level() -> str:
  """Resolve permission level: none | comments-only | code-update."""
  raw = str(_ENV.get("VIEWER_AUTOFIX_PERMISSION_LEVEL", "code-update")).strip().lower()
  aliases = {
    "none": "none",
    "disabled": "none",
    "off": "none",
    "comment-only": "comments-only",
    "comments-only": "comments-only",
    "comments": "comments-only",
    "code": "code-update",
    "code-update": "code-update",
    "full": "code-update",
  }
  return aliases.get(raw, "code-update")


def _autofix_default_scope() -> str:
  """Resolve default comment scope: all | copilot."""
  raw = str(_ENV.get("VIEWER_AUTOFIX_COMMENT_SCOPE", "all")).strip().lower()
  return "copilot" if raw == "copilot" else "all"


def _chat_with_azure(messages: list) -> str:
    """Send messages to Azure OpenAI and return the assistant reply."""
    endpoint = _ENV.get("AZURE_OPENAI_ENDPOINT", "").rstrip("/")
    api_key  = _ENV.get("AZURE_OPENAI_API_KEY", "")
    deploy   = _ENV.get("AZURE_OPENAI_DEPLOYMENT", "gpt-4o-mini")
    version  = _ENV.get("AZURE_OPENAI_API_VERSION", "2024-02-01")

    if not endpoint or not api_key:
        return (
            "\u26a0\ufe0f Azure OpenAI is not configured. "
            "Please set `AZURE_OPENAI_ENDPOINT` and `AZURE_OPENAI_API_KEY` in your `.env` file."
        )

    url = (
        f"{endpoint}/openai/deployments/{deploy}"
        f"/chat/completions?api-version={version}"
    )
    payload = json.dumps({
        "messages": messages,
      # Keep replies concise to reduce end-to-end latency.
      "max_tokens": 1024,
        "temperature": 0.1,
    }).encode()
    req = urllib.request.Request(url, data=payload, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("api-key", api_key)
    ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=30) as resp:
            data = json.loads(resp.read().decode())
            return data["choices"][0]["message"]["content"].strip()
    except urllib.error.HTTPError as exc:
        body = exc.read().decode(errors="ignore")
        return f"\u26a0\ufe0f Azure OpenAI error {exc.code}: {body[:300]}"
    except Exception as exc:
        return f"\u26a0\ufe0f Request failed: {exc}"


# ---------------------------------------------------------------------------
# Live GitHub context  (cached 5 min, injected into AI system prompt)
# ---------------------------------------------------------------------------

_gh_ctx_cache: dict = {"data": "", "ts": 0.0}
_gh_ctx_lock         = threading.Lock()
_pr_ctx_cache: dict  = {}   # {"{owner}/{repo}#{pr}": {"data": str, "ts": float}}
_latest_version_cache: dict = {"data": None, "ts": 0.0}
_latest_version_lock = threading.Lock()
_server_summary_cache: dict = {"data": None, "ts": 0.0}
_server_summary_lock = threading.Lock()
_pr_dashboard_cache: dict = {"data": None, "ts": 0.0}
_pr_dashboard_lock = threading.Lock()
_jenkins_insight_cache: dict = {}
_jenkins_insight_lock = threading.Lock()
_pr_action_jobs: dict = {}
_pr_action_jobs_lock = threading.Lock()
_pr_action_executor = concurrent.futures.ThreadPoolExecutor(max_workers=2)
_BRANCH_MASTER = "master"
_PR_UI_STATE_FILE = WORKSPACE / "pr-ui-state.json"
_AUTOFIX_AUDIT_FILE = WORKSPACE / "audit" / "autofix-audit.jsonl"
_ACTION_LOG_FILE = WORKSPACE / "audit" / "action-log.jsonl"

# ---------------------------------------------------------------------------
# Auto-Fix Audit Trail
# ---------------------------------------------------------------------------

def _write_autofix_audit(entry: dict) -> None:
    """Append a structured autofix audit entry to the JSONL audit log."""
    try:
        _AUTOFIX_AUDIT_FILE.parent.mkdir(parents=True, exist_ok=True)
        with _AUTOFIX_AUDIT_FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except Exception:
        pass


def _read_autofix_audit(pr: int, limit: int = 20) -> list[dict]:
    """Return the most recent audit entries for a given PR number."""
    entries: list[dict] = []
    try:
        if not _AUTOFIX_AUDIT_FILE.exists():
            return []
        for line in _AUTOFIX_AUDIT_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                if int(obj.get("pr") or 0) == pr:
                    entries.append(obj)
            except Exception:
                pass
    except Exception:
        pass
    return entries[-limit:]


def _parse_fix_summary_from_output(output: str) -> dict:
    """Extract structured fix summary from resolver command output."""
    files_changed: list[str] = []
    lines_changed = 0
    fixes_applied: list[str] = []
    skipped: list[str] = []

    for line in (output or "").splitlines():
        # Files modified: "  Modified: path/to/file.py"
        m = re.search(r"(?i)modified[:\s]+(.+\.[\w]+)", line)
        if m:
            f = m.group(1).strip()
            if f not in files_changed:
                files_changed.append(f)
        # Lines changed counter
        m2 = re.search(r"(\d+)\s+line[s]?\s+changed", line, re.IGNORECASE)
        if m2:
            lines_changed += int(m2.group(1))
        # Applied fix markers
        m3 = re.search(r"(?i)(applied|fixed|resolved)[:\s]+(.+)", line)
        if m3 and len(fixes_applied) < 20:
            fixes_applied.append(m3.group(2).strip()[:120])
        # Skipped suggestions
        m4 = re.search(r"(?i)skip(?:ped)?[:\s]+(.+)", line)
        if m4 and len(skipped) < 10:
            skipped.append(m4.group(1).strip()[:120])

    return {
        "files_changed": files_changed[:30],
        "lines_changed": lines_changed,
        "fixes_applied": fixes_applied,
        "skipped": skipped,
        "comment_ids": [],
    }


def _read_batch_comment_ids(batch_id: str) -> list[int]:
    """Read exact source comment IDs applied in a resolver batch from audit log."""
    batch_id = str(batch_id or "").strip()
    if not batch_id:
        return []

    try:
        if not _ACTION_LOG_FILE.exists():
            return []
        found: list[int] = []
        for line in _ACTION_LOG_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if str(obj.get("event") or "") != "batch-completed":
                continue
            if str(obj.get("batch_id") or "") != batch_id:
                continue

            ids: list[int] = []
            for raw in (obj.get("fixed_comment_ids") or []):
                try:
                    val = int(raw)
                except Exception:
                    continue
                if val > 0:
                    ids.append(val)
            found = sorted(set(ids))
        return found
    except Exception:
      return []


# ---------------------------------------------------------------------------
# Safety pre-check & command interpretation
# ---------------------------------------------------------------------------

_RISK_PATTERN = re.compile(
    r"(?i)(delete\s+(class|method|function|module|table|database)"
    r"|drop\s+table|remove\s+authentication|disable\s+(auth|security|ssl|tls)"
    r"|truncate\s+table|rm\s+-rf|format\s+drive)",
)


def _assess_fix_risk(comment_bodies: list[str]) -> dict:
    """
    Scan comment text for high-impact/risky change requests.
    Returns {'level': 'low'|'medium'|'high', 'reasons': [...]}
    """
    reasons: list[str] = []
    level = "low"
    combined = " ".join(comment_bodies)
    if _RISK_PATTERN.search(combined):
        reasons.append("Request contains potentially destructive operation keywords.")
        level = "high"
    security_keywords = ["secret", "password", "token", "credential", "api_key", "private_key"]
    if any(k in combined.lower() for k in security_keywords):
        reasons.append("Request involves security-sensitive fields.")
        level = "high" if level != "high" else level
    if len(comment_bodies) > 10:
        reasons.append(f"Large batch: {len(comment_bodies)} comments to process.")
        if level == "low":
            level = "medium"
    return {"level": level, "reasons": reasons}


_COMMAND_MAP: dict[str, str] = {
    # fix variants
    "fix all comments": "auto-fix",
    "fix all": "auto-fix",
    "apply all fixes": "auto-fix",
    "apply fixes": "auto-fix",
    "autofix": "auto-fix",
    "auto fix": "auto-fix",
    # safe-only
    "apply only security fixes": "fix-all-safe",
    "apply security fixes": "fix-all-safe",
    "fix safe": "fix-all-safe",
    "fix all safe": "fix-all-safe",
    "fix safe issues": "fix-all-safe",
    # revert
    "undo last fix": "revert",
    "undo ai fix": "revert",
    "revert last fix": "revert",
    "revert ai fix": "revert",
    "undo fix": "revert",
    "rollback": "revert",
    # analyze
    "analyze": "analyze",
    "analyse": "analyze",
    "review pr": "analyze",
    "analyze pr": "analyze",
    # plan
    "generate fix plan": "fix-plan",
    "fix plan": "fix-plan",
    "show fix plan": "fix-plan",
    # sync version file
    "sync version": "sync-version",
    "sync version file": "sync-version",
    "sync latest version": "sync-version",
    "sync latest version file": "sync-version",
    "update version file": "sync-version",
    "fix version": "sync-version",
    "fix version file": "sync-version",
}


def _interpret_command(raw: str) -> str:
    """Map a natural language command to a normalized action name."""
    cleaned = str(raw or "").strip().lower()
    # exact map first
    if cleaned in _COMMAND_MAP:
        return _COMMAND_MAP[cleaned]
    # substring match (longest key wins)
    best_key = ""
    for key in _COMMAND_MAP:
        if key in cleaned and len(key) > len(best_key):
            best_key = key
    if best_key:
        return _COMMAND_MAP[best_key]
    # fall through to existing normalizer
    return _normalize_pr_action(raw)


def _fetch_latest_version_info(force_refresh: bool = False) -> dict:
    """Return latest version from master branch version.txt history."""
    owner = (_ENV.get("GITHUB_UPSTREAM_OWNER") or _ENV.get("GITHUB_OWNER") or "").strip()
    repo = (_ENV.get("GITHUB_UPSTREAM_REPO") or _ENV.get("GITHUB_REPO") or "").strip()
    token = (_ENV.get("GITHUB_TOKEN") or "").strip()

    if not owner or not repo or not token:
        return {"status": "unavailable", "message": "Missing GitHub owner/repo/token"}

    with _latest_version_lock:
        if (not force_refresh) and time.time() - float(_latest_version_cache.get("ts", 0.0)) < 10:
            cached = _latest_version_cache.get("data")
            if isinstance(cached, dict):
                return cached

    try:
        base_branch = _BRANCH_MASTER
        commits = _gh_api_get(
            f"https://api.github.com/repos/{owner}/{repo}/commits"
            f"?sha={urllib.parse.quote(base_branch)}&path=version.txt&per_page=1",
            token,
        )
        if not isinstance(commits, list) or not commits:
            data = {"status": "not_found", "message": f"No version.txt commit on {base_branch}"}
        else:
            latest_commit = commits[0] if isinstance(commits[0], dict) else {}
            sha = str(latest_commit.get("sha") or "").strip()
            content_obj = _gh_api_get(
                f"https://api.github.com/repos/{owner}/{repo}/contents/version.txt?ref={urllib.parse.quote(sha)}",
                token,
            )
            raw = base64.b64decode((content_obj or {}).get("content") or "").decode("utf-8", errors="replace")
            first = (raw.splitlines()[:1] or [""])[0].strip()
            m = re.search(r"(?i)version\\s*=\\s*([0-9][^\\s]*)", first)
            version = m.group(1) if m else first

            pr_num = 0
            pr_url = ""
            merged_at = ""
            try:
                prs_for_commit = _gh_api_get(
                    f"https://api.github.com/repos/{owner}/{repo}/commits/{urllib.parse.quote(sha)}/pulls",
                    token,
                )
                if isinstance(prs_for_commit, list) and prs_for_commit:
                    pr0 = prs_for_commit[0] if isinstance(prs_for_commit[0], dict) else {}
                    pr_num = int(pr0.get("number") or 0)
                    pr_url = str(pr0.get("html_url") or "")
                    merged_at = str(pr0.get("merged_at") or "")
            except Exception:
                pass

            data = {
                "status": "ok",
                "owner": owner,
                "repo": repo,
                "baseBranch": base_branch,
                "pr": pr_num,
                "mergedAt": merged_at,
                "version": version,
                "raw": first,
                "url": pr_url,
                "commit": sha,
            }
    except Exception as exc:
        data = {"status": "error", "message": str(exc)}

    with _latest_version_lock:
        _latest_version_cache["data"] = data
        _latest_version_cache["ts"] = time.time()
    return data


def _is_copilot_user(login: str) -> bool:
  return "copilot" in (login or "").strip().lower()


def _build_copilot_comments_csv(rows: list[dict]) -> str:
  out = io.StringIO()
  writer = csv.writer(out)
  writer.writerow([
    "repo",
    "pr_number",
    "pr_state",
    "comment_type",
    "author",
    "created_at",
    "file_path",
    "line",
    "comment",
    "pr_url",
  ])
  for r in rows:
    writer.writerow([
      r.get("repo", ""),
      r.get("pr_number", ""),
      r.get("pr_state", ""),
      r.get("comment_type", ""),
      r.get("author", ""),
      r.get("created_at", ""),
      r.get("file_path", ""),
      r.get("line", ""),
      r.get("comment", ""),
      r.get("pr_url", ""),
    ])
  return out.getvalue()


def _load_pr_ui_state() -> dict:
    try:
        raw = json.loads(_PR_UI_STATE_FILE.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def _save_pr_ui_state(state: dict) -> None:
    try:
        _PR_UI_STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")
    except Exception:
        pass


def _risk_level(total: int, approver: int, bodies: list[str]) -> str:
    text = " ".join(bodies).lower()
    if any(k in text for k in ["security", "vulnerab", "injection", "auth", "secret"]):
        return "high"
    if approver >= 3 or total >= 6 or any(k in text for k in ["crash", "exception", "fail", "regression"]):
        return "medium"
    return "low"


def _confidence_score(risk: str, total_comments: int) -> float:
    if risk == "high":
        base = 0.62
    elif risk == "medium":
        base = 0.78
    else:
        base = 0.9
    penalty = min(0.15, total_comments * 0.01)
    return round(max(0.5, base - penalty), 2)


def _status_for_pr(pr_number: int, total_comments: int, state_map: dict) -> str:
    s = state_map.get(str(pr_number), {}) if isinstance(state_map, dict) else {}
    status = str(s.get("status") or "").strip()
    if status:
        return status
    if total_comments > 0:
        return "Pending Review"
    return "Manual Review Needed"


def _root_cause_from_hits(hits: list[dict], summary: str) -> str:
    if hits:
      kind = str((hits[0] or {}).get("kind") or "").upper()
      if kind == "COMPILATION_ERROR":
        return "Compilation/type error introduced by recent code changes"
      if kind == "TEST_FAILURE":
        return "Regression in test behavior or expected output mismatch"
      if kind == "EXCEPTION":
        return "Runtime exception likely caused by missing guard/invalid state"
      if kind == "BUILD_FAILURE":
        return "Build pipeline failure due to command or dependency breakage"
      return "Pipeline-reported failure requires targeted fix in changed modules"
    if "credentials not configured" in (summary or "").lower():
      return "Jenkins console was not accessible because credentials are missing"
    return "CI check failed but root cause lines were not available"


def _build_debug_recommendations(hits: list[dict], summary: str) -> list[str]:
    recs: list[str] = []
    kinds = {str(h.get("kind") or "").upper() for h in hits}
    if "COMPILATION_ERROR" in kinds:
      recs.append("Fix compiler-reported symbol/type errors in the referenced files and rerun the build.")
    if "TEST_FAILURE" in kinds:
      recs.append("Reproduce failing tests locally, then align assertions or business logic with intended behavior.")
    if "EXCEPTION" in kinds:
      recs.append("Add null/state guards and validate input assumptions around the failing execution path.")
    if "BUILD_FAILURE" in kinds:
      recs.append("Validate pipeline steps/dependency resolution and confirm build scripts are consistent with the branch.")
    if not recs:
      recs.append("Open Jenkins console from the build URL and inspect the first failing stage for actionable error context.")
    if "credentials not configured" in (summary or "").lower():
      recs.append("Configure JENKINS_USER and JENKINS_TOKEN so the tool can fetch console-level root-cause evidence.")
    return recs[:3]


def _ci_severity_from_hits(hits: list[dict], checks_failed: int) -> str:
    kinds = {str(h.get("kind") or "").upper() for h in hits}
    if "BUILD_FAILURE" in kinds or "COMPILATION_ERROR" in kinds or checks_failed >= 2:
      return "high"
    if "TEST_FAILURE" in kinds or "EXCEPTION" in kinds:
      return "medium"
    return "low"


def _extract_failure_location(headline: str, context_lines: list[str]) -> str:
    """Best-effort extraction of file/test location from Jenkins error text."""
    text = "\n".join([headline or "", *(context_lines or [])])

    # Generic compiler/runtime location: path.ext:line(:col)
    m = re.search(
      r"([A-Za-z0-9_./\\-]+\.(?:py|java|js|ts|tsx|jsx|cs|go|rb|php|kt|scala|c|cpp|h|hpp)):(\d+)(?::(\d+))?",
      text,
    )
    if m:
      file_path = m.group(1)
      line_no = m.group(2)
      col_no = m.group(3)
      return f"{file_path}:{line_no}{':' + col_no if col_no else ''}"

    # Java Maven style: [ERROR] path/File.java:[12,34]
    m = re.search(r"([A-Za-z0-9_./\\-]+\.java):\[(\d+),(\d+)\]", text)
    if m:
      return f"{m.group(1)}:{m.group(2)}:{m.group(3)}"

    # Python traceback style: File "...", line N
    m = re.search(r"File\s+\"([^\"]+)\",\s+line\s+(\d+)", text)
    if m:
      return f"{m.group(1)}:{m.group(2)}"

    # Pytest style: FAILED module/test_file.py::test_case
    m = re.search(r"FAILED\s+([^\s]+::[^\s]+)", text)
    if m:
      return m.group(1)

    return ""


def _collect_jenkins_insight(owner: str, repo: str, pr_num: int, token: str) -> dict:
    cache_key = f"{owner}/{repo}#{pr_num}"
    with _jenkins_insight_lock:
      cached = _jenkins_insight_cache.get(cache_key)
      if isinstance(cached, dict) and time.time() - float(cached.get("ts", 0.0)) < 120:
        return dict(cached.get("data") or {})

    base_url = (_ENV.get("JENKINS_URL") or "").strip()
    job_path = (_ENV.get("JENKINS_JOB_PATH") or "").strip()
    user = (_ENV.get("JENKINS_USER") or "").strip()
    api_token = (_ENV.get("JENKINS_TOKEN") or "").strip()

    if not (base_url and job_path and token):
      data = {
        "ci_failed": False,
        "ci_checks_failed": 0,
        "ci_severity": "low",
        "failed_checks": [],
        "failure_hits": [],
        "failure_summary": "",
        "root_cause": "",
        "debug_recommendations": [],
        "jenkins_url": "",
      }
    else:
      try:
        import copilot_pr_comment_resolver as resolver

        failures = resolver.detect_jenkins_failures(
          owner=owner,
          repo=repo,
          pr=pr_num,
          github_token=token,
          jenkins_base_url=base_url,
          jenkins_job_path=job_path,
          jenkins_user=user,
          jenkins_api_token=api_token,
        )
        flat_hits: list[dict] = []
        failed_checks: list[dict] = []
        summary_lines: list[str] = []
        jenkins_url = ""
        for failure in failures:
          check_name = str(getattr(failure, "check_name", "") or "")
          build_url = str(getattr(failure, "build_url", "") or "")
          failed_checks.append({
            "name": check_name,
            "conclusion": str(getattr(failure, "conclusion", "") or ""),
          })
          if not jenkins_url:
            jenkins_url = build_url
          for hit in list(getattr(failure, "failure_hits", []) or [])[:3]:
            headline = str(getattr(hit, "headline", "") or "")[:240]
            context_lines = [
              str(x)[:240] for x in list(getattr(hit, "context", []) or [])[:6]
            ]
            location = _extract_failure_location(headline, context_lines)
            flat_hits.append({
              "kind": str(getattr(hit, "kind", "") or ""),
              "line": int(getattr(hit, "line_no", 0) or 0),
              "headline": headline,
              "location": location,
              "check_name": check_name[:140],
              "build_url": build_url,
              "context": context_lines,
            })
          err = str(getattr(failure, "error_summary", "") or "").strip()
          if err:
            summary_lines.append(err)
        summary = "\n".join(summary_lines).strip()[:1000]
        ci_sev = _ci_severity_from_hits(flat_hits, len(failures))
        data = {
          "ci_failed": bool(failures),
          "ci_checks_failed": len(failures),
          "ci_severity": ci_sev,
          "failed_checks": failed_checks[:5],
          "failure_hits": flat_hits[:8],
          "failure_summary": summary,
          "root_cause": _root_cause_from_hits(flat_hits, summary) if failures else "",
          "debug_recommendations": _build_debug_recommendations(flat_hits, summary) if failures else [],
          "jenkins_url": jenkins_url,
        }
      except Exception as exc:
        data = {
          "ci_failed": False,
          "ci_checks_failed": 0,
          "ci_severity": "low",
          "failed_checks": [],
          "failure_hits": [],
          "failure_summary": f"Jenkins insight collection error: {exc}",
          "root_cause": "",
          "debug_recommendations": [],
          "jenkins_url": "",
        }

    with _jenkins_insight_lock:
      _jenkins_insight_cache[cache_key] = {"ts": time.time(), "data": dict(data)}
    return data


def _collect_pr_comment_breakdown(owner: str, repo: str, pr_num: int, token: str) -> dict:
    """Collect Copilot vs approver comment counts for a PR."""
    review_comments: list[dict] = []
    issue_comments: list[dict] = []
    try:
      review_raw = _gh_api_get(
        f"https://api.github.com/repos/{owner}/{repo}/pulls/{pr_num}/comments?per_page=100",
        token,
      )
      if isinstance(review_raw, list):
        review_comments = [c for c in review_raw if isinstance(c, dict)]
    except Exception:
      review_comments = []
    try:
      issue_raw = _gh_api_get(
        f"https://api.github.com/repos/{owner}/{repo}/issues/{pr_num}/comments?per_page=100",
        token,
      )
      if isinstance(issue_raw, list):
        issue_comments = [c for c in issue_raw if isinstance(c, dict)]
    except Exception:
      issue_comments = []

    all_rows: list[dict] = []
    for row in review_comments:
      all_rows.append({
        "comment_type": "review",
        "author": str((row.get("user") or {}).get("login") or ""),
        "body": str(row.get("body") or ""),
        "created_at": str(row.get("created_at") or ""),
      })
    for row in issue_comments:
      all_rows.append({
        "comment_type": "issue",
        "author": str((row.get("user") or {}).get("login") or ""),
        "body": str(row.get("body") or ""),
        "created_at": str(row.get("created_at") or ""),
      })

    all_rows.sort(key=lambda r: str(r.get("created_at") or ""), reverse=True)
    copilot = sum(1 for r in all_rows if _is_copilot_user(str(r.get("author") or "")))
    total = len(all_rows)
    approver = max(0, total - copilot)
    bodies = [str(r.get("body") or "") for r in all_rows[:40]]
    top_comments = [
      {
        "author": str(r.get("author") or ""),
        "body": str(r.get("body") or "")[:220],
        "comment_type": str(r.get("comment_type") or ""),
      }
      for r in all_rows[:3]
    ]
    return {
      "total": total,
      "copilot": copilot,
      "approver": approver,
      "top_comments": top_comments,
      "bodies": bodies,
    }


def _fetch_pr_dashboard(force_refresh: bool = False) -> dict:
    owner = (_ENV.get("GITHUB_UPSTREAM_OWNER") or _ENV.get("GITHUB_OWNER") or "").strip()
    repo = (_ENV.get("GITHUB_UPSTREAM_REPO") or _ENV.get("GITHUB_REPO") or "").strip()
    token = (_ENV.get("GITHUB_TOKEN") or "").strip()
    if not owner or not repo or not token:
        return {"status": "unavailable", "message": "Missing GitHub owner/repo/token", "items": []}

    with _pr_dashboard_lock:
        if (not force_refresh) and time.time() - float(_pr_dashboard_cache.get("ts", 0.0)) < 20:
            cached = _pr_dashboard_cache.get("data")
            if isinstance(cached, dict):
                return cached

    try:
      open_raw = _gh_api_get(
        f"https://api.github.com/repos/{owner}/{repo}/pulls"
        f"?state=open&base={urllib.parse.quote(_BRANCH_MASTER)}&per_page=20&sort=updated&direction=desc",
        token,
      )
    except Exception as exc:
      return {
        "status": "error",
        "message": f"Failed to fetch open PRs: {exc}",
        "owner": owner,
        "repo": repo,
        "items": [],
      }

    open_raw = open_raw if isinstance(open_raw, list) else []
    open_prs: list[dict] = []
    for p in open_raw[:10]:
      review_comment_count = int(p.get("review_comments") or 0)
      issue_comment_count = int(p.get("comments") or 0)
      open_prs.append({
        "number": int(p.get("number", 0)),
        "title": str(p.get("title") or ""),
        "author": str((p.get("user") or {}).get("login") or ""),
        "branch": str((p.get("head") or {}).get("ref") or ""),
        "review_status": "draft" if p.get("draft") else "review",
        "total_comments": review_comment_count + issue_comment_count,
      })

    state_map = _load_pr_ui_state()
    items: list[dict] = []
    for p in open_prs:
        pr_num = int(p.get("number") or 0)
        if not pr_num:
            continue
        total = int(p.get("total_comments") or 0)
        copilot = 0
        approver = total
        top_comments: list[dict] = []
        bodies: list[str] = []

        breakdown = _collect_pr_comment_breakdown(owner, repo, pr_num, token)
        total = int(breakdown.get("total") or total)
        copilot = int(breakdown.get("copilot") or 0)
        approver = int(breakdown.get("approver") or max(0, total - copilot))
        top_comments = list(breakdown.get("top_comments") or [])
        bodies = [str(x) for x in (breakdown.get("bodies") or [])]

        risk = _risk_level(total, approver, bodies)
        status = _status_for_pr(pr_num, total, state_map)
        comments_detected = total > 0
        jenkins = _collect_jenkins_insight(owner, repo, pr_num, token)
        if bool(jenkins.get("ci_failed")):
            status = "Validation Failed"
            sev = str(jenkins.get("ci_severity") or "high").lower()
            risk = "high" if sev == "high" else "medium"
        health = max(0, 100 - (15 if risk == "high" else 8 if risk == "medium" else 2) - min(40, total * 3))
        items.append({
            "pr_id": pr_num,
            "title": str(p.get("title") or ""),
            "author": str(p.get("author") or (p.get("user") or {}).get("login") or ""),
            "branch": str(p.get("branch") or ""),
            "review_status": str(p.get("review_status") or "unknown"),
            "total_comments": total,
            "copilot_comments": copilot,
            "approver_comments": approver,
            "risk": risk,
            "status_badge": status,
            "comments_detected": comments_detected,
            "ai_confidence": _confidence_score(risk, total),
            "health_score": health,
            "top_comments": top_comments,
            "ci_failed": bool(jenkins.get("ci_failed")),
            "ci_checks_failed": int(jenkins.get("ci_checks_failed") or 0),
            "ci_severity": str(jenkins.get("ci_severity") or "low"),
            "failed_checks": jenkins.get("failed_checks") or [],
            "failure_hits": jenkins.get("failure_hits") or [],
            "failure_summary": str(jenkins.get("failure_summary") or ""),
            "root_cause": str(jenkins.get("root_cause") or ""),
            "debug_recommendations": jenkins.get("debug_recommendations") or [],
            "jenkins_url": str(jenkins.get("jenkins_url") or ""),
        })

    severity_rank = {"high": 0, "medium": 1, "low": 2}
    items.sort(
        key=lambda it: (
            0 if bool(it.get("ci_failed")) else 1,
            severity_rank.get(str(it.get("ci_severity") or "low").lower(), 2),
            int(it.get("health_score") or 0),
            -int(it.get("pr_id") or 0),
        )
    )

    data = {
        "status": "ok",
        "owner": owner,
        "repo": repo,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "items": items,
    }
    with _pr_dashboard_lock:
        _pr_dashboard_cache["data"] = data
        _pr_dashboard_cache["ts"] = time.time()
    return data


def _run_resolver_command(args: list[str], timeout_sec: int = 1200) -> dict:
    cmd = [sys.executable, "copilot_pr_comment_resolver.py", *args]
    proc = subprocess.run(
        cmd,
        cwd=str(WORKSPACE),
        capture_output=True,
        text=True,
        timeout=timeout_sec,
        check=False,
    )
    out = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
    batch_match = re.search(r"Audit batch recorded:\s*([0-9a-fA-F\-]{36})", out)
    return {
        "ok": proc.returncode == 0,
        "code": proc.returncode,
        "output": out[-12000:],
        "batch_id": batch_match.group(1) if batch_match else "",
    }


def _normalize_pr_action(action: str) -> str:
    raw = str(action or "").strip().lower()
    aliases = {
      "auto-fix showing": "auto-fix",
      "auto-fix-showing": "auto-fix",
      "autofix": "auto-fix",
      "auto fix": "auto-fix",
      "auto_fix": "auto-fix",
      "fix all safe": "fix-all-safe",
      "fix_all_safe": "fix-all-safe",
      # revert aliases
      "undo": "revert",
      "undo-fix": "revert",
      "undo_fix": "revert",
      "rollback": "revert",
      # scoped-fix aliases
      "apply-security-fixes": "fix-all-safe",
      "apply_security_fixes": "fix-all-safe",
      "security-fix": "fix-all-safe",
      "security_fix": "fix-all-safe",
      # sync-version aliases
      "sync_version": "sync-version",
      "sync-version-file": "sync-version",
      "sync_version_file": "sync-version",
    }
    return aliases.get(raw, raw)


def _handle_pr_action_sync(payload: dict) -> dict:
    owner = (_ENV.get("GITHUB_UPSTREAM_OWNER") or _ENV.get("GITHUB_OWNER") or "").strip()
    repo = (_ENV.get("GITHUB_UPSTREAM_REPO") or _ENV.get("GITHUB_REPO") or "").strip()
    token = (_ENV.get("GITHUB_TOKEN") or "").strip()
    # support natural-language commands via _interpret_command
    raw_action = str(payload.get("action") or "")
    action = _interpret_command(raw_action) if raw_action else ""
    if not action:
        action = _normalize_pr_action(raw_action)
    pr = int(payload.get("pr") or 0)
    pref = _autofix_preference()
    permission_level = _autofix_permission_level()
    allow_apply = bool(payload.get("allowApply") is True)
    if pref == "direct":
      allow_apply = True
    comment_scope = str(payload.get("commentScope") or _autofix_default_scope()).strip().lower()
    if comment_scope not in {"all", "copilot"}:
      comment_scope = "all"

    state = _load_pr_ui_state()
    key = str(pr)
    state.setdefault(key, {})

    if action == "no":
        state[key].update({
            "status": "Manual Review Needed",
            "decision": "no",
            "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        })
        _save_pr_ui_state(state)
        return {"ok": True, "message": "PR kept in manual review mode."}

    if pr <= 0:
        return {"ok": False, "message": "Invalid PR number."}

    if action == "view-comments":
        if not token:
            return {"ok": False, "message": "Missing GITHUB_TOKEN."}
        details = _fetch_pr_context(str(pr), owner, repo, token)
        return {"ok": True, "message": details}

    if action == "view-diff":
        if not token:
            return {"ok": False, "message": "Missing GITHUB_TOKEN."}
        try:
            files = _gh_api_get(
                f"https://api.github.com/repos/{owner}/{repo}/pulls/{pr}/files?per_page=100",
                token,
            )
            lines = [f"PR #{pr} changed files:"]
            if isinstance(files, list):
                for f in files[:60]:
                    lines.append(
                        f"- {f.get('filename','')} [{f.get('status','')} +{f.get('additions',0)}/-{f.get('deletions',0)}]"
                    )
            return {"ok": True, "message": "\n".join(lines)}
        except Exception as exc:
            return {"ok": False, "message": f"Failed to fetch diff: {exc}"}

    if action == "sync-version":
        if not token:
            return {"ok": False, "message": "Missing GITHUB_TOKEN."}
        state[key]["status"] = "Syncing version file"
        _save_pr_ui_state(state)
        args = [
            "--owner", owner, "--repo", repo, "--pr", str(pr),
            "--sync-version-file",
            "--output", f"copilot-pr-resolution-{pr}.md",
        ]
        res = _run_resolver_command(args, timeout_sec=120)
        success = bool(res.get("ok"))
        output_text = str(res.get("output") or "")
        output_lower = output_text.lower()
        if success and "already up to date" in output_lower:
          state[key]["status"] = "Version Already Up-to-date"
          ui_message = "Version file already up to date."
        elif success and "version file synced" in output_lower:
          state[key]["status"] = "Version File Synced"
          ui_message = "Version file synced. Re-run CI to verify."
        else:
          state[key]["status"] = "Version Sync Checked" if success else "Sync Failed"
          ui_message = "Version sync completed." if success else "Version sync failed."
        state[key]["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        _save_pr_ui_state(state)
        return {
            "ok": success,
          "message": ui_message,
          "details": output_text,
        }

    if action in ("yes", "analyze", "retry-validation", "fix-plan"):
      state[key]["status"] = "AI Analysis Started"
      if action == "fix-plan":
        state[key]["status"] = "Generating Fix Plan"
      _save_pr_ui_state(state)

      fast_mode = _env_bool("VIEWER_FAST_MODE", True)
      args = [
        "--owner", owner, "--repo", repo, "--pr", str(pr),
        "--recommendation-only",
        "--confirm-resolve", "no", "--output", f"copilot-pr-resolution-{pr}.md",
      ]

      if action == "fix-plan":
        args.extend(["--show-open-prs", "--with-code-context", "--run-validations"])
        timeout_sec = 1200
      elif fast_mode:
        args.extend(["--no-ai"])
        timeout_sec = 300
      else:
        args.extend(["--show-open-prs", "--with-code-context"])
        timeout_sec = 1200

      if action == "retry-validation":
        args.extend(["--run-validations"])
        timeout_sec = 1200

      res = _run_resolver_command(args, timeout_sec=timeout_sec)
      state[key]["status"] = "Fix Suggestions Ready" if res.get("ok") else "Validation Failed"
      state[key]["decision"] = "yes"
      state[key]["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
      _save_pr_ui_state(state)

      ok = bool(res.get("ok"))
      message = "Analysis completed." if ok else "Analysis failed."
      if action == "fix-plan":
        message = "Fix plan generated." if ok else "Fix plan generation failed."
      return {
        "ok": ok,
        "message": message,
        "details": res.get("output", ""),
      }

    if action in ("auto-fix", "fix-all-safe"):
      if pref == "disabled":
        return {"ok": False, "message": "Auto-fix is disabled by VIEWER_AUTOFIX_PREFERENCE."}
      if permission_level == "none":
        return {"ok": False, "message": "Auto-fix is blocked by VIEWER_AUTOFIX_PERMISSION_LEVEL=none."}
      if not allow_apply:
        return {"ok": False, "message": "Explicit user approval required before auto-fix."}

      # ── Safety pre-check ────────────────────────────────────────────
      # Fetch comment bodies to assess risk before applying anything.
      comment_bodies: list[str] = []
      if token:
          try:
              review_comments = _gh_api_get(
                  f"https://api.github.com/repos/{owner}/{repo}/pulls/{pr}/comments?per_page=50",
                  token,
              )
              if isinstance(review_comments, list):
                  for c in review_comments[:50]:
                      body = str((c or {}).get("body") or "").strip()
                      if body:
                          comment_bodies.append(body)
          except Exception:
              pass

      risk_info = _assess_fix_risk(comment_bodies)
      risk_level_val = risk_info.get("level", "low")
      risk_reasons = risk_info.get("reasons", [])

      # Block high-risk batch unless explicitly acknowledged
      if risk_level_val == "high" and not bool(payload.get("riskAcknowledged")):
          return {
              "ok": False,
              "message": "High-impact changes detected. Please confirm before proceeding.",
              "risk": risk_level_val,
              "risk_reasons": risk_reasons,
              "requires_acknowledgement": True,
          }

      fast_mode = _env_bool("VIEWER_FAST_AUTOFIX_MODE", True)
      autofix_mode = (_ENV.get("VIEWER_AUTOFIX_MODE") or "safe").strip().lower()
      if action == "fix-all-safe":
        comment_control = "safe"
      else:
        comment_control = "all" if autofix_mode == "aggressive" else "safe"

      state[key]["status"] = "Applying fixes"
      _save_pr_ui_state(state)
      args = [
          "--owner", owner, "--repo", repo, "--pr", str(pr),
          "--post-replies", "--resolve-threads",
          "--with-code-context",
          "--confirm-resolve", "yes",
          "--comment-control", comment_control,
          "--output", f"copilot-pr-resolution-{pr}.md",
      ]
      if permission_level == "code-update":
        args.append("--apply-pr-fixes")
        args.extend(["--code-fix-control", "all"])
      if comment_scope == "copilot":
        args.append("--copilot-only")
      else:
        args.append("--resolve-all-comments")
      if comment_control == "safe":
        args.append("--resolve-all-safe")
      if not fast_mode:
        args.extend(["--show-open-prs"])
      if fast_mode and _env_bool("VIEWER_FAST_AUTOFIX_NO_AI", False):
        args.append("--no-ai")

      timeout_sec = 420 if fast_mode else 1200
      res = _run_resolver_command(args, timeout_sec=timeout_sec)
      batch_id = res.get("batch_id", "")
      if batch_id:
        state[key]["last_batch_id"] = batch_id
      success = bool(res.get("ok"))
      strict_code_first = _env_bool("VIEWER_AUTOFIX_STRICT_CODE_FIRST", True)

      # ── Build structured fix summary ────────────────────────────────
      fix_summary = _parse_fix_summary_from_output(res.get("output", ""))
      if batch_id:
        fix_summary["comment_ids"] = _read_batch_comment_ids(batch_id)
      fixed_files = len(fix_summary.get("files_changed") or [])
      fixed_items = len(fix_summary.get("fixes_applied") or [])
      skipped_items = len(fix_summary.get("skipped") or [])

      resolver_output = res.get("output", "") or ""
      strict_failed = bool(
          re.search(r"(?i)\[Strict\s+Code-First\]\s+Auto-fix\s+failed", resolver_output)
          or re.search(r"(?i)Result:\s*\*\*FAILED\*\*", resolver_output)
      )
      strict_bypassed = bool(
          re.search(r"(?i)\[Strict\s+Code-First\]\s+Bypassed", resolver_output)
          or re.search(r"(?i)Result:\s*\*\*BYPASSED\*\*", resolver_output)
      )

      if strict_code_first and permission_level == "code-update" and strict_failed:
        success = False

      state[key]["status"] = "Auto Fix Applied" if success else "Validation Failed"
      state[key]["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
      _save_pr_ui_state(state)

      commit_msg = f"AI Auto-Fix: Applied fixes for PR #{pr} comments"
      commit_desc_lines = [f"Auto-fix batch: {batch_id}"] if batch_id else []
      if fix_summary["files_changed"]:
          commit_desc_lines.append("Files modified: " + ", ".join(fix_summary["files_changed"][:5]))
      if fix_summary["fixes_applied"]:
          _comment_ids = fix_summary.get("comment_ids") or []
          if _comment_ids:
            commit_desc_lines.append(
              "Fixes applied: "
              f"{len(fix_summary['fixes_applied'])} (comments: "
              + ", ".join(f"#{cid}" for cid in _comment_ids[:20])
              + ")"
            )
          else:
            commit_desc_lines.append(f"Fixes applied: {len(fix_summary['fixes_applied'])}")
      if fix_summary["skipped"]:
          commit_desc_lines.append(f"Skipped: {len(fix_summary['skipped'])} suggestion(s)")

      # ── Write audit entry ───────────────────────────────────────────
      _write_autofix_audit({
          "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
          "pr": pr,
          "action": action,
          "batch_id": batch_id,
          "ok": success,
          "comment_scope": comment_scope,
          "risk_level": risk_level_val,
          "files_changed": fix_summary["files_changed"],
          "lines_changed": fix_summary["lines_changed"],
          "fixes_applied_count": len(fix_summary["fixes_applied"]),
            "fix_comment_ids": fix_summary.get("comment_ids") or [],
          "skipped_count": len(fix_summary["skipped"]),
          "commit_message": commit_msg,
      })

      output_summary = (
          f"Commit: {commit_msg}\n"
          + ("\n".join(commit_desc_lines) + "\n" if commit_desc_lines else "")
          + "\n"
          + res.get("output", "")
      )

      if fixed_files > 0:
        code_first_note = (
          "Code-first auto-fix policy: PR code was updated first, then AI fixed comments were posted."
        )
      elif strict_bypassed:
        code_first_note = (
          "Code-first auto-fix policy: no file-level code updates were applied in this run. "
          "Strict mode detected BYPASSED for this run."
        )
      else:
        code_first_note = "Code-first auto-fix policy: no file-level code updates were applied in this run."
      if strict_code_first and permission_level == "code-update" and strict_failed:
        code_first_note += " Strict mode is ON: run marked as failed because no code changes were applied."

      status_message = (
          "Auto fix applied."
          if success
          else "Auto fix failed."
      )
      status_message += (
          f" Files changed: {fixed_files}; fixes applied: {fixed_items}; skipped: {skipped_items}."
      )

      return {
          "ok": success,
          "message": status_message,
          "details": code_first_note + "\n\n" + output_summary,
          "batch_id": batch_id,
          "fix_summary": fix_summary,
          "commit_message": commit_msg,
          "risk_level": risk_level_val,
      }

    if action == "revert":
        batch_id = str(state.get(key, {}).get("last_batch_id") or "")
        if not batch_id:
            # Try finding the latest batch from audit log
            audit_entries = _read_autofix_audit(pr)
            for entry in reversed(audit_entries):
                if entry.get("batch_id") and entry.get("ok"):
                    batch_id = str(entry["batch_id"])
                    break
        if not batch_id:
            return {"ok": False, "message": "No AI auto-fix batch found to revert for this PR."}
        res = _run_resolver_command([
            "--owner", owner, "--repo", repo, "--pr", str(pr),
            "--rollback-batch-id", batch_id,
        ])
        success = bool(res.get("ok"))
        state[key]["status"] = "Manual Review Needed"
        state[key]["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        _save_pr_ui_state(state)

        revert_commit_msg = f"Revert: Undo AI Auto-Fix changes for PR #{pr} (batch {batch_id})"
        _write_autofix_audit({
            "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "pr": pr,
            "action": "revert",
            "batch_id": batch_id,
            "ok": success,
            "commit_message": revert_commit_msg,
        })
        return {
            "ok": success,
            "message": "Rollback completed." if success else "Rollback failed.",
            "details": f"Commit: {revert_commit_msg}\n\n" + res.get("output", ""),
            "batch_id": batch_id,
            "commit_message": revert_commit_msg,
        }

    if action == "view-audit":
        entries = _read_autofix_audit(pr)
        if not entries:
            return {"ok": True, "message": f"No audit entries found for PR #{pr}."}
        lines = [f"Audit log for PR #{pr} ({len(entries)} entries):"]
        for e in reversed(entries):
            ts = str(e.get("ts") or "")[:19].replace("T", " ")
            act = str(e.get("action") or "")
            ok_str = "✓" if e.get("ok") else "✗"
            batch = str(e.get("batch_id") or "")[:8]
            files = len(e.get("files_changed") or [])
            lines.append(f"  [{ts}] {ok_str} {act.upper()} batch={batch}… files={files}")
        return {"ok": True, "message": "\n".join(lines)}

    return {"ok": False, "message": f"Unsupported action: {action}"}


def _is_long_pr_action(action: str) -> bool:
  normalized = _normalize_pr_action(action)
  return normalized in {"yes", "analyze", "retry-validation", "fix-plan", "auto-fix", "fix-all-safe", "revert", "view-audit", "sync-version"}


def _run_pr_action_job(job_id: str, payload: dict) -> None:
    with _pr_action_jobs_lock:
      job = _pr_action_jobs.get(job_id)
      if not isinstance(job, dict):
        return
      job["status"] = "running"
      job["started_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    try:
      result = _handle_pr_action_sync(payload)
      with _pr_action_jobs_lock:
        job = _pr_action_jobs.get(job_id)
        if isinstance(job, dict):
          job["status"] = "completed"
          job["result"] = result
          job["completed_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except Exception as exc:
      with _pr_action_jobs_lock:
        job = _pr_action_jobs.get(job_id)
        if isinstance(job, dict):
          job["status"] = "failed"
          job["result"] = {"ok": False, "message": f"Action failed: {exc}"}
          job["completed_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _submit_pr_action_job(payload: dict) -> str:
    job_id = str(uuid.uuid4())
    action = _normalize_pr_action(payload.get("action") or "")
    pr = int(payload.get("pr") or 0)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with _pr_action_jobs_lock:
      _pr_action_jobs[job_id] = {
        "job_id": job_id,
        "status": "queued",
        "action": action,
        "pr": pr,
        "created_at": now,
        "started_at": "",
        "completed_at": "",
        "result": None,
      }
    payload = dict(payload)
    payload["action"] = action
    _pr_action_executor.submit(_run_pr_action_job, job_id, payload)
    return job_id


def _get_pr_action_job(job_id: str) -> dict:
    with _pr_action_jobs_lock:
      job = _pr_action_jobs.get(job_id)
      if not isinstance(job, dict):
        return {"ok": False, "message": "job not found", "status": "not_found"}
      data = dict(job)
    return {"ok": True, **data}


def _fetch_server_summary(force_refresh: bool = False) -> dict:
    """Server-side live snapshot for dashboard: open/merged PRs, version, copilot CSV."""
    owner = (_ENV.get("GITHUB_UPSTREAM_OWNER") or _ENV.get("GITHUB_OWNER") or "").strip()
    repo = (_ENV.get("GITHUB_UPSTREAM_REPO") or _ENV.get("GITHUB_REPO") or "").strip()
    token = (_ENV.get("GITHUB_TOKEN") or "").strip()

    if not owner or not repo or not token:
        return {
            "status": "unavailable",
            "message": "Missing GitHub owner/repo/token",
            "open_prs": [],
            "merged_prs": [],
            "version": {},
            "copilot_comments": [],
            "copilot_comments_csv": "",
        }

    with _server_summary_lock:
        if (not force_refresh) and time.time() - float(_server_summary_cache.get("ts", 0.0)) < 15:
            cached = _server_summary_cache.get("data")
            if isinstance(cached, dict):
                return cached

    base_branch = _BRANCH_MASTER
    warnings: list[str] = []
    open_prs: list[dict] = []
    merged_prs: list[dict] = []
    copilot_rows: list[dict] = []

    try:
      open_raw = _gh_api_get(
        f"https://api.github.com/repos/{owner}/{repo}/pulls"
        f"?state=open&base={urllib.parse.quote(base_branch)}&per_page=20&sort=updated&direction=desc",
        token,
      )
      open_raw = open_raw if isinstance(open_raw, list) else []
      for p in open_raw[:10]:
        review_comment_count = int(p.get("review_comments") or 0)
        issue_comment_count = int(p.get("comments") or 0)
        open_prs.append({
          "number": int(p.get("number", 0)),
          "title": str(p.get("title") or ""),
          "author": str((p.get("user") or {}).get("login") or ""),
          "branch": str((p.get("head") or {}).get("ref") or ""),
          "updated_at": str(p.get("updated_at") or ""),
          "review_comment_count": review_comment_count,
          "issue_comment_count": issue_comment_count,
          "total_comments": review_comment_count + issue_comment_count,
          "review_status": "draft" if p.get("draft") else "review",
          "url": str(p.get("html_url") or ""),
        })
    except Exception as exc:
      warnings.append(f"open_prs: {exc}")

    try:
      closed_raw = _gh_api_get(
        f"https://api.github.com/repos/{owner}/{repo}/pulls"
        f"?state=closed&base={urllib.parse.quote(base_branch)}&per_page=30&sort=updated&direction=desc",
        token,
      )
      closed_raw = closed_raw if isinstance(closed_raw, list) else []
      merged_raw = [p for p in closed_raw if isinstance(p, dict) and p.get("merged_at")]
      merged_raw.sort(key=lambda p: p.get("merged_at") or "", reverse=True)
      for p in merged_raw[:10]:
        merged_prs.append({
          "number": int(p.get("number", 0)),
          "title": str(p.get("title") or ""),
          "author": str((p.get("user") or {}).get("login") or ""),
          "branch": str((p.get("head") or {}).get("ref") or ""),
          "merged_at": str(p.get("merged_at") or ""),
          "url": str(p.get("html_url") or ""),
        })
    except Exception as exc:
      warnings.append(f"merged_prs: {exc}")

    try:
      version_info = _fetch_latest_version_info(force_refresh=force_refresh)
    except Exception as exc:
      version_info = {"status": "error", "message": str(exc)}
      warnings.append(f"version: {exc}")

    try:
      scan_prs = []
      for p in open_prs[:6]:
        scan_prs.append((p["number"], "open", p.get("url", "")))
      for p in merged_prs[:6]:
        num = p["number"]
        if not any(n == num for (n, _, _) in scan_prs):
          scan_prs.append((num, "merged", p.get("url", "")))

      for pr_num, pr_state, pr_url in scan_prs:
        try:
          rev = _gh_api_get(
            f"https://api.github.com/repos/{owner}/{repo}/pulls/{pr_num}/comments?per_page=100",
            token,
          )
          if isinstance(rev, list):
            for c in rev:
              author = str((c.get("user") or {}).get("login") or "")
              if not _is_copilot_user(author):
                continue
              copilot_rows.append({
                "repo": f"{owner}/{repo}",
                "pr_number": pr_num,
                "pr_state": pr_state,
                "comment_type": "review",
                "author": author,
                "created_at": str(c.get("created_at") or ""),
                "file_path": str(c.get("path") or ""),
                "line": str(c.get("line") or c.get("original_line") or ""),
                "comment": str(c.get("body") or "").replace("\r", " ").replace("\n", " ").strip()[:1000],
                "pr_url": pr_url,
              })
        except Exception:
          pass

        try:
          issue = _gh_api_get(
            f"https://api.github.com/repos/{owner}/{repo}/issues/{pr_num}/comments?per_page=100",
            token,
          )
          if isinstance(issue, list):
            for c in issue:
              author = str((c.get("user") or {}).get("login") or "")
              if not _is_copilot_user(author):
                continue
              copilot_rows.append({
                "repo": f"{owner}/{repo}",
                "pr_number": pr_num,
                "pr_state": pr_state,
                "comment_type": "issue",
                "author": author,
                "created_at": str(c.get("created_at") or ""),
                "file_path": "",
                "line": "",
                "comment": str(c.get("body") or "").replace("\r", " ").replace("\n", " ").strip()[:1000],
                "pr_url": pr_url,
              })
        except Exception:
          pass
    except Exception as exc:
      warnings.append(f"copilot_comments: {exc}")

    copilot_rows.sort(key=lambda r: r.get("created_at") or "", reverse=True)
    csv_text = _build_copilot_comments_csv(copilot_rows)

    data = {
      "status": "ok" if not warnings else "partial",
      "warnings": warnings,
      "owner": owner,
      "repo": repo,
      "branch": base_branch,
      "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
      "open_prs": open_prs,
      "merged_prs": merged_prs,
      "version": version_info,
      "copilot_comments_count": len(copilot_rows),
      "copilot_comments": copilot_rows[:25],
      "copilot_comments_csv": csv_text,
    }

    with _server_summary_lock:
        _server_summary_cache["data"] = data
        _server_summary_cache["ts"] = time.time()
    return data


def _gh_api_get(url: str, token: str = "") -> object:
    """GET a GitHub API URL and return parsed JSON."""
    req = urllib.request.Request(url)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    with urllib.request.urlopen(req, context=ssl.create_default_context(), timeout=8) as r:
        return json.loads(r.read().decode())


def _fetch_repo_prs(owner: str, repo: str, token: str, label: str) -> list:
    """Fetch open PRs for one owner/repo and return formatted lines."""
    try:
        base_branch = _BRANCH_MASTER
        prs = _gh_api_get(
            f"https://api.github.com/repos/{owner}/{repo}/pulls"
            f"?state=open&base={urllib.parse.quote(base_branch)}&per_page=25&sort=updated",
            token,
        )
        lines = [f"  [{label}] {owner}/{repo} - base branch: {base_branch} - Open PRs: {len(prs)}"]
        for p in prs[:15]:
            rc = p.get("review_comments", 0) + p.get("comments", 0)
            labels = ", ".join(lbl["name"] for lbl in (p.get("labels") or []))
            tag = f" [{labels}]" if labels else ""
            lines.append(
                f"    PR #{p['number']}: \"{p['title']}\" "
                f"by {p['user']['login']} "
                f"(branch: {p['head']['ref']}, comments: {rc}{tag})"
            )

        try:
            closed = _gh_api_get(
                f"https://api.github.com/repos/{owner}/{repo}/pulls"
                f"?state=closed&base={urllib.parse.quote(base_branch)}&per_page=15&sort=updated",
                token,
            )
            merged = [p for p in closed if p.get("merged_at")][:5]
            if merged:
                lines.append(f"  [{label}] Recently Merged PRs: {len(merged)}")
                for p in merged:
                    ma = (p.get("merged_at") or "")[:10]
                    lines.append(
                        f"    PR #{p['number']} [MERGED {ma}]: \"{p['title']}\" "
                        f"by {p['user']['login']} (branch: {p['head']['ref']})"
                    )
        except Exception:
            pass
        return lines
    except Exception as exc:
        return [f"  [{label}] {owner}/{repo} - unavailable: {exc}"]
def _fetch_github_context() -> str:
    """Fetch live open-PR list from upstream (master) AND fork; cache 5 min."""
    upstream_owner = _ENV.get("GITHUB_UPSTREAM_OWNER", "").strip()
    fork_owner     = _ENV.get("GITHUB_OWNER", "").strip()
    upstream_repo  = (_ENV.get("GITHUB_UPSTREAM_REPO") or _ENV.get("GITHUB_REPO", "")).strip()
    fork_repo      = (_ENV.get("GITHUB_REPO") or upstream_repo).strip()
    token          = _ENV.get("GITHUB_TOKEN", "").strip()

    if not (token and (upstream_owner or fork_owner) and upstream_repo):
        return ""

    with _gh_ctx_lock:
        if time.time() - _gh_ctx_cache["ts"] < 300:
            return _gh_ctx_cache["data"]

    lines = [f"[Live GitHub Data — {datetime.now().strftime('%Y-%m-%d %H:%M')}]"]
    if upstream_owner and upstream_owner != fork_owner:
        lines += _fetch_repo_prs(upstream_owner, upstream_repo, token, "Upstream/master")
    if fork_owner:
        lines += _fetch_repo_prs(fork_owner, fork_repo, token, "Fork")

    data = "\n".join(lines)
    with _gh_ctx_lock:
        _gh_ctx_cache["data"] = data
        _gh_ctx_cache["ts"]   = time.time()
    return data


def _fetch_pr_context(pr_num: str, owner: str, repo: str, token: str) -> str:
    """Fetch full PR details + review/general comments (cached 10 min)."""
    cache_key = f"{owner}/{repo}#{pr_num}"
    cached = _pr_ctx_cache.get(cache_key)
    if cached and time.time() - cached["ts"] < 600:
        return cached["data"]
    try:
        pr_data  = _gh_api_get(
            f"https://api.github.com/repos/{owner}/{repo}/pulls/{pr_num}", token)
        rev_cmts = _gh_api_get(
            f"https://api.github.com/repos/{owner}/{repo}/pulls/{pr_num}/comments?per_page=50", token)
        iss_cmts = _gh_api_get(
            f"https://api.github.com/repos/{owner}/{repo}/issues/{pr_num}/comments?per_page=20", token)

        lines = [
            f"[PR #{pr_num} Details — {owner}/{repo}]",
            f"Title   : {pr_data.get('title', 'N/A')}",
            f"Author  : {(pr_data.get('user') or {}).get('login', 'N/A')}",
            f"Branch  : {(pr_data.get('head') or {}).get('ref', 'N/A')}",
            f"State   : {pr_data.get('state', 'N/A')}",
            f"Created : {(pr_data.get('created_at') or '')[:10]}",
        ]
        body = (pr_data.get("body") or "").strip()[:600]
        if body:
            lines += ["", "PR Description:", body]

        if isinstance(rev_cmts, list) and rev_cmts:
            lines += ["", f"Review Comments ({len(rev_cmts)} total, first 20):"]
            for c in rev_cmts[:20]:
                author = (c.get("user") or {}).get("login", "?")
                path   = c.get("path", "")
                line_n = c.get("line") or c.get("original_line") or ""
                body_c = (c.get("body") or "").strip()[:400]
                loc    = f" [{path}:{line_n}]" if path else ""
                lines.append(f"  \u2022 {author}{loc}: {body_c}")

        if isinstance(iss_cmts, list) and iss_cmts:
            lines += ["", f"General Comments ({len(iss_cmts)}):"]
            for c in iss_cmts[:8]:
                author = (c.get("user") or {}).get("login", "?")
                body_c = (c.get("body") or "").strip()[:300]
                lines.append(f"  \u2022 {author}: {body_c}")

        data = "\n".join(lines)
        _pr_ctx_cache[cache_key] = {"data": data, "ts": time.time()}
        return data
    except Exception as exc:
        return f"[Could not fetch PR #{pr_num}: {exc}]"


def _fetch_context_for_query(
    msg: str,
    upstream_owner: str, upstream_repo: str,
    fork_owner: str, fork_repo: str,
    token: str,
) -> str:
    """Parse the user's message and fetch the right live GitHub data.

    Handles: PR details + comments, branch lists, recent commits, PR file diffs.
    Tries upstream first, then fork for every lookup.
    """
    if not token:
        return ""
    results: list[str] = []

    # Collect all PR numbers mentioned (e.g. "PR #380", "#123", "pr380")
    pr_nums = list(dict.fromkeys(
        g
        for m in re.finditer(r'\bpr\s*#?(\d+)\b|#(\d+)', msg, re.IGNORECASE)
        for g in (m.group(1), m.group(2)) if g
    ))

    # --- PR details + review comments ---
    for pr_num in pr_nums[:3]:
        for (o, r) in [(upstream_owner, upstream_repo), (fork_owner, fork_repo)]:
            if not (o and r):
                continue
            ctx = _fetch_pr_context(pr_num, o, r, token)
            if "[Could not fetch" not in ctx:
                results.append(ctx)
                break   # found it; don't duplicate

    # --- Files changed / diff in a PR ---
    if pr_nums and re.search(r'\bfiles?\b|\bdiff\b|\bchanged\b', msg, re.IGNORECASE):
        for pr_num in pr_nums[:2]:
            for (o, r) in [(upstream_owner, upstream_repo), (fork_owner, fork_repo)]:
                if not (o and r):
                    continue
                try:
                    files = _gh_api_get(
                        f"https://api.github.com/repos/{o}/{r}/pulls/{pr_num}/files?per_page=30",
                        token)
                    if isinstance(files, list) and files:
                        lines = [f"[Files Changed — PR #{pr_num} in {o}/{r}]"]
                        for f in files[:30]:
                            st  = f.get("status", "")
                            add = f.get("additions", 0)
                            rem = f.get("deletions", 0)
                            lines.append(
                                f"  \u2022 {f.get('filename', '')} [{st}, +{add}/\u2212{rem}]")
                        results.append("\n".join(lines))
                        break
                except Exception:
                    pass

    # --- Branch list (only when no PR# mentioned) ---
    if not pr_nums and re.search(r'\bbranch(?:es)?\b', msg, re.IGNORECASE):
        for (o, r, label) in [
            (upstream_owner, upstream_repo, "Upstream"),
            (fork_owner,     fork_repo,     "Fork"),
        ]:
            if not (o and r):
                continue
            if label == "Fork" and o == upstream_owner and r == upstream_repo:
                continue   # same repo, no duplicate
            try:
                branches = _gh_api_get(
                    f"https://api.github.com/repos/{o}/{r}/branches?per_page=30", token)
                if isinstance(branches, list):
                    lines = [f"[Branches — {label} {o}/{r}]"]
                    for b in branches[:20]:
                        lines.append(f"  \u2022 {b['name']}")
                    results.append("\n".join(lines))
            except Exception:
                pass

    # --- Recent commits (only when no PR# mentioned) ---
    if not pr_nums and re.search(r'\bcommits?\b', msg, re.IGNORECASE):
        for (o, r, label) in [
            (upstream_owner, upstream_repo, "Upstream"),
            (fork_owner,     fork_repo,     "Fork"),
        ]:
            if not (o and r):
                continue
            if label == "Fork" and o == upstream_owner and r == upstream_repo:
                continue
            try:
                commits = _gh_api_get(
                    f"https://api.github.com/repos/{o}/{r}/commits?per_page=10", token)
                if isinstance(commits, list):
                    lines = [f"[Recent Commits — {label} {o}/{r}]"]
                    for c in commits[:10]:
                        sha  = (c.get("sha") or "")[:8]
                        cm   = (c.get("commit") or {})
                        msg_c = (cm.get("message") or "").split("\n")[0][:80]
                        auth  = (cm.get("author") or {}).get("name", "")
                        lines.append(f"  \u2022 [{sha}] {msg_c} \u2014 {auth}")
                    results.append("\n".join(lines))
            except Exception:
                pass

    # --- Merged PRs list ("merged", "merge history", "recently merged") ---
    if not pr_nums and re.search(
        r'\bmerged?\b|\bmerge\s+history\b|\brecently\s+merged\b', msg, re.IGNORECASE
    ):
        for (o, r, label) in [
            (upstream_owner, upstream_repo, "Upstream"),
            (fork_owner,     fork_repo,     "Fork"),
        ]:
            if not (o and r):
                continue
            if label == "Fork" and o == upstream_owner and r == upstream_repo:
                continue
            try:
                closed = _gh_api_get(
                    f"https://api.github.com/repos/{o}/{r}/pulls?state=closed&per_page=30&sort=updated",
                    token)
                merged = [p for p in closed if p.get("merged_at")][:20]
                if merged:
                    lines = [f"[Recently Merged PRs \u2014 {label} {o}/{r}]"]
                    for p in merged:
                        ma = (p.get("merged_at") or "")[:10]
                        lines.append(
                            f"  \u2022 PR #{p['number']} (merged {ma}): \"{p['title']}\" "
                            f"by {p['user']['login']} (branch: {p['head']['ref']})"
                        )
                    results.append("\n".join(lines))
            except Exception:
                pass

    # --- Merged PRs list ("merged", "merge history", "recently merged") ---
    if not pr_nums and re.search(
        r'\bmerged?\b|\bmerge\s+history\b|\brecently\s+merged\b', msg, re.IGNORECASE
    ):
        for (o, r, label) in [
            (upstream_owner, upstream_repo, "Upstream"),
            (fork_owner,     fork_repo,     "Fork"),
        ]:
            if not (o and r):
                continue
            if label == "Fork" and o == upstream_owner and r == upstream_repo:
                continue
            try:
                closed = _gh_api_get(
                    f"https://api.github.com/repos/{o}/{r}/pulls?state=closed&per_page=30&sort=updated",
                    token)
                merged = [p for p in closed if p.get("merged_at")][:20]
                if merged:
                    lines = [f"[Recently Merged PRs \u2014 {label} {o}/{r}]"]
                    for p in merged:
                        ma = (p.get("merged_at") or "")[:10]
                        lines.append(
                            f"  \u2022 PR #{p['number']} (merged {ma}): \"{p['title']}\" "
                            f"by {p['user']['login']} (branch: {p['head']['ref']})"
                        )
                    results.append("\n".join(lines))
            except Exception:
                pass

    return "\n\n".join(results)


def _extract_pr_numbers(msg: str) -> list[str]:
    """Extract PR numbers from free text (e.g., 'PR #380', '#123', 'pr380')."""
    return list(dict.fromkeys(
        g
        for m in re.finditer(r'\bpr\s*#?(\d+)\b|#(\d+)', msg, re.IGNORECASE)
        for g in (m.group(1), m.group(2)) if g
    ))


def _fetch_local_report_context(msg: str, max_chars: int = 7000) -> str:
    """Fetch relevant local markdown report excerpts to improve answer grounding."""
    pr_nums = _extract_pr_numbers(msg)
    reports = sorted(WORKSPACE.glob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True)
    chosen: list[Path] = []

    if pr_nums:
        pr_set = set(pr_nums)
        for rp in reports:
            try:
                meta = _extract_meta(rp)
                if meta.get("pr") in pr_set:
                    chosen.append(rp)
            except Exception:
                continue
    elif re.search(r'\breport\b|\bsummary\b|\bresolution\b', msg, re.IGNORECASE):
        chosen = reports[:2]

    if not chosen:
        return ""

    chunks: list[str] = []
    used = 0
    for rp in chosen[:2]:
        try:
            text = rp.read_text(encoding="utf-8", errors="ignore").strip()
        except OSError:
            continue
        if not text:
            continue
        snippet = text[:3500]
        block = f"[Local Report: {rp.name}]\n{snippet}"
        if used + len(block) > max_chars:
            break
        chunks.append(block)
        used += len(block)

    return "\n\n".join(chunks)


def _build_verified_pr_reply(msg: str, live_ctx: str) -> str:
    """Build a deterministic PR summary directly from fetched context lines."""
    if not live_ctx:
        return ""
    if not _extract_pr_numbers(msg):
        return ""
    if not re.search(r'\bsummar(?:y|ize)|\bfix\b|\bneed(?:s|ed)?\b|\bissue(?:s)?\b|\baction\b|\bwhat\b', msg, re.IGNORECASE):
        return ""

    comments: list[str] = []
    seen: set[str] = set()
    for line in live_ctx.splitlines():
        m = re.match(r'^\s*•\s+(.+)$', line)
        if not m:
            continue
        item = m.group(1).strip()
        if not item or item in seen:
            continue
        seen.add(item)
        comments.append(item)

    if not comments:
        return ""

    top = comments[:12]
    lines = [
        "### Verified PR Summary",
        "",
        "Below are the exact review/general comment lines fetched from live GitHub context:",
        "",
    ]
    for c in top:
        lines.append(f"- {c}")
    if len(comments) > len(top):
        lines += ["", f"- ...and {len(comments) - len(top)} more comment line(s)."]

    lines += [
        "",
        "Sources:",
        "- Live GitHub Data block from /api/chat context",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _extract_meta(path: Path) -> dict:
    """Scan the first 80 lines of a report for PR number and version string."""
    meta = {"pr": "", "version": ""}
    try:
        content = path.read_text(encoding="utf-8", errors="ignore")
        # PR number — look for common patterns
        for marker in ("**PR**: #", "PR #", "PR: #", "pull/"):
            idx = content.find(marker)
            if idx != -1:
                rest = content[idx + len(marker): idx + len(marker) + 10]
                num  = "".join(c for c in rest if c.isdigit())
                if num:
                    meta["pr"] = num
                    break
        # Version string — pom.xml, package.json, etc.
        for marker in ("**Version**:", "**Latest Version**:", "pom.xml →", "pom.xml ->", "version:"):
            idx = content.lower().find(marker.lower())
            if idx != -1:
                rest  = content[idx + len(marker): idx + len(marker) + 50].strip()
                token = rest.split()[0] if rest.split() else ""
                token = token.strip("`*|()’‘\"'")
                if token and 1 < len(token) < 30 and token.lower() not in ("n/a", "unknown", "none", "-"):
                    meta["version"] = token
                    break
    except Exception:
        pass
    return meta


def _list_reports() -> list[dict]:
    """Return all actual PR/analysis reports, sorted by most-recently modified."""
    allowed_names = {
        "jenkins-scan-report.md",
        "fork-sync-report.md",
        "repo-overview.md",
    }
    allowed_prefixes = (
        "copilot-pr-resolution-",
        "monitor-pr-",
    )

    reports = []
    for f in sorted(WORKSPACE.glob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True):
        name_lower = f.name.lower()
        if (
            name_lower not in allowed_names
            and not any(name_lower.startswith(prefix) for prefix in allowed_prefixes)
        ):
            continue
        stat = f.stat()
        meta = _extract_meta(f)
        reports.append({
            "name"   : f.name,
            "size"   : stat.st_size,
            "mtime"  : datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M"),
            "pr"     : meta["pr"],
            "version": meta["version"],
        })
    return reports


# ---------------------------------------------------------------------------
# HTML / CSS / JS  (single-page dashboard)
# ---------------------------------------------------------------------------

_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>PR Copilot Helper</title>
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/css/bootstrap.min.css">
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/bootstrap-icons@1.11.3/font/bootstrap-icons.min.css">
<link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/highlight.js/11.9.0/styles/github-dark.min.css">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@400;500;600;700&family=JetBrains+Mono:wght@400;600&display=swap" rel="stylesheet">
<script src="https://cdn.jsdelivr.net/npm/marked/marked.min.js"></script>
<script src="https://cdnjs.cloudflare.com/ajax/libs/highlight.js/11.9.0/highlight.min.js"></script>
<style>
/* ── theme tokens ───────────────────────────────────────────────────── */
:root{
  --bg:#090c11;
  --bg-elev:#111722;
  --bg-elev-2:#182132;
  --border:#273349;
  --text:#e8edf7;
  --muted:#91a0bd;
  --brand:#48b2ff;
  --chip:#233044;
  --shadow:0 18px 40px rgba(0,0,0,.35);
}

/* ── layout ────────────────────────────────────────────────────────── */
*{box-sizing:border-box}
body{margin:0;color:var(--text);
     background:
       radial-gradient(1400px 800px at 0% -10%, rgba(72,178,255,.16), transparent 60%),
       radial-gradient(900px 520px at 100% 0%, rgba(46,230,165,.10), transparent 55%),
       linear-gradient(180deg, #0a0f17 0%, var(--bg) 55%);
     font-family:'Space Grotesk', 'Segoe UI', Tahoma, sans-serif;
     display:flex;flex-direction:column;height:100vh;overflow:hidden}

.topbar{background:rgba(14,20,31,.92);backdrop-filter:blur(8px);border-bottom:1px solid var(--border);
        padding:.6rem 1.2rem;display:flex;align-items:center;gap:.75rem;flex-shrink:0}
.topbar h5{margin:0;font-size:1rem;color:var(--brand);font-weight:700;letter-spacing:.2px}
.topbar .pill{font-size:.7rem;padding:2px 8px;border-radius:12px;
              background:var(--chip);color:var(--muted);border:1px solid var(--border)}

.layout{display:flex;flex:1;overflow:hidden}

/* ── sidebar ───────────────────────────────────────────────────────── */
.sidebar{width:308px;background:rgba(16,23,35,.9);border-right:1px solid var(--border);
         display:flex;flex-direction:column;flex-shrink:0;overflow:hidden}
.sidebar-head{padding:.75rem;border-bottom:1px solid var(--border);flex-shrink:0}
.sidebar-list{flex:1;overflow-y:auto;padding:.5rem}
.sidebar-foot{padding:.5rem .75rem;border-top:1px solid var(--border);
              font-size:.7rem;color:var(--muted);flex-shrink:0}

.search-input{background:#0f1521 !important;color:var(--text) !important;
              border:1px solid var(--border) !important}
.search-input:focus{border-color:var(--brand) !important;
                    box-shadow:0 0 0 3px rgba(72,178,255,.2) !important}

.rcard{background:linear-gradient(165deg, rgba(21,30,47,.92), rgba(15,22,34,.9));border:1px solid var(--border);border-radius:10px;
       cursor:pointer;padding:.6rem .75rem;margin-bottom:.4rem;
  transition:border-color .2s,background .2s,transform .2s,box-shadow .2s}
.rcard:hover{border-color:var(--brand);transform:translateY(-1px);box-shadow:var(--shadow)}
.rcard.active{border-color:var(--brand);background:linear-gradient(165deg, rgba(33,48,74,.95), rgba(18,29,45,.95));}
.rcard .name{font-size:.82rem;color:var(--text);font-weight:600;white-space:nowrap;
             overflow:hidden;text-overflow:ellipsis}
.rcard .meta{font-size:.68rem;color:var(--muted);margin-top:2px}

/* ── badge colours ─────────────────────────────────────────────────── */
.badge-pr      {background:#0f8e58;color:#f1fff8}
.badge-jenkins {background:#b77807;color:#fff}
.badge-sync    {background:#3f56d2;color:#eef2ff}
.badge-other   {background:var(--chip);color:var(--muted)}

/* ── main pane ─────────────────────────────────────────────────────── */
.main{flex:1;display:flex;flex-direction:column;overflow:hidden}
.toolbar{background:rgba(16,23,35,.88);border-bottom:1px solid var(--border);
         padding:.5rem .9rem;display:flex;align-items:center;gap:.5rem;
         flex-shrink:0;min-height:44px}
.toolbar .fname{font-size:.82rem;color:var(--muted);flex:1;
                white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.content-wrap{flex:1;overflow-y:auto;padding:1.5rem 2rem}

/* ── markdown rendering ─────────────────────────────────────────────── */
#md{animation:fadeIn .25s ease-out}
#md h1{color:var(--brand);border-bottom:1px solid var(--border);padding-bottom:.4rem}
#md h2{color:#79c0ff;margin-top:1.6rem}
#md h3{color:#d2a8ff;margin-top:1.2rem}
#md h4{color:#e3b341}
#md code{background:#1a2538;color:#ff8c78;border-radius:4px;padding:1px 5px;font-size:.85em;font-family:'JetBrains Mono', monospace}
#md pre{background:#101825;border:1px solid var(--border);border-radius:10px;padding:1rem;overflow-x:auto}
#md pre code{background:none;color:#e6edf3;padding:0;font-size:.82em}
#md table{width:100%;border-collapse:collapse;margin:.75rem 0}
#md th{background:#162032;border:1px solid var(--border);padding:8px 12px;color:var(--brand);text-align:left}
#md td{border:1px solid var(--border);padding:7px 12px;vertical-align:top}
#md blockquote{border-left:4px solid #388bfd;padding:.5rem 1rem;
               color:#8b949e;background:#1c2230;border-radius:0 6px 6px 0;margin:.75rem 0}
#md a{color:#58a6ff}
#md hr{border-color:#30363d}
#md ul,#md ol{padding-left:1.4rem}
#md li{margin-bottom:.25rem}
#md strong{color:#e6edf3}

/* ── empty / loading states ─────────────────────────────────────────── */
.empty{text-align:center;padding:5rem 2rem;color:#484f58}
.empty i{font-size:3.5rem;display:block;margin-bottom:1rem;color:#21262d}
.spin{text-align:center;padding:3rem;color:#484f58}

/* ── summary cards ───────────────────────────────────────────────────── */
.stat-card{background:linear-gradient(150deg, rgba(22,33,50,.95), rgba(16,24,37,.94));border:1px solid var(--border);border-radius:12px;
           padding:.9rem 1.1rem;text-align:center}
.stat-card .val{font-size:1.6rem;font-weight:700;color:var(--brand)}
.stat-card .lbl{font-size:.72rem;color:var(--muted);margin-top:2px}

.summary-block{background:linear-gradient(150deg, rgba(22,33,50,.95), rgba(16,24,37,.94));border:1px solid var(--border);
               border-radius:12px;padding:.9rem 1rem}
.summary-block h6{color:var(--brand);font-size:.82rem;margin:0 0 .55rem 0}
.summary-list{margin:0;padding-left:1.1rem;font-size:.78rem;color:var(--text)}
.summary-list li{margin:.3rem 0}
.summary-meta{font-size:.72rem;color:var(--muted)}

.pr-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(360px,1fr));gap:12px}
.pr-card{background:linear-gradient(150deg, rgba(22,33,50,.95), rgba(16,24,37,.94));border:1px solid var(--border);border-radius:12px;padding:.9rem 1rem}
.pr-head{display:flex;justify-content:space-between;gap:8px;align-items:flex-start}
.pr-title{font-size:.86rem;color:#e6edf3;font-weight:600;line-height:1.3}
.pr-meta{font-size:.72rem;color:var(--muted)}
.pr-stats{display:flex;gap:8px;flex-wrap:wrap;margin-top:6px}
.chip{font-size:.68rem;border-radius:999px;padding:2px 8px;border:1px solid #30435f;background:#15233a;color:#c9d1d9}
.chip-risk-high{border-color:#f85149;color:#ffb3ad;background:#2a1414}
.chip-risk-medium{border-color:#d29922;color:#f3d08a;background:#2a2214}
.chip-risk-low{border-color:#3fb950;color:#9be9a8;background:#162a1b}
.status-badge{font-size:.66rem;border-radius:6px;padding:2px 7px;border:1px solid #30435f;background:#1a2538;color:#c9d1d9}
.status-pending{border-color:#d29922;color:#f3d08a;background:#2a2214}
.status-analysis{border-color:#58a6ff;color:#9ecbff;background:#13263a}
.status-ready{border-color:#3fb950;color:#9be9a8;background:#162a1b}
.status-applied{border-color:#3fb950;color:#9be9a8;background:#132117}
.status-failed{border-color:#f85149;color:#ffb3ad;background:#2a1414}
.status-manual{border-color:#8b949e;color:#c9d1d9;background:#202833}
.pr-actions{display:flex;gap:6px;flex-wrap:wrap;margin-top:8px}
.pr-actions .btn{padding:2px 8px;font-size:.68rem}
.decision-box{margin-top:8px;padding:8px;border:1px dashed #35527a;border-radius:8px;background:#0f1a2b}
.decision-box .q{font-size:.74rem;color:#c9d1d9;margin-bottom:6px}
.pr-log{margin-top:8px;max-height:160px;overflow:auto;background:#0f1725;border:1px solid #2d3b52;border-radius:8px;padding:8px;font-size:.69rem;color:#9fb2c8;white-space:pre-wrap}
.pr-card-busy{border-color:#3f5f8b;box-shadow:0 0 0 1px rgba(88,166,255,.25) inset}
.pr-progress{margin-top:8px;display:flex;align-items:center;gap:8px;font-size:.72rem;color:#9ecbff}
.trend-card{background:linear-gradient(150deg, rgba(22,33,50,.95), rgba(16,24,37,.94));border:1px solid var(--border);border-radius:12px;padding:.85rem 1rem}
.trend-card h6{color:var(--brand);font-size:.82rem;margin:0 0 .45rem 0}
.job-dot{width:8px;height:8px;border-radius:50%;background:#58a6ff;box-shadow:0 0 0 0 rgba(88,166,255,.5);animation:jobPulse 1.2s ease-out infinite}
@keyframes jobPulse{
  0%{transform:scale(.9);box-shadow:0 0 0 0 rgba(88,166,255,.55)}
  70%{transform:scale(1);box-shadow:0 0 0 10px rgba(88,166,255,0)}
  100%{transform:scale(.9);box-shadow:0 0 0 0 rgba(88,166,255,0)}
}

/* scrollbar */
::-webkit-scrollbar{width:6px;height:6px}
::-webkit-scrollbar-track{background:#0d1117}
::-webkit-scrollbar-thumb{background:#30363d;border-radius:3px}

/* ── chat drawer ─────────────────────────────────────────────────── */
.chat-drawer{position:fixed;top:0;right:-480px;width:480px;height:100vh;
             background:linear-gradient(180deg, rgba(16,24,37,.98), rgba(10,15,23,.99));border-left:1px solid var(--border);
             display:flex;flex-direction:column;z-index:1000;
             transition:right .3s cubic-bezier(.4,0,.2,1);box-shadow:-4px 0 32px #000a}
.chat-drawer.open{right:0}
.chat-head{background:#0f1725;padding:.75rem 1rem;border-bottom:1px solid var(--border);
           display:flex;align-items:center;gap:.65rem;flex-shrink:0}
.chat-head h6{margin:0;font-size:.92rem;color:var(--brand);flex:1}
.chat-msgs{flex:1;overflow-y:auto;padding:1rem;display:flex;flex-direction:column;gap:.8rem}
.chat-foot{padding:.75rem;border-top:1px solid var(--border);flex-shrink:0;background:#0d1117}
.chat-foot .input-row{display:flex;gap:.5rem}
.chat-foot textarea{background:#141f31;color:var(--text);border:1px solid var(--border);
                     border-radius:8px;resize:none;padding:.5rem .65rem;
                     font-size:.82rem;flex:1;max-height:110px;min-height:46px;line-height:1.4}
.chat-foot textarea:focus{outline:none;border-color:var(--brand);box-shadow:0 0 0 3px rgba(72,178,255,.2)}
.chat-foot .send-btn{background:linear-gradient(140deg, #1f6feb, #48b2ff);border:none;border-radius:8px;
                      color:#fff;width:46px;flex-shrink:0;cursor:pointer;
                      display:flex;align-items:center;justify-content:center;font-size:1rem}
.chat-foot .send-btn:hover{filter:brightness(1.07)}
.chat-foot .send-btn:disabled{background:#212b3d;color:#56617a;cursor:default}
.msg-bubble{max-width:91%;padding:.6rem .9rem;border-radius:12px;
            font-size:.82rem;line-height:1.55;word-break:break-word}
.msg-bubble.user{align-self:flex-end;background:linear-gradient(135deg,#1f6feb,#388bfd);
                  color:#fff;border-radius:12px 12px 2px 12px}
.msg-bubble.bot{align-self:flex-start;background:#1a2538;color:var(--text);
                 border-radius:12px 12px 12px 2px;max-width:97%}
.msg-bubble.typing{color:#8b949e;font-style:italic}
.msg-bubble pre{background:#0d1117;border:1px solid #30363d;border-radius:6px;
                padding:.65rem;overflow-x:auto;font-size:.78em;margin:.4rem 0 .2rem}
.msg-bubble code{background:#0d1117;border-radius:3px;padding:1px 5px;font-size:.84em}
.msg-bubble a{color:#79c0ff}
.msg-bubble ul,.msg-bubble ol{padding-left:1.2rem;margin:.3rem 0}
.msg-bubble li{margin-bottom:.15rem}
.msg-bubble p{margin:.3rem 0}
.msg-bubble strong{color:#e6edf3}
.msg-bubble h1,.msg-bubble h2,.msg-bubble h3{color:#79c0ff;margin:.5rem 0 .2rem}
.chat-overlay{display:none;position:fixed;inset:0;background:#0005;z-index:999}
.chat-overlay.show{display:block}
.chat-hint{font-size:.7rem;color:var(--muted);margin-top:.35rem;display:flex;align-items:center;gap:.3rem}

.btn-chat{background:linear-gradient(140deg,#1f6feb,#48b2ff) !important;
          border:none !important;color:#fff !important;
          padding:3px 10px !important;border-radius:8px !important}
.btn-chat:hover{filter:brightness(1.06)}

@keyframes fadeIn{from{opacity:0;transform:translateY(4px)}to{opacity:1;transform:translateY(0)}}

@media (max-width: 980px){
  .sidebar{width:270px}
  .content-wrap{padding:1.1rem 1rem}
  .topbar{padding:.55rem .7rem;gap:.45rem}
  .topbar h5{font-size:.92rem}
  .chat-drawer{width:100vw}
}
</style>
</head>
<body>

<!-- ── top bar ─────────────────────────────────────────────────────── -->
<div class="topbar">
  <i class="bi bi-robot text-info fs-5"></i>
  <h5>PR Copilot Helper</h5>
  <span class="pill"><i class="bi bi-circle-fill text-success me-1" style="font-size:.5rem"></i>Live</span>
  <span class="pill" id="report-count">loading…</span>
  <span class="pill" id="latest-version">Latest Version: loading…</span>
  <div class="ms-auto d-flex gap-2 align-items-center">
    <span class="pill" id="last-refresh"></span>
    <button class="btn btn-sm btn-outline-secondary py-0" onclick="loadReports()" title="Refresh">
      <i class="bi bi-arrow-clockwise"></i>
    </button>
    <button class="btn btn-sm py-0 btn-chat" id="chat-toggle-btn"
            onclick="toggleChat()"
            title="AI Chatbot">
      <i class="bi bi-chat-dots-fill me-1"></i>Chat
    </button>
  </div>
</div>

<!-- ── layout ─────────────────────────────────────────────────────── -->
<div class="layout">

  <!-- sidebar -->
  <div class="sidebar">
    <div class="sidebar-head">
      <input id="search" class="form-control form-control-sm search-input"
             placeholder="&#128269; Filter…" oninput="renderList()">
    </div>
    <div class="sidebar-list" id="report-list">
      <div class="spin"><div class="spinner-border spinner-border-sm text-secondary"></div></div>
    </div>
    <div class="sidebar-foot">
      <i class="bi bi-folder2-open me-1"></i><span id="workspace-path"></span><br>
      Auto-refreshes every 30 s
    </div>
  </div>

  <!-- main -->
  <div class="main">
    <div class="toolbar" id="toolbar" style="display:none">
      <span class="fname" id="toolbar-name"></span>
      <button class="btn btn-sm btn-outline-secondary py-0" onclick="copyRaw()" title="Copy markdown">
        <i class="bi bi-clipboard"></i>
      </button>
      <button class="btn btn-sm btn-outline-secondary py-0" onclick="downloadMd()" title="Download">
        <i class="bi bi-download"></i>
      </button>
      <button class="btn btn-sm btn-outline-secondary py-0" onclick="closePane()" title="Close">
        <i class="bi bi-x-lg"></i>
      </button>
    </div>

    <!-- welcome / stats -->
    <div id="welcome-pane" class="content-wrap">
      <div class="row g-3 mb-4" id="stat-row"></div>
      <div class="d-flex align-items-center justify-content-between mb-2">
        <h6 class="mb-0" style="color:var(--brand)">Server Live Summary</h6>
        <button class="btn btn-sm btn-outline-secondary py-0" onclick="downloadCopilotCsv()" title="Download Copilot comments CSV">
          <i class="bi bi-filetype-csv me-1"></i>Copilot Comments CSV
        </button>
      </div>

      <div class="d-flex align-items-center justify-content-between mb-2 mt-1">
        <h6 class="mb-0" style="color:var(--brand)">Open PR Dashboard</h6>
        <button class="btn btn-sm btn-outline-secondary py-0" onclick="loadPRDashboard(true)" title="Refresh PR dashboard">
          <i class="bi bi-arrow-repeat me-1"></i>Refresh PRs
        </button>
      </div>
      <div id="pr-dashboard-meta" class="summary-meta mb-2"></div>
      <div id="pr-dashboard" class="pr-grid mb-4"></div>
      <div id="failure-trends-meta" class="summary-meta mb-2"></div>
      <div class="row g-3 mb-4" id="failure-trends"></div>

      <div id="server-summary-meta" class="summary-meta mb-2"></div>
      <div class="row g-3 mb-4" id="server-summary-row">
        <div class="col-12 col-lg-4">
          <div class="summary-block">
            <h6>Recent Open PRs</h6>
            <ol id="open-prs-list" class="summary-list"></ol>
          </div>
        </div>
        <div class="col-12 col-lg-4">
          <div class="summary-block">
            <h6>Recent Merged PRs</h6>
            <ol id="merged-prs-list" class="summary-list"></ol>
          </div>
        </div>
        <div class="col-12 col-lg-4">
          <div class="summary-block">
            <h6>Version.txt + Copilot</h6>
            <ul id="version-copilot-list" class="summary-list"></ul>
          </div>
        </div>
      </div>
      <div class="empty" id="welcome-hint">
        <i class="bi bi-file-earmark-text"></i>
        <h5 class="text-secondary">Select a report from the sidebar</h5>
        <p class="text-muted small">
          Reports generated by <code>copilot_pr_comment_resolver.py</code> appear here automatically.
        </p>
        <div class="mt-2">
          <span class="badge badge-pr me-1">PR Resolution</span>
          <span class="badge badge-jenkins me-1">Jenkins Scan</span>
          <span class="badge badge-sync">Fork Sync</span>
        </div>
      </div>
    </div>

    <!-- report view -->
    <div id="report-pane" class="content-wrap" style="display:none">
      <div id="md"></div>
    </div>
  </div>
</div>

<!-- ── chat overlay ──────────────────────────────────────────── -->
<div class="chat-overlay" id="chat-overlay" onclick="closeChat()"></div>

<!-- ── chat drawer ──────────────────────────────────────────── -->
<div class="chat-drawer" id="chat-drawer">
  <div class="chat-head">
    <i class="bi bi-robot text-info" style="font-size:1.25rem"></i>
    <h6>PR Assistant
      <span class="badge bg-success ms-1" style="font-size:.58rem;vertical-align:middle">AI</span>
    </h6>
    <button class="btn btn-sm btn-outline-secondary py-0 px-1" onclick="clearChat()" title="Clear history">
      <i class="bi bi-trash3"></i>
    </button>
    <button class="btn btn-sm btn-outline-secondary py-0 px-1 ms-1" onclick="closeChat()" title="Close">
      <i class="bi bi-x-lg"></i>
    </button>
  </div>

  <div class="chat-msgs" id="chat-msgs">
    <div class="msg-bubble bot">
      <strong>&#128075; Hi! I&#39;m your PR Analysis Assistant.</strong><br>
      Ask me anything about:
      <ul style="margin:.4rem 0 0 1rem;padding:0">
        <li>PR comments &amp; suggested code fixes</li>
        <li>Code review best practices</li>
        <li>Jenkins / CI pipeline failures</li>
        <li>Code quality &amp; improvements</li>
        <li>GitHub workflow questions</li>
      </ul>
    </div>
  </div>

  <div class="chat-foot">
    <div class="input-row">
      <textarea id="chat-input" rows="2"
                placeholder="Ask about any PR, code review, CI/CD failure, code fix…"
                onkeydown="chatKeydown(event)"></textarea>
      <button class="send-btn" onclick="sendChat()" id="chat-send" title="Send (Enter)">
        <i class="bi bi-send-fill"></i>
      </button>
    </div>
    <div class="chat-hint">
      <i class="bi bi-stars text-warning"></i>
      Powered by Azure OpenAI
      &nbsp;&middot;&nbsp; <kbd style="font-size:.65rem;background:#21262d;border:1px solid #30363d;padding:0 3px;border-radius:3px">Enter</kbd> send
      &nbsp;&middot;&nbsp; <kbd style="font-size:.65rem;background:#21262d;border:1px solid #30363d;padding:0 3px;border-radius:3px">Shift+Enter</kbd> new line
    </div>
  </div>
</div>

<script>
"use strict";

/* ── state ──────────────────────────────────────────────────────── */
let allReports = [];
let currentFile = null;
let rawMd = '';
let serverSummary = null;
let prDashboard = null;
let prActionState = {};
let prLogs = {};
const AUTO_REFRESH_MS = 10000;
const AUTOFIX_SCOPE_MESSAGE = 'Auto Fix scope for this run:\n- Type "all" to process Copilot + reviewer comments\n- Type "copilot" to process only Copilot comments';
const AUTOFIX_PREFERENCE = '__AUTOFIX_PREF__';
const AUTOFIX_PERMISSION_LEVEL = '__AUTOFIX_PERMISSION__';
const AUTOFIX_DEFAULT_SCOPE = '__AUTOFIX_SCOPE__';

/* ── badge helper ───────────────────────────────────────────────── */
function badge(name) {
  if (name.includes('jenkins'))            return '<span class="badge badge-jenkins">Jenkins</span>';
  if (name.includes('fork-sync'))          return '<span class="badge badge-sync">Fork Sync</span>';
  if (name.match(/copilot-pr|resolution/)) return '<span class="badge badge-pr">PR Analysis</span>';
  return '<span class="badge badge-other">Report</span>';
}

function fmt(bytes) {
  return bytes < 1024 ? bytes + ' B' : (bytes/1024).toFixed(1) + ' KB';
}

function escHtml(s) {
  return String(s)
    .replace(/&/g,'&amp;').replace(/</g,'&lt;')
    .replace(/>/g,'&gt;').replace(/"/g,'&quot;');
}

function statusClass(s) {
  const x = String(s || '').toLowerCase();
  if (x.includes('pending')) return 'status-pending';
  if (x.includes('analysis') || x.includes('analyzing')) return 'status-analysis';
  if (x.includes('ready')) return 'status-ready';
  if (x.includes('applied')) return 'status-applied';
  if (x.includes('failed')) return 'status-failed';
  return 'status-manual';
}

function riskClass(r) {
  const x = String(r || '').toLowerCase();
  if (x === 'high') return 'chip-risk-high';
  if (x === 'medium') return 'chip-risk-medium';
  return 'chip-risk-low';
}

/* ── sidebar rendering ──────────────────────────────────────────── */
function renderList() {
  const q = document.getElementById('search').value.toLowerCase();
  const filtered = allReports.filter(r => r.name.toLowerCase().includes(q));
  const el = document.getElementById('report-list');
  if (!filtered.length) {
    el.innerHTML = '<p class="text-muted small text-center mt-3">No reports match.</p>';
    return;
  }
  el.innerHTML = filtered.map(r => {
    const safeName = JSON.stringify(String(r.name || ''));
    return `
    <div class="rcard ${r.name===currentFile?'active':''}" onclick='loadReport(${safeName})'>
      <div class="d-flex align-items-center gap-2">
        <i class="bi bi-file-earmark-text text-secondary" style="flex-shrink:0"></i>
        <div style="min-width:0;flex:1">
          <div class="name">${r.name}</div>
          <div class="meta d-flex gap-2 align-items-center flex-wrap">
            ${badge(r.name)}
            <span>${r.mtime}</span>
            <span>${fmt(r.size)}</span>
          </div>
          ${(r.pr || r.version) ? '<div class="meta d-flex gap-1 align-items-center mt-1">' +
            (r.pr      ? '<span style="background:#1f4068;color:#79c0ff;border-radius:4px;padding:1px 7px;font-size:.64rem">PR&nbsp;#' + r.pr + '</span>' : '') +
            (r.version ? '<span style="background:#1a3a1a;color:#3fb950;border-radius:4px;padding:1px 7px;font-size:.64rem">&#x1f3f7;&nbsp;' + r.version + '</span>' : '') +
            '</div>' : ''}
        </div>
      </div>
    </div>`;
  }).join('');
}

/* ── stats cards ────────────────────────────────────────────────── */
function renderStats() {
  const pr  = allReports.filter(r => r.name.match(/copilot-pr|resolution/)).length;
  const jen = allReports.filter(r => r.name.includes('jenkins')).length;
  const syn = allReports.filter(r => r.name.includes('fork-sync')).length;
  const tot = allReports.length;
  document.getElementById('stat-row').innerHTML = [
    {val:tot, lbl:'Total Reports',       col:'#58a6ff'},
    {val:pr,  lbl:'PR Resolutions',      col:'#3fb950'},
    {val:jen, lbl:'Jenkins Scans',       col:'#d29922'},
    {val:syn, lbl:'Fork Sync Reports',   col:'#bc8cff'},
  ].map(s => `
    <div class="col-6 col-md-3">
      <div class="stat-card">
        <div class="val" style="color:${s.col}">${s.val}</div>
        <div class="lbl">${s.lbl}</div>
      </div>
    </div>`).join('');

  document.getElementById('welcome-hint').style.display = tot ? 'none' : 'block';
}

function renderServerSummary() {
  const openEl = document.getElementById('open-prs-list');
  const mergedEl = document.getElementById('merged-prs-list');
  const verCopilotEl = document.getElementById('version-copilot-list');
  const metaEl = document.getElementById('server-summary-meta');
  if (!openEl || !mergedEl || !verCopilotEl || !metaEl) return;

  if (!serverSummary || !serverSummary.status) {
    openEl.innerHTML = '<li>Unavailable</li>';
    mergedEl.innerHTML = '<li>Unavailable</li>';
    verCopilotEl.innerHTML = '<li>Latest version: unavailable</li><li>Copilot comments CSV: unavailable</li>';
    metaEl.textContent = (serverSummary && serverSummary.message) ? serverSummary.message : 'Summary unavailable';
    return;
  }

  const open = Array.isArray(serverSummary.open_prs) ? serverSummary.open_prs : [];
  const merged = Array.isArray(serverSummary.merged_prs) ? serverSummary.merged_prs : [];
  const version = serverSummary.version || {};
  const versionText = (version.version || version.raw || 'unavailable');

  openEl.innerHTML = open.slice(0, 8).map(p => {
    const title = escHtml(p.title || 'Untitled');
    const number = p.number || '';
    const who = escHtml(p.author || 'unknown');
    return `<li><strong>#${number}</strong> ${title}<br><span class="summary-meta">by ${who}</span></li>`;
  }).join('') || '<li>No open PRs</li>';

  mergedEl.innerHTML = merged.slice(0, 8).map(p => {
    const title = escHtml(p.title || 'Untitled');
    const number = p.number || '';
    const when = escHtml((p.merged_at || '').replace('T',' ').replace('Z',''));
    return `<li><strong>#${number}</strong> ${title}<br><span class="summary-meta">merged ${when || 'unknown'}</span></li>`;
  }).join('') || '<li>No merged PRs</li>';

  verCopilotEl.innerHTML = [
    `<li><strong>Version.txt:</strong> ${escHtml(versionText)}</li>`,
    `<li><strong>Evidence PR:</strong> ${version.pr ? ('#' + version.pr) : 'N/A'}</li>`,
    `<li><strong>Copilot Comments:</strong> ${Number(serverSummary.copilot_comments_count || 0)} row(s)</li>`,
    '<li><strong>CSV:</strong> Use "Copilot Comments CSV" button above</li>'
  ].join('');

  const generated = escHtml((serverSummary.generated_at || '').replace('T',' ').replace('Z',' UTC'));
  const branch = escHtml(serverSummary.branch || 'master');
  const warnCount = Array.isArray(serverSummary.warnings) ? serverSummary.warnings.length : 0;
  const statusText = serverSummary.status === 'partial' ? ` (partial, warnings: ${warnCount})` : '';
  metaEl.textContent = `Repo: ${serverSummary.owner}/${serverSummary.repo} � Branch: ${branch} � Refreshed: ${generated}${statusText}`;
}

function renderPRDashboard() {
  const wrap = document.getElementById('pr-dashboard');
  const meta = document.getElementById('pr-dashboard-meta');
  if (!wrap || !meta) return;

  if (!prDashboard || !Array.isArray(prDashboard.items)) {
    wrap.innerHTML = '<div class="pr-card">PR dashboard unavailable.</div>';
    meta.textContent = 'No PR dashboard data.';
    return;
  }

  const items = prDashboard.items;
  const sortedItems = [...items].sort((a, b) => {
    const aFailed = Boolean(a.ci_failed);
    const bFailed = Boolean(b.ci_failed);
    if (aFailed !== bFailed) return aFailed ? -1 : 1;
    const sevRank = { high: 3, medium: 2, low: 1 };
    const aSev = sevRank[String(a.ci_severity || 'low').toLowerCase()] || 1;
    const bSev = sevRank[String(b.ci_severity || 'low').toLowerCase()] || 1;
    if (aSev !== bSev) return bSev - aSev;
    return Number(b.pr_id || 0) - Number(a.pr_id || 0);
  });
  meta.textContent = `Repo: ${prDashboard.owner}/${prDashboard.repo} � Open PRs: ${items.length} � Refreshed: ${String(prDashboard.generated_at || '').replace('T',' ').replace('Z',' UTC')}`;

  if (!items.length) {
    wrap.innerHTML = '<div class="pr-card">No open PRs found.</div>';
    return;
  }

  wrap.innerHTML = sortedItems.map(pr => {
    const id = Number(pr.pr_id || 0);
    const busyInfo = prActionState[id] || {};
    const isBusy = Boolean(busyInfo.busy);
    const busyLabel = escHtml(busyInfo.label || 'Running...');
    const status = escHtml(isBusy ? (busyInfo.label || 'Running...') : (pr.status_badge || 'Pending Review'));
    const statusCss = isBusy ? 'status-analysis' : statusClass(pr.status_badge);
    const risk = escHtml((pr.risk || 'low').toUpperCase());
    const commentsDetected = Number(pr.total_comments || 0) > 0;
    const logText = escHtml(prLogs[id] || 'Ready.');
    const topComments = Array.isArray(pr.top_comments) ? pr.top_comments : [];
    const ciFailed = Boolean(pr.ci_failed);
    const ciFailedCount = Number(pr.ci_checks_failed || 0);
    const rootCause = escHtml(pr.root_cause || 'Unknown CI failure cause');
    const jenkinsUrl = String(pr.jenkins_url || '');
    const failureHits = Array.isArray(pr.failure_hits) ? pr.failure_hits : [];
    const recommendations = Array.isArray(pr.debug_recommendations) ? pr.debug_recommendations : [];
    const failureSummary = escHtml(pr.failure_summary || '');
    const commentsHtml = topComments.map(c => {
      const loc = c.path ? `${c.path}${c.line ? ':' + c.line : ''}` : '(general)';
      return `<li><strong>${escHtml(c.type || 'Comment')}:</strong> ${escHtml(c.body || '')}<br><span class="summary-meta">@${escHtml(c.author || '')} � ${escHtml(loc)}</span></li>`;
    }).join('') || '<li>No comments detected.</li>';
    const failureHitsHtml = failureHits.map(h => {
      const headline = escHtml(String(h.headline || ''));
      const kind = escHtml(String(h.kind || 'ERROR'));
      const line = Number(h.line || 0);
      const location = escHtml(String(h.location || ''));
      const checkName = escHtml(String(h.check_name || ''));
      const buildUrl = String(h.build_url || jenkinsUrl || '');
      const ctxLines = Array.isArray(h.context) ? h.context : [];
      const ctxText = escHtml(ctxLines.join('\n'));
      return `
        <li>
          <div><strong>${kind}</strong>${line > 0 ? ' at console line ' + line : ''}: ${headline}</div>
          ${location ? `<div class="summary-meta"><strong>Where failing:</strong> ${location}</div>` : ''}
          ${checkName ? `<div class="summary-meta"><strong>Check:</strong> ${checkName}</div>` : ''}
          ${buildUrl ? `<div class="summary-meta"><a href="${escHtml(buildUrl)}" target="_blank" rel="noopener noreferrer">Open Jenkins console</a></div>` : ''}
          ${ctxText ? `<details class="mt-1"><summary class="summary-meta">Console context</summary><pre class="pr-log" style="max-height:150px">${ctxText}</pre></details>` : ''}
        </li>
      `;
    }).join('') || '<li>No console-level hit data available.</li>';
    const recsHtml = recommendations.map(r => `<li>${escHtml(r)}</li>`).join('') || '<li>Investigate failing stage in Jenkins and rerun validations after fix.</li>';
    const ciSection = ciFailed ? `
        <details class="mt-2" open>
          <summary class="summary-meta"><strong>CI Failure Insights</strong> (${ciFailedCount} failed check${ciFailedCount === 1 ? '' : 's'})</summary>
          <div class="summary-meta mt-1"><strong>Root cause:</strong> ${rootCause}</div>
          ${jenkinsUrl ? `<div class="summary-meta">Jenkins: <a href="${escHtml(jenkinsUrl)}" target="_blank" rel="noopener noreferrer">Open build</a></div>` : ''}
          ${failureSummary ? `<pre class="pr-log" style="max-height:100px">${failureSummary}</pre>` : ''}
          <div class="summary-meta"><strong>Failure highlights (exact hit locations)</strong></div>
          <ul class="summary-list">${failureHitsHtml}</ul>
          <div class="summary-meta"><strong>Smart debugging recommendations</strong></div>
          <ol class="summary-list">${recsHtml}</ol>
        </details>
      ` : '';
    const disabledAttr = isBusy ? 'disabled' : '';

    return `
      <div class="pr-card ${isBusy ? 'pr-card-busy' : ''}" id="pr-card-${id}">
        <div class="pr-head">
          <div>
            <div class="pr-title">PR-${id} | ${escHtml(pr.title || 'Untitled')}</div>
            <div class="pr-meta">Author: ${escHtml(pr.author || 'unknown')} � Branch: ${escHtml(pr.branch || 'unknown')} � Review: ${escHtml(pr.review_status || 'unknown')}</div>
          </div>
          <span class="status-badge ${statusCss}">${status}</span>
        </div>

        <div class="pr-progress" id="pr-progress-${id}" ${isBusy ? '' : 'style="display:none"'}>
          <span class="job-dot"></span>
          <span id="pr-progress-text-${id}">${busyLabel}</span>
        </div>

        <div class="pr-stats">
          <span class="chip">Comments: ${Number(pr.total_comments || 0)}</span>
          <span class="chip">Copilot: ${Number(pr.copilot_comments || 0)}</span>
          <span class="chip">Approver: ${Number(pr.approver_comments || 0)}</span>
          ${ciFailed ? `<span class="chip chip-risk-high">CI Failed: ${ciFailedCount}</span>` : '<span class="chip chip-risk-low">CI: Passed</span>'}
          ${ciFailed ? `<span class="chip ${riskClass(pr.ci_severity || 'low')}">Severity: ${escHtml(String(pr.ci_severity || 'low').toUpperCase())}</span>` : ''}
          <span class="chip ${riskClass(pr.risk)}">Risk: ${risk}</span>
          <span class="chip">AI Confidence: ${Number(pr.ai_confidence || 0).toFixed(2)}</span>
          <span class="chip">PR Health: ${Number(pr.health_score || 0)}</span>
        </div>

        ${ciSection}

        ${commentsDetected ? `
          <div class="decision-box">
            <div class="q">Would you like AI Tool to analyze and resolve the issues?</div>
            <div class="pr-actions">
              <button ${disabledAttr} data-pr-action-btn class="btn btn-sm btn-success" onclick="prAction(${id}, 'yes')">Yes, Fix Issues</button>
              <button ${disabledAttr} data-pr-action-btn class="btn btn-sm btn-outline-secondary" onclick="prAction(${id}, 'no')">No, Review Manually</button>
              <button ${disabledAttr} data-pr-action-btn class="btn btn-sm btn-outline-info" onclick="prAction(${id}, 'fix-all-safe')">Fix All Safe Issues</button>
            </div>
          </div>
        ` : ''}

        <div class="pr-actions">
          <button ${disabledAttr} data-pr-action-btn class="btn btn-sm btn-outline-light" onclick="prAction(${id}, 'view-comments')">View Comments</button>
          <button ${disabledAttr} data-pr-action-btn class="btn btn-sm btn-outline-primary" onclick="prAction(${id}, 'analyze')">Analyze PR</button>
          <button ${disabledAttr} data-pr-action-btn class="btn btn-sm btn-outline-info" onclick="prAction(${id}, 'fix-plan')">Generate Fix Plan</button>
          <button ${disabledAttr} data-pr-action-btn class="btn btn-sm btn-outline-warning" onclick="prAction(${id}, 'auto-fix')">Auto Fix</button>
          <button ${disabledAttr} data-pr-action-btn class="btn btn-sm btn-outline-danger" onclick="prAction(${id}, 'revert')">Revert AI Fix</button>
          <button ${disabledAttr} data-pr-action-btn class="btn btn-sm btn-outline-info" onclick="prAction(${id}, 'view-diff')">View Diff</button>
          <button ${disabledAttr} data-pr-action-btn class="btn btn-sm btn-outline-secondary" onclick="prAction(${id}, 'retry-validation')">Retry Validation</button>
          <button ${disabledAttr} data-pr-action-btn class="btn btn-sm btn-outline-secondary" onclick="prAction(${id}, 'view-audit')">Audit Log</button>
          <button ${disabledAttr} data-pr-action-btn class="btn btn-sm btn-outline-success" onclick="prAction(${id}, 'sync-version')" title="Read version.txt from master, increment minor by 1, and update this PR branch">Sync Version File</button>
          <button ${disabledAttr} data-pr-action-btn class="btn btn-sm btn-outline-secondary" onclick="prActionCommand(${id})">Run Command\u2026</button>
        </div>

        <details class="mt-2">
          <summary class="summary-meta">Top comments preview</summary>
          <ol class="summary-list">${commentsHtml}</ol>
        </details>

        <pre class="pr-log" id="pr-log-${id}">${logText}</pre>
      </div>
    `;
  }).join('');

  renderFailureTrends();
}

function renderFailureTrends() {
  const wrap = document.getElementById('failure-trends');
  const meta = document.getElementById('failure-trends-meta');
  if (!wrap || !meta) return;

  const items = (prDashboard && Array.isArray(prDashboard.items)) ? prDashboard.items : [];
  const failed = items.filter(p => Boolean(p.ci_failed));
  if (!failed.length) {
    meta.textContent = 'Failure Trends: no active CI failures detected.';
    wrap.innerHTML = '<div class="col-12"><div class="trend-card"><h6>Failure Trends</h6><div class="summary-meta">All open PRs currently show passing CI.</div></div></div>';
    return;
  }

  const byBranch = {};
  const byCheck = {};
  const byKind = {};
  failed.forEach(pr => {
    const branch = String(pr.branch || 'unknown');
    byBranch[branch] = (byBranch[branch] || 0) + 1;
    const checks = Array.isArray(pr.failed_checks) ? pr.failed_checks : [];
    checks.forEach(c => {
      const name = String((c && c.name) || 'unknown-check');
      byCheck[name] = (byCheck[name] || 0) + 1;
    });
    const hits = Array.isArray(pr.failure_hits) ? pr.failure_hits : [];
    hits.forEach(h => {
      const kind = String((h && h.kind) || 'GENERAL_ERROR');
      byKind[kind] = (byKind[kind] || 0) + 1;
    });
  });

  const topList = (obj, n=5) => Object.entries(obj).sort((a,b) => b[1]-a[1]).slice(0,n);
  const branchHtml = topList(byBranch).map(([k,v]) => `<li><strong>${escHtml(k)}</strong> � ${v} failed PR(s)</li>`).join('') || '<li>None</li>';
  const checkHtml = topList(byCheck).map(([k,v]) => `<li><strong>${escHtml(k)}</strong> � ${v} hit(s)</li>`).join('') || '<li>None</li>';
  const kindHtml = topList(byKind).map(([k,v]) => `<li><strong>${escHtml(k)}</strong> � ${v} occurrence(s)</li>`).join('') || '<li>None</li>';

  meta.textContent = `Failure Trends: ${failed.length} failed PR(s) detected in current open set.`;
  wrap.innerHTML = `
    <div class="col-12 col-lg-4">
      <div class="trend-card">
        <h6>Repeat Failures by Branch</h6>
        <ol class="summary-list">${branchHtml}</ol>
      </div>
    </div>
    <div class="col-12 col-lg-4">
      <div class="trend-card">
        <h6>Top Failing Checks</h6>
        <ol class="summary-list">${checkHtml}</ol>
      </div>
    </div>
    <div class="col-12 col-lg-4">
      <div class="trend-card">
        <h6>Top Error Categories</h6>
        <ol class="summary-list">${kindHtml}</ol>
      </div>
    </div>
  `;
}

async function loadPRDashboard(force=false) {
  try {
    const res = await fetch('/api/pr-dashboard?refresh=' + (force ? '1' : '0') + '&ts=' + Date.now(), { cache: 'no-store' });
    if (!res.ok) throw new Error('HTTP ' + res.status);
    prDashboard = await res.json();
  } catch (e) {
    prDashboard = { status: 'error', message: String(e), items: [] };
  }
  renderPRDashboard();
}

function setPRLog(pr, text) {
  prLogs[Number(pr || 0)] = String(text || '').slice(-6000);
  const el = document.getElementById('pr-log-' + pr);
  if (!el) return;
  el.textContent = prLogs[Number(pr || 0)] || '';
}

function setPRBusy(pr, busy, label='') {
  const id = Number(pr || 0);
  if (!id) return;

  if (busy) {
    prActionState[id] = { busy: true, label: String(label || 'Running...') };
  } else {
    delete prActionState[id];
  }

  const card = document.getElementById('pr-card-' + id);
  if (!card) return;
  card.classList.toggle('pr-card-busy', busy);

  const progress = document.getElementById('pr-progress-' + id);
  if (progress) {
    progress.style.display = busy ? 'flex' : 'none';
  }

  const progressText = document.getElementById('pr-progress-text-' + id);
  if (progressText && busy) {
    progressText.textContent = String(label || 'Running...');
  }

  card.querySelectorAll('[data-pr-action-btn]').forEach(btn => {
    btn.disabled = Boolean(busy);
  });
}

async function pollPRActionJob(pr, jobId) {
  const started = Date.now();
  const timeoutMs = 30 * 60 * 1000;
  let networkErrors = 0;
  let pollInterval = 1500; // starts at 1.5 s, doubles on each network error (exponential backoff)
  while (true) {
    if ((Date.now() - started) > timeoutMs) {
      setPRLog(pr, 'Timed out waiting for action job to finish.');
      setPRBusy(pr, false);
      return;
    }

    try {
      const res = await fetch('/api/pr-action-status?job=' + encodeURIComponent(jobId) + '&ts=' + Date.now(), { cache: 'no-store' });
      const data = await res.json();
      if (!res.ok || !data.ok) {
        setPRLog(pr, 'Failed to fetch job status: ' + (data.message || ('HTTP ' + res.status)));
        setPRBusy(pr, false);
        return;
      }

      // Reset backoff on a successful poll
      networkErrors = 0;
      pollInterval = 1500;

      if (data.status === 'queued' || data.status === 'running') {
        setPRBusy(pr, true, (String(data.status).toUpperCase() + ': ' + (data.action || 'action')));
        setPRLog(pr, `Job ${jobId}\nStatus: ${data.status}\nAction: ${data.action || ''}\nPR: ${data.pr || ''}`);
        await new Promise(r => setTimeout(r, pollInterval));
        continue;
      }

      const result = data.result || {};
      // Show structured fix summary if available
      let logText = (result.message || '') + '\n\n' + (result.details || '');
      const fs = result.fix_summary;
      if (fs) {
        logText += '\n\n── Fix Summary ──';
        if (fs.files_changed && fs.files_changed.length)
          logText += '\nFiles changed: ' + fs.files_changed.join(', ');
        if (fs.lines_changed)
          logText += '\nLines changed: ' + fs.lines_changed;
        if (fs.fixes_applied && fs.fixes_applied.length)
          logText += '\nFixes applied: ' + fs.fixes_applied.length;
        if (fs.comment_ids && fs.comment_ids.length)
          logText += '\nComments fixed: ' + fs.comment_ids.map(id => '#' + id).join(', ');
        if (fs.skipped && fs.skipped.length)
          logText += '\nSkipped: ' + fs.skipped.join('; ');
      }
      if (result.commit_message)
        logText += '\n\nCommit: ' + result.commit_message;
      setPRLog(pr, logText.trim() || JSON.stringify(result, null, 2));
      setPRBusy(pr, false);
      return;
    } catch (e) {
      networkErrors++;
      // Exponential backoff: 2s → 4s → 8s → give up after 4 errors
      pollInterval = Math.min(pollInterval * 2, 16000);
      if (networkErrors >= 4) {
        setPRLog(pr, 'Error while polling job (gave up after retries): ' + String(e));
        setPRBusy(pr, false);
        return;
      }
      setPRLog(pr, `Polling hiccup (retry ${networkErrors}/3, wait ${pollInterval/1000}s)… ${String(e)}`);
      await new Promise(r => setTimeout(r, pollInterval));
      continue;
    }
  }
}

async function prAction(pr, action) {
  // Resolve natural-language commands on the client side too (best-effort)
  const cmdMap = {
    'fix all comments': 'auto-fix', 'fix all': 'auto-fix', 'apply all fixes': 'auto-fix',
    'apply fixes': 'auto-fix', 'apply only security fixes': 'fix-all-safe',
    'apply security fixes': 'fix-all-safe', 'fix safe': 'fix-all-safe',
    'undo last fix': 'revert', 'undo ai fix': 'revert', 'revert last fix': 'revert',
    'revert ai fix': 'revert', 'undo fix': 'revert', 'rollback': 'revert',
    'analyze pr': 'analyze', 'analyse': 'analyze', 'review pr': 'analyze',
    'generate fix plan': 'fix-plan', 'fix plan': 'fix-plan',
  };
  const normalised = String(action || '').trim().toLowerCase();
  if (cmdMap[normalised]) action = cmdMap[normalised];

  const longActions = new Set(['yes', 'analyze', 'fix-plan', 'retry-validation', 'auto-fix', 'fix-all-safe', 'revert', 'view-audit']);
  const applyActions = new Set(['auto-fix', 'fix-all-safe']);
  let allowApply = false;
  let commentScope = (AUTOFIX_DEFAULT_SCOPE === 'copilot') ? 'copilot' : 'all';
  if (applyActions.has(action)) {
    if (AUTOFIX_PREFERENCE === 'disabled') {
      setPRLog(pr, 'Auto-fix is disabled by policy.');
      return;
    }
    if (AUTOFIX_PERMISSION_LEVEL === 'none') {
      setPRLog(pr, 'Auto-fix is blocked by permission policy.');
      return;
    }
    if (AUTOFIX_PREFERENCE === 'direct') {
      allowApply = true;
    } else {
      const scopeInput = String(prompt(AUTOFIX_SCOPE_MESSAGE, commentScope) || commentScope).trim().toLowerCase();
      if (scopeInput === 'copilot') {
        commentScope = 'copilot';
        allowApply = true;
      } else if (scopeInput === 'all' || scopeInput === '') {
        commentScope = 'all';
        allowApply = true;
      } else {
        setPRLog(pr, 'Invalid scope. Action cancelled. Use "all" or "copilot".');
        return;
      }
    }
  }

  if (longActions.has(action)) {
    setPRBusy(pr, true, 'Submitting ' + action + '...');
  }

  setPRLog(pr, 'Running ' + action + ' ...');
  try {
    const res = await fetch('/api/pr-action', {
      method: 'POST',
      cache: 'no-store',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ pr, action, allowApply, commentScope }),
    });
    const data = await res.json();

    // ── High-risk acknowledgement gate ─────────────────────────────
    if (data && data.requires_acknowledgement) {
      const reasons = Array.isArray(data.risk_reasons) ? data.risk_reasons.join('\n• ') : '';
      const confirmed = confirm(
        `⚠️ High-impact changes detected for PR #${pr}.\n\n` +
        `Reasons:\n• ${reasons}\n\n` +
        `Do you want to proceed anyway?`
      );
      setPRBusy(pr, false);
      if (!confirmed) {
        setPRLog(pr, 'High-risk auto-fix cancelled by user.');
        return;
      }
      // Re-submit with acknowledgement flag
      setPRBusy(pr, true, 'Submitting (acknowledged)...');
      setPRLog(pr, 'Resubmitting with risk acknowledged...');
      try {
        const res2 = await fetch('/api/pr-action', {
          method: 'POST',
          cache: 'no-store',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ pr, action, allowApply, commentScope, riskAcknowledged: true }),
        });
        const data2 = await res2.json();
        if (data2 && data2.async && data2.job_id) {
          setPRBusy(pr, true, 'QUEUED: ' + action);
          setPRLog(pr, `Queued ${action} as job ${data2.job_id}. Waiting for completion...`);
          await pollPRActionJob(pr, data2.job_id);
        } else {
          setPRLog(pr, _formatActionResult(data2));
          setPRBusy(pr, false);
        }
      } catch (e2) {
        setPRLog(pr, 'Failed: ' + String(e2));
        setPRBusy(pr, false);
      }
      await loadPRDashboard(true);
      return;
    }

    if (data && data.async && data.job_id) {
      setPRBusy(pr, true, 'QUEUED: ' + action);
      setPRLog(pr, `Queued ${action} as job ${data.job_id}. Waiting for completion...`);
      await pollPRActionJob(pr, data.job_id);
    } else {
      setPRLog(pr, _formatActionResult(data));
      setPRBusy(pr, false);
    }
  } catch (e) {
    setPRLog(pr, 'Failed: ' + String(e));
    setPRBusy(pr, false);
  }

  await loadPRDashboard(true);
}

/** Format the result of a completed action into a readable log string. */
function _formatActionResult(data) {
  if (!data) return '(no response)';
  let txt = (data.message || '') + (data.details ? '\n\n' + data.details : '');
  const fs = data.fix_summary;
  if (fs) {
    txt += '\n\n── Fix Summary ──';
    if (fs.files_changed && fs.files_changed.length)
      txt += '\nFiles changed: ' + fs.files_changed.join(', ');
    if (fs.lines_changed)
      txt += '\nLines changed: ' + fs.lines_changed;
    if (fs.fixes_applied && fs.fixes_applied.length)
      txt += '\nFixes applied: ' + fs.fixes_applied.length;
    if (fs.comment_ids && fs.comment_ids.length)
      txt += '\nComments fixed: ' + fs.comment_ids.map(id => '#' + id).join(', ');
    if (fs.skipped && fs.skipped.length)
      txt += '\nSkipped: ' + fs.skipped.join('; ');
  }
  if (data.commit_message)
    txt += '\n\nCommit: ' + data.commit_message;
  return txt.trim() || JSON.stringify(data, null, 2);
}

/** Let the user type a natural-language command for a PR. */
async function prActionCommand(pr) {
  const raw = (prompt(
    `PR #${pr} — Enter a command:\n` +
    `Examples:\n` +
    `  "Fix all comments"\n` +
    `  "Apply only security fixes"\n` +
    `  "Undo last fix"\n` +
    `  "Revert AI fix"\n` +
    `  "Analyze"\n` +
    `  "Generate fix plan"`
  ) || '').trim();
  if (!raw) return;
  await prAction(pr, raw);
}

async function loadServerSummary() {
  try {
    const res = await fetch('/api/server-summary?ts=' + Date.now(), { cache: 'no-store' });
    if (!res.ok) throw new Error('HTTP ' + res.status);
    serverSummary = await res.json();
  } catch (e) {
    serverSummary = { status: 'error', message: String(e) };
  }
  renderServerSummary();
}

function downloadCopilotCsv() {
  const a = document.createElement('a');
  a.href = '/api/copilot-comments.csv?refresh=1&ts=' + Date.now();
  a.download = 'copilot-comments-latest.csv';
  document.body.appendChild(a);
  a.click();
  a.remove();
}

/* ── load report list ───────────────────────────────────────────── */
async function loadReports() {
  try {
    const res = await fetch('/api/reports?ts=' + Date.now(), { cache: 'no-store' });
    allReports = await res.json();
    document.getElementById('report-count').textContent = allReports.length + ' report' + (allReports.length!==1?'s':'');
    document.getElementById('last-refresh').textContent =
      'Refreshed ' + new Date().toLocaleTimeString();
    renderList();
    renderStats();

    // If a report is open, keep the displayed content in sync.
    if (currentFile) {
      const exists = allReports.some(r => r.name === currentFile);
      if (exists) {
        await loadReport(currentFile, true);
      } else {
        closePane();
      }
    }
  } catch(e) {
    document.getElementById('report-list').innerHTML =
      '<p class="text-danger small p-2">Failed to load reports.</p>';
  }
}

/* ── latest merged version ──────────────────────────────────────── */
async function loadLatestVersion() {
  const el = document.getElementById('latest-version');
  if (!el) return;
  try {
    const res = await fetch('/api/latest-version?refresh=1&ts=' + Date.now(), { cache: 'no-store' });
    if (!res.ok) throw new Error('HTTP ' + res.status);
    const data = await res.json();
    if (data.status === 'ok' && data.version) {
      el.textContent = 'Latest Version: ' + data.version;
      if (data.pr) {
        el.title = 'From PR #' + data.pr + (data.mergedAt ? (' merged at ' + data.mergedAt) : '');
      }
    } else {
      el.textContent = 'Latest Version: unavailable';
      el.title = data.message || 'No merged version.txt data found';
    }
  } catch (e) {
    el.textContent = 'Latest Version: unavailable';
    el.title = String(e);
  }
}

/* ── open a report ──────────────────────────────────────────────── */
async function loadReport(name, silent=false) {
  currentFile = name;
  document.getElementById('welcome-pane').style.display = 'none';
  document.getElementById('report-pane').style.display  = 'block';
  document.getElementById('toolbar').style.display      = 'flex';
  document.getElementById('toolbar-name').textContent   = name;
  if (!silent) {
    document.getElementById('md').innerHTML =
      '<div class="spin"><div class="spinner-border text-secondary"></div></div>';
  }
  renderList();

  try {
    const res = await fetch('/api/report?file=' + encodeURIComponent(name) + '&ts=' + Date.now(), { cache: 'no-store' });
    if (!res.ok) throw new Error('HTTP ' + res.status);
    const nextMd = await res.text();
    if (nextMd !== rawMd || !silent) {
      rawMd = nextMd;
      document.getElementById('md').innerHTML = marked.parse(rawMd);
    }
  } catch(e) {
    if (!silent) {
      document.getElementById('md').innerHTML =
        '<div class="alert alert-danger">Failed to load report: ' + e.message + '</div>';
    }
  }
}

function closePane() {
  currentFile = null;
  rawMd = '';
  document.getElementById('welcome-pane').style.display = 'block';
  document.getElementById('report-pane').style.display  = 'none';
  document.getElementById('toolbar').style.display      = 'none';
  renderList();
}

function copyRaw() {
  navigator.clipboard.writeText(rawMd).then(() => {
    const btn = document.querySelector('[onclick="copyRaw()"]');
    const orig = btn.innerHTML;
    btn.innerHTML = '<i class="bi bi-check-lg text-success"></i>';
    setTimeout(() => btn.innerHTML = orig, 2000);
  });
}

function downloadMd() {
  const blob = new Blob([rawMd], {type:'text/markdown'});
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = currentFile;
  a.click();
}

/* ── chatbot ────────────────────────────────────────────────────── */
let chatHistory = [];

function toggleChat() {
  const drawer  = document.getElementById('chat-drawer');
  const overlay = document.getElementById('chat-overlay');
  if (drawer.classList.contains('open')) {
    drawer.classList.remove('open');
    overlay.classList.remove('show');
  } else {
    drawer.classList.add('open');
    overlay.classList.add('show');
    setTimeout(() => document.getElementById('chat-input').focus(), 320);
  }
}

function closeChat() {
  document.getElementById('chat-drawer').classList.remove('open');
  document.getElementById('chat-overlay').classList.remove('show');
}

function clearChat() {
  chatHistory = [];
  document.getElementById('chat-msgs').innerHTML =
    '<div class="msg-bubble bot">Chat cleared. Start a new conversation!</div>';
}

function chatKeydown(e) {
  if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); sendChat(); }
}

function appendMsg(role, html) {
  const msgs = document.getElementById('chat-msgs');
  const div  = document.createElement('div');
  div.className = 'msg-bubble ' + role;
  div.innerHTML = html;
  msgs.appendChild(div);
  msgs.scrollTop = msgs.scrollHeight;
  return div;
}

async function sendChat() {
  const input = document.getElementById('chat-input');
  const text  = input.value.trim();
  if (!text) return;

  input.value = '';
  input.disabled = true;
  document.getElementById('chat-send').disabled = true;

  appendMsg('user', escHtml(text));
  const typing = appendMsg('bot typing',
    '<span class="spinner-border spinner-border-sm me-2" style="width:.85rem;height:.85rem"></span>Thinking\u2026');

  try {
    const res  = await fetch('/api/chat', {
      cache  : 'no-store',
      method : 'POST',
      headers: {'Content-Type': 'application/json'},
      body   : JSON.stringify({message: text, history: chatHistory}),
    });
    if (!res.ok) throw new Error('Server error ' + res.status);
    const data  = await res.json();
    const reply = data.reply || data.error || 'No response received.';

    typing.remove();
    chatHistory.push({role:'user',      content: text});
    chatHistory.push({role:'assistant', content: reply});
    if (chatHistory.length > 20) chatHistory = chatHistory.slice(-20);

    const botDiv = appendMsg('bot', marked.parse(reply));
    botDiv.querySelectorAll('pre code').forEach(el => {
      try { hljs.highlightElement(el); } catch(_) {}
    });
  } catch(err) {
    typing.remove();
    appendMsg('bot', '<span class="text-danger">\u26a0\ufe0f ' + escHtml(String(err)) + '</span>');
  } finally {
    input.disabled = false;
    document.getElementById('chat-send').disabled = false;
    input.focus();
  }
}

/* ── init ───────────────────────────────────────────────────────── */
document.getElementById('workspace-path').textContent = '__WORKSPACE__';
loadReports();
loadLatestVersion();
loadServerSummary();
loadPRDashboard();
setInterval(() => {
  if (!document.hidden) {
    loadReports();
    loadLatestVersion();
    loadServerSummary();
    loadPRDashboard();
  }
}, AUTO_REFRESH_MS);

document.addEventListener('visibilitychange', () => {
  if (!document.hidden) {
    loadReports();
    loadLatestVersion();
    loadServerSummary();
    loadPRDashboard();
  }
});
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# HTTP handler
# ---------------------------------------------------------------------------

class _Handler(http.server.BaseHTTPRequestHandler):

    def log_message(self, fmt, *args):  # suppress access-log noise
        pass

    def _is_disconnect_error(self, exc: OSError) -> bool:
      """Return True when the client closes the socket mid-response."""
      winerror = getattr(exc, "winerror", None)
      return isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)) or winerror in (10053, 10054)

    def _send(self, code: int, ctype: str, body: bytes) -> None:
      try:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        self.end_headers()
        self.wfile.write(body)
      except OSError as exc:
        if self._is_disconnect_error(exc):
          self.close_connection = True
          return
        raise

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path   = parsed.path.rstrip("/") or "/"
        params = dict(urllib.parse.parse_qsl(parsed.query))
        try:
            self._do_GET_routes(path, params)
        except Exception as _exc:
            try:
                self._send(500, "application/json", json.dumps({"ok": False, "error": "Internal server error"}).encode())
            except Exception:
                pass

    def _do_GET_routes(self, path, params):
        if path == "/":
          html = _HTML.replace("__WORKSPACE__", str(WORKSPACE).replace("\\", "\\\\"))
          html = html.replace("__AUTOFIX_PREF__", _autofix_preference())
          html = html.replace("__AUTOFIX_PERMISSION__", _autofix_permission_level())
          html = html.replace("__AUTOFIX_SCOPE__", _autofix_default_scope())
          self._send(200, "text/html; charset=utf-8", html.encode())

        elif path == "/api/reports":
            self._send(200, "application/json",
                       json.dumps(_list_reports()).encode())

        elif path == "/api/latest-version":
          force_refresh = str(params.get("refresh", "")).strip().lower() in {"1", "true", "yes"}
          self._send(
            200,
            "application/json",
            json.dumps(_fetch_latest_version_info(force_refresh=force_refresh)).encode(),
          )

        elif path == "/api/server-summary":
          force_refresh = str(params.get("refresh", "")).strip().lower() in {"1", "true", "yes"}
          self._send(
            200,
            "application/json",
            json.dumps(_fetch_server_summary(force_refresh=force_refresh)).encode(),
          )

        elif path == "/api/copilot-comments.csv":
          force_refresh = str(params.get("refresh", "")).strip().lower() in {"1", "true", "yes"}
          summary = _fetch_server_summary(force_refresh=force_refresh)
          csv_text = str(summary.get("copilot_comments_csv") or "")
          self._send(200, "text/csv; charset=utf-8", csv_text.encode("utf-8"))

        elif path == "/api/pr-dashboard":
          force_refresh = str(params.get("refresh", "")).strip().lower() in {"1", "true", "yes"}
          self._send(
            200,
            "application/json",
            json.dumps(_fetch_pr_dashboard(force_refresh=force_refresh)).encode(),
          )

        elif path == "/api/pr-action-status":
          job_id = str(params.get("job", "")).strip()
          if not job_id:
            self._send(
              400,
              "application/json",
              json.dumps({"ok": False, "message": "missing job id"}).encode(),
            )
            return
          self._send(
            200,
            "application/json",
            json.dumps(_get_pr_action_job(job_id)).encode(),
          )

        elif path == "/api/report":
            name = params.get("file", "")
            # Prevent path traversal: only allow plain filenames (no separators)
            if "/" in name or "\\" in name or ".." in name or not name.endswith(".md"):
                self._send(400, "text/plain", b"Bad request")
                return
            target = (WORKSPACE / name).resolve()
            if not str(target).startswith(str(WORKSPACE.resolve())):
                self._send(403, "text/plain", b"Forbidden")
                return
            if not target.exists():
                self._send(404, "text/plain", b"Not found")
                return
            self._send(200, "text/plain; charset=utf-8", target.read_bytes())

        else:
            self._send(404, "text/plain", b"Not found")

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path   = parsed.path.rstrip("/")
        try:
            self._do_POST_routes(path)
        except Exception as _exc:
            try:
                self._send(500, "application/json", json.dumps({"ok": False, "error": "Internal server error"}).encode())
            except Exception:
                pass

    def _do_POST_routes(self, path):
        if path == "/api/pr-action":
            length = int(self.headers.get("Content-Length", "0"))
            if length > 65_536:
                self._send(
                    413,
                    "application/json",
                    json.dumps({"ok": False, "message": "request too large"}).encode(),
                )
                return
            try:
                body = json.loads(self.rfile.read(length).decode()) if length > 0 else {}
            except (ValueError, UnicodeDecodeError):
                self._send(
                    400,
                    "application/json",
                    json.dumps({"ok": False, "message": "invalid JSON"}).encode(),
                )
                return

            payload = body if isinstance(body, dict) else {}
            # Support natural-language command strings from the UI
            raw_action = str(payload.get("action") or "")
            action = _interpret_command(raw_action) if raw_action else _normalize_pr_action(raw_action)
            payload["action"] = action
            pref = _autofix_preference()
            permission_level = _autofix_permission_level()
            allow_apply = bool(payload.get("allowApply") is True)
            if pref == "direct":
                allow_apply = True
                payload["allowApply"] = True

            # Enforce explicit approval before scheduling any fix-applying job.
            if action in {"auto-fix", "fix-all-safe"} and pref == "disabled":
              self._send(
                200,
                "application/json",
                json.dumps({"ok": False, "message": "Auto-fix is disabled by VIEWER_AUTOFIX_PREFERENCE."}).encode(),
              )
              return
            if action in {"auto-fix", "fix-all-safe"} and permission_level == "none":
              self._send(
                200,
                "application/json",
                json.dumps({"ok": False, "message": "Auto-fix is blocked by VIEWER_AUTOFIX_PERMISSION_LEVEL=none."}).encode(),
              )
              return
            if action in {"auto-fix", "fix-all-safe"} and not allow_apply:
              result = _handle_pr_action_sync(payload)
              self._send(200, "application/json", json.dumps(result).encode())
              return

            if _is_long_pr_action(action):
              job_id = _submit_pr_action_job(payload)
              self._send(
                202,
                "application/json",
                json.dumps({
                  "ok": True,
                  "async": True,
                  "job_id": job_id,
                  "status": "queued",
                  "message": "Action accepted and running in background.",
                }).encode(),
              )
              return

            result = _handle_pr_action_sync(payload)
            self._send(200, "application/json", json.dumps(result).encode())
            return

        if path == "/api/chat":
            length = int(self.headers.get("Content-Length", "0"))
            if length > 32_768:          # 32 KB hard limit
                self._send(413, "application/json",
                           json.dumps({"error": "request too large"}).encode())
                return
            try:
                body = json.loads(self.rfile.read(length).decode())
            except (ValueError, UnicodeDecodeError):
                self._send(400, "application/json",
                           json.dumps({"error": "invalid JSON"}).encode())
                return

            user_msg = str(body.get("message", "")).strip()[:4096]
            history  = body.get("history", [])
            if not isinstance(history, list):
                history = []

            if not user_msg:
                self._send(400, "application/json",
                           json.dumps({"error": "empty message"}).encode())
                return

            _latest_version_intent = bool(re.search(
              r"\blatest\s+version\b|\bcurrent\s+version\b|\bversion\s+used\b|\bwhat\s+version\b",
              user_msg,
              re.IGNORECASE,
            ))
            if _latest_version_intent:
              info = _fetch_latest_version_info()
              if info.get("status") == "ok":
                pr = info.get("pr")
                merged = info.get("mergedAt") or "unknown"
                url = info.get("url") or ""
                version = info.get("version") or info.get("raw") or "unknown"
                lines = [
                  f"Latest version used in code: {version}",
                  "",
                  f"Repository: {info.get('owner','')}/{info.get('repo','')} ({info.get('baseBranch','')})",
                  f"Evidence PR: #{pr} (merged at {merged})" if pr else f"Commit: {info.get('commit','')}",
                ]
                if url:
                  lines.append(f"PR URL: {url}")
                lines += [
                  "",
                  "Sources:",
                  "- /api/latest-version (tool-backed GitHub API data)",
                ]
                self._send(
                  200,
                  "application/json",
                  json.dumps({"reply": "\n".join(lines)}).encode(),
                )
              else:
                msg = str(info.get("message") or "Latest version data is unavailable right now.")
                self._send(
                  200,
                  "application/json",
                  json.dumps({
                    "reply": (
                      "I don't have verified data for that in the current context.\n\n"
                      f"Reason: {msg}\n"
                      "Please verify GitHub token/repo configuration and try again."
                    )
                  }).encode(),
                )
              return

            # Optional global GitHub snapshot is expensive; keep it off by default
            # and rely on query-targeted live context below for speed.
            _include_global_ctx = _env_bool("VIEWER_CHAT_INCLUDE_GLOBAL_GH_CONTEXT", False)
            _gh_ctx = ""
            if _include_global_ctx:
              try:
                with concurrent.futures.ThreadPoolExecutor(max_workers=1) as _ex:
                  _fut = _ex.submit(_fetch_github_context)
                  _gh_ctx = _fut.result(timeout=4)
              except Exception:
                _gh_ctx = ""
            _owner_v  = (_ENV.get("GITHUB_UPSTREAM_OWNER") or _ENV.get("GITHUB_OWNER", "")).strip()
            _repo_v   = (_ENV.get("GITHUB_UPSTREAM_REPO")  or _ENV.get("GITHUB_REPO",  "")).strip()
            _repo_id  = f"{_owner_v}/{_repo_v}".strip("/") or "this repository"
            system = (
              f"You are a PR Analysis Assistant for the GitHub repository '{_repo_id}'. "
              "Your ONLY job is PR analysis, code review, CI/CD failures, and merge/workflow guidance. "
              "CRITICAL: You must be evidence-grounded. Use only facts present in provided context blocks "
              "(Live GitHub Data and Local Report excerpts) and the user's message. "
              "Never invent PR comments, files, line numbers, people, or statuses. "
              "If required facts are missing, say exactly: 'I don't have verified data for that in the current context.' "
              "Then ask for the needed PR number or suggest refreshing report/live data. "
              "When you provide facts, include a short 'Sources:' section listing which context block(s) you used. "
              "Do not suggest environment setup steps (git/python installation). "
              "Use concise markdown with bullets."
              + (f"\n\n{_gh_ctx}" if _gh_ctx else "")
            )
            # Validate and sanitize history; keep last 10 entries only
            safe_history = [
                {
                    "role"   : str(m.get("role", "user"))[:16],
                    "content": str(m.get("content", ""))[:2048],
                }
                for m in history[-10:]
                if m.get("role") in ("user", "assistant")
            ]
            messages = [{"role": "system", "content": system}]
            messages.extend(safe_history)

            # Fetch live GitHub data based on what the user is actually asking
            _token_gh       = _ENV.get("GITHUB_TOKEN", "").strip()
            _upstream_owner = _ENV.get("GITHUB_UPSTREAM_OWNER", "").strip()
            _fork_owner_v   = _ENV.get("GITHUB_OWNER", "").strip()
            _upstream_repo  = (_ENV.get("GITHUB_UPSTREAM_REPO") or _ENV.get("GITHUB_REPO", "")).strip()
            _fork_repo_v    = (_ENV.get("GITHUB_REPO") or _upstream_repo).strip()
            _include_local_reports = _env_bool("VIEWER_CHAT_INCLUDE_LOCAL_REPORTS", False)
            _report_ctx = _fetch_local_report_context(user_msg) if _include_local_reports else ""
            enriched = user_msg
            _live_ctx = ""
            if _token_gh:
                try:
                    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as _ex:
                        _fut = _ex.submit(
                            _fetch_context_for_query,
                            user_msg,
                            _upstream_owner, _upstream_repo,
                            _fork_owner_v,   _fork_repo_v,
                            _token_gh,
                        )
                        _live_ctx = _fut.result(timeout=6)
                except Exception:
                    _live_ctx = ""

            _pr_nums = _extract_pr_numbers(user_msg)
            if _pr_nums and not _live_ctx:
                self._send(
                    200,
                    "application/json",
                    json.dumps({
                        "reply": (
                            "I don't have verified data for that in the current context.\n\n"
                            "Please provide or refresh one of the following and ask again:\n"
                            "- Access to GitHub API data for that PR\n"
                            "- Verify GITHUB_TOKEN / repo access so live PR data can be fetched"
                        )
                    }).encode(),
                )
                return

            _summary_intent = bool(re.search(
                r'\bsummar(?:y|ize)|\bfix\b|\bneed(?:s|ed)?\b|\bissue(?:s)?\b|\baction\b|\bwhat\b',
                user_msg,
                re.IGNORECASE,
            ))
            _verified_reply = _build_verified_pr_reply(user_msg, _live_ctx)
            if _pr_nums and _summary_intent:
                if _verified_reply:
                    self._send(
                        200,
                        "application/json",
                        json.dumps({"reply": _verified_reply}).encode(),
                    )
                    return
                fallback = (
                    "I only have partial verified data for this PR right now. "
                    "Sharing the exact fetched context below (no inferred details):\n\n"
                    "```text\n"
                    + (_live_ctx[:3500] if _live_ctx else "(no live context)")
                    + "\n```\n\n"
                    "Sources:\n- Live GitHub Data block from /api/chat context"
                )
                self._send(
                    200,
                    "application/json",
                    json.dumps({"reply": fallback}).encode(),
                )
                return

            ctx_parts = []
            if _live_ctx:
                ctx_parts.append(f"[Live GitHub Data]\n{_live_ctx}")
            if _report_ctx:
                ctx_parts.append(f"[Local Report Excerpts]\n{_report_ctx}")

            if ctx_parts:
                enriched = "\n\n".join(ctx_parts) + f"\n\n[User question]\n{user_msg}"
            messages.append({"role": "user", "content": enriched})

            reply = _chat_with_azure(messages)
            self._send(200, "application/json",
                       json.dumps({"reply": reply}).encode())
        else:
            self._send(404, "text/plain", b"Not found")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    url = f"http://localhost:{PORT}"
    print()
    print("  ╔══════════════════════════════════════════╗")
    print("  ║   PR Copilot Helper — Report Viewer      ║")
    print("  ╠══════════════════════════════════════════╣")
    print(f"  ║   URL  :  {url:<32}║")
    print(f"  ║   Dir  :  {str(WORKSPACE)[:32]:<32}║")
    print("  ║   Stop :  Ctrl + C                       ║")
    print("  ╚══════════════════════════════════════════╝")
    print()
    webbrowser.open(url)
    with http.server.ThreadingHTTPServer(("localhost", PORT), _Handler) as srv:
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            print("\n  Viewer stopped.")


if __name__ == "__main__":
    main()


