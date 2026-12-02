# CentralBrain alert checks (process down, readiness, optional backup age).
# Does not modify anything and does not print secrets.
#
#   powershell -File scripts\check-alerts.ps1
#   powershell -File scripts\check-alerts.ps1 -BaseUrl http://127.0.0.1:8765
#   powershell -File scripts\check-alerts.ps1 -BackupDir .\backups -MaxBackupAgeHours 36

[CmdletBinding()]
param(
    [string]$BaseUrl = "http://127.0.0.1:8765",
    [string]$AppContainer = "centralbrain-app-1",
    [string]$BackupContainer = "centralbrain-backup-1",
    [string]$BackupDir = "",
    [int]$MaxBackupAgeHours = 36
)

$ErrorActionPreference = "Continue"
$failed = @()
$notes = @()

function Get-Probe([string]$Path) {
    $uri = "$BaseUrl$Path"
    try {
        $r = Invoke-WebRequest -Uri $uri -UseBasicParsing -TimeoutSec 10
        return @{ ok = ($r.StatusCode -eq 200); status = [int]$r.StatusCode; body = $r.Content }
    } catch {
        $code = 0
        if ($_.Exception.Response) { $code = [int]$_.Exception.Response.StatusCode }
        return @{ ok = $false; status = $code; body = $_.Exception.Message }
    }
}

$live = Get-Probe "/live"
if ($live.ok) { $notes += "/live 200" } else { $failed += "/live status=$($live.status)"; $notes += "/live failed" }

$health = Get-Probe "/health"
if ($health.ok) { $notes += "/health 200" } else { $failed += "/health status=$($health.status)"; $notes += "/health failed" }

$ready = Get-Probe "/ready"
if ($ready.ok) { $notes += "/ready 200 $($ready.body)" } else { $failed += "/ready status=$($ready.status)"; $notes += "/ready failed" }

$metrics = Get-Probe "/metrics"
if ($metrics.ok) {
    $notes += "/metrics 200"
    # Phase 9 (2.2.0): weekly eval regression alert
    $regs = @($metrics.body -split "`n" | Where-Object { $_ -match '^centralbrain_eval_regression\{project="([^"]+)"\}\s+1(\.0)?\s*$' })
    foreach ($line in $regs) {
        if ($line -match 'project="([^"]+)"') { $failed += "eval regression in project $($Matches[1])" }
    }
    $last = @($metrics.body -split "`n" | Where-Object { $_ -match '^centralbrain_eval_last_run_timestamp_seconds\{' })
    if ($last.Count -eq 0) { $notes += "no weekly eval run exported yet (informational)" }
    foreach ($line in $last) {
        $ts = [double]($line -split '\s+')[-1]
        $ageDays = ((Get-Date).ToUniversalTime() - [DateTime]'1970-01-01').TotalSeconds - $ts
        $ageDays = [math]::Round($ageDays / 86400, 1)
        if ($ageDays -gt 8) { $notes += "weekly eval older than 8 days ($ageDays d): $line (warning)" }
        else { $notes += "weekly eval age_days=$ageDays" }
    }
} else { $notes += "/metrics not available (informational)" }

$inspect = docker inspect $AppContainer --format "{{.State.Status}}" 2>$null
if ($LASTEXITCODE -eq 0) {
    if ($inspect.Trim() -eq "running") { $notes += "$AppContainer is running" }
    else { $failed += "$AppContainer status=$inspect"; $notes += "$AppContainer not running" }
} else {
    $notes += "$AppContainer not inspectable (skipped process-down container check)"
}

if ($BackupContainer) {
    $b = docker inspect $BackupContainer --format "{{.State.Status}}" 2>$null
    if ($LASTEXITCODE -eq 0) {
        if ($b.Trim() -eq "running") { $notes += "$BackupContainer is running" }
        else { $failed += "$BackupContainer status=$b"; $notes += "$BackupContainer not running" }
    } else {
        $notes += "$BackupContainer not inspectable (skipped)"
    }
}

if ($BackupDir -and (Test-Path -LiteralPath $BackupDir)) {
    $dumps = Get-ChildItem -LiteralPath $BackupDir -Filter "centralbrain-*.dmp" -ErrorAction SilentlyContinue | Sort-Object LastWriteTime -Descending
    if (-not $dumps) {
        $failed += "no centralbrain-*.dmp in $BackupDir"
    } else {
        $age = (Get-Date) - $dumps[0].LastWriteTime
        $notes += "newest dump $($dumps[0].Name) age_hours=$([math]::Round($age.TotalHours, 1))"
        if ($age.TotalHours -gt $MaxBackupAgeHours) {
            $failed += "newest dump older than $MaxBackupAgeHours hours"
        }
    }
}

Write-Host "======== alert check summary ========"
foreach ($n in $notes) { Write-Host "  $n" }
if ($failed.Count -gt 0) {
    Write-Host "FAILED: $($failed -join '; ')"
    exit 1
}
Write-Host "PASSED"
exit 0
