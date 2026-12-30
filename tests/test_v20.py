from __future__ import annotations

import math
import tempfile
import unittest
from pathlib import Path

from gerber_compressor.profiles import get_profile
from gerber_compressor.target_format import (
    _scan_modern_header,
    rewrite_gerber,
    validate_target_file,
)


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
            header_lines = _scan_modern_header(
                str(inp), get_profile("x1"), None
            )
            self.assertIn("%ADD10C,0.1*%", header_lines)
            rewrite_gerber(str(inp), str(out), "x1", tolerance_um=0.2)
            validate_target_file(str(out), "x1")
            out_text = out.read_text("ascii")
            self.assertIn("%ADD10C,0.1*%", out_text)
            self.assertNotIn("G04", out_text)

    def test_c_shaped_sector_is_not_replaced_by_solid_circle(self):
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

    def test_near_full_arc_with_quantised_endpoints_is_split_not_dropped(self):
        head = (
            "%FSLAX47Y47*%\n%MOMM*%\n%LPD*%\n%ADD10C,0.1*%\n"
            "G54D10*\nG75*\nG01*\n"
        )
        # Source endpoints differ by 0.1 nm in FS47 and round to the same
        # FS46 target point; this is almost a full circle, so it must split
        # into two controlled arcs rather than be dropped.
        text = (
            head
            + "G36*\nG01X10000000Y0D02*\n"
            "G03X10000000Y-1I-10000000J0D01*\n"
            "G01X10000000Y0D01*\nG37*\nM02*\n"
        )
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "nearfull.gbr"
            out = d / "out.gbr"
            inp.write_text(text, encoding="ascii")
            rewrite_gerber(str(inp), str(out), "x1", tolerance_um=0.2)
            text_out = out.read_text("ascii")
            arc_lines = [
                ln for ln in text_out.splitlines()
                if "I" in ln and "J" in ln and ln.endswith("D01*")
            ]
            self.assertGreaterEqual(len(arc_lines), 2)
            validate_target_file(str(out), "x1")


if __name__ == "__main__":
    unittest.main()
