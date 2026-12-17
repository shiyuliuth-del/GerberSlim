from __future__ import annotations

import heapq
import math
from dataclasses import dataclass
from typing import Optional, Sequence

# Shapely / pygeoops centerline are optional and relatively expensive to
# import in every worker process.  They are loaded lazily only when a contour
# actually passes the cheap stroke prefilter below.
_AVAILABLE: Optional[bool] = None
_IMPORT_CACHE: tuple = ()

PointI = tuple[int, int]


@dataclass
class StrokeRecovery:
    points: list[PointI]
    width: float
    pads: list[tuple[int, int, float]]
    coverage: float
    source_points: int


def _load_backend():
    global _AVAILABLE, _IMPORT_CACHE
    global LineString, Point, Polygon, unary_union, _centerline
    if _AVAILABLE is False:
        return None
    if _IMPORT_CACHE:
        return _IMPORT_CACHE
    try:
        from shapely.geometry import LineString, Point, Polygon
        from shapely.ops import unary_union
        from .vendor_centerline import centerline as _centerline
        _IMPORT_CACHE = (LineString, Point, Polygon, unary_union, _centerline)
        _AVAILABLE = True
    except Exception:  # optional runtime acceleration
        _AVAILABLE = False
        return None
    return _IMPORT_CACHE


def available() -> bool:
    if _AVAILABLE is None:
        return _load_backend() is not None
    return bool(_AVAILABLE)


def _quick_reject_merged_stroke(points: Sequence[PointI]) -> bool:
    """Cheaply reject shapes that cannot be a multi-segment merged stroke.

    The pygeoops centerline / Voronoi machinery is expensive.  Real merged
    strokes are concave unions (bends, branches) with a modest area/bbox
    fill ratio.  Convex compact shapes such as rounded rectangles, ellipses
    or regular polygons are already handled by fit_path / standard apertures
    and must not pay for a centerline extraction only to be rejected later.
    """
    n = len(points)
    if n < 24 or n > 1200:
        return True
    x0, y0 = points[0]
    minx = maxx = x0
    miny = maxy = y0
    area2 = 0
    prevx, prevy = points[-1]
    curx, cury = x0, y0
    turn_sign = 0
    convex = True
    for i in range(n):
        nx, ny = points[(i + 1) % n]
        area2 += curx * ny - nx * cury
        if curx < minx:
            minx = curx
        elif curx > maxx:
            maxx = curx
        if cury < miny:
            miny = cury
        elif cury > maxy:
            maxy = cury
        cross = (curx - prevx) * (ny - cury) - (cury - prevy) * (nx - curx)
        if cross:
            s = 1 if cross > 0 else -1
            if turn_sign == 0:
                turn_sign = s
            elif s != turn_sign:
                convex = False
        prevx, prevy = curx, cury
        curx, cury = nx, ny
    if area2 == 0:
        return True
    # A convex contour has no concavity; multi-segment merged paths always
    # bend or meet pads with an inward notch, so there is no high-value
    # multi-segment centerline to recover here.
    if convex:
        return True
    bbox = (maxx - minx) * (maxy - miny)
    if bbox <= 0:
        return True
    fill_ratio = (abs(area2) * 0.5) / bbox
    if fill_ratio > 0.72:
        return True
    return False


def _sample(line: LineString, step: float = 1.0) -> list[Point]:
    length = line.length
    if length <= 0:
        return []
    n = max(2, int(math.ceil(length / step)) + 1)
    return [line.interpolate(length * i / (n - 1)) for i in range(n)]


def _dist(poly: Polygon, p: Point) -> float:
    return poly.exterior.distance(p)


def _refine_center(poly: Polygon, p: Point, step: float) -> tuple[Point, float]:
    best = Point(p)
    bd = _dist(poly, best)
    for _ in range(24):
        improved = False
        for dx, dy in (
            (1, 0), (-1, 0), (0, 1), (0, -1),
            (0.707, 0.707), (-0.707, 0.707),
            (0.707, -0.707), (-0.707, -0.707),
        ):
            q = Point(best.x + dx * step, best.y + dy * step)
            if not poly.contains(q):
                continue
            d = _dist(poly, q)
            if d > bd + 1e-7:
                best = q
                bd = d
                improved = True
        if not improved:
            step *= 0.5
        if step < 0.05:
            break
    return best, bd


def _line_intersection(a: Point, b: Point, c: Point, d: Point) -> Optional[Point]:
    x1, y1, x2, y2 = a.x, a.y, b.x, b.y
    x3, y3, x4, y4 = c.x, c.y, d.x, d.y
    den = (x1 - x2) * (y3 - y4) - (y1 - y2) * (x3 - x4)
    if abs(den) < 1e-9:
        return None
    px = ((x1 * y2 - y1 * x2) * (x3 - x4) - (x1 - x2) * (x3 * y4 - y3 * x4)) / den
    py = ((x1 * y2 - y1 * x2) * (y3 - y4) - (y1 - y2) * (x3 * y4 - y3 * x4)) / den
    return Point(px, py)


def _build_graph(lines: list[LineString], snap: float):
    nodes: list[tuple[float, float]] = []

    def node_id(p: Point) -> int:
        for i, (x, y) in enumerate(nodes):
            if math.hypot(x - p.x, y - p.y) <= snap:
                return i
        nodes.append((p.x, p.y))
        return len(nodes) - 1

    edges: list[tuple[int, int, float, LineString]] = []
    for ln in lines:
        a = node_id(Point(ln.coords[0]))
        b = node_id(Point(ln.coords[-1]))
        if a != b:
            edges.append((a, b, ln.length, ln))
    if not edges:
        return None
    adj: dict[int, list[tuple[int, float, int]]] = {}
    for i, (a, b, w, _) in enumerate(edges):
        adj.setdefault(a, []).append((b, w, i))
        adj.setdefault(b, []).append((a, w, i))

    def dijkstra(src: int):
        dist = {src: 0.0}
        parent: dict[int, tuple[int, int]] = {}
        pq = [(0.0, src)]
        while pq:
            d, u = heapq.heappop(pq)
            if d != dist.get(u):
                continue
            for v, w, ei in adj.get(u, ()):
                nd = d + w
                if nd < dist.get(v, 1e100):
                    dist[v] = nd
                    parent[v] = (u, ei)
                    heapq.heappush(pq, (nd, v))
        return dist, parent

    def farthest(src: int):
        d, p = dijkstra(src)
        if not d:
            return src, d, p
        return max(d, key=d.get), d, p

    a, _, _ = farthest(next(iter(adj)))
    b, distances, parent = farthest(a)
    path_edges: list[int] = []
    cur = b
    while cur != a and cur in parent:
        prev, ei = parent[cur]
        path_edges.append(ei)
        cur = prev
    path_edges.reverse()
    if not path_edges:
        return None
    coords: list[tuple[float, float]] = []
    for ei in path_edges:
        _, _, _, ln = edges[ei]
        cs = list(ln.coords)
        if coords:
            if Point(cs[0]).distance(Point(coords[-1])) > Point(cs[-1]).distance(Point(coords[-1])):
                cs.reverse()
            coords.extend(cs[1:])
        else:
            coords.extend(cs)
    return LineString(coords), sum(w for _, _, w, _ in edges)


def _clean_end(path: LineString, pad: Optional[tuple[Point, float]]) -> list[Point]:
    pts = [Point(p) for p in path.coords]
    if pad is None:
        return pts
    center, radius = pad
    threshold = radius * 1.2
    if pts[0].distance(center) > threshold:
        return pts
    # Drop the Voronoi detour inside/at the rim of the pad and leave at the
    # first point safely outside it.
    i = 1
    while i < len(pts) - 2 and pts[i].distance(center) <= threshold:
        i += 1
    return [center] + pts[i:]


def _max_boundary_deviation(poly, rec) -> float:
    """Symmetric boundary deviation between source and reconstructed shapes."""
    worst = 0.0
    try:
        src_line = poly.exterior
        rec_line = rec.exterior
        for line, target in ((src_line, rec_line), (rec_line, src_line)):
            coords = list(line.coords)
            if not coords:
                return float("inf")
            # Include edge midpoints; long straight edges can hide a lost
            # fillet or notch between sampled vertices.
            for i, (x, y) in enumerate(coords):
                p = Point(x, y)
                d = target.distance(p)
                if d > worst:
                    worst = d
                if i + 1 < len(coords):
                    nx, ny = coords[i + 1]
                    mp = Point((x + nx) * 0.5, (y + ny) * 0.5)
                    d = target.distance(mp)
                    if d > worst:
                        worst = d
    except Exception:
        return float("inf")
    return worst


def verify_stroke_recovery(
    points: Sequence[PointI],
    rec: StrokeRecovery,
    tol_units: float,
) -> tuple[bool, float]:
    """Verify that a recovered stroke really matches the source contour.

    A 95% area check alone can silently remove a teardrop fillet: the fillet
    adds less than 5% of the total area but is a visible feature at the
    circle/trace junction.  The boundary Hausdorff distance catches any such
    missing or extra feature regardless of its area.
    """
    backend = _load_backend()
    if backend is None:
        return False, float("inf")
    LineString, Point_, Polygon_, unary_union, _centerline = backend
    try:
        poly = Polygon_([(float(x), float(y)) for x, y in points])
        if not poly.is_valid:
            poly = poly.buffer(0)
        if poly.is_empty or poly.geom_type != "Polygon":
            return False, float("inf")
        if rec.points and rec.points[0] == rec.points[-1] and len(rec.points) > 2:
            pts = rec.points[:-1]
        else:
            pts = rec.points
        if len(pts) < 2:
            return False, float("inf")
        stroke = LineString([(float(x), float(y)) for x, y in pts]).buffer(
            rec.width * 0.5, cap_style=1, join_style=1, quad_segs=64
        )
        pad_geoms = [
            Point_(float(x), float(y)).buffer(float(r), quad_segs=64)
            for x, y, r in rec.pads
        ]
        rebuilt = unary_union([stroke] + pad_geoms)
        if rebuilt.is_empty or rebuilt.geom_type != "Polygon":
            return False, float("inf")
        dev = _max_boundary_deviation(poly, rebuilt)
        allowed = max(0.0, float(tol_units)) + 1.0
        return dev <= allowed, dev
    except Exception:
        return False, float("inf")


def recover_stroke(
    points: Sequence[PointI],
    tol_units: float,
    *,
    allow_approximation: bool = True,
) -> Optional[StrokeRecovery]:
    """Recover a high-gain multi-segment D01 path from a merged polygon.

    Uses the polygon medial-axis graph to find the dominant path between two
    round pads, then verifies that stroking that path (plus pad flashes)
    reproduces at least 98% of the source area.  Pads and traces are emitted
    as native Gerber circular-aperture objects.
    """
    n = len(points)
    if _quick_reject_merged_stroke(points):
        return None
    backend = _load_backend()
    if backend is None:
        return None
    LineString, Point, Polygon, unary_union, _centerline = backend
    try:
        poly = Polygon([(float(x), float(y)) for x, y in points])
        if not poly.is_valid:
            poly = poly.buffer(0)
        if poly.is_empty or poly.geom_type != "Polygon" or poly.area <= 0:
            return None
        # A recovered single stroke cannot represent holes; keep the region.
        if poly.interiors:
            return None
        # Very thin slivers are handled by RDP, not stroke recovery.
        if poly.area <= 0:
            return None
        # Estimate the underlying stroke width from area/perimeter.  For a long
        # stroke this is w/2; for pad-heavy networks it is slightly larger.
        w0 = 2.0 * poly.area / max(poly.length, 1e-9)
        if w0 <= 0:
            return None
        snap = max(1.0, w0 * 0.25)
        c = _centerline(
            poly,
            densify_distance=max(1.0, w0 * 0.10),
            min_branch_length=max(2.0, w0 * 1.5),
            simplifytolerance=max(0.5, w0 * 0.05),
            extend=False,
        )
        lines = list(c.geoms) if hasattr(c, "geoms") else [c]
        lines = [ln for ln in lines if ln.geom_type == "LineString" and ln.length > snap]
        if not lines:
            return None
        graph = _build_graph(lines, snap)
        if graph is None:
            return None
        path, total_len = graph
        if path.length <= 0:
            return None
        samples = _sample(path, max(1.0, path.length / 200.0))
        ds = [_dist(poly, p) for p in samples]
        core = sorted(ds[len(ds) // 10: -len(ds) // 10 or None])
        if not core:
            return None
        rt = core[len(core) // 2]
        if rt <= 0:
            return None

        # Pads: refine endpoints and interior local width maxima.
        pads: list[tuple[Point, float]] = []
        for p in (Point(path.coords[0]), Point(path.coords[-1])):
            q, r = _refine_center(poly, p, max(1.0, rt * 0.3))
            if r > max(rt * 1.35, rt + max(2.0, tol_units * 2)):
                pads.append((q, r))
        # Interior pads (a path may pass through a solder pad).
        for i in range(2, len(samples) - 2):
            d = ds[i]
            if d > rt * 2.2 and d >= ds[i - 1] and d >= ds[i + 1]:
                q, r = _refine_center(poly, samples[i], max(1.0, rt * 0.3))
                if all(q.distance(c) > max(2.0, rt) for c, _ in pads):
                    pads.append((q, r))

        # Simplify only within a fraction of the user tolerance; never round
        # corners by a fixed fraction of stroke width (that used to remove
        # teardrop fillets and exceed the configured 0.5 um tolerance).
        path = path.simplify(max(tol_units * 0.25, 0.01), preserve_topology=False)
        coords = [Point(p) for p in path.coords]
        if pads:
            # Snap path ends to the closest pad centre and remove in-pad
            # Voronoi loops.
            start_pad = min(pads, key=lambda cr: coords[0].distance(cr[0])) if coords else None
            end_pad = min(pads, key=lambda cr: coords[-1].distance(cr[0])) if coords else None
            if start_pad is not None and coords[0].distance(start_pad[0]) <= start_pad[1] * 1.1:
                rest = _clean_end(path, start_pad)
                coords = rest
            if end_pad is not None and coords and coords[-1].distance(end_pad[0]) <= end_pad[1] * 1.1:
                rev = LineString(list(reversed(coords)))
                cleaned = _clean_end(rev, end_pad)
                coords = list(reversed(cleaned))
            for ctr, r in pads:
                if coords[0].distance(ctr) < r:
                    coords[0] = ctr
                if coords[-1].distance(ctr) < r:
                    coords[-1] = ctr
        # Remove duplicate adjacent vertices.
        clean: list[Point] = []
        for p in coords:
            if not clean or p.distance(clean[-1]) > 0.2:
                clean.append(p)
        if len(clean) < 4:
                return None
        if len(clean) > n * 0.7:
                return None
        out_path = LineString([(p.x, p.y) for p in clean])
        stroke = out_path.buffer(rt, cap_style=1, join_style=1, quad_segs=64)
        pad_geoms = [c.buffer(r, quad_segs=64) for c, r in pads]
        rec = unary_union([stroke] + pad_geoms)
        sym = poly.symmetric_difference(rec).area
        coverage = 1.0 - sym / poly.area
        extra = rec.difference(poly).area / poly.area
        if coverage < 0.99 or extra > 0.005:
            return None
        if not allow_approximation and (coverage < 1.0 or extra > 0.0):
            return None
        # Build the quantised candidate first and verify its boundary against
        # the source with the real geometric tolerance.
        out_points_pre: list[PointI] = []
        for p in clean:
            q = (int(round(p.x)), int(round(p.y)))
            if not out_points_pre or q != out_points_pre[-1]:
                out_points_pre.append(q)
        pad_out_pre = [
            (int(round(c.x)), int(round(c.y)), float(r))
            for c, r in pads
        ]
        candidate = StrokeRecovery(
            points=out_points_pre,
            width=float(2.0 * rt),
            pads=pad_out_pre,
            coverage=float(coverage),
            source_points=n,
        )
        ok, _dev = verify_stroke_recovery(points, candidate, tol_units)
        if not ok:
            return None
        return candidate
    except Exception:
        return None


# End of stroke.py
