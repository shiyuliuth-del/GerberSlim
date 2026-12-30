from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from gerber_compressor.autoconfig import AutoConfigError, load_startup_config
from gerber_compressor.cli import build_parser, main as cli_main
from gerber_compressor.converter import ConversionError, convert_to_gerber
from gerber_compressor.engine import CompressionEngine
from gerber_compressor.hardware import detect_hardware
from gerber_compressor.jobplan import build_auto_gds_jobs
from gerber_compressor.model import Options
from gerber_compressor.profiles import (
    DEFAULT_PROFILE_ID,
    PROFILE_ORDER,
    PROFILES,
    get_profile,
)
from gerber_compressor.target_format import (
    TargetFormatError,
    rewrite_gerber,
    validate_target_file,
)

try:
    import gdstk
except Exception:  # pragma: no cover
    gdstk = None

try:
    from PyQt5.QtCore import QSettings
    from PyQt5.QtWidgets import QApplication
except Exception:  # pragma: no cover
    QApplication = None
    QSettings = None


_HEAD = "%FSLAX46Y46*%\n%MOMM*%\n%LPD*%\nG75*\nG01*\n"


def _write_rect_gerber(path: Path, count: int = 4) -> None:
    lines = [_HEAD.rstrip()]
    for k in range(count):
        x = k * 200000
        lines += [
            "G36*",
            f"X{x}Y0D02*",
            f"X{x + 100000}Y0D01*",
            f"X{x + 100000}Y50000D01*",
            f"X{x}Y50000D01*",
            f"X{x}Y0D01*",
            "G37*",
        ]
    lines.append("M02*")
    path.write_text("\n".join(lines) + "\n", encoding="ascii")


def _write_sample_gds(path: Path, layers: tuple[int, ...] = (1,)) -> None:
    lib = gdstk.Library("LIB", unit=1e-6, precision=1e-9)
    cell = gdstk.Cell("TOP")
    for layer in layers:
        for k in range(4):
            x = k * 200
            y = layer * 100
            cell.add(gdstk.rectangle((x, y), (x + 100, y + 50), layer=layer, datatype=0))
    lib.add(cell)
    lib.write_gds(str(path))


class StandardSingleLayerTests(unittest.TestCase):
    def test_defaults_x1_and_0_2_um_across_core_cli_and_autoconfig(self):
        self.assertEqual(DEFAULT_PROFILE_ID, "x1")
        self.assertEqual(PROFILE_ORDER, ("x1", "x2", "x3"))
        self.assertEqual(tuple(PROFILES.keys()), ("x1", "x2", "x3"))
        self.assertEqual(get_profile(None).id, "x1")
        self.assertEqual(get_profile("").id, "x1")

        opts = Options()
        self.assertEqual(opts.output_format, "x1")
        self.assertAlmostEqual(opts.tolerance_um, 0.2)
        self.assertFalse(opts.no_compress)

        args = build_parser().parse_args(["input.gbr"])
        self.assertEqual(args.output_format, "x1")
        self.assertAlmostEqual(args.tolerance_um, 0.2)
        self.assertFalse(args.no_compress)

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "a.gbr"
            _write_rect_gerber(inp)
            cfg_path = d / "GerberSlim.json"
            cfg_path.write_text(json.dumps({"input": "a.gbr"}), encoding="utf-8")
            cfg = load_startup_config(str(cfg_path))
            self.assertEqual(cfg.options.output_format, "x1")
            self.assertAlmostEqual(cfg.options.tolerance_um, 0.2)
            self.assertFalse(cfg.options.no_compress)

    def test_custom_format_is_rejected_everywhere(self):
        for bad in ("custom", "custom_rs274x", "自定义", "自定义RS-274X"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    get_profile(bad)
                with self.assertRaises(ValueError):
                    Options(output_format=bad).validate()

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "in.gbr"
            out = d / "out.gbr"
            _write_rect_gerber(inp)
            with self.assertRaises(ValueError):
                CompressionEngine(
                    str(inp), str(out),
                    Options(workers=1, output_format="custom"),
                    detect_hardware(),
                ).run()
            with self.assertRaises(ValueError):
                rewrite_gerber(str(inp), str(out), "custom")
            with self.assertRaises(ValueError):
                validate_target_file(str(inp), "custom")

            cfg_path = d / "GerberSlim.json"
            cfg_path.write_text(json.dumps({
                "input": "in.gbr", "output_format": "custom",
            }), encoding="utf-8")
            with self.assertRaises(AutoConfigError):
                load_startup_config(str(cfg_path))

        with self.assertRaises(SystemExit):
            build_parser().parse_args(["in.gbr", "--format", "custom"])

    def test_multi_layer_gerber_is_deleted_and_rejected(self):
        with self.assertRaises(ValueError):
            Options(gds_layers="1,2").validate()

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "a.gbr"
            _write_rect_gerber(inp)
            for key in ("multi_layer", "multi_gerber", "多层Gerber"):
                cfg_path = d / "GerberSlim.json"
                cfg_path.write_text(json.dumps({
                    "input": "a.gbr", key: True,
                }, ensure_ascii=False), encoding="utf-8")
                with self.assertRaises(AutoConfigError):
                    load_startup_config(str(cfg_path))

            # Gerber input containing two graphic %LN layers is rejected in both modes.
            multi_ln = d / "multi_ln.gbr"
            multi_ln.write_text(
                _HEAD
                + "%ADD10C,0.2*%\n%LNTop*%\n%LPD*%\nD10*\nX0Y0D03*\n"
                + "%LNBot*%\n%LPD*%\nX100000Y0D03*\nM02*\n",
                encoding="ascii",
            )
            with self.assertRaises(TargetFormatError):
                rewrite_gerber(str(multi_ln), str(d / "rw_fail.gbr"), "x1")
            for no_compress in (False, True):
                out = d / f"out_{no_compress}.gbr"
                with self.assertRaises(ValueError) as ctx:
                    CompressionEngine(
                        str(multi_ln), str(out),
                        Options(workers=1, no_compress=no_compress),
                        detect_hardware(),
                    ).run()
                self.assertIn("多个图形图层", str(ctx.exception))
                self.assertFalse(out.exists())

            # Single graphic %LN layer (even with an empty trailing %LN) is accepted
            # and stripped into clean standard Gerber X1.
            single_ln = d / "single_ln.gbr"
            single_ln.write_text(
                _HEAD
                + "%ADD10C,0.2*%\n%LNTop*%\n%LPD*%\nD10*\nX0Y0D03*\n"
                + "%LNEmpty*%\n%LPD*%\nM02*\n",
                encoding="ascii",
            )
            out_ok = d / "single_ok.gbr"
            CompressionEngine(
                str(single_ln), str(out_ok),
                Options(workers=1),
                detect_hardware(),
            ).run()
            self.assertNotIn("%LN", out_ok.read_text("ascii"))
            validate_target_file(str(out_ok), "x1")

    def test_gerber_no_compress_mode_skips_compression_and_outputs_standard(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "rects.gbr"
            _write_rect_gerber(inp, count=4)

            out_comp = d / "compressed"
            CompressionEngine(
                str(inp), str(out_comp),
                Options(workers=1, chunk_size_mb=1, no_compress=False),
                detect_hardware(),
            ).run()
            comp_text = out_comp.read_text("ascii")
            self.assertEqual(comp_text.count("D03*"), 4)
            self.assertEqual(comp_text.count("G36*"), 0)
            validate_target_file(str(out_comp), "x1")

            out_raw = d / "uncompressed"
            res_raw = CompressionEngine(
                str(inp), str(out_raw),
                Options(workers=1, chunk_size_mb=1, no_compress=True),
                detect_hardware(),
            ).run()
            raw_text = out_raw.read_text("ascii")
            self.assertEqual(res_raw.converted_path, "")
            self.assertEqual(raw_text.count("G36*"), 4)
            self.assertEqual(raw_text.count("D03*"), 0)
            validate_target_file(str(out_raw), "x1")
            self.assertEqual(
                sorted(p.name for p in d.iterdir()),
                ["compressed", "rects.gbr", "uncompressed"],
            )

    @unittest.skipIf(gdstk is None, "gdstk not installed")
    def test_gds_compressed_vs_no_compress_and_no_extra_converted_file(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "board.gds"
            _write_sample_gds(inp, layers=(1, 2))

            # Multi-layer GDS cannot be converted into a single Gerber drawing.
            with self.assertRaises(ConversionError):
                convert_to_gerber(str(inp), str(d / "bad.gbr"))
            with self.assertRaises(ConversionError):
                convert_to_gerber(str(inp), str(d / "bad2.gbr"), layers={1, 2})

            # Compressed mode (default): only final compressed Gerber exists, NO _converted.gbr.
            comp_dir = d / "comp"
            comp_dir.mkdir()
            comp_out = comp_dir / "L1_final"
            res_comp = CompressionEngine(
                str(inp), str(comp_out),
                Options(workers=1, chunk_size_mb=1, gds_layers="1"),
                detect_hardware(),
            ).run()
            self.assertEqual(res_comp.converted_path, "")
            self.assertEqual(sorted(p.name for p in comp_dir.iterdir()), ["L1_final"])
            comp_text = comp_out.read_text("ascii")
            self.assertEqual(comp_text.count("D03*"), 4)
            self.assertEqual(comp_text.count("G36*"), 0)
            validate_target_file(str(comp_out), "x1")

            # No-compress mode: ONLY pre-compression standard Gerber exists, for x1/x2/x3.
            for fmt in ("x1", "x2", "x3"):
                raw_dir = d / f"raw_{fmt}"
                raw_dir.mkdir()
                raw_out = raw_dir / f"exact_{fmt}"
                res_raw = CompressionEngine(
                    str(inp), str(raw_out),
                    Options(
                        workers=1, chunk_size_mb=1, gds_layers="1",
                        output_format=fmt, no_compress=True,
                    ),
                    detect_hardware(),
                ).run()
                self.assertEqual(res_raw.converted_path, "")
                self.assertEqual(
                    sorted(p.name for p in raw_dir.iterdir()),
                    [f"exact_{fmt}"],
                )
                raw_text = raw_out.read_text("utf-8")
                self.assertEqual(raw_text.count("G36*"), 4)
                self.assertEqual(raw_text.count("D03*"), 0)
                if fmt == "x1":
                    self.assertNotIn("%TF", raw_text)
                else:
                    self.assertIn("%TF.GenerationSoftware,GerberSlim", raw_text)
                validate_target_file(str(raw_out), fmt)

    @unittest.skipIf(gdstk is None, "gdstk not installed")
    def test_strict_filenames_and_no_compress_via_cli_jobplan_and_headless(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "panel.gds"
            _write_sample_gds(inp, layers=(1, 2))

            # CLI --no-compress with exact extensionless filename.
            cli_dir = d / "cli_out"
            cli_dir.mkdir()
            cli_target = cli_dir / "L1_raw_exact"
            rc = cli_main([
                str(inp),
                "--gds-layer", "1",
                "--no-compress",
                "--output", str(cli_target),
                "--workers", "1",
                "--chunk-mb", "1",
                "--quiet",
            ])
            self.assertEqual(rc, 0)
            self.assertEqual(
                sorted(p.name for p in cli_dir.iterdir()),
                ["L1_raw_exact"],
            )
            self.assertEqual(cli_target.read_text("ascii").count("G36*"), 4)
            self.assertEqual(cli_target.read_text("ascii").count("D03*"), 0)
            validate_target_file(str(cli_target), "x1")

            # Headless JSON with no_compress aliases & exact per-layer filenames
            # (no .gbr appended, no _converted/_compressed added).
            hl_dir = d / "hl_out"
            hl_dir.mkdir()
            cfg_path = d / "GerberSlim.json"
            cfg_path.write_text(json.dumps({
                "input": "panel.gds",
                "output_dir": "hl_out",
                "layers": [1, 2],
                "layer_outputs": {"1": "M1_plain", "2": "M2.gtl"},
                "不压缩模式": True,
                "headless": True,
                "log_file": "hl.log",
                "status_file": "status.json",
                "result_file": "result.json",
                "options": {"workers": 1, "chunk_size_mb": 1},
            }, ensure_ascii=False), encoding="utf-8")
            cfg = load_startup_config(str(cfg_path))
            self.assertTrue(cfg.options.no_compress)
            jobs = build_auto_gds_jobs(cfg, cfg.options, str(inp), [1, 2])
            self.assertEqual(
                [j[1] for j in jobs],
                [str((hl_dir / "M1_plain").resolve()),
                 str((hl_dir / "M2.gtl").resolve())],
            )
            self.assertEqual([j[2].gds_layers for j in jobs], ["1", "2"])

            import main as entry
            out_buf = io.StringIO()
            err_buf = io.StringIO()
            with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
                rc2 = entry.main(["--no-window", "--config", str(cfg_path)])
            self.assertEqual(rc2, 0, err_buf.getvalue())
            self.assertEqual(
                sorted(p.name for p in hl_dir.iterdir()),
                ["M1_plain", "M2.gtl"],
            )
            for fname in ("M1_plain", "M2.gtl"):
                p = hl_dir / fname
                text = p.read_text("ascii")
                self.assertEqual(text.count("G36*"), 4)
                self.assertEqual(text.count("D03*"), 0)
                validate_target_file(str(p), "x1")
            res = json.loads((d / "result.json").read_text(encoding="utf-8"))
            self.assertTrue(res["ok"])
            self.assertEqual(
                res["outputs"],
                [str((hl_dir / "M1_plain").resolve()),
                 str((hl_dir / "M2.gtl").resolve())],
            )


@unittest.skipIf(QApplication is None, "PyQt5 not available")
class StandardSingleLayerGuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_gui_defaults_migrate_legacy_settings_to_x1_and_0_2_um(self):
        from gerber_compressor.ui import MainWindow
        with tempfile.TemporaryDirectory() as td:
            ini = Path(td) / "settings.ini"
            legacy = QSettings(str(ini), QSettings.IniFormat)
            legacy.setValue("tolerance_v2", 0.5)
            legacy.setValue("output_format", "custom")
            legacy.sync()
            with mock.patch(
                "gerber_compressor.ui.QSettings",
                side_effect=lambda *a, **kw: QSettings(str(ini), QSettings.IniFormat),
            ), mock.patch(
                "gerber_compressor.ui.find_startup_config", return_value=None
            ), mock.patch.dict(
                os.environ, {"GERBERSLIM_LOG_PATH": str(Path(td) / "run.log")}, clear=False
            ):
                w = MainWindow()
                try:
                    self.assertEqual(w.format_combo.currentData(), "x1")
                    self.assertEqual(
                        [w.format_combo.itemData(i) for i in range(w.format_combo.count())],
                        ["x1", "x2", "x3"],
                    )
                    self.assertAlmostEqual(w.tol_spin.value(), 0.2)
                    self.assertFalse(w.chk_no_compress.isChecked())
                    self.assertFalse(hasattr(w, "chk_multi_layer"))
                finally:
                    w._run_log.close()
                    w.close()
                    self.app.processEvents()

    @unittest.skipIf(gdstk is None, "gdstk not installed")
    def test_gui_table_strict_filenames_in_compressed_and_no_compress_modes(self):
        from gerber_compressor.ui import MainWindow
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            for mode_name, no_compress in (("compressed", False), ("no_compress", True)):
                sub = d / mode_name
                sub.mkdir()
                inp = sub / "design.gds"
                _write_sample_gds(inp, layers=(1, 2, 3))
                with mock.patch(
                    "gerber_compressor.ui.find_startup_config", return_value=None
                ), mock.patch.dict(
                    os.environ, {"GERBERSLIM_LOG_PATH": str(d / f"{mode_name}.log")}, clear=False
                ):
                    w = MainWindow()
                    try:
                        w.input_edit.setText(str(inp))
                        w._layer_path = str(inp)
                        w._layer_generation = 1
                        w._on_layers_done(str(inp), 1, [(1, 4), (2, 4), (3, 4)])
                        w.chk_no_compress.setChecked(no_compress)
                        w._update_format_capabilities()

                        wanted = ["custom_plain", "top.gtl", "layer3.gbr"]
                        for row, name in enumerate(wanted):
                            edit = w.gds_table.cellWidget(row, 3)
                            edit.setText(name)
                            edit.editingFinished.emit()
                            self.assertEqual(edit.text(), name)

                        opts = w._current_options()
                        self.assertEqual(opts.no_compress, no_compress)
                        self.assertEqual(opts.output_format, "x1")
                        jobs = w._collect_gds_jobs(opts, str(inp))
                        self.assertIsNotNone(jobs)
                        self.assertEqual(
                            [Path(j[1]).name for j in jobs],
                            wanted,
                        )
                        for j_inp, j_out, j_opt, _layer in jobs:
                            res = CompressionEngine(
                                j_inp, j_out,
                                Options(
                                    workers=1,
                                    chunk_size_mb=1,
                                    tolerance_um=j_opt.tolerance_um,
                                    output_format=j_opt.output_format,
                                    no_compress=j_opt.no_compress,
                                    gds_layers=j_opt.gds_layers,
                                ),
                                detect_hardware(),
                            ).run()
                            self.assertEqual(res.converted_path, "")
                            validate_target_file(j_out, "x1")
                            txt = Path(j_out).read_text("ascii")
                            if no_compress:
                                self.assertEqual(txt.count("G36*"), 4)
                                self.assertEqual(txt.count("D03*"), 0)
                            else:
                                self.assertEqual(txt.count("D03*"), 4)
                                self.assertEqual(txt.count("G36*"), 0)
                        self.assertEqual(
                            sorted(p.name for p in sub.iterdir()),
                            sorted(["design.gds"] + wanted),
                        )
                    finally:
                        w._run_log.close()
                        w.close()
                        self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
