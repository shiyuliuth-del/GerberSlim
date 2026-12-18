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


_FAST_VERIFY_BACKEND = None
_FAST_VERIFY_MIN_PRODUCT = 1024


def _load_fast_verify_backend():
    """Lazily import Shapely/NumPy for the spatial-index verification path."""
    global _FAST_VERIFY_BACKEND
    if _FAST_VERIFY_BACKEND is None:
        try:
            import numpy as np
            import shapely
            from shapely.strtree import STRtree
            _FAST_VERIFY_BACKEND = (np, shapely, STRtree)
        except Exception:  # pragma: no cover - optional acceleration
            _FAST_VERIFY_BACKEND = False
    return _FAST_VERIFY_BACKEND


def _sample_array_np(np, a_points):
    """Vertices plus edge midpoint/quarter samples used by directed_ring_dev."""
    arr = np.asarray(a_points, dtype=np.float64)
    nxt = np.concatenate((arr[1:], arr[:1]), axis=0)
    mid = (arr + nxt) * 0.5
    parts = [arr, mid]
    long_edge = (np.abs(arr[:, 0] - nxt[:, 0])
                 + np.abs(arr[:, 1] - nxt[:, 1])) > 1.0
    if bool(long_edge.any()):
        a = arr[long_edge]
        delta = nxt[long_edge] - a
        parts.append(a + delta * 0.25)
        parts.append(a + delta * 0.75)
    return np.concatenate(parts, axis=0)


def _fast_ring_geometry(a_points: Sequence[Point], b_segs: Sequence[tuple]):
    backend = _load_fast_verify_backend()
    if not backend:
        return None
    np, shapely, STRtree = backend
    if not a_points or not b_segs:
        return None
    sample_arr = _sample_array_np(np, a_points)
    samples = shapely.points(sample_arr)
    seg_arr = np.asarray(b_segs, dtype=np.float64).reshape(-1, 2, 2)
    lines = shapely.linestrings(seg_arr)
    tree = STRtree(lines)
    return np, shapely, samples, lines, tree


def _fast_directed_ring_dev(a_points: Sequence[Point], b_segs: Sequence[tuple]):
    """Same sampled point-to-boundary deviation using a C spatial index.

    The legacy nested loops are O(|a| * |b|), which dominates GDS-derived
    layouts with thousand-vertex polygons (e.g. TS10).  The sample set is
    kept identical (vertices, edge midpoints and quarter points); Shapely's
    STRtree finds each sample's nearest target segment in C and GEOS computes
    the exact segment distance.  Small rings stay on the pure-Python path.
    """
    geom = _fast_ring_geometry(a_points, b_segs)
    if geom is None:
        return float("inf") if not a_points or not b_segs else None
    np, shapely, samples, lines, tree = geom
    idx = tree.query_nearest(samples, all_matches=False)
    if idx.size == 0:
        return float("inf")
    distances = shapely.distance(samples, lines[idx[1]])
    return float(distances.max())


def _directed_ring_dev(a_points: Sequence[Point], b_segs: Sequence[tuple]) -> float:
    worst2 = 0.0
    n = len(a_points)
    if n == 0 or not b_segs:
        return float("inf")
    # Keep small contours on the allocation-free pure-Python path; switch to
    # the spatial index when the quadratic product would become expensive.
    if n * len(b_segs) >= 4096:
        fast = _fast_directed_ring_dev(a_points, b_segs)
        if fast is not None:
            return fast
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


def _flatten_path_array(np, path, tol: float):
    """NumPy counterpart of _flatten_path returning an (N, 2) coordinate array."""
    points = path.points
    n = len(points)
    if n == 0:
        return np.empty((0, 2), dtype=np.float64)
    arcs = path.arcs or [None] * n
    if n == 1:
        arc = arcs[0] if arcs else None
        x, y = points[0]
        if arc is None:
            return np.asarray([(x, y)], dtype=np.float64)
        r = math.hypot(x - arc.cx, y - arc.cy)
        a0 = math.atan2(y - arc.cy, x - arc.cx)
        sweep = 2.0 * math.pi
        steps = _arc_steps(r, sweep, tol)
        sign = -1.0 if arc.cw else 1.0
        angles = a0 + sign * sweep * np.arange(steps, dtype=np.float64) / steps
        return np.column_stack((
            np.rint(arc.cx + r * np.cos(angles)),
            np.rint(arc.cy + r * np.sin(angles)),
        ))
    xs: list = []
    ys: list = []
    xadd = xs.append
    yadd = ys.append
    for i in range(n):
        x1, y1 = points[i]
        x2, y2 = points[(i + 1) % n]
        xadd(x1)
        yadd(y1)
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
        if steps > 1:
            if steps >= 8:
                angles = a0 + sign * sweep * np.arange(
                    1, steps, dtype=np.float64
                ) / steps
                xs.extend(np.rint(arc.cx + r * np.cos(angles)).astype(np.int64).tolist())
                ys.extend(np.rint(arc.cy + r * np.sin(angles)).astype(np.int64).tolist())
            else:
                for k in range(1, steps):
                    a = a0 + sign * sweep * k / steps
                    xadd(round(arc.cx + r * math.cos(a)))
                    yadd(round(arc.cy + r * math.sin(a)))
    return np.column_stack((xs, ys))


def _ring_lines_np(np, shapely, arr):
    nxt = np.concatenate((arr[1:], arr[:1]), axis=0)
    return shapely.linestrings(np.stack((arr, nxt), axis=1))


def verify_path_contour(shape, points: Sequence[Point], tol: float) -> tuple[bool, float]:
    """Check a fitted PathShape against the source contour boundary."""
    if not getattr(shape, "points", None):
        return False, float("inf")
    src = list(points)
    if not src:
        return False, float("inf")
    allowed = max(0.0, tol) + 2.5
    backend = _load_fast_verify_backend()
    out_pts = None
    if backend:
        np, shapely, STRtree = backend
        try:
            out_arr = _flatten_path_array(np, shape, tol)
        except Exception:
            return False, float("inf")
        if len(out_arr) == 0:
            return False, float("inf")
        if len(out_arr) < 3 and not (
            len(shape.points) == 1 and shape.arcs and shape.arcs[0] is not None
        ):
            return False, float("inf")
        if len(src) * len(out_arr) >= _FAST_VERIFY_MIN_PRODUCT:
            try:
                src_arr = np.asarray(src, dtype=np.float64)
                src_samples = shapely.points(_sample_array_np(np, src_arr))
                out_lines = _ring_lines_np(np, shapely, out_arr)
                out_tree = STRtree(out_lines)
                pairs = out_tree.query(
                    src_samples, predicate="dwithin", distance=allowed
                )
                if pairs.size == 0:
                    return False, allowed + 1.0
                counts = np.bincount(pairs[0], minlength=len(src_samples))
                if not (counts.size == len(src_samples) and counts.min() > 0):
                    return False, allowed + 1.0
                # Only build reverse-direction samples/tree after forward pass,
                # saving work on rejected contours while keeping both checks.
                out_samples = shapely.points(_sample_array_np(np, out_arr))
                src_lines = _ring_lines_np(np, shapely, src_arr)
                src_tree = STRtree(src_lines)
                pairs = src_tree.query(
                    out_samples, predicate="dwithin", distance=allowed
                )
                if pairs.size == 0:
                    return False, allowed + 1.0
                counts = np.bincount(pairs[0], minlength=len(out_samples))
                if not (counts.size == len(out_samples) and counts.min() > 0):
                    return False, allowed + 1.0
                return True, allowed
            except Exception:
                # Old/unsupported GEOS or malformed backend input: fall back
                # to the scalar exact path instead of aborting compression.
                pass
        # Reuse the already-rounded array to avoid flattening twice.
        try:
            out_pts = [
                (int(x), int(y)) for x, y in out_arr.astype(int).tolist()
            ]
        except Exception:
            out_pts = None
    if out_pts is None:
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
    allowed = max(0.0, tol) + 1.5
    r = float(shape.radius)
    cx = float(shape.cx)
    cy = float(shape.cy)
    lo = r - allowed
    hi = r + allowed
    lo2 = lo * lo if lo > 0.0 else 0.0
    hi2 = hi * hi
    min_d2 = float("inf")
    max_d2 = 0.0
    area2 = 0
    n = len(points)
    failed = False
    for i in range(n):
        x, y = points[i]
        xb, yb = points[(i + 1) % n]
        area2 += x * yb - xb * y
        dx = x - cx
        dy = y - cy
        d2 = dx * dx + dy * dy
        if d2 < min_d2:
            min_d2 = d2
        if d2 > max_d2:
            max_d2 = d2
        if d2 < lo2 or d2 > hi2:
            failed = True
        dx = (x + xb) * 0.5 - cx
        dy = (y + yb) * 0.5 - cy
        d2 = dx * dx + dy * dy
        if d2 < min_d2:
            min_d2 = d2
        if d2 > max_d2:
            max_d2 = d2
        if d2 < lo2 or d2 > hi2:
            failed = True
    area = abs(area2) * 0.5
    expected = math.pi * r * r
    bound = 2.0 * math.pi * r * allowed + math.pi * allowed * allowed
    area_bad = abs(area - expected) > bound
    if min_d2 == float("inf"):
        return False, float("inf")
    dev_hi = math.sqrt(max_d2) - r
    dev_lo = r - math.sqrt(min_d2)
    worst = max(0.0, dev_hi, dev_lo)
    if failed or area_bad:
        if area_bad:
            worst = max(worst, abs(area - expected) / max(1.0, 2.0 * math.pi * r))
        return False, worst
    return True, worst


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
