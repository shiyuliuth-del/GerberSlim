from __future__ import annotations

import math
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from gerber_compressor.gconsistency import (
    _fast_directed_ring_dev,
    _flatten_path,
    _ring_segments,
    verify_path_contour,
)
from gerber_compressor.geometry import ParsedContour, fit_path
from gerber_compressor.target_format import rewrite_gerber, _Rewriter


class FastVerificationV19Tests(unittest.TestCase):
    def test_spatial_verify_matches_exact_sampled_reference(self):
        # A dense all-line polygon with fitted arcs exercises the fast
        # STRtree/dwithin verification path.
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

        # Perturb one output vertex well outside tolerance: both the fast
        # path and the exact reference must reject.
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


class CanonicalIdentityFastPathV19Tests(unittest.TestCase):
    def _canonical_arc_input(self) -> bytes:
        lines = ["%FSLAX55Y55*MOMM*%", "%LPD*%", "G75*"]
        for i in range(40):
            s = 100000 + i * 2000
            x = i * 500000
            lines += [
                "G36*", f"G01X{x}Y0D02*",
                f"X{x + s}Y0D01*",
                f"G03X{x + 2 * s}Y{s}I0J{s}D01*",
                f"G01X{x + 2 * s}Y{2 * s}D01*",
                f"X{x}Y{2 * s}D01*",
                f"X{x}Y0D01*", "G37*",
            ]
        # Repeats of a shape with the same topology after the 32-template cap
        # exercise the raw canonical copy branch.
        s = 100000
        lines += [
            "G36*", "G01X0Y0D02*",
            "X100000Y0D01*",
            "G03X200000Y100000I0J100000D01*",
            "G01X200000Y200000D01*",
            "X0Y200000D01*",
            "X0Y0D01*", "G37*",
        ]
        lines.append("M02*")
        return ("\r\n".join(lines) + "\r\n").encode("ascii")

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
            rewrite_gerber(str(inp), str(out), "custom", tolerance_um=0.5)
            text_out = out.read_bytes().decode("gbk", "replace")
            self.assertIn("G03X0Y1000I-1000J0D01*", text_out)
            self.assertNotIn("G74", text_out)

    def test_canonical_fast_path_is_byte_identical_to_full_identity_path(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "canon.gbr"
            inp.write_bytes(self._canonical_arc_input())
            out_fast = d / "fast.gbr"
            out_slow = d / "slow.gbr"
            rewrite_gerber(str(inp), str(out_fast), "custom", tolerance_um=0.5)
            with mock.patch.object(
                _Rewriter,
                "_fast_region_block_identity_canonical",
                lambda self, block: None,
            ):
                rewrite_gerber(str(inp), str(out_slow), "custom", tolerance_um=0.5)
            self.assertEqual(out_fast.read_bytes(), out_slow.read_bytes())


if __name__ == "__main__":
    unittest.main()
