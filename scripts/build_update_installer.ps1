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
$outputPath = Join-Path $distRoot "TankerWatch_Update_v$version.exe"
$temporaryRoot = [System.IO.Path]::GetFullPath([System.IO.Path]::GetTempPath())
$buildRoot = Join-Path $temporaryRoot ('TankerWatch-update-build-' + [guid]::NewGuid().ToString('N'))
$payloadRoot = Join-Path $buildRoot 'payload'
$sfxRoot = Join-Path $buildRoot 'sfx'
$temporaryOutputPath = Join-Path $buildRoot "TankerWatch_Update_v$version.exe"
New-Item -ItemType Directory -Path $payloadRoot -Force | Out-Null
New-Item -ItemType Directory -Path $sfxRoot -Force | Out-Null

try {
    foreach ($name in @('tanker_watch', 'scripts')) {
        Copy-Item -LiteralPath (Join-Path $repoRoot $name) -Destination $payloadRoot -Recurse
    }
    foreach ($name in @('.env.example', 'requirements.txt', 'requirements-portable.txt', 'pyproject.toml', 'README.md')) {
        Copy-Item -LiteralPath (Join-Path $repoRoot $name) -Destination (Join-Path $payloadRoot $name)
    }
    Get-ChildItem -LiteralPath $payloadRoot -Directory -Filter '__pycache__' -Recurse |
        Remove-Item -Recurse -Force

    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $payloadZip = Join-Path $sfxRoot 'payload.zip'
    [System.IO.Compression.ZipFile]::CreateFromDirectory(
        $payloadRoot,
        $payloadZip,
        [System.IO.Compression.CompressionLevel]::Optimal,
        $false
    )
    $payloadHash = (Get-FileHash -LiteralPath $payloadZip -Algorithm SHA256).Hash
    $updateScript = [System.IO.File]::ReadAllText((Join-Path $repoRoot 'scripts\update_portable.ps1'))
    $updateScript = $updateScript.Replace('__TARGET_VERSION__', $version).Replace(
        '__PAYLOAD_SHA256__',
        $payloadHash
    )
    [System.IO.File]::WriteAllText(
        (Join-Path $sfxRoot 'update_portable.ps1'),
        $updateScript,
        [System.Text.UTF8Encoding]::new($true)
    )

    $sfxConfigPath = Join-Path $buildRoot 'sfx-config.txt'
    $sfxConfig = @"
;The comment below contains SFX script commands

Path=TankerWatchUpdate
TempMode
Silent=0
Overwrite=1
RequestAdministrative
Title=Tanker Watch Update v$version
Setup=powershell.exe -NoProfile -ExecutionPolicy Bypass -File update_portable.ps1
"@
    [System.IO.File]::WriteAllText($sfxConfigPath, $sfxConfig, [System.Text.Encoding]::ASCII)

    $rar = 'C:\Program Files\WinRAR\Rar.exe'
    $sfxModule = 'C:\Program Files\WinRAR\Default.SFX'
    if (-not (Test-Path -LiteralPath $rar -PathType Leaf) -or
        -not (Test-Path -LiteralPath $sfxModule -PathType Leaf)) {
        throw 'Для сборки обновления требуется WinRAR с Default.SFX.'
    }
    Push-Location $sfxRoot
    try {
        & $rar a -idq -m0 -ep1 '-sfxDefault.SFX' ("-z$sfxConfigPath") `
            $temporaryOutputPath update_portable.ps1 payload.zip
        $rarExitCode = $LASTEXITCODE
    } finally {
        Pop-Location
    }
    if ($rarExitCode -ne 0 -or -not (Test-Path -LiteralPath $temporaryOutputPath -PathType Leaf)) {
        throw "WinRAR не смог создать обновление (код $rarExitCode)."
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
    $expectedPrefix = $temporaryRoot.TrimEnd('\') + '\TankerWatch-update-build-'
    if ($fullBuildRoot.StartsWith($expectedPrefix, [System.StringComparison]::OrdinalIgnoreCase) -and
        (Test-Path -LiteralPath $fullBuildRoot)) {
        Remove-Item -LiteralPath $fullBuildRoot -Recurse -Force
    }
}
