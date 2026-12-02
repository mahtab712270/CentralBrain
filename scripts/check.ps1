# CentralBrain local quality gate (Windows).
# Runs ruff, mypy, pytest (against docker-compose.test.yml on 127.0.0.1:55432),
# docker builds (does not retag :local), and an image scan when a scanner is
# available. Never uses host 5432, never reads production .env, never touches
# the production compose project `centralbrain`.
#
#   powershell -File scripts\check.ps1
#   powershell -File scripts\check.ps1 -SkipBuild
#   powershell -File scripts\check.ps1 -SkipScan

[CmdletBinding()]
param(
    [switch]$SkipBuild,
    [switch]$SkipScan,
    [switch]$SkipTests
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

function Write-Step([string]$Name) {
    Write-Host ""
    Write-Host "======== $Name ========" -ForegroundColor Cyan
}

function Get-Python {
    $venv = Join-Path $Root ".venv-dev\Scripts\python.exe"
    if (Test-Path $venv) { return $venv }
    $venv = Join-Path $Root ".venv\Scripts\python.exe"
    if (Test-Path $venv) { return $venv }
    return "python"
}

$Python = Get-Python
$failed = @()
$notes = @()

Write-Host "CentralBrain quality gate"
Write-Host "root    $Root"
Write-Host "python  $Python"
& $Python --version

# --- ruff ---
Write-Step "ruff"
& $Python -m ruff check central_brain code_indexer tests scripts
if ($LASTEXITCODE -ne 0) { $failed += "ruff" } else { $notes += "ruff: passed" }

# --- mypy ---
Write-Step "mypy"
& $Python -m mypy --version 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host "mypy not installed; installing into this interpreter..."
    & $Python -m pip install -q "mypy>=1.13"
}
& $Python -m mypy
if ($LASTEXITCODE -ne 0) { $failed += "mypy" } else { $notes += "mypy: passed (pragmatic baseline)" }

if (-not $SkipTests) {
    Write-Step "test database (docker-compose.test.yml, 127.0.0.1:55432)"
    docker compose -f docker-compose.test.yml up -d --wait
    if ($LASTEXITCODE -ne 0) {
        $failed += "test-db"
        $notes += "test-db: failed to start docker-compose.test.yml"
    } else {
        $notes += "test-db: centralbrain-test is up on 127.0.0.1:55432"
        $env:CENTRALBRAIN_TEST_DATABASE_URL = "postgresql://centralbrain:change-me@127.0.0.1:55432/centralbrain_test"
        if ($env:CENTRALBRAIN_TEST_DATABASE_URL -match ":5432") {
            throw "Refusing to run tests against host port 5432"
        }
        # Phase 12.2 indexer tests need the tree-sitter C# grammar (client-side only; never in the server image)
        & $Python -c "import importlib.util as u, sys; sys.exit(0 if u.find_spec('tree_sitter_c_sharp') and u.find_spec('networkx') else 1)"
        if ($LASTEXITCODE -ne 0) {
            Write-Host "installing indexer test deps (tree-sitter, tree-sitter-c-sharp, networkx) into this interpreter..."
            $prevEap = $ErrorActionPreference
            $ErrorActionPreference = "Continue"
            & $Python -m pip install -q --disable-pip-version-check "tree-sitter==0.25.2" "tree-sitter-c-sharp==0.24.0" "networkx==3.7" 2>&1 | Out-Host
            $ErrorActionPreference = $prevEap
        }
        Write-Step "pytest"
        & $Python -m pytest -q
        if ($LASTEXITCODE -ne 0) { $failed += "pytest" } else { $notes += "pytest: passed" }
    }
} else {
    $notes += "pytest: skipped"
}

if (-not $SkipBuild) {
    Write-Step "docker build centralbrain-app:gate"
    docker build -t centralbrain-app:gate .
    if ($LASTEXITCODE -ne 0) { $failed += "docker-build-app" } else { $notes += "docker-build-app: passed (centralbrain-app:gate)" }

    Write-Step "docker build centralbrain:gate"
    docker build -f docker-allinone/Dockerfile -t centralbrain:gate .
    if ($LASTEXITCODE -ne 0) { $failed += "docker-build-allinone" } else { $notes += "docker-build-allinone: passed (centralbrain:gate)" }

    if (-not $SkipScan) {
        Write-Step "image scan"
        $images = @("centralbrain-app:gate", "centralbrain:gate")
        $scanned = $false
        $scoutOk = $false
        docker scout --help *> $null
        if ($LASTEXITCODE -eq 0) { $scoutOk = $true }
        foreach ($img in $images) {
            if ($failed -contains "docker-build-app" -or $failed -contains "docker-build-allinone") {
                $notes += "scan: skipped $img because the build failed"
                continue
            }
            if ($scoutOk) {
                Write-Host "docker scout cves $img"
                docker scout cves $img
                if ($LASTEXITCODE -eq 0) { $scanned = $true } else { $notes += "docker scout reported issues or failed for $img (see output)" }
            } else {
                Write-Host "docker scout not available; trying aquasec/trivy via docker run for $img"
                docker run --rm -v /var/run/docker.sock:/var/run/docker.sock aquasec/trivy:latest image --scanners vuln --severity HIGH,CRITICAL --exit-code 0 $img
                if ($LASTEXITCODE -eq 0) {
                    $scanned = $true
                    $notes += "trivy: completed for $img (HIGH/CRITICAL reported, non-blocking exit)"
                } else {
                    $notes += "trivy: failed to run for $img (see output)"
                }
            }
        }
        if (-not $scanned -and -not $scoutOk) {
            $notes += "image scan: neither docker scout nor trivy was available; report as missing, not a build failure"
        } elseif ($scoutOk) {
            $notes += "image scan: docker scout ran"
        }
    } else {
        $notes += "image scan: skipped"
    }
} else {
    $notes += "docker build / scan: skipped"
}

Write-Host ""
Write-Host "======== quality gate summary ========" -ForegroundColor Cyan
foreach ($n in $notes) { Write-Host "  $n" }
if ($failed.Count -gt 0) {
    Write-Host "FAILED: $($failed -join ', ')" -ForegroundColor Red
    exit 1
}
Write-Host "PASSED" -ForegroundColor Green
exit 0
