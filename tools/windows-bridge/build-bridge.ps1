# SPDX-License-Identifier: AGPL-3.0-only
# 使用 Windows 内置 .NET Framework 4.8 编译器 (csc.exe) 零外部依赖构建单文件 canonbase-bridge.exe（约 25 KB）
param(
    [string]$OutPath = "dist/bridge/canonbase-bridge.exe"
)

$ErrorActionPreference = "Stop"

$RepoRoot = Resolve-Path (Join-Path $PSScriptRoot "..\..")
$SourceFile = Join-Path $PSScriptRoot "CanonBaseBridge.cs"
$TargetFile = if ([System.IO.Path]::IsPathRooted($OutPath)) { $OutPath } else { Join-Path $RepoRoot $OutPath }
$TargetDir = Split-Path -Parent $TargetFile

$CscCandidates = @(
    "C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe",
    "C:\Windows\Microsoft.NET\Framework\v4.0.30319\csc.exe"
)
$Csc = $CscCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $Csc) {
    throw "未找到 Windows 内置 .NET Framework 4.8 编译器 csc.exe"
}

New-Item -ItemType Directory -Force -Path $TargetDir | Out-Null

& $Csc `
    /nologo `
    /target:exe `
    /platform:anycpu `
    /optimize+ `
    /utf8output `
    /reference:System.dll `
    /reference:System.Core.dll `
    /reference:System.Web.Extensions.dll `
    /out:$TargetFile `
    $SourceFile

if ($LASTEXITCODE -ne 0) {
    throw "csc.exe 编译失败，退出码: $LASTEXITCODE"
}

$Info = Get-Item $TargetFile
$Hash = (Get-FileHash -Algorithm SHA256 -Path $TargetFile).Hash.ToLowerInvariant()
Write-Output ("Built: {0} ({1} bytes, sha256={2})" -f $Info.FullName, $Info.Length, $Hash)
