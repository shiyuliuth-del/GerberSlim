#!/usr/bin/env python3
"""Create the minimal GitHub Release zip for GerberSlim.

The archive contains only files needed to run the program and to build the
single-file Windows executable with build_windows.bat (including its spec and
VERSION inputs). Tests, docs, examples, tools and caches are excluded.
"""
from __future__ import annotations

import argparse
import re
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ROOT_FILES = (
    "main.py",
    "GerberSlim.bat",
    "build_windows.bat",
    "BUILD_LINUX.sh",
    "GerberSlim.spec",
    "VERSION",
    "requirements.txt",
)


def read_version(root: Path) -> str:
    version = (root / "VERSION").read_text(encoding="ascii").strip()
    if not re.fullmatch(r"V\d+", version):
        raise SystemExit(f"VERSION 必须为 Vxx 格式，实际为 {version!r}")
    return version


def release_files(root: Path) -> list[Path]:
    files: list[Path] = []
    for name in ROOT_FILES:
        path = root / name
        if not path.is_file():
            raise FileNotFoundError(f"缺少发布必需文件: {path}")
        files.append(path)
    package = root / "gerber_compressor"
    if not package.is_dir():
        raise FileNotFoundError(f"缺少程序包目录: {package}")
    for path in sorted(package.rglob("*")):
        if not path.is_file():
            continue
        if "__pycache__" in path.parts or path.suffix in (".pyc", ".pyo"):
            continue
        files.append(path)
    return files


def build_release_zip(root: Path = ROOT, output: Path | None = None) -> Path:
    root = Path(root).resolve()
    version = read_version(root)
    if output is None:
        output = root.parent / f"GerberSlim_{version}.zip"
    output = Path(output).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in release_files(root):
            arcname = f"GerberSlim_{version}/{path.relative_to(root).as_posix()}"
            zf.write(path, arcname)
    return output


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--output", type=Path, default=None)
    args = parser.parse_args()
    print(build_release_zip(args.root, args.output))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
