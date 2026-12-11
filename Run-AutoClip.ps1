# Starts the Phase 1 daemon by default. Pass CLI arguments for other commands.
$ErrorActionPreference = 'Stop'
$python = Join-Path $env:LOCALAPPDATA 'Python\pythoncore-3.13-64\python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    $python = (Get-Command python -CommandType Application).Source
}
if ($args.Count -eq 0) { $args = @('run') }
$oldPythonPath = $env:PYTHONPATH
Push-Location -LiteralPath $PSScriptRoot
try {
    $src = Join-Path $PSScriptRoot 'src'
    $env:PYTHONPATH = if ($oldPythonPath) { "$src;$oldPythonPath" } else { $src }
    & $python -m autoclip @args
    $code = $LASTEXITCODE
} finally {
    $env:PYTHONPATH = $oldPythonPath
    Pop-Location
}
exit $code
