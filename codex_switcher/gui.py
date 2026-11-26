"""Windows-first GUI for Codex Switcher (built with Python standard library tkinter)."""

from __future__ import annotations

import os
import queue
import subprocess
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk
from typing import Optional

from . import __version__
from .engine import CodexSwitcherEngine, IS_WINDOWS, ProviderInfo, SwitchOptions

# Fluent-inspired light color palette
BG_WINDOW = "#F3F4F6"
BG_CARD = "#FFFFFF"
BG_CARD_HOVER = "#F8FAFC"
BG_CARD_ACTIVE = "#EBF5FF"
BORDER_DEFAULT = "#E5E7EB"
BORDER_ACTIVE = "#0067C0"
TEXT_PRIMARY = "#111827"
TEXT_SECONDARY = "#4B5563"
TEXT_MUTED = "#6B7280"
ACCENT = "#0067C0"
BG_LOG = "#111827"
FG_LOG = "#E5E7EB"


def _enable_windows_dpi_awareness() -> None:
    if not IS_WINDOWS:
        return
    try:
        import ctypes

        ctypes.windll.shcore.SetProcessDpiAwareness(1)  # PROCESS_SYSTEM_DPI_AWARE
    except Exception:
        try:
            import ctypes

            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def _open_path_in_os(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if IS_WINDOWS:
        os.startfile(str(path))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path)])


class ProviderCard(tk.Frame):
    """Clickable provider card matching the original macOS SwiftUI list item."""

    def __init__(
        self,
        parent: tk.Widget,
        provider: ProviderInfo,
        active: bool,
        busy: bool,
        on_click,
        font_family: str,
        fetched_models: Optional[list[str]] = None,
        on_fetch_models=None,
        on_select_model=None,
    ) -> None:
        bg = BG_CARD_ACTIVE if active else BG_CARD
        border = BORDER_ACTIVE if active else BORDER_DEFAULT
        super().__init__(
            parent,
            bg=bg,
            highlightbackground=border,
            highlightthickness=1.5 if active else 1,
            bd=0,
            cursor="arrow" if busy else "hand2",
        )
        self._bg_normal = bg
        self._active = active
        self._busy = busy
        self._on_click = on_click
        self._provider = provider

        inner = tk.Frame(self, bg=bg, padx=12, pady=9)
        inner.pack(fill=tk.X, expand=True)

        # Radio dot
        dot_char = "●" if active else "○"
        dot_color = ACCENT if active else TEXT_MUTED
        dot = tk.Label(inner, text=dot_char, fg=dot_color, bg=bg, font=(font_family, 12))
        dot.pack(side=tk.LEFT, padx=(0, 10))

        # Middle text block
        mid = tk.Frame(inner, bg=bg)
        mid.pack(side=tk.LEFT, fill=tk.X, expand=True)

        title_weight = "bold" if active else "normal"
        title = tk.Label(
            mid,
            text=provider.name,
            fg=TEXT_PRIMARY,
            bg=bg,
            font=(font_family, 10, title_weight),
            anchor="w",
        )
        title.pack(fill=tk.X)

        clickable_widgets: list[tk.Widget] = [self, inner, dot, mid, title]
        if provider.desc:
            desc = tk.Label(
                mid,
                text=provider.desc,
                fg=TEXT_SECONDARY,
                bg=bg,
                font=(font_family, 8),
                anchor="w",
                wraplength=250,
                justify=tk.LEFT,
            )
            desc.pack(fill=tk.X, pady=(2, 0))
            clickable_widgets.append(desc)

        # Right model area (combobox + fetch button for API relays; badge for official/magpie)
        is_relay = provider.mode not in ("chatgpt", "magpie")
        if is_relay and on_fetch_models is not None and on_select_model is not None:
            right = tk.Frame(inner, bg=bg)
            right.pack(side=tk.RIGHT, padx=(6, 0))

            choices = list(fetched_models or [])
            if provider.model and provider.model not in choices:
                choices.insert(0, provider.model)

            model_var = tk.StringVar(value=provider.model)
            combo = ttk.Combobox(
                right,
                textvariable=model_var,
                values=choices,
                width=17,
                state="disabled" if busy else "readonly",
                font=(font_family, 8),
            )
            combo.pack(side=tk.LEFT, padx=(0, 4))
            combo.bind(
                "<<ComboboxSelected>>",
                lambda _e, p=provider, v=model_var: on_select_model(p, v.get()),
            )

            btn_fetch = ttk.Button(
                right,
                text="获取",
                width=5,
                style="Mini.TButton",
                state=tk.DISABLED if busy else tk.NORMAL,
                command=lambda p=provider: on_fetch_models(p),
            )
            btn_fetch.pack(side=tk.LEFT)
            self._bg_widgets = clickable_widgets + [right]
        else:
            if provider.model:
                model_lbl = tk.Label(
                    inner,
                    text=provider.model,
                    fg=ACCENT if active else TEXT_MUTED,
                    bg=bg,
                    font=(font_family, 8),
                    padx=6,
                )
                model_lbl.pack(side=tk.RIGHT)
                clickable_widgets.append(model_lbl)
            self._bg_widgets = clickable_widgets

        for w in clickable_widgets:
            w.bind("<Button-1>", self._handle_click)
            w.bind("<Enter>", self._on_enter)
            w.bind("<Leave>", self._on_leave)

    def _set_bg(self, color: str) -> None:
        for w in self._bg_widgets:
            try:
                w.configure(bg=color)
            except tk.TclError:
                pass

    def _on_enter(self, _event) -> None:
        if not self._busy and not self._active:
            self._set_bg(BG_CARD_HOVER)

    def _on_leave(self, _event) -> None:
        if not self._busy and not self._active:
            self._set_bg(self._bg_normal)

    def _handle_click(self, _event) -> None:
        if not self._busy:
            self._on_click(self._provider)


class CodexSwitcherApp:
    """Main Tkinter GUI application."""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.font_family = "Microsoft YaHei UI" if IS_WINDOWS else "Helvetica Neue"
        self.mono_font = "Consolas" if IS_WINDOWS else "Menlo"

        self.engine = CodexSwitcherEngine(on_log=self._enqueue_log)
        self._log_queue: queue.Queue[str] = queue.Queue()
        self._providers: list[ProviderInfo] = []
        self._fetched_models: dict[str, list[str]] = {}
        self._current_id: Optional[str] = None
        self._busy = False
        self._refreshing_route = False

        self.var_status = tk.StringVar(value="读取中…")
        self.var_route = tk.StringVar(value="")
        self.var_auto_restart = tk.BooleanVar(value=True)
        self.var_skip_verify = tk.BooleanVar(value=True)
        self.var_dry_run = tk.BooleanVar(value=False)

        self._setup_window()
        self._build_ui()
        self._ensure_config_exists()
        self.load_all()
        self._poll_log_queue()
        self._schedule_auto_refresh()

    def _setup_window(self) -> None:
        self.root.title(f"Codex Switcher v{__version__}")
        self.root.configure(bg=BG_WINDOW)
        self.root.geometry("600x700")
        self.root.minsize(540, 560)

        style = ttk.Style(self.root)
        try:
            if IS_WINDOWS:
                style.theme_use("vista")
            else:
                style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("TCheckbutton", background=BG_WINDOW, foreground=TEXT_PRIMARY, font=(self.font_family, 9))
        style.configure("Action.TButton", font=(self.font_family, 9), padding=(8, 4))
        style.configure("Mini.TButton", font=(self.font_family, 8), padding=(4, 2))

    def _build_ui(self) -> None:
        container = tk.Frame(self.root, bg=BG_WINDOW, padx=16, pady=14)
        container.pack(fill=tk.BOTH, expand=True)

        # ── Header bar ────────────────────────────────────────────────────
        header = tk.Frame(container, bg=BG_WINDOW)
        header.pack(fill=tk.X)

        title_lbl = tk.Label(
            header,
            text="⇄  Codex Switcher",
            fg=TEXT_PRIMARY,
            bg=BG_WINDOW,
            font=(self.font_family, 14, "bold"),
        )
        title_lbl.pack(side=tk.LEFT)

        btn_logs = ttk.Button(header, text="日志", style="Action.TButton", command=self.open_logs)
        btn_logs.pack(side=tk.RIGHT, padx=(6, 0))

        btn_cfg = ttk.Button(header, text="配置", style="Action.TButton", command=self.open_config)
        btn_cfg.pack(side=tk.RIGHT, padx=(6, 0))

        self.btn_fetch_all = ttk.Button(
            header, text="拉取模型", style="Action.TButton", command=lambda: self.fetch_models(None)
        )
        self.btn_fetch_all.pack(side=tk.RIGHT, padx=(6, 0))

        btn_refresh = ttk.Button(header, text="刷新", style="Action.TButton", command=self.load_all)
        btn_refresh.pack(side=tk.RIGHT)

        # ── Status box ────────────────────────────────────────────────────
        status_frame = tk.Frame(
            container, bg=BG_CARD, highlightbackground=BORDER_DEFAULT, highlightthickness=1, padx=12, pady=8
        )
        status_frame.pack(fill=tk.X, pady=(10, 8))

        tk.Label(
            status_frame,
            textvariable=self.var_status,
            fg=TEXT_PRIMARY,
            bg=BG_CARD,
            font=(self.font_family, 9),
            anchor="w",
            justify=tk.LEFT,
            wraplength=480,
        ).pack(fill=tk.X)

        self.route_label = tk.Label(
            status_frame,
            textvariable=self.var_route,
            fg=TEXT_SECONDARY,
            bg=BG_CARD,
            font=(self.font_family, 8),
            anchor="w",
            justify=tk.LEFT,
            wraplength=480,
        )
        # Packed dynamically only when route text is non-empty

        # ── Provider list ─────────────────────────────────────────────────
        self.cards_container = tk.Frame(container, bg=BG_WINDOW)
        self.cards_container.pack(fill=tk.X, pady=(4, 8))

        # ── Options ───────────────────────────────────────────────────────
        opts_frame = tk.Frame(container, bg=BG_WINDOW)
        opts_frame.pack(fill=tk.X, pady=(2, 6))

        ttk.Checkbutton(
            opts_frame,
            text="切换后自动退出并重启 Codex 桌面端",
            variable=self.var_auto_restart,
        ).pack(anchor="w", pady=2)

        ttk.Checkbutton(
            opts_frame,
            text="跳过真实请求验证（更快，秒级切完）",
            variable=self.var_skip_verify,
        ).pack(anchor="w", pady=2)

        row_extra = tk.Frame(opts_frame, bg=BG_WINDOW)
        row_extra.pack(fill=tk.X, pady=(2, 0))

        ttk.Checkbutton(
            row_extra,
            text="试运行（--dry-run，只预览不写入文件）",
            variable=self.var_dry_run,
        ).pack(side=tk.LEFT)

        self.btn_magpie_off = ttk.Button(
            row_extra,
            text="退出 Magpie 回滚",
            style="Action.TButton",
            command=self.run_magpie_off,
        )
        # Shown only when magpie is available

        # ── Progress indicator ────────────────────────────────────────────
        self.progress_frame = tk.Frame(container, bg=BG_WINDOW)
        self.progress_bar = ttk.Progressbar(self.progress_frame, mode="indeterminate", length=140)
        self.progress_bar.pack(side=tk.LEFT, padx=(0, 8))
        tk.Label(
            self.progress_frame,
            text="正在切换…（正常情况下 2–10 秒）",
            fg=TEXT_SECONDARY,
            bg=BG_WINDOW,
            font=(self.font_family, 8),
        ).pack(side=tk.LEFT)

        # ── Output log area ───────────────────────────────────────────────
        log_header = tk.Frame(container, bg=BG_WINDOW)
        log_header.pack(fill=tk.X, pady=(4, 4))
        tk.Label(
            log_header,
            text="运行日志",
            fg=TEXT_SECONDARY,
            bg=BG_WINDOW,
            font=(self.font_family, 9, "bold"),
        ).pack(side=tk.LEFT)
        ttk.Button(log_header, text="清空", style="Action.TButton", command=self.clear_log).pack(side=tk.RIGHT)

        log_frame = tk.Frame(container, bg=BG_LOG, highlightbackground=BORDER_DEFAULT, highlightthickness=1)
        log_frame.pack(fill=tk.BOTH, expand=True)

        self.log_text = tk.Text(
            log_frame,
            bg=BG_LOG,
            fg=FG_LOG,
            insertbackground=FG_LOG,
            font=(self.mono_font, 9),
            wrap=tk.WORD,
            relief=tk.FLAT,
            padx=8,
            pady=8,
            state=tk.DISABLED,
        )
        scrollbar = ttk.Scrollbar(log_frame, orient=tk.VERTICAL, command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self.log_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        self._append_log("等待操作… 点击上方通道卡片即可一键切换。\n")

    # ── Initialization & refresh ──────────────────────────────────────────

    def _ensure_config_exists(self) -> None:
        if not self.engine.prov_json.is_file():
            # Locate bundled providers.example.json if available
            candidates = [
                Path(__file__).resolve().parent.parent / "providers.example.json",
                Path(getattr(sys, "_MEIPASS", "")) / "providers.example.json",
            ]
            tpl = next((p for p in candidates if p.is_file()), None)
            self.engine.ensure_initialized(tpl)
            self._append_log(
                f"ℹ️ 已自动创建默认配置：{self.engine.prov_json}\n"
                "   请点击右上角「配置」按钮填入你的中继地址和 API Key，保存后点「刷新」。\n\n"
            )

    def load_all(self) -> None:
        try:
            _, self._providers = self.engine.list_providers(include_magpie=True)
        except Exception as e:
            self._providers = []
            self._append_log(f"⚠️ 读取 providers.json 失败：{e}\n")
        self.refresh_status()

    def refresh_status(self) -> None:
        st = self.engine.inspect_current_status()
        self._current_id = st.current_id
        self.var_status.set(st.status_text)
        self._render_provider_cards()

        has_magpie = self.engine.find_magpie_bin() is not None
        if has_magpie:
            self.btn_magpie_off.pack(side=tk.RIGHT)
            self._refresh_magpie_status_async()
        else:
            self.btn_magpie_off.pack_forget()
            self.var_route.set("")
            self.route_label.pack_forget()

    def _render_provider_cards(self) -> None:
        for child in self.cards_container.winfo_children():
            child.destroy()

        if not self._providers:
            tk.Label(
                self.cards_container,
                text="未读取到任何通道，请点击右上角「配置」编辑 providers.json",
                fg=TEXT_MUTED,
                bg=BG_WINDOW,
                font=(self.font_family, 9),
                pady=12,
            ).pack()
            return

        for p in self._providers:
            card = ProviderCard(
                self.cards_container,
                provider=p,
                active=(self._current_id == p.id),
                busy=self._busy,
                on_click=self.switch_to,
                font_family=self.font_family,
                fetched_models=self._fetched_models.get(p.id),
                on_fetch_models=self.fetch_models,
                on_select_model=self.select_provider_model,
            )
            card.pack(fill=tk.X, pady=4)

    def _refresh_magpie_status_async(self) -> None:
        if self._refreshing_route:
            return
        self._refreshing_route = True

        def worker() -> None:
            text = self.engine.get_magpie_status_text().strip()
            self.root.after(0, lambda: self._on_magpie_status_done(text))

        threading.Thread(target=worker, daemon=True).start()

    def _on_magpie_status_done(self, text: str) -> None:
        self._refreshing_route = False
        self.var_route.set(text)
        if text:
            self.route_label.pack(fill=tk.X, pady=(6, 0))
        else:
            self.route_label.pack_forget()

    def _schedule_auto_refresh(self) -> None:
        if not self._busy:
            self.refresh_status()
        self.root.after(10_000, self._schedule_auto_refresh)

    # ── Switching actions ─────────────────────────────────────────────────

    def switch_to(self, provider: ProviderInfo) -> None:
        if self._busy:
            return
        opts = SwitchOptions(
            dry_run=self.var_dry_run.get(),
            restart=self.var_auto_restart.get(),
            verify=not (self.var_skip_verify.get() and provider.mode != "magpie"),
        )
        self._run_engine_task(provider.id, opts)

    def fetch_models(self, provider: Optional[ProviderInfo]) -> None:
        if self._busy:
            return
        self._busy = True
        self._render_provider_cards()
        self.btn_fetch_all.configure(state=tk.DISABLED)
        self.btn_magpie_off.configure(state=tk.DISABLED)
        self.progress_frame.pack(fill=tk.X, pady=(2, 6))
        self.progress_bar.start(12)

        target_id = provider.id if provider else None

        def worker() -> None:
            try:
                results = self.engine.fetch_and_save_models(target_id)
                self.root.after(0, lambda: self._on_fetch_models_done(results, None))
            except Exception as e:
                err_msg = str(e)
                self.root.after(0, lambda: self._on_fetch_models_done({}, err_msg))

        threading.Thread(target=worker, daemon=True).start()

    def _on_fetch_models_done(
        self, results: dict[str, tuple[list[str], str]], error: Optional[str]
    ) -> None:
        self.progress_bar.stop()
        self.progress_frame.pack_forget()
        self._busy = False
        self.btn_fetch_all.configure(state=tk.NORMAL)
        self.btn_magpie_off.configure(state=tk.NORMAL)
        if error:
            self._append_log(f"  ❌ 获取模型失败：{error}\n")
        else:
            for pid, (models, _selected) in results.items():
                self._fetched_models[pid] = models
            if not results:
                self._append_log("  ℹ️ 没有可拉取的通道（请先在「配置」中填写中继 baseUrl 和 apiKey）。\n")
        self.load_all()

    def select_provider_model(self, provider: ProviderInfo, model: str) -> None:
        if not model or model == provider.model:
            return
        try:
            if self.engine.update_provider_model(provider.id, model):
                self._append_log(
                    f"  ✅ 已将「{provider.name}」的模型更新为 {model} 并写入 providers.json\n"
                )
                self.load_all()
        except Exception as e:
            self._append_log(f"  ❌ 保存模型失败：{e}\n")

    def run_magpie_off(self) -> None:
        if self._busy:
            return
        opts = SwitchOptions(
            dry_run=self.var_dry_run.get(),
            restart=self.var_auto_restart.get(),
        )
        self._run_engine_task("magpie-off", opts)

    def _run_engine_task(self, target: str, opts: SwitchOptions) -> None:
        self._busy = True
        self.clear_log()
        self._render_provider_cards()
        self.btn_fetch_all.configure(state=tk.DISABLED)
        self.btn_magpie_off.configure(state=tk.DISABLED)
        self.progress_frame.pack(fill=tk.X, pady=(2, 6))
        self.progress_bar.start(12)

        def worker() -> None:
            try:
                rc = self.engine.run(target, opts)
            except Exception as e:
                self._enqueue_log(f"\n❌ 发生未预期错误：{e}\n")
                rc = 1
            self.root.after(0, lambda: self._on_task_finished(rc))

        threading.Thread(target=worker, daemon=True).start()

    def _on_task_finished(self, rc: int) -> None:
        self.progress_bar.stop()
        self.progress_frame.pack_forget()
        self._append_log(f"\n──────── 退出码 {rc} ────────\n")
        self._busy = False
        self.btn_fetch_all.configure(state=tk.NORMAL)
        self.btn_magpie_off.configure(state=tk.NORMAL)
        self.load_all()

    # ── Log handling ──────────────────────────────────────────────────────

    def _enqueue_log(self, text: str) -> None:
        self._log_queue.put(text)

    def _poll_log_queue(self) -> None:
        chunks: list[str] = []
        while True:
            try:
                chunks.append(self._log_queue.get_nowait())
            except queue.Empty:
                break
        if chunks:
            self._append_log("".join(chunks))
        self.root.after(60, self._poll_log_queue)

    def _append_log(self, text: str) -> None:
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.insert(tk.END, text)
        self.log_text.see(tk.END)
        self.log_text.configure(state=tk.DISABLED)

    def clear_log(self) -> None:
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.delete("1.0", tk.END)
        self.log_text.configure(state=tk.DISABLED)

    # ── Utility buttons ───────────────────────────────────────────────────

    def open_config(self) -> None:
        self._ensure_config_exists()
        try:
            _open_path_in_os(self.engine.prov_json)
        except Exception as e:
            messagebox.showerror("无法打开配置文件", f"路径：{self.engine.prov_json}\n错误：{e}")

    def open_logs(self) -> None:
        logs_dir = self.engine.root / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        try:
            _open_path_in_os(logs_dir)
        except Exception as e:
            messagebox.showerror("无法打开日志目录", f"路径：{logs_dir}\n错误：{e}")


def main() -> int:
    _enable_windows_dpi_awareness()
    root = tk.Tk()
    CodexSwitcherApp(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
