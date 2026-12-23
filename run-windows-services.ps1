[CmdletBinding()]
param([switch]$NoBuild, [switch]$NoPull)

$ErrorActionPreference = 'Stop'
try {
    if (-not $NoPull) {
        if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
            throw 'Git was not found. Install Git for Windows, or use -NoPull for local code.'
        }
        Push-Location $PSScriptRoot
        try {
            $pullTimer = [Diagnostics.Stopwatch]::StartNew()
            Write-Host 'Checking for code updates...' -ForegroundColor Cyan
            & git pull --ff-only
            $pullTimer.Stop()
            Write-Host ("Code update check: {0:n1}s" -f $pullTimer.Elapsed.TotalSeconds) -ForegroundColor Cyan
            if ($LASTEXITCODE -ne 0) {
                throw 'Git update failed. Resolve the reported conflict or connection issue, then run again. Services were not restarted.'
            }
        } finally { Pop-Location }
    }
    $script = Join-Path $PSScriptRoot 'scripts\windows\start-services.ps1'
    $startTimer = [Diagnostics.Stopwatch]::StartNew()
    & $script -NoBuild:$NoBuild
    $startTimer.Stop()
    Write-Host ("Service startup: {0:n1}s" -f $startTimer.Elapsed.TotalSeconds) -ForegroundColor Cyan
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

    # Keep paper trading in its own Compose project and preserve any active session.
    $paperDir = Join-Path $PSScriptRoot 'backend-futures-py\h3-op-lottery'
    $paperEnv = Join-Path $PSScriptRoot 'backend-futures-py\.env'
    $paperFile = Join-Path $paperDir 'compose.yaml'
    Write-Host 'Starting H3 options paper trading (simulation only)...' -ForegroundColor Cyan
    & docker compose -p h3-op-lottery --env-file $paperEnv -f $paperFile up -d --no-deps --no-build --pull never --no-recreate paper
    if ($LASTEXITCODE -ne 0) {
        throw 'H3 options paper startup failed. Other services were left running.'
    }
    exit 0
} catch {
    Write-Host $_.Exception.Message -ForegroundColor Red
    exit 1
}
