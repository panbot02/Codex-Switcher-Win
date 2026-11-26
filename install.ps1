#Requires -Version 5.1
<#
.SYNOPSIS
  在 Windows 上安装 Codex Switcher（GUI + CLI）到 %USERPROFILE%\.codex-switcher

.USAGE
  .\install.ps1              # 本地安装（优先使用 dist\ 下的 .exe，否则安装源码并创建快捷方式）
  .\install.ps1 -Build       # 本地使用 PyInstaller 编译单文件 .exe 后安装
#>

param(
    [switch]$Build
)

$ErrorActionPreference = "Stop"

$Here = Split-Path -Parent $MyInvocation.MyCommand.Path
$Root = if ($env:CODEX_SWITCHER_HOME) { $env:CODEX_SWITCHER_HOME } else { Join-Path $env:USERPROFILE ".codex-switcher" }
$BinDir = Join-Path $Root "bin"

New-Item -ItemType Directory -Force -Path $Root, $BinDir, (Join-Path $Root "auth"), (Join-Path $Root "logs"), (Join-Path $Root "backups") | Out-Null

Write-Host "== 1/4 准备程序文件 ==" -ForegroundColor Cyan

if ($Build) {
    & (Join-Path $Here "build.ps1")
}

$DistGui = Join-Path $Here "dist\CodexSwitcher.exe"
$DistCli = Join-Path $Here "dist\codex-switch.exe"
$UseExe = (Test-Path $DistGui) -and (Test-Path $DistCli)

if ($UseExe) {
    Copy-Item -Force $DistGui (Join-Path $BinDir "CodexSwitcher.exe")
    Copy-Item -Force $DistCli (Join-Path $BinDir "codex-switch.exe")
    $ShortcutTarget = Join-Path $BinDir "CodexSwitcher.exe"
    $ShortcutArgs = ""
    Write-Host "   已复制预编译 EXE 到 $BinDir"
} else {
    $Python = (Get-Command python -ErrorAction SilentlyContinue)
    if (-not $Python) { $Python = (Get-Command py -ErrorAction SilentlyContinue) }
    if (-not $Python) {
        Write-Error "未找到预编译 .exe 且系统未安装 Python 3.11+。请先安装 Python 3.11+ 或下载 GitHub Release 中的预编译包。"
        exit 1
    }

    $AppDir = Join-Path $Root "app"
    New-Item -ItemType Directory -Force -Path $AppDir | Out-Null
    Copy-Item -Recurse -Force (Join-Path $Here "codex_switcher") $AppDir
    Copy-Item -Force (Join-Path $Here "codex_switch.py") $AppDir
    Copy-Item -Force (Join-Path $Here "codex_switcher_gui.py") $AppDir
    Copy-Item -Force (Join-Path $Here "providers.example.json") $AppDir

    # 生成 CLI 包装脚本 codex-switch.cmd
    $CliCmd = "@echo off`r`npython `"$AppDir\codex_switch.py`" %*`r`n"
    Set-Content -Path (Join-Path $BinDir "codex-switch.cmd") -Value $CliCmd -Encoding ASCII

    # 查找 pythonw.exe 避免 GUI 启动闪黑框
    $PythonW = (Get-Command pythonw -ErrorAction SilentlyContinue)
    $ShortcutTarget = if ($PythonW) { $PythonW.Source } else { $Python.Source }
    $ShortcutArgs = "`"$AppDir\codex_switcher_gui.py`""
    Write-Host "   已安装 Python 源码到 $AppDir"
}

Write-Host "== 2/4 生成 providers.json ==" -ForegroundColor Cyan
$ProvPath = Join-Path $Root "providers.json"
if (Test-Path $ProvPath) {
    Write-Host "   已存在，保留不动：$ProvPath"
} else {
    Copy-Item (Join-Path $Here "providers.example.json") $ProvPath
    Write-Host "   已从模板创建，请编辑 $ProvPath 填入你的通道与 API Key"
}

Write-Host "== 3/4 创建开始菜单与桌面快捷方式 ==" -ForegroundColor Cyan
try {
    $WshShell = New-Object -ComObject WScript.Shell
    $StartMenu = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\Codex Switcher.lnk"
    $Desktop = Join-Path ([Environment]::GetFolderPath("Desktop")) "Codex Switcher.lnk"

    foreach ($LinkPath in @($StartMenu, $Desktop)) {
        $Shortcut = $WshShell.CreateShortcut($LinkPath)
        $Shortcut.TargetPath = $ShortcutTarget
        if ($ShortcutArgs) { $Shortcut.Arguments = $ShortcutArgs }
        $Shortcut.WorkingDirectory = $Root
        $Shortcut.Description = "Codex Switcher — 一键切换 Codex 官方账号与 API 中继"
        $Shortcut.Save()
    }
    Write-Host "   已创建桌面与开始菜单快捷方式：Codex Switcher"
} catch {
    Write-Warning "创建快捷方式失败（可手动运行）：$_"
}

Write-Host "== 4/4 完成 ==" -ForegroundColor Green
Write-Host ""
Write-Host "下一步:"
Write-Host "  1) 编辑 $ProvPath（填入你的中继 baseUrl、apiKey、model）"
Write-Host "  2) 先在 Codex 桌面端用官方账号登录一次"
Write-Host "  3) 双击桌面「Codex Switcher」打开图形界面，或在终端运行："
Write-Host "     $BinDir\codex-switch official --restart"
Write-Host ""
