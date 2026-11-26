"""CLI entry point for Codex Switcher."""

from __future__ import annotations

import argparse
import sys

from .engine import CodexSwitcherEngine, SwitchOptions


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="codex-switch",
        description="Codex Switcher (Windows) — 切换 Codex 官方账号与 API 中继，固定 providerId 不分桶",
    )
    parser.add_argument(
        "target",
        help="通道 ID（见 ~/.codex-switcher/providers.json），或 magpie / magpie-status / magpie-off / fetch-models",
    )
    parser.add_argument(
        "extra",
        nargs="?",
        default=None,
        help="附加参数（例如 fetch-models <provider-id> 指定单个通道）",
    )
    parser.add_argument("--dry-run", action="store_true", help="只显示将要做的改动，不写入任何文件")
    parser.add_argument("--no-history", action="store_true", help="跳过会话历史标签统一")
    parser.add_argument("--restart", action="store_true", help="切换后自动退出并重新启动 Codex 桌面端")
    parser.add_argument("--no-verify", action="store_true", help="跳过切换后的真实请求验证")
    parser.add_argument("--verify-cli", action="store_true", help="用 Codex 自带 CLI 做验证")
    parser.add_argument("--no-ccswitch", action="store_true", help="不把状态同步进 cc-switch")
    parser.add_argument("--legacy-ids", action="store_true", help="使用官方=openai / 中继=custom 的旧双 id 方案")
    return parser


def main(argv: list[str] | None = None) -> int:
    # Ensure UTF-8 output on Windows consoles
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    parser = build_parser()
    args = parser.parse_args(argv)
    opts = SwitchOptions(
        dry_run=args.dry_run,
        history=not args.no_history,
        restart=args.restart,
        verify=not args.no_verify,
        verify_cli=args.verify_cli,
        ccswitch=not args.no_ccswitch,
        legacy_ids=args.legacy_ids,
    )
    engine = CodexSwitcherEngine()
    if args.target == "fetch-models":
        try:
            engine.fetch_and_save_models(args.extra)
            return 0
        except Exception as e:
            print(f"❌ 获取模型失败：{e}", file=sys.stderr)
            return 1
    return engine.run(args.target, opts)


if __name__ == "__main__":
    raise SystemExit(main())
