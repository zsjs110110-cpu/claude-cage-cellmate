#!/usr/bin/env python3
"""Install Cellmate plugin files into ~/.claude-cage/plugins/cellmate."""

from __future__ import annotations

import pathlib
import shutil

ROOT = pathlib.Path(__file__).resolve().parent
TARGET = pathlib.Path.home() / ".claude-cage" / "plugins" / "cellmate"
FILES = ("plugin.json", "source.json", "i18n.json", "icon.svg", "LICENSE", "README.md", "server.py")


def main() -> int:
    TARGET.mkdir(parents=True, exist_ok=True)
    for name in FILES:
        shutil.copy2(ROOT / name, TARGET / name)
    print(f"Installed {', '.join(FILES)} to {TARGET}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
