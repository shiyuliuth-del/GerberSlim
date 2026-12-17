from __future__ import annotations

import json
import math
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from gerber_compressor.autoconfig import (
    AutoConfigError,
    find_startup_config,
    load_startup_config,
)
from gerber_compressor.engine import CompressionEngine
from gerber_compressor.hardware import detect_hardware
from gerber_compressor.model import Options
from gerber_compressor.target_format import rewrite_gerber, validate_target_file

try:
    from PyQt5.QtWidgets import QApplication
    from PyQt5.QtGui import QIcon
except Exception:  # pragma: no cover
    QApplication = None
    QIcon = None


def _write_small_gerber(path: Path) -> None:
    lines = ["%FSLAX46Y46*%", "%MOMM*%", "%LPD*%", "G75*", "G01*"]
    for k in range(12):
        x = k * 200000
        lines += [
            "G36*", f"X{x}Y0D02*", f"X{x + 100000}Y0D01*",
            f"X{x + 100000}Y50000D01*", f"X{x}Y50000D01*",
            f"X{x}Y0D01*", "G37*",
        ]
    lines.append("M02*")
    path.write_text("\n".join(lines) + "\n", encoding="ascii")


class AutoConfigParserTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="gerberslim-autoconfig-")
        self.dir = Path(self.tmp.name)
        self.drawing = self.dir / "drawing.gbr"
        _write_small_gerber(self.drawing)

    def tearDown(self):
        self.tmp.cleanup()

    def test_find_config_candidates_and_defaults(self):
        self.assertIsNone(find_startup_config(str(self.dir)))
        # arbitrary single JSON is accepted as a fallback
        arbitrary = self.dir / "my_job.json"
        arbitrary.write_text("{}", encoding="utf-8")
        self.assertEqual(find_startup_config(str(self.dir)), str(arbitrary))
        # preferred filename wins if multiple exist
        preferred = self.dir / "GerberSlim.json"
        preferred.write_text("{}", encoding="utf-8")
        self.assertEqual(find_startup_config(str(self.dir)), str(preferred))
        # unrelated second JSON still preferred known file
        (self.dir / "another.json").write_text("{}", encoding="utf-8")
        self.assertEqual(find_startup_config(str(self.dir)), str(preferred))

    def test_parse_full_config_with_nested_options_and_layers(self):
        cfg_path = self.dir / "GerberSlim.json"
        cfg_path.write_text(json.dumps({
            "input": "drawing.gbr",
            "output": "out.gbr",
            "layers": [2, {"layer": 3, "output": "layer3.gbr"}],
            "layer_outputs": {"2": "layer2.gbr"},
            "output_dir": "results",
            "overwrite": False,
            "auto_start": True,
            "options": {
                "tolerance_um": 0.25,
                "simplify_lines": False,
                "fit_arcs": False,
                "fit_circles": False,
                "flash_circles": False,
                "recover_capsules": False,
                "recover_merged_strokes": False,
                "workers": 2,
                "memory_limit_gb": 2.5,
                "chunk_size_mb": 16,
                "output_format": "x2",
                "fast_mode": False,
                "max_contour_points": 12345,
            },
        }), encoding="utf-8")
        cfg = load_startup_config(str(cfg_path))
        self.assertEqual(cfg.config_path, str(cfg_path.resolve()))
        self.assertEqual(cfg.input_path, str(self.drawing.resolve()))
        self.assertEqual(cfg.output_path, str((self.dir / "out.gbr").resolve()))
        self.assertEqual(cfg.output_dir, str((self.dir / "results").resolve()))
        self.assertEqual(cfg.layers, [2, 3])
        self.assertEqual(cfg.layer_outputs[2], "layer2.gbr")
        self.assertEqual(cfg.layer_outputs[3], "layer3.gbr")
        self.assertFalse(cfg.overwrite)
        self.assertTrue(cfg.auto_start)
        o = cfg.options
        self.assertEqual(o.tolerance_um, 0.25)
        self.assertFalse(o.simplify_lines)
        self.assertFalse(o.fit_arcs)
        self.assertFalse(o.fit_circles)
        self.assertFalse(o.flash_circles)
        self.assertFalse(o.recover_capsules)
        self.assertFalse(o.recover_merged_strokes)
        self.assertEqual(o.workers, 2)
        self.assertEqual(o.memory_limit_gb, 2.5)
        self.assertEqual(o.chunk_size_mb, 16)
        self.assertEqual(o.output_format, "x2")
        self.assertFalse(o.fast_mode)
        self.assertEqual(o.max_contour_points, 12345)
        self.assertEqual(o.gds_layers, "2,3")

    def test_parse_aliases_and_invalid_files(self):
        cfg_path = self.dir / "config.json"
        cfg_path.write_text(json.dumps({
            "input_file": "drawing.gbr",
            "fol": "drawing.gbr",  # ignored unknown key
            "format": "自定义RS-274X",
            "tolerance": "0.4",
            "no_lines": True,
            "compat": True,
            "gds_layers": "4, 5",
            "layers": "4 5",
            "auto_run": False,
            "force": True,
        }), encoding="utf-8")
        cfg = load_startup_config(str(cfg_path))
        self.assertEqual(cfg.options.output_format, "custom")
        self.assertAlmostEqual(cfg.options.tolerance_um, 0.4)
        self.assertFalse(cfg.options.simplify_lines)
        self.assertFalse(cfg.options.fast_mode)
        self.assertEqual(cfg.layers, [4, 5])
        self.assertEqual(cfg.options.gds_layers, "4,5")
        self.assertFalse(cfg.auto_start)
        self.assertTrue(cfg.overwrite)

        bad = self.dir / "bad.json"
        bad.write_text("{bad", encoding="utf-8")
        with self.assertRaises(AutoConfigError):
            load_startup_config(str(bad))
        bad.write_text(json.dumps({"output": "x.gbr"}), encoding="utf-8")
        with self.assertRaises(AutoConfigError):
            load_startup_config(str(bad))
        bad.write_text(json.dumps({"input": "missing.gbr"}), encoding="utf-8")
        with self.assertRaises(AutoConfigError):
            load_startup_config(str(bad))
        bad.write_text(json.dumps({
            "input": "drawing.gbr", "tolerance_um": -1
        }), encoding="utf-8")
        with self.assertRaises(AutoConfigError):
            load_startup_config(str(bad))


class CircleFlashAndScaledRegionTests(unittest.TestCase):
    def test_scaled_fslax46_region_uses_fast_region_path(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "in.gbr"
            out = d / "out.gbr"
            # FSLAX46 MM -> FSLAX55 target: 1 mm = 1,000,000 source units
            # becomes 100,000 target units.
            inp.write_text(
                "%FSLAX46Y46*%\r\n%MOMM*%\r\n%LPD*%\r\n"
                "%ADD10C,0.1*%\r\nG75*\r\n%LNFL1*%\r\n%LPD*%\r\n"
                "G36*\r\nG01X1000000Y0D02*\r\n"
                "X2000000Y0D01*\r\n"
                "G03X2100000Y100000I0J100000D01*\r\n"
                "G01X2100000Y200000D01*\r\n"
                "X1000000Y200000D01*\r\n"
                "X1000000Y0D01*\r\nG37*\r\n"
                "M02*\r\n",
                encoding="ascii",
            )
            rewrite_gerber(str(inp), str(out), "custom")
            validate_target_file(str(out), "custom")
            text = out.read_bytes().decode("gbk")
            self.assertIn("G36*\r\nG01X100000Y0D02*", text)
            self.assertIn("X200000Y0D01*", text)
            self.assertIn("G03X210000Y10000I0J10000D01*", text)
            self.assertNotIn("G01*\r\n", text)

    def test_custom_circle_flash_native_c_aperture(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "circles.gbr"
            out = d / "out.gbr"
            cx, cy, r = 5000000, 5000000, 500000
            pts = [
                (round(cx + r * math.cos(2 * math.pi * i / 64)),
                 round(cy + r * math.sin(2 * math.pi * i / 64)))
                for i in range(64)
            ]
            lines = ["%FSLAX46Y46*%", "%MOMM*%", "%LPD*%", "G75*", "G01*"]
            for k in range(3):
                dx = k * 1500000
                lines += ["G36*", f"X{pts[0][0] + dx}Y{pts[0][1]}D02*"]
                lines += [
                    f"X{x + dx}Y{y}D01*" for x, y in pts[1:]
                ]
                lines += [f"X{pts[0][0] + dx}Y{pts[0][1]}D01*", "G37*"]
            lines.append("M02*")
            inp.write_text("\n".join(lines) + "\n", encoding="ascii")
            eng = CompressionEngine(
                str(inp), str(out),
                Options(workers=1, chunk_size_mb=1, tolerance_um=1.0,
                        output_format="custom"),
                detect_hardware(),
            )
            result = eng.run()
            validate_target_file(str(out), "custom")
            text = out.read_bytes().decode("gbk")
            self.assertIn("D03*", text)
            self.assertNotIn("G36*", text)
            self.assertEqual(result.stats.circles, 3)


class CustomAccelerationV17Tests(unittest.TestCase):
    def test_more_than_32_rectangle_sizes_all_lower_to_macros(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "many_rects.gbr"
            out = d / "out.gbr"
            lines = [
                "%FSLAX46Y46*%", "%MOMM*%", "%LPD*%", "G75*", "G01*",
            ]
            for i in range(40):
                w = 100000 + i * 10000
                h = 50000 + i * 5000
                for k in range(3):
                    x = (i * 3 + k) * 250000
                    lines += [
                        "G36*", f"X{x}Y0D02*",
                        f"X{x + w}Y0D01*", f"X{x + w}Y{h}D01*",
                        f"X{x}Y{h}D01*", f"X{x}Y0D01*", "G37*",
                    ]
            lines.append("M02*")
            inp.write_text("\n".join(lines) + "\n", encoding="ascii")
            rewrite_gerber(str(inp), str(out), "custom", tolerance_um=0.5)
            validate_target_file(str(out), "custom")
            text = out.read_bytes().decode("gbk")
            self.assertEqual(text.count("%AMMACRO"), 40)
            self.assertEqual(text.count("D03*"), 120)
            self.assertEqual(text.count("G36*"), 0)

    def test_rpo_flashes_macroized_once_and_duplicates_aliased(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "rpo.gbr"
            out = d / "out.gbr"
            lines = [
                "%FSLAX46Y46*%", "%MOMM*%", "%LPD*%",
                "%ADD10R,0.2X0.1*%", "%ADD20R,0.2X0.1*%",
                "%ADD11P,0.3X6X30*%", "%ADD12O,0.4X0.2*%",
                "%ADD13C,0.5*%", "G75*", "G01*",
            ]
            for k in range(20):
                x = k * 1000000
                lines += [
                    "D10*", f"X{x}Y0D03*",
                    "D20*", f"X{x}Y200000D03*",
                    "D11*", f"X{x}Y400000D03*",
                    "D12*", f"X{x}Y600000D03*",
                    "D13*", f"X{x}Y800000D03*",
                ]
            lines.append("M02*")
            inp.write_text("\n".join(lines) + "\n", encoding="ascii")
            rewrite_gerber(str(inp), str(out), "custom", tolerance_um=0.5)
            validate_target_file(str(out), "custom")
            text = out.read_bytes().decode("gbk")
            # R (duplicated D10/D20), P and O each define one macro; C stays C.
            self.assertEqual(text.count("%AMMACRO"), 3)
            self.assertEqual(text.count("D03*"), 100)
            self.assertNotIn("%ADDR", text)
            self.assertNotIn("%ADDO", text)
            self.assertNotIn("%ADDP", text)
            # Both D10 and D20 flashes were remapped to the canonical macro.
            self.assertTrue(text.count("D10") >= 1 or text.count("D20") >= 1)
            self.assertIn("%ADD13C,.500000*%", text)

            # tolerance=0: O stays true-arc region while R/P remain macros.
            out0 = d / "out0.gbr"
            rewrite_gerber(str(inp), str(out0), "custom", tolerance_um=0.0)
            validate_target_file(str(out0), "custom")
            text0 = out0.read_bytes().decode("gbk")
            self.assertEqual(text0.count("%AMMACRO"), 2)
            self.assertEqual(text0.count("G36*"), 20)
            self.assertEqual(text0.count("D03*"), 80)

    def test_tiny_arc_collapse_in_scaled_fast_region(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "tiny_arc.gbr"
            out = d / "out.gbr"
            # FS46 -> FS55 divides by 10; endpoint differs by 4 source units
            # but rounds to the same target point => must be dropped, not a
            # spurious 360-degree circle.
            inp.write_text(
                "%FSLAX46Y46*%\n%MOMM*%\n%LPD*%\n%ADD10C,0.1*%\n"
                "G75*\nG01*\nG36*\nG01X1000000Y0D02*\n"
                "X1500000Y0D01*\nG03X1500004Y0I2J0D01*\n"
                "X2000000Y500000D01*\nX1000000Y0D01*\nG37*\nM02*\n",
                encoding="ascii",
            )
            rewrite_gerber(str(inp), str(out), "custom", tolerance_um=0.5)
            validate_target_file(str(out), "custom")
            text = out.read_bytes().decode("gbk")
            self.assertIn("G36*", text)
            self.assertNotIn("G03X", text)


@unittest.skipIf(QApplication is None, "PyQt5 not available")
class StartupConfigUITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_no_json_keeps_default_state(self):
        from gerber_compressor.ui import MainWindow
        with mock.patch("gerber_compressor.ui.find_startup_config", return_value=None):
            w = MainWindow()
            try:
                self.assertIsNone(w._auto_config)
                self.assertFalse(w._auto_start_pending)
                self.assertFalse(w._auto_started)
                self.assertIsNone(w.thread)
            finally:
                w.close()
                self.app.processEvents()

    def test_invalid_json_keeps_default_state_with_log(self):
        from gerber_compressor.ui import MainWindow
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "GerberSlim.json"
            cfg.write_text("{ broken", encoding="utf-8")
            w = MainWindow(startup_config_path=str(cfg))
            try:
                self.assertIsNone(w._auto_config)
                self.assertFalse(w._auto_started)
                self.assertIn("启动配置", w.log_view.toPlainText())
            finally:
                w.close()
                self.app.processEvents()

    def test_auto_start_gerber_from_json(self):
        from gerber_compressor.ui import MainWindow
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "drawing.gbr"
            out = d / "auto_out.gbr"
            _write_small_gerber(inp)
            cfg = d / "GerberSlim.json"
            cfg.write_text(json.dumps({
                "input": "drawing.gbr",
                "output": "auto_out.gbr",
                "output_format": "x2",
                "tolerance_um": 0.25,
                "simplify_lines": False,
                "workers": 1,
                "chunk_size_mb": 1,
                "auto_start": True,
                "overwrite": True,
            }), encoding="utf-8")
            w = MainWindow(startup_config_path=str(cfg))
            try:
                self.assertEqual(w._format_profile_id(), "x2")
                self.assertAlmostEqual(w.tol_spin.value(), 0.25)
                self.assertEqual(w.input_edit.text(), str(inp.resolve()))
                self.assertEqual(w.output_edit.text(), str(out.resolve()))
                deadline = time.monotonic() + 25.0
                while time.monotonic() < deadline:
                    self.app.processEvents()
                    if out.exists() and not out.with_name(out.name + ".part").exists() and w.thread is None and w._auto_started:
                        break
                    time.sleep(0.02)
                self.assertTrue(w._auto_started)
                self.assertTrue(out.exists(), "auto compression did not produce output")
                validate_target_file(str(out), "x2")
                self.assertIn("自动配置模式", w.log_view.toPlainText())
                self.assertEqual(w.engine_label.text().split(" · ")[0], "完成")
            finally:
                if w.thread is not None and w.thread.isRunning():
                    w.thread.cancel()
                    w.thread.wait(3000)
                w.close()
                self.app.processEvents()

    def test_auto_start_gds_selected_layer_and_output(self):
        try:
            import gdstk
        except Exception:
            self.skipTest("gdstk not installed")
        from gerber_compressor.ui import MainWindow
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "tiny.gds"
            lib = gdstk.Library("LIB", unit=1e-6, precision=1e-9)
            cell = gdstk.Cell("TOP")
            rect1 = gdstk.rectangle((0, 0), (1, 1), layer=1, datatype=0)
            rect2 = gdstk.rectangle((2, 0), (4, 2), layer=2, datatype=0)
            cell.add(rect1, rect2)
            lib.add(cell)
            lib.write_gds(str(inp))
            cfg = d / "GerberSlim.json"
            cfg.write_text(json.dumps({
                "input": "tiny.gds",
                "layers": [2],
                "layer_outputs": {"2": "layer2_out.gbr"},
                "output_format": "custom",
                "workers": 1,
                "chunk_size_mb": 1,
                "auto_start": True,
                "overwrite": True,
            }), encoding="utf-8")
            w = MainWindow(startup_config_path=str(cfg))
            try:
                target = d / "layer2_out.gbr"
                deadline = time.monotonic() + 30.0
                while time.monotonic() < deadline:
                    self.app.processEvents()
                    if target.exists() and w.thread is None and w._auto_started:
                        break
                    time.sleep(0.03)
                self.assertTrue(w._auto_started)
                self.assertTrue(target.exists(), "GDS auto layer output missing")
                self.assertFalse((d / "tiny_L1.gbr").exists())
                validate_target_file(str(target), "custom")
                # layer table reflects the JSON selection
                checked = [
                    int(w.gds_table.item(r, 1).text())
                    for r in range(w.gds_table.rowCount())
                    if w.gds_table.item(r, 0).checkState() == 2
                ]
                self.assertEqual(checked, [2])
            finally:
                if w.thread is not None and w.thread.isRunning():
                    w.thread.cancel()
                    w.thread.wait(3000)
                w.close()
                self.app.processEvents()


@unittest.skipIf(QApplication is None, "PyQt5 not available")
class IconTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_icon_assets_and_packaging_configuration(self):
        from PIL import Image
        from gerber_compressor.ui import _app_icon, _assets_dir
        assets = _assets_dir()
        svg = assets / "app_icon.svg"
        png = assets / "app_icon.png"
        ico = assets / "app_icon.ico"
        self.assertTrue(svg.is_file() and svg.stat().st_size > 500)
        self.assertTrue(png.is_file() and ico.is_file())
        with Image.open(png) as im:
            self.assertEqual(im.size, (256, 256))
        with Image.open(ico) as ico_im:
            self.assertTrue(ico_im.ico.sizes())
            self.assertGreaterEqual(len(ico_im.ico.sizes()), 5)
        icon = _app_icon()
        self.assertIsInstance(icon, QIcon)
        self.assertFalse(icon.isNull())
        root = Path(__file__).resolve().parent.parent
        spec = (root / "GerberSlim.spec").read_text(encoding="utf-8")
        self.assertIn("app_icon.ico", spec)
        self.assertIn("icon=", spec)
        pyproject = (root / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn("assets/*", pyproject)


if __name__ == "__main__":
    unittest.main()
