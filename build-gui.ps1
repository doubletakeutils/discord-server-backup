<#
.SYNOPSIS
    Builds the redistributable Windows GUI executable with PyInstaller.

.DESCRIPTION
    Produces dist\DiscordServerBackupTool.exe: one file, no console window, custom
    icon and version resource. Whoever you send it to does not need Python.

    Bundled inside the exe: viewer.html (the offline viewer) and assets\app.ico.

.PARAMETER Name
    Base name of the executable. Default: DiscordServerBackupTool

.PARAMETER OneDir
    Produce a folder instead of a single file. Starts faster, easier to inspect.

.PARAMETER Console
    Keep a console window (useful when troubleshooting a crash on a friend's PC).

.PARAMETER Zip
    Also produce dist\<Name>-win64.zip with a short READ-ME-FIRST.txt.

.PARAMETER SkipIcon
    Do not regenerate assets\app.ico.

.EXAMPLE
    .\build-gui.ps1

.EXAMPLE
    .\build-gui.ps1 -OneDir -Zip
#>
[CmdletBinding()]
param(
    [string]$Name = "DiscordServerBackupTool",
    [switch]$OneDir,
    [switch]$Console,
    [switch]$NoClean,
    [switch]$Zip,
    [switch]$SkipIcon
)

$ErrorActionPreference = "Stop"
Set-Location -Path $PSScriptRoot

function Write-Step([string]$text) { Write-Host "==> $text" -ForegroundColor Cyan }
function Stop-Build([string]$text) { Write-Host "ERROR: $text" -ForegroundColor Red; exit 1 }

Write-Step "Checking Python"
if (-not (Get-Command python -ErrorAction SilentlyContinue)) {
    Stop-Build "python was not found on PATH. Install Python 3.10+ and tick 'Add python.exe to PATH'."
}
$pyVersion = & python -c "import sys; print('.'.join(map(str, sys.version_info[:3])))"
Write-Host "    python $pyVersion"

Write-Step "Checking PyInstaller"
& python -c "import PyInstaller" 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host "    installing pyinstaller (one time)…"
    & python -m pip install --quiet --upgrade pyinstaller
    if ($LASTEXITCODE -ne 0) { Stop-Build "could not install pyinstaller." }
}
Write-Host ("    pyinstaller " + (& python -c "import PyInstaller; print(PyInstaller.__version__)"))

Write-Step "Checking runtime dependencies"
& python -c "import discord, aiohttp" 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host "    installing requirements…"
    & python -m pip install --quiet -r requirements.txt
    if ($LASTEXITCODE -ne 0) { Stop-Build "could not install requirements.txt." }
}
Write-Host "    discord.py + aiohttp present"

Write-Step "Checking the CLI modules"
foreach ($module in @("backup.py", "restore.py", "viewer.html")) {
    if (-not (Test-Path $module)) {
        Stop-Build "$module is missing from $PSScriptRoot - the GUI imports the CLI parsers, so the build would produce an exe that cannot start."
    }
}
Write-Host "    backup.py, restore.py, viewer.html present"

if (-not $SkipIcon) {
    if (Test-Path "assets\app.ico") {
        Write-Host "    icon: assets\app.ico"
    }
    else {
        Write-Step "Generating the application icon"
        & python "assets\make_icon.py"
        if ($LASTEXITCODE -ne 0) { Stop-Build "icon generation failed." }
    }
}

$version = (& python -c "import dbk; print(dbk.__version__)").Trim()
Write-Step "Preparing the version resource ($version)"
$buildDir = Join-Path $PSScriptRoot "build"
New-Item -ItemType Directory -Force -Path $buildDir | Out-Null
$versionFile = Join-Path $buildDir "version_info.txt"

$parts = @($version.Split(".") + @("0", "0", "0"))
$template = @'
VSVersionInfo(
  ffi=FixedFileInfo(
    filevers=(__V1__,__V2__,__V3__,0),
    prodvers=(__V1__,__V2__,__V3__,0),
    mask=0x3f, flags=0x0, OS=0x40004, fileType=0x1, subtype=0x0, date=(0,0)
  ),
  kids=[
    StringFileInfo([StringTable('040904B0', [
      StringStruct('CompanyName', 'dbk contributors'),
      StringStruct('FileDescription', 'Discord Server Backup Tool'),
      StringStruct('FileVersion', '__VERSION__'),
      StringStruct('InternalName', '__NAME__'),
      StringStruct('OriginalFilename', '__NAME__.exe'),
      StringStruct('ProductName', 'Discord Server Backup Tool'),
      StringStruct('ProductVersion', '__VERSION__'),
      StringStruct('LegalCopyright', 'MIT License - see LICENSE file')
    ])]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])
  ]
)
'@
$content = $template.Replace("__VERSION__", $version).Replace("__NAME__", $Name).
    Replace("__V1__", $parts[0]).Replace("__V2__", $parts[1]).Replace("__V3__", $parts[2])
Set-Content -Path $versionFile -Value $content -Encoding ASCII
Write-Host "    $versionFile"

Write-Step "Running PyInstaller"
$pyArgs = @(
    "--noconfirm",
    "--name", $Name,
    "--paths", ".",
    "--add-data", "viewer.html;.",
    "--add-data", "assets;assets",
    "--version-file", $versionFile,
    "--hidden-import", "backup",
    "--hidden-import", "restore",
    "--hidden-import", "compare",
    "--hidden-import", "wipe",
    "--hidden-import", "verify",
    "--hidden-import", "encrypt",
    "--hidden-import", "schedule",
    "--exclude-module", "pytest",
    "gui.py"
)
if (-not $NoClean) { $pyArgs += "--clean" }
if ($OneDir) { $pyArgs += "--onedir" } else { $pyArgs += "--onefile" }
if ($Console) { $pyArgs += "--console" } else { $pyArgs += "--windowed" }
if (Test-Path "assets\app.ico") { $pyArgs += @("--icon", "assets\app.ico") }

& python -m PyInstaller @pyArgs
if ($LASTEXITCODE -ne 0) { Stop-Build "PyInstaller failed - see the output above." }

$artifact = if ($OneDir) { Join-Path $PSScriptRoot "dist\$Name" } else { Join-Path $PSScriptRoot "dist\$Name.exe" }
if (-not (Test-Path $artifact)) { Stop-Build "the build finished but $artifact is missing." }

if ($OneDir) {
    $bytes = (Get-ChildItem -Recurse -File $artifact | Measure-Object -Sum Length).Sum
}
else {
    $bytes = (Get-Item $artifact).Length
}

Write-Host ""
Write-Host "Build complete" -ForegroundColor Green
Write-Host ("  {0}" -f $artifact)
Write-Host ("  {0:N1} MB, version {1}" -f ($bytes / 1MB), $version)

if ($Zip) {
    Write-Step "Packaging for sharing"
    $readme = Join-Path $PSScriptRoot "dist\READ-ME-FIRST.txt"
    @"
Discord Server Backup Tool $version
===================================

1. Double-click $Name.exe
2. Settings tab: paste your own bot token (Discord Developer Portal -> your app -> Bot -> Reset Token).
   Enable MESSAGE CONTENT, SERVER MEMBERS and PRESENCE there, and invite the bot with Administrator.
3. Back up tab: paste the server ID, pick a folder, Start backup.
4. Restore tab: pick the backup and the empty target server, then type the server name to confirm.

Your token is stored encrypted for your Windows user only. Backups contain the full
content of a server - treat the folder as private and do not pass it on.
"@ | Set-Content -Path $readme -Encoding UTF8

    $zipPath = Join-Path $PSScriptRoot "dist\$Name-win64.zip"
    if (Test-Path $zipPath) { Remove-Item $zipPath -Force }
    Compress-Archive -Path $artifact, $readme -DestinationPath $zipPath -CompressionLevel Optimal
    Write-Host ("  {0} ({1:N1} MB)" -f $zipPath, ((Get-Item $zipPath).Length / 1MB))
}
