[CmdletBinding()]
param(
    [string]$OutputDirectory = 'dist'
)

$ErrorActionPreference = 'Stop'
$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$distRoot = [System.IO.Path]::GetFullPath((Join-Path $repoRoot $OutputDirectory))
New-Item -ItemType Directory -Path $distRoot -Force | Out-Null

$versionLine = Get-Content -LiteralPath (Join-Path $repoRoot 'tanker_watch\__init__.py') |
    Where-Object { $_ -match '^__version__\s*=\s*"([^"]+)"' } |
    Select-Object -First 1
if (-not $versionLine -or $versionLine -notmatch '^__version__\s*=\s*"([^"]+)"') {
    throw 'Не удалось определить версию Tanker Watch.'
}
$version = $Matches[1]
$outputPath = Join-Path $distRoot "TankerWatch_Setup_v$version.exe"
$temporaryRoot = [System.IO.Path]::GetFullPath([System.IO.Path]::GetTempPath())
$buildRoot = Join-Path $temporaryRoot ('TankerWatch-build-' + [guid]::NewGuid().ToString('N'))
$payloadRoot = Join-Path $buildRoot 'payload'
$iexpressRoot = Join-Path $buildRoot 'iexpress'
$temporaryOutputPath = Join-Path $buildRoot "TankerWatch_Setup_v$version.exe"

New-Item -ItemType Directory -Path $payloadRoot -Force | Out-Null
New-Item -ItemType Directory -Path $iexpressRoot -Force | Out-Null

try {
    $requiredFiles = @(
        '.env',
        'requirements.txt',
        'requirements-portable.txt',
        'pyproject.toml',
        'README.md',
        'yolov8s-worldv2.pt',
        'weights\clip\ViT-B-32.pt',
        'data\subscribers.sqlite3',
        'data\roi_polygon.json',
        'data\dashboard_access_token.txt',
        'downloads\python-3.12.10-amd64.exe'
    )
    foreach ($relativePath in $requiredFiles) {
        $source = Join-Path $repoRoot $relativePath
        if (-not (Test-Path -LiteralPath $source -PathType Leaf)) {
            throw "Не найден обязательный файл: $relativePath"
        }
    }

    Copy-Item -LiteralPath (Join-Path $repoRoot 'tanker_watch') -Destination $payloadRoot -Recurse
    Copy-Item -LiteralPath (Join-Path $repoRoot 'scripts') -Destination $payloadRoot -Recurse
    foreach ($relativePath in @('.env', '.env.example', 'requirements.txt', 'requirements-portable.txt', 'pyproject.toml', 'README.md', 'yolov8s-worldv2.pt')) {
        Copy-Item -LiteralPath (Join-Path $repoRoot $relativePath) -Destination (Join-Path $payloadRoot $relativePath)
    }

    New-Item -ItemType Directory -Path (Join-Path $payloadRoot 'weights\clip') -Force | Out-Null
    Copy-Item `
        -LiteralPath (Join-Path $repoRoot 'weights\clip\ViT-B-32.pt') `
        -Destination (Join-Path $payloadRoot 'weights\clip\ViT-B-32.pt')

    New-Item -ItemType Directory -Path (Join-Path $payloadRoot 'data') -Force | Out-Null
    foreach ($name in @('roi_polygon.json', 'dashboard_access_token.txt')) {
        Copy-Item `
            -LiteralPath (Join-Path $repoRoot "data\$name") `
            -Destination (Join-Path $payloadRoot "data\$name")
    }

    $python = Join-Path $repoRoot '.venv\Scripts\python.exe'
    if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
        throw 'Для безопасной копии базы требуется локальное окружение .venv.'
    }
    $databaseSource = Join-Path $repoRoot 'data\subscribers.sqlite3'
    $databaseTarget = Join-Path $payloadRoot 'data\subscribers.sqlite3'
    $backupCode = @'
import sqlite3
import sys
source = sqlite3.connect(sys.argv[1])
target = sqlite3.connect(sys.argv[2])
try:
    source.backup(target)
finally:
    target.close()
    source.close()
'@
    & $python -c $backupCode $databaseSource $databaseTarget
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $databaseTarget)) {
        throw 'Не удалось создать безопасную копию базы пользователей.'
    }

    $vendorRoot = Join-Path $payloadRoot 'vendor'
    New-Item -ItemType Directory -Path $vendorRoot -Force | Out-Null
    Copy-Item `
        -LiteralPath (Join-Path $repoRoot 'downloads\python-3.12.10-amd64.exe') `
        -Destination (Join-Path $vendorRoot 'python-3.12.10-amd64.exe')

    Copy-Item `
        -LiteralPath (Join-Path $repoRoot '.venv\Lib\site-packages\clip') `
        -Destination $vendorRoot `
        -Recurse
    if (-not (Test-Path -LiteralPath (Join-Path $vendorRoot 'clip\__init__.py') -PathType Leaf)) {
        throw 'Не удалось добавить переносимый CLIP-классификатор.'
    }

    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $payloadZip = Join-Path $iexpressRoot 'payload.zip'
    [System.IO.Compression.ZipFile]::CreateFromDirectory(
        $payloadRoot,
        $payloadZip,
        [System.IO.Compression.CompressionLevel]::Optimal,
        $false
    )
    Copy-Item `
        -LiteralPath (Join-Path $repoRoot 'scripts\install_portable.ps1') `
        -Destination (Join-Path $iexpressRoot 'install_portable.ps1')

    $sfxConfigPath = Join-Path $buildRoot 'sfx-config.txt'
    $sfxConfig = @"
;The comment below contains SFX script commands

Path=TankerWatchSetup
TempMode
Silent=0
Overwrite=1
RequestAdministrative
Title=Tanker Watch Setup v$version
Setup=powershell.exe -NoProfile -ExecutionPolicy Bypass -File install_portable.ps1
"@
    [System.IO.File]::WriteAllText($sfxConfigPath, $sfxConfig, [System.Text.Encoding]::ASCII)

    $rar = 'C:\Program Files\WinRAR\Rar.exe'
    $sfxModule = 'C:\Program Files\WinRAR\Default.SFX'
    if (-not (Test-Path -LiteralPath $rar -PathType Leaf) -or
        -not (Test-Path -LiteralPath $sfxModule -PathType Leaf)) {
        throw 'Для сборки установщика на исходном компьютере требуется WinRAR с Default.SFX.'
    }
    Push-Location $iexpressRoot
    try {
        & $rar a -idq -m0 -ep1 '-sfxDefault.SFX' ("-z$sfxConfigPath") $temporaryOutputPath install_portable.ps1 payload.zip
        $rarExitCode = $LASTEXITCODE
    } finally {
        Pop-Location
    }
    if (-not (Test-Path -LiteralPath $temporaryOutputPath -PathType Leaf)) {
        throw "WinRAR не смог создать установщик (код $rarExitCode)."
    }

    if (Test-Path -LiteralPath $outputPath) {
        Remove-Item -LiteralPath $outputPath -Force
    }
    Move-Item -LiteralPath $temporaryOutputPath -Destination $outputPath

    $artifact = Get-Item -LiteralPath $outputPath
    $hash = Get-FileHash -LiteralPath $outputPath -Algorithm SHA256
    Write-Output "Создано: $($artifact.FullName)"
    Write-Output ('Размер: {0:N1} МБ' -f ($artifact.Length / 1MB))
    Write-Output "SHA256: $($hash.Hash)"
} finally {
    $fullBuildRoot = [System.IO.Path]::GetFullPath($buildRoot)
    $expectedPrefix = $temporaryRoot.TrimEnd('\') + '\'
    if ($fullBuildRoot.StartsWith($expectedPrefix, [System.StringComparison]::OrdinalIgnoreCase) -and
        (Test-Path -LiteralPath $fullBuildRoot)) {
        Remove-Item -LiteralPath $fullBuildRoot -Recurse -Force
    }
}
