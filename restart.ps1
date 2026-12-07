# GboardIME Restart
# Runs stop.ps1, waits until it has finished, pauses briefly, then runs launch.ps1.
# Both are started exactly the way the Start-menu shortcuts start them (hidden
# powershell, -NoProfile -ExecutionPolicy Bypass -File <script>, working folder = this
# folder).
#
# The tray's "Restart GboardIME" starts this script detached and hidden, because
# stop.ps1 kills the host that started it. Nothing here may depend on the host.
#
# Run with -DryRun to log the command lines without running anything.
#
# ASCII only (Windows PowerShell 5.1 reads a script without a BOM as ANSI).

param([switch]$DryRun)

$ErrorActionPreference = "Continue"
$ROOT = $PSScriptRoot
$PS   = "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe"
$LOG  = "$env:LOCALAPPDATA\GboardIME\restart.log"
New-Item -ItemType Directory -Force (Split-Path $LOG) -ErrorAction SilentlyContinue | Out-Null

function Log($m){
    $line = "$(Get-Date -Format 'HH:mm:ss') $m"
    Write-Host "[GboardIME] $m" -ForegroundColor Yellow
    Add-Content -Path $LOG -Value $line -ErrorAction SilentlyContinue
}

# Only one restart at a time (a second tap on the tray item must not start another).
# A named mutex, released by Windows even if this process is killed.
$script:Mutex = New-Object System.Threading.Mutex($false, "Local\GboardIME_Restart")
$haveLock = $false
try { $haveLock = $script:Mutex.WaitOne(0) } catch [System.Threading.AbandonedMutexException] { $haveLock = $true }
if (-not $haveLock) {
    Log "restart.ps1 already running; exiting (pid $PID)."
    exit 0
}

# The argument list the shortcuts use for one of the scripts in this folder.
function Script-Args([string]$name) {
    return @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-WindowStyle', 'Hidden',
             '-File', ('"' + (Join-Path $ROOT $name) + '"'))
}

# Start a script like its shortcut would. Returns the process, or $null (also for a
# dry run). Start-Process -PassThru gives a handle we can wait on.
function Start-Script([string]$name) {
    $psArgs = Script-Args $name
    Log "run: $PS $($psArgs -join ' ')   (in $ROOT)"
    if ($DryRun) { return $null }
    try {
        $p = Start-Process -FilePath $PS -ArgumentList $psArgs -WorkingDirectory $ROOT `
                           -WindowStyle Hidden -PassThru
        $null = $p.Handle       # keep the handle so ExitCode is readable afterwards
        return $p
    } catch {
        Log "could not start ${name}: $($_.Exception.Message)"
        return $null
    }
}

Log "restart.ps1 starting (pid $PID)$(if ($DryRun) { ' [dry run]' })"

foreach ($name in 'stop.ps1', 'launch.ps1') {
    if (-not (Test-Path (Join-Path $ROOT $name))) {
        Log "$name not found in $ROOT - giving up."
        exit 1
    }
}

# 1. Stop everything and wait for stop.ps1 to finish (it has its own timeouts, so 90 s
#    is generous; if it hangs we carry on rather than leave the keyboard down).
$stop = Start-Script 'stop.ps1'
if ($stop) {
    if ($stop.WaitForExit(90000)) { Log "stop.ps1 finished (exit code $($stop.ExitCode))." }
    else { Log "stop.ps1 still running after 90 s - continuing anyway." }
}

# 2. Make sure the old host is really gone, then a short pause so adb and the emulator
#    window have let go before the fresh start.
if (-not $DryRun) {
    for ($i = 0; $i -lt 20; $i++) {
        $left = Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' OR Name='python.exe'" -ErrorAction SilentlyContinue |
                Where-Object { $_.CommandLine -like '*gboard_host*' }
        if (-not $left) { break }
        Start-Sleep -Milliseconds 500
    }
    Start-Sleep -Seconds 3
}

# 3. Start again, as the "Start GboardIME" shortcut does.
$launch = Start-Script 'launch.ps1'
if ($launch) {
    Log "launch.ps1 started (pid $($launch.Id))."
}
Log "restart.ps1 done."
