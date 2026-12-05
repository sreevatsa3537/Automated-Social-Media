#Requires -Version 5.1
<#
.SYNOPSIS
    Idempotent Windows 11 bootstrap script for Automated-Social-Media.
.DESCRIPTION
    Verifies prerequisites, initializes .env if missing (never overwrites),
    syncs Python dependencies with uv, and starts local Postgres 16 + MinIO.
#>
Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$RepoRoot = Resolve-Path (Join-Path $PSScriptRoot "..")
Set-Location $RepoRoot

Write-Host "`n=== Media Platform Bootstrap (Windows) ===" -ForegroundColor Cyan

foreach ($cmd in @("python", "uv", "docker", "ffmpeg")) {
    if (-not (Get-Command $cmd -ErrorAction SilentlyContinue)) {
        throw "Required binary '$cmd' not found on PATH. Run 'python scripts/verify_host_env.py' for instructions."
    }
}

if (-not (Test-Path ".env")) {
    Copy-Item ".env.example" ".env"
    Write-Host "[OK] Created .env from .env.example (edit passwords/keys as needed)." -ForegroundColor Green
} else {
    Write-Host "[OK] Preserved existing .env file." -ForegroundColor Yellow
}

New-Item -ItemType Directory -Force -Path "scratch", ".cache\models" | Out-Null

Write-Host "[..] Syncing Python 3.12 environment via uv..." -ForegroundColor Cyan
uv sync

Write-Host "[..] Starting local Data Plane (PostgreSQL 16 + MinIO)..." -ForegroundColor Cyan
docker compose --env-file .env -f docker/docker-compose.infra.yml up -d

Write-Host "[..] Running unit test suite..." -ForegroundColor Cyan
uv run pytest tests/unit

Write-Host "`n[DONE] Bootstrap complete. Postgres (5432) and MinIO (9000 / Console 9001) are up." -ForegroundColor Green
