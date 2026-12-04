<#
.SYNOPSIS
    Uninstalls AM Downloader for the current user.

.DESCRIPTION
    Removes the Start Menu and Desktop shortcuts, the "Apps & features" entry, and the install
    folder. Your settings in %LOCALAPPDATA%\AMDownloader are kept unless -RemoveSettings is given;
    downloaded files are never touched.

.PARAMETER RemoveSettings
    Also delete %LOCALAPPDATA%\AMDownloader (window size, default folder, connection count).

.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File uninstall.ps1
#>
[CmdletBinding()]
param(
    [switch] $RemoveSettings
)

$ErrorActionPreference = 'Continue'

$AppName    = 'AM Downloader'
$installDir = Join-Path $env:LOCALAPPDATA 'Programs\AMDownloader'
$startLink  = Join-Path (Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs') "$AppName.lnk"
$deskLink   = Join-Path ([Environment]::GetFolderPath('Desktop')) "$AppName.lnk"
$uninstallKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\AMDownloader'

Write-Host "Uninstalling $AppName"

foreach ($link in @($startLink, $deskLink)) {
    if (Test-Path $link) { Remove-Item $link -Force; Write-Host "  removed $link" }
}

if (Test-Path $uninstallKey) {
    Remove-Item $uninstallKey -Recurse -Force
    Write-Host "  removed Apps & features entry"
}

if (Test-Path $installDir) {
    Remove-Item $installDir -Recurse -Force
    Write-Host "  removed $installDir"
}

if ($RemoveSettings) {
    $settings = Join-Path $env:LOCALAPPDATA 'AMDownloader'
    if (Test-Path $settings) { Remove-Item $settings -Recurse -Force; Write-Host "  removed $settings" }
} else {
    Write-Host "  kept settings in $env:LOCALAPPDATA\AMDownloader (use -RemoveSettings to delete)"
}

Write-Host "$AppName uninstalled."
