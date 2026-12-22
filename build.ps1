$ErrorActionPreference = "Stop"
$env:PYTHONDONTWRITEBYTECODE = "1"

$RepoDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$ReleaseDir = Join-Path $RepoDir "release"
$OutExe = Join-Path $ReleaseDir "ytdl.exe"
$TmpDir = Join-Path $env:TEMP ("ytdl_build_" + [guid]::NewGuid().ToString("N").Substring(0, 8))

try {
    New-Item -ItemType Directory -Path $TmpDir -Force | Out-Null
    $IcoPath = Join-Path $TmpDir "ytdl.ico"

    python -B -c "import sys; sys.path.insert(0, r'$RepoDir'); import ytdl; ytdl.create_app_icon_image(256).save(r'$IcoPath', format='ICO', sizes=[(16,16),(32,32),(48,48),(64,64),(256,256)])"
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to generate icon."
    }

    pyinstaller `
        --onefile `
        --noconsole `
        --name "ytdl" `
        --icon "$IcoPath" `
        --exclude-module numpy `
        --exclude-module PIL.ImageFilter `
        --exclude-module PIL.SpiderImagePlugin `
        --distpath "$TmpDir\dist" `
        --workpath "$TmpDir\build" `
        --specpath "$TmpDir" `
        "$RepoDir\ytdl.py"

    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller failed with exit code $LASTEXITCODE."
    }

    New-Item -ItemType Directory -Path $ReleaseDir -Force | Out-Null
    Copy-Item -LiteralPath (Join-Path $TmpDir "dist\ytdl.exe") -Destination $OutExe -Force

    $SizeMb = (Get-Item -LiteralPath $OutExe).Length / 1MB
    Write-Host ("Built {0} ({1:N2} MB)" -f $OutExe, $SizeMb)
}
finally {
    if (Test-Path -LiteralPath $TmpDir) {
        Remove-Item -LiteralPath $TmpDir -Recurse -Force
    }
}
