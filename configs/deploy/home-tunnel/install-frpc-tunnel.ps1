<#
.SYNOPSIS
    在 Windows 宿主机部署无窗 frpc 反向加密隧道守护任务（CanonBaseHomeTunnel）。

.DESCRIPTION
    1. 自动定位或下载官方 frpc.exe 至 <WorkDir>\tools\frp\frpc.exe；
    2. 校验同目录 frpc.local.toml 已填写真实 VPS IP 与 frps.token；
    3. 通过 pythonw.exe 极简无窗包装启动 frpc.exe，并注册开机/登录后自动重连的 Windows 任务计划。

.EXAMPLE
    pwsh -File configs/deploy/home-tunnel/install-frpc-tunnel.ps1 -WhatIf

.EXAMPLE
    pwsh -File configs/deploy/home-tunnel/install-frpc-tunnel.ps1 -StartNow
#>
[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [string]$TaskName = "CanonBaseHomeTunnel",
    [string]$WorkDir = (Resolve-Path (Join-Path $PSScriptRoot "..\..\..")).Path,
    [string]$FrpVersion = "0.61.1",
    [string]$ConfigFile = "configs/deploy/home-tunnel/frpc.local.toml",
    [switch]$StartNow,
    [switch]$Uninstall
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

if ($Uninstall) {
    $existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($existing -and $PSCmdlet.ShouldProcess($TaskName, "停止并卸载 frpc 回源隧道任务")) {
        Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Host "[CanonBase Tunnel] 已卸载任务 '$TaskName'。"
    }
    exit 0
}

$resolvedWorkDir = (Resolve-Path $WorkDir).Path
$cfgFullPath = Join-Path $resolvedWorkDir $ConfigFile
$frpDir = Join-Path $resolvedWorkDir "tools\frp"
$frpcExe = Join-Path $frpDir "frpc.exe"
$pythonw = Join-Path $resolvedWorkDir ".venv\Scripts\pythonw.exe"

if (-not (Test-Path $pythonw)) {
    throw "未找到项目 pythonw.exe: $pythonw（请先执行 uv sync）"
}
if (-not (Test-Path $cfgFullPath)) {
    throw "未找到本机隧道配置: $cfgFullPath（请先复制 frpc.toml.example 为 frpc.local.toml 并填入 VPS IP 与 token）"
}
$cfgContent = Get-Content $cfgFullPath -Raw -Encoding UTF8
if ($cfgContent -match "REPLACE_WITH_") {
    throw "frpc.local.toml 仍包含未替换的占位符（REPLACE_WITH_...），请先填入真实配置。"
}

if (-not (Test-Path $frpcExe)) {
    if ($PSCmdlet.ShouldProcess($frpcExe, "下载官方 frp v${FrpVersion} Windows amd64 二进制")) {
        New-Item -ItemType Directory -Force -Path $frpDir | Out-Null
        $zipName = "frp_${FrpVersion}_windows_amd64.zip"
        $zipPath = Join-Path $frpDir $zipName
        $downloadUrl = "https://github.com/fatedier/frp/releases/download/v${FrpVersion}/${zipName}"
        Write-Host "[CanonBase Tunnel] 正在下载 $downloadUrl ..."
        Invoke-WebRequest -Uri $downloadUrl -OutFile $zipPath -TimeoutSec 60
        $extractDir = Join-Path $frpDir "extract_tmp"
        Expand-Archive -Path $zipPath -DestinationPath $extractDir -Force
        $found = Get-ChildItem -Path $extractDir -Filter "frpc.exe" -Recurse | Select-Object -First 1
        if (-not $found) { throw "解压包内未找到 frpc.exe" }
        Copy-Item -Path $found.FullName -Destination $frpcExe -Force
        Remove-Item -Path $extractDir, $zipPath -Recurse -Force -ErrorAction SilentlyContinue
        Write-Host "[CanonBase Tunnel] 已就绪: $frpcExe"
    }
}

$launcherPy = Join-Path $frpDir "run_frpc_hidden.py"
$launcherCode = @"
import subprocess, sys
from pathlib import Path

log_path = Path(r"$resolvedWorkDir") / "data" / "frpc.log"
log_path.parent.mkdir(parents=True, exist_ok=True)
with log_path.open("ab") as lf:
    proc = subprocess.Popen(
        [r"$frpcExe", "-c", r"$cfgFullPath"],
        stdin=subprocess.DEVNULL,
        stdout=lf,
        stderr=lf,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    sys.exit(proc.wait())
"@

if ($PSCmdlet.ShouldProcess($TaskName, "写入无窗启动包装并注册 Windows 任务计划")) {
    New-Item -ItemType Directory -Force -Path $frpDir | Out-Null
    Set-Content -Path $launcherPy -Value $launcherCode -Encoding UTF8
    $action = New-ScheduledTaskAction -Execute $pythonw -Argument "`"$launcherPy`"" -WorkingDirectory $resolvedWorkDir
    $triggerStartup = New-ScheduledTaskTrigger -AtStartup
    $triggerLogon = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
    $settings = New-ScheduledTaskSettingsSet `
        -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries `
        -StartWhenAvailable `
        -RestartCount 999 `
        -RestartInterval (New-TimeSpan -Minutes 1) `
        -ExecutionTimeLimit ([TimeSpan]::Zero) `
        -MultipleInstances IgnoreNew
    $principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType S4U -RunLevel Limited

    Register-ScheduledTask `
        -TaskName $TaskName `
        -Action $action `
        -Trigger @($triggerStartup, $triggerLogon) `
        -Settings $settings `
        -Principal $principal `
        -Description "大罗洞观（CanonBase）无窗 frpc TLS 反向加密隧道" `
        -Force | Out-Null

    Write-Host "[CanonBase Tunnel] 任务计划 '$TaskName' 注册成功。"
    if ($StartNow) {
        Start-ScheduledTask -TaskName $TaskName
        Write-Host "[CanonBase Tunnel] 已启动无窗回源隧道，日志位于 $resolvedWorkDir\data\frpc.log"
    }
}
