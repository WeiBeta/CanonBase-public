<#
.SYNOPSIS
    CanonBase 全项目每日 SQLite Online Backup 不可变快照、隔离恢复演练与定时任务注册脚本。

.DESCRIPTION
    执行流程：
    1. 遍历 configs/projects/*.yaml 全部已注册业务线；
    2. 调用 `uv run canonbase backup create --trigger daily` 通过 SQLite Online Backup API 导出一致性热快照；
    3. 立即调用 `uv run canonbase backup verify` 在隔离临时目录校验 manifest.sha256、PRAGMA integrity_check、外键与行数；
    4. 按 `-RetainDailyCount`（默认保留最近 14 份）清理过期 daily 快照；**严禁触碰 baseline / pre-cutover / manual 等手动或里程碑锚点快照**。

.EXAMPLE
    # 立即执行一次全项目热备 + 隔离复核
    pwsh -File configs/deploy/daily-backup.ps1

.EXAMPLE
    # 仅演练，不删除过期快照
    pwsh -File configs/deploy/daily-backup.ps1 -NoPrune

.EXAMPLE
    # 注册每日上午 11:30 自动执行的 Windows 定时任务（SQLite Online Backup 支持工作时段热备不阻塞读写）
    pwsh -File configs/deploy/daily-backup.ps1 -InstallSchedule -ScheduleTime "11:30"
#>
[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [string]$WorkDir = "C:\Dev\CanonBase",
    [string]$BackupsDir = "backups",
    [ValidateRange(1, 365)]
    [int]$RetainDailyCount = 14,
    [switch]$NoPrune,
    [switch]$InstallSchedule,
    [switch]$UninstallSchedule,
    [string]$ScheduleTaskName = "CanonBaseDailyBackup",
    [string]$ScheduleTime = "11:30"
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$resolvedWorkDir = (Resolve-Path $WorkDir).Path
$scriptFullPath = $PSCommandPath

if ($UninstallSchedule) {
    $existing = Get-ScheduledTask -TaskName $ScheduleTaskName -ErrorAction SilentlyContinue
    if (-not $existing) {
        Write-Host "[CanonBase Backup] 未找到定时任务 '$ScheduleTaskName'。"
        exit 0
    }
    if ($PSCmdlet.ShouldProcess($ScheduleTaskName, "注销每日备份定时任务")) {
        Unregister-ScheduledTask -TaskName $ScheduleTaskName -Confirm:$false
        Write-Host "[CanonBase Backup] 已注销定时任务 '$ScheduleTaskName'。"
    }
    exit 0
}

if ($InstallSchedule) {
    $pwshExe = (Get-Command pwsh -ErrorAction Stop).Source
    $args = "-NoProfile -ExecutionPolicy Bypass -File `"$scriptFullPath`" -WorkDir `"$resolvedWorkDir`" -RetainDailyCount $RetainDailyCount"
    $action = New-ScheduledTaskAction -Execute $pwshExe -Argument $args -WorkingDirectory $resolvedWorkDir
    $trigger = New-ScheduledTaskTrigger -Daily -At $ScheduleTime
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
    $principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType S4U -RunLevel Limited

    if ($PSCmdlet.ShouldProcess($ScheduleTaskName, "注册每日 $ScheduleTime 自动热备与恢复演练任务")) {
        Register-ScheduledTask `
            -TaskName $ScheduleTaskName `
            -Action $action `
            -Trigger $trigger `
            -Settings $settings `
            -Principal $principal `
            -Description "大罗洞观（CanonBase）每日 SQLite Online Backup 热备与隔离完整性复核" `
            -Force | Out-Null
        Write-Host "[CanonBase Backup] 已注册定时任务 '$ScheduleTaskName'（每日 $ScheduleTime 执行）。"
    }
    exit 0
}

$uvExe = (Get-Command uv -ErrorAction Stop).Source
$projectsDir = Join-Path $resolvedWorkDir "configs\projects"
$backupsPath = Join-Path $resolvedWorkDir $BackupsDir
$projectConfigs = @(Get-ChildItem -Path $projectsDir -Filter "*.yaml" -File | Sort-Object Name)

if ($projectConfigs.Count -eq 0) {
    throw "未在 $projectsDir 发现任何项目配置 YAML。"
}

$summary = @()
Push-Location $resolvedWorkDir
try {
    foreach ($cfg in $projectConfigs) {
        $projName = $cfg.BaseName
        Write-Host "[CanonBase Backup] 开始热备项目 '$projName' ($($cfg.Name)) ..."
        $createRaw = & $uvExe run canonbase backup create --config $cfg.FullName --backups-dir $backupsPath --trigger daily
        if ($LASTEXITCODE -ne 0) {
            throw "项目 '$projName' 备份失败（exit=$LASTEXITCODE）"
        }
        $createObj = $createRaw | ConvertFrom-Json
        $snapDir = $createObj.snapshot_dir

        Write-Host "[CanonBase Backup] 执行隔离恢复演练: $snapDir"
        $verifyRaw = & $uvExe run canonbase backup verify --snapshot $snapDir
        if ($LASTEXITCODE -ne 0) {
            throw "项目 '$projName' 快照复核失败（exit=$LASTEXITCODE）: $snapDir"
        }
        $verifyObj = $verifyRaw | ConvertFrom-Json
        if (-not $verifyObj.verified) {
            throw "项目 '$projName' 快照复核返回 verified=false: $snapDir"
        }

        $prunedCount = 0
        if (-not $NoPrune) {
            # 仅按项目前缀精准匹配 *-daily 定时快照，严禁触碰 pre-cutover / baseline / manual 快照
            $dailyDirs = @(
                Get-ChildItem -Path $backupsPath -Directory -Filter "*-${projName}-daily*" |
                    Sort-Object Name -Descending
            )
            if ($dailyDirs.Count -gt $RetainDailyCount) {
                $toRemove = $dailyDirs | Select-Object -Skip $RetainDailyCount
                foreach ($oldDir in $toRemove) {
                    if ($PSCmdlet.ShouldProcess($oldDir.FullName, "清理超出保留数($RetainDailyCount)的旧 daily 快照")) {
                        Remove-Item -Path $oldDir.FullName -Recurse -Force
                        $prunedCount++
                    }
                }
            }
        }

        $summary += [PSCustomObject]@{
            project         = $projName
            snapshot_dir    = $snapDir
            integrity_check = $verifyObj.integrity_check
            fk_issues       = $verifyObj.foreign_key_issues
            pruned_daily    = $prunedCount
        }
    }
}
finally {
    Pop-Location
}

Write-Host "[CanonBase Backup] 全项目热备与恢复演练全部通过："
$summary | Format-Table -AutoSize
