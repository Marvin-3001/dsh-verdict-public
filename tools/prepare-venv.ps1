<#
.SYNOPSIS
    Create the plugin's private Python environment and install the TypeSafe client SDK.

.DESCRIPTION
    The plugin prefers its own `.venv` so a deployment does not have to install anything
    into whatever `python` happens to be on PATH, and so the interpreter that can reach
    the API is named in one place.

    The SDK is optional in the strict sense: without it the plugin falls back to the
    documented HTTP endpoint using only the Python standard library, which works but
    skips the SDK's own retry policy. This script installs it when it can and says so
    when it cannot, rather than failing.

    Nothing here touches the API key. The key is read at call time from an environment
    variable or a `.env` file; see README.md.

.PARAMETER WheelDir
    Optional directory of pre-downloaded wheels. When given, pip installs with
    `--no-index --find-links <WheelDir>`, which is how an offline machine installs.

.PARAMETER Force
    Rebuild the environment even when `.venv` already exists.

.EXAMPLE
    .\tools\prepare-venv.ps1

.EXAMPLE
    .\tools\prepare-venv.ps1 -WheelDir .\scratch\wheelhouse
#>
[CmdletBinding()]
param(
    [string] $WheelDir,
    [switch] $Force
)

$ErrorActionPreference = 'Stop'

$pluginRoot = Split-Path -Parent $PSScriptRoot
$venvPath = Join-Path $pluginRoot '.venv'

$pythonCandidates = @(
    (Join-Path $venvPath 'Scripts\python.exe'),
    (Join-Path $venvPath 'bin/python3')
)

if ($Force -and (Test-Path $venvPath)) {
    Write-Host "Removing the existing environment at $venvPath"
    Remove-Item -Recurse -Force $venvPath
}

$venvPython = $pythonCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1

if (-not $venvPython) {
    $base = Get-Command python -ErrorAction SilentlyContinue
    if (-not $base) {
        $base = Get-Command python3 -ErrorAction SilentlyContinue
    }
    if (-not $base) {
        throw 'No python interpreter was found on PATH. Install Python 3.11 or newer, then run this script again.'
    }
    Write-Host "Creating $venvPath with $($base.Source)"
    & $base.Source -m venv $venvPath
    if ($LASTEXITCODE -ne 0) { throw "python -m venv failed with exit code $LASTEXITCODE" }

    $venvPython = $pythonCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1
    if (-not $venvPython) { throw "The environment was created but no interpreter was found under $venvPath" }
} else {
    Write-Host "Reusing the environment at $venvPath"
}

& $venvPython -m pip install --upgrade pip --quiet
if ($LASTEXITCODE -ne 0) { Write-Warning 'Could not upgrade pip; continuing with the installed version.' }

$installArgs = @('-m', 'pip', 'install', 'typesafe-sdk')
if ($WheelDir) {
    if (-not (Test-Path $WheelDir)) { throw "WheelDir '$WheelDir' does not exist." }
    $installArgs += @('--no-index', '--find-links', (Resolve-Path $WheelDir).Path)
}

Write-Host "Installing the TypeSafe client SDK into the plugin environment"
& $venvPython @installArgs
$installCode = $LASTEXITCODE

Write-Host ''
Write-Host 'Verifying'
& $venvPython -c "import sys; print('python', sys.version.split()[0])"
$probe = & $venvPython -c "import typesafe_sdk, os; print('typesafe_sdk', getattr(typesafe_sdk, '__version__', 'unknown'))" 2>&1
if ($LASTEXITCODE -eq 0) {
    Write-Host $probe
    Write-Host ''
    Write-Host 'The SDK is installed. Both delivery paths are available.'
} else {
    Write-Warning "The TypeSafe SDK is not importable: $probe"
    Write-Host ''
    Write-Host 'The plugin will use the documented HTTP endpoint instead, which needs only the'
    Write-Host 'standard library. Judging still works; the SDK''s own retry policy is skipped.'
    if ($installCode -ne 0) {
        Write-Host "pip exited with code $installCode. On an offline machine, pass -WheelDir with"
        Write-Host 'pre-downloaded wheels, or accept the HTTP transport.'
    }
}

Write-Host ''
Write-Host 'Add this to the consuming profile''s cordis.patch.yml:'
Write-Host '  - id: gate'
Write-Host '    config:'
Write-Host "      pythonPath: $venvPython"
Write-Host '      precisionPpm: 3   # only for accurate-mass data; omit for unit resolution'
Write-Host ''
Write-Host 'Then set the API key (never in the patch file):'
Write-Host '  $env:TYPESAFE_API_KEY = "..."'
Write-Host "  or copy .env.example to $pluginRoot\.env and fill it in"
