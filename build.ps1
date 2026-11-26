#Requires -Version 5.1
<#
.SYNOPSIS
  在 Windows 上将 Codex Switcher 打包为单文件 GUI (.exe) 与 CLI (.exe)
#>

$ErrorActionPreference = "Stop"

$Here = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Here

Write-Host "== 检查 PyInstaller ==" -ForegroundColor Cyan
python -m pip install --upgrade pip pyinstaller

Write-Host "== 运行单元测试 ==" -ForegroundColor Cyan
python -m unittest discover -s tests -v

Write-Host "== 打包 GUI: CodexSwitcher.exe ==" -ForegroundColor Cyan
python -m PyInstaller `
    --noconfirm `
    --clean `
    --onefile `
    --windowed `
    --name CodexSwitcher `
    --add-data "providers.example.json;." `
    codex_switcher_gui.py

Write-Host "== 打包 CLI: codex-switch.exe ==" -ForegroundColor Cyan
python -m PyInstaller `
    --noconfirm `
    --clean `
    --onefile `
    --console `
    --name codex-switch `
    codex_switch.py

Write-Host "== 打包完成 ==" -ForegroundColor Green
Write-Host "  GUI: $Here\dist\CodexSwitcher.exe"
Write-Host "  CLI: $Here\dist\codex-switch.exe"
