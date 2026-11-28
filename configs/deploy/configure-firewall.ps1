<#
.SYNOPSIS
    配置 Windows 防火墙入站白名单，将 CanonBase 网关端口严格收敛至指定局域网与 VPN 网段。

.DESCRIPTION
    安全原则：
    - 严禁面向公网开放网关端口；仅放行白名单局域网 CIDR（默认 192.168.1.0/24）与可选 VPN CIDR；
    - 支持 -WhatIf 预演检查，不实际修改防火墙。

.EXAMPLE
    pwsh -File configs/deploy/configure-firewall.ps1 -AllowedCidrs "192.168.1.0/24" -VpnCidrs "10.8.0.0/24" -WhatIf

.EXAMPLE
    pwsh -File configs/deploy/configure-firewall.ps1 -AllowedCidrs "192.168.1.0/24" -VpnCidrs "10.8.0.0/24"
#>
[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [string]$RulePrefix = "CanonBase-Gateway",
    [ValidateRange(1024, 65535)]
    [int]$Port = 18765,
    [string[]]$AllowedCidrs = @("192.168.1.0/24"),
    [string[]]$VpnCidrs = @(),
    [switch]$Remove
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$ruleName = "${RulePrefix}-TCP-${Port}"

if ($Remove) {
    $existing = Get-NetFirewallRule -DisplayName $ruleName -ErrorAction SilentlyContinue
    if ($existing -and $PSCmdlet.ShouldProcess($ruleName, "删除 CanonBase 防火墙入站规则")) {
        Remove-NetFirewallRule -DisplayName $ruleName
        Write-Host "[CanonBase Firewall] 已移除规则 '$ruleName'。"
    }
    exit 0
}

$remoteAddresses = @($AllowedCidrs + $VpnCidrs | Where-Object { -not [string]::IsNullOrWhiteSpace($_) } | Select-Object -Unique)
if ($remoteAddresses.Count -eq 0) {
    throw "必须至少指定一个局域网或 VPN CIDR，禁止放行任意公网地址。"
}

if ($PSCmdlet.ShouldProcess($ruleName, "创建/更新入站白名单 TCP:${Port} -> $($remoteAddresses -join ',')")) {
    $existing = Get-NetFirewallRule -DisplayName $ruleName -ErrorAction SilentlyContinue
    if ($existing) {
        Remove-NetFirewallRule -DisplayName $ruleName
    }
    New-NetFirewallRule `
        -DisplayName $ruleName `
        -Direction Inbound `
        -Action Allow `
        -Protocol TCP `
        -LocalPort $Port `
        -RemoteAddress $remoteAddresses `
        -Profile Private,Domain `
        -Description "大罗洞观（CanonBase）局域网与 VPN 白名单入站放行（TCP ${Port}）" | Out-Null
    Write-Host "[CanonBase Firewall] 规则 '$ruleName' 已生效，允许来源: $($remoteAddresses -join ', ')"
}
