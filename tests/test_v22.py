from __future__ import annotations

import re
import tempfile
import unittest
from pathlib import Path

from gerber_compressor.engine import CompressionEngine
from gerber_compressor.hardware import detect_hardware
from gerber_compressor.model import Options
from gerber_compressor.target_format import (
    TargetFormatError,
    rewrite_gerber,
    validate_custom_rs274x,
)

try:
    import gdstk
except Exception:  # pragma: no cover - optional dependency
    gdstk = None


def _sections(text: str):
    order: list[str] = []
    sections: dict[str, list[str]] = {}
    current = None
    for line in text.splitlines():
        if line.startswith("%LN") and line.endswith("*%"):
            current = line[3:-2]
            order.append(current)
            sections[current] = []
        elif current is not None and line != "M02*":
            sections[current].append(line)
    return order, sections


def _used_dcodes(lines) -> set[str]:
    return set(re.findall(r"G54D(\d+)\*", "\n".join(lines)))


@unittest.skipIf(gdstk is None, "gdstk not installed")
class LayerApertureIsolationV22Tests(unittest.TestCase):
    def test_combined_shared_apertures_are_layer_private(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "shared.gds"
            out = d / "shared.gbr"
            lib = gdstk.Library("LIB", unit=1e-6, precision=1e-9)
            cell = gdstk.Cell("TOP")
            for k in range(10):
                cell.add(gdstk.rectangle(
                    (k * 300, 0), (k * 300 + 40, 30),
                    layer=1, datatype=0,
                ))
            cell.add(gdstk.rectangle((0, 500), (40, 510), layer=1, datatype=0))
            cell.add(gdstk.rectangle((0, 2000), (40, 2030), layer=2, datatype=0))
            cell.add(gdstk.rectangle((0, 2500), (40, 2520), layer=2, datatype=0))
            lib.add(cell)
            lib.write_gds(str(inp))
            opts = Options(
                workers=1, chunk_size_mb=1, tolerance_um=0.5,
                output_format="custom", gds_layers="1,2",
                gds_layer_names=((1, "A"), (2, "B")),
            )
            CompressionEngine(
                str(inp), str(out), opts, detect_hardware()
            ).run()
            validate_custom_rs274x(str(out))
            text = out.read_bytes().decode("gbk")
            order, ss = _sections(text)
            self.assertEqual(order, ["A", "B", "玻璃MARK"])
            da = _used_dcodes(ss["A"])
            db = _used_dcodes(ss["B"])
            self.assertTrue(da and db)
            self.assertTrue(da.isdisjoint(db), (da, db))
            self.assertEqual(sum(1 for l in ss["A"] if l.endswith("D03*")), 11)
            self.assertEqual(sum(1 for l in ss["B"] if l.endswith("D03*")), 2)
            # Both shared and unique rectangle shapes on B have independent
            # cloned macro definitions under fresh D-codes.
            self.assertEqual(text.count("%AMMACRO"), 4)
            for dcode in da | db:
                self.assertIn(f"%ADD{dcode}MACRO{dcode}*%", text)

    def test_shared_c_and_macro_apertures_cloned_by_rewriter(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp_c = d / "c.gbr"
            out_c = d / "c_out.gbr"
            inp_c.write_text(
                "%FSLAX46Y46*%\n%MOMM*%\n%ADD10C,0.5*%\nG75*\nG01*\n"
                "%LNLayerA*%\n%LPD*%\nD10*\nX0Y0D03*\n"
                "%LNLayerB*%\n%LPD*%\nD10*\nX0Y100000D03*\nM02*\n",
                encoding="ascii",
            )
            rewrite_gerber(str(inp_c), str(out_c), "custom")
            validate_custom_rs274x(str(out_c))
            text_c = out_c.read_bytes().decode("gbk")
            order_c, ss_c = _sections(text_c)
            self.assertEqual(order_c, ["LayerA", "LayerB", "玻璃MARK"])
            self.assertEqual(_used_dcodes(ss_c["LayerA"]), {"10"})
            self.assertEqual(_used_dcodes(ss_c["LayerB"]), {"11"})
            self.assertIn("%ADD10C,.500000*%", text_c)
            self.assertIn("%ADD11C,.500000*%", text_c)
            self.assertIn("%ADD12C,0.000000*%", text_c)

            inp_m = d / "m.gbr"
            out_m = d / "m_out.gbr"
            inp_m.write_text(
                "%FSLAX46Y46*%\n%MOMM*%\n"
                "%AMMACRO11*\n"
                "4,1,4,-0.1,-0.05,0.1,-0.05,0.1,0.05,-0.1,0.05,"
                "-0.1,-0.05,0*\n%\n"
                "%ADD11MACRO11*%\nG75*\n"
                "%LNLayerA*%\n%LPD*%\nD11*\nX0Y0D03*\n"
                "%LNLayerB*%\n%LPD*%\nD11*\nX0Y100000D03*\nM02*\n",
                encoding="ascii",
            )
            rewrite_gerber(str(inp_m), str(out_m), "custom")
            validate_custom_rs274x(str(out_m))
            text_m = out_m.read_bytes().decode("gbk")
            _, ss_m = _sections(text_m)
            self.assertEqual(_used_dcodes(ss_m["LayerA"]), {"11"})
            self.assertEqual(_used_dcodes(ss_m["LayerB"]), {"12"})
            self.assertEqual(text_m.count("%AMMACRO"), 2)
            self.assertIn("%ADD11MACRO11*%", text_m)
            self.assertIn("%ADD12MACRO12*%", text_m)

    def test_layer_macro_templates_and_pending_reset_at_layer_boundary(self):
        def region(dx: int, dy: int, tweak: int = 0) -> str:
            return "\r\n".join([
                "G36*",
                f"G01X{dx + 10000}Y{dy}D02*",
                f"X{dx + 30000}Y{dy}D01*",
                f"G03X{dx + 40000}Y{dy + 10000}I0J10000D01*",
                f"G01X{dx + 40000}Y{dy + 20000}D01*",
                f"G03X{dx + 30000}Y{dy + 30000}I-10000J0D01*",
                f"G01X{dx + 10000}Y{dy + 30000}D01*",
                f"G03X{dx + tweak}Y{dy + 20000}I0J-10000D01*",
                f"G01X{dx + tweak}Y{dy + 10000}D01*",
                f"G03X{dx + 10000}Y{dy}I10000J0D01*",
                "G37*",
            ])

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "arcs.gbr"
            out = d / "out.gbr"
            lines = [
                "%FSLAX55Y55*MOMM*%",
                "%IR0*IPPOS*OFA0.00000B0.00000*MIA0B0*SFA1.00000B1.00000*%",
                "%ADD10C,.600000*%", "%ADD11C,0.000000*%",
                "G75*", "%LNLayerA*%", "%LPD*%",
            ]
            for k in range(20):
                lines.append(region(k * 100000, 0))
            lines += ["%LNLayerB*%", "%LPD*%", region(0, 500000, tweak=2)]
            lines += ["%LN玻璃MARK*%", "%LPD*%", "M02*"]
            inp.write_bytes(("\r\n".join(lines) + "\r\n").encode("gbk"))
            rewrite_gerber(str(inp), str(out), "custom", tolerance_um=0.5)
            validate_custom_rs274x(str(out))
            text = out.read_bytes().decode("gbk")
            order, ss = _sections(text)
            self.assertEqual(order, ["LayerA", "LayerB", "玻璃MARK"])
            a_body = "\n".join(ss["LayerA"])
            b_body = "\n".join(ss["LayerB"])
            self.assertEqual(a_body.count("D03*"), 20)
            self.assertEqual(b_body.count("G36*"), 1)
            self.assertEqual(b_body.count("D03*"), 0)
            # B keeps its exact 2-unit tweaked geometry instead of reusing
            # layer A's pre-baked macro template.
            self.assertIn("G03X2Y520000I0J-10000D01*", b_body)

    def test_high_dcode_layer_clone_reuses_free_gap(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "high.gbr"
            out = d / "high_out.gbr"
            inp.write_text(
                "%FSLAX46Y46*%\n%MOMM*%\n%ADD9998C,0.5*%\nG75*\n"
                "%LNLayerA*%\n%LPD*%\nD9998*\nX0Y0D03*\n"
                "%LNLayerB*%\n%LPD*%\nD9998*\nX0Y100000D03*\nM02*\n",
                encoding="ascii",
            )
            rewrite_gerber(str(inp), str(out), "custom")
            validate_custom_rs274x(str(out))
            text = out.read_bytes().decode("gbk")
            _, ss = _sections(text)
            da = _used_dcodes(ss["LayerA"])
            db = _used_dcodes(ss["LayerB"])
            self.assertEqual(da, {"9998"})
            self.assertEqual(db, {"10"})
            self.assertTrue(da.isdisjoint(db))
            self.assertIn("%ADD10C,.500000*%", text)
            self.assertIn("%ADD9999C,0.000000*%", text)

    def test_gbk_names_do_not_collide_with_utf8_interpretation(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "names.gds"
            out = d / "names.gbr"
            lib = gdstk.Library("LIB", unit=1e-6, precision=1e-9)
            cell = gdstk.Cell("TOP")
            cell.add(gdstk.rectangle((0, 0), (100, 100), layer=1, datatype=0))
            cell.add(gdstk.rectangle(
                (0, 1000), (100, 1100), layer=2, datatype=0
            ))
            lib.add(cell)
            lib.write_gds(str(inp))
            name1, name2 = "涓″·", "両塤"
            # The GBK bytes of name1 are also valid UTF-8 spelling name2.
            self.assertEqual(name1.encode("gbk").decode("utf-8"), name2)
            opts = Options(
                workers=1, chunk_size_mb=1, tolerance_um=0.5,
                output_format="custom", gds_layers="1,2",
                gds_layer_names=((1, name1), (2, name2)),
            )
            CompressionEngine(
                str(inp), str(out), opts, detect_hardware()
            ).run()
            validate_custom_rs274x(str(out))
            data = out.read_bytes()
            self.assertIn(b"%LN" + name1.encode("gbk") + b"*%", data)
            self.assertIn(b"%LN" + name2.encode("gbk") + b"*%", data)
            order, ss = _sections(data.decode("gbk"))
            self.assertEqual(order, [name1, name2, "玻璃MARK"])
            self.assertEqual(sum(1 for l in ss[name1] if l.endswith("D03*")), 1)
            self.assertEqual(sum(1 for l in ss[name2] if l.endswith("D03*")), 1)
            self.assertTrue(
                _used_dcodes(ss[name1]).isdisjoint(_used_dcodes(ss[name2]))
            )


class LayerValidationV22Tests(unittest.TestCase):
    def test_utf8_external_glass_layer_keeps_geometry_under_glass_mark(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "u.gbr"
            out = d / "o.gbr"
            src = (
                "%FSLAX46Y46*%\n%MOMM*%\n%LPD*%\nG75*\nG01*\n"
                "%ADD10C,0.5*%\nD10*\n%LN玻璃MARK*%\n%LPD*%\n"
                "X0Y0D03*\nM02*\n"
            ).encode("utf-8")
            inp.write_bytes(src)
            rewrite_gerber(str(inp), str(out), "custom")
            validate_custom_rs274x(str(out))
            text = out.read_bytes().decode("gbk")
            self.assertNotIn("鐜", text)
            order, ss = _sections(text)
            self.assertEqual(order, ["玻璃MARK"])
            self.assertIn("X0Y0D03*", ss["玻璃MARK"])

    def test_validator_resets_selected_aperture_at_layer_declaration(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            p = d / "bad_layer_aperture.gbr"
            base = (
                "%FSLAX55Y55*MOMM*%\r\n"
                "%IR0*IPPOS*OFA0.00000B0.00000*MIA0B0*SFA1.00000B1.00000*%\r\n"
                "%ADD10C,.500000*%\r\n%ADD11C,0.000000*%\r\nG75*\r\n"
                "%LNLayerA*%\r\n%LPD*%\r\nG54D10*\r\nX0Y0D03*\r\n"
                "%LNLayerB*%\r\n%LPD*%\r\n"
            ).encode("gbk")
            suffix = (
                "%LN玻璃MARK*%\r\n%LPD*%\r\nM02*\r\n"
            ).encode("gbk")
            p.write_bytes(base + b"X100000Y0D03*\r\n" + suffix)
            with self.assertRaises(TargetFormatError):
                validate_custom_rs274x(str(p))
            p.write_bytes(base + b"G54D10*\r\nX100000Y0D03*\r\n" + suffix)
            validate_custom_rs274x(str(p))

    def test_duplicate_sanitized_layer_name_raises_instead_of_merging(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "dup.gbr"
            out = d / "out.gbr"
            inp.write_text(
                "%FSLAX46Y46*%\n%MOMM*%\n%ADD10C,0.5*%\nG75*\nG01*\n"
                "%LNFL1*%\n%LPD*%\nD10*\nX0Y0D03*\n"
                "%LNFL1*%\n%LPD*%\nD10*\nX100000Y0D03*\nM02*\n",
                encoding="ascii",
            )
            with self.assertRaises(TargetFormatError):
                rewrite_gerber(str(inp), str(out), "custom")


if __name__ == "__main__":
    unittest.main()
