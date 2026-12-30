from __future__ import annotations

import math
import tempfile
import unittest
from pathlib import Path

from gerber_compressor.gconsistency import (
    _fast_directed_ring_dev,
    _flatten_path,
    _ring_segments,
    verify_path_contour,
)
from gerber_compressor.geometry import fit_path
from gerber_compressor.target_format import rewrite_gerber, validate_target_file


class FastVerificationV19Tests(unittest.TestCase):
    def test_spatial_verify_matches_exact_sampled_reference(self):
        pts = []
        n = 240
        for i in range(n):
            a = 2.0 * math.pi * i / n
            r = 100000.0 + 250.0 * math.sin(8.0 * a)
            pts.append((round(r * math.cos(a)), round(r * math.sin(a))))
        shape = fit_path(pts, 40.0, simplify=True, fit_arcs=True)
        ok, _ = verify_path_contour(shape, pts, 40.0)
        out_pts = _flatten_path(shape, 40.0)
        allowed = 40.0 + 2.5
        ref_dev = max(
            _fast_directed_ring_dev(pts, _ring_segments(out_pts)),
            _fast_directed_ring_dev(out_pts, _ring_segments(pts)),
        )
        self.assertEqual(ok, ref_dev <= allowed)
        self.assertTrue(ok)

        bad_points = list(shape.points)
        bad_points[0] = (bad_points[0][0] + 5000, bad_points[0][1] + 5000)
        from gerber_compressor.geometry import PathShape
        bad_shape = PathShape(bad_points, list(shape.arcs), {"verified": False})
        ok_bad, _ = verify_path_contour(bad_shape, pts, 40.0)
        bad_out = _flatten_path(bad_shape, 40.0)
        bad_dev = max(
            _fast_directed_ring_dev(pts, _ring_segments(bad_out)),
            _fast_directed_ring_dev(bad_out, _ring_segments(pts)),
        )
        self.assertFalse(ok_bad)
        self.assertEqual(ok_bad, bad_dev <= allowed)


class DirectRewriteV19Tests(unittest.TestCase):
    def test_direct_rewrite_resolves_single_quadrant_arc_centers(self):
        text = (
            "%FSLAX46Y46*%\n%MOMM*%\n%LPD*%\nG75*\nG01*\n"
            "%ADD10C,0.1*%\nG54D10*\nG74*\nG36*\n"
            "X10000Y0D02*\nG03X0Y10000I10000J0D01*\n"
            "G01X0Y0D01*\nX10000Y0D01*\nG37*\nM02*\n"
        )
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "g74.gbr"
            out = d / "out.gbr"
            inp.write_text(text, encoding="ascii")
            rewrite_gerber(str(inp), str(out), "x1", tolerance_um=0.2)
            text_out = out.read_text("ascii")
            self.assertIn("G03*", text_out)
            self.assertIn("X0Y10000I-10000J0D01*", text_out)
            self.assertNotIn("G74", text_out)
            validate_target_file(str(out), "x1")


if __name__ == "__main__":
    unittest.main()
