<#
.SYNOPSIS
    Installs AM Downloader for the current user (no administrator rights needed).

.DESCRIPTION
    Copies the built application into %LOCALAPPDATA%\Programs\AMDownloader, creates Start Menu
    and Desktop shortcuts, and registers an entry in Windows "Apps & features" so the app can be
    uninstalled normally.

.PARAMETER Source
    Folder containing the built app (the PyInstaller --onedir output). Defaults to ..\dist\AMDownloader
    relative to this script.

.PARAMETER NoDesktopShortcut
    Skip the Desktop shortcut.

.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File installer\install.ps1
#>
[CmdletBinding()]
param(
    [string] $Source,
    [switch] $NoDesktopShortcut
)

$ErrorActionPreference = 'Stop'

$AppName    = 'AM Downloader'
$Version    = '0.5.0'
$Publisher  = 'Arfan Mahmood'
$ExeName    = 'AMDownloader.exe'

$here       = Split-Path -Parent $MyInvocation.MyCommand.Path
$repoRoot   = Split-Path -Parent $here
if (-not $Source) {
    # Accept either layout: a repo checkout (dist\AMDownloader) or the release zip, where the
    # app folder sits next to this script.
    $candidates = @(
        (Join-Path $repoRoot 'dist\AMDownloader'),
        (Join-Path $here 'AMDownloader')
    )
    foreach ($candidate in $candidates) {
        if (Test-Path (Join-Path $candidate $ExeName)) { $Source = $candidate; break }
    }
    if (-not $Source) { $Source = $candidates[0] }
}

if (-not (Test-Path (Join-Path $Source $ExeName))) {
    throw "Build not found: '$Source\$ExeName'. Run: pyinstaller --noconfirm --clean --windowed --name AMDownloader --onedir src\amdownloader\__main__.py"
}

$installDir = Join-Path $env:LOCALAPPDATA "Programs\AMDownloader"
$exePath    = Join-Path $installDir $ExeName

Write-Host "Installing $AppName $Version"
Write-Host "  from : $Source"
Write-Host "  to   : $installDir"

# 1. Copy the application. Remove an existing install first so stale files cannot linger.
if (Test-Path $installDir) {
    Write-Host "  removing previous install"
    Remove-Item $installDir -Recurse -Force
}
New-Item -ItemType Directory -Force -Path $installDir | Out-Null
Copy-Item -Path (Join-Path $Source '*') -Destination $installDir -Recurse -Force

# The uninstaller lives inside the install folder so it survives a moved repo.
$uninstaller = Join-Path $here 'uninstall.ps1'
if (Test-Path $uninstaller) {
    Copy-Item $uninstaller (Join-Path $installDir 'uninstall.ps1') -Force
}

# Ship the command-line build alongside the GUI when it is part of the download, so agents
# and scripts can call it from the same folder (no PATH edit, no admin).
$cliCandidate = Join-Path (Split-Path -Parent $Source) 'amdl.exe'
if (Test-Path $cliCandidate) {
    Copy-Item $cliCandidate (Join-Path $installDir 'amdl.exe') -Force
    Write-Host "  cli: $installDir\amdl.exe"
}

# 2. Shortcuts.
$shell = New-Object -ComObject WScript.Shell

function New-AppShortcut {
    param([string] $LinkPath)
    $dir = Split-Path -Parent $LinkPath
    if (-not (Test-Path $dir)) { New-Item -ItemType Directory -Force -Path $dir | Out-Null }
    $link = $shell.CreateShortcut($LinkPath)
    $link.TargetPath       = $exePath
    $link.WorkingDirectory = $installDir
    $link.IconLocation     = "$exePath,0"
    $link.Description      = "$AppName - open-source download manager"
    $link.Save()
}

$startMenu = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs'
$startLink = Join-Path $startMenu "$AppName.lnk"
New-AppShortcut -LinkPath $startLink
Write-Host "  shortcut: $startLink"

if (-not $NoDesktopShortcut) {
    $desktop = [Environment]::GetFolderPath('Desktop')
    $deskLink = Join-Path $desktop "$AppName.lnk"
    New-AppShortcut -LinkPath $deskLink
    Write-Host "  shortcut: $deskLink"
}

# 3. Register in "Apps & features" (per HKCU, so no admin needed).
$uninstallKey = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\AMDownloader"
New-Item -Path $uninstallKey -Force | Out-Null
$uninstallCmd = "powershell -NoProfile -ExecutionPolicy Bypass -File `"$installDir\uninstall.ps1`""
$sizeKb = [math]::Round((Get-ChildItem $installDir -Recurse -File | Measure-Object Length -Sum).Sum / 1KB)

Set-ItemProperty -Path $uninstallKey -Name 'DisplayName'     -Value $AppName
Set-ItemProperty -Path $uninstallKey -Name 'DisplayVersion'  -Value $Version
Set-ItemProperty -Path $uninstallKey -Name 'Publisher'       -Value $Publisher
Set-ItemProperty -Path $uninstallKey -Name 'InstallLocation' -Value $installDir
Set-ItemProperty -Path $uninstallKey -Name 'DisplayIcon'     -Value "$exePath,0"
Set-ItemProperty -Path $uninstallKey -Name 'UninstallString' -Value $uninstallCmd
Set-ItemProperty -Path $uninstallKey -Name 'QuietUninstallString' -Value $uninstallCmd
Set-ItemProperty -Path $uninstallKey -Name 'EstimatedSize'   -Value $sizeKb -Type DWord
Set-ItemProperty -Path $uninstallKey -Name 'NoModify'        -Value 1 -Type DWord
Set-ItemProperty -Path $uninstallKey -Name 'NoRepair'        -Value 1 -Type DWord

Write-Host ""
Write-Host "$AppName $Version installed."
Write-Host "  launch      : Start Menu > $AppName, or: `"$exePath`""
Write-Host "  uninstall   : Settings > Apps > Installed apps > $AppName"
Write-Host "  settings    : $env:LOCALAPPDATA\AMDownloader\config.json"

