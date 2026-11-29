# SPDX-License-Identifier: AGPL-3.0-only
# CanonBase Primary -> Cloud 24x7 Read-Only Replica Sync Script (Windows PowerShell 7)

param(
    [string]$Project = "demo",
    [string]$RemoteUrl = "http://10.66.0.1:18765",
    [string]$WorkDir = ".",
    [string]$SyncTokenEnv = "CANONBASE_SYNC_TOKEN",
    [switch]$Force,
    [switch]$RegisterTask,
    [int]$IntervalMinutes = 15
)

$ErrorActionPreference = "Stop"
$ResolvedWorkDir = (Resolve-Path $WorkDir).Path

if ($RegisterTask) {
    $ScriptPath = $PSCommandPath
    $TaskName = "CanonBaseCloudSync_$Project"
    $Action = New-ScheduledTaskAction `
        -Execute "pwsh.exe" `
        -Argument "-NoProfile -WindowStyle Hidden -File `"$ScriptPath`" -Project `"$Project`" -RemoteUrl `"$RemoteUrl`" -WorkDir `"$ResolvedWorkDir`" -SyncTokenEnv `"$SyncTokenEnv`""
    $Trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes $IntervalMinutes)
    $Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 5)
    Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Settings $Settings -Force | Out-Null
    Write-Output "[OK] Registered scheduled task '$TaskName' (every $IntervalMinutes min)"
    exit 0
}

Set-Location $ResolvedWorkDir
$PyExe = Join-Path $ResolvedWorkDir ".venv\Scripts\python.exe"
if (-not (Test-Path $PyExe)) {
    throw "Virtualenv Python not found: $PyExe"
}

$ArgsList = @(
    "-m", "canonbase.cli", "sync", "push",
    "--project", $Project,
    "--remote", $RemoteUrl,
    "--sync-token-env", $SyncTokenEnv
)
if ($Force) {
    $ArgsList += "--force"
}

& $PyExe @ArgsList
if ($LASTEXITCODE -ne 0) {
    throw "CanonBase sync push failed with exit code: $LASTEXITCODE"
}
