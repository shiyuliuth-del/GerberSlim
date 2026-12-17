#!/usr/bin/env python3
"""Bump GerberSlim version in VERSION, package metadata and pyproject.

Run this before every delivery:
    python3 tools/bump_version.py V16
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def main() -> int:
    if len(sys.argv) != 2 or not re.fullmatch(r"V\d+", sys.argv[1], re.I):
        print("usage: bump_version.py V15  (or V16, V17 ...)")
        return 2
    version = sys.argv[1].upper()
    pep440 = f"{version[1:]}.0.0"
    (ROOT / "VERSION").write_text(version + "\n", encoding="ascii")
    init = ROOT / "gerber_compressor" / "__init__.py"
    text = init.read_text(encoding="utf-8")
    text = re.sub(r'__version__\s*=\s*"[^"]+"', f'__version__ = "{version}"', text)
    init.write_text(text, encoding="utf-8")
    pyproject = ROOT / "pyproject.toml"
    text = pyproject.read_text(encoding="utf-8")
    text = re.sub(r'(?m)^version\s*=\s*"[^"]+"', f'version = "{pep440}"', text)
    pyproject.write_text(text, encoding="utf-8")
    print(f"GerberSlim version -> {version}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
