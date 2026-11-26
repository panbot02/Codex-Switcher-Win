"""Core switching engine for Codex Switcher (Windows-first, cross-platform Python 3.11+)."""

from __future__ import annotations

import base64
import contextlib
import copy
import dataclasses
import datetime
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Optional

CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
IS_WINDOWS = os.name == "nt"
NO_WINDOW_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0) if IS_WINDOWS else 0


@dataclasses.dataclass
class ProviderInfo:
    id: str
    name: str
    desc: str = ""
    mode: str = "apikey"
    model: str = "gpt-6-astra"
    effort: str = "high"
    base_url: str = ""
    wire_api: str = "responses"
    api_key: str = ""
    auth_file: str = ""


@dataclasses.dataclass
class SwitchOptions:
    dry_run: bool = False
    history: bool = True
    restart: bool = False
    verify: bool = True
    verify_cli: bool = False
    ccswitch: bool = True
    legacy_ids: bool = False


@dataclasses.dataclass
class CurrentStatus:
    current_id: Optional[str]
    status_text: str
    provider_id: str
    model: str
    has_token: bool
    config_missing: bool = False


def _mask_secret(text: str) -> str:
    return re.sub(r"(sk-[A-Za-z0-9]{6})[A-Za-z0-9]+", r"\1***", text)


def _safe_chmod_600(path: Path) -> None:
    if not IS_WINDOWS:
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def _toml_str(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _toml_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return _toml_str(str(value))


def _set_toml_kv(text: str, key: str, value: Optional[str]) -> str:
    pat = re.compile(rf"^{re.escape(key)}\s*=\s*.*$", re.M)
    if value is None:
        return re.sub(rf"^{re.escape(key)}\s*=\s*.*\r?\n?", "", text, count=1, flags=re.M)
    line = f"{key} = {_toml_str(value)}"
    if pat.search(text):
        return pat.sub(lambda _: line, text, count=1)
    mp_pat = re.compile(r"^(model_provider\s*=\s*.*)$", re.M)
    if mp_pat.search(text):
        return mp_pat.sub(lambda m: f"{m.group(1)}\n{line}", text, count=1)
    return f"{line}\n{text}"


def _extract_toml_section(text: str, provider_id: str) -> str:
    out: list[str] = []
    inside = False
    target_header = f"[model_providers.{provider_id}]"
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("["):
            inside = stripped == target_header
            continue
        if inside:
            out.append(line)
    return "\n".join(out)


def _sha256_file(path: Path) -> str:
    if not path.is_file():
        return ""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _expand_path(raw: str) -> Path:
    return Path(os.path.expandvars(os.path.expanduser(raw)))


class CodexSwitcherEngine:
    """Pure-Python switching engine compatible with Windows & POSIX."""

    def __init__(
        self,
        root: Optional[Path] = None,
        codex_dir: Optional[Path] = None,
        ccsw_dir: Optional[Path] = None,
        on_log: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.root = Path(root) if root else _expand_path(
            os.environ.get("CODEX_SWITCHER_HOME") or str(Path.home() / ".codex-switcher")
        )
        self.codex_dir = Path(codex_dir) if codex_dir else _expand_path(
            os.environ.get("CODEX_HOME") or str(Path.home() / ".codex")
        )
        self.ccsw_dir = Path(ccsw_dir) if ccsw_dir else (Path.home() / ".cc-switch")

        self.prov_json = self.root / "providers.json"
        self.cfg_path = self.codex_dir / "config.toml"
        self.auth_path = self.codex_dir / "auth.json"
        self.state_db = self.codex_dir / "state_5.sqlite"
        self.sessions_dir = self.codex_dir / "sessions"
        self.archived_dir = self.codex_dir / "archived_sessions"
        self.official_auth = self.root / "auth" / "official.json"
        self.verify_cache_path = self.root / "verify-cache.json"
        self.ccsw_db = self.ccsw_dir / "cc-switch.db"
        self.ccsw_settings = self.ccsw_dir / "settings.json"

        self.magpie_addr = os.environ.get("MAGPIE_ADDR") or "127.0.0.1:3425"
        self.magpie_base = f"http://{self.magpie_addr}/v1"
        self.magpie_key = os.environ.get("MAGPIE_KEY") or "magpie"
        self.magpie_pid_file = self.root / "magpie.pid"
        self.magpie_log = self.root / "logs" / "magpie-gateway.log"
        self.magpie_catalog = self.root / "magpie-models.json"
        self.magpie_config_dir = self._resolve_magpie_config_dir()

        self._on_log = on_log
        self._log_file = None
        self._log_lock = threading.Lock()
        self._t0 = time.monotonic()

    # ── Logging helpers ────────────────────────────────────────────────────

    def _emit(self, msg: str = "") -> None:
        safe = _mask_secret(msg)
        with self._log_lock:
            if self._log_file is not None:
                try:
                    self._log_file.write(safe + "\n")
                    self._log_file.flush()
                except OSError:
                    pass
            if self._on_log is not None:
                self._on_log(safe + "\n")
            else:
                print(safe, flush=True)

    def _step(self, msg: str) -> None:
        self._emit(f"\n▶ {msg}")

    def _ok(self, msg: str) -> None:
        self._emit(f"  ✅ {msg}")

    def _warn(self, msg: str) -> None:
        self._emit(f"  ⚠️  {msg}")

    def _err(self, msg: str) -> None:
        self._emit(f"  ❌ {msg}")

    def _skip(self, msg: str) -> None:
        self._emit(f"  ⏭  {msg}")

    def _elapsed(self) -> int:
        return int(time.monotonic() - self._t0)

    def _display_path(self, path: Path) -> str:
        home = str(Path.home())
        s = str(path)
        if s.startswith(home):
            return "~" + s[len(home):]
        return s

    # ── Environment & config discovery ─────────────────────────────────────

    def _resolve_magpie_config_dir(self) -> Path:
        if os.environ.get("MAGPIE_CONFIG_DIR"):
            return _expand_path(os.environ["MAGPIE_CONFIG_DIR"])
        if IS_WINDOWS:
            appdata = os.environ.get("APPDATA")
            if appdata and (Path(appdata) / "magpie").exists():
                return Path(appdata) / "magpie"
        xdg = os.environ.get("XDG_CONFIG_HOME")
        if xdg:
            return Path(xdg) / "magpie"
        return Path.home() / ".config" / "magpie"

    def find_magpie_bin(self) -> Optional[Path]:
        candidates: list[Optional[str]] = [
            os.environ.get("MAGPIE_BIN"),
            shutil.which("magpie"),
            str(Path.home() / ".local" / "bin" / ("magpie.exe" if IS_WINDOWS else "magpie")),
        ]
        if IS_WINDOWS:
            local_app = os.environ.get("LOCALAPPDATA", "")
            if local_app:
                candidates.append(str(Path(local_app) / "Magpie" / "magpie.exe"))
                candidates.append(str(Path(local_app) / "Programs" / "magpie" / "magpie.exe"))
        else:
            candidates.append("/Applications/magpie.app/Contents/MacOS/magpie")
        for c in candidates:
            if c and Path(c).is_file():
                return Path(c)
        return None

    def load_providers_config(self) -> dict:
        if not self.prov_json.is_file():
            return {}
        return json.loads(self.prov_json.read_text(encoding="utf-8"))

    def save_providers_config(self, data: dict) -> None:
        self.prov_json.parent.mkdir(parents=True, exist_ok=True)
        self.prov_json.write_text(
            json.dumps(data, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        _safe_chmod_600(self.prov_json)

    @staticmethod
    def _sort_models(models: list[str]) -> list[str]:
        seen: set[str] = set()
        unique: list[str] = []
        for m in models:
            m = m.strip()
            if m and m not in seen:
                seen.add(m)
                unique.append(m)

        def rank(m: str) -> tuple[int, str]:
            low = m.lower()
            if "codex" in low:
                return (0, low)
            if low.startswith("gpt-6") or low.startswith("gpt-5"):
                return (1, low)
            if low.startswith("gpt-4") or low.startswith("o3") or low.startswith("o4"):
                return (2, low)
            if low.startswith("gpt-"):
                return (3, low)
            return (4, low)

        return sorted(unique, key=rank)

    def fetch_models_for_provider(
        self,
        base_url: str,
        api_key: str,
        *,
        proxy: str = "",
        timeout: float = 15.0,
    ) -> list[str]:
        """Fetch available model IDs from an OpenAI-compatible relay endpoint."""
        base = (base_url or "").strip().rstrip("/")
        if not base:
            raise ValueError("该通道未配置 baseUrl")
        if not api_key or api_key == "sk-REPLACE_ME":
            raise ValueError("该通道未配置有效的 apiKey")

        if base.endswith("/v1"):
            urls = [f"{base}/models"]
        else:
            urls = [f"{base}/v1/models", f"{base}/models"]

        headers = {
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
            "User-Agent": "codex-switcher-win/1.1",
        }
        proxies = ["", proxy] if proxy else [""]

        last_err = ""
        for url in urls:
            for px in proxies:
                code, raw, err = self._http_request(
                    url, method="GET", headers=headers, proxy=px, timeout=timeout
                )
                if code == 200:
                    try:
                        payload = json.loads(raw)
                    except Exception as e:
                        last_err = f"返回非 JSON：{e}"
                        continue
                    items: list[str] = []
                    if isinstance(payload, dict):
                        seq = payload.get("data")
                        if not isinstance(seq, list):
                            seq = payload.get("models")
                        if isinstance(seq, list):
                            for item in seq:
                                if isinstance(item, str):
                                    items.append(item)
                                elif isinstance(item, dict):
                                    mid = item.get("id") or item.get("slug") or item.get("name")
                                    if isinstance(mid, str):
                                        items.append(mid)
                    elif isinstance(payload, list):
                        for item in payload:
                            if isinstance(item, str):
                                items.append(item)
                            elif isinstance(item, dict) and isinstance(item.get("id"), str):
                                items.append(item["id"])
                    models = self._sort_models(items)
                    if models:
                        return models
                    last_err = f"{url} 返回了空模型列表"
                elif code != 0:
                    last_err = f"{url} 返回 HTTP {code}"
                    break  # endpoint reachable; no need to retry with proxy for 4xx/5xx
                else:
                    last_err = err or f"无法连接 {url}"
        raise RuntimeError(last_err or "获取模型列表失败")

    def update_provider_model(self, provider_id: str, model: str) -> bool:
        """Update a provider's model field inside providers.json."""
        data = self.load_providers_config()
        updated = False
        for p in data.get("providers", []):
            if p.get("id") == provider_id:
                p["model"] = model
                updated = True
                break
        if updated:
            self.save_providers_config(data)
        return updated

    def fetch_and_save_models(
        self, provider_id: Optional[str] = None
    ) -> dict[str, tuple[list[str], str]]:
        """Fetch models via baseUrl + apiKey and auto-fill providers.json.

        Returns {provider_id: (models_list, selected_model)}.
        """
        data = self.load_providers_config()
        if not data:
            raise FileNotFoundError(f"找不到 {self.prov_json}")
        proxy = os.environ.get("CODEX_SWITCH_PROXY") or data.get("proxy", "") or ""
        providers = data.get("providers", [])
        targets = (
            [p for p in providers if p.get("id") == provider_id]
            if provider_id
            else [p for p in providers if p.get("mode", "apikey") != "chatgpt"]
        )
        if provider_id and not targets:
            raise ValueError(f"providers.json 里没有 id 为 '{provider_id}' 的通道")

        results: dict[str, tuple[list[str], str]] = {}
        changed = False
        for p in targets:
            pid = p.get("id", "")
            base_url = p.get("baseUrl", "")
            api_key = p.get("apiKey", "")
            if not provider_id and (not base_url or not api_key or api_key == "sk-REPLACE_ME"):
                self._skip(f"{p.get('name', pid)}：未配置有效 baseUrl/apiKey，已跳过")
                continue
            self._emit(f"▶ 正在获取「{p.get('name', pid)}」的可用模型（{base_url}）…")
            models = self.fetch_models_for_provider(base_url, api_key, proxy=proxy)
            cur_model = p.get("model", "")
            if cur_model and cur_model in models:
                selected = cur_model
                self._ok(f"获取到 {len(models)} 个模型，当前模型 {selected} 有效（保留不变）")
            else:
                selected = models[0]
                p["model"] = selected
                changed = True
                self._ok(f"获取到 {len(models)} 个模型，已自动写入 model = {selected}")
            results[pid] = (models, selected)

        if changed:
            self.save_providers_config(data)
            self._ok(f"已更新配置文件：{self._display_path(self.prov_json)}")
        return results

    def list_providers(self, include_magpie: bool = True) -> tuple[str, list[ProviderInfo]]:
        data = self.load_providers_config()
        provider_id = data.get("providerId") or "main"
        items: list[ProviderInfo] = []
        for raw in data.get("providers", []):
            items.append(
                ProviderInfo(
                    id=raw.get("id", ""),
                    name=raw.get("name", raw.get("id", "")),
                    desc=raw.get("desc", ""),
                    mode=raw.get("mode", "apikey"),
                    model=raw.get("model", "gpt-6-astra"),
                    effort=raw.get("effort", "high"),
                    base_url=raw.get("baseUrl", ""),
                    wire_api=raw.get("wireApi", "responses"),
                    api_key=raw.get("apiKey", ""),
                    auth_file=raw.get("authFile", ""),
                )
            )
        if include_magpie and not any(p.id == "magpie" for p in items) and self.find_magpie_bin():
            items.append(
                ProviderInfo(
                    id="magpie",
                    name="Magpie 路由",
                    desc="主账号 → georder → xfastapi",
                    mode="magpie",
                    model="gpt-6-astra",
                    base_url=self.magpie_base,
                )
            )
        return provider_id, items

    def inspect_current_status(self) -> CurrentStatus:
        default_pid, providers = self.list_providers(include_magpie=True)
        if not self.cfg_path.is_file():
            return CurrentStatus(
                current_id=None,
                status_text=f"⚠️ 读不到 {self._display_path(self.cfg_path)}",
                provider_id=default_pid,
                model="?",
                has_token=False,
                config_missing=True,
            )
        text = self.cfg_path.read_text(encoding="utf-8", errors="replace")
        try:
            doc = tomllib.loads(text)
            pid = doc.get("model_provider") or default_pid
            model = doc.get("model") or "?"
            sec = (doc.get("model_providers") or {}).get(pid) or {}
            base = sec.get("base_url") or ""
            has_token = "experimental_bearer_token" in sec
        except Exception:
            m_pid = re.search(r'^model_provider\s*=\s*"([^"]+)"', text, re.M)
            pid = m_pid.group(1) if m_pid else default_pid
            block = _extract_toml_section(text, pid)
            m_base = re.search(r'base_url\s*=\s*"([^"]+)"', block)
            base = m_base.group(1) if m_base else ""
            has_token = "experimental_bearer_token" in block
            m_model = re.search(r'^model\s*=\s*"([^"]+)"', text, re.M)
            model = m_model.group(1) if m_model else "?"

        found: Optional[ProviderInfo] = None
        if has_token:
            found = next((p for p in providers if p.base_url == base), None)
        else:
            found = next((p for p in providers if p.mode == "chatgpt"), None)

        bits: list[str] = []
        if found:
            bits.append(found.name)
        bits.append(f"provider {pid}")
        bits.append(f"模型 {model}")
        bits.append("保留 ChatGPT 登录" if has_token else "官方登录")
        return CurrentStatus(
            current_id=found.id if found else None,
            status_text="当前: " + "  ·  ".join(bits),
            provider_id=pid,
            model=model,
            has_token=has_token,
        )

    def ensure_initialized(self, template_path: Optional[Path] = None) -> Path:
        """Ensure ~/.codex-switcher directories and providers.json exist."""
        (self.root / "logs").mkdir(parents=True, exist_ok=True)
        (self.root / "backups").mkdir(parents=True, exist_ok=True)
        (self.root / "auth").mkdir(parents=True, exist_ok=True)
        if not self.prov_json.is_file():
            if template_path and template_path.is_file():
                shutil.copy2(template_path, self.prov_json)
            else:
                default_template = {
                    "providerId": "main",
                    "officialBaseUrl": "https://chatgpt.com/backend-api/codex",
                    "proxy": "http://127.0.0.1:7897",
                    "appPath": "",
                    "appProcessNames": ["ChatGPT.exe", "Codex.exe"],
                    "providers": [
                        {
                            "id": "official",
                            "name": "邮箱登录（官方）",
                            "desc": "ChatGPT 官方账号；模型请求走 chatgpt.com/backend-api/codex",
                            "mode": "chatgpt",
                            "model": "gpt-6-astra",
                            "effort": "high",
                            "authFile": "~/.codex-switcher/auth/official.json",
                        },
                        {
                            "id": "relay-a",
                            "name": "中继 A（示例）",
                            "desc": "任何兼容 OpenAI Responses 的中继；无 ChatGPT 登录也能用",
                            "mode": "apikey",
                            "model": "gpt-6-astra",
                            "effort": "high",
                            "baseUrl": "https://your-relay.example.com",
                            "wireApi": "responses",
                            "apiKey": "sk-REPLACE_ME",
                        },
                    ],
                }
                self.prov_json.write_text(
                    json.dumps(default_template, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )
            _safe_chmod_600(self.prov_json)
        return self.prov_json

    # ── HTTP helper ────────────────────────────────────────────────────────

    def _http_request(
        self,
        url: str,
        *,
        method: str = "GET",
        headers: Optional[dict[str, str]] = None,
        data: Optional[bytes] = None,
        proxy: str = "",
        timeout: float = 20.0,
    ) -> tuple[int, str, str]:
        """Return (http_status_or_0, response_body, error_message)."""
        req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
        handlers = [urllib.request.ProxyHandler({"http": proxy, "https": proxy} if proxy else {})]
        opener = urllib.request.build_opener(*handlers)
        try:
            with opener.open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return int(resp.status), raw, ""
        except urllib.error.HTTPError as e:
            try:
                raw = e.read().decode("utf-8", errors="replace")
            except Exception:
                raw = ""
            return int(e.code), raw, str(e)
        except Exception as e:
            return 0, "", str(e)

    # ── Desktop app restart (Windows & macOS) ──────────────────────────────

    def restart_app(self, cfg_data: Optional[dict] = None) -> None:
        t0 = time.monotonic()
        cfg_data = cfg_data or {}
        if IS_WINDOWS:
            self._restart_app_windows(cfg_data, t0)
        else:
            self._restart_app_macos(t0)

    def _restart_app_windows(self, cfg_data: dict, t0: float) -> None:
        app_path = os.environ.get("CODEX_APP") or cfg_data.get("appPath") or ""
        proc_names = cfg_data.get("appProcessNames") or ["Codex.exe", "ChatGPT.exe"]
        if isinstance(proc_names, str):
            proc_names = [proc_names]

        if app_path:
            exe_name = Path(app_path).name
            if exe_name and exe_name not in proc_names:
                proc_names = [exe_name] + list(proc_names)

        # 1. Check which processes are running and terminate full process trees (/T)
        running = [name for name in proc_names if self._win_process_running(name)]
        for name in running:
            subprocess.run(
                ["taskkill", "/T", "/IM", name],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=NO_WINDOW_FLAGS,
            )

        if running:
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                if not any(self._win_process_running(n) for n in running):
                    break
                time.sleep(0.2)
            for name in running:
                if self._win_process_running(name):
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/IM", name],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        creationflags=NO_WINDOW_FLAGS,
                    )
            time.sleep(0.5)

        # 2. Launch target app
        launch_exe = self._find_windows_app_exe(app_path)
        if launch_exe:
            try:
                os.startfile(str(launch_exe))  # type: ignore[attr-defined]
                elapsed = int(time.monotonic() - t0)
                label = "已重启" if running else "已启动"
                self._ok(f"{launch_exe.stem} {label}（{elapsed}s）")
                return
            except OSError as e:
                self._warn(f"启动 {launch_exe} 失败（{e}），尝试通过开始菜单应用启动…")

        # 3. Fallback: launch Microsoft Store ChatGPT / Codex UWP app via shell:AppsFolder
        aumid = self._find_windows_store_aumid()
        if aumid:
            try:
                subprocess.Popen(
                    ["explorer.exe", f"shell:AppsFolder\\{aumid}"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                elapsed = int(time.monotonic() - t0)
                label = "已重启" if running else "已启动"
                self._ok(f"ChatGPT/Codex 桌面端{label}（{elapsed}s）")
                return
            except OSError as e:
                self._warn(f"通过 Store 启动失败：{e}")

        self._warn("未找到 Codex/ChatGPT 桌面端路径，请手动打开或在 providers.json 中设置 appPath")

    def _win_process_running(self, image_name: str) -> bool:
        try:
            res = subprocess.run(
                ["tasklist", "/FI", f"IMAGENAME eq {image_name}", "/NH"],
                capture_output=True,
                text=True,
                creationflags=NO_WINDOW_FLAGS,
                timeout=5,
            )
            return image_name.lower() in (res.stdout or "").lower()
        except Exception:
            return False

    def _find_windows_app_exe(self, configured: str) -> Optional[Path]:
        if configured:
            p = _expand_path(configured)
            if p.is_file():
                return p
        local_app = os.environ.get("LOCALAPPDATA", "")
        prog_files = os.environ.get("ProgramFiles", "")
        candidates = []
        if local_app:
            candidates += [
                Path(local_app) / "Programs" / "Codex" / "Codex.exe",
                Path(local_app) / "Programs" / "ChatGPT" / "ChatGPT.exe",
                Path(local_app) / "ChatGPT" / "ChatGPT.exe",
                Path(local_app) / "Codex" / "Codex.exe",
            ]
        if prog_files:
            candidates += [
                Path(prog_files) / "Codex" / "Codex.exe",
                Path(prog_files) / "ChatGPT" / "ChatGPT.exe",
            ]
        for c in candidates:
            if c.is_file():
                return c
        return None

    def _find_windows_store_aumid(self) -> Optional[str]:
        ps = (
            "$apps = Get-StartApps; "
            "$hit = $apps | Where-Object { $_.Name -match '^Codex' -or $_.AppID -match 'Codex' } | Select-Object -First 1; "
            "if (-not $hit) { $hit = $apps | Where-Object { $_.Name -match 'ChatGPT' } | Select-Object -First 1 }; "
            "if ($hit) { $hit.AppID }"
        )
        try:
            res = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps],
                capture_output=True,
                text=True,
                creationflags=NO_WINDOW_FLAGS,
                timeout=8,
            )
            aumid = (res.stdout or "").strip()
            return aumid or None
        except Exception:
            return None

    def _restart_app_macos(self, t0: float) -> None:
        app = os.environ.get("CODEX_APP") or "/Applications/ChatGPT.app"
        app_name = Path(app).stem
        bin_path = f"{app}/Contents/MacOS/{app_name}"
        running = subprocess.run(["pgrep", "-f", bin_path], stdout=subprocess.DEVNULL).returncode == 0
        if not running:
            res = subprocess.run(["open", "-a", app], capture_output=True, text=True)
            if res.returncode == 0:
                self._ok("ChatGPT 已启动")
            else:
                self._warn("启动 ChatGPT 失败，请手动打开")
            return
        subprocess.run(
            ["osascript", "-e", f'tell application "{app}" to quit'],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        for _ in range(100):
            if subprocess.run(["pgrep", "-f", bin_path], stdout=subprocess.DEVNULL).returncode != 0:
                break
            time.sleep(0.1)
        if subprocess.run(["pgrep", "-f", bin_path], stdout=subprocess.DEVNULL).returncode == 0:
            subprocess.run(["pkill", "-f", bin_path], stdout=subprocess.DEVNULL)
            time.sleep(0.5)
        for _ in range(8):
            res = subprocess.run(["open", "-a", app], capture_output=True, text=True)
            if res.returncode == 0:
                self._ok(f"ChatGPT 已重启（{int(time.monotonic() - t0)}s）")
                return
            time.sleep(0.5)
        self._warn("已退出但启动失败，请手动打开")

    # ── Magpie helpers ─────────────────────────────────────────────────────

    def _magpie_health(self, magpie_bin: Optional[Path]) -> bool:
        if not magpie_bin or not magpie_bin.is_file():
            return False
        try:
            res = subprocess.run(
                [str(magpie_bin), "healthcheck", "--addr", self.magpie_addr],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=NO_WINDOW_FLAGS,
                timeout=8,
            )
            return res.returncode == 0
        except Exception:
            return False

    def get_magpie_status_text(self) -> str:
        magpie_bin = self.find_magpie_bin()
        if not magpie_bin:
            return ""
        if not self._magpie_health(magpie_bin):
            return "Magpie 网关未运行；当前可继续使用直连 Provider"
        base = f"http://{self.magpie_addr}/v1/magpie/"
        headers = {"Authorization": f"Bearer {self.magpie_key}"}
        lines: list[str] = []
        try:
            code, body, err = self._http_request(base + "usage/requests", headers=headers, timeout=10)
            if code != 200:
                raise RuntimeError(err or f"HTTP {code}")
            rows = json.loads(body).get("rows", [])
            rows = [
                x
                for x in rows
                if x.get("agent") == "codex"
                and x.get("source") != "probe"
                and x.get("kind") != "provider_test"
                and 200 <= x.get("status", 0) < 300
            ]
            row = max(rows, key=lambda x: x.get("t", ""), default={})
            if row:
                lines.append(
                    f"最近完成的 Codex 请求渠道: {row.get('providerName') or row.get('provider')} · "
                    f"{row.get('model')} · {row.get('t')}"
                )
                lines.append(f"会话: {row.get('session') or row.get('native_session') or '未知'}")
                lines.append("以上为网关中的历史记录，不代表当前打开会话的实时渠道")
            else:
                lines.append("最近完成的 Codex 请求渠道: 暂无成功记录")

            code_q, body_q, err_q = self._http_request(base + "quotas", headers=headers, timeout=10)
            if code_q != 200:
                raise RuntimeError(err_q or f"HTTP {code_q}")
            quotas = json.loads(body_q).get("data", [])
            lines.append("额度:")
            for q in quotas:
                windows = q.get("windows") or []
                parts = [
                    f"{w.get('name')}:剩余 {w.get('remaining')}%"
                    for w in windows
                    if w.get("remaining") is not None
                ]
                if q.get("balance"):
                    parts.append("余额 " + str(q["balance"]))
                lines.append(
                    "  " + q.get("name", q.get("provider", "?")) + ": " + (", ".join(parts) or "暂无额度数据")
                )
            return "\n".join(lines)
        except Exception as e:
            return f"无法读取 Magpie 状态：{e}"

    def _run_magpie_status(self) -> int:
        magpie_bin = self.find_magpie_bin()
        if not magpie_bin:
            self._err("找不到 Magpie 可执行文件（请安装 Magpie 或设置 MAGPIE_BIN）")
            return 80
        text = self.get_magpie_status_text()
        self._emit(text)
        return 1 if text.startswith("无法读取 Magpie 状态") else 0

    def _run_magpie_off(self, opts: SwitchOptions) -> int:
        backups_dir = self.root / "backups"
        candidates = sorted(backups_dir.glob("*-magpie/config.toml.before")) if backups_dir.is_dir() else []
        if not candidates:
            self._err("找不到 Magpie 模式备份，无法自动回滚")
            return 75
        latest = candidates[-1]
        latest_dir = latest.parent

        if opts.dry_run:
            self._skip(f"试运行：会恢复 {self._display_path(latest)}")
            return 0

        expected_file = latest_dir / "config.toml.after.sha256"
        expected_hash = expected_file.read_text(encoding="utf-8").strip() if expected_file.is_file() else ""
        current_hash = _sha256_file(self.cfg_path)

        if expected_hash and current_hash == expected_hash:
            shutil.copy2(latest, self.cfg_path)
            self._ok("已恢复 Magpie 之前的 config.toml")
        elif expected_hash:
            try:
                self._merge_restore_magpie_config(latest, self.cfg_path)
                self._ok("检测到配置冲突，仅恢复 Magpie 受控字段，保留其他手动修改")
            except Exception as e:
                self._err(f"配置冲突恢复失败，保留当前 config.toml（{e}）")
                return 77
        else:
            self._err(f"无法安全回滚：缺少配置指纹，请手动比较 {latest} 与当前 config.toml")
            return 76

        # Stop switcher-started magpie process if still running
        if self.magpie_pid_file.is_file():
            pid_str = self.magpie_pid_file.read_text(encoding="utf-8").strip()
            if pid_str.isdigit():
                self._stop_magpie_pid(int(pid_str))

        if opts.restart:
            self.restart_app(self.load_providers_config())
        return 0

    def _merge_restore_magpie_config(self, before_path: Path, current_path: Path) -> None:
        old = before_path.read_text(encoding="utf-8")
        cur = current_path.read_text(encoding="utf-8")
        old_doc = tomllib.loads(old)

        for key in ("model_provider", "model", "model_catalog_json"):
            val = old_doc.get(key)
            cur = _set_toml_kv(cur, key, val if isinstance(val, str) else None)

        sec_pat = re.compile(r"^\[model_providers\.main\]\r?\n(?:[^\[].*\r?\n|\r?\n)*", re.M)
        old_match = sec_pat.search(old)
        cur_match = sec_pat.search(cur)
        if not old_match or not cur_match:
            raise ValueError("备份或当前配置中没有 [model_providers.main]")

        cur_block = cur_match.group(0)
        old_table = old_doc.get("model_providers", {}).get("main", {})
        controlled = (
            "name",
            "wire_api",
            "request_max_retries",
            "stream_max_retries",
            "requires_openai_auth",
            "base_url",
            "experimental_bearer_token",
        )
        for key in controlled:
            pat = re.compile(rf"^{re.escape(key)}\s*=\s*.*\r?\n?", re.M)
            if key in old_table:
                line = f"{key} = {_toml_value(old_table[key])}\n"
                if pat.search(cur_block):
                    cur_block = pat.sub(lambda _: line, cur_block, count=1)
                else:
                    cur_block = cur_block.replace("\n", "\n" + line, 1)
            else:
                cur_block = pat.sub("", cur_block, count=1)

        merged = cur[: cur_match.start()] + cur_block + cur[cur_match.end() :]
        tomllib.loads(merged)
        current_path.write_text(merged, encoding="utf-8")

    def _stop_magpie_pid(self, pid: int) -> None:
        try:
            if IS_WINDOWS:
                res = subprocess.run(
                    ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                    capture_output=True,
                    text=True,
                    creationflags=NO_WINDOW_FLAGS,
                    timeout=5,
                )
                if "magpie" in (res.stdout or "").lower():
                    subprocess.run(
                        ["taskkill", "/F", "/PID", str(pid)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        creationflags=NO_WINDOW_FLAGS,
                    )
                    self.magpie_pid_file.unlink(missing_ok=True)
                    self._ok(f"已停止由 Switcher 启动的 Magpie（pid={pid}）")
            else:
                res = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True)
                if "magpie" in (res.stdout or "") and "serve" in (res.stdout or ""):
                    os.kill(pid, 15)
                    self.magpie_pid_file.unlink(missing_ok=True)
                    self._ok(f"已停止由 Switcher 启动的 Magpie（pid={pid}）")
        except Exception:
            pass

    def _run_magpie_mode(self, ts: str, opts: SwitchOptions) -> int:
        magpie_bin = self.find_magpie_bin()

        self._step("Magpie 模式：检查并启动网关")
        if self._magpie_health(magpie_bin):
            self._ok(f"Magpie 网关已运行（{self.magpie_addr}）")
        else:
            if not magpie_bin:
                self._err("找不到 Magpie 可执行文件（请安装 Magpie 或设置 MAGPIE_BIN）")
                return 70
            if opts.dry_run:
                self._skip(f"试运行：会启动 Magpie 网关（{self.magpie_addr}）")
            else:
                self.magpie_log.parent.mkdir(parents=True, exist_ok=True)
                env = {**os.environ, "MAGPIE_ADDR": self.magpie_addr}
                log_fp = open(self.magpie_log, "a", encoding="utf-8")
                flags = NO_WINDOW_FLAGS | (getattr(subprocess, "DETACHED_PROCESS", 0) if IS_WINDOWS else 0)
                kwargs: dict = {"stdout": log_fp, "stderr": log_fp, "env": env}
                if IS_WINDOWS:
                    kwargs["creationflags"] = flags
                else:
                    kwargs["start_new_session"] = True
                proc = subprocess.Popen([str(magpie_bin), "serve"], **kwargs)
                self.magpie_pid_file.write_text(f"{proc.pid}\n", encoding="utf-8")
                started = False
                for _ in range(60):
                    if self._magpie_health(magpie_bin):
                        self._ok(f"Magpie 网关已启动（pid={proc.pid}，{self.magpie_addr}）")
                        started = True
                        break
                    time.sleep(0.2)
                if not started:
                    self._err(f"Magpie 网关启动失败，请查看 {self._display_path(self.magpie_log)}")
                    return 70

        self._step("同步上游和路由组")
        if not self._magpie_sync(magpie_bin, opts):
            return 71
        if not self._magpie_route(magpie_bin, ts, opts):
            return 72
        if not self._magpie_catalog(opts):
            return 73

        self._step("固定 main Provider 指向 Magpie")
        backup_cfg = self._magpie_config(ts, opts)
        if backup_cfg is False:
            return 74

        self._step("验证")
        if not self._magpie_verify(opts, backup_cfg if isinstance(backup_cfg, Path) else None):
            return 75

        if opts.restart and not opts.dry_run:
            self.restart_app(self.load_providers_config())

        self._emit("═══════════════════════════════════════════════")
        self._emit(f" ✅ Magpie 模式完成（main / gpt-6-astra，网关 {self.magpie_addr}，用时 {self._elapsed()}s）")
        return 0

    def _magpie_sync(self, magpie_bin: Optional[Path], opts: SwitchOptions) -> bool:
        if opts.dry_run:
            self._skip("试运行：会同步 georder/xfastapi 到 Magpie")
            return True
        assert magpie_bin is not None
        try:
            prov = self.load_providers_config()
            saved: dict = {}
            saved_path = self.magpie_config_dir / "providers.json"
            if saved_path.is_file():
                try:
                    saved = {x.get("id"): x for x in json.loads(saved_path.read_text(encoding="utf-8")).get("providers", [])}
                except Exception:
                    saved = {}
            for pid in ("georder", "xfastapi"):
                p = next((x for x in prov.get("providers", []) if x.get("id") == pid), None)
                if not p or not p.get("baseUrl") or not p.get("apiKey"):
                    self._err(f"{pid}: providers.json 缺少 baseUrl/apiKey")
                    return False
                if pid in saved:
                    res = subprocess.run(
                        [str(magpie_bin), "provider", "key", pid, p["apiKey"]],
                        text=True, capture_output=True, timeout=45, creationflags=NO_WINDOW_FLAGS,
                    )
                    if res.returncode == 0 and saved[pid].get("chat", "") != p["baseUrl"]:
                        res = subprocess.run(
                            [str(magpie_bin), "provider", "set", pid, "url=" + p["baseUrl"]],
                            text=True, capture_output=True, timeout=45, creationflags=NO_WINDOW_FLAGS,
                        )
                    if res.returncode == 0:
                        res = subprocess.run(
                            [str(magpie_bin), "provider", "models", pid, "all"],
                            text=True, capture_output=True, timeout=45, creationflags=NO_WINDOW_FLAGS,
                        )
                else:
                    res = subprocess.run(
                        [str(magpie_bin), "provider", "add", pid, "url=" + p["baseUrl"], "key=" + p["apiKey"], "models=gpt-6-astra"],
                        text=True, capture_output=True, timeout=45, creationflags=NO_WINDOW_FLAGS,
                    )
                    if res.returncode == 0:
                        res = subprocess.run(
                            [str(magpie_bin), "provider", "models", pid, "all"],
                            text=True, capture_output=True, timeout=45, creationflags=NO_WINDOW_FLAGS,
                        )
                if res.returncode != 0:
                    detail = (res.stdout + res.stderr).replace(p["apiKey"], "<redacted>")
                    self._err(f"{pid} 同步失败：{detail.strip()}")
                    return False
            self._ok("georder/xfastapi 已同步到 Magpie")
            return True
        except Exception as e:
            self._err(f"georder/xfastapi 同步失败，保留原有 Magpie 配置：{e}")
            return False

    def _magpie_route(self, magpie_bin: Optional[Path], ts: str, opts: SwitchOptions) -> bool:
        if opts.dry_run:
            self._skip("试运行：会确保 group/codex-astra 与 model-map 映射")
            return True
        assert magpie_bin is not None
        models_arg = "models=georder/gpt-6-astra,codex/gpt-6-astra,xfastapi/gpt-6-astra"
        res = subprocess.run(
            [str(magpie_bin), "group", "set", "codex-astra", models_arg, "routing=order", "stays=session"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=NO_WINDOW_FLAGS,
        )
        if res.returncode != 0:
            res = subprocess.run(
                [str(magpie_bin), "group", "add", "Codex Astra", models_arg, "routing=order", "stays=session"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=NO_WINDOW_FLAGS,
            )
            if res.returncode != 0:
                self._err("无法创建或更新 group/codex-astra")
                return False

        route_res = subprocess.run(
            [str(magpie_bin), "group", "codex-astra"],
            capture_output=True, text=True, creationflags=NO_WINDOW_FLAGS,
        )
        if route_res.returncode != 0:
            self._err("无法读取 group/codex-astra")
            return False
        s = route_res.stdout
        expected = ["georder/gpt-6-astra", "codex/gpt-6-astra", "xfastapi/gpt-6-astra"]
        pos = [s.find(x) for x in expected]
        if not re.search(r"routing\s+order", s) or any(x < 0 for x in pos) or pos != sorted(pos):
            self._err("group/codex-astra 成员或顺序校验失败")
            return False

        pl_res = subprocess.run(
            [str(magpie_bin), "plugin", "list", "--json"],
            capture_output=True, text=True, creationflags=NO_WINDOW_FLAGS,
        )
        if pl_res.returncode != 0:
            self._err("无法读取 Magpie 插件状态")
            return False
        d = json.loads(pl_res.stdout)
        specs = [x.get("spec", "") for x in d.get("plugins", [])]
        loaded = d.get("middleware", {})
        installed = any("middleware-model-map" in x or "model-map" in x for x in specs)
        enabled = any("model-map" in x for x in loaded)
        if not installed:
            if subprocess.run([str(magpie_bin), "plugin", "add", "@magpie-community/middleware-model-map"],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=NO_WINDOW_FLAGS).returncode != 0:
                self._err("无法安装 Magpie model-map 插件")
                return False
        elif not enabled:
            if subprocess.run([str(magpie_bin), "plugin", "on", "model-map"],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=NO_WINDOW_FLAGS).returncode != 0:
                self._err("无法启用 Magpie model-map 插件")
                return False

        plugin_opts: dict = {}
        for p in d.get("plugins", []):
            if "model-map" in p.get("spec", ""):
                plugin_opts = p.get("options") or {}
                break
        mapping = (
            dict(plugin_opts["mapping"])
            if isinstance(plugin_opts.get("mapping"), dict)
            else {k: v for k, v in plugin_opts.items() if k != "keep_upstream_name"}
        )
        mapping["gpt-6-astra"] = "codex/gpt-6-astra"
        plugin_opts["mapping"] = mapping

        plugins_json = self.magpie_config_dir / "plugins.json"
        if plugins_json.is_file():
            bk = self.root / "backups" / f"{ts}-magpie" / "plugins.json.before"
            bk.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(plugins_json, bk)

        opts_str = json.dumps(plugin_opts, ensure_ascii=False, separators=(",", ":"))
        if subprocess.run([str(magpie_bin), "plugin", "options", "model-map", opts_str],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=NO_WINDOW_FLAGS).returncode != 0:
            self._err("无法配置 Magpie model-map 插件")
            return False

        self._ok("来源模型已固定：默认 Astra → Codex；georder/xfastapi 按用户选择直连")
        return True

    def _magpie_catalog(self, opts: SwitchOptions) -> bool:
        if opts.dry_run:
            self._skip("试运行：会生成完整模型目录，默认模型为 gpt-6-astra")
            return True
        cache = self.codex_dir / "models_cache.json"
        if not cache.is_file():
            self._err(f"找不到 Codex 模型缓存：{cache}")
            return False
        try:
            data = json.loads(cache.read_text(encoding="utf-8"))
            models = data.get("models", [])
            template = next((m for m in models if m.get("slug") == "gpt-6-astra"), None)
            if template is None:
                self._err("Codex 模型缓存中没有 gpt-6-astra")
                return False
            code, body, err = self._http_request(
                self.magpie_base.rstrip("/") + "/models",
                headers={"Authorization": f"Bearer {self.magpie_key}"},
                timeout=30,
            )
            if code != 200:
                raise RuntimeError(err or f"HTTP {code}")
            remote = json.loads(body).get("data", [])
            known = {m.get("slug") for m in models}
            for own in models:
                own["display_name"] = "内置 · " + (own.get("display_name") or own.get("slug", ""))
            for item in remote:
                slug = item.get("id", "")
                if not slug or slug in known or slug in ("auto/gpt-6-astra", "group/codex-astra"):
                    continue
                if not (slug.startswith("georder/") or slug.startswith("xfastapi/") or slug.startswith("group/")):
                    continue
                clone = copy.deepcopy(template)
                clone["slug"] = slug
                provider = slug.split("/", 1)[0]
                clone["display_name"] = provider + " · " + (item.get("display_name") or slug.split("/", 1)[-1])
                clone["description"] = "Magpie upstream: " + slug
                if item.get("context_window"):
                    clone["context_window"] = item["context_window"]
                models.append(clone)
                known.add(slug)

            def model_order(m: dict) -> tuple:
                slug = m.get("slug", "")
                source, name = slug.split("/", 1) if "/" in slug else ("codex", slug)
                preferred = {"gpt-6.1-sol": 0, "gpt-6-astra": 1}
                return (
                    0 if name in preferred else 1,
                    {"codex": 0, "georder": 1, "xfastapi": 2}.get(source, 3),
                    preferred.get(name, 2),
                    m.get("display_name", ""),
                )

            models.sort(key=model_order)
            for priority, model in enumerate(models):
                model["priority"] = priority

            self.magpie_catalog.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".magpie-models-", dir=str(self.magpie_catalog.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump({"models": models}, f, ensure_ascii=False, separators=(",", ":"))
                    f.write("\n")
                _safe_chmod_600(Path(tmp))
                os.replace(tmp, self.magpie_catalog)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            self._ok("Codex 模型目录已包含内置模型和 Magpie 上游模型（默认 gpt-6-astra）")
            return True
        except Exception as e:
            self._err(f"生成 Codex 模型目录失败，保留原有目录：{e}")
            return False

    def _magpie_config(self, ts: str, opts: SwitchOptions) -> Path | bool | None:
        if not self.cfg_path.is_file():
            self._err(f"找不到 {self.cfg_path}")
            return False
        try:
            t = self.cfg_path.read_text(encoding="utf-8")
            t = _set_toml_kv(t, "model_provider", "main")
            t = _set_toml_kv(t, "model", "gpt-6-astra")
            t = _set_toml_kv(t, "model_catalog_json", str(self.magpie_catalog))
            t = re.sub(r"^\[model_providers\.main\]\r?\n(?:[^\[].*\r?\n|\r?\n)*", "", t, flags=re.M)
            t = (
                t.rstrip("\r\n")
                + "\n\n[model_providers.main]\n"
                + "\n".join(
                    [
                        'name = "main"',
                        'wire_api = "responses"',
                        "request_max_retries = 10",
                        "stream_max_retries = 10",
                        "requires_openai_auth = true",
                        f"base_url = {_toml_str(self.magpie_base)}",
                        f"experimental_bearer_token = {_toml_str(self.magpie_key)}",
                    ]
                )
                + "\n"
            )
            parsed = tomllib.loads(t)
            if parsed.get("model_provider") != "main":
                raise ValueError("model_provider 不是 main")
            if parsed.get("model_providers", {}).get("main", {}).get("base_url") != self.magpie_base:
                raise ValueError("main Provider base_url 不正确")
        except Exception as e:
            self._err(f"生成 Magpie config.toml 失败，保留原始配置：{e}")
            return False

        if self.cfg_path.read_text(encoding="utf-8") == t:
            self._ok("Codex 已经指向 Magpie（main / gpt-6-astra）")
            return None
        if opts.dry_run:
            self._skip("试运行：会更新 [model_providers.main] 指向 Magpie")
            return None

        bk = self.root / "backups" / f"{ts}-magpie"
        bk.mkdir(parents=True, exist_ok=True)
        before_cfg = bk / "config.toml.before"
        shutil.copy2(self.cfg_path, before_cfg)
        if self.auth_path.is_file():
            shutil.copy2(self.auth_path, bk / "auth.json.before")
        self.cfg_path.write_text(t, encoding="utf-8")
        (bk / "config.toml.after.sha256").write_text(_sha256_file(self.cfg_path) + "\n", encoding="utf-8")
        self._ok("config.toml 已更新（main → Magpie · gpt-6-astra）")
        return before_cfg

    def _magpie_verify(self, opts: SwitchOptions, backup_cfg: Optional[Path]) -> bool:
        if not opts.verify:
            self._skip("按参数跳过 Magpie 请求验证")
            return True
        if opts.dry_run:
            self._skip("试运行：会发送一条 gpt-6-astra 最小请求")
            return True
        body = json.dumps(
            {"model": "gpt-6-astra", "input": "Reply with exactly MAGPIE_OK.", "store": False, "max_output_tokens": 16}
        ).encode("utf-8")
        code, raw, err = self._http_request(
            self.magpie_base.rstrip("/") + "/responses",
            method="POST",
            headers={"Authorization": f"Bearer {self.magpie_key}", "Content-Type": "application/json"},
            data=body,
            timeout=60,
        )
        ok = False
        if code == 200:
            try:
                data = json.loads(raw)
                text = "".join(x.get("text", "") for o in data.get("output", []) for x in o.get("content", []))
                ok = "MAGPIE_OK" in text
            except Exception:
                ok = "MAGPIE_OK" in raw
        if not ok:
            self._err(f"Magpie Responses 验证失败（HTTP {code} {err}）")
            if backup_cfg and backup_cfg.is_file():
                shutil.copy2(backup_cfg, self.cfg_path)
                self._warn("已回滚本次 Magpie 配置修改")
            return False
        self._ok("Magpie Responses 验证成功")
        return True

    # ── Direct switching helpers ───────────────────────────────────────────

    @staticmethod
    def _jwt_exp(auth_data: Optional[dict]) -> int:
        try:
            tok = (auth_data or {})["tokens"]["access_token"]
            seg = tok.split(".")[1]
            seg += "=" * (-len(seg) % 4)
            return int(json.loads(base64.urlsafe_b64decode(seg)).get("exp", 0))
        except Exception:
            return 0

    def _refresh_auth_json(self, proxy: str) -> Optional[str]:
        try:
            auth_data = json.loads(self.auth_path.read_text(encoding="utf-8"))
            rt = auth_data["tokens"]["refresh_token"]
            if not rt:
                return None
        except Exception:
            return None

        payload = json.dumps(
            {"client_id": CLIENT_ID, "grant_type": "refresh_token", "refresh_token": rt}
        ).encode("utf-8")
        candidates = [proxy, ""] if proxy else [""]
        resp_data = None
        for px in candidates:
            code, raw, _ = self._http_request(
                "https://auth.openai.com/oauth/token",
                method="POST",
                headers={"Content-Type": "application/json"},
                data=payload,
                proxy=px,
                timeout=20,
            )
            if code == 200:
                try:
                    resp_data = json.loads(raw)
                    break
                except Exception:
                    pass
        if not resp_data or "access_token" not in resp_data:
            return None

        tokens = auth_data.setdefault("tokens", {})
        for k in ("id_token", "access_token", "refresh_token"):
            if k in resp_data:
                tokens[k] = resp_data[k]
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        auth_data["last_refresh"] = now_utc.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        self.auth_path.write_text(json.dumps(auth_data, indent=2), encoding="utf-8")
        _safe_chmod_600(self.auth_path)

        exp_ts = self._jwt_exp(auth_data)
        if not exp_ts:
            return None
        return datetime.datetime.fromtimestamp(exp_ts).strftime("%Y-%m-%d %H:%M")

    def _build_desired_config(
        self,
        *,
        pid: str,
        mode: str,
        model: str,
        effort: str,
        base: str,
        official_base: str,
        wire: str,
        key: str,
        has_chatgpt: bool,
        legacy: bool,
    ) -> str:
        t = self.cfg_path.read_text(encoding="utf-8")
        # Remove deprecated key
        t = re.sub(r"^disable_response_storage\s*=\s*.*\r?\n?", "", t, flags=re.M)
        # Remove magpie's own catalog line if present
        catalog_escaped = re.escape(_toml_str(str(self.magpie_catalog)))
        t = re.sub(rf"^model_catalog_json\s*=\s*{catalog_escaped}\r?\n?", "", t, flags=re.M)

        t = _set_toml_kv(t, "model_provider", pid)
        t = _set_toml_kv(t, "model", model)
        t = _set_toml_kv(t, "model_reasoning_effort", effort)

        # Rewrite [model_providers.*] blocks while keeping everything else intact
        t = re.sub(r"^\[model_providers\.[^\]]+\]\r?\n(?:[^\[].*\r?\n|\r?\n)*", "", t, flags=re.M)

        if not (legacy and mode == "chatgpt"):
            fields = [
                f"name = {_toml_str(pid)}",
                f"wire_api = {_toml_str(wire)}",
                "request_max_retries = 10",
                "stream_max_retries = 10",
                f"requires_openai_auth = {'true' if has_chatgpt else 'false'}",
            ]
            if mode == "chatgpt":
                fields.append(f"base_url = {_toml_str(official_base)}")
            else:
                fields.append(f"base_url = {_toml_str(base)}")
                fields.append(f"experimental_bearer_token = {_toml_str(key)}")
            t = t.rstrip("\r\n") + f"\n\n[model_providers.{pid}]\n" + "\n".join(fields) + "\n"

        # Validate generated TOML
        parsed = tomllib.loads(t)
        assert parsed["model_provider"] == pid, "model_provider 未生效"
        assert parsed["model"] == model, "model 未生效"
        if not (legacy and mode == "chatgpt"):
            sec = parsed["model_providers"][pid]
            assert sec["wire_api"] == wire
            if mode == "chatgpt":
                assert sec["base_url"] == official_base and "experimental_bearer_token" not in sec
            else:
                assert sec["base_url"] == base and sec["experimental_bearer_token"] == key
        return t

    def _migrate_history_files(self, provider_id: str) -> None:
        other_ids = [x for x in ("openai", "custom", "magpie") if x != provider_id]
        if not other_ids:
            return
        alt = "|".join(re.escape(x) for x in other_ids)
        pat_mp = re.compile(rf'"model_provider":"(?:{alt})"')
        pat_mpid = re.compile(rf'"model_provider_id":"(?:{alt})"')
        rep_mp = f'"model_provider":"{provider_id}"'
        rep_mpid = f'"model_provider_id":"{provider_id}"'

        for base_dir in (self.sessions_dir, self.archived_dir):
            if not base_dir.is_dir():
                continue
            for file_path in base_dir.rglob("*"):
                if not file_path.is_file():
                    continue
                try:
                    content = file_path.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    continue
                if not (pat_mp.search(content) or pat_mpid.search(content)):
                    continue
                updated = pat_mp.sub(rep_mp, content)
                updated = pat_mpid.sub(rep_mpid, updated)
                if updated != content:
                    file_path.write_text(updated, encoding="utf-8")

    def _sync_ccswitch(self, target: str) -> bool:
        cfg_text = self.cfg_path.read_text(encoding="utf-8")
        m = re.search(r'^model_provider\s*=\s*"([^"]+)"', cfg_text, re.M)
        pid = m.group(1) if m else ""
        blk = _extract_toml_section(cfg_text, pid)
        m_base = re.search(r'base_url\s*=\s*"([^"]+)"', blk)
        base = m_base.group(1) if m_base else ""

        with contextlib.closing(sqlite3.connect(self.ccsw_db)) as db:
            rows = db.execute(
                "SELECT id, name, settings_config FROM providers WHERE app_type='codex'"
            ).fetchall()
            row_id = None
            for rid, name, sc in rows:
                try:
                    c = json.loads(sc)
                except Exception:
                    continue
                if base and base in (c.get("config") or ""):
                    row_id = rid
                    break
            if row_id is None:
                for rid, name, _sc in rows:
                    if name and target.lower() in name.lower():
                        row_id = rid
                        break
            if row_id is None:
                return False

            settings: dict = {}
            if self.ccsw_settings.is_file():
                try:
                    settings = json.loads(self.ccsw_settings.read_text(encoding="utf-8"))
                except Exception:
                    settings = {}
            if settings.get("currentProviderCodex") != row_id:
                settings["currentProviderCodex"] = row_id
                try:
                    self.ccsw_settings.write_text(
                        json.dumps(settings, indent=2, ensure_ascii=False), encoding="utf-8"
                    )
                except OSError:
                    pass

            db.execute("UPDATE providers SET is_current=0 WHERE app_type='codex'")
            db.execute("UPDATE providers SET is_current=1 WHERE app_type='codex' AND id=?", (row_id,))
            auth = json.loads(self.auth_path.read_text(encoding="utf-8")) if self.auth_path.is_file() else {}
            r = db.execute(
                "SELECT settings_config FROM providers WHERE app_type='codex' AND id=?", (row_id,)
            ).fetchone()
            if r:
                c = json.loads(r[0])
                c["config"] = cfg_text
                c["auth"] = auth
                db.execute(
                    "UPDATE providers SET settings_config=? WHERE app_type='codex' AND id=?",
                    (json.dumps(c), row_id),
                )
            db.commit()
        return True

    def _verify_fingerprint(self) -> str:
        tok = b""
        try:
            tok = json.loads(self.auth_path.read_text(encoding="utf-8"))["tokens"]["access_token"].encode("utf-8")
        except Exception:
            pass
        return hashlib.sha256(self.cfg_path.read_bytes() + tok).hexdigest()

    def _cache_hit_seconds(self, target: str) -> Optional[int]:
        if not self.verify_cache_path.is_file():
            return None
        try:
            c = json.loads(self.verify_cache_path.read_text(encoding="utf-8")).get(target) or {}
            age = time.time() - c.get("at", 0)
            if c.get("fp") == self._verify_fingerprint() and c.get("ok") and age < 120:
                return int(age)
        except Exception:
            pass
        return None

    def _write_verify_cache(self, target: str) -> None:
        try:
            data = {}
            if self.verify_cache_path.is_file():
                try:
                    data = json.loads(self.verify_cache_path.read_text(encoding="utf-8"))
                except Exception:
                    data = {}
            data[target] = {"fp": self._verify_fingerprint(), "at": time.time(), "ok": True}
            self.verify_cache_path.write_text(json.dumps(data), encoding="utf-8")
            _safe_chmod_600(self.verify_cache_path)
        except Exception:
            pass

    def _verify_http(
        self, *, mode: str, base_url: str, model: str, effort: str, api_key: str, proxy: str
    ) -> tuple[str, float, str]:
        url = base_url.rstrip("/") + "/responses"
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if mode == "chatgpt":
            try:
                tok = json.loads(self.auth_path.read_text(encoding="utf-8"))["tokens"]
                headers["Authorization"] = "Bearer " + tok["access_token"]
                headers["chatgpt-account-id"] = tok["account_id"]
            except Exception as e:
                return "AUTH", 0.0, f"登录态读取失败：{e}"
            headers["OpenAI-Beta"] = "responses=experimental"
            headers["originator"] = "codex_cli_rs"
        else:
            if not api_key:
                return "FAIL", 0.0, "该通道没有 apiKey"
            headers["Authorization"] = "Bearer " + api_key

        body = json.dumps(
            {
                "model": model,
                "instructions": "You are a helpful assistant.",
                "input": [
                    {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "Reply with exactly: OK"}],
                    }
                ],
                "stream": True,
                "store": False,
                "reasoning": {"effort": effort, "summary": "auto"},
                "include": ["reasoning.encrypted_content"],
            }
        ).encode("utf-8")

        candidates = [proxy, "", proxy, ""] if (mode == "chatgpt" and proxy) else ["", ""]
        t0 = time.monotonic()
        code, raw, err = 0, "", ""
        for px in candidates:
            code, raw, err = self._http_request(
                url, method="POST", headers=headers, data=body, proxy=px, timeout=20
            )
            if code != 0:
                break
        secs = time.monotonic() - t0

        def snippet(s: str, n: int = 140) -> str:
            return re.sub(r"\s+", " ", str(s)).strip()[:n]

        def msg_from(text: str) -> str:
            m = re.search(r'"message"\s*:\s*"((?:[^"\\]|\\.)*)"', text or "")
            if m:
                try:
                    return json.loads('"' + m.group(1) + '"')
                except Exception:
                    return m.group(1)
            return ""

        ok = ('"text":"OK"' in raw) or ('"delta":"OK"' in raw) or ('"output_text":"OK"' in raw)
        if code == 200 and ok:
            return "OK", secs, model
        low = raw.lower()
        busy = any(
            k in low
            for k in (
                "daily_limit",
                "usage_limit",
                "quota",
                "at capacity",
                "service_unavailable",
                "overloaded",
                "rate limit",
            )
        )
        if code == 200:
            return ("QUOTA" if busy else "FAIL"), secs, snippet(msg_from(raw) or raw)
        msg = msg_from(raw) or err
        if code == 401:
            return "AUTH", secs, f"HTTP 401：{snippet(msg)}"
        if code == 0:
            return "UNVERIFIED", secs, snippet(err or "网络/代理不通")
        return ("QUOTA" if busy else "FAIL"), secs, f"HTTP {code}：{snippet(msg)}"

    def _apply_verify_result(self, target: str, status: str, secs: float, msg: str) -> int:
        if status == "OK":
            self._ok(f"真实请求成功（模型回复 OK，{secs:.1f}s）—— 该通道当前可用")
            self._write_verify_cache(target)
            return 0
        if status == "QUOTA":
            self._err(f"上游额度/容量问题：{msg}")
            self._warn("配置已写好，但该通道现在发不出正常请求；可换通道或稍后重试")
            return 2
        if status == "AUTH":
            self._warn(f"验证失败（登录态可能过期）：{msg}")
            return 3
        if status == "UNVERIFIED":
            self._warn(f"验证没发出去（网络/代理不稳），本次不做结论：{msg}")
            return 0
        self._warn(f"验证未通过（{secs:.1f}s）：{msg}")
        return 1

    def _verify_cli(self) -> int:
        codex_bin = os.environ.get("CODEX_CLI") or shutil.which("codex")
        if not codex_bin:
            self._warn("找不到 codex CLI 可执行文件，跳过 CLI 验证")
            return 1
        t0 = time.monotonic()
        tmp_dir = tempfile.gettempdir()
        res = subprocess.run(
            [
                codex_bin,
                "exec",
                "--ephemeral",
                "-s",
                "read-only",
                "-C",
                tmp_dir,
                "--skip-git-repo-check",
                "--json",
                "Reply with exactly: OK",
            ],
            cwd=tmp_dir,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            creationflags=NO_WINDOW_FLAGS,
        )
        secs = int(time.monotonic() - t0)
        out = (res.stdout or "") + "\n" + (res.stderr or "")
        if '"text":"OK"' in out:
            self._ok(f"真实请求成功（模型回复 OK，{secs}s）—— 该通道当前可用")
            return 0
        if re.search(r"DAILY_LIMIT|USAGE_LIMIT|quota", out, re.I):
            self._err("上游额度已用尽（DAILY_LIMIT_EXCEEDED）—— 配置已写好，但该通道现在发不出请求")
            self._warn("可切到另一个通道，或等额度重置")
            return 2
        self._warn(f"验证未通过（{secs}s），关键输出：")
        for line in out.splitlines():
            if '"message"' in line or '"type":"error"' in line:
                self._emit("       " + _mask_secret(line))
        return 1

    # ── Main entry point ───────────────────────────────────────────────────

    def run(self, target: str, opts: Optional[SwitchOptions] = None) -> int:
        opts = opts or SwitchOptions()
        self._t0 = time.monotonic()
        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        (self.root / "logs").mkdir(parents=True, exist_ok=True)
        (self.root / "backups").mkdir(parents=True, exist_ok=True)
        (self.root / "auth").mkdir(parents=True, exist_ok=True)
        log_path = self.root / "logs" / f"{ts}-{target}.log"

        try:
            self._log_file = open(log_path, "a", encoding="utf-8")
        except OSError:
            self._log_file = None

        try:
            if target == "magpie-status":
                return self._run_magpie_status()
            if target == "magpie-off":
                return self._run_magpie_off(opts)
            if target == "magpie":
                return self._run_magpie_mode(ts, opts)
            return self._run_direct_switch(target, ts, log_path, opts)
        finally:
            if self._log_file is not None:
                try:
                    self._log_file.close()
                except OSError:
                    pass
                self._log_file = None

    def _run_direct_switch(self, target: str, ts: str, log_path: Path, opts: SwitchOptions) -> int:
        if not self.prov_json.is_file():
            self._err(f"找不到 {self.prov_json}")
            self._err("请复制 providers.example.json 为 providers.json 并填写你的通道后再试")
            return 65

        cfg_data = self.load_providers_config()
        fixed_id = cfg_data.get("providerId") or "main"
        official_base = cfg_data.get("officialBaseUrl") or "https://chatgpt.com/backend-api/codex"
        proxy_cfg = cfg_data.get("proxy", "")
        proxy = os.environ.get("CODEX_SWITCH_PROXY") or proxy_cfg or ""

        raw_prov = next((p for p in cfg_data.get("providers", []) if p.get("id") == target), None)
        if not raw_prov:
            self._err(f"providers.json 里没有 id 为 '{target}' 的通道")
            avail = ", ".join(p.get("id", "") for p in cfg_data.get("providers", []))
            self._emit(f"  可用: {avail}")
            return 65

        p_name = raw_prov.get("name", target)
        p_mode = raw_prov.get("mode", "apikey")
        p_model = raw_prov.get("model", "gpt-6-astra")
        p_effort = raw_prov.get("effort", "high")
        p_base = raw_prov.get("baseUrl", "")
        p_wire = raw_prov.get("wireApi", "responses")
        p_key = raw_prov.get("apiKey", "")
        p_auth_file = _expand_path(raw_prov["authFile"]) if raw_prov.get("authFile") else self.official_auth

        if opts.legacy_ids:
            provider_id = "openai" if p_mode == "chatgpt" else "custom"
        else:
            provider_id = fixed_id

        head_backend = f"官方后端 {official_base}" if p_mode == "chatgpt" else f"中继 {p_base}"

        self._emit("═══════════════════════════════════════════════")
        self._emit(f" Codex 切换 -> {p_name}    {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        bucket_note = "（固定 → 会话不分桶）" if not opts.legacy_ids else ""
        self._emit(f" provider={provider_id}{bucket_note} · {p_model} / {p_effort} · {head_backend}")
        if opts.dry_run:
            self._emit(" 模式: 试运行（不写入任何文件）")
        if opts.legacy_ids:
            self._emit(" 模式: 旧双 id（会产生分桶）")
        self._emit("═══════════════════════════════════════════════")

        # ── 1) 检查 & 备份 ────────────────────────────────────────────────
        self._step("1/3 检查 & 备份")
        if not self.cfg_path.is_file():
            self._err(f"找不到 {self.cfg_path}")
            return 66

        try:
            cur_doc = tomllib.loads(self.cfg_path.read_text(encoding="utf-8"))
        except Exception as e:
            self._err(f"config.toml 解析失败：{e}")
            return 66

        cur_provider = cur_doc.get("model_provider", "(未设置)")
        cur_defined = list((cur_doc.get("model_providers") or {}).keys())
        cur_broken = (cur_provider not in ("openai", "(未设置)")) and (cur_provider not in cur_defined)

        cur_auth_data = None
        if self.auth_path.is_file():
            try:
                cur_auth_data = json.loads(self.auth_path.read_text(encoding="utf-8"))
            except Exception:
                cur_auth_data = None
        cur_mode = (cur_auth_data or {}).get("auth_mode", "?")

        cur_total = 0
        hist_diff = 0
        if self.state_db.is_file():
            try:
                with contextlib.closing(sqlite3.connect(self.state_db)) as conn:
                    row = conn.execute("SELECT COUNT(*) FROM threads;").fetchone()
                    cur_total = int(row[0]) if row else 0
                    if opts.history:
                        row2 = conn.execute(
                            "SELECT COUNT(*) FROM threads WHERE model_provider <> ?;", (provider_id,)
                        ).fetchone()
                        hist_diff = int(row2[0]) if row2 else 0
            except Exception:
                pass
        hist_needs = opts.history and hist_diff > 0

        self._ok(f"config.toml 可解析 · 当前 provider={cur_provider} / auth={cur_mode} · 会话 {cur_total} 条")
        if cur_broken:
            self._warn(f'破损状态：model_provider = "{cur_provider}" 但没有 [model_providers.{cur_provider}] 段')
            self._warn("（这正是 Codex 报 'Model provider not found' 的原因）→ 本次切换会修好它")

        has_chatgpt = p_auth_file.is_file() or (cur_mode == "chatgpt")

        snap_data = None
        if p_auth_file.is_file():
            try:
                snap_data = json.loads(p_auth_file.read_text(encoding="utf-8"))
            except Exception:
                snap_data = None

        cur_exp = self._jwt_exp(cur_auth_data)
        snap_exp = self._jwt_exp(snap_data)
        if p_mode == "chatgpt" and not snap_data and cur_mode != "chatgpt":
            self._err(f"找不到 ChatGPT 登录态快照 {p_auth_file}")
            self._err("请先在 Codex 桌面端用官方账号登录一次，再运行本工具切换（会自动留存快照）")
            return 67

        if p_mode == "chatgpt":
            auth_choice = "current" if cur_exp >= snap_exp else "snapshot"
            chosen_exp = max(cur_exp, snap_exp)
            need_refresh = not (chosen_exp and chosen_exp - time.time() > 86400)
            chosen_auth = self.auth_path if auth_choice == "current" else p_auth_file
        else:
            auth_choice = "none"
            chosen_exp = cur_exp
            need_refresh = False
            chosen_auth = None
        token_days = round((chosen_exp - time.time()) / 86400, 1) if chosen_exp else 0.0

        try:
            desired_cfg = self._build_desired_config(
                pid=provider_id,
                mode=p_mode,
                model=p_model,
                effort=p_effort,
                base=p_base,
                official_base=official_base,
                wire=p_wire,
                key=p_key,
                has_chatgpt=has_chatgpt,
                legacy=opts.legacy_ids,
            )
        except Exception as e:
            self._err(f"config.toml 生成失败：{e}")
            return 68

        same_cfg = self.cfg_path.read_text(encoding="utf-8") == desired_cfg

        # 已经在目标通道？秒退
        noop = False
        if same_cfg and not hist_needs and not need_refresh:
            if p_mode == "chatgpt" and auth_choice == "current":
                noop = True
            if p_mode != "chatgpt" and cur_mode == "chatgpt":
                noop = True

        if noop:
            if opts.dry_run:
                self._skip("试运行：已处于目标通道，无改动")
                self._emit("═══════════════════════════════════════════════")
                self._emit(" 试运行结束（未写入任何文件）")
                return 0
            self._ok(f"已是「{p_name}」，无需切换")
            self._emit("═══════════════════════════════════════════════")
            self._emit(f" ✅ 无需切换（用时 {self._elapsed()}s）")
            return 0

        # 备份
        bk_dir = self.root / "backups" / f"{ts}-{target}"
        if opts.dry_run:
            extra = " + state 库" if hist_needs else ""
            self._skip(f"试运行：跳过备份（真跑时会备份 config/auth{extra}）")
        else:
            bk_dir.mkdir(parents=True, exist_ok=True)
            if self.cfg_path.is_file():
                shutil.copy2(self.cfg_path, bk_dir / "config.toml.before")
            if self.auth_path.is_file():
                shutil.copy2(self.auth_path, bk_dir / "auth.json.before")
            if hist_needs and self.state_db.is_file():
                with contextlib.closing(sqlite3.connect(self.state_db)) as src, contextlib.closing(
                    sqlite3.connect(bk_dir / "state_5.sqlite.before")
                ) as dst:
                    src.backup(dst)
                self._ok(f"已备份 config/auth/state 库 → {self._display_path(bk_dir)}")
            else:
                self._ok(f"已备份 config/auth → {self._display_path(bk_dir)}")
            # Keep last 15 backups
            all_bks = sorted(
                (d for d in (self.root / "backups").iterdir() if d.is_dir()),
                key=lambda d: d.stat().st_mtime,
                reverse=True,
            )
            for old_bk in all_bks[15:]:
                shutil.rmtree(old_bk, ignore_errors=True)

        # ── 2) 应用 ───────────────────────────────────────────────────────
        self._step("2/3 应用")

        # 2a) 登录态
        if p_mode == "chatgpt":
            assert chosen_auth is not None
            if opts.dry_run:
                if need_refresh:
                    self._skip("试运行：会恢复登录态快照并刷新 token")
                else:
                    self._skip(f"试运行：登录态 token 剩余 {token_days} 天，无需刷新")
            else:
                if need_refresh:
                    if chosen_auth != self.auth_path and chosen_auth.is_file():
                        shutil.copy2(chosen_auth, self.auth_path)
                        _safe_chmod_600(self.auth_path)
                    exp_str = self._refresh_auth_json(proxy)
                    if exp_str:
                        self._ok(f"登录态 token 已刷新（到期 {exp_str}）")
                        p_auth_file.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(self.auth_path, p_auth_file)
                        _safe_chmod_600(p_auth_file)
                    else:
                        self._warn("token 刷新失败（代理/网络不通）—— 沿用快照里的 token，验证时会给出结论")
                        if chosen_auth != self.auth_path and chosen_auth.is_file():
                            shutil.copy2(chosen_auth, self.auth_path)
                            _safe_chmod_600(self.auth_path)
                elif chosen_auth != self.auth_path:
                    if chosen_auth.is_file() and (
                        not self.auth_path.is_file() or chosen_auth.read_bytes() != self.auth_path.read_bytes()
                    ):
                        shutil.copy2(chosen_auth, self.auth_path)
                        _safe_chmod_600(self.auth_path)
                        self._ok(f"已恢复登录态（token 剩余 {token_days} 天）")
                    else:
                        self._ok(f"登录态有效（token 剩余 {token_days} 天），无需刷新")
                else:
                    # Also keep snapshot up-to-date if missing
                    if self.auth_path.is_file() and not p_auth_file.is_file():
                        p_auth_file.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(self.auth_path, p_auth_file)
                        _safe_chmod_600(p_auth_file)
                    self._ok(f"登录态有效（token 剩余 {token_days} 天），无需刷新")
        else:
            if cur_mode == "chatgpt" and not opts.dry_run and self.auth_path.is_file():
                p_auth_file.parent.mkdir(parents=True, exist_ok=True)
                if not p_auth_file.is_file() or p_auth_file.read_bytes() != self.auth_path.read_bytes():
                    shutil.copy2(self.auth_path, p_auth_file)
                    _safe_chmod_600(p_auth_file)
            if opts.dry_run:
                self._skip("试运行：保留 ChatGPT 登录态，auth.json 不动")
            elif has_chatgpt:
                self._ok("登录态：保留 ChatGPT 登录（模型请求带 bearer token 发往中继）")
            else:
                self.auth_path.write_text(
                    json.dumps({"auth_mode": "apikey", "OPENAI_API_KEY": p_key}, indent=2), encoding="utf-8"
                )
                _safe_chmod_600(self.auth_path)
                self._warn("没有 ChatGPT 登录态 → 退回 apikey 模式（该通道不依赖官方登录）")

        # 2b) config.toml
        if same_cfg:
            self._ok("config.toml 无需改动（已是目标配置）")
        elif opts.dry_run:
            self._skip(f"试运行：会写入 config.toml（{head_backend} · {p_model} / {p_effort}）")
        else:
            self.cfg_path.write_text(desired_cfg, encoding="utf-8")
            self._ok(f"config.toml 已更新（{head_backend} · {p_model} / {p_effort}）")

        # 2c) 历史标签
        hist_note = f"历史标签一致（{cur_total} 条）"
        if not opts.history:
            hist_note = "历史标签已按参数跳过"
        elif hist_needs:
            if opts.dry_run:
                hist_note = f"会迁移 {hist_diff} 条历史标签"
            else:
                self._emit(f"  ↻ 迁移 {hist_diff} 条历史标签…")
                try:
                    with contextlib.closing(sqlite3.connect(self.state_db)) as conn:
                        conn.execute(
                            "UPDATE threads SET model_provider = ? WHERE model_provider <> ?;",
                            (provider_id, provider_id),
                        )
                        conn.commit()
                    self._migrate_history_files(provider_id)
                    hist_note = f"历史标签已迁移（{hist_diff} 条）"
                except Exception as e:
                    self._err(f"历史标签迁移失败：{e}")
                    return 69

        # 2d) cc-switch
        ccsw_note = ""
        if not opts.ccswitch:
            ccsw_note = " · cc-switch 已跳过"
        elif self.ccsw_db.is_file():
            if opts.dry_run:
                ccsw_note = " · cc-switch 执行时同步"
            else:
                if self._sync_ccswitch(target):
                    ccsw_note = " · cc-switch 已同步"
                else:
                    ccsw_note = " · ⚠️ cc-switch 同步失败"

        if "⚠️" in ccsw_note:
            self._ok(hist_note)
            self._warn("cc-switch 同步失败（不影响使用）")
        else:
            self._ok(hist_note + ccsw_note)

        # ── 3) 验证 + 重启 ────────────────────────────────────────────────
        self._step("3/3 验证 & 重启")
        verify_failed = False

        if opts.dry_run:
            self._skip("试运行：跳过验证与重启")
        else:
            do_verify = False
            if not opts.verify:
                self._skip("已跳过验证（--no-verify）")
            else:
                cache_age = self._cache_hit_seconds(target)
                if cache_age is not None:
                    self._skip(f"该通道 {cache_age}s 前刚验证通过，跳过重复验证")
                else:
                    do_verify = True

            restart_thread: Optional[threading.Thread] = None
            if opts.restart and do_verify and not opts.verify_cli:
                restart_thread = threading.Thread(
                    target=self.restart_app, args=(cfg_data,), daemon=True
                )
                restart_thread.start()

            if do_verify:
                if opts.verify_cli:
                    vrc = self._verify_cli()
                    if vrc != 0:
                        verify_failed = True
                else:
                    st, secs, msg = self._verify_http(
                        mode=p_mode,
                        base_url=official_base if p_mode == "chatgpt" else p_base,
                        model=p_model,
                        effort=p_effort,
                        api_key=p_key,
                        proxy=proxy if p_mode == "chatgpt" else "",
                    )
                    vrc = self._apply_verify_result(target, st, secs, msg)
                    if vrc == 3 and p_mode == "chatgpt":
                        self._emit("  ↻ 尝试刷新登录态后重试一次…")
                        exp_str = self._refresh_auth_json(proxy)
                        if exp_str:
                            self._ok(f"登录态 token 已刷新（到期 {exp_str}）")
                            p_auth_file.parent.mkdir(parents=True, exist_ok=True)
                            shutil.copy2(self.auth_path, p_auth_file)
                            _safe_chmod_600(p_auth_file)
                            st, secs, msg = self._verify_http(
                                mode=p_mode,
                                base_url=official_base,
                                model=p_model,
                                effort=p_effort,
                                api_key=p_key,
                                proxy=proxy,
                            )
                            vrc = self._apply_verify_result(target, st, secs, msg)
                    if vrc != 0:
                        verify_failed = True

            if not opts.restart:
                self._skip("未重启（加 --restart 自动重启，或手动重启 Codex 桌面端）")
            elif restart_thread is not None:
                restart_thread.join(timeout=20)
            else:
                self.restart_app(cfg_data)

        # ── 摘要 ──────────────────────────────────────────────────────────
        if p_mode == "chatgpt":
            login_desc = "ChatGPT 官方登录"
        else:
            login_desc = "保留 ChatGPT 登录 + 中继 bearer token" if has_chatgpt else "apikey"

        self._emit("═══════════════════════════════════════════════")
        if opts.dry_run:
            self._emit(" 试运行结束（未写入任何文件）")
        elif verify_failed:
            self._emit(f" ✅ 已切换到「{p_name}」· 用时 {self._elapsed()}s（⚠️ 验证未通过，详见上方/日志）")
        else:
            self._emit(f" ✅ 已切换到「{p_name}」· 用时 {self._elapsed()}s")
        self._emit(f"    登录态: {login_desc} | 日志: {self._display_path(log_path)}")
        return 0
