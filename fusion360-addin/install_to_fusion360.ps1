param(
    [ValidateSet('Junction', 'Copy')]
    [string]$Mode = 'Junction',
    [string]$AddInsDir = (Join-Path $env:APPDATA 'Autodesk\Autodesk Fusion 360\API\AddIns')
)

$ErrorActionPreference = 'Stop'

$sourceDir = Join-Path $PSScriptRoot 'JlcEdaFusionMcad'
if (-not (Test-Path $sourceDir)) {
    throw "未找到 Fusion 360 插件源码目录：$sourceDir"
}

if (-not (Test-Path $AddInsDir)) {
    New-Item -ItemType Directory -Path $AddInsDir -Force | Out-Null
}

$targetDir = Join-Path $AddInsDir 'JlcEdaFusionMcad'

if (Test-Path $targetDir) {
    $item = Get-Item $targetDir -Force
    if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
        cmd /c rmdir "$targetDir" | Out-Null
    }
    else {
        Remove-Item -Path $targetDir -Recurse -Force
    }
}

if ($Mode -eq 'Junction') {
    New-Item -ItemType Junction -Path $targetDir -Target $sourceDir | Out-Null
    Write-Host "[OK] 已通过目录联接 (Junction) 安装 JlcEdaFusionMcad 到：$targetDir" -ForegroundColor Green
}
else {
    Copy-Item -Path $sourceDir -Destination $targetDir -Recurse -Force
    Write-Host "[OK] 已复制安装 JlcEdaFusionMcad 到：$targetDir" -ForegroundColor Green
}

Write-Host ""
Write-Host "后续步骤：" -ForegroundColor Cyan
Write-Host "1. 打开 Autodesk Fusion 360，按 Shift+S 打开「脚本和附加模块」"
Write-Host "2. 切换到「附加模块 (Add-Ins)」页，选中 JlcEdaFusionMcad"
Write-Host "3. 勾选「启动时运行 (Run on Startup)」并点击「运行 (Run)」"
Write-Host "4. 默认监听本地 WebSocket：ws://127.0.0.1:8767"
