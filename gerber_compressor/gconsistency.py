"""Geometric consistency checks for optimized contours.

Syntax validation alone cannot detect a dropped pad, a missing teardrop or a
stroke replacement that drifted away from the source shape.  This module
provides cheap, deterministic geometric comparisons between a source contour
and the primitive emitted for it.  When a candidate replacement exceeds the
configured tolerance, the caller keeps the original contour instead of
silently accepting the loss.
"""
from __future__ import annotations

import math
from typing import Optional, Sequence

Point = tuple[int, int]


def _seg_dist2(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    vx = bx - ax
    vy = by - ay
    vv = vx * vx + vy * vy
    if vv <= 1e-18:
        dx = px - ax
        dy = py - ay
        return dx * dx + dy * dy
    t = ((px - ax) * vx + (py - ay) * vy) / vv
    if t <= 0.0:
        dx = px - ax
        dy = py - ay
    elif t >= 1.0:
        dx = px - bx
        dy = py - by
    else:
        dx = px - (ax + t * vx)
        dy = py - (ay + t * vy)
    return dx * dx + dy * dy


def _polyline_distance2(px: float, py: float, segs: Sequence[tuple]) -> float:
    best = float("inf")
    for ax, ay, bx, by in segs:
        d = _seg_dist2(px, py, ax, ay, bx, by)
        if d < best:
            best = d
            if best <= 0.0:
                return 0.0
    return best


def _ring_segments(points: Sequence[Point]) -> list[tuple]:
    n = len(points)
    if n == 0:
        return []
    if n == 1:
        x, y = points[0]
        return [(float(x), float(y), float(x), float(y))]
    segs = []
    for i in range(n):
        ax, ay = points[i]
        bx, by = points[(i + 1) % n]
        segs.append((float(ax), float(ay), float(bx), float(by)))
    return segs


def _directed_ring_dev(a_points: Sequence[Point], b_segs: Sequence[tuple]) -> float:
    worst2 = 0.0
    n = len(a_points)
    if n == 0 or not b_segs:
        return float("inf")
    for i in range(n):
        ax, ay = a_points[i]
        bx, by = a_points[(i + 1) % n]
        d = _polyline_distance2(ax, ay, b_segs)
        if d > worst2:
            worst2 = d
        # Edge midpoints catch a bulge between endpoints (for example a
        # teardrop fillet or a chord replacing a curve).
        mx = (ax + bx) * 0.5
        my = (ay + by) * 0.5
        d = _polyline_distance2(mx, my, b_segs)
        if d > worst2:
            worst2 = d
        if abs(ax - bx) + abs(ay - by) > 1.0:
            for t in (0.25, 0.75):
                qx = ax + (bx - ax) * t
                qy = ay + (by - ay) * t
                d = _polyline_distance2(qx, qy, b_segs)
                if d > worst2:
                    worst2 = d
    return math.sqrt(worst2)


def _flatten_path(path, tol: float) -> list[Point]:
    """Return a dense closed polyline for a PathShape, respecting tolerance."""
    points = list(path.points)
    n = len(points)
    if n == 0:
        return []
    arcs = path.arcs or [None] * n
    if n == 1:
        arc = arcs[0] if arcs else None
        if arc is None:
            return [points[0]]
        # Full 360-degree arc.
        x, y = points[0]
        r = math.hypot(x - arc.cx, y - arc.cy)
        a0 = math.atan2(y - arc.cy, x - arc.cx)
        sweep = 2 * math.pi
        steps = _arc_steps(r, sweep, tol)
        sign = -1.0 if arc.cw else 1.0
        return [
            (
                round(arc.cx + r * math.cos(a0 + sign * sweep * k / steps)),
                round(arc.cy + r * math.sin(a0 + sign * sweep * k / steps)),
            )
            for k in range(steps)
        ]
    out: list[Point] = []
    for i in range(n):
        x1, y1 = points[i]
        x2, y2 = points[(i + 1) % n]
        out.append((x1, y1))
        arc = arcs[i] if i < len(arcs) else None
        if arc is None:
            continue
        r = math.hypot(x1 - arc.cx, y1 - arc.cy)
        if r <= 0:
            continue
        a0 = math.atan2(y1 - arc.cy, x1 - arc.cx)
        a1 = math.atan2(y2 - arc.cy, x2 - arc.cx)
        if arc.cw:
            sweep = (a0 - a1) % (2 * math.pi)
            sign = -1.0
        else:
            sweep = (a1 - a0) % (2 * math.pi)
            sign = 1.0
        if sweep < 1e-10 and (x1 == x2 and y1 == y2):
            sweep = 2 * math.pi
        if sweep < 1e-10:
            continue
        steps = _arc_steps(r, sweep, tol)
        for k in range(1, steps):
            a = a0 + sign * sweep * k / steps
            out.append((round(arc.cx + r * math.cos(a)), round(arc.cy + r * math.sin(a))))
    return out


def _arc_steps(r: float, sweep: float, tol: float) -> int:
    # Sagitta = r * (1 - cos(step/2)); choose step so sagitta <= tol/4.
    eps = max(1e-6, min(1.0, max(tol * 0.25, 0.05)))
    if r > eps:
        step = 2.0 * math.acos(max(-1.0, min(1.0, 1.0 - eps / r)))
    else:
        step = math.pi / 2
    step = max(step, 1e-4)
    n = int(math.ceil(sweep / step))
    return max(6, min(720, n))


def verify_path_contour(shape, points: Sequence[Point], tol: float) -> tuple[bool, float]:
    """Check a fitted PathShape against the source contour boundary."""
    if not getattr(shape, "points", None):
        return False, float("inf")
    src = list(points)
    if not src:
        return False, float("inf")
    try:
        out_pts = _flatten_path(shape, tol)
    except Exception:
        return False, float("inf")
    if not out_pts:
        return False, float("inf")
    # A single point is only valid as a full circle arc.
    if len(out_pts) < 3 and not (len(shape.points) == 1 and shape.arcs and shape.arcs[0] is not None):
        return False, float("inf")
    src_segs = _ring_segments(src)
    out_segs = _ring_segments(out_pts)
    d1 = _directed_ring_dev(src, out_segs)
    d2 = _directed_ring_dev(out_pts, src_segs)
    dev = max(d1, d2)
    allowed = max(0.0, tol) + 2.5
    return dev <= allowed, dev


def _polygon_boundary_points(poly_pts: Sequence[Point]) -> list[Point]:
    if not poly_pts:
        return []
    out = list(poly_pts)
    n = len(poly_pts)
    for i in range(n):
        ax, ay = poly_pts[i]
        bx, by = poly_pts[(i + 1) % n]
        out.append(((ax + bx) // 2, (ay + by) // 2))
    return out


def verify_circle(points: Sequence[Point], shape, tol: float) -> tuple[bool, float]:
    worst = 0.0
    n = len(points)
    for i in range(n):
        x, y = points[i]
        d = abs(math.hypot(x - shape.cx, y - shape.cy) - shape.radius)
        if d > worst:
            worst = d
        xb, yb = points[(i + 1) % n]
        mx, my = (x + xb) * 0.5, (y + yb) * 0.5
        d = abs(math.hypot(mx - shape.cx, my - shape.cy) - shape.radius)
        if d > worst:
            worst = d
    allowed = max(0.0, tol) + 1.5
    return worst <= allowed, worst


def verify_rectangle(points: Sequence[Point], shape, tol: float) -> tuple[bool, float]:
    cx, cy = float(shape.cx), float(shape.cy)
    hw, hh = shape.width * 0.5, shape.height * 0.5
    corners = [
        (cx - hw, cy - hh), (cx + hw, cy - hh),
        (cx + hw, cy + hh), (cx - hw, cy + hh),
    ]
    segs = [
        (corners[i][0], corners[i][1],
         corners[(i + 1) % 4][0], corners[(i + 1) % 4][1])
        for i in range(4)
    ]
    worst = 0.0
    for x, y in _polygon_boundary_points(points):
        d = math.sqrt(_polyline_distance2(float(x), float(y), segs))
        if d > worst:
            worst = d
    allowed = max(0.0, tol) + 1.5
    return worst <= allowed, worst


def verify_regular_polygon(points: Sequence[Point], shape, tol: float) -> tuple[bool, float]:
    n = int(shape.n)
    if n < 3:
        return False, float("inf")
    rot = math.radians(shape.rotation_deg)
    verts = [
        (
            round(shape.cx + shape.radius * math.cos(rot + 2 * math.pi * i / n)),
            round(shape.cy + shape.radius * math.sin(rot + 2 * math.pi * i / n)),
        )
        for i in range(n)
    ]
    segs = _ring_segments(verts)
    worst = 0.0
    for x, y in _polygon_boundary_points(points):
        d = math.sqrt(_polyline_distance2(float(x), float(y), segs))
        if d > worst:
            worst = d
    allowed = max(0.0, tol) + 2.5
    return worst <= allowed, worst


def verify_obround(points: Sequence[Point], shape, tol: float) -> tuple[bool, float]:
    from .geometry import validate_capsule

    w, h = float(shape.width), float(shape.height)
    if w <= 0 or h <= 0:
        return False, float("inf")
    if w >= h:
        r = h * 0.5
        x1, y1 = shape.cx - (w * 0.5 - r), shape.cy
        x2, y2 = shape.cx + (w * 0.5 - r), shape.cy
    else:
        r = w * 0.5
        x1, y1 = shape.cx, shape.cy - (h * 0.5 - r)
        x2, y2 = shape.cx, shape.cy + (h * 0.5 - r)
    ok = validate_capsule(points, x1, y1, x2, y2, r, tol)
    return ok, 0.0 if ok else float("inf")


def verify_capsule(points: Sequence[Point], shape, tol: float) -> tuple[bool, float]:
    from .geometry import validate_capsule

    ok = validate_capsule(
        points, shape.x1, shape.y1, shape.x2, shape.y2, shape.radius, tol
    )
    return ok, 0.0 if ok else float("inf")
