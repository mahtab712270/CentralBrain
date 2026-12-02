# Archive a CentralBrain /data directory to a .tar.gz (or a .zip fallback).
# Default source is .\data-dev so a typo does not pack the production .\data tree.
#
#   powershell -File scriptsackup-data.ps1 -Source .\data-dev -Dest .ackups-dev\data.tgz

[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$Source,
    [Parameter(Mandatory = $true)][string]$Dest
)

$ErrorActionPreference = "Stop"
if (-not (Test-Path -LiteralPath $Source -PathType Container)) {
    throw "source is not a directory: $Source"
}
$destDir = Split-Path -Parent $Dest
if ($destDir -and -not (Test-Path -LiteralPath $destDir)) {
    New-Item -ItemType Directory -Force -Path $destDir | Out-Null
}

# Prefer tar (Windows 10+ / Docker host). Fall back to Compress-Archive as .zip.
$tar = Get-Command tar -ErrorAction SilentlyContinue
if ($tar) {
    $absSource = (Resolve-Path -LiteralPath $Source).Path
    $absDestDir = Split-Path -Parent (Join-Path (Get-Location) $Dest)
    if (-not $absDestDir) { $absDestDir = (Get-Location).Path }
    if (-not [System.IO.Path]::IsPathRooted($Dest)) {
        $absDest = Join-Path (Get-Location) $Dest
    } else {
        $absDest = $Dest
    }
    & tar -C $absSource -czf $absDest .
    if ($LASTEXITCODE -ne 0) { throw "tar failed" }
    $len = (Get-Item -LiteralPath $absDest).Length
    Write-Host "wrote $absDest ($len bytes)"
} else {
    if ($Dest -notmatch '\.zip$') { $Dest = "$Dest.zip" }
    if (Test-Path -LiteralPath $Dest) { Remove-Item -LiteralPath $Dest }
    Compress-Archive -Path (Join-Path $Source '*') -DestinationPath $Dest
    $len = (Get-Item -LiteralPath $Dest).Length
    Write-Host "wrote $Dest ($len bytes)"
}
