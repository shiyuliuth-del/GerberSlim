from __future__ import annotations

import math
import unittest

from gerber_compressor.geometry import (
    ArcInfo,
    ParsedContour,
    circle_to_path,
    fit_axis_obround,
    fit_axis_rectangle,
    fit_capsule,
    fit_full_circle,
    fit_open_path,
    fit_path,
    fit_regular_polygon,
    rdp_closed,
    rdp_open,
)
from gerber_compressor.model import Options
from gerber_compressor.region import optimize_contour


def regular_polygon(cx, cy, r, n, phase=0.0):
    return [
        (round(cx + r * math.cos(phase + 2 * math.pi * i / n)),
         round(cy + r * math.sin(phase + 2 * math.pi * i / n)))
        for i in range(n)
    ]


def capsule_polygon(x1, y1, x2, y2, r, cap_segments=24):
    pts = []
    for i in range(cap_segments + 1):
        a = -math.pi / 2 + math.pi * i / cap_segments
        pts.append((round(x2 + r * math.cos(a)), round(y2 + r * math.sin(a))))
    for i in range(cap_segments + 1):
        a = math.pi / 2 + math.pi * i / cap_segments
        pts.append((round(x1 + r * math.cos(a)), round(y1 + r * math.sin(a))))
    return pts


def sample_path(shape, per_arc=24):
    pts = []
    n = len(shape.points)
    for i in range(n):
        x1, y1 = shape.points[i]
        x2, y2 = shape.points[(i + 1) % n]
        arc = shape.arcs[i] if i < len(shape.arcs) else None
        pts.append((x1, y1))
        if arc is not None:
            r = math.hypot(x1 - arc.cx, y1 - arc.cy)
            a0 = math.atan2(y1 - arc.cy, x1 - arc.cx)
            a1 = math.atan2(y2 - arc.cy, x2 - arc.cx)
            if arc.cw:
                sweep = (a0 - a1) % (2 * math.pi)
            else:
                sweep = (a1 - a0) % (2 * math.pi)
            if sweep < 1e-10:
                sweep = 2 * math.pi
            sign = -1 if arc.cw else 1
            for k in range(1, per_arc):
                a = a0 + sign * sweep * k / per_arc
                pts.append((arc.cx + r * math.cos(a), arc.cy + r * math.sin(a)))
    return pts


class GeometryTests(unittest.TestCase):
    def test_circle_fit(self):
        pts = regular_polygon(12345, -6789, 10000, 64)
        c = fit_full_circle(pts, 100)
        self.assertIsNotNone(c)
        self.assertLess(abs(c.cx - 12345), 2)
        self.assertLess(abs(c.cy + 6789), 2)
        self.assertLess(abs(c.radius - 10000), 2)

    def test_square_is_not_circle(self):
        pts = [(-10000, -10000), (10000, -10000), (10000, 10000), (-10000, 10000)]
        self.assertIsNone(fit_full_circle(pts, 100))
        self.assertIsNone(fit_capsule(pts, 100))

    def test_capsule_fit_rotated(self):
        pts0 = capsule_polygon(-15000, 0, 15000, 0, 3000, 24)
        for deg in (0, 17, 33, 90, 147):
            a = math.radians(deg)
            ca, sa = math.cos(a), math.sin(a)
            pts = [(round(x * ca - y * sa + 5000), round(x * sa + y * ca - 7000)) for x, y in pts0]
            cap = fit_capsule(pts, 100)
            self.assertIsNotNone(cap, f"angle {deg}")
            self.assertLess(abs(cap.radius - 3000), 5)
            length = math.hypot(cap.x2 - cap.x1, cap.y2 - cap.y1)
            self.assertLess(abs(length - 30000), 8)

    def test_capsule_not_rounded_rectangle(self):
        r = 3000
        xl, xr, yb, yt = -20000, 20000, -12000, 12000
        pts = []
        for i in range(16):
            a = -math.pi / 2 + (math.pi / 2) * i / 15
            pts.append((round(xr - r + r * math.cos(a)), round(yb + r + r * math.sin(a))))
        for i in range(16):
            a = (math.pi / 2) * i / 15
            pts.append((round(xr - r + r * math.cos(a)), round(yt - r + r * math.sin(a))))
        for i in range(16):
            a = math.pi / 2 + (math.pi / 2) * i / 15
            pts.append((round(xl + r + r * math.cos(a)), round(yt - r + r * math.sin(a))))
        for i in range(16):
            a = math.pi + (math.pi / 2) * i / 15
            pts.append((round(xl + r + r * math.cos(a)), round(yb + r + r * math.sin(a))))
        self.assertIsNone(fit_capsule(pts, 100))
        path = fit_path(pts, 100)
        self.assertEqual(sum(1 for a in path.arcs if a is not None), 4)
        self.assertLessEqual(len(path.points), 10)

    def test_line_and_arc(self):
        pts = []
        for i in range(33):
            a = math.pi / 2 - (math.pi / 2) * i / 32
            pts.append((round(10000 * math.cos(a)), round(10000 * math.sin(a))))
        pts += [(0, -10000), (-10000, -10000), (-10000, 0)]
        path = fit_path(pts, 100)
        arcs = [a for a in path.arcs if a is not None]
        self.assertEqual(len(arcs), 1)
        self.assertTrue(arcs[0].cw)
        self.assertLessEqual(len(path.points), 7)

    def test_circle_to_path_is_two_arcs(self):
        pts = regular_polygon(0, 0, 10000, 64)
        c = fit_full_circle(pts, 100)
        path = circle_to_path(pts, c)
        self.assertEqual(len(path.points), 2)
        self.assertEqual(sum(1 for a in path.arcs if a is not None), 2)

    def test_standard_aperture_shapes(self):
        # 32-gon in a 4.6 mm Gerber grid, rotated 5 degrees.
        pts = regular_polygon(0, 0, 25000, 32, phase=math.radians(5))
        p = fit_regular_polygon(pts, 100)
        self.assertIsNotNone(p)
        self.assertEqual(p.n, 32)
        self.assertLess(abs(p.radius - 25000), 2)
        self.assertLess(abs(p.rotation_deg - 5), 0.1)

        rect = [(0, 0), (55000, 0), (55000, 60000), (0, 60000)]
        r = fit_axis_rectangle(rect, 100)
        self.assertIsNotNone(r)
        self.assertEqual((r.width, r.height), (55000, 60000))

        obround = capsule_polygon(-20000, 0, 20000, 0, 10000, 16)
        o = fit_axis_obround(obround, 100)
        self.assertIsNotNone(o)
        self.assertGreater(o.width, o.height)

    def test_rdp(self):
        line = [(0, 0), (1000, 1), (2000, 0), (3000, 2), (4000, 0)]
        self.assertEqual(rdp_open(line, 0.1), line)
        self.assertEqual(rdp_open(line, 5), [line[0], line[-1]])
        ring = [(0, 0), (10000, 0), (10000, 10000), (0, 10000)]
        self.assertEqual(len(rdp_closed(ring, 1)), 4)

    def test_flat_shallow_arc_becomes_line_while_real_arc_is_kept(self):
        # Radius 50000, 20 points over ~0.04 rad: sagitta << tol (20 units).
        r = 50000.0
        n = 21
        sweep = 0.04
        flat = [
            (round(r * math.cos(sweep * i / (n - 1))),
             round(r * math.sin(sweep * i / (n - 1))))
            for i in range(n)
        ]
        pts, arcs = fit_open_path(flat, 20.0)
        self.assertEqual(len(pts), 2)
        self.assertTrue(all(a is None for a in arcs))
        # A true 90-degree arc must still be represented by arc(s).
        arc_pts = [
            (round(10000 * math.cos((math.pi / 2) * i / 32)),
             round(10000 * math.sin((math.pi / 2) * i / 32)))
            for i in range(33)
        ]
        _, arcs2 = fit_open_path(arc_pts, 20.0)
        self.assertGreaterEqual(sum(1 for a in arcs2 if a is not None), 1)

    def test_rotated_rectangle_and_trapezoid_are_rejected(self):
        a = math.radians(5)
        ca, sa = math.cos(a), math.sin(a)
        rot = [
            (round(x * ca - y * sa), round(x * sa + y * ca))
            for x, y in ((0, 0), (5000, 0), (5000, 3000), (0, 3000))
        ]
        self.assertIsNone(fit_axis_rectangle(rot, 10))
        trap = [(0, 0), (5000, 0), (4000, 3000), (0, 3000)]
        self.assertIsNone(fit_axis_rectangle(trap, 10))

    def test_vectorized_turn_codes_match_scalar(self):
        import numpy as np
        from gerber_compressor.geometry import _turn_codes_np

        pts = [
            (round(10000 * math.cos(2 * math.pi * i / 300)),
             round(10000 * math.sin(2 * math.pi * i / 300)))
            for i in range(300)
        ]
        for closed in (False, True):
            expected = []
            n = len(pts)
            rng = range(n) if closed else range(1, n - 1)
            tmp = [0.0] * n
            for i in rng:
                x0, y0 = pts[(i - 1) % n]
                x1, y1 = pts[i]
                x2, y2 = pts[(i + 1) % n]
                ax, ay = x1 - x0, y1 - y0
                bx, by = x2 - x1, y2 - y1
                cross = ax * by - ay * bx
                dot = ax * bx + ay * by
                if cross == 0:
                    tmp[i] = 1.0 if dot < 0 else 0.0
                elif dot > 0 and -1e-7 * dot <= cross <= 1e-7 * dot:
                    tmp[i] = 0.0
                else:
                    tmp[i] = 1.0 if cross > 0 else -1.0
            expected = tmp
            got = _turn_codes_np(np.asarray(pts, dtype=np.int64), closed)
            self.assertEqual(got, expected)

    def test_cut_in_contour_is_preserved(self):
        # Outer edge -> slit -> inner hole -> back out through the slit.
        pts = [
            (0, 0), (5000, 0), (5000, 4000), (4000, 4000), (4000, 6000),
            (6000, 6000), (6000, 4000), (5000, 4000), (5000, 0),
            (10000, 0), (10000, 10000), (0, 10000),
        ]
        c = ParsedContour(pts, [None] * len(pts))
        kind, shape = optimize_contour(c, 100, Options())
        self.assertEqual(kind, "path")
        self.assertEqual(shape.points, pts)
        self.assertTrue(all(a is None for a in shape.arcs))

    def test_path_geometry_error(self):
        try:
            from shapely.geometry import Polygon
        except Exception:
            self.skipTest("shapely not installed")
        r = 3000
        xl, xr, yb, yt = -20000, 20000, -40000, -20000
        pts = []
        for i in range(17):
            a = -math.pi / 2 + (math.pi / 2) * i / 16
            pts.append((round(xr - r + r * math.cos(a)), round(yb + r + r * math.sin(a))))
        for i in range(17):
            a = (math.pi / 2) * i / 16
            pts.append((round(xr - r + r * math.cos(a)), round(yt - r + r * math.sin(a))))
        for i in range(17):
            a = math.pi / 2 + (math.pi / 2) * i / 16
            pts.append((round(xl + r + r * math.cos(a)), round(yt - r + r * math.sin(a))))
        for i in range(17):
            a = math.pi + (math.pi / 2) * i / 16
            pts.append((round(xl + r + r * math.cos(a)), round(yb + r + r * math.sin(a))))
        path = fit_path(pts, 100)
        a = Polygon(pts).buffer(0)
        b = Polygon(sample_path(path, 64)).buffer(0)
        self.assertLess(a.symmetric_difference(b).area, 100_000)
        self.assertLess(a.hausdorff_distance(b), 200)


if __name__ == "__main__":
    unittest.main()
