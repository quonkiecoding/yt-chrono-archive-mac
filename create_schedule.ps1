# Registers a weekly, per-user Scheduled Task (no administrator rights) that runs ONLY the read-only check
#     yt_chrono_archive.py sync --pending-exit-code
# and shows a balloon notification when it finds something to add or move (exit code 5).
# It never changes anything on YouTube: this script contains no command that does.
#
#   .\create_schedule.ps1                         weekly, Monday 09:00
#   .\create_schedule.ps1 -Day Sunday -Time 20:30
#   .\create_schedule.ps1 -Remove                 delete the task again
param(
    [ValidateSet('Monday','Tuesday','Wednesday','Thursday','Friday','Saturday','Sunday')][string]$Day = 'Monday',
    [string]$Time = '09:00',
    [switch]$Remove,
    [switch]$Run          # used by the task itself: run the check and notify
)
$ErrorActionPreference = 'Stop'
$root   = Split-Path -Parent $MyInvocation.MyCommand.Path
$script = Join-Path $root 'yt_chrono_archive.py'
$task   = 'YT Chrono Archive weekly check'

function Find-Python {
    $venv = Join-Path $root 'venv\Scripts\python.exe'
    if (Test-Path $venv) { return $venv }
    $cmd = Get-Command python.exe -ErrorAction SilentlyContinue
    if (-not $cmd) { throw 'python.exe was not found (looked in venv\Scripts and on PATH).' }
    return $cmd.Source
}

if ($Run) {
    # --- what the scheduled task runs: the read-only check, then a notification if there is something to do ---
    $py  = Find-Python
    $log = Join-Path $root 'data\logs'
    New-Item -ItemType Directory -Force -Path $log | Out-Null
    $out = & $py $script sync --pending-exit-code --no-browser 2>&1
    $code = $LASTEXITCODE
    Add-Content -Path (Join-Path $log 'scheduled_check.log') -Value ("{0}  exit code {1}" -f (Get-Date -Format s), $code)
    if ($code -eq 5) {
        Add-Type -AssemblyName System.Windows.Forms
        Add-Type -AssemblyName System.Drawing
        $n = New-Object System.Windows.Forms.NotifyIcon
        $ico = Join-Path $root 'assets\app_icon.ico'
        if (Test-Path $ico) { $n.Icon = New-Object System.Drawing.Icon($ico) } else { $n.Icon = [System.Drawing.SystemIcons]::Information }
        $n.BalloonTipTitle = 'YT Chrono Archive'
        $n.BalloonTipText  = 'New or misplaced videos were found. Open the app to review the plan.'
        $n.Visible = $true
        $n.ShowBalloonTip(15000)
        Start-Sleep -Seconds 16
        $n.Dispose()
    }
    exit $code
}

if ($Remove) {
    Unregister-ScheduledTask -TaskName $task -Confirm:$false -ErrorAction SilentlyContinue
    Write-Host "Removed the scheduled task '$task' (if it existed)."
    exit 0
}

if (-not (Test-Path $script)) { throw "yt_chrono_archive.py was not found next to this script ($root)." }
[void](Find-Python)                                   # fail early if there is no Python
$at = [datetime]::ParseExact($Time, 'HH:mm', [Globalization.CultureInfo]::InvariantCulture)
$me = Join-Path $root 'create_schedule.ps1'
$arg = '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "' + $me + '" -Run'
$action    = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument $arg -WorkingDirectory $root
$trigger   = New-ScheduledTaskTrigger -Weekly -DaysOfWeek $Day -At $at
$settings  = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 2)
$principal = New-ScheduledTaskPrincipal -UserId ([Security.Principal.WindowsIdentity]::GetCurrent().Name) -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName $task -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Force | Out-Null
Write-Host "Scheduled: every $Day at $Time, for this user only. It runs the read-only check and shows a notification when"
Write-Host "something needs adding or moving. If the Google sign-in has expired it does nothing but log it (open the app and sign in)."
Write-Host "Remove it with:  .\create_schedule.ps1 -Remove"
