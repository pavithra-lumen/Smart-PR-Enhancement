<#
.SYNOPSIS
    Syncs a GitHub fork branch with its upstream and reports the latest upstream
    PR and version.

.DESCRIPTION
    Reads configuration from .env, compares the fork branch with the upstream,
    merges any new upstream commits into the fork branch via the GitHub API, then
    always prints an upstream status report showing the latest open PR and the
    latest release/tag version.

.PARAMETER Branch
    Branch to sync. Overrides GITHUB_SYNC_BRANCH from .env.

.PARAMETER DryRun
    Report whether sync is needed without actually performing it.

.EXAMPLE
    .\sync-fork.ps1
    .\sync-fork.ps1 -Branch main
    .\sync-fork.ps1 -DryRun
#>
param(
    [string]$Branch,
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"

# ---------------------------------------------------------------------------
# Load .env
# ---------------------------------------------------------------------------
$envFile = Join-Path $PSScriptRoot ".env"
if (-not (Test-Path $envFile)) {
    throw ".env file not found at: $envFile"
}

$envVars = @{}
Get-Content $envFile | ForEach-Object {
    $line = $_.Trim()
    if ($line -and -not $line.StartsWith("#") -and $line -match "^([^=]+)=(.*)$") {
        $envVars[$Matches[1].Trim()] = $Matches[2].Trim()
    }
}

# ---------------------------------------------------------------------------
# Resolve configuration
# ---------------------------------------------------------------------------
$token         = $envVars["GITHUB_TOKEN"]
$forkOwner     = $envVars["GITHUB_OWNER"]
$forkRepo      = $envVars["GITHUB_REPO"]
$upstreamOwner = $envVars["GITHUB_UPSTREAM_OWNER"]
$upstreamRepo  = $envVars["GITHUB_UPSTREAM_REPO"]

if (-not $Branch) {
    $Branch = $envVars["GITHUB_SYNC_BRANCH"]
}

foreach ($required in @("GITHUB_OWNER","GITHUB_REPO","GITHUB_UPSTREAM_OWNER","GITHUB_UPSTREAM_REPO")) {
    if ([string]::IsNullOrWhiteSpace($envVars[$required])) {
        throw "Missing required .env value: $required"
    }
}

if ([string]::IsNullOrWhiteSpace($token)) {
    # Try to read token from Windows Credential Manager (git credential store)
    try {
        Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
using System.Text;
public class _GitCredReader {
    [StructLayout(LayoutKind.Sequential, CharSet=CharSet.Unicode)]
    private struct CRED {
        public uint Flags, Type;
        [MarshalAs(UnmanagedType.LPWStr)] public string TargetName, Comment;
        public long LastWritten;
        public uint CredentialBlobSize;
        public IntPtr CredentialBlob;
        public uint Persist, AttributeCount;
        public IntPtr Attributes;
        [MarshalAs(UnmanagedType.LPWStr)] public string TargetAlias, UserName;
    }
    [DllImport("Advapi32.dll", EntryPoint="CredReadW", CharSet=CharSet.Unicode, SetLastError=true)]
    private static extern bool CredRead(string t, uint type, uint r, out IntPtr p);
    [DllImport("Advapi32.dll")] private static extern bool CredFree(IntPtr p);
    public static string GetPassword(string target) {
        IntPtr p;
        if (!CredRead(target, 1, 0, out p)) return null;
        try {
            var c = Marshal.PtrToStructure<CRED>(p);
            var b = new byte[c.CredentialBlobSize];
            Marshal.Copy(c.CredentialBlob, b, 0, (int)c.CredentialBlobSize);
            return Encoding.Unicode.GetString(b);
        } finally { CredFree(p); }
    }
}
'@ -Language CSharp -ErrorAction Stop
    } catch { <# type already loaded #> }

    $token = [_GitCredReader]::GetPassword("git:https://github.com")
    if (-not [string]::IsNullOrWhiteSpace($token)) {
        Write-Host "GITHUB_TOKEN loaded from Windows Credential Manager (git:https://github.com)." -ForegroundColor Cyan
    } else {
        Write-Host "GITHUB_TOKEN is not set in .env and not found in git credential store." -ForegroundColor Yellow
        $token = Read-Host "Paste your GitHub Personal Access Token"
        if ([string]::IsNullOrWhiteSpace($token)) {
            throw "Token required to access private repositories."
        }
    }
}

$headers = @{
    Authorization = "token $token"
    Accept        = "application/vnd.github+json"
    "User-Agent"  = "copilot-fork-sync"
    "X-GitHub-Api-Version" = "2022-11-28"
}

# ---------------------------------------------------------------------------
# Resolve branch (use fork default branch if not specified)
# ---------------------------------------------------------------------------
if ([string]::IsNullOrWhiteSpace($Branch)) {
    Write-Host "Fetching default branch for fork $forkOwner/$forkRepo ..." -ForegroundColor Cyan
    $forkMeta = Invoke-RestMethod -Uri "https://api.github.com/repos/$forkOwner/$forkRepo" -Headers $headers
    $Branch = $forkMeta.default_branch
    Write-Host "  Default branch: $Branch" -ForegroundColor Gray
}

# ---------------------------------------------------------------------------
# Compare fork branch SHA with upstream branch SHA
# ---------------------------------------------------------------------------
Write-Host ""
Write-Host "Checking for new commits ..." -ForegroundColor Cyan
Write-Host "  Fork    : $forkOwner/$forkRepo @ $Branch"
Write-Host "  Upstream: $upstreamOwner/$upstreamRepo @ $Branch"

$forkBranch     = Invoke-RestMethod -Uri "https://api.github.com/repos/$forkOwner/$forkRepo/branches/$Branch" -Headers $headers
$upstreamBranch = Invoke-RestMethod -Uri "https://api.github.com/repos/$upstreamOwner/$upstreamRepo/branches/$Branch" -Headers $headers

$forkSha     = $forkBranch.commit.sha
$upstreamSha = $upstreamBranch.commit.sha

Write-Host ""
Write-Host "  Fork SHA    : $forkSha"
Write-Host "  Upstream SHA: $upstreamSha"

if ($forkSha -eq $upstreamSha) {
    Write-Host ""
    Write-Host "Fork is already up-to-date with upstream. Nothing to sync." -ForegroundColor Green
    $syncSkipped = $true
} else {
    $syncSkipped = $false
}

if (-not $syncSkipped) {
    # -----------------------------------------------------------------------
    # Check how many commits fork is behind
    # -----------------------------------------------------------------------
    $compare = Invoke-RestMethod -Uri "https://api.github.com/repos/$upstreamOwner/$upstreamRepo/compare/$forkSha...$upstreamSha" -Headers $headers

    Write-Host ""
    Write-Host "  Fork is $($compare.total_commits) commit(s) behind upstream." -ForegroundColor Yellow

    if ($DryRun) {
        Write-Host ""
        Write-Host "[DryRun] Would sync branch '$Branch' of $forkOwner/$forkRepo from $upstreamOwner/$upstreamRepo." -ForegroundColor Cyan
        Write-Host "[DryRun] No changes made." -ForegroundColor Cyan
    } else {
        # -------------------------------------------------------------------
        # Merge upstream into fork using GitHub API
        # -------------------------------------------------------------------
        Write-Host ""
        Write-Host "Syncing fork branch '$Branch' with upstream ..." -ForegroundColor Cyan

        $body = @{ branch = $Branch } | ConvertTo-Json

        try {
            $result = Invoke-RestMethod `
                -Uri "https://api.github.com/repos/$forkOwner/$forkRepo/merge-upstream" `
                -Method Post `
                -Headers $headers `
                -ContentType "application/json" `
                -Body $body

            Write-Host ""
            Write-Host "Sync successful!" -ForegroundColor Green
            Write-Host "  Message    : $($result.message)"
            Write-Host "  Merge type : $($result.merge_type)"
            Write-Host "  Branch     : $Branch"
        } catch {
            $statusCode = $_.Exception.Response.StatusCode.Value__
            $errorBody  = $_.ErrorDetails.Message | ConvertFrom-Json -ErrorAction SilentlyContinue
            Write-Host ""
            Write-Host "Sync failed (HTTP $statusCode)." -ForegroundColor Red
            if ($errorBody.message) {
                Write-Host "  GitHub error: $($errorBody.message)" -ForegroundColor Red
            }
            throw
        }
    }
}

# ---------------------------------------------------------------------------
# Fork status report (always shown)
# ---------------------------------------------------------------------------
Write-Host ""
Write-Host ("─" * 52) -ForegroundColor DarkCyan
Write-Host "  FORK STATUS REPORT  ·  $forkOwner/$forkRepo" -ForegroundColor Magenta
Write-Host ("─" * 52) -ForegroundColor DarkCyan

# ── Latest PRs on the fork ──────────────────────────────
try {
    $forkOpenPrs   = Invoke-RestMethod `
        -Uri "https://api.github.com/repos/$forkOwner/$forkRepo/pulls?state=open&sort=created&direction=desc&per_page=10" `
        -Headers $headers
    $forkClosedPrs = Invoke-RestMethod `
        -Uri "https://api.github.com/repos/$forkOwner/$forkRepo/pulls?state=closed&sort=created&direction=desc&per_page=5" `
        -Headers $headers
    $forkPrs = $forkOpenPrs + $forkClosedPrs

    # ── Pending (open) PRs ──
    Write-Host ""
    Write-Host "  Pending PRs (OPEN)" -ForegroundColor Yellow
    if ($forkOpenPrs.Count -gt 0) {
        foreach ($fpr in $forkOpenPrs) {
            $fprVer = Get-PRVersion $fpr.title
            Write-Host "  ┌─ PR Number : #$($fpr.number)"
            Write-Host "  │  Title     : $($fpr.title)"
            Write-Host "  │  Version   : $fprVer"
            Write-Host "  │  Raised by : $($fpr.user.login)"
            Write-Host "  │  Created   : $($fpr.created_at)"
            Write-Host "  │  Branch    : $($fpr.head.ref) → $($fpr.base.ref)"
            Write-Host "  └─ URL       : $($fpr.html_url)"
            Write-Host ""
        }
    } else {
        Write-Host "  No pending (open) PRs on fork." -ForegroundColor Gray
    }

    # ── Recently closed PRs ──
    if ($forkClosedPrs.Count -gt 0) {
        Write-Host "  Recently Closed PRs:" -ForegroundColor Gray
        foreach ($fpr in $forkClosedPrs) {
            $fprVer = Get-PRVersion $fpr.title
            $verLabel = if ($fprVer -ne '-') { "[v$fprVer]" } else { '' }
            Write-Host "    #$($fpr.number)  [CLOSED] $verLabel  $($fpr.user.login)  ·  $($fpr.title)" -ForegroundColor Gray
        }
    }
} catch {
    Write-Host "  Could not fetch fork PRs: $_" -ForegroundColor Yellow
}

# ── Version file detection ──────────────────────────────
$versionCandidates = @(
    @{ path = "package.json";    type = "json"  },
    @{ path = "pom.xml";         type = "xml"   },
    @{ path = "build.gradle";    type = "regex" },
    @{ path = "build.gradle.kts";type = "regex" },
    @{ path = "setup.py";        type = "regex" },
    @{ path = "pyproject.toml";  type = "regex" },
    @{ path = "VERSION";         type = "raw"   },
    @{ path = "version.txt";     type = "raw"   }
)

$versionFound      = $false
$reportVersionFile  = ""
$reportVersionVal   = ""
foreach ($vc in $versionCandidates) {
    try {
        $fileResp    = Invoke-RestMethod -Uri "https://api.github.com/repos/$forkOwner/$forkRepo/contents/$($vc.path)" -Headers $headers
        $rawContent  = [System.Text.Encoding]::UTF8.GetString(
                           [System.Convert]::FromBase64String(($fileResp.content -replace '\s','')))
        $detectedVer = $null

        switch ($vc.type) {
            "json"  {
                $detectedVer = ($rawContent | ConvertFrom-Json).version
            }
            "xml"   {
                if ($rawContent -match '(?s)<version>\s*([^<\s]+)\s*</version>') {
                    $detectedVer = $Matches[1]
                }
            }
            "regex" {
                if ($rawContent -match 'version\s*[=:]\s*[''"]?([0-9][^\s''">,]+)') {
                    $detectedVer = $Matches[1]
                }
            }
            "raw"   {
                $detectedVer = $rawContent.Trim() -split "`n" | Select-Object -First 1
            }
        }

        if ($detectedVer) {
            Write-Host ""
            Write-Host "  Version File" -ForegroundColor Yellow
            Write-Host "  ┌─ File    : $($vc.path)"
            Write-Host "  └─ Version : $detectedVer"
            $versionFound     = $true
            $reportVersionFile = $vc.path
            $reportVersionVal  = $detectedVer
            break
        }
    } catch {
        # file not present — try next candidate
    }
}

if (-not $versionFound) {
    Write-Host ""
    Write-Host "  No version file detected (checked: $($versionCandidates.path -join ', '))." -ForegroundColor Gray
}

Write-Host ""
Write-Host ("─" * 52) -ForegroundColor DarkCyan

# ---------------------------------------------------------------------------
# Upstream status report (always shown)
# ---------------------------------------------------------------------------
Write-Host ""
Write-Host ("─" * 52) -ForegroundColor DarkCyan
Write-Host "  UPSTREAM STATUS REPORT  ·  $upstreamOwner/$upstreamRepo" -ForegroundColor Cyan
Write-Host ("─" * 52) -ForegroundColor DarkCyan

# ── Version extraction helper ─────────────────────────
function Get-PRVersion([string]$title) {
    if ($title -match '(?i)(?:Version|[Vv]er\.?|[Vv])\s*([0-9]+(?:\.[0-9]+){1,3})') {
        return $Matches[1]
    }
    if ($title -match '([0-9]+(?:\.[0-9]+){2,3})') {
        return $Matches[1]
    }
    return '-'
}

# ── Latest open PRs ────────────────────────────────────
try {
    $prs = Invoke-RestMethod `
        -Uri "https://api.github.com/repos/$upstreamOwner/$upstreamRepo/pulls?state=open&per_page=20" `
        -Headers $headers

    # Use GitHub search API to reliably find MY open PRs (fork owner's PRs)
    # This avoids any pagination quirks with Invoke-RestMethod
    $searchHeaders = $headers.Clone()
    $searchHeaders["Accept"] = "application/vnd.github+json"
    $myPrSearch = Invoke-RestMethod `
        -Uri "https://api.github.com/search/issues?q=is:pr+is:open+repo:$upstreamOwner/$upstreamRepo+author:$forkOwner&per_page=20" `
        -Headers $searchHeaders
    $myPrNumbers = $myPrSearch.items | ForEach-Object { $_.number }

    # Fetch full PR details for each of my PRs
    $myPrs = @()
    foreach ($num in $myPrNumbers) {
        try {
            $myPrs += Invoke-RestMethod -Uri "https://api.github.com/repos/$upstreamOwner/$upstreamRepo/pulls/$num" -Headers $headers
        } catch {}
    }
    $otherPrs = $prs | Where-Object { $_.number -notin $myPrNumbers }

    # ── MY PRs (fork owner's PRs in upstream) ──────────
    if ($myPrs.Count -gt 0) {
        Write-Host ""
        Write-Host "  My PRs in Upstream ($forkOwner)  ← $($myPrs.Count) open" -ForegroundColor Cyan
        foreach ($pr in $myPrs) {
            $prVer  = Get-PRVersion $pr.title
            # Get CI check runs (force arrays with @())
            $checksResp   = Invoke-RestMethod -Uri "https://api.github.com/repos/$upstreamOwner/$upstreamRepo/commits/$($pr.head.sha)/check-runs" -Headers $headers
            $allRuns      = @($checksResp.check_runs)
            $failedChecks = @($allRuns | Where-Object { $_.conclusion -in @('failure','timed_out','cancelled','action_required') })
            $passedCount  = @($allRuns | Where-Object { $_.conclusion -eq 'success' }).Count
            # Fallback: combined commit status
            $commitStatus = Invoke-RestMethod -Uri "https://api.github.com/repos/$upstreamOwner/$upstreamRepo/commits/$($pr.head.sha)/status" -Headers $headers
            # Get reviews
            $reviews     = Invoke-RestMethod -Uri "https://api.github.com/repos/$upstreamOwner/$upstreamRepo/pulls/$($pr.number)/reviews" -Headers $headers
            $reviewMap   = @{}
            foreach ($rv in @($reviews)) { if ($rv.state -notin @('COMMENTED','DISMISSED','PENDING')) { $reviewMap[$rv.user.login] = $rv.state } }
            $approvals   = @($reviewMap.Values | Where-Object { $_ -eq 'APPROVED' }).Count
            $changes     = @($reviewMap.Values | Where-Object { $_ -eq 'CHANGES_REQUESTED' }).Count
            # Mergeable state (already fetched via detail endpoint in $myPrs)
            $mergeState  = if ($pr.mergeable_state) { $pr.mergeable_state.ToUpper() } else { 'UNKNOWN' }

            $ciIcon = if ($failedChecks.Count -gt 0) { '❌' } elseif ($passedCount -gt 0) { '✅' } else { '⏳' }
            $ciSummary = "$passedCount passed / $($failedChecks.Count) failed"
            if ($allRuns.Count -eq 0 -and $commitStatus.total_count -gt 0) {
                $ciIcon    = if ($commitStatus.state -eq 'success') { '✅' } elseif ($commitStatus.state -eq 'failure') { '❌' } else { '⏳' }
                $ciSummary = "Status: $($commitStatus.state.ToUpper())"
            }

            Write-Host "  ┌─ PR Number : #$($pr.number)" -ForegroundColor White
            Write-Host "  │  Title     : $($pr.title)"
            Write-Host "  │  Version   : $prVer"
            Write-Host "  │  CI Status : $ciIcon  $ciSummary"
            if ($failedChecks.Count -gt 0) {
                foreach ($fc in $failedChecks) { Write-Host "  │    ✗ $($fc.name)" -ForegroundColor Red }
            }
            Write-Host "  │  Reviews   : $approvals approved / $changes changes requested"
            Write-Host "  │  Mergeable : $mergeState"
            Write-Host "  │  Created   : $($pr.created_at)"
            Write-Host "  └─ URL       : $($pr.html_url)"
            Write-Host ""
        }
    } else {
        Write-Host ""
        Write-Host "  No open PRs raised by $forkOwner in upstream." -ForegroundColor Gray
    }

    # ── Other upstream PRs ─────────────────────────────
    if ($otherPrs.Count -gt 0) {
        Write-Host "  Other open PRs ($($otherPrs.Count)):" -ForegroundColor Gray
        foreach ($pr in ($otherPrs | Select-Object -First 5)) {
            $prVer    = Get-PRVersion $pr.title
            $verLabel = if ($prVer -ne '-') { "[v$prVer]" } else { '[no ver]' }
            Write-Host "    #$($pr.number)  $verLabel  $($pr.user.login)  ·  $($pr.title)" -ForegroundColor Gray
        }
    }
} catch {
    Write-Host "  Could not fetch upstream PRs: $_" -ForegroundColor Yellow
}

# ── Latest version (release or tag) ────────────────────
$reportRelease = $null
$reportTags    = @()
try {
    $release = Invoke-RestMethod `
        -Uri "https://api.github.com/repos/$upstreamOwner/$upstreamRepo/releases/latest" `
        -Headers $headers
    $reportRelease = $release
    Write-Host ""
    Write-Host "  Latest Release Version" -ForegroundColor Yellow
    Write-Host "  ┌─ Version   : $($release.tag_name)"
    Write-Host "  │  Name      : $($release.name)"
    Write-Host "  │  Published : $($release.published_at)"
    Write-Host "  └─ URL       : $($release.html_url)"
} catch {
    # No releases — fall back to latest tag
    try {
        $tags = Invoke-RestMethod `
            -Uri "https://api.github.com/repos/$upstreamOwner/$upstreamRepo/tags?per_page=3" `
            -Headers $headers
        $reportTags = $tags
        if ($tags.Count -gt 0) {
            Write-Host ""
            Write-Host "  Latest Tag (Version)" -ForegroundColor Yellow
            Write-Host "  ┌─ Tag : $($tags[0].name)"
            Write-Host "  └─ SHA : $($tags[0].commit.sha.Substring(0,7))"
            if ($tags.Count -gt 1) {
                Write-Host "  Previous tags: $(($tags | Select-Object -Skip 1 | ForEach-Object { $_.name }) -join ', ')" -ForegroundColor Gray
            }
        } else {
            Write-Host ""
            Write-Host "  No releases or tags found on upstream." -ForegroundColor Gray
        }
    } catch {
        Write-Host "  Could not fetch version info." -ForegroundColor Yellow
    }
}

Write-Host ""
Write-Host ("─" * 52) -ForegroundColor DarkCyan

# ---------------------------------------------------------------------------
# Write markdown report file
# ---------------------------------------------------------------------------
$generatedAt = (Get-Date).ToUniversalTime().ToString("yyyy-MM-dd HH:mm:ssZ")
$reportLines = [System.Collections.Generic.List[string]]::new()

$reportLines.Add("# Fork Sync Status Report")
$reportLines.Add("")
$reportLines.Add("- **Generated at (UTC):** $generatedAt")
$reportLines.Add("- **Mode:** $(if ($DryRun) { 'Dry Run (no changes made)' } else { 'Live Sync' })")
$reportLines.Add("")

# Sync status
$reportLines.Add("## Sync Status")
$reportLines.Add("")
$reportLines.Add("| Field | Value |")
$reportLines.Add("|-------|-------|")
$reportLines.Add("| Fork | [$forkOwner/$forkRepo](https://github.com/$forkOwner/$forkRepo) |")
$reportLines.Add("| Upstream | [$upstreamOwner/$upstreamRepo](https://github.com/$upstreamOwner/$upstreamRepo) |")
$reportLines.Add("| Branch | ``$Branch`` |")
$reportLines.Add("| Fork SHA | ``$forkSha`` |")
$reportLines.Add("| Upstream SHA | ``$upstreamSha`` |")
if ($syncSkipped) {
    $reportLines.Add("| Status | ✅ Up-to-date (0 commits behind) |")
} else {
    $behindCount = if ($compare) { $compare.total_commits } else { '?' }
    $reportLines.Add("| Status | ⚠️ $behindCount commit(s) behind upstream |")
    if ($DryRun) {
        $reportLines.Add("| Action | DryRun — no sync performed |")
    } else {
        $reportLines.Add("| Action | Synced via GitHub merge-upstream API |")
    }
}
$reportLines.Add("")

# Fork PRs
$reportLines.Add("## Fork PRs")
$reportLines.Add("")

# Pending (open)
$reportLines.Add("### Pending (Open) PRs")
$reportLines.Add("")
if ($forkOpenPrs -and $forkOpenPrs.Count -gt 0) {
    $reportLines.Add("| PR # | Version | Raised By | Created | Branch | Title |")
    $reportLines.Add("|------|---------|-----------|---------|--------|-------|")
    foreach ($fpr in $forkOpenPrs) {
        $fprVer = Get-PRVersion $fpr.title
        $reportLines.Add("| [#$($fpr.number)]($($fpr.html_url)) | $fprVer | $($fpr.user.login) | $(($fpr.created_at -split 'T')[0]) | ``$($fpr.head.ref)`` → ``$($fpr.base.ref)`` | $($fpr.title) |")
    }
} else {
    $reportLines.Add("_No pending (open) PRs on fork._")
}
$reportLines.Add("")

# Closed
if ($forkClosedPrs -and $forkClosedPrs.Count -gt 0) {
    $reportLines.Add("### Recently Closed PRs")
    $reportLines.Add("")
    $reportLines.Add("| PR # | Version | Raised By | Closed/Merged | Title |")
    $reportLines.Add("|------|---------|-----------|---------------|-------|")
    foreach ($fpr in $forkClosedPrs) {
        $fprVer = Get-PRVersion $fpr.title
        $closedDate = if ($fpr.merged_at) { $(($fpr.merged_at -split 'T')[0]) + ' (merged)' } else { $(($fpr.closed_at -split 'T')[0]) + ' (closed)' }
        $reportLines.Add("| [#$($fpr.number)]($($fpr.html_url)) | $fprVer | $($fpr.user.login) | $closedDate | $($fpr.title) |")
    }
    $reportLines.Add("")
}

# Fork version
$reportLines.Add("## Fork Version")
$reportLines.Add("")
if ($versionFound) {
    $reportLines.Add("| File | Version |")
    $reportLines.Add("|------|---------|")
    $reportLines.Add("| ``$reportVersionFile`` | ``$reportVersionVal`` |")
} else {
    $reportLines.Add("_No version file detected._")
}
$reportLines.Add("")

# Upstream PRs
$reportLines.Add("## Upstream Open PRs")
$reportLines.Add("")

if ($prs -and $prs.Count -gt 0) {
    # ── My PRs section ──────────────────────────────────
    $reportLines.Add("### My PRs in Upstream (raised by $forkOwner)")
    $reportLines.Add("")
    if ($myPrs -and $myPrs.Count -gt 0) {
        foreach ($pr in $myPrs) {
            $prVer = Get-PRVersion $pr.title
            $checks      = Invoke-RestMethod -Uri "https://api.github.com/repos/$upstreamOwner/$upstreamRepo/commits/$($pr.head.sha)/check-runs" -Headers $headers
            $failedChecks = $checks.check_runs | Where-Object { $_.conclusion -in @('failure','timed_out','cancelled','action_required') }
            $passedCount  = ($checks.check_runs | Where-Object { $_.conclusion -eq 'success' }).Count
            $reviews      = Invoke-RestMethod -Uri "https://api.github.com/repos/$upstreamOwner/$upstreamRepo/pulls/$($pr.number)/reviews" -Headers $headers
            $reviewMap    = @{}
            foreach ($rv in $reviews) { if ($rv.state -notin @('COMMENTED','DISMISSED','PENDING')) { $reviewMap[$rv.user.login] = $rv.state } }
            $approvals    = ($reviewMap.Values | Where-Object { $_ -eq 'APPROVED' }).Count
            $changes      = ($reviewMap.Values | Where-Object { $_ -eq 'CHANGES_REQUESTED' }).Count
            $ciStatus     = if ($failedChecks.Count -gt 0) { "❌ $($failedChecks.Count) failed" } elseif ($passedCount -gt 0) { "✅ $passedCount passed" } else { "⏳ pending" }

            $reportLines.Add("#### PR #$($pr.number) — $($pr.title)")
            $reportLines.Add("")
            $reportLines.Add("| Field | Value |")
            $reportLines.Add("|-------|-------|")
            $reportLines.Add("| PR Number | [#$($pr.number)]($($pr.html_url)) |")
            $reportLines.Add("| Version | $prVer |")
            $reportLines.Add("| Raised by | $($pr.user.login) |")
            $reportLines.Add("| Created | $($pr.created_at) |")
            $reportLines.Add("| Branch | ``$($pr.head.ref)`` → ``$($pr.base.ref)`` |")
            $reportLines.Add("| CI Status | $ciStatus |")
            $reportLines.Add("| Reviews | $approvals approved / $changes changes requested |")
            $reportLines.Add("| Mergeable State | $(if ($pr.mergeable_state) { $pr.mergeable_state.ToUpper() } else { 'UNKNOWN' }) |")
            $reportLines.Add("")
            if ($failedChecks.Count -gt 0) {
                $reportLines.Add("**CI Failures:**")
                $reportLines.Add("")
                foreach ($fc in $failedChecks) {
                    $reportLines.Add("- ❌ ``$($fc.name)``$(if ($fc.html_url) { ' — [details](' + $fc.html_url + ')' })")
                }
                $reportLines.Add("")
            }
            if ($reviewMap.Count -gt 0) {
                $reportLines.Add("**Review Details:**")
                $reportLines.Add("")
                foreach ($entry in $reviewMap.GetEnumerator()) {
                    $icon = if ($entry.Value -eq 'APPROVED') { '✅' } else { '🔄' }
                    $reportLines.Add("- $icon $($entry.Key): $($entry.Value)")
                }
                $reportLines.Add("")
            }
        }
    } else {
        $reportLines.Add("_No open PRs raised by ${forkOwner} in upstream._")
        $reportLines.Add("")
    }

    # ── All PRs summary table ───────────────────────────
    $reportLines.Add("### All Open PRs Summary")
    $reportLines.Add("")
    $reportLines.Add("| PR # | Version | Raised By | Created | Title |")
    $reportLines.Add("|------|---------|-----------|---------|-------|")
    foreach ($pr in $prs) {
        $prVer   = Get-PRVersion $pr.title
        $myLabel = if ($pr.user.login -eq $forkOwner) { ' ⭐' } else { '' }
        $reportLines.Add("| [#$($pr.number)]($($pr.html_url)) | $prVer | $($pr.user.login)$myLabel | $(($pr.created_at -split 'T')[0]) | $($pr.title) |")
    }
    $reportLines.Add("")
} else {
    $reportLines.Add("_No open PRs on upstream._")
    $reportLines.Add("")
}

# Upstream version
$reportLines.Add("## Upstream Version")
$reportLines.Add("")
if ($reportRelease) {
    $reportLines.Add("| Field | Value |")
    $reportLines.Add("|-------|-------|")
    $reportLines.Add("| Version | ``$($reportRelease.tag_name)`` |")
    $reportLines.Add("| Name | $($reportRelease.name) |")
    $reportLines.Add("| Published | $($reportRelease.published_at) |")
    $reportLines.Add("| URL | $($reportRelease.html_url) |")
} elseif ($reportTags -and $reportTags.Count -gt 0) {
    $reportLines.Add("| Tag | SHA |")
    $reportLines.Add("|-----|-----|")
    foreach ($t in $reportTags) {
        $reportLines.Add("| ``$($t.name)`` | ``$($t.commit.sha.Substring(0,7))`` |")
    }
} else {
    $reportLines.Add("_No releases or tags found on upstream._")
}
$reportLines.Add("")

$reportPath = Join-Path $PSScriptRoot "fork-sync-report.md"
[System.IO.File]::WriteAllLines($reportPath, $reportLines, [System.Text.UTF8Encoding]::new($true))
Write-Host ""
Write-Host "Report saved: $reportPath" -ForegroundColor Green
