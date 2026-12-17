[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$RemoteAddress
)

$ErrorActionPreference = 'Stop'

$parsedAddress = $null
if (-not [System.Net.IPAddress]::TryParse($RemoteAddress, [ref]$parsedAddress)) {
    throw 'RemoteAddress must be one exact IPv4 or IPv6 address.'
}

$ruleName = 'Tanker Watch Dashboard (LAN)'
$existingRule = Get-NetFirewallRule -DisplayName $ruleName -ErrorAction SilentlyContinue
if ($existingRule) {
    $existingRule | Remove-NetFirewallRule
}

New-NetFirewallRule `
    -DisplayName $ruleName `
    -Description "Tanker Watch dashboard, restricted to $RemoteAddress" `
    -Direction Inbound `
    -Action Allow `
    -Protocol TCP `
    -LocalPort 8765 `
    -RemoteAddress $RemoteAddress `
    -Profile Any | Out-Null

Write-Output 'Tanker Watch LAN firewall rule configured.'
