#!/usr/bin/env python3
"""Install gpt-relay plugin files into ~/.claude-cage/plugins/gpt-relay."""

from __future__ import annotations

import pathlib
import shutil

ROOT = pathlib.Path(__file__).resolve().parent
TARGET = pathlib.Path.home() / ".claude-cage" / "plugins" / "gpt-relay"
FILES = ("plugin.json", "icon.svg", "server.py")


def main() -> int:
    TARGET.mkdir(parents=True, exist_ok=True)
    for name in FILES:
        shutil.copy2(ROOT / name, TARGET / name)
    print(f"Installed {', '.join(FILES)} to {TARGET}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
