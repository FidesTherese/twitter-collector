# Build the standalone Windows executable without changing the collector.
$ErrorActionPreference = 'Stop'
$project = Split-Path -Parent $PSScriptRoot
$python = Join-Path $project '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'Create the project .venv with Windows x64 Python 3.12 before running this script.'
}

<#
.SYNOPSIS
Runs one build command and stops the build if it returns a nonzero exit code.
.PARAMETER Program
The path or command name of the build tool.
.PARAMETER ToolArguments
The ordered command-line arguments to pass to the tool.
#>
function Invoke-BuildStep([string]$Program, [string[]]$ToolArguments) {
    & $Program @ToolArguments
    if ($LASTEXITCODE -ne 0) {
        throw "$Program exited with code $LASTEXITCODE"
    }
}

Push-Location (Join-Path $PSScriptRoot 'GUI')
try {
    Invoke-BuildStep 'npm.cmd' @('ci', '--no-audit', '--no-fund')
    Invoke-BuildStep 'npm.cmd' @('run', 'typecheck')
    Invoke-BuildStep 'npm.cmd' @('test')
    Invoke-BuildStep 'npm.cmd' @('run', 'build')
} finally {
    Pop-Location
}

Push-Location $project
$previousCache = $env:PYINSTALLER_CONFIG_DIR
try {
    Invoke-BuildStep $python @('-m', 'pip', 'install', '-r', 'annotation/requirements-windows.txt')
    Invoke-BuildStep $python @('-m', 'unittest', 'discover', '-s', 'annotation/tests')
    $env:PYINSTALLER_CONFIG_DIR = Join-Path $PSScriptRoot 'build\.cache'
    Invoke-BuildStep $python @('-m', 'PyInstaller', '--clean', '--noconfirm', '--distpath', '.', '--workpath', 'annotation/build', 'annotation/TwitterAnnotator.spec')
} finally {
    $env:PYINSTALLER_CONFIG_DIR = $previousCache
    Pop-Location
}
