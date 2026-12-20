# Creates "YT Chrono Archive" shortcuts (Desktop + Start Menu) that use the Chrono Archive icon.
# Target: the project's venv pythonw.exe + the GUI script.
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$ico  = Join-Path $root 'assets\app_icon.ico'
$gui  = Join-Path $root 'yt_chrono_archive_gui.py'

$pyw = Join-Path $root 'venv\Scripts\pythonw.exe'
if (-not (Test-Path $pyw)) {
    $cmd = Get-Command pythonw.exe -ErrorAction SilentlyContinue
    if (-not $cmd) { throw 'pythonw.exe was not found (looked in venv\Scripts and on PATH).' }
    $pyw = $cmd.Source
}
$target = $pyw; $arguments = '"' + $gui + '"'; $work = $root; $iconLoc = "$ico,0"

$shell = New-Object -ComObject WScript.Shell
$places = @(
    [Environment]::GetFolderPath('Desktop'),
    (Join-Path ([Environment]::GetFolderPath('Programs')) '')
)
foreach ($dir in $places) {
    $lnk = $shell.CreateShortcut((Join-Path $dir 'YT Chrono Archive.lnk'))
    $lnk.TargetPath       = $target
    $lnk.Arguments        = $arguments
    $lnk.WorkingDirectory = $work
    $lnk.IconLocation     = $iconLoc
    $lnk.Description      = 'YT Chrono Archive'
    $lnk.Save()
    Write-Host "Created: $($lnk.FullName)"
}
