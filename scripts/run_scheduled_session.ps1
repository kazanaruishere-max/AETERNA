param (
    [ValidateSet("start", "stop", "install-tasks", "uninstall-tasks", "status")]
    [string]$Action = "start",
    [switch]$ExecutionEnabled,
    [switch]$ShutdownPc,
    [string]$Mt5Exe = "C:\Program Files\OANDA Global MetaTrader 5 Terminal\terminal64.exe"
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
$DataDir = Join-Path $ProjectRoot "data"
$LogDir = Join-Path $DataDir "logs"
$LogFile = Join-Path $LogDir "scheduled_session.log"
$StateFile = Join-Path $DataDir "scheduled_pids.json"
$WatchdogDir = Join-Path $ProjectRoot "engine\watchdog"
$WatchdogExe = Join-Path $WatchdogDir "watchdog.exe"
$DbPath = Join-Path $DataDir "trading.db"
$PrimaryPidFile = Join-Path $DataDir "python_engine.pid"
$SecondaryPidFile = Join-Path $DataDir "python_engine_nas100.pid"

New-Item -ItemType Directory -Force -Path $DataDir | Out-Null
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null

function Write-SessionLog {
    param([string]$Message)
    $ts = (Get-Date).ToString("yyyy-MM-dd HH:mm:ss")
    $line = "[$ts] $Message"
    Write-Host $line
    Add-Content -Path $LogFile -Value $line -Encoding UTF8
}

function Test-WatchdogAlive {
    try {
        $resp = Invoke-RestMethod -Uri "http://127.0.0.1:20129/v1/status" -TimeoutSec 2 -ErrorAction Stop
        return [bool]$resp
    } catch {
        return $false
    }
}

function Start-AeternaSession {
    Write-SessionLog "Starting scheduled AETERNA session (ExecutionEnabled=$($ExecutionEnabled.IsPresent))..."

    if (-not (Test-Path (Join-Path $DataDir ".secrets.enc")) -and -not (Test-Path (Join-Path $ProjectRoot ".env"))) {
        throw "Credentials missing: neither data\.secrets.enc nor .env exists."
    }

    # 1. Ensure MetaTrader 5 terminal is running
    $mt5Proc = Get-Process -Name "terminal64" -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $mt5Proc) {
        if (-not (Test-Path $Mt5Exe)) {
            throw "MT5 terminal executable not found at: $Mt5Exe"
        }
        Write-SessionLog "Launching MT5 terminal: $Mt5Exe"
        $mt5Proc = Start-Process -FilePath $Mt5Exe -PassThru
    } else {
        Write-SessionLog "MT5 terminal already running (PID: $($mt5Proc.Id))."
    }

    # Wait up to 45s for MT5 terminal connection
    $mt5Ready = $false
    for ($i = 0; $i -lt 15; $i++) {
        $probe = & uv run python -c "import MetaTrader5 as mt5; ok=mt5.initialize(); ti=mt5.terminal_info() if ok else None; print(int(bool(ok and ti and ti.connected)), int(bool(ti and ti.trade_allowed))); mt5.shutdown() if ok else None" 2>$null
        if ($probe -match "^1\s+(\d)") {
            $mt5Ready = $true
            $algoAllowed = $Matches[1]
            if ($algoAllowed -ne "1") {
                Write-SessionLog "WARNING: MT5 terminal connected, but Algo Trading button is OFF (trade_allowed=False). Live orders will be rejected by MT5 client."
            } else {
                Write-SessionLog "MT5 terminal connected and Algo Trading enabled."
            }
            break
        }
        Start-Sleep -Seconds 3
    }
    if (-not $mt5Ready) {
        Write-SessionLog "WARNING: MT5 connection probe timed out after 45s; continuing startup in standby-capable mode."
    }

    # 2. Ensure Go Watchdog daemon is compiled & running
    if (-not (Test-Path $WatchdogExe)) {
        Write-SessionLog "Building Go Watchdog daemon..."
        Push-Location $WatchdogDir
        try {
            & go build -o watchdog.exe .
        } finally {
            Pop-Location
        }
    }

    $watchdogPid = $null
    if (-not (Test-WatchdogAlive)) {
        Write-SessionLog "Starting Go Watchdog on 127.0.0.1:20129..."
        $wdProc = Start-Process -FilePath $WatchdogExe -WorkingDirectory $ProjectRoot -ArgumentList @("-db", $DbPath, "-pid-file", $PrimaryPidFile) -PassThru -WindowStyle Hidden
        $watchdogPid = $wdProc.Id
        Start-Sleep -Seconds 2
    } else {
        Write-SessionLog "Go Watchdog already active on 127.0.0.1:20129."
    }

    # 3. Launch primary XAUUSD worker (Telegram polling enabled) + secondary NAS100 worker (polling disabled)
    $execStr = if ($ExecutionEnabled.IsPresent) { "true" } else { "false" }
    $xauLogOut = Join-Path $LogDir "worker_xauusd.out.log"
    $xauLogErr = Join-Path $LogDir "worker_xauusd.err.log"
    $nasLogOut = Join-Path $LogDir "worker_nas100.out.log"
    $nasLogErr = Join-Path $LogDir "worker_nas100.err.log"

    $env:AETERNA_EXECUTION_ENABLED = $execStr

    $env:AETERNA_INSTRUMENT_ID = "XAUUSD"
    $env:AETERNA_TELEGRAM_POLLING = "true"
    $env:AETERNA_PID_FILE = $PrimaryPidFile
    $xauProc = Start-Process -FilePath "uv" -ArgumentList @("run", "python", "-m", "engine.main") -WorkingDirectory $ProjectRoot -RedirectStandardOutput $xauLogOut -RedirectStandardError $xauLogErr -PassThru -WindowStyle Hidden
    Write-SessionLog "Started XAUUSD primary worker (PID: $($xauProc.Id), execution=$execStr)."

    Start-Sleep -Seconds 2

    $env:AETERNA_INSTRUMENT_ID = "NAS100"
    $env:AETERNA_TELEGRAM_POLLING = "false"
    $env:AETERNA_PID_FILE = $SecondaryPidFile
    $nasProc = Start-Process -FilePath "uv" -ArgumentList @("run", "python", "-m", "engine.main") -WorkingDirectory $ProjectRoot -RedirectStandardOutput $nasLogOut -RedirectStandardError $nasLogErr -PassThru -WindowStyle Hidden
    Write-SessionLog "Started NAS100 secondary worker (PID: $($nasProc.Id), execution=$execStr)."

    $state = @{
        started_at = (Get-Date).ToString("o")
        execution_enabled = $ExecutionEnabled.IsPresent
        xau_pid = $xauProc.Id
        nas_pid = $nasProc.Id
        watchdog_pid = $watchdogPid
    }
    $state | ConvertTo-Json | Set-Content -Path $StateFile -Encoding UTF8
    Write-SessionLog "Scheduled session startup complete."
}

function Stop-AeternaSession {
    Write-SessionLog "Stopping scheduled AETERNA session (ShutdownPc=$($ShutdownPc.IsPresent))..."

    $pidsToStop = New-Object System.Collections.Generic.List[int]
    if (Test-Path $StateFile) {
        try {
            $state = Get-Content $StateFile -Raw | ConvertFrom-Json
            foreach ($prop in @("xau_pid", "nas_pid", "watchdog_pid")) {
                if ($null -ne $state.$prop) {
                    [void]$pidsToStop.Add([int]$state.$prop)
                }
            }
        } catch {
            Write-SessionLog "Failed to parse scheduled_pids.json: $_"
        }
    }
    foreach ($pf in @($PrimaryPidFile, $SecondaryPidFile)) {
        if (Test-Path $pf) {
            $rawPid = (Get-Content $pf -ErrorAction SilentlyContinue | Select-Object -First 1)
            if ($rawPid -match "^\d+$") {
                [void]$pidsToStop.Add([int]$rawPid)
            }
        }
    }

    foreach ($procId in ($pidsToStop | Select-Object -Unique)) {
        $p = Get-Process -Id $procId -ErrorAction SilentlyContinue
        if ($p) {
            Write-SessionLog "Stopping process $($p.ProcessName) (PID: $procId)..."
            Stop-Process -Id $procId -Force -ErrorAction SilentlyContinue
        }
    }

    Get-Process -Name "watchdog" -ErrorAction SilentlyContinue | ForEach-Object {
        Write-SessionLog "Stopping watchdog process (PID: $($_.Id))..."
        Stop-Process -Id $_.Id -Force -ErrorAction SilentlyContinue
    }

    $mt5Procs = Get-Process -Name "terminal64" -ErrorAction SilentlyContinue
    foreach ($m in $mt5Procs) {
        Write-SessionLog "Closing MT5 terminal cleanly (PID: $($m.Id))..."
        [void]$m.CloseMainWindow()
        if (-not $m.WaitForExit(10000)) {
            Write-SessionLog "MT5 did not exit after 10s; forcing stop (PID: $($m.Id))."
            Stop-Process -Id $m.Id -Force -ErrorAction SilentlyContinue
        }
    }

    Remove-Item -Path $StateFile -Force -ErrorAction SilentlyContinue
    Write-SessionLog "AETERNA session stopped cleanly."

    if ($ShutdownPc.IsPresent) {
        Write-SessionLog "Scheduling PC shutdown in 30 seconds..."
        & shutdown.exe /s /t 30 /c "AETERNA scheduled 23:30 WIB session end"
    }
}

function Install-AeternaTasks {
    $pwshExe = (Get-Command pwsh -ErrorAction SilentlyContinue)?.Source
    if (-not $pwshExe) {
        $pwshExe = (Get-Command powershell).Source
    }
    $scriptPath = $PSCommandPath

    $startArgs = "-NoProfile -ExecutionPolicy Bypass -File `"$scriptPath`" -Action start"
    if ($ExecutionEnabled.IsPresent) {
        $startArgs += " -ExecutionEnabled"
    }
    $stopArgs = "-NoProfile -ExecutionPolicy Bypass -File `"$scriptPath`" -Action stop"
    if ($ShutdownPc.IsPresent) {
        $stopArgs += " -ShutdownPc"
    }

    $startAction = New-ScheduledTaskAction -Execute $pwshExe -Argument $startArgs -WorkingDirectory $ProjectRoot
    $stopAction = New-ScheduledTaskAction -Execute $pwshExe -Argument $stopArgs -WorkingDirectory $ProjectRoot

    $days = @("Monday", "Tuesday", "Wednesday", "Thursday", "Friday")
    $startTrigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek $days -At "14:30"
    $stopTrigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek $days -At "23:30"
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -WakeToRun

    Register-ScheduledTask -TaskName "AETERNA_Session_Start_1430" -Action $startAction -Trigger $startTrigger -Settings $settings -Description "Start MT5 + Go Watchdog + AETERNA XAUUSD/NAS100 at 14:30 WIB Mon-Fri" -Force | Out-Null
    Register-ScheduledTask -TaskName "AETERNA_Session_Stop_2330" -Action $stopAction -Trigger $stopTrigger -Settings $settings -Description "Gracefully stop AETERNA + MT5 at 23:30 WIB Mon-Fri" -Force | Out-Null

    Write-SessionLog "Registered Windows Scheduled Tasks: AETERNA_Session_Start_1430 (14:30 Mon-Fri) and AETERNA_Session_Stop_2330 (23:30 Mon-Fri)."
}

function Uninstall-AeternaTasks {
    foreach ($name in @("AETERNA_Session_Start_1430", "AETERNA_Session_Stop_2330")) {
        Unregister-ScheduledTask -TaskName $name -Confirm:$false -ErrorAction SilentlyContinue
    }
    Write-SessionLog "Unregistered AETERNA scheduled tasks."
}

function Show-AeternaStatus {
    Get-ScheduledTask -TaskName "AETERNA_Session_*" -ErrorAction SilentlyContinue | Select-Object TaskName, State | Format-Table -AutoSize
    if (Test-Path $StateFile) {
        Get-Content $StateFile -Raw | Write-Host
    } else {
        Write-Host "No active scheduled session state file."
    }
}

switch ($Action) {
    "start" { Start-AeternaSession }
    "stop" { Stop-AeternaSession }
    "install-tasks" { Install-AeternaTasks }
    "uninstall-tasks" { Uninstall-AeternaTasks }
    "status" { Show-AeternaStatus }
}
