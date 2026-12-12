# Starts or manages the Phase 1 AutoClip daemon.
# Commands:
#   (no args) / run     : run daemon in foreground (or skip cleanly if already running)
#   install-service     : register & start persistent background Windows Scheduled Task ("CS2-OBS-AutoClip")
#   uninstall-service   : stop & remove the Scheduled Task and background daemon
#   start-bg            : ensure background daemon is running (windowless pythonw.exe)
#   stop-bg             : stop any running AutoClip background daemon
#   <other cli args>    : forwarded directly to `python -m autoclip`
$ErrorActionPreference = 'Stop'
$TaskName = 'CS2-OBS-AutoClip'
$pythonDir = Join-Path $env:LOCALAPPDATA 'Python\pythoncore-3.13-64'
$python = Join-Path $pythonDir 'python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    $python = (Get-Command python -CommandType Application).Source
    $pythonDir = Split-Path -Parent $python
}
$pythonw = Join-Path $pythonDir 'pythonw.exe'
if (-not (Test-Path -LiteralPath $pythonw -PathType Leaf)) {
    $pythonw = $python
}
$configPath = Join-Path $PSScriptRoot 'config.toml'
$logPath = Join-Path $PSScriptRoot 'logs\autoclip.log'

function Test-AutoClipHealth {
    try {
        $resp = Invoke-RestMethod -Uri 'http://127.0.0.1:43120/healthz' -TimeoutSec 2 -ErrorAction Stop
        return [bool]$resp.ok
    } catch {
        return $false
    }
}

function Stop-AutoClipProcesses {
    $procs = Get-CimInstance Win32_Process -Filter "Name = 'python.exe' OR Name = 'pythonw.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -match '-m\s+autoclip\s+run' }
    foreach ($p in $procs) {
        Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
    }
}

function Start-AutoClipBackground {
    if (Test-AutoClipHealth) {
        Write-Host "AutoClip daemon is already running on http://127.0.0.1:43120/healthz"
        return
    }
    $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($null -ne $task) {
        Start-ScheduledTask -TaskName $TaskName
    } else {
        $argList = @('-m', 'autoclip', 'run', '--config', $configPath, '--log-file', $logPath)
        Start-Process -FilePath $pythonw -ArgumentList $argList -WorkingDirectory $PSScriptRoot -WindowStyle Hidden | Out-Null
    }
    for ($i = 0; $i -lt 25; $i++) {
        Start-Sleep -Milliseconds 200
        if (Test-AutoClipHealth) {
            Write-Host "AutoClip background daemon is active (http://127.0.0.1:43120/gsi -> $logPath)"
            return
        }
    }
    throw "AutoClip daemon did not pass health check within 5s. Check $logPath"
}

$cmd = if ($args.Count -eq 0) { 'run' } else { $args[0] }
switch ($cmd) {
    'install-service' {
        $argStr = "-m autoclip run --config `"$configPath`" --log-file `"$logPath`""
        $action = New-ScheduledTaskAction -Execute $pythonw -Argument $argStr -WorkingDirectory $PSScriptRoot
        $principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited
        $logonTrigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
        $watchdogTrigger = New-ScheduledTaskTrigger -Once -At (Get-Date).Date -RepetitionInterval (New-TimeSpan -Minutes 5) -RepetitionDuration (New-TimeSpan -Days 3650)
        $settings = New-ScheduledTaskSettingsSet `
            -AllowStartIfOnBatteries `
            -DontStopIfGoingOnBatteries `
            -StartWhenAvailable `
            -ExecutionTimeLimit ([TimeSpan]::Zero) `
            -MultipleInstances IgnoreNew `
            -RestartCount 999 `
            -RestartInterval (New-TimeSpan -Minutes 1)
        Register-ScheduledTask -TaskName $TaskName -Action $action -Principal $principal -Trigger @($logonTrigger, $watchdogTrigger) -Settings $settings -Description 'CS2 GSI -> OBS Replay Buffer AutoClip persistent background daemon' -Force | Out-Null
        Write-Host "Registered Scheduled Task '$TaskName' (AtLogOn + 5m watchdog + auto-restart)."
        Start-AutoClipBackground
        exit 0
    }
    'uninstall-service' {
        $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        if ($null -ne $task) {
            Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
            Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
            Write-Host "Removed Scheduled Task '$TaskName'."
        }
        Stop-AutoClipProcesses
        Write-Host "Stopped AutoClip background daemon."
        exit 0
    }
    'start-bg' {
        Start-AutoClipBackground
        exit 0
    }
    'stop-bg' {
        $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        if ($null -ne $task) {
            Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        }
        Stop-AutoClipProcesses
        Write-Host "Stopped AutoClip background daemon."
        exit 0
    }
}

if ($cmd -eq 'run' -and $args.Count -le 1 -and (Test-AutoClipHealth)) {
    Write-Host "AutoClip background daemon is already running on http://127.0.0.1:43120/gsi (logs: $logPath)."
    exit 0
}

$forwardArgs = if ($args.Count -eq 0) { @('run') } else { $args }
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
