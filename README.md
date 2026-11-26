# Codex Switcher (Windows 版)

在 Windows 上通过图形界面（GUI）或命令行一键切换 Codex 的官方账号和 API 中继。

移植自 [Universeeeeeee/Codex-Switcher](https://github.com/Universeeeeeee/Codex-Switcher)，使用纯 Python 3.11+ 标准库重写核心引擎，无需 WSL、Git Bash、curl 或 sqlite3 CLI，支持打包为独立免安装 `.exe`。

## 核心特性

- **Windows 图形界面（GUI）**：一键点选切换通道、实时查看运行日志、自动刷新当前通道与 Magpie 额度状态、一键打开配置文件和日志目录。
- **固定 `providerId = "main"`**：切换官方账号与中继时始终共用同一个 provider ID，历史会话不会分桶丢失；自动迁移 `state_5.sqlite` 和 `sessions/**/*.jsonl` 中的历史标签。
- **保留 ChatGPT 登录态**：切换到中继时通过 `requires_openai_auth = true` + `experimental_bearer_token` 保留官方登录态；自动留存并按需刷新 OAuth token。
- **自动重启 Windows 桌面端**：支持自动关闭并重新启动本地安装的 `ChatGPT.exe` / `Codex.exe` 或 Microsoft Store 版桌面应用（也可在 `providers.json` 中通过 `appPath` 自定义路径）。
- **完整支持 Magpie 路由模式**：支持 `magpie`、`magpie-status`、`magpie-off`（含配置冲突安全合并回滚）以及 `cc-switch` 状态同步。

## 快速开始

### 方式一：直接运行免安装 `.exe`（推荐）

从 GitHub Releases 下载 `CodexSwitcher-win-x64.zip` 解压后：
- 双击 `dist\CodexSwitcher.exe` 即可打开图形界面（首次运行会自动生成 `%USERPROFILE%\.codex-switcher\providers.json`）。
- 或右键使用 PowerShell 运行 `.\install.ps1` 安装到 `%USERPROFILE%\.codex-switcher` 并创建桌面快捷方式。

### 方式二：从源码运行（需 Python 3.11+）

```powershell
git clone <你的仓库地址>
cd Codex-Switcher-Win

# 直接启动 GUI（无需安装任何第三方 pip 包）
python codex_switcher_gui.py

# 或安装并创建桌面快捷方式
.\install.ps1
```

### 方式三：本地打包单文件 `.exe`

在 Windows 电脑上运行：

```powershell
.\build.ps1
```

打包完成后会生成：
- `dist\CodexSwitcher.exe`（图形界面，无控制台黑框）
- `dist\codex-switch.exe`（命令行工具）

或者推送 `v*` 标签到 GitHub，内置的 `.github/workflows/release-windows.yml` 会自动在 `windows-latest` 上编译并发布 Release。

## 配置说明

配置文件位于 `%USERPROFILE%\.codex-switcher\providers.json`（可在 GUI 右上角点「配置」直接打开）：

- `providerId`：保持 `"main"`，避免会话分桶。
- `proxy`：刷新官方 token 或验证官方通道时优先尝试的代理地址（如 `http://127.0.0.1:7897`，可留空直连）。
- `appPath`：可选，自定义 Codex/ChatGPT 桌面端 `.exe` 路径；留空时自动探测常见安装路径与 Microsoft Store 应用。
- `providers`：按 [providers.example.json](providers.example.json) 填写 `id`、`baseUrl`、`apiKey`、`model`（协议 `responses`）。

## 命令行用法

```powershell
# 切换到官方通道并自动重启桌面端
codex-switch official --restart

# 试运行（只预览改动，不写入任何文件）
codex-switch relay-a --dry-run

# 跳过真实请求验证（秒切）
codex-switch relay-a --no-verify --restart

# Magpie 路由模式
codex-switch magpie --restart
codex-switch magpie-status
codex-switch magpie-off --restart
```

## 许可证

MIT
