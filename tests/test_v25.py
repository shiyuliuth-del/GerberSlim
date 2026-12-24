from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from gerber_compressor.autoconfig import load_startup_config
from gerber_compressor.runlog import RunLog, default_log_path

try:
    from PyQt5.QtWidgets import QApplication
except Exception:  # pragma: no cover
    QApplication = None


_HEAD = "%FSLAX46Y46*%\n%MOMM*%\n%LPD*%\nG75*\nG01*\n"


def _small_gerber(path: Path) -> None:
    path.write_text(
        _HEAD
        + "G36*\nX0Y0D02*\nX100000Y0D01*\nX100000Y50000D01*\n"
        "X0Y50000D01*\nX0Y0D01*\nG37*\nM02*\n",
        encoding="ascii",
    )


class RunLogV25Tests(unittest.TestCase):
    def test_single_file_is_truncated_on_each_open(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            path = d / "GerberSlim.log"
            first = RunLog(str(path)).open()
            self.assertTrue(first.available)
            first.status("启动", "first")
            first.write("FIRST-RUN-MARKER")
            first.close()
            text = path.read_text(encoding="utf-8")
            self.assertIn("STATUS 启动", text)
            self.assertIn("FIRST-RUN-MARKER", text)
            self.assertIn("GerberSlim", text)

            second = RunLog(str(path)).open()
            second.write("SECOND-RUN-MARKER")
            second.close()
            text2 = path.read_text(encoding="utf-8")
            self.assertNotIn("FIRST-RUN-MARKER", text2)
            self.assertIn("SECOND-RUN-MARKER", text2)
            self.assertEqual(
                [p.name for p in d.iterdir() if p.is_file()],
                ["GerberSlim.log"],
            )


    def test_log_path_cannot_truncate_protected_input_or_config(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "input.gbr"
            inp.write_text("ORIGINAL-INPUT", encoding="ascii")
            cfg = d / "GerberSlim.json"
            cfg.write_text("{\"input\":\"input.gbr\"}", encoding="utf-8")
            log = RunLog(str(inp), protected_paths=[inp, cfg]).open()
            self.assertFalse(log.available)
            self.assertEqual(inp.read_text(encoding="ascii"), "ORIGINAL-INPUT")
            self.assertEqual(
                cfg.read_text(encoding="utf-8"),
                "{\"input\":\"input.gbr\"}",
            )
            # Default candidates skip a protected collision and fall back.
            good = d / "GerberSlim.log"
            with mock.patch(
                "gerber_compressor.runlog._candidate_paths",
                return_value=[str(cfg), str(good)],
            ):
                log2 = RunLog(protected_paths=[cfg]).open()
                self.assertTrue(log2.available)
                self.assertEqual(log2.path, str(good))
                log2.close()
            self.assertEqual(
                cfg.read_text(encoding="utf-8"),
                "{\"input\":\"input.gbr\"}",
            )

    def test_default_log_path_honors_env_override(self):
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "custom.log"
            with mock.patch.dict(
                os.environ, {"GERBERSLIM_LOG_PATH": str(target)}, clear=False
            ):
                self.assertEqual(default_log_path(), str(target.resolve()))

    def test_unwritable_primary_falls_back_to_another_single_file(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            blocker = d / "blocked"
            blocker.write_text("x", encoding="utf-8")
            primary = blocker / "GerberSlim.log"
            fallback = d / "fallback.log"
            with mock.patch(
                "gerber_compressor.runlog._candidate_paths",
                return_value=[str(primary), str(fallback)],
            ):
                log = RunLog().open()
                self.assertTrue(log.available)
                self.assertEqual(log.path, str(fallback))
                log.write("FALLBACK-MARKER")
                log.close()
            self.assertIn(
                "FALLBACK-MARKER", fallback.read_text(encoding="utf-8")
            )
            self.assertEqual(
                {p.name for p in d.iterdir() if p.is_file()},
                {"blocked", "fallback.log"},
            )


class StartupJsonV25Tests(unittest.TestCase):

    def test_overwrite_false_preserves_existing_converted_intermediate(self):
        from gerber_compressor.engine import CompressionEngine
        from gerber_compressor.hardware import detect_hardware
        from gerber_compressor.model import Options
        try:
            import gdstk
        except Exception:
            self.skipTest("gdstk not installed")
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "in.gds"
            out = d / "out.gbr"
            lib = gdstk.Library("LIB", unit=1e-6, precision=1e-9)
            cell = gdstk.Cell("TOP")
            cell.add(gdstk.rectangle((0, 0), (100, 50), layer=1, datatype=0))
            lib.add(cell)
            lib.write_gds(str(inp))
            existing = d / "out_converted.gbr"
            existing.write_text("KEEP-ME", encoding="ascii")
            CompressionEngine(
                str(inp), str(out),
                Options(
                    workers=1, chunk_size_mb=1, tolerance_um=0.5,
                    output_format="custom", gds_layers="1",
                    overwrite=False,
                ),
                detect_hardware(),
            ).run()
            self.assertEqual(existing.read_text(encoding="ascii"), "KEEP-ME")
            self.assertTrue(out.exists())
            self.assertTrue((d / "out_source.gbr").exists())
            with self.assertRaises(ValueError):
                CompressionEngine(
                    str(inp), str(out),
                    Options(
                        workers=1, chunk_size_mb=1, tolerance_um=0.5,
                        output_format="custom", gds_layers="1",
                        overwrite=False,
                    ),
                    detect_hardware(),
                ).run()

    def test_auto_start_aliases_control_immediate_output(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            drawing = d / "drawing.gbr"
            _small_gerber(drawing)
            for alias, value in (
                ("auto_start_conversion", False),
                ("start_immediately", False),
                ("run_on_start", False),
                ("启动后直接开始", False),
                ("auto_start_conversion", True),
            ):
                cfg_path = d / "GerberSlim.json"
                cfg_path.write_text(json.dumps({
                    "input": drawing.name,
                    "output": "out.gbr",
                    alias: value,
                }), encoding="utf-8")
                cfg = load_startup_config(str(cfg_path))
                self.assertEqual(cfg.auto_start, bool(value), alias)


    def test_protected_standard_flashes_are_lowered_to_g36(self):
        from gerber_compressor.target_format import (
            rewrite_gerber, validate_custom_rs274x,
        )
        text = (
            "%FSLAX46Y46*%\n%MOMM*%\n%LPD*%\nG75*\nG01*\n"
            "G04 GERBERSLIM PACKAGE PROTECT 1*\n"
            "%ADD10C,0.5*%\n%ADD11R,0.2X0.1*%\n"
            "D10*\nX0Y0D03*\nD11*\nX100000Y0D03*\nM02*\n"
        )
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "protected.gbr"
            out = d / "out.gbr"
            inp.write_text(text, encoding="ascii")
            rewrite_gerber(str(inp), str(out), "custom")
            validate_custom_rs274x(str(out))
            result = out.read_bytes().decode("gbk")
            self.assertEqual(result.count("D03*"), 0)
            self.assertEqual(result.count("%AMMACRO"), 0)
            self.assertEqual(result.count("G36*"), 2)
            self.assertRegex(result, r"G0[23]")


    def test_protected_zero_length_circular_stroke_stays_g36(self):
        from gerber_compressor.target_format import (
            rewrite_gerber, validate_custom_rs274x,
        )
        text = (
            "%FSLAX46Y46*%\n%MOMM*%\n%LPD*%\nG75*\nG01*\n"
            "G04 GERBERSLIM PACKAGE PROTECT 1*\n"
            "%ADD10C,0.6*%\nD10*\nX0Y0D02*\nX0Y0D01*\nM02*\n"
        )
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "zero.gbr"
            out = d / "out.gbr"
            inp.write_text(text, encoding="ascii")
            rewrite_gerber(str(inp), str(out), "custom")
            validate_custom_rs274x(str(out))
            result = out.read_bytes().decode("gbk")
            self.assertEqual(result.count("D03*"), 0)
            self.assertEqual(result.count("%AMMACRO"), 0)
            self.assertEqual(result.count("G36*"), 1)
            self.assertRegex(result, r"G0[23]")


    def test_p_aperture_accepts_two_parameter_form(self):
        from gerber_compressor.target_format import (
            rewrite_gerber, validate_custom_rs274x,
        )
        text = (
            "%FSLAX46Y46*%\n%MOMM*%\n%LPD*%\nG75*\nG01*\n"
            "%ADD10P,1X6*%\nD10*\nX0Y0D03*\nM02*\n"
        )
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "p.gbr"
            out = d / "out.gbr"
            inp.write_text(text, encoding="ascii")
            rewrite_gerber(str(inp), str(out), "custom")
            validate_custom_rs274x(str(out))
            result = out.read_bytes().decode("gbk")
            self.assertEqual(result.count("D03*"), 1)
            self.assertEqual(result.count("%AMMACRO"), 1)
            self.assertEqual(result.count("G36*"), 0)


    def test_v23_exact_alias_disables_both_safety_modes(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            drawing = d / "drawing.gbr"
            _small_gerber(drawing)
            cfg_path = d / "GerberSlim.json"
            cfg_path.write_text(json.dumps({
                "input": drawing.name,
                "v23_exact": True,
                "package_safe": True,
                "macro_safe": True,
            }), encoding="utf-8")
            cfg = load_startup_config(str(cfg_path))
            self.assertFalse(cfg.options.package_safe)
            self.assertFalse(cfg.options.macro_safe)


    def test_nested_region_contours_are_rejected_for_custom_not_filled(self):
        from gerber_compressor.target_format import (
            TargetFormatError, rewrite_gerber, validate_target_file,
        )
        text = (
            "%FSLAX46Y46*%\n%MOMM*%\n%LPD*%\nG75*\nG01*\n"
            "G36*\nG01X0Y0D02*\nX1000000Y0D01*\n"
            "X1000000Y1000000D01*\nX0Y1000000D01*\nX0Y0D01*\n"
            "G01X300000Y300000D02*\nX300000Y700000D01*\n"
            "X700000Y700000D01*\nX700000Y300000D01*\n"
            "X300000Y300000D01*\nG37*\nM02*\n"
        )
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "hole.gbr"
            inp.write_text(text, encoding="ascii")
            with self.assertRaises(TargetFormatError) as ctx:
                rewrite_gerber(str(inp), str(d / "c.gbr"), "custom")
            self.assertIn("嵌套", str(ctx.exception))
            x2 = d / "x2.gbr"
            rewrite_gerber(str(inp), str(x2), "x2")
            validate_target_file(str(x2), "x2")
            out = x2.read_text(encoding="utf-8")
            self.assertGreaterEqual(out.count("D02*"), 2)


    def test_x2_validator_rejects_mismatched_arc_radius(self):
        from gerber_compressor.validation import (
            GerberValidationError, validate_gerber_file,
        )
        head = (
            "%FSLAX46Y46*%\n%MOMM*%\n%ADD10C,0.1*%\n"
            "G75*\nG01*\nD10*\nX0Y0D02*\n"
        )
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            good = d / "good.gbr"
            good.write_text(
                head + "G03*\nX100000Y0I50000J0D01*\nM02*\n",
                encoding="ascii",
            )
            validate_gerber_file(str(good), strict_profile="x2")
            bad = d / "bad.gbr"
            bad.write_text(
                head + "G03*\nX200000Y0I50000J0D01*\nM02*\n",
                encoding="ascii",
            )
            with self.assertRaises(GerberValidationError) as ctx:
                validate_gerber_file(str(bad), strict_profile="x2")
            self.assertIn("半径", str(ctx.exception))


    def test_cli_log_collision_with_input_is_rejected_without_truncation(self):
        from gerber_compressor.cli import main as cli_main
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "drawing.gbr"
            _small_gerber(inp)
            original = inp.read_bytes()
            rc = cli_main([str(inp), "--output", str(d / "out.gbr"),
                           "--log", str(inp), "--quiet"])
            self.assertEqual(rc, 2)
            self.assertEqual(inp.read_bytes(), original)


    def test_c_apertures_equal_after_six_decimals_are_deduplicated(self):
        from gerber_compressor.target_format import (
            rewrite_gerber, validate_custom_rs274x,
        )
        text = (
            "%FSLAX46Y46*%\n%MOMM*%\n%LPD*%\nG75*\nG01*\n"
            "%ADD10C,0.1000001*%\n%ADD11C,0.1000002*%\n"
            "D10*\nX0Y0D03*\nD11*\nX100000Y0D03*\nM02*\n"
        )
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "c.gbr"
            out = d / "out.gbr"
            inp.write_text(text, encoding="ascii")
            rewrite_gerber(str(inp), str(out), "custom")
            validate_custom_rs274x(str(out))
            result = out.read_bytes().decode("gbk")
            self.assertEqual(result.count("C,.100000*%"), 1)
            self.assertEqual(result.count("D03*"), 2)

    def test_full_startup_settings_and_relative_paths(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            drawing = d / "drawing.gbr"
            _small_gerber(drawing)
            cfg_path = d / "GerberSlim.json"
            cfg_path.write_text(json.dumps({
                "input": "drawing.gbr",
                "output": "results/out.gbr",
                "auto_start": False,
                "options": {
                    "output_format": "custom",
                    "tolerance_um": 0.25,
                    "workers": 2,
                    "memory_limit_gb": 1.5,
                    "chunk_size_mb": 4,
                    "simplify_lines": True,
                    "fit_arcs": True,
                    "fit_circles": True,
                    "flash_circles": False,
                    "package_safe": True,
                    "macro_safe": False,
                },
            }), encoding="utf-8")
            cfg = load_startup_config(str(cfg_path))
            self.assertFalse(cfg.auto_start)
            self.assertTrue(cfg.options.package_safe)
            self.assertFalse(cfg.options.macro_safe)
            self.assertEqual(Path(cfg.output_path), d / "results" / "out.gbr")
            self.assertEqual(cfg.options.tolerance_um, 0.25)
            self.assertEqual(cfg.options.workers, 2)
            self.assertFalse(cfg.options.flash_circles)


@unittest.skipIf(QApplication is None, "PyQt5 not installed")
class GuiRunLogV25Tests(unittest.TestCase):

    def test_auto_start_false_manual_options_keep_hidden_json_fields(self):
        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "drawing.gbr"
            _small_gerber(inp)
            cfg_path = d / "GerberSlim.json"
            cfg_path.write_text(json.dumps({
                "input": inp.name,
                "output": "out.gbr",
                "auto_start": False,
                "max_contour_points": 1234,
                "verbose": True,
                "chunk_size_mb": 0.75,
                "package_group": False,
            }), encoding="utf-8")
            with mock.patch.dict(
                os.environ,
                {"GERBERSLIM_LOG_PATH": str(d / "run.log")},
                clear=False,
            ):
                from gerber_compressor.ui import MainWindow
                w = MainWindow(startup_config_path=str(cfg_path))
                try:
                    opts = w._current_options()
                    self.assertEqual(opts.max_contour_points, 1234)
                    self.assertTrue(opts.verbose)
                    self.assertAlmostEqual(opts.chunk_size_mb, 0.75)
                    self.assertFalse(opts.package_group)
                finally:
                    w._run_log.close()
                    w.close()

    def test_gui_append_log_writes_single_file(self):
        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "GerberSlim.log"
            with mock.patch.dict(
                os.environ, {"GERBERSLIM_LOG_PATH": str(path)}, clear=False
            ):
                from gerber_compressor.ui import MainWindow
                w = MainWindow(startup_config_path=str(Path(td) / "none.json"))
                try:
                    w._append_log("GUI-LOG-MARKER")
                    self.assertEqual(w._run_log.path, str(path))
                finally:
                    w._run_log.close()
                    w.close()
            text = path.read_text(encoding="utf-8")
            self.assertIn("GUI-LOG-MARKER", text)
            self.assertIn("STATUS 启动", text)


if __name__ == "__main__":
    unittest.main()
