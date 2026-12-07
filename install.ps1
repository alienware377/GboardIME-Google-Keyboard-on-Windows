<#
  GboardIME - Installer
  ---------------------
  One-shot setup for a fresh Windows machine. Idempotent: safe to re-run.

  What it does:
    1. Locates (or downloads) the Android SDK cmdline-tools, platform-tools, emulator.
    2. Installs the google_apis x86_64 API-34 system image (NOT playstore - the
       non-playstore image can be rooted, which kiosk mode + provisioning needs).
    3. Creates the "GboardIME_Root" AVD and patches it to 1080x1180 @ 420dpi, host GPU.
    4. Installs the Python host dependencies.
    5. Installs the relay APK (prebuilt; builds from source only if the APK is missing).
    6. Cold-boots the emulator (-writable-system -gpu host), sets Gboard as default
       keyboard, sets the ADB reverse tunnel.
    7. Provisions kiosk / Lock Task mode (Device Owner) so the keyboard can't be swiped away.
    8. (Optional) debloats the emulator using windows/debloat_removed_packages.txt.
    9. Creates "Start GboardIME" / "Quit GboardIME" Start-menu shortcuts.

  Usage:
    Double-click Install.cmd, or:
      powershell -ExecutionPolicy Bypass -File install.ps1
    Switches:
      -SkipDebloat     leave all stock apps installed
      -SkipKiosk       don't lock the keyboard to the foreground
      -SkipEmulator    only build/install host bits, don't boot or provision
      -SkipGpuBoost    don't offer the NVIDIA smart GPU boost (setup-gpu-boost.ps1)

  NOTE: this file is intentionally ASCII-only so Windows PowerShell 5.1 parses it
  correctly regardless of file encoding. Do not add box-drawing or smart-quote chars.
#>
param(
    [switch]$SkipDebloat,
    [switch]$SkipKiosk,
    [switch]$SkipEmulator,
    [switch]$SkipGpuBoost
)

$ErrorActionPreference = "Stop"
$ROOT      = $PSScriptRoot
$SDK       = "$env:LOCALAPPDATA\Android\Sdk"
$AVD_NAME  = "GboardIME_Root"
$SYSIMAGE  = "system-images;android-34;google_apis;x86_64"
$IMG_PATH  = "$SDK\system-images\android-34\google_apis\x86_64"
$DEVICE    = "pixel_4"
$APK       = "$ROOT\windows\GboardRelay.apk"
$HOSTPY    = "$ROOT\windows\gboard_host.py"
$GBOARD_IME = "com.google.android.inputmethod.latin/com.android.inputmethod.latin.LatinIME"
$ADMIN_COMP = "com.gboardrelay/.RelayAdminReceiver"
$DEVICE_PORT = 9876
$HOST_PORT   = 9877

function Info($m){ Write-Host "  $m" -ForegroundColor Gray }
function Step($m){ Write-Host "`n== $m ==" -ForegroundColor Cyan }
function Ok($m){ Write-Host "  [OK] $m" -ForegroundColor Green }
function Warn($m){ Write-Host "  [!] $m" -ForegroundColor Yellow }
function Die($m){ Write-Host "`n[FATAL] $m" -ForegroundColor Red; exit 1 }

# Run a native tool with stderr merged INSIDE cmd.exe. Under
# $ErrorActionPreference = "Stop", PowerShell 5.1 turns any native stderr line
# that crosses its pipeline (via 2>&1) into a terminating NativeCommandError -
# newer Android cmdline-tools print a harmless "sdkmanager is deprecated"
# warning to stderr, which aborted the whole install. Merging at the cmd level
# means PowerShell only ever sees stdout. Returns the combined output lines.
function Run-Native([string]$exe, [string]$arguments, [string]$stdinText) {
    $full = "`"$exe`" $arguments 2>&1"
    if ($stdinText) { return ($stdinText | & $env:ComSpec /s /c $full) }
    return (& $env:ComSpec /s /c $full)
}

Write-Host "GboardIME installer" -ForegroundColor Magenta
Write-Host "===================" -ForegroundColor Magenta

# Resolve tools
$ADB      = "$SDK\platform-tools\adb.exe"
$EMULATOR = "$SDK\emulator\emulator.exe"

# Java (needed for sdkmanager/avdmanager and the optional Gradle build)
$JAVA_HOME = $env:JAVA_HOME
if (-not $JAVA_HOME -or -not (Test-Path "$JAVA_HOME\bin\java.exe")) {
    foreach ($cand in @(
        "C:\Program Files\Android\Android Studio\jbr",
        "$env:LOCALAPPDATA\Programs\Android Studio\jbr",
        "C:\Program Files\Eclipse Adoptium",
        "C:\Program Files\Java"
    )) {
        $found = Get-ChildItem -Path $cand -Filter "java.exe" -Recurse -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($found) { $JAVA_HOME = Split-Path (Split-Path $found.FullName); break }
    }
}
if ($JAVA_HOME -and (Test-Path "$JAVA_HOME\bin\java.exe")) {
    $env:JAVA_HOME = $JAVA_HOME
    Info "Java: $JAVA_HOME"
} else {
    Warn "No Java found. Install Android Studio (it bundles one) if SDK steps fail."
}
$env:ANDROID_HOME = $SDK

# Python. Each candidate is started and has to answer, so the Microsoft Store
# "App execution alias" stub (WindowsApps\python.exe) is skipped. See
# windows\find-python.ps1. Checked first because the keyboard cannot work
# without it, and a long install that ends in a dead keyboard helps nobody.
. "$ROOT\windows\find-python.ps1"
$PY = $null
$pyFound = Find-GbPython
if ($pyFound) {
    $PY = $pyFound.Python
    Info "Python: $PY"
} elseif (-not $SkipEmulator) {
    Write-Host ""
    Write-Host "  No working Python 3 was found." -ForegroundColor Red
    Write-Host "  GboardIME needs it for the small helper that types into Windows." -ForegroundColor Red
    Write-Host ""
    Write-Host "  1. Install Python 3 from https://www.python.org/downloads/windows/" -ForegroundColor Yellow
    Write-Host "     (the normal installer is fine)." -ForegroundColor Yellow
    Write-Host "  2. If 'python' opens the Microsoft Store instead of running, turn off the" -ForegroundColor Yellow
    Write-Host "     python.exe and python3.exe entries in Settings > Apps >" -ForegroundColor Yellow
    Write-Host "     Advanced app settings > App execution aliases." -ForegroundColor Yellow
    Write-Host "  3. Run Setup again." -ForegroundColor Yellow
    Die "Python 3 is missing or does not run."
} else {
    Warn "No working Python 3 found. The keyboard will not type into Windows until one is installed."
}

# 1. cmdline-tools
Step "Android SDK command-line tools"
$sdkManager = "$SDK\cmdline-tools\latest\bin\sdkmanager.bat"
if (-not (Test-Path $sdkManager)) {
    Info "Downloading cmdline-tools (~135 MB)..."
    $zip = "$env:TEMP\cmdline-tools.zip"
    Invoke-WebRequest "https://dl.google.com/android/repository/commandlinetools-win-14742923_latest.zip" -OutFile $zip -UseBasicParsing
    $tmp = "$env:TEMP\cmdline-tools-extract"
    Expand-Archive $zip $tmp -Force
    $dest = "$SDK\cmdline-tools\latest"
    New-Item -ItemType Directory -Force $dest | Out-Null
    $src = "$tmp\cmdline-tools"
    if (Test-Path $src) { Copy-Item "$src\*" $dest -Recurse -Force }
    else { Copy-Item "$tmp\*" $dest -Recurse -Force }
    Remove-Item $zip,$tmp -Recurse -Force -ErrorAction SilentlyContinue
    Ok "cmdline-tools installed"
} else { Ok "cmdline-tools present" }

# 2. platform-tools + emulator + licenses + system image
Step "SDK packages"
Run-Native $sdkManager "--licenses" "y`ny`ny`ny`ny`ny`ny`ny`n" | Out-Null
if (-not (Test-Path $ADB))      { Info "Installing platform-tools..."; Run-Native $sdkManager "platform-tools --sdk_root=`"$SDK`"" | Out-Null }
if (-not (Test-Path $EMULATOR)) { Info "Installing emulator...";       Run-Native $sdkManager "emulator --sdk_root=`"$SDK`"" | Out-Null }
if (-not (Test-Path $IMG_PATH)) {
    Info "Downloading system image (~1.5 GB, google_apis API 34)... this can take several minutes"
    Run-Native $sdkManager "`"$SYSIMAGE`" --sdk_root=`"$SDK`"" | Out-Null
    Ok "System image installed"
} else { Ok "System image present" }
if (-not (Test-Path $ADB)) { Die "platform-tools/adb still missing - SDK install failed." }

# 3. Create + patch the AVD
Step "AVD: $AVD_NAME"
$avdManager = "$SDK\cmdline-tools\latest\bin\avdmanager.bat"
$existing = (Run-Native $avdManager "list avd") -join "`n"
if ($existing -notmatch [regex]::Escape($AVD_NAME)) {
    Run-Native $avdManager "create avd --name $AVD_NAME --package `"$SYSIMAGE`" --device $DEVICE --force" "no" | Out-Null
    Ok "AVD created"
} else { Ok "AVD already exists" }

# Patch config.ini for resolution / GPU / input
$cfg = "$env:USERPROFILE\.android\avd\$AVD_NAME.avd\config.ini"
if (Test-Path $cfg) {
    $desired = [ordered]@{
        "hw.lcd.width"            = "1080"
        "hw.lcd.height"           = "1180"
        "hw.lcd.density"          = "420"
        "hw.gpu.enabled"          = "yes"
        "hw.gpu.mode"             = "host"     # emulator 36.x has no hardware ANGLE mode
        "hw.keyboard"             = "no"
        "hw.ramSize"              = "2048"
        "disk.dataPartition.size" = "6G"
        "PlayStore.enabled"       = "no"
        # Simulated sensors and GPS: nothing here uses them, and the guest's sensor
        # service was the biggest single CPU user at idle (about a third of the idle load).
        "hw.accelerometer"                       = "no"
        "hw.accelerometer_uncalibrated"          = "no"
        "hw.gps"                                 = "no"
        "hw.gyroscope"                           = "no"
        "hw.sensors.gyroscope_uncalibrated"      = "no"
        "hw.sensors.humidity"                    = "no"
        "hw.sensors.light"                       = "no"
        "hw.sensors.magnetic_field"              = "no"
        "hw.sensors.magnetic_field_uncalibrated" = "no"
        "hw.sensors.orientation"                 = "no"
        "hw.sensors.pressure"                    = "no"
        "hw.sensors.proximity"                   = "no"
        "hw.sensors.temperature"                 = "no"
    }
    $lines = Get-Content $cfg
    foreach ($k in $desired.Keys) {
        $v = $desired[$k]
        if ($lines -match "^$([regex]::Escape($k))=") {
            $lines = $lines -replace "^$([regex]::Escape($k))=.*", "$k=$v"
        } else {
            $lines += "$k=$v"
        }
    }
    $lines | Set-Content $cfg -Encoding ASCII
    Ok "AVD config patched (1080x1180 @ 420dpi, host GPU)"
} else { Warn "config.ini not found at $cfg" }

# 4. Python host dependencies
Step "Python host dependencies"
if ($PY) {
    $pipOut = Run-Native $PY "-m pip install --user --quiet --disable-pip-version-check pystray pillow uiautomation"
    $pipExit = $LASTEXITCODE
    Run-Native $PY "-c `"import pystray, PIL, uiautomation`"" | Out-Null
    if ($LASTEXITCODE -eq 0) {
        Ok "pystray, pillow, uiautomation installed"
        Save-GbPython $PY
    } else {
        if ($pipOut) { $pipOut | Select-Object -Last 15 | ForEach-Object { Write-Host "    $_" -ForegroundColor DarkGray } }
        Write-Host ""
        Write-Host "  The Python packages did not install (pip exit code $pipExit)." -ForegroundColor Red
        Write-Host "  Without them the keyboard cannot type into Windows. Try this in a new" -ForegroundColor Red
        Write-Host "  terminal, then run Setup again:" -ForegroundColor Red
        Write-Host "    `"$PY`" -m pip install --user pystray pillow uiautomation" -ForegroundColor Yellow
        Warn "Python packages missing - continuing with the rest of setup."
    }
} else { Warn "Skipped (no Python)" }

# 5. Relay APK (prefer prebuilt; build only if missing)
Step "Relay APK"
if (-not (Test-Path $APK)) {
    Info "Prebuilt APK missing - building from source (needs Java)..."
    if (-not $env:JAVA_HOME) { Die "Cannot build APK without Java. Install Android Studio." }
    Push-Location "$ROOT\android\GboardRelay"
    Run-Native (Join-Path (Get-Location) "gradlew.bat") "assembleDebug" | Out-Null
    Pop-Location
    $built = "$ROOT\android\GboardRelay\app\build\outputs\apk\debug\app-debug.apk"
    if (Test-Path $built) { Copy-Item $built $APK -Force; Ok "APK built" }
    else { Die "APK build failed." }
} else { Ok "Prebuilt APK present" }

# 6-8. Emulator: boot, configure, provision
if ($SkipEmulator) {
    Warn "Skipping emulator boot/provisioning (-SkipEmulator)"
} else {
    Step "Booting emulator (cold, host GPU, writable-system)"
    function Get-Serial { foreach($l in (& $ADB devices)){ if($l -match '^(emulator-\d+)\s+device'){ return $matches[1] } } ; return $null }
    $serial = Get-Serial
    if (-not $serial) {
        # Hidden launch (window style 0) so the emulator's noisy log console never
        # shows; the Android display (separate Qt window) still appears.
        # -prop qemu.hw.mainkeys=1 suppresses the software navigation bar (63px at 420dpi);
        # lock task already blocks home/recents so the bar was pure wasted height.
        $emuArgs = "-avd `"$AVD_NAME`" -no-snapshot-load -no-snapshot-save " +
                   "-writable-system -no-boot-anim -no-metrics -no-audio -gpu host -memory 2048 " +
                   "-prop qemu.hw.mainkeys=1"
        # nowmpointer routes pen/touch through Qt's legacy WM_MOUSE path. Qt 6.5's
        # WM_POINTER path replays the pen's coalesced history stamped with the CURRENT
        # time, which destroys stroke timing and made glide typing pick wrong words.
        $env:QT_QPA_PLATFORM = "windows:nowmpointer"
        $wshRun = New-Object -ComObject WScript.Shell
        $wshRun.Run("`"$EMULATOR`" $emuArgs", 0, $false) | Out-Null
        Info "Waiting for boot (up to 4 min)..."
        $t=0
        do {
            Start-Sleep 5; $t+=5; $serial = Get-Serial
            $boot = ""
            if ($serial) { $boot = ((& $ADB -s $serial shell getprop sys.boot_completed 2>$null) -join "").Trim() }
        } while ($boot -ne "1" -and $t -lt 240)
        if ($boot -ne "1") { Die "Emulator did not finish booting." }
        Ok "Emulator booted ($serial)"
    } else { Ok "Emulator already running ($serial)" }

    Step "Configure Gboard + relay"
    & $ADB -s $serial reverse "tcp:$DEVICE_PORT" "tcp:$HOST_PORT" | Out-Null
    Ok "Reverse tunnel device:$DEVICE_PORT -> host:$HOST_PORT"

    Run-Native $ADB "-s $serial install -r `"$APK`"" | Out-Null
    Ok "Relay app installed"

    $imes = (& $ADB -s $serial shell ime list -a -s 2>$null) -join "`n"
    if ($imes -match "com\.google\.android\.inputmethod\.latin") {
        Run-Native $ADB "-s $serial shell ime enable $GBOARD_IME" | Out-Null
        Run-Native $ADB "-s $serial shell ime set $GBOARD_IME" | Out-Null
        Ok "Gboard set as default keyboard"
    } else {
        Warn "Gboard not found on this image. Install it in the emulator, then set it as default."
    }

    if (-not $SkipDebloat) {
        Step "Debloat (reduce background load)"
        $listFile = "$ROOT\windows\debloat_removed_packages.txt"
        if (Test-Path $listFile) {
            $pkgs = Get-Content $listFile | Where-Object { $_ -and ($_ -notmatch '^\s*#') } | ForEach-Object { $_.Trim() } | Where-Object { $_ }
            $n = 0
            foreach ($p in $pkgs) {
                $r = (Run-Native $ADB "-s $serial shell pm uninstall --user 0 $p") -join ""
                if ($r -match "Success") { $n++ }
            }
            Ok "$n packages removed (reversible with: adb shell pm install-existing <pkg>)"
            # Google Play services must be DISABLED, never 'uninstalled for user 0'. After
            # pm uninstall --user 0 the package still sits on the system image, so Gboard's
            # Play-services check reports SERVICE_UPDATING ('maybe it is updating') and its
            # client retries in a tight loop that grows for days: about 1000 retries a second,
            # flooding logcat and stalling typing. Installed-but-disabled gives SERVICE_DISABLED,
            # which Gboard accepts and stops asking. Idempotent: one adb call once it is done.
            Run-Native $ADB "-s $serial shell pm install-existing --user 0 com.google.android.gms" | Out-Null
            Run-Native $ADB "-s $serial shell pm disable-user --user 0 com.google.android.gms" | Out-Null
            Ok "Google Play services disabled (kept installed so Gboard stops retrying it)"
        } else { Warn "debloat list not found; skipping" }
    } else { Warn "Skipping debloat (-SkipDebloat)" }

    if (-not $SkipKiosk) {
        Step "Kiosk / Lock Task mode"
        $r = (Run-Native $ADB "-s $serial shell dpm set-device-owner $ADMIN_COMP") -join "`n"
        if ($r -match "Success") {
            Ok "Device Owner set - keyboard will lock to foreground (no swipe-away)"
        } elseif ($r -match "already") {
            Ok "Device Owner already set"
        } else {
            Warn "Could not set Device Owner (an account may exist on the AVD). Kiosk disabled. Detail: $r"
        }
        # Force THREE-BUTTON navigation. Hiding the navigation bar (qemu.hw.mainkeys=1)
        # stops the bar being drawn but does NOT disable gesture navigation, and with the
        # bar gone the keyboard sits directly in the swipe-up-from-bottom home strip.
        # Swiping there escaped the kiosk to the empty launcher. Lock task cannot prevent
        # it (the gesture reaches the launcher before the activity manager blocks it, and
        # Android refuses app gesture-exclusion for the home gesture). Three-button mode
        # has no such gesture, and mainkeys=1 still keeps the bar hidden.
        # 'gestural' must be disabled explicitly - enabling threebutton alone leaves both
        # overlays enabled and the winner after a reboot is not guaranteed.
        Run-Native $ADB "-s $serial shell cmd overlay enable com.android.internal.systemui.navbar.threebutton" | Out-Null
        Run-Native $ADB "-s $serial shell cmd overlay disable com.android.internal.systemui.navbar.gestural" | Out-Null
        $nm = ((Run-Native $ADB "-s $serial shell settings get secure navigation_mode") -join "").Trim()
        if ($nm -eq "0") { Ok "Navigation gestures disabled (three-button; bar stays hidden)" }
        else { Warn "navigation_mode is '$nm', expected 0 - swipe-up home gesture may still work" }
        Run-Native $ADB "-s $serial shell am force-stop com.gboardrelay" | Out-Null
        Run-Native $ADB "-s $serial shell am start -n com.gboardrelay/.MainActivity" | Out-Null
    } else { Warn "Skipping kiosk (-SkipKiosk)" }
}

# 8b. Smart GPU boost (NVIDIA only, optional). Keeps glide typing smooth by raising the
# GPU's minimum clock only while the keyboard is on screen. Needs admin once, so
# Windows shows its own permission prompt; declining just skips it. See
# setup-gpu-boost.ps1 for the measurements and what the two tasks do.
if (-not $SkipGpuBoost -and (Test-Path "C:\Windows\System32\nvidia-smi.exe")) {
    Step "Smart GPU boost (NVIDIA)"
    Info "Raises the GPU clock only while the keyboard is showing, so swipe typing stays smooth"
    Info "without holding your graphics card at full power all the time."
    Info "Windows will ask for admin permission once. Click No to skip."
    & powershell -NoProfile -ExecutionPolicy Bypass -File "$ROOT\setup-gpu-boost.ps1"
    if ($LASTEXITCODE -eq 0) { Ok "GPU boost set up" }
    else { Warn "GPU boost skipped. Run setup-gpu-boost.ps1 later to add it." }
}

# 9. Start-menu shortcuts
Step "Start-menu shortcuts"
$startDir = "$env:APPDATA\Microsoft\Windows\Start Menu\Programs\GboardIME"
New-Item -ItemType Directory -Force $startDir | Out-Null
$wsh = New-Object -ComObject WScript.Shell
function Make-Shortcut($name,$script){
    $lnk = $wsh.CreateShortcut((Join-Path $startDir $name))
    $lnk.TargetPath = "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe"
    $lnk.Arguments  = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$ROOT\$script`""
    $lnk.WorkingDirectory = $ROOT
    $ico = Join-Path $ROOT "assets\GboardIME.ico"
    if (Test-Path $ico) { $lnk.IconLocation = "$ico,0" }
    else { $lnk.IconLocation = "$env:SystemRoot\System32\shell32.dll,13" }
    $lnk.Save()
}
Make-Shortcut "Start GboardIME.lnk" "launch.ps1"
Make-Shortcut "Quit GboardIME.lnk"  "stop.ps1"
Ok "Shortcuts created in Start menu (folder: GboardIME)"

# Done
Write-Host "`nInstall complete!" -ForegroundColor Green
Write-Host @"

Next:
  - Use 'Start GboardIME' to launch, 'Quit GboardIME' to stop.
  - Click a Windows text field, then type/swipe on Gboard in the emulator.
  - To undo kiosk later: factory-reset the AVD, or have the app clear Device Owner.
"@ -ForegroundColor Green
