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

function Invoke-AutoClipHttp {
    param(
        [Parameter(Mandatory)][string]$Path,
        [string]$Method = 'GET',
        [string]$Token = $null,
        [int]$TimeoutMs = 400
    )
    # Direct loopback TCP avoids Windows ~2s SYN retry stalls and .NET/WinINET proxy lookups.
    $tcp = [System.Net.Sockets.TcpClient]::new()
    try {
        $ar = $tcp.BeginConnect('127.0.0.1', 43120, $null, $null)
        if (-not $ar.AsyncWaitHandle.WaitOne([Math]::Min(120, $TimeoutMs), $false)) {
            return $null
        }
        $tcp.EndConnect($ar)
        $tcp.SendTimeout = $TimeoutMs
        $tcp.ReceiveTimeout = $TimeoutMs
        $stream = $tcp.GetStream()
        $body = if ($Method -ne 'GET') { '{}' } else { '' }
        $bodyBytes = [System.Text.Encoding]::UTF8.GetBytes($body)
        $sb = [System.Text.StringBuilder]::new()
        [void]$sb.Append("$Method $Path HTTP/1.1`r`nHost: 127.0.0.1:43120`r`nConnection: close`r`n")
        if ($Token) { [void]$sb.Append("Authorization: Bearer $Token`r`n") }
        if ($Method -ne 'GET') {
            [void]$sb.Append("Content-Type: application/json`r`nContent-Length: $($bodyBytes.Length)`r`n")
        }
        [void]$sb.Append("`r`n")
        $headerBytes = [System.Text.Encoding]::ASCII.GetBytes($sb.ToString())
        $stream.Write($headerBytes, 0, $headerBytes.Length)
        if ($bodyBytes.Length -gt 0) { $stream.Write($bodyBytes, 0, $bodyBytes.Length) }
        $stream.Flush()
        $reader = [System.IO.StreamReader]::new($stream, [System.Text.Encoding]::UTF8)
        $raw = $reader.ReadToEnd()
        $sep = $raw.IndexOf("`r`n`r`n")
        if ($sep -lt 0) { return $null }
        $statusLine = $raw.Substring(0, $raw.IndexOf("`r`n"))
        if ($statusLine -notmatch '\s200\b') { return $null }
        $json = $raw.Substring($sep + 4).Trim()
        if (-not $json) { return $null }
        return ($json | ConvertFrom-Json)
    } catch {
        return $null
    } finally {
        $tcp.Close()
    }
}

function Test-AutoClipHealth {
    $resp = Invoke-AutoClipHttp -Path '/healthz' -TimeoutMs 250
    return [bool]($null -ne $resp -and $resp.ok)
}

function Get-AutoClipToken {
    if (-not (Test-Path -LiteralPath $configPath -PathType Leaf)) { return $null }
    $match = Select-String -LiteralPath $configPath -Pattern '^auth_token\s*=\s*"([^"]+)"' | Select-Object -First 1
    if ($match) { return $match.Matches[0].Groups[1].Value }
    return $null
}

function Get-AutoClipPid {
    $token = Get-AutoClipToken
    if (-not $token) { return $null }
    $resp = Invoke-AutoClipHttp -Path '/status' -Token $token -TimeoutMs 250
    if ($null -ne $resp -and $resp.pid) { return [int]$resp.pid }
    return $null
}

function Wait-AutoClipPidExit {
    param([int]$ProcessId, [int]$TimeoutMs = 3000)
    try {
        $proc = [System.Diagnostics.Process]::GetProcessById($ProcessId)
        try { return $proc.WaitForExit($TimeoutMs) } finally { $proc.Dispose() }
    } catch [System.ArgumentException] {
        return $true
    } catch {
        return $false
    }
}

function Set-AutoClipTaskEnabled {
    param([bool]$Enabled)
    $flag = if ($Enabled) { '/enable' } else { '/disable' }
    $psi = [System.Diagnostics.ProcessStartInfo]::new('schtasks.exe', "/change /tn `"$TaskName`" $flag")
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    try { return [System.Diagnostics.Process]::Start($psi) } catch { return $null }
}

function Stop-AutoClipProcesses {
    $procs = Get-CimInstance Win32_Process -Filter "Name = 'python.exe' OR Name = 'pythonw.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -match '-m\s+autoclip\s+run' }
    foreach ($p in $procs) {
        Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
    }
}

function Request-AutoClipShutdown {
    $token = Get-AutoClipToken
    if (-not $token) { return $false }
    $response = Invoke-AutoClipHttp -Path '/control/shutdown' -Method 'POST' -Token $token -TimeoutMs 800
    return [bool]($null -ne $response -and $response.stopping)
}

function Start-AutoClipBackground {
    $taskProc = Set-AutoClipTaskEnabled -Enabled $true
    if (Test-AutoClipHealth) {
        if ($null -ne $taskProc) { [void]$taskProc.WaitForExit(500); $taskProc.Dispose() }
        Write-Host "AutoClip daemon is already running on http://127.0.0.1:43120/healthz"
        return
    }
    $argList = @('-m', 'autoclip', 'run', '--config', $configPath, '--log-file', $logPath)
    Start-Process -FilePath $pythonw -ArgumentList $argList -WorkingDirectory $PSScriptRoot -WindowStyle Hidden | Out-Null
    for ($i = 0; $i -lt 60; $i++) {
        Start-Sleep -Milliseconds 40
        if (Test-AutoClipHealth) {
            if ($null -ne $taskProc) { [void]$taskProc.WaitForExit(500); $taskProc.Dispose() }
            Write-Host "AutoClip background daemon is active (http://127.0.0.1:43120/gsi -> $logPath)"
            return
        }
    }
    if ($null -ne $taskProc) { [void]$taskProc.WaitForExit(500); $taskProc.Dispose() }
    throw "AutoClip daemon did not pass health check within 4s. Check $logPath"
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
            Disable-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue | Out-Null
            Request-AutoClipShutdown | Out-Null
            Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
            Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
            Write-Host "Removed Scheduled Task '$TaskName'."
        } else {
            Request-AutoClipShutdown | Out-Null
        }
        for ($i = 0; $i -lt 20 -and (Test-AutoClipHealth); $i++) { Start-Sleep -Milliseconds 200 }
        if (Test-AutoClipHealth) { Stop-AutoClipProcesses }
        Write-Host "Stopped AutoClip background daemon."
        exit 0
    }
    'start-bg' {
        Start-AutoClipBackground
        exit 0
    }
    'stop-bg' {
        $taskProc = Set-AutoClipTaskEnabled -Enabled $false
        $daemonPid = Get-AutoClipPid
        $requested = Request-AutoClipShutdown
        $stopped = $false
        if ($null -ne $daemonPid) {
            $stopped = Wait-AutoClipPidExit -ProcessId $daemonPid -TimeoutMs 3000
        } elseif ($requested) {
            for ($i = 0; $i -lt 40; $i++) {
                Start-Sleep -Milliseconds 50
                if (-not (Test-AutoClipHealth)) { $stopped = $true; break }
            }
        } else {
            $stopped = -not (Test-AutoClipHealth)
        }
        if (-not $stopped -and (Test-AutoClipHealth)) { Stop-AutoClipProcesses }
        if ($null -ne $taskProc) { [void]$taskProc.WaitForExit(500); $taskProc.Dispose() }
        Write-Host "Stopped AutoClip background daemon."
        exit 0
    }
}

if ($cmd -eq 'run' -and $args.Count -le 1 -and (Test-AutoClipHealth)) {
    Write-Host "AutoClip background daemon is already running on http://127.0.0.1:43120/gsi (logs: $logPath)."
    exit 0
}

$forwardArgs = [System.Collections.Generic.List[string]]::new()
if ($args.Count -eq 0) {
    [void]$forwardArgs.Add('run')
} else {
    foreach ($argument in $args) {
        [void]$forwardArgs.Add([string]$argument)
    }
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
