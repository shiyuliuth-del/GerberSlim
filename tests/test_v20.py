from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from gerber_compressor.target_format import (
    _parse_canonical_region_block,
    _scan_definitions,
    rewrite_gerber,
    validate_custom_rs274x,
    TargetFormatError,
)
from gerber_compressor.profiles import get_profile
from tests.test_formats import CUSTOM_SAMPLE


class AuditV20Tests(unittest.TestCase):
    def test_extended_scan_ignores_percent_in_g04_comment(self):
        text = (
            "%FSLAX55Y55*MOMM*%\r\n"
            "G04 50%% done*\r\n"
            "%ADD10C,0.100000*%\r\n"
            "%LPD*%\r\nG75*\r\n"
            "G36*\r\nG01X0Y0D02*\r\nX100000Y0D01*\r\n"
            "X100000Y100000D01*\r\nX0Y100000D01*\r\nX0Y0D01*\r\nG37*\r\n"
            "G54D10*\r\nX0Y0D03*\r\nM02*\r\n"
        )
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "comment_pct.gbr"
            out = d / "out.gbr"
            inp.write_text(text, encoding="ascii", newline="")
            defs = _scan_definitions(str(inp), get_profile("custom"), None, 0.5)
            self.assertIn(10, defs.defs)
            # The G04 comment is stripped by the custom target, while the
            # aperture definition after it must still be discovered.
            rewrite_gerber(str(inp), str(out), "custom", tolerance_um=0.5)



    def test_c_shaped_sector_is_not_replaced_by_solid_circle(self):
        import math
        from gerber_compressor.geometry import CircleShape, ParsedContour
        from gerber_compressor.gconsistency import verify_circle
        from gerber_compressor.model import Options
        from gerber_compressor.region import optimize_contour
        opening = 0.283
        n = 120
        pts = []
        for i in range(n):
            a = opening * 0.5 + (2.0 * math.pi - opening) * i / (n - 1)
            pts.append((round(10000.0 * math.cos(a)), round(10000.0 * math.sin(a))))
        for i in range(n - 1, -1, -1):
            a = opening * 0.5 + (2.0 * math.pi - opening) * i / (n - 1)
            pts.append((round(9980.0 * math.cos(a)), round(9980.0 * math.sin(a))))
        opts = Options(tolerance_um=0.5, recover_merged_strokes=False)
        kind, _shape = optimize_contour(ParsedContour(pts), 80.0, opts)
        self.assertNotEqual(kind, "circle")
        ok, _ = verify_circle(pts, CircleShape(0, 0, 9990.0, {}), 80.0)
        self.assertFalse(ok)

    def test_scan_modal_independent_unit_and_quadrant(self):
        from gerber_compressor.fastpath import _scan_modal
        from gerber_compressor.model import GraphicsState
        st = GraphicsState()
        _scan_modal(b"G75*G70*", 0, 8, st)
        self.assertEqual(st.quadrant, "multi")
        self.assertEqual(st.unit_name, "IN")
        st2 = GraphicsState()
        _scan_modal(b"G70*G75*", 0, 8, st2)
        self.assertEqual(st2.quadrant, "multi")
        self.assertEqual(st2.unit_name, "IN")
        st3 = GraphicsState()
        _scan_modal(b"G70*G71*G75*G74*", 0, 16, st3)
        self.assertEqual(st3.quadrant, "single")
        self.assertEqual(st3.unit_name, "MM")

    def test_canonical_parser_rejects_straight_ij_and_empty_region(self):
        valid = (
            b"G36*\r\nG01X0Y0D02*\r\nX100000Y0D01*\r\n"
            b"G03X200000Y100000I0J100000D01*\r\n"
            b"G01X200000Y200000D01*\r\nX0Y200000D01*\r\nX0Y0D01*\r\n"
            b"G37*\r\n"
        )
        self.assertIsNotNone(_parse_canonical_region_block(valid, need_sig=True))
        bad_straight = valid.replace(b"X100000Y0D01*", b"X100000Y0I1J1D01*", 1)
        self.assertIsNone(_parse_canonical_region_block(bad_straight, need_sig=True))
        empty = b"G36*\r\nG01X0Y0D02*\r\nG37*\r\n"
        self.assertIsNone(_parse_canonical_region_block(empty, need_sig=False))

    def test_near_full_arc_with_quantised_endpoints_is_split_not_dropped(self):
        head = (
            "%FSLAX46Y46*%\n%MOMM*%\n%LPD*%\n%ADD10C,0.1*%\n"
            "G54D10*\nG75*\nG01*\n"
        )
        # Source endpoints differ by 1 nm but both round to the same FS55
        # target point; this is almost a full circle, not a tiny arc.
        text = (
            head
            + "G36*\nG01X1000000Y0D02*\n"
            "G03X1000000Y-1I-1000000J0D01*\n"
            "G01X1000000Y0D01*\nG37*\nM02*\n"
        )
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "nearfull.gbr"
            out = d / "out.gbr"
            inp.write_text(text, encoding="ascii")
            rewrite_gerber(str(inp), str(out), "custom", tolerance_um=0.5)
            text_out = out.read_bytes().decode("gbk", "replace")
            self.assertGreaterEqual(text_out.count("G03X"), 2)
            validate_custom_rs274x(str(out))

    def test_validator_rejects_bad_radius_and_noncanonical_region(self):
        valid = CUSTOM_SAMPLE.replace("\n", "\r\n").encode("gbk")
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            p = d / "valid.gbr"
            p.write_bytes(valid)
            validate_custom_rs274x(str(p))

            bad_radius = d / "bad_radius.gbr"
            bad_radius.write_bytes(
                valid.replace(
                    b"G03X1025000Y1005000I0J5000D01*",
                    b"G03X1025000Y1005000I0J100D01*",
                    1,
                )
            )
            with self.assertRaises(TargetFormatError) as ctx:
                validate_custom_rs274x(str(bad_radius))
            self.assertIn("圆弧起终点半径差", str(ctx.exception))

            bad_modal = d / "bad_modal.gbr"
            bad_modal.write_bytes(
                valid.replace(
                    b"G01X1025000Y1015000D01*",
                    b"X1025000Y1015000D01*",
                    1,
                )
            )
            with self.assertRaises(TargetFormatError) as ctx2:
                validate_custom_rs274x(str(bad_modal))
            self.assertIn("圆弧后直线必须显式写 G01X", str(ctx2.exception))


if __name__ == "__main__":
    unittest.main()
