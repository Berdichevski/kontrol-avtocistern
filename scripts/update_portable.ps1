[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$targetVersion = '__TARGET_VERSION__'
$expectedPayloadSha256 = '__PAYLOAD_SHA256__'

function Write-Step([string]$Message) {
    Write-Host "`n==> $Message" -ForegroundColor Cyan
}

function Wait-BeforeExit([int]$Code) {
    if ($Code -ne 0) {
        Write-Host "`nОбновление не установлено. Старая версия сохранена." -ForegroundColor Red
    }
    Write-Host "`nНажмите Enter, чтобы закрыть окно."
    [void](Read-Host)
    exit $Code
}

function Assert-SafeDirectory([string]$Path, [string]$RequiredPrefix) {
    $resolved = [System.IO.Path]::GetFullPath($Path)
    if (-not $resolved.StartsWith($RequiredPrefix, [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "Небезопасный путь обновления: $resolved"
    }
    if (Test-Path -LiteralPath $resolved) {
        $item = Get-Item -LiteralPath $resolved -Force
        if (($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
            throw "Обновление остановлено: обнаружена ссылка или точка подключения: $resolved"
        }
    }
    return $resolved
}

function Set-DotEnvValue([string]$Text, [string]$Name, [string]$Value) {
    $pattern = '(?m)^' + [regex]::Escape($Name) + '=.*$'
    if ($Text -match $pattern) {
        return [regex]::Replace($Text, $pattern, "$Name=$Value")
    }
    return $Text.TrimEnd() + "`r`n$Name=$Value`r`n"
}

try {
    $identity = [System.Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = [System.Security.Principal.WindowsPrincipal]::new($identity)
    if (-not $principal.IsInRole([System.Security.Principal.WindowsBuiltInRole]::Administrator)) {
        Write-Step 'Запрашиваю права администратора'
        $quotedScript = '"' + $PSCommandPath.Replace('"', '""') + '"'
        $process = Start-Process -FilePath 'powershell.exe' `
            -ArgumentList @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $quotedScript) `
            -Verb RunAs -Wait -PassThru
        exit $process.ExitCode
    }

    $installRoot = 'C:\TankerWatch'
    $taskName = 'Tanker Watch Detector'
    $installPrefix = $installRoot.TrimEnd('\') + '\'
    if (-not (Test-Path -LiteralPath $installRoot -PathType Container)) {
        throw 'Tanker Watch не найден в C:\TankerWatch. Сначала требуется полная установка.'
    }
    Assert-SafeDirectory $installRoot 'C:\TankerWatch' | Out-Null
    $venvPython = Join-Path $installRoot '.venv\Scripts\python.exe'
    if (-not (Test-Path -LiteralPath $venvPython -PathType Leaf)) {
        throw 'Не найдено установленное Python-окружение Tanker Watch.'
    }
    $task = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
    if (-not $task) {
        throw "Не найдена задача автозапуска '$taskName'. Сначала восстановите полную установку."
    }

    $payload = Join-Path $PSScriptRoot 'payload.zip'
    if (-not (Test-Path -LiteralPath $payload -PathType Leaf)) {
        throw 'Внутри обновления не найден payload.zip.'
    }
    $payloadHash = (Get-FileHash -LiteralPath $payload -Algorithm SHA256).Hash
    if ($payloadHash -ne $expectedPayloadSha256) {
        throw 'Контрольная сумма пакета обновления не совпадает.'
    }

    $currentVersion = 'неизвестна'
    $versionFile = Join-Path $installRoot 'tanker_watch\__init__.py'
    if (Test-Path -LiteralPath $versionFile -PathType Leaf) {
        $versionMatch = Select-String -LiteralPath $versionFile -Pattern '^__version__\s*=\s*"([^"]+)"' | Select-Object -First 1
        if ($versionMatch -and $versionMatch.Matches.Count -eq 1) {
            $currentVersion = $versionMatch.Matches[0].Groups[1].Value
        }
    }
    Write-Host "Версия: $currentVersion -> $targetVersion"
    try {
        if ([version]$currentVersion -gt [version]$targetVersion) {
            throw "Установлена более новая версия $currentVersion; откат этим пакетом запрещён."
        }
    } catch [System.Management.Automation.RuntimeException] {
        if ($_.Exception.Message -like 'Установлена более новая версия*') { throw }
    }

    $temporaryRoot = [System.IO.Path]::GetFullPath([System.IO.Path]::GetTempPath())
    $stageRoot = Join-Path $temporaryRoot ('TankerWatch-update-' + [guid]::NewGuid().ToString('N'))
    $stagePrefix = $temporaryRoot.TrimEnd('\') + '\TankerWatch-update-'
    Assert-SafeDirectory $stageRoot $stagePrefix | Out-Null
    New-Item -ItemType Directory -Path $stageRoot | Out-Null
    try {
        Write-Step 'Проверяю и распаковываю обновление'
        $newRoot = Join-Path $stageRoot 'new'
        Expand-Archive -LiteralPath $payload -DestinationPath $newRoot -Force
        foreach ($required in @(
            'tanker_watch\__init__.py',
            'tanker_watch\app.py',
            'scripts\verify_install.py',
            'requirements-portable.txt',
            'pyproject.toml'
        )) {
            if (-not (Test-Path -LiteralPath (Join-Path $newRoot $required) -PathType Leaf)) {
                throw "Пакет обновления повреждён: отсутствует $required"
            }
        }

        $newVersionMatch = Select-String `
            -LiteralPath (Join-Path $newRoot 'tanker_watch\__init__.py') `
            -Pattern '^__version__\s*=\s*"([^"]+)"' | Select-Object -First 1
        if (-not $newVersionMatch -or $newVersionMatch.Matches[0].Groups[1].Value -ne $targetVersion) {
            throw 'Версия содержимого не совпадает с версией установщика.'
        }

        Write-Step 'Мягко останавливаю сервис'
        if ($task.State -eq 'Running') {
            $shutdownRequest = Join-Path $installRoot 'data\shutdown.request'
            New-Item -ItemType File -Path $shutdownRequest -Force | Out-Null
            for ($attempt = 0; $attempt -lt 20; $attempt++) {
                Start-Sleep -Seconds 1
                $task = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
                if (-not $task -or $task.State -ne 'Running') { break }
            }
            if ($task -and $task.State -eq 'Running') {
                Stop-ScheduledTask -TaskName $taskName
            }
        }
        $shutdownRequest = Join-Path $installRoot 'data\shutdown.request'
        if (Test-Path -LiteralPath $shutdownRequest -PathType Leaf) {
            Remove-Item -LiteralPath $shutdownRequest -Force
        }

        $backupDirectory = Join-Path $installRoot 'updates'
        New-Item -ItemType Directory -Path $backupDirectory -Force | Out-Null
        Assert-SafeDirectory $backupDirectory $installPrefix | Out-Null
        $backupSource = Join-Path $stageRoot 'backup'
        New-Item -ItemType Directory -Path $backupSource | Out-Null
        foreach ($name in @('tanker_watch', 'scripts')) {
            $source = Join-Path $installRoot $name
            if (Test-Path -LiteralPath $source -PathType Container) {
                Assert-SafeDirectory $source $installPrefix | Out-Null
                Copy-Item -LiteralPath $source -Destination $backupSource -Recurse
            }
        }
        foreach ($name in @('.env.example', 'requirements.txt', 'requirements-portable.txt', 'pyproject.toml', 'README.md')) {
            $source = Join-Path $installRoot $name
            if (Test-Path -LiteralPath $source -PathType Leaf) {
                Copy-Item -LiteralPath $source -Destination (Join-Path $backupSource $name)
            }
        }
        $backupZip = Join-Path $backupDirectory (
            "TankerWatch-code-$currentVersion-" + (Get-Date -Format 'yyyyMMdd-HHmmss') + '.zip'
        )
        Compress-Archive -Path (Join-Path $backupSource '*') -DestinationPath $backupZip -CompressionLevel Optimal

        $oldRequirements = Join-Path $installRoot 'requirements-portable.txt'
        $newRequirements = Join-Path $newRoot 'requirements-portable.txt'
        $requirementsChanged = -not (Test-Path -LiteralPath $oldRequirements -PathType Leaf) -or `
            (Get-FileHash $oldRequirements -Algorithm SHA256).Hash -ne `
            (Get-FileHash $newRequirements -Algorithm SHA256).Hash
        if ($requirementsChanged) {
            Write-Step 'Обновляю Python-зависимости'
            & $venvPython -m pip install -r $newRequirements
            if ($LASTEXITCODE -ne 0) {
                throw 'Не удалось обновить Python-зависимости.'
            }
        }

        Write-Step 'Устанавливаю новые файлы приложения'
        $rollbackTag = '.update-old-' + [guid]::NewGuid().ToString('N')
        $renamed = [System.Collections.Generic.List[object]]::new()
        try {
            foreach ($name in @('tanker_watch', 'scripts')) {
                $oldPath = Join-Path $installRoot $name
                $renamedPath = Join-Path $installRoot ($name + $rollbackTag)
                if (Test-Path -LiteralPath $oldPath -PathType Container) {
                    Assert-SafeDirectory $oldPath $installPrefix | Out-Null
                    Move-Item -LiteralPath $oldPath -Destination $renamedPath
                    $renamed.Add([pscustomobject]@{ Name=$name; Old=$renamedPath })
                }
                Copy-Item -LiteralPath (Join-Path $newRoot $name) -Destination $oldPath -Recurse
            }
            foreach ($name in @('.env.example', 'requirements.txt', 'requirements-portable.txt', 'pyproject.toml', 'README.md')) {
                $source = Join-Path $newRoot $name
                if (Test-Path -LiteralPath $source -PathType Leaf) {
                    Copy-Item -LiteralPath $source -Destination (Join-Path $installRoot $name) -Force
                }
            }

            Push-Location $installRoot
            try {
                & $venvPython (Join-Path $installRoot 'scripts\verify_install.py')
                if ($LASTEXITCODE -ne 0) { throw 'Проверка обновлённого приложения завершилась ошибкой.' }
            } finally {
                Pop-Location
            }

            Write-Step 'Применяю настройки обновления'
            $envPath = Join-Path $installRoot '.env'
            if (-not (Test-Path -LiteralPath $envPath -PathType Leaf)) {
                throw 'Не найден файл настроек .env.'
            }
            $envText = [System.IO.File]::ReadAllText($envPath)
            $envText = Set-DotEnvValue $envText 'NOTIFICATION_COOLDOWN_SECONDS' '600'
            $envText = Set-DotEnvValue $envText 'REQUIRED_HITS' '1'
            $envText = Set-DotEnvValue $envText 'CAMERA_BYPASS_PROXY' 'true'
            $envText = Set-DotEnvValue $envText 'CAMERA_OUTAGE_ALERT_SECONDS' '900'
            $envText = Set-DotEnvValue $envText 'CAMERA_OUTAGE_NOTIFICATION_COOLDOWN_SECONDS' '600'
            [System.IO.File]::WriteAllText(
                $envPath,
                $envText,
                [System.Text.UTF8Encoding]::new($false)
            )
        } catch {
            foreach ($entry in $renamed) {
                $newPath = Join-Path $installRoot $entry.Name
                if (Test-Path -LiteralPath $newPath -PathType Container) {
                    Assert-SafeDirectory $newPath $installPrefix | Out-Null
                    Remove-Item -LiteralPath $newPath -Recurse -Force
                }
                Move-Item -LiteralPath $entry.Old -Destination $newPath
            }
            foreach ($name in @('.env.example', 'requirements.txt', 'requirements-portable.txt', 'pyproject.toml', 'README.md')) {
                $saved = Join-Path $backupSource $name
                if (Test-Path -LiteralPath $saved -PathType Leaf) {
                    Copy-Item -LiteralPath $saved -Destination (Join-Path $installRoot $name) -Force
                }
            }
            throw
        }

        Write-Step 'Запускаю обновлённый сервис'
        Start-ScheduledTask -TaskName $taskName
        $started = $false
        for ($attempt = 0; $attempt -lt 60; $attempt++) {
            Start-Sleep -Seconds 2
            try {
                $client = [System.Net.Sockets.TcpClient]::new()
                $client.Connect('127.0.0.1', 8765)
                $client.Dispose()
                $started = $true
                break
            } catch {}
        }
        if (-not $started) {
            Stop-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
            foreach ($entry in $renamed) {
                $newPath = Join-Path $installRoot $entry.Name
                if (Test-Path -LiteralPath $newPath -PathType Container) {
                    Assert-SafeDirectory $newPath $installPrefix | Out-Null
                    Remove-Item -LiteralPath $newPath -Recurse -Force
                }
                Move-Item -LiteralPath $entry.Old -Destination $newPath
            }
            foreach ($name in @('.env.example', 'requirements.txt', 'requirements-portable.txt', 'pyproject.toml', 'README.md')) {
                $saved = Join-Path $backupSource $name
                if (Test-Path -LiteralPath $saved -PathType Leaf) {
                    Copy-Item -LiteralPath $saved -Destination (Join-Path $installRoot $name) -Force
                }
            }
            Start-ScheduledTask -TaskName $taskName
            throw 'Новая версия не запустилась; восстановлена предыдущая версия.'
        }
        foreach ($entry in $renamed) {
            if (Test-Path -LiteralPath $entry.Old -PathType Container) {
                Assert-SafeDirectory $entry.Old $installPrefix | Out-Null
                Remove-Item -LiteralPath $entry.Old -Recurse -Force
            }
        }
        Get-ChildItem -LiteralPath $backupDirectory -Filter 'TankerWatch-code-*.zip' -File |
            Sort-Object LastWriteTime -Descending |
            Select-Object -Skip 3 |
            ForEach-Object { Remove-Item -LiteralPath $_.FullName -Force }

        Write-Host "`nTanker Watch обновлён до версии $targetVersion." -ForegroundColor Green
        Write-Host 'Настройки, пользователи, коды, отчёты, зона камеры и модели сохранены.'
        Write-Host "Резервная копия прежнего кода: $backupZip"
    } finally {
        $resolvedStage = [System.IO.Path]::GetFullPath($stageRoot)
        if ($resolvedStage.StartsWith($stagePrefix, [System.StringComparison]::OrdinalIgnoreCase) -and
            (Test-Path -LiteralPath $resolvedStage)) {
            Remove-Item -LiteralPath $resolvedStage -Recurse -Force
        }
    }
    Wait-BeforeExit 0
} catch {
    Write-Host "`nОшибка: $($_.Exception.Message)" -ForegroundColor Red
    try {
        $existingTask = Get-ScheduledTask -TaskName 'Tanker Watch Detector' -ErrorAction SilentlyContinue
        if ($existingTask -and $existingTask.State -ne 'Running') {
            Start-ScheduledTask -TaskName 'Tanker Watch Detector'
        }
    } catch {}
    Wait-BeforeExit 1
}
