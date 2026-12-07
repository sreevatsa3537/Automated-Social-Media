#Requires -Version 5.1
<#
.SYNOPSIS
    Idempotent Windows bootstrap script for Automated-Social-Media.
.DESCRIPTION
    Verifies prerequisites, initializes .env if missing (never overwrites),
    syncs Python dependencies with uv (honoring active .venv and uv.lock),
    starts local Postgres 16 + MinIO with health readiness wait, applies
    Alembic migrations, and runs unit + security tests.
#>
Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$RepoRoot = Resolve-Path (Join-Path $PSScriptRoot "..")
Set-Location $RepoRoot

Write-Host "`n=== Media Platform Bootstrap (Windows) ===" -ForegroundColor Cyan

foreach ($cmd in @("python", "uv", "docker", "ffmpeg")) {
    if (-not (Get-Command $cmd -ErrorAction SilentlyContinue)) {
        throw "Required binary '$cmd' not found on PATH. Run 'python scripts/verify_host_env.py' for details."
    }
}

if (-not (Test-Path ".env")) {
    Copy-Item ".env.example" ".env"
    Write-Host "[OK] Created .env from .env.example (edit passwords/keys as needed)." -ForegroundColor Green
} else {
    Write-Host "[OK] Preserved existing .env file." -ForegroundColor Yellow
}

New-Item -ItemType Directory -Force -Path "scratch", ".cache\models", ".cache\local_objects" | Out-Null

$UvArgs = @()
if ($env:VIRTUAL_ENV) {
    $UvArgs += "--active"
}

$SyncArgs = @("sync") + $UvArgs
if (Test-Path "uv.lock") {
    $SyncArgs += "--frozen"
}

Write-Host "[..] Syncing Python 3.12 environment via uv..." -ForegroundColor Cyan
& uv @SyncArgs

Write-Host "[..] Starting local Data Plane (PostgreSQL 16 + MinIO) and waiting for healthchecks..." -ForegroundColor Cyan
docker compose --env-file .env -f docker/docker-compose.infra.yml up -d --wait

Write-Host "[..] Applying PostgreSQL Alembic migrations..." -ForegroundColor Cyan
& uv run @UvArgs alembic upgrade head

Write-Host "[..] Running unit and security test suites..." -ForegroundColor Cyan
& uv run @UvArgs pytest tests/unit tests/security

Write-Host "`n[DONE] Bootstrap verified. Postgres (127.0.0.1:5432), MinIO (127.0.0.1:9000), and migrations are ready." -ForegroundColor Green
