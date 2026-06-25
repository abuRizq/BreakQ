<#
.SYNOPSIS
    Compile BreakQ into a single standalone Windows .exe with Nuitka.

.DESCRIPTION
    Produces build\dist\breakq.exe - one self-contained binary with no Python
    install required on the target machine and the source compiled to machine
    code (the .py sources are NOT shipped). Run from anywhere; paths are resolved
    relative to this script.

    First run downloads the MinGW-w64 C toolchain + ccache automatically
    (--assume-yes-for-downloads). numpy / pandas are detected and bundled by
    Nuitka's built-in plugins.

.PARAMETER OutputDir
    Where to place the final breakq.exe. Defaults to <repo>\build\dist.

.PARAMETER Python
    Python interpreter to build with. Defaults to the repo's .venv.

.EXAMPLE
    .\packaging\build_windows.ps1
#>
[CmdletBinding()]
param(
    [string]$OutputDir,
    [string]$Python
)

$ErrorActionPreference = "Stop"

# --- resolve paths -----------------------------------------------------------
$RepoRoot = Split-Path -Parent $PSScriptRoot
if (-not $OutputDir) { $OutputDir = Join-Path $RepoRoot "build\dist" }
if (-not $Python)    { $Python    = Join-Path $RepoRoot ".venv\Scripts\python.exe" }

if (-not (Test-Path $Python)) {
    throw "Python interpreter not found at '$Python'. Pass -Python <path> or create the .venv."
}
New-Item -ItemType Directory -Force -Path $OutputDir | Out-Null

$Entry = Join-Path $RepoRoot "breakq_main.py"

Write-Host "==> BreakQ Windows build" -ForegroundColor Cyan
Write-Host "    python : $Python"
Write-Host "    entry  : $Entry"
Write-Host "    output : $OutputDir\breakq.exe"

# Ensure Nuitka is present in the chosen interpreter.
& $Python -c "import nuitka" 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host "==> Nuitka not found; installing..." -ForegroundColor Yellow
    & $Python -m pip install nuitka
}

# --- Nuitka flags (keep in sync with packaging/build_linux.sh) ---------------
$NuitkaArgs = @(
    "--standalone"                       # bundle all dependencies
    "--onefile"                          # collapse into a single executable
    "--assume-yes-for-downloads"         # auto-fetch MinGW64 + ccache, no prompt
    "--lto=no"                           # faster, reliable C link (size tuning later)
    "--python-flag=no_docstrings"        # strip docstrings (smaller, less to recover)
    "--nofollow-import-to=yfinance"      # optional yahoo dep, lazy-imported, not shipped
    "--nofollow-import-to=pytest"        # dev-only
    "--nofollow-import-to=tkinter"       # pandas/numpy never need it here
    "--company-name=BreakQ"
    "--product-name=BreakQ"
    "--product-version=0.1.0"
    "--output-dir=$OutputDir"
    "--output-filename=breakq.exe"
    "--remove-output"                    # delete intermediate .build/.dist dirs
    "--report=$OutputDir\nuitka-report-windows.xml"
    $Entry
)

Write-Host "==> Running Nuitka (first run downloads the toolchain; this is slow)..." -ForegroundColor Cyan
& $Python -m nuitka @NuitkaArgs
if ($LASTEXITCODE -ne 0) { throw "Nuitka build failed with exit code $LASTEXITCODE" }

$Exe = Join-Path $OutputDir "breakq.exe"
if (-not (Test-Path $Exe)) { throw "Build reported success but $Exe is missing." }

$SizeMB = [math]::Round((Get-Item $Exe).Length / 1MB, 1)
Write-Host "==> Done: $Exe ($SizeMB MB)" -ForegroundColor Green
Write-Host "    Smoke test: & '$Exe' --help"
