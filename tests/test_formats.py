from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from gerber_compressor import __version__
from gerber_compressor.engine import CompressionEngine
from gerber_compressor.hardware import detect_hardware
from gerber_compressor.model import Options
from gerber_compressor.profiles import CUSTOM, PROFILES, get_profile
from gerber_compressor.target_format import (
    TargetFormatError,
    _fmt_ad_custom,
    validate_target_file,
)
from gerber_compressor.ui import MainWindow

try:
    from PyQt5.QtWidgets import QApplication
except Exception:  # pragma: no cover
    QApplication = None


HEAD = "%FSLAX46Y46*%\n%MOMM*%\n%LPD*%\nG75*\nG01*\n"

CUSTOM_SAMPLE = """%FSLAX55Y55*MOMM*%
%IR0*IPPOS*OFA0.00000B0.00000*MIA0B0*SFA1.00000B1.00000*%
%AMMACRO11*
4,1,4,-0.100000,-0.050000,0.100000,-0.050000,0.100000,0.050000,-0.100000,0.050000,-0.100000,-0.050000,0*
%
%AMMACRO12*
4,1,4,-0.099998,-0.050004,0.100002,-0.049996,0.099998,0.050004,-0.100002,0.049996,-0.099998,-0.050004,0*
%
%ADD10C,.600000*%
%ADD11MACRO11*%
%ADD12MACRO12*%
%ADD15C,0.000000*%
G75*
%LNFL1*%
%LPD*%
G36*
G01X1000000Y1000000D02*
X1020000Y1000000D01*
G03X1025000Y1005000I0J5000D01*
G01X1025000Y1015000D01*
X1000000Y1015000D01*
X1000000Y1000000D01*
G37*
G54D11*
X500000Y500000D03*
X500000Y750000D03*
G54D12*
X-500000Y500000D03*
%LN玻璃MARK*%
%LPD*%
G54D10*
X-24695000Y24053000D03*
X24695000Y24053000D03*
X24695000Y-24053000D03*
X-24695000Y-24053000D03*
M02*
"""


def _engine(inp: Path, out: Path, profile: str, **kw):
    return CompressionEngine(
        str(inp), str(out),
        Options(
            workers=kw.pop("workers", 1),
            chunk_size_mb=kw.pop("chunk_size_mb", 1),
            tolerance_um=kw.pop("tolerance_um", 0.5),
            output_format=profile,
            **kw,
        ),
        detect_hardware(),
    )


class CustomFormatTests(unittest.TestCase):
    def test_default_profile_is_custom_and_display_reports_it(self):
        self.assertEqual(CUSTOM.id, "custom")
        self.assertEqual(get_profile(None).id, "custom")
        self.assertIn("自定义RS-274X", CUSTOM.label)
        with tempfile.TemporaryDirectory() as td:
            inp = Path(td) / "a.gbr"
            out = Path(td) / "b.gbr"
            inp.write_text(
                HEAD + "%ADD10C,0.5*%\nD10*\nX0Y0D03*\nM02*\n",
                encoding="ascii",
            )
            result = _engine(inp, out, "custom").run()
            self.assertIn("自定义RS-274X", result.gerber_version)

    def test_custom_minimal_sample_roundtrip_and_byte_rules(self):
        with tempfile.TemporaryDirectory() as td:
            inp = Path(td) / "sample.gbr"
            out = Path(td) / "out.gbr"
            inp.write_bytes(CUSTOM_SAMPLE.replace("\n", "\r\n").encode("gbk"))
            _engine(inp, out, "custom").run()
            data = out.read_bytes()
            self.assertFalse(data.startswith(b"\xef\xbb\xbf"))
            self.assertTrue(data.endswith(b"M02*\r\n"))
            self.assertNotIn(b"\r\n\r\n", data)
            self.assertNotIn(b"\n", data.replace(b"\r\n", b""))
            gbk_line = "%LN玻璃MARK*%\r\n".encode("gbk")
            self.assertIn(gbk_line + b"%LPD*%\r\n", data)
            text = data.decode("gbk")
            self.assertTrue(text.startswith("%FSLAX55Y55*MOMM*%\r\n"))
            self.assertIn(
                "%IR0*IPPOS*OFA0.00000B0.00000*MIA0B0*SFA1.00000B1.00000*%\r\n",
                text,
            )
            self.assertNotIn("G04", text)
            self.assertNotIn("%TF", text)
            self.assertNotIn("%TA", text)
            self.assertNotIn("%TO", text)
            self.assertNotIn("%TD", text)
            self.assertNotIn("%LPC", text)
            self.assertNotIn("%LR", text)
            self.assertIn("%ADD15C,0.000000*%", text)
            info = validate_target_file(str(out), "custom")
            self.assertIn("自定义RS-274X", info.display())

    def test_custom_repeated_rectangles_lowered_to_macros(self):
        lines = [HEAD.rstrip(), "%ADD10C,0.1*%"]
        for k in range(4):
            x = k * 200000
            lines += [
                "G36*", f"X{x}Y0D02*", f"X{x + 100000}Y0D01*",
                f"X{x + 100000}Y50000D01*", f"X{x}Y50000D01*",
                f"X{x}Y0D01*", "G37*",
            ]
        lines.append("M02*")
        with tempfile.TemporaryDirectory() as td:
            inp = Path(td) / "r.gbr"
            out = Path(td) / "o.gbr"
            inp.write_text("\n".join(lines) + "\n", encoding="ascii")
            result = _engine(inp, out, "custom").run()
            text = out.read_bytes().decode("gbk")
            self.assertIn("%AMMACRO", text)
            self.assertEqual(text.count("D03*"), 4)
            self.assertNotIn("%ADDR", text)
            self.assertNotIn("%ADD11R", text)
            validate_target_file(str(out), "custom")
            self.assertLess(result.output_size, result.input_size)

    def test_custom_outside_stroke_is_expanded_to_region(self):
        text = (
            HEAD + "%ADD10C,0.1*%\nD10*\nX0Y0D02*\nX1000000Y0D01*\nM02*\n"
        )
        with tempfile.TemporaryDirectory() as td:
            inp = Path(td) / "s.gbr"
            out = Path(td) / "o.gbr"
            inp.write_text(text, encoding="ascii")
            _engine(inp, out, "custom").run()
            data = out.read_bytes().decode("gbk")
            self.assertIn("G36*", data)
            self.assertIn("G02X", data)
            # Custom validator rejects any outside-region D01/D02 stroke.
            validate_target_file(str(out), "custom")

    def test_custom_utf8_layer_name_outputs_exact_gbk_bytes(self):
        src = (
            HEAD + "%ADD10C,0.5*%\nD10*\n"
            "%LN玻璃MARK*%\n%LPD*%\nX0Y0D03*\nM02*\n"
        ).encode("utf-8")
        with tempfile.TemporaryDirectory() as td:
            inp = Path(td) / "u.gbr"
            out = Path(td) / "o.gbr"
            inp.write_bytes(src)
            _engine(inp, out, "custom").run()
            data = out.read_bytes()
            expected = b"%LN" + "玻璃MARK".encode("gbk") + b"*%\r\n"
            self.assertIn(expected, data)

    def test_custom_rejects_active_clear_polarity_and_accepts_dead_lpc(self):
        active = (
            HEAD + "%ADD10C,0.5*%\n%LPC*%\nD10*\nX0Y0D03*\n%LPD*%\nM02*\n"
        )
        with tempfile.TemporaryDirectory() as td:
            inp = Path(td) / "c.gbr"
            out = Path(td) / "o.gbr"
            inp.write_text(active, encoding="ascii")
            with self.assertRaises(ValueError) as ctx:
                _engine(inp, out, "custom").run()
            self.assertIn("LPC", str(ctx.exception))
            dead = HEAD + "%ADD10C,0.5*%\n%LPC*%\n%LPD*%\nD10*\nX0Y0D03*\nM02*\n"
            inp.write_text(dead, encoding="ascii")
            _engine(inp, out, "custom").run()
            validate_target_file(str(out), "custom")

    def test_custom_rejects_holed_aperture_and_nonidentity_image_params(self):
        cases = {
            "hole": HEAD + "%ADD10C,0.5X0.2*%\nD10*\nX0Y0D03*\nM02*\n",
            "ir": (
                "%FSLAX46Y46*%\n%MOMM*%\n%IR90*%\n%ADD10C,0.5*%\n"
                "G01*\nD10*\nX0Y0D03*\nM02*\n"
            ),
            "sf": (
                "%FSLAX46Y46*%\n%MOMM*%\n%SFA2.0B2.0*%\n%ADD10C,0.5*%\n"
                "G01*\nD10*\nX0Y0D03*\nM02*\n"
            ),
        }
        for name, text in cases.items():
            with self.subTest(name=name), tempfile.TemporaryDirectory() as td:
                inp = Path(td) / "i.gbr"
                out = Path(td) / "o.gbr"
                inp.write_text(text, encoding="ascii")
                with self.assertRaises(ValueError):
                    _engine(inp, out, "custom").run()

    def test_custom_validator_rejects_spec_violations(self):
        base = (
            "%FSLAX55Y55*MOMM*%\r\n"
            "%IR0*IPPOS*OFA0.00000B0.00000*MIA0B0*SFA1.00000B1.00000*%\r\n"
            "%ADD10C,.600000*%\r\n%ADD11C,0.000000*%\r\nG75*\r\n"
            "%LNFL1*%\r\n%LPD*%\r\nG36*\r\nG01X0Y0D02*\r\n"
            "X100000Y0D01*\r\nX100000Y100000D01*\r\nX0Y100000D01*\r\n"
            "X0Y0D01*\r\nG37*\r\n%LN玻璃MARK*%\r\n%LPD*%\r\nM02*\r\n"
        ).encode("gbk")
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "ok.gbr"
            p.write_bytes(base)
            validate_target_file(str(p), "custom")
            mutations = {
                "lf": base.replace(b"\r\n", b"\n"),
                "bom": b"\xef\xbb\xbf" + base,
                "blank": base.replace(b"G75*\r\n", b"G75*\r\n\r\n"),
                "g04": base.replace(b"G75*", b"G04 note*\r\nG75*"),
                "tf": base.replace(b"G75*", b"%TF.FileFunction,Copper,L1,Top*%\r\nG75*"),
                "lpc": base.replace(b"%LPD*%", b"%LPC*%", 1),
                "no_placeholder": base.replace(b"%ADD11C,0.000000*%\r\n", b""),
                "bare_d": base.replace(
                    b"G37*", b"G37*\r\nD10*\r\nX0Y0D03*\r\nG37*"
                ),
                "region_g01_after": base.replace(
                    b"G36*\r\nG01X0Y0D02*", b"G36*\r\nG01*\r\nX0Y0D02*"
                ),
                "zero_line": base.replace(
                    b"X100000Y0D01*\r\n", b"X0Y0D01*\r\n", 1
                ),
                "arc_radius": base.replace(
                    b"X100000Y100000D01*",
                    b"G03X100000Y100000I10000J0D01*",
                ),
                "macro_bad": base.replace(
                    b"%ADD10C,.600000*%\r\n",
                    b"%AMMACRO12*\r\n4,1,4,0.0,0,1,0,1,1,0,1,0,0,0*\r\n%\r\n"
                    b"%ADD10C,.600000*%\r\n",
                ),
            }
            for name, data in mutations.items():
                with self.subTest(name=name):
                    p.write_bytes(data)
                    with self.assertRaises(TargetFormatError):
                        validate_target_file(str(p), "custom")

    def test_custom_formatting_edges(self):
        self.assertEqual(_fmt_ad_custom(0.6), ".600000")
        self.assertEqual(_fmt_ad_custom(0.9999999), "1.000000")
        self.assertEqual(_fmt_ad_custom(0.0), "0.000000")
        self.assertEqual(_fmt_ad_custom(4e-7), "0.000000")
        self.assertEqual(_fmt_ad_custom(1.2), "1.200000")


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
            data.decode("ascii")
            text = data.decode("ascii")
            self.assertTrue(text.startswith("%FSLAX46Y46*%\n%MOMM*%\n"))
            for forbidden in ("%TF", "%TA", "%TO", "%TD", "G54", "G04", "LM", "LR", "LS"):
                self.assertNotIn(forbidden, text)
            self.assertIn("X2540000Y254000D01*", text)
            validate_target_file(str(out), "x1")
            # Strict validator rejects injected X2 attrs / deprecated G54.
            bad = Path(td) / "bad.gbr"
            bad.write_text(text.replace("%MOMM*%", "%MOMM*%\n%TF.Part,Single*%"), encoding="ascii")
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
            self.assertIn("G36*\nD02" if False else "G36*\nX0Y0D02*", text)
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

    def test_custom_tiny_arc_collapse_does_not_become_full_circle(self):
        src = (
            HEAD + "%ADD10C,0.1*%\nD10*\nG36*\nX0Y0D02*\n"
            "X1000000Y0D01*\nG03X1000004Y0I-2J100000D01*\n"
            "G01X0Y0D01*\nG37*\nM02*\n"
        )
        with tempfile.TemporaryDirectory() as td:
            inp = Path(td) / "t.gbr"
            out = Path(td) / "o.gbr"
            inp.write_text(src, encoding="ascii")
            _engine(inp, out, "custom").run()
            text = out.read_bytes().decode("gbk")
            # The tiny 4-unit arc collapses to the same 5.5-grid point; it
            # must be dropped, never emitted as a 360-degree G03 full circle.
            self.assertNotIn("G03X0Y0", text)
            validate_target_file(str(out), "custom")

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


@unittest.skipIf(QApplication is None, "PyQt5 not available")
class FormatUITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_dropdown_default_custom_and_disable_rules_restore(self):
        w = MainWindow()
        try:
            # Settings from prior test runs may persist; start from X2 with
            # all options checked, then verify switching to custom.
            w.format_combo.setCurrentIndex(w.format_combo.findData("x2"))
            w._update_format_capabilities()
            for cb in (w.chk_flashes, w.chk_strokes, w.chk_merged):
                cb.setChecked(True)
            w.format_combo.setCurrentIndex(w.format_combo.findData("custom"))
            w._update_format_capabilities()
            self.assertEqual(w.format_combo.currentData(), "custom")
            # V17: standard aperture recognition is compatible with custom
            # (C flashes stay C; R/P/O are written once as %AM macros).
            self.assertTrue(w.chk_flashes.isEnabled())
            self.assertTrue(w.chk_strokes.isEnabled())
            self.assertFalse(w.chk_merged.isEnabled())
            self.assertTrue(w.chk_flashes.isChecked())
            self.assertTrue(w.chk_strokes.isChecked())
            self.assertTrue(w.chk_lines.isEnabled())
            opts = w._current_options()
            self.assertEqual(opts.output_format, "custom")
            self.assertTrue(opts.flash_circles)
            self.assertTrue(opts.recover_capsules)
            self.assertFalse(opts.recover_merged_strokes)
            # Switch to X2: checkboxes re-enable and restore preference.
            w.format_combo.setCurrentIndex(w.format_combo.findData("x2"))
            self.assertTrue(w.chk_flashes.isEnabled())
            self.assertTrue(w.chk_strokes.isEnabled())
            self.assertTrue(w.chk_merged.isEnabled())
            self.assertTrue(w.chk_flashes.isChecked())
            self.assertEqual(w._current_options().output_format, "x2")
            # Switching back disables strokes/merged again; flashes remain
            # available for custom.  _set_busy(False) must not break rules.
            w.format_combo.setCurrentIndex(w.format_combo.findData("custom"))
            w._set_busy(True)
            w._set_busy(False)
            self.assertTrue(w.chk_flashes.isEnabled())
            self.assertTrue(w.chk_strokes.isEnabled())
            self.assertFalse(w.chk_merged.isEnabled())
        finally:
            # Do not persist the test's X2 selection into the user's settings.
            w.format_combo.setCurrentIndex(w.format_combo.findData("custom"))
            w._update_format_capabilities()
            w.close()
            self.app.processEvents()

    def test_cli_format_option_defaults_and_parses(self):
        from gerber_compressor.cli import build_parser
        p = build_parser()
        args = p.parse_args(["in.gbr"])
        self.assertEqual(args.output_format, "custom")
        args = p.parse_args(["in.gbr", "--format", "x1"])
        self.assertEqual(args.output_format, "x1")
        args = p.parse_args(["in.gbr", "--gerber-version", "x3"])
        self.assertEqual(args.output_format, "x3")


if __name__ == "__main__":
    unittest.main()
