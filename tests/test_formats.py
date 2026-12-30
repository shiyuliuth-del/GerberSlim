from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from gerber_compressor import __version__
from gerber_compressor.engine import CompressionEngine
from gerber_compressor.hardware import detect_hardware
from gerber_compressor.model import Options
from gerber_compressor.profiles import (
    DEFAULT_PROFILE_ID,
    PROFILE_ORDER,
    PROFILES,
    X1,
    get_profile,
)
from gerber_compressor.target_format import (
    TargetFormatError,
    validate_target_file,
)
from gerber_compressor.ui import MainWindow

try:
    from PyQt5.QtWidgets import QApplication
except Exception:  # pragma: no cover
    QApplication = None


HEAD = "%FSLAX46Y46*%\n%MOMM*%\n%LPD*%\nG75*\nG01*\n"


def _engine(inp: Path, out: Path, profile: str = "x1", **kw):
    return CompressionEngine(
        str(inp), str(out),
        Options(
            workers=kw.pop("workers", 1),
            chunk_size_mb=kw.pop("chunk_size_mb", 1),
            tolerance_um=kw.pop("tolerance_um", 0.2),
            output_format=profile,
            **kw,
        ),
        detect_hardware(),
    )


class StandardProfileDefaultsTests(unittest.TestCase):
    def test_default_profile_is_x1_and_custom_is_removed(self):
        self.assertEqual(DEFAULT_PROFILE_ID, "x1")
        self.assertEqual(PROFILE_ORDER, ("x1", "x2", "x3"))
        self.assertEqual(tuple(PROFILES.keys()), ("x1", "x2", "x3"))
        self.assertEqual(get_profile(None).id, "x1")
        self.assertEqual(get_profile("").id, "x1")
        self.assertIn("Gerber X1", X1.label)
        for bad in ("custom", "custom_rs274x", "自定义", "自定义RS-274X", "rs274x_custom"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    get_profile(bad)
        opts = Options()
        self.assertEqual(opts.output_format, "x1")
        self.assertAlmostEqual(opts.tolerance_um, 0.2)
        self.assertFalse(opts.no_compress)
        with tempfile.TemporaryDirectory() as td:
            inp = Path(td) / "a.gbr"
            out = Path(td) / "b.gbr"
            inp.write_text(
                HEAD + "%ADD10C,0.5*%\nD10*\nX0Y0D03*\nM02*\n",
                encoding="ascii",
            )
            result = _engine(inp, out, "x1").run()
            self.assertIn("Gerber X1", result.gerber_version)
            info = validate_target_file(str(out), "x1")
            self.assertIn("Gerber X1", info.display())


class ModernProfileTests(unittest.TestCase):
    def test_x1_strips_x1_incompatible_constructs_and_canonicalises(self):
        src = (
            "%FSLAX24Y24*%\n%MOIN*%\n%TF.FileFunction,Copper,L1,Top*%\n"
            "%TA.AperFunction,SMDPad,CuDef*%\n%ADD10C,0.0100*%\n%TD*%\n"
            "G54D10*\nG04 comment*\nG01X0Y100D02*\nX1000Y100D01*\nM02*\n"
        )
        with tempfile.TemporaryDirectory() as td:
            inp = Path(td) / "x1.gbr"
            out = Path(td) / "o.gbr"
            inp.write_text(src, encoding="ascii")
            _engine(inp, out, "x1").run()
            data = out.read_bytes()
            text = data.decode("ascii")
            self.assertTrue(text.startswith("%FSLAX46Y46*%\n%MOMM*%\n"))
            for forbidden in ("%TF", "%TA", "%TO", "%TD", "G54", "G04", "LM", "LR", "LS"):
                self.assertNotIn(forbidden, text)
            self.assertIn("X2540000Y254000D01*", text)
            validate_target_file(str(out), "x1")
            # Strict validator rejects injected X2 attrs / deprecated G54.
            bad = Path(td) / "bad.gbr"
            bad.write_text(
                text.replace("%MOMM*%", "%MOMM*%\n%TF.Part,Single*%"),
                encoding="ascii",
            )
            with self.assertRaises(ValueError):
                validate_target_file(str(bad), "x1")
            bad.write_text(text.replace("G75*", "G54D10*\nG75*"), encoding="ascii")
            with self.assertRaises(ValueError):
                validate_target_file(str(bad), "x1")

    def test_x1_rejects_transform_but_x2_preserves_it(self):
        src = (
            HEAD + "%ADD10R,0.2X0.1*%\n%LR90*%\nD10*\nX100000Y100000D03*\n"
            "%LR0*%\nM02*\n"
        )
        with tempfile.TemporaryDirectory() as td:
            inp = Path(td) / "t.gbr"
            out1 = Path(td) / "o1.gbr"
            out2 = Path(td) / "o2.gbr"
            inp.write_text(src, encoding="ascii")
            with self.assertRaises(ValueError):
                _engine(inp, out1, "x1").run()
            _engine(inp, out2, "x2").run()
            text = out2.read_text("utf-8")
            self.assertIn("%LR90*%", text)
            self.assertIn(
                f"%TF.GenerationSoftware,GerberSlim,GerberSlim,{__version__}*%",
                text,
            )
            validate_target_file(str(out2), "x2")

    def test_x2_attributes_generation_md5_and_x3_stripping(self):
        src = (
            HEAD
            + "%TF.FileFunction,Copper,L1,Top*%\n%TF.MD5,0123456789abcdef0123456789abcdef*%\n"
            + "%TF.Part,Single*%\n%TA.AperFunction,SMDPad,CuDef*%\n"
            + "%ADD10C,0.5*%\n%TD*%\n%TO.UserAttr,Yes*%\nD10*\nX0Y0D03*\n%TD*%\nM02*\n"
        )
        with tempfile.TemporaryDirectory() as td:
            inp = Path(td) / "a.gbr"
            out = Path(td) / "o.gbr"
            inp.write_text(src, encoding="ascii")
            _engine(inp, out, "x2").run()
            text = out.read_text("utf-8")
            self.assertIn(
                f"%TF.GenerationSoftware,GerberSlim,GerberSlim,{__version__}*%",
                text,
            )
            self.assertIn("%TF.FileFunction,Copper,L1,Top*%", text)
            self.assertNotIn("%TF.MD5", text)
            ta = text.index("%TA.AperFunction,SMDPad,CuDef*%")
            add = text.index("%ADD10C,0.5*%")
            td_clear = text.index("%TD*%", add)
            self.assertLess(ta, add)
            self.assertLess(add, td_clear)
            self.assertIn("%TO.UserAttr,Yes*%", text)
            validate_target_file(str(out), "x2")
            # X3 component attributes are stripped in X2 mode.
            x3 = (
                HEAD + "%TF.FileFunction,Component,L1,Top*%\n"
                "%TA.AperFunction,ComponentMain*%\n%ADD10C,0.5*%\n%TD*%\n"
                "%TO.C,R1*%\nD10*\nX0Y0D03*\nM02*\n"
            )
            inp.write_text(x3, encoding="ascii")
            _engine(inp, out, "x2").run()
            t2 = out.read_text("utf-8")
            self.assertNotIn("Component", t2)
            self.assertNotIn("%TO.C", t2)
            validate_target_file(str(out), "x2")

    def test_x3_preserves_component_attributes_and_updates_cmnt(self):
        src = (
            HEAD + "%TF.FileFunction,Component,L1,Top*%\n"
            "%TA.AperFunction,ComponentMain*%\n%ADD10C,0.5*%\n%TD*%\n"
            "%TO.C,R1*%\n%TO.CMnt,Fiducial*%\nD10*\nX0Y0D03*\nM02*\n"
        )
        with tempfile.TemporaryDirectory() as td:
            inp = Path(td) / "x3.gbr"
            out = Path(td) / "o.gbr"
            inp.write_text(src, encoding="ascii")
            _engine(inp, out, "x3").run()
            text = out.read_text("utf-8")
            self.assertIn("%TF.FileFunction,Component,L1,Top*%", text)
            self.assertIn("%TA.AperFunction,ComponentMain*%", text)
            self.assertIn("%TO.C,R1*%", text)
            self.assertIn("%TO.CMnt,Pressfit*%", text)
            validate_target_file(str(out), "x3")

    def test_x2_region_peg_grammar_and_strict_validator_mutation(self):
        src = (
            HEAD + "%ADD10C,0.1*%\nD10*\nG36*\nX0Y0D02*\n"
            "X100000Y0D01*\nX100000Y100000D01*\nX0Y0D01*\nG37*\nM02*\n"
        )
        with tempfile.TemporaryDirectory() as td:
            inp = Path(td) / "p.gbr"
            out = Path(td) / "o.gbr"
            inp.write_text(src, encoding="ascii")
            _engine(inp, out, "x2").run()
            text = out.read_text("utf-8")
            self.assertIn("G36*\nX0Y0D02*", text)
            validate_target_file(str(out), "x2")
            bad = Path(td) / "bad.gbr"
            bad.write_text(
                text.replace("G36*\nX0Y0D02*", "G36*\nG01*\nX0Y0D02*"),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                validate_target_file(str(bad), "x2")

    def test_wide_coordinates_auto_promote_fsla_x56(self):
        src = (
            "%FSLAX56Y56*%\n%MOMM*%\n%ADD10C,0.5*%\nG01*\nD10*\n"
            "X12000000000Y0D03*\nM02*\n"
        )
        with tempfile.TemporaryDirectory() as td:
            inp = Path(td) / "w.gbr"
            out = Path(td) / "o.gbr"
            inp.write_text(src, encoding="ascii")
            _engine(inp, out, "x2").run()
            text = out.read_text("utf-8")
            self.assertTrue(text.startswith("%FSLAX56Y56*%\n"))
            validate_target_file(str(out), "x2")

    def test_tiny_arc_collapse_does_not_become_full_circle(self):
        src = (
            "%FSLAX47Y47*%\n%MOMM*%\n%LPD*%\nG75*\nG01*\n"
            "%ADD10C,0.1*%\nD10*\nG36*\nX0Y0D02*\n"
            "X10000000Y0D01*\nG03X10000004Y0I-2J1000000D01*\n"
            "G01X0Y0D01*\nG37*\nM02*\n"
        )
        with tempfile.TemporaryDirectory() as td:
            inp = Path(td) / "t.gbr"
            out = Path(td) / "o.gbr"
            inp.write_text(src, encoding="ascii")
            _engine(inp, out, "x1").run()
            text = out.read_text("ascii")
            # The tiny 4-unit arc collapses on the 4.6 grid; it must be
            # dropped rather than becoming a spurious 360-degree full circle.
            self.assertNotIn("G03*", text)
            validate_target_file(str(out), "x1")

    def test_x3_component_outline_is_not_filled_solid(self):
        src = (
            HEAD + "%TF.FileFunction,Component,L1,Top*%\n%ADD10C,0.1*%\n"
            "D10*\nX0Y0D02*\nX1000000Y0D01*\nX1000000Y1000000D01*\n"
            "X0Y1000000D01*\nX0Y0D01*\nM02*\n"
        )
        with tempfile.TemporaryDirectory() as td:
            inp = Path(td) / "x3.gbr"
            out = Path(td) / "o.gbr"
            inp.write_text(src, encoding="ascii")
            result = _engine(inp, out, "x3").run()
            self.assertEqual(result.stats.filled_paths, 0)
            text = out.read_text("utf-8")
            self.assertNotIn("G36*", text)
            self.assertIn("X0Y0D01*", text)
            validate_target_file(str(out), "x3")

    def test_multi_layer_ln_gerber_input_is_rejected(self):
        from gerber_compressor.target_format import rewrite_gerber
        src = (
            HEAD + "%ADD10C,0.5*%\n%LNLayerA*%\n%LPD*%\nD10*\nX0Y0D03*\n"
            "%LNLayerB*%\n%LPD*%\nX100000Y0D03*\nM02*\n"
        )
        with tempfile.TemporaryDirectory() as td:
            inp = Path(td) / "multi_ln.gbr"
            out = Path(td) / "out.gbr"
            inp.write_text(src, encoding="ascii")
            with self.assertRaises(TargetFormatError):
                rewrite_gerber(str(inp), str(out), "x1")
            with self.assertRaises(ValueError) as ctx:
                _engine(inp, out, "x1").run()
            self.assertIn("多个图形图层", str(ctx.exception))
            self.assertFalse(out.exists())


@unittest.skipIf(QApplication is None, "PyQt5 not available")
class FormatUITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_dropdown_has_only_standard_formats_and_no_compress_toggles_controls(self):
        w = MainWindow()
        try:
            items = [w.format_combo.itemData(i) for i in range(w.format_combo.count())]
            self.assertEqual(items, ["x1", "x2", "x3"])
            self.assertEqual(w.format_combo.findData("custom"), -1)
            # Switching between X1/X2/X3 keeps standard compression options enabled.
            w.chk_no_compress.setChecked(False)
            w.format_combo.setCurrentIndex(w.format_combo.findData("x1"))
            w._update_format_capabilities()
            self.assertEqual(w._current_options().output_format, "x1")
            self.assertTrue(w.tol_spin.isEnabled())
            self.assertTrue(w.chk_lines.isEnabled())
            self.assertTrue(w.chk_flashes.isEnabled())
            self.assertTrue(w.chk_merged.isEnabled())
            self.assertEqual(w.start_btn.text(), "开始压缩")

            # Enabling no-compress disables compression options and updates button text.
            w.chk_no_compress.setChecked(True)
            w._update_format_capabilities()
            self.assertFalse(w.tol_spin.isEnabled())
            self.assertFalse(w.chk_lines.isEnabled())
            self.assertFalse(w.chk_flashes.isEnabled())
            self.assertFalse(w.chk_compat.isEnabled())
            self.assertTrue(w._current_options().no_compress)
            self.assertIn("不压缩", w.start_btn.text())

            # _set_busy(True -> False) preserves no-compress disabled states.
            w._set_busy(True)
            w._set_busy(False)
            self.assertFalse(w.tol_spin.isEnabled())
            self.assertFalse(w.chk_lines.isEnabled())

            # Disabling no-compress restores controls.
            w.chk_no_compress.setChecked(False)
            w._update_format_capabilities()
            self.assertTrue(w.tol_spin.isEnabled())
            self.assertTrue(w.chk_lines.isEnabled())
            self.assertFalse(w._current_options().no_compress)
            self.assertEqual(w.start_btn.text(), "开始压缩")
        finally:
            w.chk_no_compress.setChecked(False)
            w.format_combo.setCurrentIndex(w.format_combo.findData("x1"))
            w._update_format_capabilities()
            w.close()
            self.app.processEvents()

    def test_cli_format_and_defaults(self):
        from gerber_compressor.cli import build_parser
        p = build_parser()
        args = p.parse_args(["in.gbr"])
        self.assertEqual(args.output_format, "x1")
        self.assertAlmostEqual(args.tolerance_um, 0.2)
        self.assertFalse(args.no_compress)
        args = p.parse_args(["in.gbr", "--format", "x2", "--no-compress"])
        self.assertEqual(args.output_format, "x2")
        self.assertTrue(args.no_compress)
        args = p.parse_args(["in.gbr", "--gerber-version", "x3"])
        self.assertEqual(args.output_format, "x3")
        with self.assertRaises(SystemExit):
            p.parse_args(["in.gbr", "--format", "custom"])


if __name__ == "__main__":
    unittest.main()
