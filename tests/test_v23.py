from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from gerber_compressor.target_format import (
    TargetFormatError,
    _Rewriter,
    rewrite_gerber,
    validate_custom_rs274x,
)

HEAD = "%FSLAX46Y46*%\n%MOMM*%\n%LPD*%\nG75*\nG01*\n"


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


class LayerOrderingV23Tests(unittest.TestCase):
    def test_implicit_fl1_geometry_then_explicit_fl1_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "implicit.gbr"
            out = d / "out.gbr"
            inp.write_text(
                HEAD + "%ADD10C,0.5*%\nD10*\nX0Y0D03*\n"
                "%LNFL1*%\n%LPD*%\nD10*\nX100000Y0D03*\nM02*\n",
                encoding="ascii",
            )
            with self.assertRaises(TargetFormatError) as ctx:
                rewrite_gerber(str(inp), str(out), "custom")
            self.assertIn("FL1", str(ctx.exception))

    def test_implicit_fl1_geometry_then_named_layer2_stays_separate(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "implicit_ok.gbr"
            out = d / "out.gbr"
            inp.write_text(
                HEAD + "%ADD10C,0.5*%\nD10*\nX0Y0D03*\n"
                "%LNLayer2*%\n%LPD*%\nD10*\nX100000Y0D03*\nM02*\n",
                encoding="ascii",
            )
            rewrite_gerber(str(inp), str(out), "custom")
            validate_custom_rs274x(str(out))
            text = out.read_bytes().decode("gbk")
            order, ss = _sections(text)
            self.assertEqual(order, ["FL1", "Layer2", "玻璃MARK"])
            self.assertIn("G54D10*", ss["FL1"])
            self.assertIn("G54D11*", ss["Layer2"])

    def test_ln_inside_unclosed_region_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "bad_region.gbr"
            out = d / "out.gbr"
            inp.write_text(
                HEAD + "%ADD10C,0.5*%\n"
                "%LNLayerA*%\n%LPD*%\nG36*\nG01X0Y0D02*\n"
                "X100000Y0D01*\n%LNLayerB*%\n%LPD*%\n"
                "X100000Y100000D01*\nX0Y0D01*\nG37*\nM02*\n",
                encoding="ascii",
            )
            with self.assertRaises(TargetFormatError) as ctx:
                rewrite_gerber(str(inp), str(out), "custom")
            self.assertIn("区域", str(ctx.exception))


class EncodingAndAllocatorV23Tests(unittest.TestCase):
    def test_external_utf8_name_valid_gb2312_prefers_utf8(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "utf8_name.gbr"
            out = d / "out.gbr"
            src = (
                HEAD + "%ADD10C,0.5*%\nD10*\n"
                "%LN线路*%\n%LPD*%\nX0Y0D03*\nM02*\n"
            ).encode("utf-8")
            inp.write_bytes(src)
            rewrite_gerber(str(inp), str(out), "custom")
            validate_custom_rs274x(str(out))
            data = out.read_bytes()
            self.assertIn(b"%LN" + "线路".encode("gbk") + b"*%", data)
            self.assertNotIn(b"%LN" + "绾胯矾".encode("gbk") + b"*%", data)

    def test_high_dcode_online_macroization_reuses_gap(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "high.gbr"
            out = d / "out.gbr"
            lines = [
                "%FSLAX46Y46*%", "%MOMM*%", "%ADD9998C,0.1*%",
                "G75*", "G01*", "%LNLayerA*%", "%LPD*%",
            ]
            for k in range(12):
                x = k * 200000
                lines += [
                    "G36*", f"X{x}Y0D02*",
                    f"X{x + 100000}Y0D01*",
                    f"X{x + 100000}Y50000D01*",
                    f"X{x}Y50000D01*",
                    f"X{x}Y0D01*", "G37*",
                ]
            lines += ["%LN玻璃MARK*%", "%LPD*%", "M02*"]
            inp.write_bytes(("\n".join(lines) + "\n").encode("gbk"))
            rewrite_gerber(str(inp), str(out), "custom", tolerance_um=0.5)
            validate_custom_rs274x(str(out))
            text = out.read_bytes().decode("gbk")
            self.assertEqual(text.count("D03*"), 12)
            self.assertEqual(text.count("G36*"), 0)
            adds = [l for l in text.splitlines() if l.startswith("%ADD")]
            self.assertEqual(adds[:2], [
                "%ADD9998C,.100000*%",
                "%ADD10MACRO10*%",
            ])
            self.assertEqual(adds[-1], "%ADD9999C,0.000000*%")

    def test_allocator_reserves_placeholder_slot(self):
        rw = object.__new__(_Rewriter)
        rw._used_output_dcodes = set(range(10, 9999))  # 10..9998 = 9989
        rw.custom_d_counter = 9
        rw._gap_dcode_cursor = 9
        self.assertEqual(rw._find_free_custom_d(allow_gaps=True), 0)
        # With two free slots left (9998, 9999) one may be allocated while
        # still leaving a free placeholder code.
        rw._used_output_dcodes = set(range(10, 9998))  # 10..9997 = 9988
        self.assertEqual(rw._find_free_custom_d(allow_gaps=True), 9998)


class ValidatorV23Tests(unittest.TestCase):
    def _base(self, extra_lines):
        lines = [
            "%FSLAX55Y55*MOMM*%",
            "%IR0*IPPOS*OFA0.00000B0.00000*MIA0B0*SFA1.00000B1.00000*%",
            *extra_lines,
            "%ADD11C,0.000000*%",
            "G75*",
            "%LNFL1*%", "%LPD*%",
            "%LN玻璃MARK*%", "%LPD*%",
            "M02*",
        ]
        return ("\r\n".join(lines) + "\r\n").encode("gbk")

    def test_validator_rejects_duplicate_add_definition(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "dup_add.gbr"
            p.write_bytes(self._base([
                "%ADD10C,.500000*%",
                "%ADD10C,.600000*%",
            ]))
            with self.assertRaises(TargetFormatError) as ctx:
                validate_custom_rs274x(str(p))
            self.assertIn("重复定义", str(ctx.exception))

    def test_validator_rejects_duplicate_macro_name(self):
        macro = [
            "%AMMACRO10*",
            "4,1,3,0.000000,0.000000,0.100000,0.000000,"
            "0.000000,0.100000,0.000000,0.000000,0*",
            "%",
        ]
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "dup_macro.gbr"
            p.write_bytes(self._base([
                *macro, *macro,
                "%ADD10MACRO10*%",
            ]))
            with self.assertRaises(TargetFormatError) as ctx:
                validate_custom_rs274x(str(p))
            self.assertIn("宏名重复定义", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
