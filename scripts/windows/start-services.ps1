[CmdletBinding()]
param([switch]$NoBuild)

$ErrorActionPreference = 'Stop'
$projectDir = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$backendDir = Join-Path $projectDir 'backend-futures-py'
$rootEnvPath = Join-Path $projectDir '.env'
$watchScript = Join-Path $PSScriptRoot 'watch-service.ps1'
# Capital/KGI native H3 services are paused; this launcher does not start them.
$services = @(
    'h3-signal-router',
    'h2-signal-router',
    'telegram-signal-relay',
    'monitor-mxf',
    'webhook-server',
    'cloudflared',
    'h3-flatten-reentry-strategy',
    'h3-profit-protection-strategy',
    'h3-shane-use',
    'h3-adam-use'
)
function Get-RootEnvValue([string]$Name) {
    if (-not (Test-Path -LiteralPath $rootEnvPath -PathType Leaf)) { return $null }
    foreach ($line in Get-Content -LiteralPath $rootEnvPath) {
        if ($line -match "^\s*$([regex]::Escape($Name))\s*=\s*(.*)\s*$") {
            return $matches[1].Trim().Trim('"').Trim("'")
        }
    }
    return $null
}

function Save-CloudflaredToken {
    $secureToken = Read-Host 'Paste the Cloudflare tunnel token (input is hidden)' -AsSecureString
    $pointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secureToken)
    try { $token = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($pointer) }
    finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($pointer) }
    if ([string]::IsNullOrWhiteSpace($token)) { throw 'Cloudflare token cannot be empty.' }

    $lines = @()
    if (Test-Path -LiteralPath $rootEnvPath -PathType Leaf) {
        $lines = @(Get-Content $rootEnvPath | Where-Object { $_ -notmatch '^\s*CLOUDFLARED_TOKEN\s*=' })
    }
    $lines += "CLOUDFLARED_TOKEN=$token"
    [IO.File]::WriteAllLines($rootEnvPath, $lines, [Text.UTF8Encoding]::new($false))
}

function Test-DockerEngine {
    $previousPreference = $ErrorActionPreference
    try {
        $ErrorActionPreference = 'SilentlyContinue'
        & docker info *> $null
        return $LASTEXITCODE -eq 0
    } finally { $ErrorActionPreference = $previousPreference }
}

function Enable-ProjectBuilder {
    $builderName = 'monitor-builder'
    $previousPreference = $ErrorActionPreference
    try {
        $ErrorActionPreference = 'SilentlyContinue'
        & docker buildx inspect $builderName *> $null
        $builderExists = $LASTEXITCODE -eq 0
    } finally {
        $ErrorActionPreference = $previousPreference
    }
    if (-not $builderExists) {
        Write-Host "Creating the project Docker builder ($builderName)..." -ForegroundColor Cyan
        & docker buildx create --name $builderName --driver docker-container | Out-Host
        if ($LASTEXITCODE -ne 0) { throw "Could not create Docker builder: $builderName" }
    }
    Write-Host "Preparing the project Docker builder ($builderName)..." -ForegroundColor Cyan
    & docker buildx inspect $builderName --bootstrap | Out-Host
    if ($LASTEXITCODE -ne 0) { throw "Docker builder is not ready: $builderName" }
    return $builderName
}

function Get-ImageId {
    $previousPreference = $ErrorActionPreference
    try {
        $ErrorActionPreference = 'SilentlyContinue'
        $imageId = & docker image inspect monitor-app:local --format '{{.Id}}' 2>$null
        if ($LASTEXITCODE -eq 0) { return ($imageId | Select-Object -First 1) }
        return $null
    } finally { $ErrorActionPreference = $previousPreference }
}

function Get-BuildState {
    if (-not (Get-Command git -ErrorAction SilentlyContinue)) { return $null }
    try {
        $gitDir = & git -C $projectDir rev-parse --absolute-git-dir 2>$null
        if ($LASTEXITCODE -ne 0) { return $null }
        $revision = & git -C $projectDir rev-parse HEAD 2>$null
        if ($LASTEXITCODE -ne 0) { return $null }
        # Include tracked edits and untracked file contents, so local changes
        # trigger a build once and unchanged local changes can reuse that build.
        $diffHash = & git -C $projectDir diff --binary HEAD | git hash-object --stdin
        if ($LASTEXITCODE -ne 0) { return $null }
        $untracked = & git -C $projectDir -c core.quotePath=false ls-files --others --exclude-standard
        if ($LASTEXITCODE -ne 0) { return $null }
        $untrackedState = @(
            foreach ($relativePath in $untracked) {
                $filePath = Join-Path $projectDir $relativePath
                "$relativePath=$((Get-FileHash -LiteralPath $filePath -Algorithm SHA256).Hash)"
            }
        ) -join '|'
        return @{
            Path = Join-Path ($gitDir | Select-Object -First 1) 'monitor-app-image.txt'
            Fingerprint = "$(($revision | Select-Object -First 1))|$(($diffHash | Select-Object -First 1))|$untrackedState"
        }
    } catch {
        # If the working tree cannot be fingerprinted, keep the normal build.
        return $null
    }
}

foreach ($requiredFile in @(
    (Join-Path $backendDir '.env'),
    (Join-Path $backendDir 'Sinopac.pfx'),
    (Join-Path $backendDir 'h3-shane-use\.env'),
    (Join-Path $backendDir 'h3-adam-use\.env'),
    $watchScript
    (Join-Path $PSScriptRoot 'frontend-service.ps1')
)) {
    if (-not (Test-Path -LiteralPath $requiredFile -PathType Leaf)) {
        throw "Required file is missing: $requiredFile"
    }
}
if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    throw 'Docker command was not found. Install Docker Desktop first.'
}
if ([string]::IsNullOrWhiteSpace((Get-RootEnvValue 'CLOUDFLARED_TOKEN'))) {
    Save-CloudflaredToken
}
if (-not (Test-DockerEngine)) {
    $dockerDesktop = 'C:\Program Files\Docker\Docker\Docker Desktop.exe'
    if (-not (Test-Path $dockerDesktop)) { throw 'Docker Desktop was not found.' }
    Start-Process $dockerDesktop -WindowStyle Hidden
    $ready = $false
    foreach ($attempt in 1..60) {
        Start-Sleep -Seconds 2
        if (Test-DockerEngine) { $ready = $true; break }
    }
    if (-not $ready) { throw 'Docker did not become ready within 120 seconds.' }
}
$previousBuilder = $env:BUILDX_BUILDER
$projectBuilder = $null
$buildState = $null
$needsBuild = -not $NoBuild
if (-not $NoBuild) {
    $buildState = Get-BuildState
    $imageId = Get-ImageId
    if ($buildState -and $imageId -and (Test-Path -LiteralPath $buildState.Path -PathType Leaf)) {
        $previousBuild = @(Get-Content -LiteralPath $buildState.Path -ErrorAction SilentlyContinue)
        if ($previousBuild.Count -eq 2 -and
            $previousBuild[0] -eq $buildState.Fingerprint -and
            $previousBuild[1] -eq $imageId) {
            $needsBuild = $false
            Write-Host 'Source and Docker image are unchanged; skipping image build.' -ForegroundColor Cyan
        }
    }
    if ($needsBuild) {
        # Invalidate the old stamp before building.
        if ($buildState) { Remove-Item -LiteralPath $buildState.Path -ErrorAction SilentlyContinue }
        # The container driver avoids slow package downloads on affected Windows installs.
        $projectBuilder = Enable-ProjectBuilder
        $env:BUILDX_BUILDER = $projectBuilder
    }
}
Push-Location $projectDir
try {
    # Preserve signal/data collection while keeping all other strategies paused.
    $pausedServices = @(
        'ef-strong-consensus-morning-flat-strategy',
        'ef-hysteresis-total-breakout-strategy',
        'ef-hysteresis-again-strategy',
        'ef-morning-weekend-hedge-strategy',
        'monitor'
    )
    & docker compose --profile '*' stop @pausedServices
    if ($LASTEXITCODE -ne 0) { throw "Could not stop paused strategy/legacy services: $LASTEXITCODE" }
    if ($needsBuild) {
        # Every application service uses monitor-app:local. Build and import it
        # once; asking Compose to build every service repeats the large export.
        & docker compose --progress plain build telegram-signal-relay
        if ($LASTEXITCODE -ne 0) { throw "Docker image build failed: $LASTEXITCODE" }
        if ($buildState) {
            $builtImageId = Get-ImageId
            if ($builtImageId) {
                [IO.File]::WriteAllLines($buildState.Path,
                    @($buildState.Fingerprint, $builtImageId), [Text.UTF8Encoding]::new($false))
            }
        }
    }
    $composeArgs = @('compose', '--profile', 'h3-protection', '--profile', 'h3-shane', '--profile', 'h3-adam',
        '--progress', 'plain', 'up', '--detach', '--no-build')
    $composeArgs += $services
    & docker @composeArgs
    if ($LASTEXITCODE -ne 0) { throw "docker compose failed: $LASTEXITCODE" }

    try {
        & docker compose --progress plain up --detach --no-build --no-deps api-key3-follow
        if ($LASTEXITCODE -ne 0) { throw "docker compose exited with $LASTEXITCODE" }
    } catch {
        Write-Warning "API_KEY3 startup failed. The other services are still running. $($_.Exception.Message)"
    }
} finally {
    Pop-Location
    if ($projectBuilder) {
        & docker buildx stop $projectBuilder | Out-Host
        if ($LASTEXITCODE -ne 0) {
            Write-Warning "Could not stop the idle Docker builder: $projectBuilder"
        }
    }
    $env:BUILDX_BUILDER = $previousBuilder
}

& (Join-Path $PSScriptRoot 'frontend-service.ps1') -Action Start -NoBuild:$NoBuild

$logWindows = @(
    @{ Title = 'H3 Concord + Telegram Signals'; Service = 'h3-signal-router' },
    @{ Title = 'Telegram H-EF Relay'; Service = 'telegram-signal-relay' },
    @{ Title = 'MXF Market Monitor'; Service = 'monitor-mxf' },
    @{ Title = 'Webhook Server'; Service = 'webhook-server' },
    @{ Title = 'Cloudflare Tunnel'; Service = 'cloudflared' },
    @{ Title = 'H3 Follow Add LIVE - API KEY'; Service = 'h3-flatten-reentry-strategy' },
    @{ Title = 'H3 Follow - API KEY2'; Service = 'h3-profit-protection-strategy' },
    @{ Title = 'H3 Shane - see log for broker mode'; Service = 'h3-shane-use' },
    @{ Title = 'H3 Adam - see log for broker mode'; Service = 'h3-adam-use' },
    @{ Title = 'H2 and H3 Follow LIVE - API_KEY3'; Service = 'api-key3-follow' }
)
$terminal = Get-Command wt.exe -ErrorAction SilentlyContinue
foreach ($item in $logWindows) {
    $watchArgs = @(
        '-NoLogo', '-NoExit', '-ExecutionPolicy', 'Bypass', '-File', $watchScript,
        '-Title', $item.Title, '-ServiceNames', $item.Service, '-ProjectDir', $projectDir
    )
    if ($item.ClearMarker) {
        $watchArgs += @('-ClearMarker', $item.ClearMarker)
    }
    if ($terminal) {
        $terminalArgs = @(
            '--window', 'monitor-services', 'new-tab',
            '--title', $item.Title, 'powershell.exe'
        ) + $watchArgs
        # Invoke wt.exe directly so PowerShell preserves arguments containing
        # spaces. Start-Process flattens ArgumentList into a single string and
        # caused titles such as "MXF Market Monitor" to be parsed as commands.
        & $terminal.Source @terminalArgs
        if ($LASTEXITCODE -ne 0) {
            Write-Warning "Windows Terminal could not open the $($item.Title) log tab."
        }
    } else {
        # Start-Process also needs explicit quotes in its flattened argument
        # string when Windows Terminal is unavailable.
        $quotedWatchArgs = @(
            '-NoLogo', '-NoExit', '-ExecutionPolicy', 'Bypass',
            '-File', ('"{0}"' -f $watchScript),
            '-Title', ('"{0}"' -f $item.Title),
            '-ServiceNames', ('"{0}"' -f $item.Service),
            '-ProjectDir', ('"{0}"' -f $projectDir)
        )
        if ($item.ClearMarker) {
            $quotedWatchArgs += @('-ClearMarker', ('"{0}"' -f $item.ClearMarker))
        }
        Start-Process powershell.exe -ArgumentList $quotedWatchArgs
    }
    Start-Sleep -Milliseconds 300
}

Write-Host 'Main Docker services launched. See the separate API_KEY3 log for its status. Docker services keep running after log tabs close.' -ForegroundColor Green
