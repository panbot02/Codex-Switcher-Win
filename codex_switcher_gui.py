#!/usr/bin/env python3
"""Standalone GUI launcher (also used as PyInstaller entry point)."""

from codex_switcher.gui import main

if __name__ == "__main__":
    raise SystemExit(main())
