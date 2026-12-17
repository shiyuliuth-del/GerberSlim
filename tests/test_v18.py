from __future__ import annotations

import re
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent


class ReleasePackagingV18Tests(unittest.TestCase):
    def test_version_and_packaged_exe_name_include_vxx(self):
        version = (ROOT / "VERSION").read_text(encoding="ascii").strip()
        self.assertRegex(version, r"^V\d+$")
        init_text = (ROOT / "gerber_compressor" / "__init__.py").read_text(encoding="utf-8")
        self.assertIn(f'__version__ = "{version}"', init_text)
        pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn(f'version = "{version[1:]}.0.0"', pyproject)

        spec = (ROOT / "GerberSlim.spec").read_text(encoding="utf-8")
        self.assertIn('VERSION = Path("VERSION").read_text(encoding="ascii").strip()', spec)
        self.assertIn('name=f"GerberSlim_{VERSION}"', spec)
        self.assertIn("re.fullmatch", spec)
        self.assertIn("icon=", spec)

        bat = (ROOT / "build_windows.bat").read_text(encoding="ascii")
        self.assertIn("GerberSlim.spec", bat)
        self.assertIn("dist\\GerberSlim_%VERSION%.exe", bat)
        self.assertIn("Vxx", bat)

    def test_release_zip_includes_one_click_build_bat_and_runtime_only(self):
        version = (ROOT / "VERSION").read_text(encoding="ascii").strip()
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / f"GerberSlim_{version}.zip"
            proc = subprocess.run(
                [sys.executable, str(ROOT / "tools" / "make_release_zip.py"),
                 "--output", str(out)],
                capture_output=True, text=True, check=True,
            )
            self.assertTrue(out.is_file(), proc.stderr)
            with zipfile.ZipFile(out) as zf:
                names = [n for n in zf.namelist() if not n.endswith("/")]
            prefix = f"GerberSlim_{version}/"
            self.assertTrue(all(n.startswith(prefix) for n in names))
            rel = {n[len(prefix):] for n in names}
            for required in (
                "main.py",
                "GerberSlim.bat",
                "build_windows.bat",
                "GerberSlim.spec",
                "VERSION",
                "requirements.txt",
                "gerber_compressor/__init__.py",
                "gerber_compressor/autoconfig.py",
                "gerber_compressor/assets/app_icon.ico",
                "gerber_compressor/assets/app_icon.png",
            ):
                self.assertIn(required, rel)
            for name in rel:
                self.assertFalse(name.startswith(("tests/", "docs/", "tools/", "examples/")))
                self.assertNotIn("__pycache__", name)
                self.assertFalse(name.endswith((".pyc", ".pyo")))


if __name__ == "__main__":
    unittest.main()
