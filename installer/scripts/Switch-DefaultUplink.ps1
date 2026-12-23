<#
.SYNOPSIS
    Choose which of the server's two uplinks carries the default Internet route.
.DESCRIPTION
    Companion to Configure-Uplinks.ps1 for a server with a customer LAN and a separate
    (mobile / debug) Internet uplink. The policy described in docs/21-LAN_ACCESS.md
    ("Which uplink carries the default route"):
      * Normally the customer LAN carries the default route (metric 50, the other
        uplink 60): remote access (AnyDesk, Tailscale), updates and everything that
        cannot be pinned to an adapter uses the stable office line. AnyDesk has no
        interface setting and talks to dozens of changing relay addresses, so the
        routing table is the only place to steer it.
      * Before a multi-gigabyte download that should spare the office line (Ollama
        model pulls, docker pulls, offline packages) switch to the Internet uplink
        (metric 10), run the download, switch back. Tools with an interface option
        (curl --interface <address>) do not need the switch.
    Only the two interface metrics change; the static routes and firewall scope set
    by Configure-Uplinks.ps1 stay as they are. IPv4 only, like Configure-Uplinks.ps1:
    when only the Internet uplink has IPv6, IPv6-capable destinations keep using it
    whatever the metrics say (Windows prefers IPv6).
    Requires administrator privileges for -Via (self-elevates); -Status only reads.
.PARAMETER Via
    Lan      : the customer LAN becomes the default route (normal state).
    Internet : the Internet uplink becomes the default route (big downloads).
.PARAMETER Status
    Show the metrics, the default routes and the adapter Internet traffic leaves through.
.PARAMETER LanInterface
    Adapter alias of the customer LAN (default "Ethernet").
.PARAMETER InternetInterface
    Adapter alias of the separate Internet uplink (default "Ethernet 2").
.EXAMPLE
    .\Switch-DefaultUplink.ps1 -Status
.EXAMPLE
    .\Switch-DefaultUplink.ps1 -Via Internet     # before: ollama pull gemma4:26b
    .\Switch-DefaultUplink.ps1 -Via Lan          # afterwards
#>
[CmdletBinding()]
param(
    [ValidateSet("Lan", "Internet")][string]$Via = "",
    [switch]$Status,
    [string]$LanInterface = "Ethernet",
    [string]$InternetInterface = "Ethernet 2",
    [ValidateRange(1, 9999)][int]$LanMetric = 50,
    [ValidateRange(1, 9999)][int]$InternetMetricWhenDefault = 10,
    [ValidateRange(1, 9999)][int]$InternetMetricWhenStandby = 60,
    [switch]$NoElevate
)

$ErrorActionPreference = "Stop"

function Test-Administrator {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    return (New-Object Security.Principal.WindowsPrincipal($identity)).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Show-Status {
    Write-Host ""
    Write-Host "  Interface metrics (IPv4)" -ForegroundColor Cyan
    Get-NetIPInterface -AddressFamily IPv4 |
        Where-Object { $_.InterfaceAlias -in $LanInterface, $InternetInterface } |
        Select-Object InterfaceAlias, InterfaceMetric, AutomaticMetric, ConnectionState |
        Format-Table -AutoSize | Out-String | Write-Host
    Write-Host "  Default routes" -ForegroundColor Cyan
    Get-NetRoute -DestinationPrefix '0.0.0.0/0' -ErrorAction SilentlyContinue |
        Select-Object InterfaceAlias, NextHop, RouteMetric, State |
        Format-Table -AutoSize | Out-String | Write-Host
    $egress = (Find-NetRoute -RemoteIPAddress 1.1.1.1 -ErrorAction SilentlyContinue | Select-Object -First 1).IPAddress
    $alias = (Get-NetIPAddress -IPAddress $egress -ErrorAction SilentlyContinue | Select-Object -First 1).InterfaceAlias
    Write-Host "  Internet traffic leaves through: $egress ($alias)" -ForegroundColor Gray
    Write-Host ""
}

if ($Status -or -not $Via) {
    Show-Status
    return
}

if (-not (Test-Administrator)) {
    if ($NoElevate) {
        Write-Host "  [ERROR] Administrator privileges are required to change interface metrics." -ForegroundColor Red
        exit 1
    }
    Write-Host "  Administrator privileges are required - requesting elevation..." -ForegroundColor Yellow
    $argList = @("-NoProfile", "-ExecutionPolicy", "Bypass", "-File", "`"$($MyInvocation.MyCommand.Path)`"", "-NoElevate")
    foreach ($kv in $PSBoundParameters.GetEnumerator()) {
        if ($kv.Value -is [switch]) { if ($kv.Value) { $argList += "-$($kv.Key)" } }
        else { $argList += @("-$($kv.Key)", "`"$($kv.Value)`"") }
    }
    $proc = Start-Process -FilePath "powershell.exe" -ArgumentList $argList -Verb RunAs -Wait -PassThru
    if ($proc.ExitCode -eq 0) { Show-Status }
    exit $proc.ExitCode
}

foreach ($alias in $LanInterface, $InternetInterface) {
    if (-not (Get-NetIPInterface -InterfaceAlias $alias -AddressFamily IPv4 -ErrorAction SilentlyContinue)) {
        $names = (Get-NetAdapter | Where-Object { $_.Status -eq 'Up' } | ForEach-Object { $_.Name }) -join ', '
        Write-Host "  [ERROR] No IPv4 interface named '$alias'. Adapters that are up: $names" -ForegroundColor Red
        exit 1
    }
}

$internetMetric = if ($Via -eq "Internet") { $InternetMetricWhenDefault } else { $InternetMetricWhenStandby }
$logPath = Join-Path $env:ProgramData "uplink-switch.log"
Start-Transcript -Path $logPath -Append | Out-Null
try {
    Set-NetIPInterface -InterfaceAlias $InternetInterface -AddressFamily IPv4 -InterfaceMetric $internetMetric
    Set-NetIPInterface -InterfaceAlias $LanInterface -AddressFamily IPv4 -InterfaceMetric $LanMetric
    # The DHCP client installs each default route with a route metric equal to the
    # interface metric of that moment and does not touch it when the interface metric
    # changes (effective metric = route + interface), so an old route metric keeps the
    # previous order until the next lease renewal. Mirror the new interface metric onto
    # the active default route, which is exactly what the next renewal would do.
    foreach ($pair in @(@($InternetInterface, $internetMetric), @($LanInterface, $LanMetric))) {
        $alias, $metric = $pair
        Get-NetRoute -InterfaceAlias $alias -AddressFamily IPv4 -DestinationPrefix '0.0.0.0/0' -ErrorAction SilentlyContinue |
            Where-Object { $_.RouteMetric -ne $metric } |
            Set-NetRoute -RouteMetric $metric
    }
    $what = if ($Via -eq "Internet") { "'$InternetInterface' (Internet uplink, metric $internetMetric)" } else { "'$LanInterface' (customer LAN, metric $LanMetric; '$InternetInterface' on standby at $internetMetric)" }
    Write-Host "  [OK] Default route now via $what" -ForegroundColor Green
    Show-Status
} finally {
    Stop-Transcript | Out-Null
}
