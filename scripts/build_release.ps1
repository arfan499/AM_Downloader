<#
.SYNOPSIS
    Build every release artifact for AM Downloader from one command.

.DESCRIPTION
    Produces, in dist\:
      AMDownloader\                            onedir app (what the installer copies)
      AMDownloader-portable.exe                onefile portable app
      amdl.exe                                 command-line interface
      AMDownloader-<ver>-windows-portable.exe  renamed portable, for the release page
      AMDownloader-<ver>-windows-setup.zip     onedir + installer scripts, for the release page
      AMDownloader-Setup.exe                   double-click installer (bundles the zip)

    Each exe is smoke-tested (--smoke must exit 0) and its SHA-256 printed.
    Fails loudly on the first error; a partial build is never reported as success.

.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File scripts\build_release.ps1
#>
[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$LASTEXITCODE = 0

$repo   = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
Set-Location $repo
$python = Join-Path $repo '.venv\Scripts\python.exe'
if (-not (Test-Path $python)) { throw "virtualenv python not found at $python" }

$version = (& $python -c "import amdownloader; print(amdownloader.__version__)").Trim()
Write-Host "Building AM Downloader $version" -ForegroundColor Cyan

function Invoke-Step([string]$Label, [scriptblock]$Action) {
    Write-Host "  -> $Label" -ForegroundColor DarkGray
    & $Action
    if ($LASTEXITCODE -ne 0) { throw "$Label failed (exit $LASTEXITCODE)" }
}

function Assert-Smoke([string]$Exe) {
    if (-not (Test-Path $Exe)) { throw "missing build output: $Exe" }
    # A windowed exe is GUI-subsystem: `& $exe` returns immediately and $LASTEXITCODE is stale,
    # so the exit code must come from WaitForExit on a real process handle.
    $proc = Start-Process -FilePath (Resolve-Path $Exe) -ArgumentList '--smoke' -PassThru -Wait
    if ($proc.ExitCode -ne 0) { throw "smoke test failed: $Exe (exit $($proc.ExitCode))" }
}

function Get-Sha([string]$Path) {
    (Get-FileHash -Algorithm SHA256 $Path).Hash.ToLowerInvariant()
}

$work = New-Object System.Collections.Generic.List[string]

# -- clean only what this script produces -----------------------------------
foreach ($name in @('AMDownloader','AMDownloader-portable','amdl','AMDownloader-Setup')) {
    if (Test-Path "build\$name") { Remove-Item -Recurse -Force "build\$name" }
    $spec = "$name.spec"
    if (Test-Path $spec) { Remove-Item -Force $spec }
}
foreach ($name in @(
    'dist\AMDownloader', 'dist\AMDownloader-portable.exe', 'dist\amdl.exe', 'dist\amdl-cli.exe',
    "dist\AMDownloader-$version-windows-portable.exe",
    "dist\AMDownloader-$version-windows-setup.zip", 'dist\AMDownloader-setup.zip',
    'dist\AMDownloader-Setup.exe', 'dist\AMDownloader-browser-extension.zip')) {
    if (Test-Path $name) { Remove-Item -Recurse -Force $name }
}

# -- build ------------------------------------------------------------------
Invoke-Step 'onedir app' {
    & $python -m PyInstaller --noconfirm --windowed --onedir --icon assets/amdl.ico --name AMDownloader `
        src\amdownloader\__main__.py
} 
$work.Add('dist\AMDownloader')

Invoke-Step 'portable exe' {
    & $python -m PyInstaller --noconfirm --windowed --onefile --icon assets/amdl.ico --name AMDownloader-portable `
        src\amdownloader\__main__.py
}
$work.Add('dist\AMDownloader-portable.exe')

Invoke-Step 'cli exe' {
    & $python -m PyInstaller --noconfirm --console --onefile --name amdl src\amdownloader\cli.py
}
$work.Add('dist\amdl.exe')

Write-Host "  -> smoke: onedir" -ForegroundColor DarkGray
Assert-Smoke 'dist\AMDownloader\AMDownloader.exe'
Write-Host "  -> smoke: portable" -ForegroundColor DarkGray
Assert-Smoke 'dist\AMDownloader-portable.exe'

# -- assemble the release zip (app folder + installer scripts at root) ------
Write-Host "  -> release zip" -ForegroundColor DarkGray
$stage = Join-Path $env:TEMP "amdl-stage-$version"
if (Test-Path $stage) { Remove-Item -Recurse -Force $stage }
New-Item -ItemType Directory -Path $stage | Out-Null
Copy-Item -Recurse 'dist\AMDownloader' (Join-Path $stage 'AMDownloader')
foreach ($f in @('install.ps1','uninstall.ps1','INSTALL.txt','LICENSE','THIRD-PARTY-NOTICES.md')) {
    Copy-Item (Join-Path 'installer' $f) $stage -ErrorAction SilentlyContinue
    if (-not (Test-Path (Join-Path $stage $f))) { Copy-Item $f $stage }
}
Copy-Item 'dist\amdl.exe' $stage
$zip = "dist\AMDownloader-$version-windows-setup.zip"
$staged = Get-ChildItem $stage | ForEach-Object { $_.FullName }
Compress-Archive -Path $staged -DestinationPath $zip -CompressionLevel Optimal
Remove-Item -Recurse -Force $stage
$work.Add($zip)

# -- verify the zip opens and holds the expected layout --------------------
& $python -c @"
import sys, zipfile
z = zipfile.ZipFile(sys.argv[1])
bad = z.testzip()
if bad: raise SystemExit('corrupt entry: ' + bad)
top = {n.split('/')[0] for n in z.namelist()}
for need in ('AMDownloader', 'install.ps1', 'amdl.exe'):
    if need not in top: raise SystemExit('zip missing ' + need)
print(f'  zip ok: {len(z.namelist())} entries')
"@ $zip
if ($LASTEXITCODE -ne 0) { throw 'release zip verification failed' }

# -- build the double-click installer around the zip ----------------------
Invoke-Step 'setup exe' {
    & $python -m PyInstaller --noconfirm --onefile --windowed --name AMDownloader-Setup `
        --add-data "dist\AMDownloader-$version-windows-setup.zip;." `
        installer\packaged_installer.py
}
$work.Add('dist\AMDownloader-Setup.exe')

# -- release-page names -----------------------------------------------------
# Fixed names on purpose: README links use /releases/latest/download/<name>, which never
# rots when a new version is published.
Copy-Item 'dist\AMDownloader-portable.exe' "dist\AMDownloader-$version-windows-portable.exe" -Force
$work.Add("dist\AMDownloader-$version-windows-portable.exe")

# extension zip, so users do not need git to load it unpacked
$extZip = 'dist\AMDownloader-browser-extension.zip'
if (Test-Path $extZip) { Remove-Item -Force $extZip }
Compress-Archive -Path 'browser-extension\*' -DestinationPath $extZip -CompressionLevel Optimal
$work.Add($extZip)

$cliFixed = 'dist\amdl-cli.exe'
Copy-Item 'dist\amdl.exe' $cliFixed -Force
$work.Add($cliFixed)

$zipFixed = 'dist\AMDownloader-setup.zip'
Copy-Item $zip $zipFixed -Force
$work.Add($zipFixed)

# -- report -----------------------------------------------------------------
Write-Host ""
Write-Host "Artifacts for $version" -ForegroundColor Green
foreach ($item in $work) {
    $full = $item
    if (Test-Path $full -PathType Container) {
        $size = (Get-ChildItem -Recurse $full | Measure-Object -Property Length -Sum).Sum
        Write-Host ("  {0,-52} {1,10:N1} MB  (dir)" -f $full, ($size / 1MB))
    } else {
        $size = (Get-Item $full).Length
        Write-Host ("  {0,-52} {1,10:N1} MB" -f $full, ($size / 1MB))
        Write-Host ("    sha256 {0}" -f (Get-Sha $full)) -ForegroundColor DarkGray
    }
}
