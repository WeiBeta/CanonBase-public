<#
.SYNOPSIS
    一次性管理员提权安装脚本：停止临时网关进程，注册 CanonBaseGateway（开机自启，127.0.0.1:18765）与 CanonBaseDailyBackup（每日 11:30，并带错时开机补跑）。
#>
[CmdletBinding()]
param(
    [string]$WorkDir = "C:\Dev\CanonBase",
    [string]$BindHost = "127.0.0.1",
    [int]$Port = 18765,
    [string]$ScheduleTime = "11:30",
    [int]$RetainDailyCount = 14
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$resolvedWorkDir = (Resolve-Path $WorkDir).Path
$logFile = Join-Path $resolvedWorkDir "data\install-elevated.log"
New-Item -ItemType Directory -Force -Path (Split-Path $logFile) | Out-Null

Start-Transcript -Path $logFile -Force | Out-Null
try {
    Set-Location $resolvedWorkDir
    Write-Host "[Install] 开始安装 CanonBase 本机常驻守护与每日热备..."

    $oldProcs = Get-CimInstance Win32_Process | Where-Object {
        $_.Name -eq 'pythonw.exe' -and $_.CommandLine -match 'canonbase\.cli\s+serve' -and $_.CommandLine -match "$Port"
    }
    foreach ($p in $oldProcs) {
        Write-Host "[Install] 停止旧临时网关进程 PID $($p.ProcessId)..."
        Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
    }
    Start-Sleep -Milliseconds 700

    & (Join-Path $resolvedWorkDir "configs\deploy\register-service-task.ps1") `
        -WorkDir $resolvedWorkDir `
        -BindHost $BindHost `
        -Port $Port `
        -StartNow

    & (Join-Path $resolvedWorkDir "configs\deploy\daily-backup.ps1") `
        -WorkDir $resolvedWorkDir `
        -InstallSchedule `
        -ScheduleTime $ScheduleTime `
        -RetainDailyCount $RetainDailyCount

    Write-Host "[Install] 安装全部成功！校验任务清单与健康接口："
    Get-ScheduledTask -TaskName "CanonBase*" | Select-Object TaskName, State | Format-Table -AutoSize
    $health = Invoke-RestMethod -Uri "http://127.0.0.1:${Port}/health" -TimeoutSec 5
    Write-Host "[Install] Health: $($health | ConvertTo-Json -Compress)"
    Write-Host "INSTALL_STATUS=SUCCESS"
}
catch {
    Write-Error $_
    Write-Host "INSTALL_STATUS=FAILED"
    exit 1
}
finally {
    Stop-Transcript | Out-Null
}
