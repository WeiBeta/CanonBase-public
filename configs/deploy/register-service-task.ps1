<#
.SYNOPSIS
    注册或卸载 CanonBase 常驻 FastMCP 网关的 Windows 任务计划程序守护任务（零黑窗 pythonw.exe）。

.DESCRIPTION
    使用项目独立虚拟环境中的 pythonw.exe 直跑 `canonbase.cli serve`，避免弹出桌面命令行窗口。
    默认监听 0.0.0.0:18765（配套 configure-firewall.ps1 将入站流量严格收敛至局域网与 VPN 白名单网段）。
    若仅需本机自用，可显式传 `-BindHost 127.0.0.1`。

.EXAMPLE
    # 预演检查（不修改系统任务计划）
    pwsh -File configs/deploy/register-service-task.ps1 -WhatIf

.EXAMPLE
    # 以管理员 PowerShell 注册开机/登录后自动拉起的局域网常驻网关
    pwsh -File configs/deploy/register-service-task.ps1 -BindHost 0.0.0.0 -Port 18765

.EXAMPLE
    # 卸载已注册的守护任务
    pwsh -File configs/deploy/register-service-task.ps1 -Uninstall
#>
[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [string]$TaskName = "CanonBaseGateway",
    [string]$WorkDir = "C:\Dev\CanonBase",
    [string]$BindHost = "127.0.0.1",
    [ValidateRange(1024, 65535)]
    [int]$Port = 18765,
    [string]$ProjectsDir = "configs/projects",
    [string]$TokensFile = "configs/policies/tokens.local.yaml",
    [string]$WebDir = "dist/web",
    [string]$AuditLog = "data/gateway.audit.jsonl",
    [switch]$AllowRemoteAdmin,
    [switch]$StartNow,
    [switch]$Uninstall
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

function Test-IsAdministrator {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = [Security.Principal.WindowsPrincipal]::new($identity)
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

if ($Uninstall) {
    $existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if (-not $existing) {
        Write-Host "[CanonBase] 未找到任务计划 '$TaskName'，无需卸载。"
        exit 0
    }
    if ($PSCmdlet.ShouldProcess($TaskName, "停止并注销 Windows 任务计划")) {
        Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Host "[CanonBase] 已卸载任务计划 '$TaskName'。"
    }
    exit 0
}

$resolvedWorkDir = (Resolve-Path $WorkDir).Path
$pythonw = Join-Path $resolvedWorkDir ".venv\Scripts\pythonw.exe"
$tokensFullPath = Join-Path $resolvedWorkDir $TokensFile

if (-not (Test-Path $pythonw)) {
    throw "未找到项目独立虚拟环境中的 pythonw.exe: $pythonw（请先在 $resolvedWorkDir 执行 uv sync）"
}
if (-not (Test-Path $tokensFullPath)) {
    throw "未找到本机 Token 哈希配置: $tokensFullPath（请先从 configs/policies/tokens.example.yaml 复制并登记哈希）"
}

$argList = @(
    "-m", "canonbase.cli", "serve",
    "--host", $BindHost,
    "--port", "$Port",
    "--projects-dir", $ProjectsDir,
    "--tokens", $TokensFile,
    "--web-dir", $WebDir,
    "--audit-log", $AuditLog
)
if ($AllowRemoteAdmin) {
    $argList += "--allow-remote-admin"
}
$argString = ($argList | ForEach-Object { if ($_ -match '\s') { '"' + $_ + '"' } else { $_ } }) -join " "

Write-Host "[CanonBase] 准备注册常驻网关任务计划："
Write-Host "  TaskName : $TaskName"
Write-Host "  Execute  : $pythonw"
Write-Host "  Arguments: $argString"
Write-Host "  WorkDir  : $resolvedWorkDir"

if (-not (Test-IsAdministrator) -and -not $WhatIfPreference) {
    throw "注册系统开机自启任务计划需要管理员权限，请右键以管理员身份打开 PowerShell 7 后重试（或加 -WhatIf 仅预演）。"
}

$action = New-ScheduledTaskAction -Execute $pythonw -Argument $argString -WorkingDirectory $resolvedWorkDir
$triggerStartup = New-ScheduledTaskTrigger -AtStartup
$triggerLogon = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType S4U -RunLevel Limited

if ($PSCmdlet.ShouldProcess($TaskName, "注册 Windows 任务计划（AtStartup + AtLogOn，断线自动重启 3 次）")) {
    Register-ScheduledTask `
        -TaskName $TaskName `
        -Action $action `
        -Trigger @($triggerStartup, $triggerLogon) `
        -Settings $settings `
        -Principal $principal `
        -Description "大罗洞观（CanonBase）单常驻 FastMCP 多项目知识库网关（监听 ${BindHost}:${Port}）" `
        -Force | Out-Null

    Write-Host "[CanonBase] 任务计划 '$TaskName' 注册成功。"
    if ($StartNow) {
        Start-ScheduledTask -TaskName $TaskName
        Start-Sleep -Seconds 2
        try {
            $probeHost = if ($BindHost -eq "0.0.0.0") { "127.0.0.1" } else { $BindHost }
            $health = Invoke-RestMethod -Uri "http://${probeHost}:${Port}/health" -TimeoutSec 5
            Write-Host "[CanonBase] 健康检查通过: $($health | ConvertTo-Json -Compress)"
        }
        catch {
            Write-Warning "任务已触发，但 /health 暂未响应，请检查 $resolvedWorkDir\data\gateway.stderr.log：$($_.Exception.Message)"
        }
    }
}
