# Install or update Live Clipper on Windows. Safe to run again.
# Checks Python 3.11+, ffmpeg and pipx, asks before installing anything, then installs the app.
#   powershell -ExecutionPolicy Bypass -File install.ps1 [-Yes] [-NoStart]
param([switch]$Yes, [switch]$NoStart)
$ErrorActionPreference = 'Stop'

$RepoUrl = if ($env:LIVE_CLIPPER_REPO) { $env:LIVE_CLIPPER_REPO } else { 'https://github.com/RattleSnakeSight/live-clipper' }

function Ask([string]$Question) {
    if ($Yes) { return $true }
    return (Read-Host "$Question [y/N]") -match '^(y|yes)$'
}

function Refresh-Path {
    $machine = [Environment]::GetEnvironmentVariable('Path', 'Machine')
    $user = [Environment]::GetEnvironmentVariable('Path', 'User')
    $env:Path = "$machine;$user"
}

function Find-Python {
    foreach ($cmd in @('py -3', 'python', 'python3')) {
        $parts = $cmd -split ' '
        if (-not (Get-Command $parts[0] -ErrorAction SilentlyContinue)) { continue }
        $extra = @($parts | Select-Object -Skip 1)
        & $parts[0] @extra -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>$null
        if ($LASTEXITCODE -eq 0) { return $cmd }
    }
    return $null
}

function Install-WithWinget([string]$What, [string]$Id) {
    if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
        Write-Host "winget is not available. Please install $What yourself, then run this script again."
        exit 1
    }
    if (Ask "Install $What with: winget install $Id ?") {
        winget install --id $Id -e --accept-package-agreements --accept-source-agreements
        Refresh-Path
    } else {
        Write-Host "Skipped. Install $What yourself, then run this script again."
        exit 1
    }
}

$py = Find-Python
if (-not $py) {
    Install-WithWinget 'Python 3.12' 'Python.Python.3.12'
    $py = Find-Python
    if (-not $py) { Write-Host 'Python 3.11 or newer is still not available. Open a new terminal and run this again.'; exit 1 }
}
$pyParts = $py -split ' '
$pyExe = $pyParts[0]
$pyArgs = @($pyParts | Select-Object -Skip 1)
Write-Host ("Python: " + (& $pyExe @pyArgs --version))

if (-not ((Get-Command ffmpeg -ErrorAction SilentlyContinue) -and (Get-Command ffprobe -ErrorAction SilentlyContinue))) {
    Install-WithWinget 'ffmpeg' 'Gyan.FFmpeg'
    if (-not (Get-Command ffmpeg -ErrorAction SilentlyContinue)) {
        Write-Host 'ffmpeg was installed but is not visible yet. Open a new terminal and run this script again.'
        exit 1
    }
}
Write-Host 'ffmpeg: found'

$havePipx = $null -ne (Get-Command pipx -ErrorAction SilentlyContinue)
if (-not $havePipx) {
    if (Ask "Install pipx with: $py -m pip install --user pipx ?") {
        & $pyExe @pyArgs -m pip install --user pipx
        & $pyExe @pyArgs -m pipx ensurepath
        Refresh-Path
        $havePipx = $null -ne (Get-Command pipx -ErrorAction SilentlyContinue)
    }
}

function Stop-Install([string]$Why) {
    Write-Host "$Why Nothing was started."
    exit 1
}

# $ErrorActionPreference does not stop on a failed program, so each install checks $LASTEXITCODE.
# Python code avoids double quotes: Windows PowerShell 5.1 strips them from program arguments.
if ($havePipx) {
    pipx install --force "git+$RepoUrl"
    if ($LASTEXITCODE -ne 0) { Stop-Install 'Installing Live Clipper with pipx failed.' }
    try { $installed = ((pipx list --json) -join "`n" | ConvertFrom-Json).venvs.'live-clipper'.metadata.main_package.package_version } catch { $installed = $null }
} else {
    Write-Host 'Using pip instead of pipx.'
    & $pyExe @pyArgs -m pip install --user --upgrade "git+$RepoUrl"
    if ($LASTEXITCODE -ne 0) { Stop-Install 'Installing Live Clipper with pip failed.' }
    $scripts = & $pyExe @pyArgs -c "import sysconfig; print(sysconfig.get_path('scripts', 'nt_user'))"
    $env:Path = "$scripts;$env:Path"
    $installed = & $pyExe @pyArgs -c "from importlib.metadata import version; print(version('live-clipper'))"
}

if (-not (Get-Command live-clipper -ErrorAction SilentlyContinue)) {
    Write-Host "Installed, but 'live-clipper' is not on PATH yet. Open a new terminal, or run: $py -m live_clipper start"
    exit 0
}

# An older copy earlier on PATH must never be the one that starts.
if (-not $installed) { Stop-Install 'Live Clipper was installed, but its version could not be read.' }
$found = (Get-Command live-clipper).Source
$running = "$(live-clipper version)"
if ($running -ne $installed) {
    Stop-Install "The live-clipper at $found is version '$running', but version '$installed' was just installed. Remove the older copy or open a new terminal, then run this script again."
}

live-clipper doctor
Write-Host 'If an AI agent installed Live Clipper for you, it can also set up your platform keys: see live-clipper agent --help.'
Write-Host 'Live Clipper checks GitHub for a newer version at every start and runs only when it is up to date.'
if (-not $NoStart) { live-clipper start } else { Write-Host 'Done. Start it with: live-clipper start' }
