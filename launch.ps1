# GboardIME Launcher
# Starts (or reuses) the Android emulator, installs the relay APK, sets the ADB
# reverse tunnel, launches the relay app, and starts the Windows host (tray).
# Safe to run repeatedly - it kills any old host first.

$ErrorActionPreference = "Continue"
$ROOT        = $PSScriptRoot
$SDK         = "$env:LOCALAPPDATA\Android\Sdk"
$ADB         = "$SDK\platform-tools\adb.exe"
$EMULATOR    = "$SDK\emulator\emulator.exe"
$AVD_NAME    = "GboardIME_Root"
$APK         = "$ROOT\windows\GboardRelay.apk"
$HOSTPY      = "$ROOT\windows\gboard_host.py"
# pythonw.exe for the host: the one install.ps1 checked, or a fresh search that
# skips the Microsoft Store alias stub. $null when no working Python exists.
. "$ROOT\windows\find-python.ps1"
$PYTHONW = Get-GbPythonw
$DEVICE_PORT = 9876   # what the relay APK connects to inside the emulator
$HOST_PORT   = 9877   # what the Windows host listens on (9876 is taken by Blender)

function Log($m){ Write-Host "[GboardIME] $m" -ForegroundColor Green }

# launch.ps1 usually runs from a hidden shortcut, so problems go in a message box.
function Show-HostError([string]$detail) {
    try {
        Add-Type -AssemblyName System.Windows.Forms
        [System.Windows.Forms.MessageBox]::Show(
            "GboardIME's Windows helper did not start, so typing will not reach Windows.`n`n" +
            "$detail`n`nInstall Python 3 from python.org (if 'python' opens the Microsoft Store, " +
            "turn off the python.exe and python3.exe App execution aliases in Windows Settings), " +
            "then run GboardIME Setup again.",
            "GboardIME", "OK", "Warning") | Out-Null
    } catch {}
}

function Get-HostProcs {
    Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' OR Name='python.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -like '*gboard_host*' }
}

function Get-EmuSerial {
    foreach($l in (& $ADB devices)){
        if($l -match '^(emulator-\d+)\s+device'){ return $matches[1] }
    }
    return $null
}

# 1. Start the emulator if it isn't already running ----------------------------
$serial = Get-EmuSerial
# adb keeps listing a just-killed emulator as "device" for a few seconds. Trust it only
# if the VM process really exists; otherwise a Quit followed quickly by Start skipped the
# boot entirely and left the host running with no emulator behind it.
if ($serial -and -not (Get-Process qemu-system-x86_64 -ErrorAction SilentlyContinue)) {
    Log "adb still lists $serial but no emulator process exists - treating it as stopped."
    $serial = $null
}
if(-not $serial){
    # The emulator needs CPU virtualization (Intel VT-x / AMD SVM, used through the
    # Windows Hypervisor Platform). It is easy to lose after a CPU swap, a BIOS reset
    # or a BIOS update, and without it the emulator either fails to start or crawls.
    try {
        $psi = New-Object System.Diagnostics.ProcessStartInfo
        $psi.FileName = $EMULATOR
        $psi.Arguments = "-accel-check"
        $psi.UseShellExecute = $false
        $psi.CreateNoWindow = $true
        $psi.RedirectStandardOutput = $true
        $psi.RedirectStandardError = $true
        $p = [System.Diagnostics.Process]::Start($psi)
        $accelOut = $p.StandardOutput.ReadToEnd() + $p.StandardError.ReadToEnd()
        if (-not $p.WaitForExit(20000)) { try { $p.Kill() } catch {} }
        if ($p.HasExited -and ($p.ExitCode -ne 0 -or $accelOut -notmatch "usable")) {
            Log "CPU virtualization check failed: $($accelOut.Trim())"
            Add-Type -AssemblyName System.Windows.Forms
            [System.Windows.Forms.MessageBox]::Show(
                "GboardIME's Android emulator cannot use CPU virtualization, so it will not start " +
                "or will be very slow.`n`n" +
                "1. Turn on CPU virtualization in your BIOS/UEFI settings (Intel: 'Intel " +
                "Virtualization Technology' / VT-x; AMD: 'SVM Mode'). A new CPU, a BIOS reset or a " +
                "BIOS update often switches it off.`n" +
                "2. In Windows, open 'Turn Windows features on or off' and tick 'Windows Hypervisor " +
                "Platform', then restart.`n`nDetails: $($accelOut.Trim())",
                "GboardIME", "OK", "Warning") | Out-Null
        }
    } catch {
        Log "CPU virtualization check could not run: $($_.Exception.Message)"
    }

    Log "Starting emulator $AVD_NAME ..."
    # -no-snapshot-load forces a cold boot so the AVD's current hw.lcd resolution
    # (1080x1180 @ 420dpi) and GPU mode are always applied, instead of loading
    # a stale snapshot. -no-snapshot-save keeps it from persisting RAM state.
    # -gpu host: this emulator (36.x) has no hardware ANGLE mode. Its only GPU modes are
    # auto, host, software, lavapipe, swiftshader and swangle. An older version of this
    # script passed 'angle_indirect', which the emulator silently ignored and ran host GL
    # anyway (confirmed by the loaded modules: nvoglv64.dll, no ANGLE libEGL). So 'host'
    # is simply the honest name for what always ran.
    # If glide typing is slow or misreads words, check the GPU is not parked in its idle
    # state while you swipe (nvidia-smi pstate). On an RTX 3090 Ti it stayed at P8/210MHz
    # under the emulator's light load, which clumped touch points 20-30%. An NVIDIA per-app
    # profile for qemu-system-x86_64.exe with Power management mode = Prefer maximum
    # performance fixed it (3% clumped). That is a driver setting the user applies.
    # -writable-system is REQUIRED so the system Gboard 12.4 overlay stays in place;
    # without it the keyboard reverts to the stock preload state.
    #
    # Launch via WScript.Shell.Run with window style 0 (hidden) so the emulator's
    # noisy console/log window never appears. The Android display (a separate Qt
    # window) still shows normally; only the text-log console is suppressed.
    # -no-audio silences the emulator completely. It is only ever a keyboard here, and
    # the guest was making notification sounds on boot.
    # -prop qemu.hw.mainkeys=1 tells the framework this device has hardware nav keys, so
    # SystemUI never draws the software navigation bar. That reclaims 63px at 420dpi (the
    # app area was 1080x1257 of a 1080x1320 screen). It is dead space in kiosk mode: lock
    # task already blocks home/recents, so the bar only cost height.
    $emuArgs = "-avd `"$AVD_NAME`" -no-snapshot-load -no-snapshot-save " +
               "-writable-system -no-boot-anim -no-metrics -no-audio -gpu host -memory 2048 " +
               "-prop qemu.hw.mainkeys=1"
    # QT_QPA_PLATFORM=windows:nowmpointer makes Qt handle pen/touch through the legacy
    # WM_MOUSE path instead of WM_POINTER. This is the glide-typing fix for tablet pens.
    # Qt 6.5's pointer path replays the pen's coalesced history in a tight loop and stamps
    # every replayed point with the CURRENT time, so a stroke arrives as same-instant
    # clumps separated by 100-350ms holes (measured: 66% of gaps under 0.1ms, 78% of
    # stroke time stalled). Gboard derives velocity from point timing, so it read garbage
    # and picked wrong words. Mouse was never affected because Qt already sends
    # QT_PT_MOUSE down the legacy path - which is exactly the asymmetry we measured.
    # WScript.Shell.Run inherits this process's environment, so setting it here is enough.
    # NOTE: do NOT add 'nomousefromtouch' - it makes Qt drop synthesized pen events.
    # NOTE: this option was REMOVED in Qt 6.8; if the SDK ships a newer emulator this
    # silently stops working (the warning is suppressed by QT_LOGGING_RULES), so re-check
    # pen behaviour after any SDK update.
    $env:QT_QPA_PLATFORM = "windows:nowmpointer"
    $wshRun = New-Object -ComObject WScript.Shell
    $wshRun.Run("`"$EMULATOR`" $emuArgs", 0, $false) | Out-Null
    Log "Waiting for emulator to boot (up to 3 min)..."
    $elapsed = 0
    do {
        Start-Sleep 5; $elapsed += 5
        $serial = Get-EmuSerial
        $boot = ""
        if($serial){ $boot = ((& $ADB -s $serial shell getprop sys.boot_completed) -join "").Trim() }
        Log "  boot=$boot  (${elapsed}s)"
    } while($boot -ne "1" -and $elapsed -lt 180)
    if($boot -ne "1"){ Log "Emulator did not boot in time - continuing anyway." }
    else { Log "Emulator booted." }
    Start-Sleep 3
} else {
    Log "Emulator already running ($serial)."
}
if(-not $serial){ $serial = Get-EmuSerial }
if(-not $serial){ Log "No emulator serial found - aborting."; exit 1 }

# 2. Install / update the relay APK -------------------------------------------
if(Test-Path $APK){
    Log "Installing relay APK..."
    & $ADB -s $serial install -r $APK | Out-Null
} else {
    Log "APK not found at $APK (run setup.ps1 first)."
}

# 3. ADB reverse: device:9876 -> host:9877 ------------------------------------
& $ADB -s $serial reverse "tcp:$DEVICE_PORT" "tcp:$HOST_PORT" | Out-Null
Log "ADB reverse set: device:$DEVICE_PORT -> host:$HOST_PORT"

# 3b. Force THREE-BUTTON navigation so the swipe-up-from-bottom "home" gesture does
# not exist. Hiding the navigation bar (-prop qemu.hw.mainkeys=1) does NOT disable
# gesture navigation - it only stops the bar being drawn, which moved the keyboard
# down into the home-gesture strip at the very bottom edge. Swiping up there left
# the kiosk and showed the (empty) launcher.
# Lock task does not save us: the quickstep gesture reaches the launcher before the
# activity manager blocks it, and an app cannot opt out - Android caps gesture
# exclusion regions and refuses them outright for the home gesture.
# Three-button mode has no such gesture, and because mainkeys=1 still suppresses the
# bar itself, we get neither a navigation bar nor navigation gestures.
# Disable 'gestural' EXPLICITLY: enabling threebutton alone leaves both overlays
# marked enabled, and which one wins after a reboot is not guaranteed.
& $ADB -s $serial shell "cmd overlay enable com.android.internal.systemui.navbar.threebutton" 2>$null | Out-Null
& $ADB -s $serial shell "cmd overlay disable com.android.internal.systemui.navbar.gestural" 2>$null | Out-Null
$navMode = ((& $ADB -s $serial shell settings get secure navigation_mode) -join "").Trim()
if ($navMode -eq "0") { Log "Navigation gestures disabled (three-button mode, bar still hidden)." }
else { Log "WARNING: navigation_mode is '$navMode', expected 0 - the swipe-up home gesture may still be active." }

# 3c. Keep Google Play services DISABLED (not uninstalled) so Gboard stops retrying it.
# Google Play services must be DISABLED, never 'uninstalled for user 0'. After
# pm uninstall --user 0 the package still sits on the system image, so Gboard's
# Play-services check reports SERVICE_UPDATING ('maybe it is updating') and its
# client retries in a tight loop that grows for days: about 1000 retries a second,
# flooding logcat and stalling typing. Installed-but-disabled gives SERVICE_DISABLED,
# which Gboard accepts and stops asking.
# Only repairs the broken "uninstalled for user 0" state (older installs); a setup that
# kept Play services on purpose (install.ps1 -SkipDebloat) is left alone.
$gmsRe   = "package:com\.google\.android\.gms(\s|$)"
$gmsHere = ((& $ADB -s $serial shell pm list packages 2>$null) -join "`n") -match $gmsRe
$gmsAny  = ((& $ADB -s $serial shell pm list packages -u 2>$null) -join "`n") -match $gmsRe
if ($gmsAny -and -not $gmsHere) {
    & $ADB -s $serial shell "pm install-existing --user 0 com.google.android.gms" 2>$null | Out-Null
    & $ADB -s $serial shell "pm disable-user --user 0 com.google.android.gms" 2>$null | Out-Null
    & $ADB -s $serial shell "am force-stop com.google.android.inputmethod.latin" 2>$null | Out-Null
    Log "Google Play services set to disabled (stops Gboard's retry loop)."
}

# 3d. The guest streams all of logcat into the emulator console (/dev/hvc1), which
# nothing reads. Stop it; init starts it again on every boot. Fails quietly without su.
& $ADB -s $serial shell "su 0 setprop ctl.stop goldfish-logcat" 2>$null | Out-Null

# 3e. Home is the relay's bare app grid, not the Pixel Launcher with its search bar.
# The Pixel Launcher stays installed because it provides Recents.
& $ADB -s $serial shell "cmd package set-home-activity com.gboardrelay/.HomeActivity" 2>$null | Out-Null

# 3f. Quiet, idle guest: no open Wi-Fi or screen lock notices, no Wi-Fi, Bluetooth or
# location radios, no accelerometer polling for rotation, and Android System
# Intelligence and the file picker off (nothing here uses them). All of these stick
# across reboots; repeating them is cheap and repairs a reset device.
$tidy = "settings put global wifi_networks_available_notification_on 0; " +
        "device_config put privacy safety_center_notifications_enabled false; " +
        "settings put system accelerometer_rotation 0; " +
        "settings put secure show_rotation_suggestions 0; " +
        "settings put secure location_mode 0; " +
        "settings put global wifi_scan_always_enabled 0; " +
        "svc wifi disable; svc bluetooth disable; " +
        "pm disable-user --user 0 com.google.android.as; " +
        "pm disable-user --user 0 com.google.android.as.oss; " +
        "pm disable-user --user 0 com.google.android.documentsui"
& $ADB -s $serial shell $tidy 2>$null | Out-Null

# 4. Kill any existing Windows host so we start clean -------------------------
Get-CimInstance Win32_Process -Filter "Name='python.exe'"  | Where-Object { $_.CommandLine -like '*gboard_host*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
Get-CimInstance Win32_Process -Filter "Name='pythonw.exe'" | Where-Object { $_.CommandLine -like '*gboard_host*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
Start-Sleep -Milliseconds 500

# 5. Launch the relay app on the emulator -------------------------------------
& $ADB -s $serial shell am force-stop com.gboardrelay
& $ADB -s $serial shell am start -n "com.gboardrelay/.MainActivity" | Out-Null

# 6. Start the Windows host (system tray, no console window) -------------------
if(-not $PYTHONW){
    Log "No working Python 3 found - the Windows host cannot start."
    Show-HostError "No working Python 3 was found on this PC."
    exit 1
}
Log "Starting host with $PYTHONW"
Start-Process $PYTHONW -ArgumentList "`"$HOSTPY`""
# A broken Python (or missing packages) makes the host exit at once. Give it a few
# seconds and say so, instead of leaving a bare emulator window and silence.
$hostUp = $false
for ($i = 1; $i -le 8; $i++) {
    Start-Sleep 1
    if ($i -ge 3 -and (Get-HostProcs)) { $hostUp = $true; break }
}
if (-not $hostUp) {
    Log "Host did not stay running - see windows\gboard_host.log."
    Show-HostError "Python was found at $PYTHONW but the helper exited. Python or its packages may be broken."
}

# 7. Watchdog: mark "should be running" and start the PowerShell watchdog that
#    relaunches the host if it gets killed (e.g. collateral python kills). The
#    marker gates it so an intentional Quit (stop.ps1 removes the marker) is not
#    fought. stop.ps1 also kills the watchdog.
$state = "$env:LOCALAPPDATA\GboardIME"
New-Item -ItemType Directory -Force $state | Out-Null
Set-Content -Path "$state\running.flag" -Value "1" -Encoding ASCII
$already = Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" -ErrorAction SilentlyContinue |
           Where-Object { $_.CommandLine -like '*watchdog.ps1*' }
if (-not $already) {
    Start-Process powershell -WindowStyle Hidden -ArgumentList @(
        "-NoProfile","-ExecutionPolicy","Bypass","-File","`"$ROOT\watchdog.ps1`"")
    Log "Watchdog started (auto-restarts the host if it dies)."
}
Log "GboardIME is running. Ctrl+Alt+K toggles the keyboard; right-click the tray icon for options."
