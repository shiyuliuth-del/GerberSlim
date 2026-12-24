from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Optional, Sequence

Point = tuple[int, int]

# Vectorised turn codes need numpy; import it lazily only after this process
# has already processed enough path points to amortise the import cost.
_TURN_NUMPY_POINTS = 0
_TURN_NUMPY_THRESHOLD = 150_000
_TURN_NUMPY_READY = False


@dataclass(slots=True)
class ArcInfo:
    cx: int
    cy: int
    cw: bool


@dataclass
class ParsedContour:
    # Vertices of a closed ring.  The last vertex is not repeated.
    points: list[Point]
    # arcs[i] describes the segment points[i] -> points[(i+1) % n].
    arcs: list[Optional[ArcInfo]] = field(default_factory=list)
    all_line: bool = True

    def __post_init__(self):
        if not self.arcs:
            self.arcs = [None] * len(self.points)
            self.all_line = True
            return
        if len(self.arcs) < len(self.points):
            self.arcs.extend([None] * (len(self.points) - len(self.arcs)))
        self.all_line = not any(a is not None for a in self.arcs)

    @property
    def n(self) -> int:
        return len(self.points)


@dataclass
class PathShape:
    points: list[Point]
    arcs: list[Optional[ArcInfo]]
    stats: dict

    def segment_count(self) -> int:
        return max(1, len(self.points))


@dataclass
class CircleShape:
    cx: int
    cy: int
    radius: float
    stats: dict


@dataclass
class CapsuleShape:
    x1: int
    y1: int
    x2: int
    y2: int
    radius: float
    stats: dict


@dataclass
class RectangleShape:
    cx: int
    cy: int
    width: float
    height: float
    stats: dict


@dataclass
class RegularPolygonShape:
    cx: int
    cy: int
    radius: float
    n: int
    rotation_deg: float
    stats: dict


@dataclass
class ObroundShape:
    cx: int
    cy: int
    width: float
    height: float
    stats: dict


# ---------------------------------------------------------------------------
# Circle fitting and residual validation
# ---------------------------------------------------------------------------


def _fit_circle_kasa(points: Sequence[Point], start: int = 0, end: int | None = None):
    """Algebraic circle fit (Kasa) with mean centring.

    Returns (cx, cy, r) in the same units as *points*, or None.
    """
    if end is None:
        end = len(points) - 1
    n = end - start + 1
    if n < 3:
        return None

    P = points
    sx = sy = 0.0
    for i in range(start, end + 1):
        px, py = P[i]
        sx += px
        sy += py
    mx = sx / n
    my = sy / n

    suu = svv = suv = suuu = svvv = suvv = svuu = 0.0
    for i in range(start, end + 1):
        px, py = P[i]
        u = px - mx
        v = py - my
        uu = u * u
        vv = v * v
        suu += uu
        svv += vv
        suv += u * v
        suuu += uu * u
        svvv += vv * v
        suvv += u * vv
        svuu += v * uu

    det = suu * svv - suv * suv
    if abs(det) < 1e-9:
        return None

    b1 = 0.5 * (suuu + suvv)
    b2 = 0.5 * (svvv + svuu)
    uc = (b1 * svv - b2 * suv) / det
    vc = (b2 * suu - b1 * suv) / det
    cx = mx + uc
    cy = my + vc
    # Kasa's algebraic radius: r^2 = <u^2+v^2> + uc^2 + vc^2.  This avoids a
    # third pass over the window and is accurate after mean centring.
    r2 = (suu + svv) / n + uc * uc + vc * vc
    if not (math.isfinite(cx) and math.isfinite(cy) and math.isfinite(r2)) or r2 <= 0:
        return None
    r = math.sqrt(r2)
    return cx, cy, r


def _max_radial_residual(
    points: Sequence[Point],
    start: int,
    end: int,
    cx: float,
    cy: float,
    r: float,
    check_midpoints: bool = True,
) -> float:
    worst = 0.0
    n = end - start + 1
    hypot = math.hypot
    for i in range(start, end + 1):
        err = abs(hypot(points[i][0] - cx, points[i][1] - cy) - r)
        if err > worst:
            worst = err
    if check_midpoints and n >= 2:
        for i in range(start, end):
            ax, ay = points[i]
            bx, by = points[i + 1]
            mx = (ax + bx) * 0.5
            my = (ay + by) * 0.5
            err = abs(hypot(mx - cx, my - cy) - r)
            if err > worst:
                worst = err
        # Closing chord for a closed ring is only checked by callers that
        # explicitly include the endpoint.
    return worst


def _sweep_and_direction(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    cx: float,
    cy: float,
    ccw: bool,
) -> float:
    a1 = math.atan2(y1 - cy, x1 - cx)
    a2 = math.atan2(y2 - cy, x2 - cx)
    if ccw:
        s = (a2 - a1) % (2 * math.pi)
    else:
        s = (a1 - a2) % (2 * math.pi)
    if s < 1e-12 and math.hypot(x1 - x2, y1 - y2) < 1e-9:
        s = 2 * math.pi
    return s


def _direction_from_turns(points: Sequence[Point], start: int, end: int) -> Optional[bool]:
    """True = CCW, False = CW, inferred from vertex cross products."""
    cross_sum = 0.0
    for i in range(start + 1, end):
        ax = points[i][0] - points[i - 1][0]
        ay = points[i][1] - points[i - 1][1]
        bx = points[i + 1][0] - points[i][0]
        by = points[i + 1][1] - points[i][1]
        cross_sum += ax * by - ay * bx
    if abs(cross_sum) < 1e-12:
        return None
    return cross_sum > 0


def _arc_is_consistent(
    points: Sequence[Point],
    start: int,
    end: int,
    cx: float,
    cy: float,
    ccw: bool,
    sweep: float,
    residual_tol: float,
) -> bool:
    """Check radial error plus angular progression."""
    atan2 = math.atan2
    twopi = 2 * math.pi
    P = points
    x0, y0 = P[start]
    r0 = math.hypot(x0 - cx, y0 - cy)
    lo = max(0.0, r0 - residual_tol)
    hi = r0 + residual_tol
    lo2 = lo * lo
    hi2 = hi * hi
    # Cheap endpoint/midpoint rejects before scanning the whole window.
    for probe in (P[end], P[(start + end) >> 1]):
        dxp = probe[0] - cx
        dyp = probe[1] - cy
        dp2 = dxp * dxp + dyp * dyp
        if dp2 < lo2 or dp2 > hi2:
            return False
    # Squared-distance radial test avoids sqrt/hypot for every vertex and
    # triangle midpoint; it is mathematically equivalent to |hypot - r| <= tol.
    x, y = x0, y0
    for i in range(start + 1, end + 1):
        nx, ny = P[i]
        dx = x - cx
        dy = y - cy
        if dx * dx + dy * dy < lo2 or dx * dx + dy * dy > hi2:
            return False
        dx = (x + nx) * 0.5 - cx
        dy = (y + ny) * 0.5 - cy
        if dx * dx + dy * dy < lo2 or dx * dx + dy * dy > hi2:
            return False
        x, y = nx, ny
    dx = x - cx
    dy = y - cy
    d2 = dx * dx + dy * dy
    if d2 < lo2 or d2 > hi2:
        return False

    a0 = atan2(y0 - cy, x0 - cx)
    last_sweep = -1.0
    last_i = end - 1
    if ccw:
        for i in range(start + 1, end + 1):
            px, py = P[i]
            sw = (atan2(py - cy, px - cx) - a0) % twopi
            if sw > sweep + 1e-5:
                if i == end and sw > 2 * math.pi - 1e-4:
                    continue
                return False
            if i <= last_i and sw + 1e-7 < last_sweep:
                return False
            last_sweep = sw
    else:
        for i in range(start + 1, end + 1):
            px, py = P[i]
            sw = (a0 - atan2(py - cy, px - cx)) % twopi
            if sw > sweep + 1e-5:
                if i == end and sw > 2 * math.pi - 1e-4:
                    continue
                return False
            if i <= last_i and sw + 1e-7 < last_sweep:
                return False
            last_sweep = sw
    return True


def validate_circle(points: Sequence[Point], cx: float, cy: float, r: float, tol: float) -> bool:
    if r <= 0:
        return False
    tol_eff = tol + 0.75
    lo = r - tol_eff
    hi = r + tol_eff
    lo2 = lo * lo if lo > 0.0 else 0.0
    hi2 = hi * hi
    n = len(points)
    area2 = 0
    for i in range(n):
        x, y = points[i]
        xb, yb = points[(i + 1) % n]
        area2 += x * yb - xb * y
        dx = x - cx
        dy = y - cy
        d2 = dx * dx + dy * dy
        if d2 < lo2 or d2 > hi2:
            return False
        dx = (x + xb) * 0.5 - cx
        dy = (y + yb) * 0.5 - cy
        d2 = dx * dx + dy * dy
        if d2 < lo2 or d2 > hi2:
            return False
    # Reject thin C-shaped sectors / star-shaped radial shells that satisfy
    # radial bounds but enclose far less area than the claimed circle.
    area = abs(area2) * 0.5
    expected = math.pi * r * r
    bound = 2.0 * math.pi * r * tol_eff + math.pi * tol_eff * tol_eff
    if abs(area - expected) > bound:
        return False
    return True


def fit_full_circle(points: Sequence[Point], tol: float) -> Optional[CircleShape]:
    """Recognise a closed contour that is a polygonised circle."""
    n = len(points)
    if n < 8:
        return None
    # A circle's axis-aligned bounding box is (nearly) square.  This cheap
    # rejection avoids fitting every capsule and rounded rectangle.
    minx = miny = 10 ** 30
    maxx = maxy = -10 ** 30
    for x, y in points:
        if x < minx:
            minx = x
        if x > maxx:
            maxx = x
        if y < miny:
            miny = y
        if y > maxy:
            maxy = y
    w = maxx - minx
    h = maxy - miny
    if w <= 0 or h <= 0:
        return None
    aspect = w / h
    if aspect < 0.72 or aspect > 1.39:
        return None
    # Area must be positive or negative but non-zero.
    area2 = 0
    for i, (x, y) in enumerate(points):
        x2, y2 = points[(i + 1) % n]
        area2 += x * y2 - x2 * y
    if area2 == 0:
        return None

    fit = _fit_circle_kasa(points, 0, n - 1)
    if fit is None:
        return None
    cx, cy, r = fit

    # Vertex and chord-midpoint residuals are sufficient to reject regular
    # polygons (a square's vertices all lie on its circumcircle, but its edge
    # midpoints do not).  The output centre is rounded to the coordinate grid;
    # the extra 0.75 unit allowance covers that rounding.
    if not validate_circle(points, cx, cy, r, tol):
        return None
    cxi = int(round(cx))
    cyi = int(round(cy))
    return CircleShape(cxi, cyi, r, {"residual": 0.0})


def validate_capsule(
    points: Sequence[Point],
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    r: float,
    tol: float,
) -> bool:
    vx = x2 - x1
    vy = y2 - y1
    vv = vx * vx + vy * vy
    if vv <= 1e-18 or r <= 0:
        return False
    tol_eff = tol + 0.75
    lo = r - tol_eff
    hi = r + tol_eff
    lo2 = lo * lo if lo > 0.0 else 0.0
    hi2 = hi * hi
    n = len(points)
    inv_vv = 1.0 / vv
    for i in range(n):
        x, y = points[i]
        t = ((x - x1) * vx + (y - y1) * vy) * inv_vv
        if t <= 0.0:
            dx, dy = x - x1, y - y1
        elif t >= 1.0:
            dx, dy = x - x2, y - y2
        else:
            dx = x - (x1 + t * vx)
            dy = y - (y1 + t * vy)
        d2 = dx * dx + dy * dy
        if d2 < lo2 or d2 > hi2:
            return False
        xb, yb = points[(i + 1) % n]
        mx = (x + xb) * 0.5
        my = (y + yb) * 0.5
        t = ((mx - x1) * vx + (my - y1) * vy) * inv_vv
        if t <= 0.0:
            dx, dy = mx - x1, my - y1
        elif t >= 1.0:
            dx, dy = mx - x2, my - y2
        else:
            dx = mx - (x1 + t * vx)
            dy = my - (y1 + t * vy)
        d2 = dx * dx + dy * dy
        if d2 < lo2 or d2 > hi2:
            return False
    return True


def axis_rectangle_order_ok(pts: Sequence[Point]) -> bool:
    """True when four points form a non-self-intersecting axis-aligned loop."""
    if len(pts) != 4:
        return False
    for i in range(4):
        ax, ay = pts[i]
        bx, by = pts[(i + 1) % 4]
        if (ax == bx) == (ay == by):
            return False
    return True


def fit_axis_rectangle(points: Sequence[Point], tol: float) -> Optional[RectangleShape]:
    """Recognise an axis-aligned rectangle exactly enough for an R aperture."""
    if len(points) != 4:
        return None
    x0 = x1 = points[0][0]
    y0 = y1 = points[0][1]
    for x, y in points[1:]:
        if x < x0:
            x0 = x
        elif x > x1:
            x1 = x
        if y < y0:
            y0 = y
        elif y > y1:
            y1 = y
    if x0 == x1 or y0 == y1:
        return None
    tol_eff = tol + 0.75
    tol2 = tol_eff * tol_eff
    # Single pass: check each point is near a corner and mark which corner
    # got matched (strict < keeps the first minimum just like list.index).
    corners = ((x0, y0), (x1, y0), (x1, y1), (x0, y1))
    (cx0, cy0), (cx1, cy1), (cx2, cy2), (cx3, cy3) = corners
    mask = 0
    order: list[int] = []
    for x, y in points:
        dx = x - cx0
        dy = y - cy0
        best = dx * dx + dy * dy
        idx = 0
        dx = x - cx1
        dy = y - cy1
        d = dx * dx + dy * dy
        if d < best:
            best = d
            idx = 1
        dx = x - cx2
        dy = y - cy2
        d = dx * dx + dy * dy
        if d < best:
            best = d
            idx = 2
        dx = x - cx3
        dy = y - cy3
        d = dx * dx + dy * dy
        if d < best:
            best = d
            idx = 3
        if best > tol2:
            return None
        order.append(idx)
        mask |= 1 << idx
    if mask != 15:
        return None
    # Reject bow-tie / self-intersecting vertex orders even though all four
    # corners are covered exactly once.
    if len(order) != 4:
        return None
    for i in range(4):
        a, b = order[i], order[(i + 1) % 4]
        diff = (b - a) % 4
        if diff not in (1, 3):
            return None
    cx = (x0 + x1) * 0.5
    cy = (y0 + y1) * 0.5
    if abs(cx - round(cx)) > tol or abs(cy - round(cy)) > tol:
        return None
    return RectangleShape(
        int(round(cx)),
        int(round(cy)),
        float(x1 - x0),
        float(y1 - y0),
        {"residual": 0.0},
    )


def fit_regular_polygon(points: Sequence[Point], tol: float) -> Optional[RegularPolygonShape]:
    """Recognise a regular polygon for an exact standard P-aperture flash."""
    n = len(points)
    if n < 3 or n > 4096:
        return None
    sx = sum(p[0] for p in points) / n
    sy = sum(p[1] for p in points) / n
    cxi, cyi = int(round(sx)), int(round(sy))
    tol_eff = tol + 0.75
    radii = []
    angles = []
    for x, y in points:
        dx = x - cxi
        dy = y - cyi
        r = math.hypot(dx, dy)
        if r <= 0:
            return None
        radii.append(r)
        angles.append(math.atan2(dy, dx) % (2 * math.pi))
    rmean = sum(radii) / n
    if rmean <= 0:
        return None
    if max(abs(r - rmean) for r in radii) > tol_eff:
        return None
    angles.sort()
    step = 2 * math.pi / n
    # Allow a slightly wider angular error for very small polygons.
    angular_tol = min(0.05, (tol_eff + 1.0) / max(rmean, 1.0))
    for i in range(n):
        gap = (angles[(i + 1) % n] - angles[i]) % (2 * math.pi)
        if abs(gap - step) > angular_tol:
            return None
    rotation = angles[0]
    # The sorted gap check already establishes regularity; add a cheap bound
    # on the radial vertex error after snapping the centre to the grid.
    for i, (x, y) in enumerate(points):
        r = math.hypot(x - cxi, y - cyi)
        if abs(r - rmean) > tol_eff + 0.75:
            return None
    rot_deg = math.degrees(rotation) % 360.0
    # Aperture rotation is modulo the vertex step; keep the canonical value.
    step_deg = 360.0 / n
    rot_deg = rot_deg % step_deg
    return RegularPolygonShape(cxi, cyi, rmean, n, rot_deg, {"residual": 0.0})


def fit_axis_obround(points: Sequence[Point], tol: float) -> Optional[ObroundShape]:
    """Recognise an axis-aligned standard Gerber O-aperture shape.

    The source is a polygonised obround, so cap chords deviate from the true
    semicircle by the polygonisation sagitta.  Allow a small fraction of the
    cap radius for that discretisation while still requiring all side points
    to lie on the two straight flanks.
    """
    n = len(points)
    if n < 8:
        return None
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    x0, x1 = min(xs), max(xs)
    y0, y1 = min(ys), max(ys)
    w = x1 - x0
    h = y1 - y0
    if w <= 0 or h <= 0:
        return None
    if w > h * 1.04:
        r = h * 0.5
        c1x, c2x = x0 + r, x1 - r
        c1y = c2y = (y0 + y1) * 0.5
    elif h > w * 1.04:
        r = w * 0.5
        c1y, c2y = y0 + r, y1 - r
        c1x = c2x = (x0 + x1) * 0.5
    else:
        return None
    if r <= 0:
        return None
    if not validate_capsule(points, c1x, c1y, c2x, c2y, r, tol):
        return None
    # Straight flanks must be close to the bounding box; this rejects a
    # tapered or otherwise non-obround capsule.
    return ObroundShape(
        int(round((x0 + x1) * 0.5)),
        int(round((y0 + y1) * 0.5)),
        float(w),
        float(h),
        {"residual": 0.0},
    )


def fit_capsule(points: Sequence[Point], tol: float) -> Optional[CapsuleShape]:
    """Recognise the exact outline of a round-capped stroke.

    A capsule is the set of points at distance r from a line segment.  PCA
    gives a very good initial axis; all boundary vertices and edge midpoints
    are then verified against the distance function.
    """
    n = len(points)
    if n < 8:
        return None

    # Principal axis of the vertex cloud.
    mx = sum(p[0] for p in points) / n
    my = sum(p[1] for p in points) / n
    sxx = sxy = syy = 0.0
    for x, y in points:
        dx = x - mx
        dy = y - my
        sxx += dx * dx
        sxy += dx * dy
        syy += dy * dy
    # Eigenvector of the larger eigenvalue.
    tr = sxx + syy
    det = sxx * syy - sxy * sxy
    disc = max(0.0, tr * tr * 0.25 - det)
    lam = tr * 0.5 + math.sqrt(disc)
    if abs(sxy) > 1e-12:
        ax, ay = lam - syy, sxy
    elif sxx >= syy:
        ax, ay = 1.0, 0.0
    else:
        ax, ay = 0.0, 1.0
    ln = math.hypot(ax, ay)
    if ln < 1e-12:
        return None
    ax /= ln
    ay /= ln
    px, py = -ay, ax

    ts = [ (x - mx) * ax + (y - my) * ay for x, y in points ]
    ss = [ (x - mx) * px + (y - my) * py for x, y in points ]
    tmin, tmax = min(ts), max(ts)
    smin, smax = min(ss), max(ss)
    r = (smax - smin) * 0.5
    if r <= max(1.0, tol * 0.25):
        return None
    s0 = (smax + smin) * 0.5
    length = (tmax - tmin) - 2.0 * r
    if length <= max(2.0, tol * 3.0):
        return None

    c1x = mx + ax * (tmin + r) + px * s0
    c1y = my + ay * (tmin + r) + py * s0
    c2x = mx + ax * (tmax - r) + px * s0
    c2y = my + ay * (tmax - r) + py * s0
    if not validate_capsule(points, c1x, c1y, c2x, c2y, r, tol):
        return None

    x1, y1 = int(round(c1x)), int(round(c1y))
    x2, y2 = int(round(c2x)), int(round(c2y))
    if x1 == x2 and y1 == y2:
        return None
    return CapsuleShape(x1, y1, x2, y2, r, {"residual": 0.0})


# ---------------------------------------------------------------------------
# Polyline simplification
# ---------------------------------------------------------------------------


def _point_seg_dist2(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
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


def rdp_open(points: Sequence[Point], tol: float) -> list[Point]:
    n = len(points)
    if n <= 2:
        return list(points)
    keep = [False] * n
    keep[0] = keep[-1] = True
    stack = [(0, n - 1)]
    tol2 = tol * tol
    while stack:
        a, b = stack.pop()
        if b <= a + 1:
            continue
        ax, ay = points[a]
        bx, by = points[b]
        vx = bx - ax
        vy = by - ay
        vv = vx * vx + vy * vy
        max_d = -1.0
        max_i = -1
        if vv <= 1e-18:
            for i in range(a + 1, b):
                px, py = points[i]
                dx = px - ax
                dy = py - ay
                d = dx * dx + dy * dy
                if d > max_d:
                    max_d = d
                    max_i = i
        else:
            inv_vv = 1.0 / vv
            for i in range(a + 1, b):
                px, py = points[i]
                dx = px - ax
                dy = py - ay
                t = (dx * vx + dy * vy) * inv_vv
                if t <= 0.0:
                    d = dx * dx + dy * dy
                elif t >= 1.0:
                    ex = px - bx
                    ey = py - by
                    d = ex * ex + ey * ey
                else:
                    ddx = dx - t * vx
                    ddy = dy - t * vy
                    d = ddx * ddx + ddy * ddy
                if d > max_d:
                    max_d = d
                    max_i = i
        if max_d > tol2 and max_i > a:
            keep[max_i] = True
            stack.append((a, max_i))
            stack.append((max_i, b))
    return [points[i] for i in range(n) if keep[i]]


def rdp_closed(points: Sequence[Point], tol: float) -> list[Point]:
    n = len(points)
    if n <= 3:
        return list(points)
    # Split at the vertex farthest from point 0 so both chains are meaningful.
    ax, ay = points[0]
    far = max(range(1, n), key=lambda i: (points[i][0] - ax) ** 2 + (points[i][1] - ay) ** 2)
    c1 = rdp_open(points[: far + 1], tol)
    c2 = rdp_open(list(points[far:]) + [points[0]], tol)
    out = c1[:-1] + c2[:-1]
    if len(out) < 3:
        return list(points)
    return out


# ---------------------------------------------------------------------------
# Greedy circular-arc segmentation
# ---------------------------------------------------------------------------


def _turn_code(cross, dot) -> float:
    """Return a sign/threshold code equivalent to atan2(cross, dot).

    The arc prefilter only needs to know whether a vertex turn is ~zero and
    which direction it bends.  Returning a small signed code avoids expensive
    atan2 calls for every vertex in multi-million-point paths.
    """
    if cross == 0:
        # atan2(0, negative) is +pi in Python; atan2(0, positive/zero) is 0.
        return 1.0 if dot < 0 else 0.0
    if dot > 0 and abs(cross) <= 1e-7 * dot:
        return 0.0
    return 1.0 if cross > 0 else -1.0


def _turn_codes_np(arr, closed: bool) -> list[float]:
    import numpy as np
    n = len(arr)
    if closed:
        prev = np.roll(arr, 1, axis=0)
        nxt = np.roll(arr, -1, axis=0)
    else:
        prev = np.empty_like(arr)
        nxt = np.empty_like(arr)
        prev[0] = arr[0]
        prev[1:] = arr[:-1]
        nxt[-1] = arr[-1]
        nxt[:-1] = arr[1:]
    if not closed:
        # only interior points participate
        ax = arr[1:-1, 0] - prev[1:-1, 0]
        ay = arr[1:-1, 1] - prev[1:-1, 1]
        bx = nxt[1:-1, 0] - arr[1:-1, 0]
        by = nxt[1:-1, 1] - arr[1:-1, 1]
    else:
        ax = arr[:, 0] - prev[:, 0]
        ay = arr[:, 1] - prev[:, 1]
        bx = nxt[:, 0] - arr[:, 0]
        by = nxt[:, 1] - arr[:, 1]
    ax = ax.astype(np.float64)
    ay = ay.astype(np.float64)
    bx = bx.astype(np.float64)
    by = by.astype(np.float64)
    cross = ax * by - ay * bx
    dot = ax * bx + ay * by
    zero = (cross == 0.0)
    nearly = (~zero) & (dot > 0.0) & (cross >= -1e-7 * dot) & (cross <= 1e-7 * dot)
    codes = np.where(zero, np.where(dot < 0.0, 1.0, 0.0),
                     np.where(nearly, 0.0, np.where(cross > 0.0, 1.0, -1.0)))
    if closed:
        return codes.tolist()
    out = [0.0] * n
    out[1:-1] = codes.tolist()
    return out


def _turns(points: Sequence[Point]) -> list[float]:
    n = len(points)
    global _TURN_NUMPY_POINTS, _TURN_NUMPY_READY
    if n >= 256:
        _TURN_NUMPY_POINTS += n
        if _TURN_NUMPY_READY or _TURN_NUMPY_POINTS >= _TURN_NUMPY_THRESHOLD:
            try:
                import numpy as np
                _TURN_NUMPY_READY = True
                arr = np.asarray(points, dtype=np.int64)
                if arr.ndim == 2 and arr.shape[0] == n:
                    return _turn_codes_np(arr, True)
            except Exception:
                pass
    out = [0.0] * n
    for i in range(n):
        x0, y0 = points[(i - 1) % n]
        x1, y1 = points[i]
        x2, y2 = points[(i + 1) % n]
        ax, ay = x1 - x0, y1 - y0
        bx, by = x2 - x1, y2 - y1
        cross = ax * by - ay * bx
        dot = ax * bx + ay * by
        if cross == 0:
            out[i] = 1.0 if dot < 0 else 0.0
        elif dot > 0 and -1e-7 * dot <= cross <= 1e-7 * dot:
            out[i] = 0.0
        else:
            out[i] = 1.0 if cross > 0 else -1.0
    return out


def _arc_candidate(
    points: Sequence[Point],
    s: int,
    e: int,
    tol: float,
    min_sweep: float,
    ccw_hint: Optional[bool] = None,
) -> Optional[tuple[float, float, float, bool, float]]:
    fit = _fit_circle_kasa(points, s, e)
    if fit is None:
        return None
    cx, cy, r = fit
    if r <= 1e-9:
        return None
    if math.hypot(points[s][0] - cx, points[s][1] - cy) < 1e-9:
        return None
    ccw = ccw_hint if ccw_hint is not None else _direction_from_turns(points, s, e)
    if ccw is None:
        return None
    sweep = _sweep_and_direction(points[s][0], points[s][1],
                                 points[e][0], points[e][1], cx, cy, ccw)
    if sweep < min_sweep or sweep > 2 * math.pi + 1e-6:
        return None
    if not _arc_is_consistent(points, s, e, cx, cy, ccw, sweep, tol + 0.75):
        return None
    return cx, cy, r, ccw, sweep


def _arc_is_flat(
    points: Sequence[Point],
    s: int,
    e: int,
    tol: float,
    r: float,
    sweep: float,
) -> bool:
    """Return True if the chord represents this arc within *tol*.

    Very shallow arcs have a large serialized cost (G02 + I/J + mode restore)
    but a tiny geometric gain over a straight line.  Replacing them with the
    chord keeps the maximum deviation bounded by the caller's tolerance and
    shrinks the output.
    """
    if sweep >= math.pi:
        return False
    # Cheap ideal-sagitta rejection before touching the point array.
    if r * (1.0 - math.cos(sweep * 0.5)) > tol:
        return False
    sx, sy = points[s]
    dx = points[e][0] - sx
    dy = points[e][1] - sy
    vv = dx * dx + dy * dy
    if vv <= 0:
        return False
    tol2_vv = tol * tol * vv
    for k in range(s + 1, e):
        px, py = points[k]
        cross = (px - sx) * dy - (py - sy) * dx
        if cross * cross > tol2_vv:
            return False
    return True


def _grow_arc(
    points: Sequence[Point],
    s: int,
    n: int,
    tol: float,
    min_sweep: float,
    max_sweep: float,
    turns: Sequence[float],
) -> Optional[tuple[int, float, float, float, bool, float]]:
    """Find the longest valid arc beginning at s and return (end,...)."""
    if s + 4 > n - 1:
        return None
    # Fast prefilter: an arc has several consecutive non-zero turns in the
    # same direction.  _turns/_turns_open store an exact sign code (-1/0/+1).
    t1 = turns[s + 1]
    t2 = turns[s + 2]
    t3 = turns[s + 3]
    if t1 == 0.0 or t2 == 0.0 or t3 == 0.0:
        return None
    if t1 > 0.0:
        if t2 <= 0.0 or t3 <= 0.0:
            return None
        ccw_hint = True
    else:
        if t2 >= 0.0 or t3 >= 0.0:
            return None
        ccw_hint = False

    # Fast extension: fit once on a short window, then walk forward while
    # every new vertex stays on that circle.  The final window is re-fitted
    # and fully validated, so this is an optimisation, not a relaxation.
    fast_end = min(s + 8, n - 1)
    fast = _arc_candidate(points, s, fast_end, tol, min_sweep, ccw_hint)
    if fast is not None and fast[4] <= max_sweep + 1e-6:
        cx, cy, r, ccw, sweep = fast
        ee = fast_end
        tol_r = tol + 0.75
        atan2 = math.atan2
        twopi = 2 * math.pi
        x0, y0 = points[s]
        valid_end = fast_end
        valid_cand = fast
        while True:
            last = sweep
            lo = max(0.0, r - tol_r)
            lo2 = lo * lo
            hi = r + tol_r
            hi2 = hi * hi
            a0 = atan2(y0 - cy, x0 - cx)
            start_ee = ee
            while ee < n - 1:
                x, y = points[ee + 1]
                dx = x - cx
                dy = y - cy
                d2 = dx * dx + dy * dy
                if d2 < lo2 or d2 > hi2:
                    break
                a = atan2(dy, dx)
                if ccw:
                    sw = (a - a0) % twopi
                else:
                    sw = (a0 - a) % twopi
                if sw + 1e-9 < last or sw > max_sweep + 1e-6:
                    break
                last = sw
                ee += 1
            if ee <= start_ee:
                break
            cand2 = _arc_candidate(points, s, ee, tol, min_sweep, ccw_hint)
            if cand2 is not None and cand2[4] <= max_sweep + 1e-6:
                valid_end = ee
                valid_cand = cand2
                cx, cy, r, ccw, sweep = cand2
                if ee >= n - 1:
                    break
                continue
            # Refit failed at ee: binary search max valid in (valid_end, ee)
            lo_e, hi_e = valid_end, ee
            best_end, best_cand = valid_end, valid_cand
            while hi_e - lo_e > 1:
                mid = (lo_e + hi_e) // 2
                cm = _arc_candidate(points, s, mid, tol, min_sweep, ccw_hint)
                if cm is not None and cm[4] <= max_sweep + 1e-6:
                    lo_e, best_end, best_cand = mid, mid, cm
                else:
                    hi_e = mid
            if best_end > fast_end:
                return best_end, *best_cand
            break
        return valid_end, *valid_cand

    e = s + 4
    cand = _arc_candidate(points, s, e, tol, min_sweep, ccw_hint)
    if cand is None:
        return None
    if cand[4] > max_sweep + 1e-6:
        # A very short valid window should not be a major arc.
        return None

    step = 4
    while e < n - 1:
        e2 = min(e + step, n - 1)
        cand2 = _arc_candidate(points, s, e2, tol, min_sweep, ccw_hint)
        if cand2 is not None and cand2[4] <= max_sweep + 1e-6:
            e = e2
            cand = cand2
            step *= 2
        else:
            lo, hi = e, e2
            best = cand
            while hi - lo > 1:
                mid = (lo + hi) // 2
                c = _arc_candidate(points, s, mid, tol, min_sweep, ccw_hint)
                if c is not None and c[4] <= max_sweep + 1e-6:
                    lo = mid
                    best = c
                else:
                    hi = mid
            e = lo
            cand = best
            break
    if e - s < 3:
        return None
    cx, cy, r, ccw, sweep = cand
    return e, cx, cy, r, ccw, sweep


def _append_line_chain(
    out_points: list[Point],
    out_arcs: list[Optional[ArcInfo]],
    chain: Sequence[Point],
    tol: float,
    simplify: bool,
) -> None:
    if len(chain) < 2:
        return
    simp = rdp_open(chain, tol) if simplify and tol >= 0 else list(chain)
    for p in simp[1:]:
        if out_points and p == out_points[-1]:
            continue
        out_points.append(p)
        out_arcs.append(None)


def _split_arc_segments(
    points: Sequence[Point],
    s: int,
    e: int,
    cx: float,
    cy: float,
    ccw: bool,
    max_sweep: float,
) -> list[tuple[int, ArcInfo]]:
    cxi, cyi = int(round(cx)), int(round(cy))
    total = _sweep_and_direction(points[s][0], points[s][1],
                                 points[e][0], points[e][1], cxi, cyi, ccw)
    pieces = max(1, int(math.ceil(total / max_sweep - 1e-9)))
    if pieces == 1:
        return [(e, ArcInfo(cxi, cyi, not ccw))]
    # Choose existing vertices closest to evenly spaced cumulative angles.
    a0 = math.atan2(points[s][1] - cyi, points[s][0] - cxi)
    targets = []
    for k in range(1, pieces):
        ang = (a0 + (total * k / pieces) * (1 if ccw else -1)) % (2 * math.pi)
        targets.append(ang)
    chosen: list[int] = []
    cursor = s + 1
    for target in targets:
        best = cursor
        bestd = 1e9
        for i in range(cursor, e):
            a = math.atan2(points[i][1] - cyi, points[i][0] - cxi) % (2 * math.pi)
            d = abs((a - target + math.pi) % (2 * math.pi) - math.pi)
            if d < bestd:
                bestd = d
                best = i
        if cursor < e and best < e and best > (chosen[-1] if chosen else s):
            chosen.append(best)
            cursor = best + 1
    endpoints = chosen + [e]
    out = []
    for idx in endpoints:
        out.append((idx, ArcInfo(cxi, cyi, not ccw)))
    return out


def fit_path(
    points: Sequence[Point],
    tol: float,
    simplify: bool = True,
    fit_arcs: bool = True,
    max_arc_sweep: float = 2.6,
) -> PathShape:
    """Simplify an all-line closed contour, replacing circular runs by arcs."""
    pts = list(points)
    n = len(pts)
    if n < 3:
        return PathShape(pts, [None] * max(1, n), {"arcs": 0, "lines": max(1, n)})
    # Remove zero-length consecutive duplicates.
    clean = [pts[0]]
    for p in pts[1:]:
        if p != clean[-1]:
            clean.append(p)
    if len(clean) > 1 and clean[-1] == clean[0]:
        clean.pop()
    pts = clean
    n = len(pts)
    if n < 3:
        return PathShape(pts, [None] * max(1, n), {"arcs": 0, "lines": max(1, n)})
    if not fit_arcs:
        if simplify:
            pts = rdp_closed(pts, tol)
        return PathShape(pts, [None] * len(pts), {"arcs": 0, "lines": len(pts)})

    # Cut immediately after the longest edge.  If that edge is a straight
    # side (the normal case), neither an arc nor a line run wraps across the
    # array boundary.  Cutting at the sharpest *vertex* is wrong for tangent
    # shapes such as capsules and rounded rectangles: tangency points are
    # themselves on an arc and the corner would be split in half.
    cut = 0
    best_len = -1.0
    for i in range(n):
        x0, y0 = pts[i]
        x1, y1 = pts[(i + 1) % n]
        d = (x1 - x0) ** 2 + (y1 - y0) ** 2
        if d > best_len:
            best_len = d
            cut = (i + 1) % n
    if cut:
        pts = pts[cut:] + pts[:cut]
    n = len(pts)

    out_points: list[Point] = [pts[0]]
    out_arcs: list[Optional[ArcInfo]] = []
    last = 0
    i = 0
    arcs_found = 0
    turns = _turns(pts)
    while i < n - 1:
        # Skip vertices that cannot start an arc (straight runs / alternating
        # turns) inline before calling _grow_arc.  This avoids hundreds of
        # thousands of Python calls on long straight polyline sections.
        while i + 4 <= n - 1:
            t1 = turns[i + 1]
            t2 = turns[i + 2]
            t3 = turns[i + 3]
            if t1 != 0.0 and t1 == t2 and t1 == t3:
                break
            i += 1
        if i + 4 > n - 1:
            break
        cand = _grow_arc(pts, i, n, tol, 0.035, max_arc_sweep, turns)
        if cand is None:
            i += 1
            continue
        e, cx, cy, r, ccw, sweep = cand
        s = i
        if _arc_is_flat(pts, s, e, tol, r, sweep):
            i = e
            continue
        # Try to extend the arc backwards into previously unconsumed points.
        back_limit = max(last, s - 8)
        while s > back_limit:
            c2 = _arc_candidate(pts, s - 1, e, tol, 0.035, ccw)
            if c2 is None:
                break
            s -= 1
            cx, cy, r, ccw, sweep = c2
        if s > last:
            _append_line_chain(out_points, out_arcs, pts[last:s + 1], tol, simplify)
        # Current output point should be pts[s]; if the line chain was empty,
        # ensure continuity.
        if out_points[-1] != pts[s]:
            out_points.append(pts[s])
            out_arcs.append(None)
        for idx, arc in _split_arc_segments(pts, s, e, cx, cy, ccw, max_arc_sweep):
            out_points.append(pts[idx])
            out_arcs.append(arc)
            arcs_found += 1
        last = e
        i = e

    if last < n - 1:
        chain = list(pts[last:]) + [pts[0]]
        _append_line_chain(out_points, out_arcs, chain, tol, simplify)
    else:
        # Close back to the first point.  Use a line unless the closing
        # geometry was already covered by the last arc (idx n-1 != 0).
        if out_points[-1] != pts[0]:
            _append_line_chain(out_points, out_arcs, [out_points[-1], pts[0]], tol, simplify)
    # At this point out_arcs[i] connects out_points[i] -> out_points[i+1].
    # The final endpoint is pts[0]; convert the closing segment to a ring.
    if len(out_points) > 1 and out_points[-1] == out_points[0]:
        # The last flag describes the closing segment; keep it while dropping
        # the duplicated endpoint.
        closing_arc = out_arcs.pop() if out_arcs else None
        out_points.pop()
        out_arcs.append(closing_arc)
    if len(out_arcs) < len(out_points):
        out_arcs.extend([None] * (len(out_points) - len(out_arcs)))
    elif len(out_arcs) > len(out_points):
        out_arcs = out_arcs[: len(out_points)]
    if len(out_points) < 3:
        # Never let simplification collapse a valid small polygon to an empty
        # or degenerate region; keep its original boundary instead.
        return PathShape(list(pts), [None] * len(pts),
                         {"arcs": 0, "lines": len(pts)})
    lines = sum(1 for a in out_arcs if a is None)
    return PathShape(out_points, out_arcs, {"arcs": arcs_found, "lines": lines})


def resolve_arc_center(
    x0: int,
    y0: int,
    x1: int,
    y1: int,
    i: int,
    j: int,
    cw: bool,
    multi_quadrant: bool,
) -> tuple[int, int]:
    """Resolve the arc centre, honouring G74 single-quadrant I/J magnitudes.

    In single-quadrant mode I/J are unsigned magnitudes and the centre is one
    of four sign combinations chosen so start/end radii match and the sweep is
    at most 90 degrees.  G75 (multi-quadrant) keeps the signed I/J values.
    """
    if multi_quadrant:
        return x0 + i, y0 + j
    if x0 == x1 and y0 == y1:
        return x0 + i, y0 + j
    mag_i = abs(int(i))
    mag_j = abs(int(j))
    best = None
    for si in (1, -1):
        for sj in (1, -1):
            cx = x0 + si * mag_i
            cy = y0 + sj * mag_j
            r0 = math.hypot(x0 - cx, y0 - cy)
            r1 = math.hypot(x1 - cx, y1 - cy)
            if r0 <= 0:
                continue
            a0 = math.atan2(y0 - cy, x0 - cx)
            a1 = math.atan2(y1 - cy, x1 - cx)
            if cw:
                sweep = (a0 - a1) % (2 * math.pi)
            else:
                sweep = (a1 - a0) % (2 * math.pi)
            if sweep <= math.pi / 2 + 1e-3:
                score = abs(r0 - r1)
                if best is None or score < best[0] - 1e-9 or (
                        abs(score - best[0]) <= 1e-9 and sweep < best[1]):
                    best = (score, sweep, cx, cy)
    if best is not None:
        return int(round(best[2])), int(round(best[3]))
    return x0 + i, y0 + j


def circle_to_path(points: Sequence[Point], circle: CircleShape, max_sweep: float = 2.6) -> PathShape:
    """Turn a fitted circle into a two-arc region path."""
    n = len(points)
    sx, sy = points[0]
    # Existing vertex nearest the antipode gives both arcs a real grid point
    # close to 180 degrees.
    a0 = math.atan2(sy - circle.cy, sx - circle.cx)
    best = 0
    bestd = 1e9
    for i, (x, y) in enumerate(points):
        a = math.atan2(y - circle.cy, x - circle.cx)
        d = abs((a - (a0 + math.pi) + math.pi) % (2 * math.pi) - math.pi)
        if d < bestd:
            bestd = d
            best = i
    ex, ey = points[best]
    if (ex, ey) == (sx, sy):
        # Fallback: construct a grid point at the antipode.
        ex = int(round(2 * circle.cx - sx))
        ey = int(round(2 * circle.cy - sy))
    # Direction from the polygon winding around the centre.
    cross = 0.0
    for i in range(n):
        ax = points[i][0] - circle.cx
        ay = points[i][1] - circle.cy
        bx = points[(i + 1) % n][0] - circle.cx
        by = points[(i + 1) % n][1] - circle.cy
        cross += ax * by - ay * bx
    ccw = cross > 0
    arc1 = ArcInfo(circle.cx, circle.cy, not ccw)
    return PathShape([(sx, sy), (ex, ey)], [arc1, ArcInfo(circle.cx, circle.cy, not ccw)],
                     {"arcs": 2, "lines": 0})


def preserve_contour(contour: ParsedContour) -> PathShape:
    return PathShape(list(contour.points), list(contour.arcs),
                     {"arcs": sum(1 for a in contour.arcs if a), "lines": sum(1 for a in contour.arcs if not a)})


def _turns_open(points: Sequence[Point]) -> list[float]:
    n = len(points)
    global _TURN_NUMPY_POINTS, _TURN_NUMPY_READY
    if n >= 256:
        _TURN_NUMPY_POINTS += n
        if _TURN_NUMPY_READY or _TURN_NUMPY_POINTS >= _TURN_NUMPY_THRESHOLD:
            try:
                import numpy as np
                _TURN_NUMPY_READY = True
                arr = np.asarray(points, dtype=np.int64)
                if arr.ndim == 2 and arr.shape[0] == n:
                    return _turn_codes_np(arr, False)
            except Exception:
                pass
    out = [0.0] * n
    for i in range(1, n - 1):
        x0, y0 = points[i - 1]
        x1, y1 = points[i]
        x2, y2 = points[i + 1]
        ax, ay = x1 - x0, y1 - y0
        bx, by = x2 - x1, y2 - y1
        cross = ax * by - ay * bx
        dot = ax * bx + ay * by
        if cross == 0:
            out[i] = 1.0 if dot < 0 else 0.0
        elif dot > 0 and -1e-7 * dot <= cross <= 1e-7 * dot:
            out[i] = 0.0
        else:
            out[i] = 1.0 if cross > 0 else -1.0
    return out


def fit_open_path(
    points: Sequence[Point],
    tol: float,
    simplify: bool = True,
    fit_arcs: bool = True,
    max_arc_sweep: float = 2.6,
) -> tuple[list[Point], list[Optional[ArcInfo]]]:
    """Simplify an open D01 polyline and fit G02/G03 arc runs.

    Returns (points, arcs) where arcs[i] belongs to the segment
    points[i] -> points[i+1].  The aperture/width is unchanged.
    """
    pts = list(points)
    clean = [pts[0]]
    for p in pts[1:]:
        if p != clean[-1]:
            clean.append(p)
    if len(clean) < 3 or not fit_arcs:
        if simplify and len(clean) > 2:
            clean = rdp_open(clean, tol)
        return clean, [None] * max(0, len(clean) - 1)

    pts = clean
    n = len(pts)
    turns = _turns_open(pts)
    out_points: list[Point] = [pts[0]]
    out_arcs: list[Optional[ArcInfo]] = []
    last = 0
    i = 0
    while i < n - 1:
        # Skip vertices that cannot start an arc (straight runs / alternating
        # turns) inline before calling _grow_arc.  This avoids hundreds of
        # thousands of Python calls on long straight polyline sections.
        while i + 4 <= n - 1:
            t1 = turns[i + 1]
            t2 = turns[i + 2]
            t3 = turns[i + 3]
            if t1 != 0.0 and t1 == t2 and t1 == t3:
                break
            i += 1
        if i + 4 > n - 1:
            break
        cand = _grow_arc(pts, i, n, tol, 0.035, max_arc_sweep, turns)
        if cand is None:
            i += 1
            continue
        e, cx, cy, r, ccw, sweep = cand
        s = i
        if _arc_is_flat(pts, s, e, tol, r, sweep):
            i = e
            continue
        back_limit = max(last, s - 8)
        while s > back_limit:
            c2 = _arc_candidate(pts, s - 1, e, tol, 0.035, ccw)
            if c2 is None:
                break
            s -= 1
            cx, cy, r, ccw, sweep = c2
        if s > last:
            _append_line_chain(out_points, out_arcs, pts[last:s + 1], tol, simplify)
        if out_points[-1] != pts[s]:
            out_points.append(pts[s])
            out_arcs.append(None)
        for idx, arc in _split_arc_segments(pts, s, e, cx, cy, ccw, max_arc_sweep):
            out_points.append(pts[idx])
            out_arcs.append(arc)
        last = e
        i = e

    if last < n - 1:
        _append_line_chain(out_points, out_arcs, pts[last:], tol, simplify)
    if len(out_arcs) < len(out_points) - 1:
        out_arcs.extend([None] * (len(out_points) - 1 - len(out_arcs)))
    elif len(out_arcs) > len(out_points) - 1:
        out_arcs = out_arcs[:len(out_points) - 1]
    return out_points, out_arcs
