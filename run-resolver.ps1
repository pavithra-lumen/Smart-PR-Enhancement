param(
    [string]$Owner,
    [string]$Repo,
    [int]$Pr,
    [string]$TokenEnv = "GITHUB_TOKEN",
    [switch]$IncludeNonCopilot,
    [string]$Output
)

$ErrorActionPreference = "Stop"

function Read-RequiredText([string]$Prompt) {
    while ($true) {
        $value = Read-Host $Prompt
        if (-not [string]::IsNullOrWhiteSpace($value)) {
            return $value.Trim()
        }
        Write-Host "Value is required." -ForegroundColor Yellow
    }
}

function Read-RequiredInt([string]$Prompt) {
    while ($true) {
        $text = Read-Host $Prompt
        if ([int]::TryParse($text, [ref]$parsed) -and $parsed -gt 0) {
            return $parsed
        }
        Write-Host "Enter a valid positive number." -ForegroundColor Yellow
    }
}

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$pythonScript = Join-Path $scriptDir "copilot_pr_comment_resolver.py"
$readFirstFile = Join-Path $scriptDir "00-READ-FIRST-DEMO-WALKTHROUGH.md"

if (-not (Test-Path $pythonScript)) {
    throw "Missing script: $pythonScript"
}

if (Test-Path $readFirstFile) {
    Write-Host "Read this before running: $readFirstFile" -ForegroundColor Yellow
    $ack = Read-Host "Type YES after reading the walkthrough to continue"
    if ($ack -ne "YES") {
        throw "Execution cancelled. Read the walkthrough and rerun the script."
    }
}

if (-not $Owner) {
    $Owner = Read-RequiredText "GitHub owner/org"
}
if (-not $Repo) {
    $Repo = Read-RequiredText "Repository name"
}
if (-not $Pr) {
    $Pr = Read-RequiredInt "PR number"
}

$tokenValue = [Environment]::GetEnvironmentVariable($TokenEnv)
if ([string]::IsNullOrWhiteSpace($tokenValue)) {
    Write-Host "Environment variable $TokenEnv is not set." -ForegroundColor Yellow
    $enteredToken = Read-Host "Paste token now (input hidden in terminal history only)"
    if ([string]::IsNullOrWhiteSpace($enteredToken)) {
        throw "Token required. Set $TokenEnv and rerun."
    }
    $tokenValue = $enteredToken.Trim()
    [Environment]::SetEnvironmentVariable($TokenEnv, $tokenValue, "Process")
}

$arguments = @(
    $pythonScript,
    "--owner", $Owner,
    "--repo", $Repo,
    "--pr", $Pr,
    "--token-env", $TokenEnv
)

if ($IncludeNonCopilot.IsPresent) {
    $arguments += "--include-non-copilot"
}
if (-not [string]::IsNullOrWhiteSpace($Output)) {
    $arguments += @("--output", $Output)
}

Write-Host "Running resolver for $Owner/$Repo PR #$Pr ..." -ForegroundColor Cyan
python @arguments

if ($LASTEXITCODE -ne 0) {
    throw "Resolver failed with exit code $LASTEXITCODE"
}

if (-not $Output) {
    $Output = "copilot-pr-resolution-$Pr.md"
}

Write-Host "Done. Report: $Output" -ForegroundColor Green
