[CmdletBinding()]
param(
    [string]$TaskName = 'Tanker Watch Detector',
    [int]$GracefulTimeoutSeconds = 30
)

$ErrorActionPreference = 'Stop'
$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$dataDirectory = Join-Path $projectRoot 'data'
$requestPath = Join-Path $dataDirectory 'shutdown.request'

$task = Get-ScheduledTask -TaskName $TaskName
if ($task.State -eq 'Running') {
    New-Item -ItemType Directory -Path $dataDirectory -Force | Out-Null
    [System.IO.File]::WriteAllText($requestPath, (Get-Date).ToString('O'))
    $deadline = (Get-Date).AddSeconds($GracefulTimeoutSeconds)
    do {
        Start-Sleep -Milliseconds 500
        $task = Get-ScheduledTask -TaskName $TaskName
    } while ($task.State -eq 'Running' -and (Get-Date) -lt $deadline)

    if ($task.State -eq 'Running') {
        Write-Warning 'Graceful shutdown timed out; forcing the scheduled task to stop.'
        Stop-ScheduledTask -TaskName $TaskName
    }
}

Remove-Item -LiteralPath $requestPath -Force -ErrorAction SilentlyContinue
Start-ScheduledTask -TaskName $TaskName
