<#
.SYNOPSIS
    Build the standalone BreakQ Linux binary in a Docker container.

.DESCRIPTION
    Reproducible Linux build that doesn't need a working WSL/Linux toolchain on
    the host - only a running Docker engine. Compiles the source to a single
    self-contained binary (source NOT shipped) and exports just the artifact to
    build\dist\breakq via BuildKit's local output.

    Base image is Debian 11 (glibc 2.31); the binary runs on any Linux with
    glibc >= 2.31 (Ubuntu 20.04+, Debian 11+, most current VPS images).

.PARAMETER OutputDir
    Where to export the Linux binary. Defaults to <repo>\build\dist.

.EXAMPLE
    .\packaging\build_docker.ps1
#>
[CmdletBinding()]
param([string]$OutputDir)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
if (-not $OutputDir) { $OutputDir = Join-Path $RepoRoot "build\dist" }
New-Item -ItemType Directory -Force -Path $OutputDir | Out-Null

# BuildKit's local exporter wants a forward-slash dest.
$Dest = ($OutputDir -replace '\\','/')
$Dockerfile = Join-Path $RepoRoot "packaging\Dockerfile.build"

Write-Host "==> BreakQ Linux build via Docker" -ForegroundColor Cyan
Write-Host "    dockerfile : $Dockerfile"
Write-Host "    output     : $OutputDir\breakq"

docker build -f $Dockerfile --target export --output "type=local,dest=$Dest" --progress=plain $RepoRoot
if ($LASTEXITCODE -ne 0) { throw "docker build failed with exit code $LASTEXITCODE" }

$Bin = Join-Path $OutputDir "breakq"
if (-not (Test-Path $Bin)) { throw "build succeeded but $Bin is missing." }
$SizeMB = [math]::Round((Get-Item $Bin).Length / 1MB, 1)
Write-Host "==> Done: $Bin ($SizeMB MB)" -ForegroundColor Green
Write-Host "    Smoke test: docker run --rm -v `"${Dest}:/app`" debian:11-slim /app/breakq --version"
