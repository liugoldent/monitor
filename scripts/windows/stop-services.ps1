[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$projectDir = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$nativeErrors = @()
try { & (Join-Path $PSScriptRoot 'frontend-service.ps1') -Action Stop }
catch { $nativeErrors += "TX frontend: $($_.Exception.Message)" }
foreach ($nativeScript in @('capital-h3-service.ps1', 'kgi-h3-service.ps1')) {
    if (-not (Test-Path -LiteralPath (Join-Path $PSScriptRoot $nativeScript))) { continue }
    try { & (Join-Path $PSScriptRoot $nativeScript) -Action Stop }
    catch { $nativeErrors += "${nativeScript}: $($_.Exception.Message)" }
}
$services = @(
    'h3-signal-router',
    'h2-signal-router',
    'telegram-signal-relay',
    'monitor-mxf',
    'webhook-server',
    'market-archive',
    'h3-flatten-reentry-strategy',
    'h3-profit-protection-strategy',
    'h3-shane-use',
    'h3-294-use',
    'h3-adam-use',
    'api-key3-follow',
    'cloudflared'
)

Push-Location $projectDir
try {
    & docker compose --profile '*' stop @services
    $mainExit = $LASTEXITCODE

    # Paper trading runs in a separate Compose project. Keep its state volume.
    $paperEnv = Join-Path $projectDir 'backend-futures-py\.env'
    $paperFile = Join-Path $projectDir 'backend-futures-py\h3-op-lottery\compose.yaml'
    & docker compose -p h3-op-lottery --env-file $paperEnv -f $paperFile stop paper
    $errorsToReport = @()
    if ($mainExit -ne 0) {
        $errorsToReport += "docker compose stop failed with exit code: $mainExit"
    }
    if ($LASTEXITCODE -ne 0) {
        $errorsToReport += "H3 OP-Lottery stop failed with exit code: $LASTEXITCODE"
    }
    if ($errorsToReport.Count) { throw ($errorsToReport -join '; ') }
} finally {
    Pop-Location
}
Write-Host 'Docker services stopped, including API_KEY, API_KEY2, API_KEY3, Shane, 294, Adam, and H3 OP-Lottery. Existing positions are unchanged.' -ForegroundColor Green
if ($nativeErrors.Count) {
    throw ("Docker services stopped, but local service shutdown needs review: " + ($nativeErrors -join '; '))
}
