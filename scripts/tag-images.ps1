# Build and tag local CentralBrain images from the current git commit.
# Tags (does not push, does not retag :local):
#   centralbrain-app:<sha>   centralbrain-app:<version>
#   centralbrain:<sha>       centralbrain:<version>
#
# Version is read from pyproject.toml ([project].version), which must match
# central_brain.__version__. See docs/releasing.md.
#
#   powershell -File scripts\tag-images.ps1
#   powershell -File scripts\tag-images.ps1 -SkipAllInOne

[CmdletBinding()]
param(
    [switch]$SkipAllInOne,
    [switch]$SkipApp
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

function Get-Python {
    $venv = Join-Path $Root ".venv-dev\Scripts\python.exe"
    if (Test-Path $venv) { return $venv }
    $venv = Join-Path $Root ".venv\Scripts\python.exe"
    if (Test-Path $venv) { return $venv }
    return "python"
}

$Python = Get-Python
$version = & $Python -c "import tomllib, pathlib; print(tomllib.loads(pathlib.Path('pyproject.toml').read_text(encoding='utf-8'))['project']['version'])"
if (-not $version) { throw "Could not read version from pyproject.toml" }
$pkg = & $Python -c "import central_brain; print(central_brain.__version__)"
if ($pkg -ne $version) {
    throw "central_brain.__version__ ($pkg) does not match pyproject.toml ($version)"
}
$sha = (git -C $Root rev-parse --short=12 HEAD).Trim()
if (-not $sha) { throw "Could not read git SHA" }

Write-Host "version $version"
Write-Host "sha     $sha"
Write-Host "This script does not push and does not retag :local."

if (-not $SkipApp) {
    docker build -t "centralbrain-app:$sha" -t "centralbrain-app:$version" .
    if ($LASTEXITCODE -ne 0) { throw "app image build failed" }
    Write-Host "tagged centralbrain-app:$sha and centralbrain-app:$version"
}
if (-not $SkipAllInOne) {
    docker build -f docker-allinone/Dockerfile -t "centralbrain:$sha" -t "centralbrain:$version" .
    if ($LASTEXITCODE -ne 0) { throw "all-in-one image build failed" }
    Write-Host "tagged centralbrain:$sha and centralbrain:$version"
}
