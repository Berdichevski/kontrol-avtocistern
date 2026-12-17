[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

function Write-Step([string]$Message) {
    Write-Host "`n==> $Message" -ForegroundColor Cyan
}

function Wait-BeforeExit([int]$Code) {
    if ($Code -ne 0) {
        Write-Host "`nУстановка не завершена. Исправьте указанную выше ошибку и запустите установщик снова." -ForegroundColor Red
    }
    Write-Host "`nНажмите Enter, чтобы закрыть окно."
    [void](Read-Host)
    exit $Code
}

try {
    if (-not $env:TANKER_WATCH_INSTALL_USER) {
        $env:TANKER_WATCH_INSTALL_USER = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
    }

    $identity = [System.Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = [System.Security.Principal.WindowsPrincipal]::new($identity)
    $isAdmin = $principal.IsInRole([System.Security.Principal.WindowsBuiltInRole]::Administrator)
    if (-not $isAdmin) {
        Write-Step 'Запрашиваю права администратора'
        $quotedScript = '"' + $PSCommandPath.Replace('"', '""') + '"'
        $process = Start-Process -FilePath 'powershell.exe' `
            -ArgumentList @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $quotedScript) `
            -Verb RunAs -Wait -PassThru
        exit $process.ExitCode
    }

    $payload = Join-Path $PSScriptRoot 'payload.zip'
    if (-not (Test-Path -LiteralPath $payload -PathType Leaf)) {
        throw 'Внутри установщика не найден payload.zip.'
    }

    $installRoot = 'C:\TankerWatch'
    $taskName = 'Tanker Watch Detector'
    $backupRoot = $null

    Write-Step 'Проверяю ресурсы компьютера'
    $memory = Get-CimInstance Win32_ComputerSystem
    $memoryGb = [math]::Round($memory.TotalPhysicalMemory / 1GB, 1)
    Write-Host "Оперативная память: $memoryGb ГБ"
    if ($memoryGb -lt 5.5) {
        throw 'Для стабильной работы требуется не менее 6 ГБ оперативной памяти.'
    }
    if ($memoryGb -lt 7.5) {
        Write-Warning '6 ГБ — минимальная конфигурация. Не держите браузер и тяжёлые программы постоянно открытыми.'
    }

    Write-Step 'Останавливаю прежний экземпляр, если он установлен'
    $existingTask = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
    if ($existingTask) {
        if ($existingTask.State -eq 'Running') {
            Stop-ScheduledTask -TaskName $taskName
        }
        Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
    }

    if (Test-Path -LiteralPath $installRoot) {
        $backupRoot = 'C:\TankerWatch.backup-' + (Get-Date -Format 'yyyyMMdd-HHmmss')
        if (Test-Path -LiteralPath $backupRoot) {
            throw "Не удалось создать безопасную резервную копию: $backupRoot уже существует."
        }
        Move-Item -LiteralPath $installRoot -Destination $backupRoot
        Write-Host "Прежняя установка сохранена: $backupRoot"
    }

    Write-Step "Распаковываю сервис в $installRoot"
    New-Item -ItemType Directory -Path $installRoot -Force | Out-Null
    Expand-Archive -LiteralPath $payload -DestinationPath $installRoot -Force

    function Find-Python312 {
        $candidates = @(
            (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python312\python.exe'),
            'C:\Program Files\Python312\python.exe',
            'C:\Python312\python.exe'
        )
        foreach ($candidate in $candidates) {
            if (Test-Path -LiteralPath $candidate -PathType Leaf) {
                return $candidate
            }
        }
        $pythonCommand = Get-Command python.exe -ErrorAction SilentlyContinue
        if ($pythonCommand) {
            try {
                $version = & $pythonCommand.Source -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')" 2>$null
                if ($version -eq '3.12') {
                    return $pythonCommand.Source
                }
            } catch {}
        }
        return $null
    }

    $python = Find-Python312
    if (-not $python) {
        $pythonInstaller = Join-Path $installRoot 'vendor\python-3.12.10-amd64.exe'
        if (-not (Test-Path -LiteralPath $pythonInstaller -PathType Leaf)) {
            throw 'Внутри пакета не найден официальный установщик Python 3.12.'
        }
        $pythonSignature = Get-AuthenticodeSignature -LiteralPath $pythonInstaller
        if ($pythonSignature.Status -ne 'Valid' -or
            $pythonSignature.SignerCertificate.Subject -notlike '*Python Software Foundation*') {
            throw 'Цифровая подпись встроенного установщика Python недействительна.'
        }
        Write-Step 'Устанавливаю встроенный Python 3.12'
        $pythonInstallProcess = Start-Process `
            -FilePath $pythonInstaller `
            -ArgumentList @('/quiet', 'InstallAllUsers=1', 'PrependPath=1', 'Include_launcher=1', 'Include_test=0') `
            -Wait `
            -PassThru
        if ($pythonInstallProcess.ExitCode -ne 0) {
            throw "Установщик Python завершился с кодом $($pythonInstallProcess.ExitCode)."
        }
        $python = Find-Python312
        if (-not $python) {
            throw 'Python 3.12 установлен, но его исполняемый файл не найден.'
        }
    }
    Write-Host "Python: $python"

    Write-Step 'Создаю изолированное Python-окружение'
    $venvRoot = Join-Path $installRoot '.venv'
    & $python -m venv $venvRoot
    if ($LASTEXITCODE -ne 0) {
        throw 'Не удалось создать Python-окружение.'
    }
    $venvPython = Join-Path $venvRoot 'Scripts\python.exe'
    & $venvPython -m pip install --upgrade pip setuptools wheel
    if ($LASTEXITCODE -ne 0) {
        throw 'Не удалось обновить pip.'
    }

    $nvidiaSmi = Get-Command nvidia-smi.exe -ErrorAction SilentlyContinue
    if (-not $nvidiaSmi -and (Test-Path -LiteralPath 'C:\Windows\System32\nvidia-smi.exe')) {
        $nvidiaSmi = Get-Item -LiteralPath 'C:\Windows\System32\nvidia-smi.exe'
    }
    if ($nvidiaSmi) {
        Write-Step 'Найдена NVIDIA GPU — устанавливаю CUDA-сборку PyTorch'
        & $venvPython -m pip install torch torchvision --index-url https://download.pytorch.org/whl/cu126
        if ($LASTEXITCODE -ne 0) {
            throw 'Не удалось установить CUDA-сборку PyTorch.'
        }
    } else {
        Write-Warning 'NVIDIA GPU не найдена. Включаю облегчённый профиль для CPU и 6 ГБ RAM.'
        Write-Step 'Устанавливаю CPU-сборку PyTorch'
        & $venvPython -m pip install torch torchvision --index-url https://download.pytorch.org/whl/cpu
        if ($LASTEXITCODE -ne 0) {
            throw 'Не удалось установить CPU-сборку PyTorch.'
        }
    }

    Write-Step 'Устанавливаю зависимости детектора'
    & $venvPython -m pip install -r (Join-Path $installRoot 'requirements-portable.txt')
    if ($LASTEXITCODE -ne 0) {
        throw 'Не удалось установить зависимости проекта.'
    }
    $clipSource = Join-Path $installRoot 'vendor\clip'
    if (-not (Test-Path -LiteralPath (Join-Path $clipSource '__init__.py') -PathType Leaf)) {
        throw 'Внутри пакета не найден локальный CLIP-классификатор.'
    }
    $sitePackages = & $venvPython -c 'import site; print(site.getsitepackages()[0])'
    if ($LASTEXITCODE -ne 0 -or -not $sitePackages) {
        throw 'Не удалось определить каталог Python site-packages.'
    }
    Copy-Item -LiteralPath $clipSource -Destination (Join-Path $sitePackages 'clip') -Recurse -Force

    Write-Step 'Настраиваю доступ из текущей локальной сети'
    function Convert-ToNetworkCidr([string]$Address, [int]$PrefixLength) {
        $bytes = [System.Net.IPAddress]::Parse($Address).GetAddressBytes()
        for ($index = 0; $index -lt 4; $index++) {
            $remaining = $PrefixLength - ($index * 8)
            if ($remaining -ge 8) {
                $mask = 255
            } elseif ($remaining -le 0) {
                $mask = 0
            } else {
                $mask = (256 - [math]::Pow(2, 8 - $remaining))
            }
            $bytes[$index] = $bytes[$index] -band [int]$mask
        }
        return ([System.Net.IPAddress]::new($bytes)).ToString() + "/$PrefixLength"
    }

    $allowedNetworks = [System.Collections.Generic.List[string]]::new()
    $allowedNetworks.Add('127.0.0.1/32')
    $allowedNetworks.Add('::1/128')
    $lanAddresses = Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue | Where-Object {
        $_.IPAddress -ne '127.0.0.1' -and
        $_.AddressState -eq 'Preferred' -and
        ($_.IPAddress -like '10.*' -or $_.IPAddress -like '192.168.*' -or $_.IPAddress -match '^172\.(1[6-9]|2[0-9]|3[01])\.')
    }
    foreach ($address in $lanAddresses) {
        $cidr = Convert-ToNetworkCidr $address.IPAddress $address.PrefixLength
        if (-not $allowedNetworks.Contains($cidr)) {
            $allowedNetworks.Add($cidr)
        }
    }

    $envPath = Join-Path $installRoot '.env'
    $envText = [System.IO.File]::ReadAllText($envPath)
    function Set-DotEnvValue([string]$Text, [string]$Name, [string]$Value) {
        $pattern = '(?m)^' + [regex]::Escape($Name) + '=.*$'
        if ($Text -match $pattern) {
            return [regex]::Replace($Text, $pattern, "$Name=$Value")
        }
        return $Text.TrimEnd() + "`r`n$Name=$Value`r`n"
    }

    $networkValue = $allowedNetworks -join ','
    $envText = Set-DotEnvValue $envText 'DASHBOARD_ALLOWED_NETWORKS' $networkValue
    if (-not $nvidiaSmi) {
        $envText = Set-DotEnvValue $envText 'DEVICE' 'cpu'
        $envText = Set-DotEnvValue $envText 'IMAGE_SIZE' '512'
        $envText = Set-DotEnvValue $envText 'SAMPLE_INTERVAL_SECONDS' '0.75'
        $envText = Set-DotEnvValue $envText 'CHECK_HISTORY_SIZE' '6'
        $envText = Set-DotEnvValue $envText 'CHECK_HISTORY_INTERVAL_SECONDS' '1.5'
    }
    [System.IO.File]::WriteAllText($envPath, $envText, [System.Text.UTF8Encoding]::new($false))
    Write-Host "Панель разрешена для: $networkValue"

    $firewallRule = 'Tanker Watch Dashboard (LAN)'
    Get-NetFirewallRule -DisplayName $firewallRule -ErrorAction SilentlyContinue | Remove-NetFirewallRule
    New-NetFirewallRule `
        -DisplayName $firewallRule `
        -Description 'Tanker Watch dashboard, local subnet only' `
        -Direction Inbound `
        -Action Allow `
        -Protocol TCP `
        -LocalPort 8765 `
        -RemoteAddress LocalSubnet `
        -Profile Any | Out-Null

    Write-Step 'Отключаю сон и гибернацию при питании от сети'
    & powercfg.exe /change standby-timeout-ac 0 | Out-Null
    & powercfg.exe /change hibernate-timeout-ac 0 | Out-Null

    Write-Step 'Проверяю модели и поддержку GPU'
    $verificationScript = Join-Path $installRoot 'scripts\verify_install.py'
    if (-not (Test-Path -LiteralPath $verificationScript -PathType Leaf)) {
        throw 'В пакете отсутствует скрипт проверки установки.'
    }
    Push-Location $installRoot
    try {
        & $venvPython $verificationScript
        if ($LASTEXITCODE -ne 0) {
            throw 'Проверка Python-модулей завершилась ошибкой.'
        }
    } finally {
        Pop-Location
    }

    Write-Step 'Создаю автозапуск после входа в Windows'
    $taskAction = New-ScheduledTaskAction `
        -Execute $venvPython `
        -Argument '-m tanker_watch' `
        -WorkingDirectory $installRoot
    $taskTrigger = New-ScheduledTaskTrigger -AtLogOn -User $env:TANKER_WATCH_INSTALL_USER
    $taskSettings = New-ScheduledTaskSettingsSet `
        -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries `
        -StartWhenAvailable `
        -RestartCount 999 `
        -RestartInterval (New-TimeSpan -Minutes 1) `
        -ExecutionTimeLimit ([TimeSpan]::Zero)
    $taskPrincipal = New-ScheduledTaskPrincipal `
        -UserId $env:TANKER_WATCH_INSTALL_USER `
        -LogonType Interactive `
        -RunLevel Highest
    Register-ScheduledTask `
        -TaskName $taskName `
        -Action $taskAction `
        -Trigger $taskTrigger `
        -Settings $taskSettings `
        -Principal $taskPrincipal `
        -Description 'Tanker Watch fuel tanker detector' `
        -Force | Out-Null

    Start-ScheduledTask -TaskName $taskName

    Write-Step 'Жду запуска локальной панели'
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
        throw 'Сервис установлен, но панель не открыла порт 8765 за две минуты. Проверьте состояние задачи Tanker Watch Detector.'
    }

    $desktop = [Environment]::GetFolderPath('Desktop')
    $shortcut = Join-Path $desktop 'Tanker Watch.url'
    [System.IO.File]::WriteAllText(
        $shortcut,
        "[InternetShortcut]`r`nURL=http://127.0.0.1:8765/`r`n",
        [System.Text.UTF8Encoding]::new($false)
    )

    $tokenPath = Join-Path $installRoot 'data\dashboard_access_token.txt'
    $dashboardToken = if (Test-Path -LiteralPath $tokenPath) {
        [System.IO.File]::ReadAllText($tokenPath).Trim()
    } else {
        'будет создан сервисом при первом обращении'
    }

    Write-Host "`nУстановка завершена." -ForegroundColor Green
    Write-Host 'Панель: http://127.0.0.1:8765/'
    Write-Host "Токен панели: $dashboardToken"
    Write-Host "Автозапуск: задача '$taskName'"
    if ($backupRoot) {
        Write-Host "Резервная копия прежней установки: $backupRoot"
    }
    Write-Host 'На рабочем столе создан ярлык Tanker Watch.'
    Wait-BeforeExit 0
} catch {
    Write-Host "`nОшибка: $($_.Exception.Message)" -ForegroundColor Red
    Wait-BeforeExit 1
}
