# Keep config parsing, task ownership, and process control in the Python CLI.
$ErrorActionPreference = 'Stop'
$python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    $python = (Get-Command python.exe -CommandType Application | Select-Object -First 1).Source
}
$forwardArgs = @($args)
if ($args.Count -eq 0 -or $args[0] -eq 'run') {
    $forwardArgs = @('run', '--if-needed') + @($args | Select-Object -Skip 1)
}
$oldPythonPath = $env:PYTHONPATH
Push-Location -LiteralPath $PSScriptRoot
try {
    $src = Join-Path $PSScriptRoot 'src'
    $env:PYTHONPATH = if ($oldPythonPath) { "$src;$oldPythonPath" } else { $src }
    & $python -m autoclip @forwardArgs
    $code = $LASTEXITCODE
} finally {
    $env:PYTHONPATH = $oldPythonPath
    Pop-Location
}
exit $code
