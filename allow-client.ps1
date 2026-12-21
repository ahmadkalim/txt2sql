# Allow client computers to reach the API, on TCP 8443 only.
# Run in an admin PowerShell:
#   .\allow-client.ps1 -ClientIP 192.168.22.50
#   .\allow-client.ps1 -ClientIP 192.168.22.50,192.168.22.77
# Undo (removes all addresses):
#   .\allow-client.ps1 -ClientIP 192.168.22.50 -Remove
param(
    [Parameter(Mandatory = $true)][string]$ClientIP,
    [switch]$Remove
)

$rule = "Venix SQL API 8443"

if ($Remove) {
    Remove-NetFirewallRule -DisplayName $rule -ErrorAction SilentlyContinue
    Write-Host "Removed firewall rule '$rule'. The port is closed again."
    exit 0
}

$ips = @($ClientIP -split ',' | ForEach-Object { $_.Trim() } | Where-Object { $_ -ne '' })
if ($ips.Count -eq 0) {
    Write-Host "Give one or more IPv4 addresses, for example 192.168.22.50 or 192.168.22.50,192.168.22.77."
    exit 2
}
foreach ($ip in $ips) {
    if ($ip -notmatch '^\d{1,3}(\.\d{1,3}){3}$') {
        Write-Host "'$ip' is not an IPv4 address. Example: 192.168.22.50"
        exit 2
    }
}
$list = $ips -join ','

if (Get-NetFirewallRule -DisplayName $rule -ErrorAction SilentlyContinue) {
    Remove-NetFirewallRule -DisplayName $rule
}

# Public is included: this laptop's Wi-Fi is on a Public network, so a rule for
# Domain,Private only would never match. The listed client addresses keep it narrow.
New-NetFirewallRule -DisplayName $rule -Direction Inbound -Protocol TCP -LocalPort 8443 `
    -RemoteAddress $ips -Action Allow -Profile Domain,Private,Public | Out-Null

$addresses = (Get-NetFirewallRule -DisplayName $rule | Get-NetFirewallAddressFilter).RemoteAddress
Write-Host "Firewall rule '$rule' is on. TCP 8443 is open for: $addresses"
Write-Host ""
Write-Host "Now set this in start_api_network.bat on this server:"
Write-Host "  set API_ALLOWED_IPS=$list"
Write-Host "Then run start_api_network.bat"
