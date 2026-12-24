from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Optional

from .geometry import (
    ArcInfo,
    axis_rectangle_order_ok,
    CapsuleShape,
    CircleShape,
    ParsedContour,
    PathShape,
    ObroundShape,
    RectangleShape,
    RegularPolygonShape,
    circle_to_path,
    fit_axis_obround,
    fit_axis_rectangle,
    fit_capsule,
    fit_full_circle,
    fit_path,
    fit_regular_polygon,
    preserve_contour,
    resolve_arc_center,
    validate_capsule,
    validate_circle,
)
from .gconsistency import (
    verify_capsule,
    verify_circle,
    verify_obround,
    verify_path_contour,
    verify_rectangle,
    verify_regular_polygon,
)
from .gerber_io import (
    StatementStream,
    apply_statement,
    parse_statement,
    parse_statement_fast,
)
from .model import GraphicsState, Options, Stats
from .stroke import StrokeRecovery, recover_stroke, verify_stroke_recovery
from .writer import OutputWriter


class RegionError(RuntimeError):
    pass


class CancelledError(RuntimeError):
    pass


def _wait_region_paused(pause_event, cancel_event) -> None:
    if pause_event is None or not pause_event.is_set():
        return
    while pause_event.is_set():
        if cancel_event is not None and cancel_event.is_set():
            raise CancelledError()
        time.sleep(0.05)


_FAST_G37_RE = re.compile(rb"G37\s*\*")
_FAST_POINT_RE = re.compile(
    rb"(?:G0?1[ \t\r\n]*)?"
    rb"X([+-]?(?:\d+(?:\.\d*)?|\.\d+))[ \t\r\n]*"
    rb"Y([+-]?(?:\d+(?:\.\d*)?|\.\d+))[ \t\r\n]*"
    rb"D0?([12])\*"
)
_FAST_INT_POINT_RE = re.compile(
    rb"(?:G0?1[ \t\r\n]*)?"
    rb"X([+-]?\d+)[ \t\r\n]*"
    rb"Y([+-]?\d+)[ \t\r\n]*"
    rb"D0?([12])\*"
)
_SIMPLE_RECT_BODY_RE = re.compile(
    rb"\s*X([+-]?\d+)[ \t\r\n]*Y([+-]?\d+)[ \t\r\n]*D02\*"
    rb"\s*X([+-]?\d+)[ \t\r\n]*Y([+-]?\d+)[ \t\r\n]*D01\*"
    rb"\s*X([+-]?\d+)[ \t\r\n]*Y([+-]?\d+)[ \t\r\n]*D01\*"
    rb"\s*X([+-]?\d+)[ \t\r\n]*Y([+-]?\d+)[ \t\r\n]*D01\*"
    rb"\s*X([+-]?\d+)[ \t\r\n]*Y([+-]?\d+)[ \t\r\n]*D01\*\s*"
)


_RAW_REGION_STMT_RE = (
    rb"[ \t\r\n]*(?:"
    rb"G0?[123]\*"
    rb"|"
    rb"(?:G0?[123])?(?:X[+-]?\d+)?(?:Y[+-]?\d+)?"
    rb"(?:I[+-]?\d+)?(?:J[+-]?\d+)?D0?[12]\*"
    rb")"
)
_RAW_REGION_BODY_RE = re.compile(rb"(?:" + _RAW_REGION_STMT_RE + rb")+[ \t\r\n]*")
_RAW_CANON_BODY_RE = re.compile(
    rb"[ \t\r\n]*G01X-?\d+Y-?\d+D02\*\r\n"
    rb"(?:(?:(?:G01)?X-?\d+Y-?\d+D01\*|"
    rb"G0[23]X-?\d+Y-?\d+I-?\d+J-?\d+D01\*)\r\n)+"
    rb"[ \t\r\n]*"
)


def _raw_region_last_axis_scan(body: bytes, letter: int, default: int):
    tok = bytes((letter,))
    pos = body.rfind(tok)
    while pos >= 0:
        j = pos + 1
        n = len(body)
        if j < n and body[j] in (0x2B, 0x2D):
            j += 1
        k = j
        while k < n and 48 <= body[k] <= 57:
            k += 1
        if k > j and (k == n or body[k] in b"* \t\r\nIJDXYG"):
            try:
                return int(body[pos + 1:k])
            except ValueError:
                pass
        pos = body.rfind(tok, 0, pos)
    return None


def _raw_region_last_axis(body: bytes, letter: int, default: int) -> int:
    # Last coordinate modal token sits at the tail of every normal region;
    # scan a bounded suffix first and fall back to a full scan only when the
    # suffix has no valid token.
    tail = body[-512:] if len(body) > 512 else body
    value = _raw_region_last_axis_scan(tail, letter, default)
    if value is not None:
        return value
    if tail is body:
        return default
    value = _raw_region_last_axis_scan(body, letter, default)
    return default if value is None else value


def _copy_arc_region_raw(
    stream, state: GraphicsState, writer: OutputWriter, body: bytes,
    m37, stats: Stats, allow_multi: bool = False,
) -> bool:
    """Pass an unchanged multi-quadrant arc region through as raw bytes.

    optimize_contour() preserves any contour containing arcs verbatim; the
    generic parser/re-emitter would only reformat the same geometry while
    splitting merged G-code lines and dominating Stage-4 CPU time on large
    arc-region layouts.
    """
    raw_start = getattr(stream, "last_start", None)
    if raw_start is None or raw_start >= stream.pos or stream.pos <= raw_start:
        return False
    # Validate the whole body with one C-level full-match.  The already
    # canonical CRLF single-contour form (P26-style input) has a simpler
    # backtracking-free regex; other valid legacy/whitespace variants fall
    # back to the general statement grammar.
    canonical = _RAW_CANON_BODY_RE.fullmatch(body) is not None
    if canonical:
        d02_count = 1
        d01_count = body.count(b"D01*")
        if d01_count == 0:
            return False
    else:
        # Allowed statements only; no extended/attributes/comments/D03/
        # nested G36/legacy modal G7x.
        if _RAW_REGION_BODY_RE.fullmatch(body) is None:
            return False
        d02_count = body.count(b"D02") + body.count(b"D2*")
        d01_count = body.count(b"D01") + body.count(b"D1*")
        # Only single-contour arc regions are guaranteed to be preserved
        # verbatim by optimize_contour; multi-contour blocks may contain
        # optimizable all-line contours and must use the general path.
        if (not allow_multi and d02_count != 1) or d01_count == 0:
            return False
    # Ensure the generated-output modal state matches the source immediately
    # before the raw bytes (only needed after an optimized/flash predecessor;
    # consecutive raw regions already match and emit nothing extra).
    f = state.format
    wf = writer.format
    needs_restore = not (
        wf.zero == f.zero and wf.notation == f.notation
        and wf.x_int == f.x_int and wf.x_dec == f.x_dec
        and wf.y_int == f.y_int and wf.y_dec == f.y_dec
        and abs(writer.unit_mm - state.unit_mm) < 1e-12
        and writer.out_quadrant == state.quadrant
        and writer.out_interp == state.interp
        and writer.out_aperture == state.aperture
        and writer.out_polarity == state.polarity_dark
        and getattr(writer, "out_mirror", "N") == getattr(state, "mirror", "N")
        and abs(float(getattr(writer, "out_rotation", 0.0))
                - float(getattr(state, "rotation", 0.0))) < 1e-9
        and abs(float(getattr(writer, "out_scale", 1.0))
                - float(getattr(state, "scale", 1.0))) < 1e-12
        and writer.out_x == state.x and writer.out_y == state.y
    )
    if needs_restore:
        writer.restore_to(state)
    # Final modal state: coordinates are absolute leading-zero integers;
    # fall back to the incoming state for axes never mentioned.
    state.x = _raw_region_last_axis(body, 0x58, state.x)
    state.y = _raw_region_last_axis(body, 0x59, state.y)
    # Last explicit operation code (modal tokens live at the tail).
    tail = body[-512:] if len(body) > 512 else body
    last_op = None
    best_pos = -1
    for tok, op in ((b"D01*", 1), (b"D02*", 2), (b"D1*", 1), (b"D2*", 2)):
        p = tail.rfind(tok)
        if p > best_pos:
            best_pos = p
            last_op = op
    if last_op is None and tail is not body:
        for tok, op in ((b"D01*", 1), (b"D02*", 2), (b"D1*", 1), (b"D2*", 2)):
            p = body.rfind(tok)
            if p > best_pos:
                best_pos = p
                last_op = op
    if last_op is not None:
        state.last_op = last_op
    # Last interpolation mode (G01/G02/G03 or legacy G1/G2/G3).
    best_pos = -1
    interp = state.interp
    for tok, val in ((b"G01", 1), (b"G02", 2), (b"G03", 3),
                     (b"G1", 1), (b"G2", 2), (b"G3", 3)):
        p = tail.rfind(tok)
        if p > best_pos:
            best_pos = p
            interp = val
    if best_pos < 0 and tail is not body:
        for tok, val in ((b"G01", 1), (b"G02", 2), (b"G03", 3),
                         (b"G1", 1), (b"G2", 2), (b"G3", 3)):
            p = body.rfind(tok)
            if p > best_pos:
                best_pos = p
                interp = val
    state.interp = interp
    state.region = False
    # Update lightweight statistics for UI/CLI consistency.
    stats.contours += d02_count
    segs = d01_count
    stats.vertices_in += segs
    stats.vertices_out += segs
    if canonical:
        arc_count = body.count(b"G02") + body.count(b"G03")
    else:
        arc_count = (body.count(b"G02") + body.count(b"G03")
                     + body.count(b"G2") + body.count(b"G3"))
    stats.arcs += arc_count
    writer.copy_raw(stream.data, raw_start, m37[1], state)
    stream.pos = m37[1]
    return True


def _find_g37(data, pos: int, limit: int):
    """Find the next ``G37*`` token using buffer-compatible find()."""
    while pos < limit:
        j = data.find(b"G37", pos, limit)
        if j < 0:
            return None
        k = j + 3
        while k < limit and data[k] in b" \t\r\n":
            k += 1
        if k < limit and data[k] == 0x2A:
            return j, k + 1
        pos = j + 3
    return None


def _contours_bbox_overlap(contours) -> bool:
    boxes = []
    for contour in contours:
        pts = contour if isinstance(contour, (list, tuple)) else contour.points
        if not pts:
            continue
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        boxes.append((min(xs), min(ys), max(xs), max(ys)))
    for i in range(len(boxes)):
        ax0, ay0, ax1, ay1 = boxes[i]
        for j in range(i + 1, len(boxes)):
            bx0, by0, bx1, by1 = boxes[j]
            if ax0 <= bx1 and bx0 <= ax1 and ay0 <= by1 and by0 <= ay1:
                return True
    return False


def _fast_region(
    stream,
    state: GraphicsState,
    writer: OutputWriter,
    tol_units: float,
    options: Options,
    stats: Stats,
    warnings: list[str],
    pause_event=None,
    cancel_event=None,
) -> Optional[int]:
    """Parse one G36..G37 block in bulk.

    Returns the number of emitted regions, or None when the block uses syntax
    that must go through the fully general statement parser.
    """
    data = stream.data
    start = stream.pos
    if state.format.notation != "A":
        return None
    max_bytes = 8 << 20
    limit = min(stream.end, start + max_bytes)
    m37 = _find_g37(data, start, limit)
    while m37 is not None:
        p = m37[0] - 1
        while p >= start and data[p] in b" \t\r\n":
            p -= 1
        if p < start or data[p] in (0x2A, 0x25):
            break
        m37 = _find_g37(data, m37[1], limit)
    if m37 is None:
        return None
    body = data[start:m37[0]]
    fmt = state.format
    if not fmt.compatible():
        return None
    has_arc_tokens = (b"G02" in body or b"G03" in body
                      or b"G2" in body or b"G3" in body)
    if (not has_arc_tokens and fmt.zero == "L"
            and state.interp == 1 and options.flash_circles):
        m = _SIMPLE_RECT_BODY_RE.fullmatch(body)
        if m is not None:
            g = m.groups()
            x0, y0 = int(g[0]), int(g[1])
            x1, y1 = int(g[2]), int(g[3])
            x2, y2 = int(g[4]), int(g[5])
            x3, y3 = int(g[6]), int(g[7])
            x4, y4 = int(g[8]), int(g[9])
            if x4 == x0 and y4 == y0:
                pts4 = ((x0, y0), (x1, y1), (x2, y2), (x3, y3))
                xmin = xmax = x0
                ymin = ymax = y0
                for px, py in pts4[1:]:
                    if px < xmin:
                        xmin = px
                    elif px > xmax:
                        xmax = px
                    if py < ymin:
                        ymin = py
                    elif py > ymax:
                        ymax = py
                rect = None
                if xmin != xmax and ymin != ymax:
                    # Exact axis-aligned corners (the overwhelmingly common
                    # GDS rectangle case) avoid constructing distance loops.
                    mask = 0
                    exact = True
                    for px, py in pts4:
                        if (px != xmin and px != xmax) or (py != ymin and py != ymax):
                            exact = False
                            break
                        bit = 1 << ((0 if px == xmin else 1) + (0 if py == ymin else 2))
                        if mask & bit:
                            exact = False
                            break
                        mask |= bit
                    if exact and mask == 15 and axis_rectangle_order_ok(
                            (pts4[0], pts4[1], pts4[2], pts4[3])):
                        cx = (xmin + xmax) * 0.5
                        cy = (ymin + ymax) * 0.5
                        if (abs(cx - round(cx)) > tol_units
                                or abs(cy - round(cy)) > tol_units):
                            exact = False
                    if exact and mask == 15 and axis_rectangle_order_ok(
                            (pts4[0], pts4[1], pts4[2], pts4[3])):
                        rect = RectangleShape(
                            int(round((xmin + xmax) * 0.5)),
                            int(round((ymin + ymax) * 0.5)),
                            float(xmax - xmin),
                            float(ymax - ymin),
                            {"residual": 0.0},
                        )
                if rect is None:
                    rect = fit_axis_rectangle(list(pts4), tol_units)
                    if rect is not None and not verify_rectangle(
                        list(pts4), rect, tol_units
                    )[0]:
                        rect = None
                if rect is not None:
                    if write_rectangle(writer, rect):
                        stats.contours += 1
                        stats.vertices_in += 4
                        stats.flashes += 1
                        stats.vertices_out += 1
                        stream.pos = m37[1]
                        state.x, state.y = x4, y4
                        state.last_op = 1
                        state.region = False
                        return 1
    # Arc-bearing contours are never geometrically simplified (preserve_contour
    # keeps them verbatim).  Under multi-quadrant absolute integer format we
    # can copy the source region bytes directly instead of reparsing every
    # line and re-emitting +70% more statements.
    if has_arc_tokens:
        if (fmt.zero == "L" and state.quadrant == "multi"
                and state.format.notation == "A"
                and _copy_arc_region_raw(
                    stream, state, writer, body, m37, stats
                )):
            return 1
    if (b"%" in body or has_arc_tokens or b"G04" in body
            or b"D03" in body or b"G36" in body or b"G74" in body
            or b"G75" in body or b"G70" in body or b"G71" in body
            or b"M0" in body or b"M1" in body or b"M2" in body):
        return None
    if b"D1*" in body or b"D2*" in body:
        return None
    if b"I" in body or b"J" in body:
        return None
    if state.interp != 1:
        # Coordinates would be arcs under inherited interpolation; let the
        # general parser handle it.
        return None

    contours: list[list[tuple[int, int]]] = []
    current: Optional[list[tuple[int, int]]] = None
    npoints = 0
    last_op = state.last_op
    last_xy = (state.x, state.y)
    fmt = state.format
    fast_ints = fmt.zero == "L" and fmt.compatible()
    point_re = _FAST_INT_POINT_RE if (fast_ints and b"." not in body) else _FAST_POINT_RE
    # findall runs the scan in C and returns tuples directly, avoiding one
    # Match object + groups() call per vertex on large GDS-derived regions.
    for tx, ty, top in point_re.findall(body):
        npoints += 1
        if (npoints & 0xFFF) == 0:
            if cancel_event is not None and cancel_event.is_set():
                raise CancelledError()
            _wait_region_paused(pause_event, cancel_event)
        if fast_ints and b"." not in tx:
            x = int(tx)
        else:
            x = fmt.parse_axis(tx, "x")
        if fast_ints and b"." not in ty:
            y = int(ty)
        else:
            y = fmt.parse_axis(ty, "y")
        op = top[0] - 48
        last_op = op
        last_xy = (x, y)
        if op == 2:
            if current is not None and len(current) >= 2:
                contours.append(current)
            current = [(x, y)]
        else:
            if current is None:
                current = [(state.x, state.y)]
            if (x, y) != current[-1]:
                current.append((x, y))
        if options.max_contour_points and len(current) > options.max_contour_points:
            raise RegionError(
                f"单个轮廓超过 {options.max_contour_points:,} 个点；请拆分该多边形"
            )
    if current is not None and len(current) >= 2:
        contours.append(current)
    # Every X/Y token and every D01/D02 must be part of a matched statement.
    if body.count(b"X") != npoints or body.count(b"Y") != npoints:
        return None
    if body.count(b"D01") + body.count(b"D02") != npoints:
        return None
    if body.count(b"*") != npoints:
        return None

    if len(contours) > 1 and _contours_bbox_overlap(contours):
        if getattr(options, "reject_nested_contours", False):
            raise RegionError(
                "G36 区域包含嵌套或重叠轮廓（孔），自定义RS-274X 单轮廓区域"
                "无法无损表示；请改用 Gerber X1/X2/X3 或先做布尔/拆孔处理"
            )
        if _copy_arc_region_raw(
            stream, state, writer, body, m37, stats, allow_multi=True
        ):
            return 1
        return None

    emitted = 0
    for raw_points in contours:
        # Consecutive duplicates were collapsed while parsing.  Non-consecutive
        # repeats still identify cut-in holes.
        if len(raw_points) >= 2 and raw_points[-1] == raw_points[0]:
            pts = raw_points[:-1]
        else:
            pts = raw_points
        if len(pts) < 1:
            continue
        contour = ParsedContour(pts, [], all_line=True)
        emitted += _emit_contour(
            contour, writer, tol_units, options, stats, warnings
        )
    stream.pos = m37[1]
    state.x, state.y = last_xy
    state.last_op = last_op
    state.region = False
    return emitted


@dataclass
class ContourBuilder:
    start: tuple[int, int]
    points: list[tuple[int, int]] = field(default_factory=list)
    arcs: list[Optional[ArcInfo]] = field(default_factory=list)

    def __post_init__(self):
        if not self.points:
            self.points.append(self.start)

    def add(self, x: int, y: int, arc: Optional[ArcInfo], max_points: int = 0) -> None:
        if (x, y) == self.points[-1] and arc is None:
            return
        self.points.append((x, y))
        self.arcs.append(arc)
        if max_points and len(self.points) > max_points:
            raise RegionError(
                f"单个轮廓超过 {max_points:,} 个点，无法在内存中安全优化；"
                "请拆分该多边形或提高上限"
            )

    def build(self) -> Optional[ParsedContour]:
        pts = self.points
        flags = self.arcs
        if len(pts) < 2:
            return None
        if len(pts) >= 2 and pts[-1] == pts[0]:
            pts = pts[:-1]
            # The last flag belongs to the closing segment.
            n = len(pts)
            if n == 0:
                return None
            if flags:
                flags = flags[:n]
                while len(flags) < n:
                    flags.append(None)
            else:
                flags = [None] * n
        else:
            n = len(pts)
            flags = list(flags) + [None] * max(0, n - len(flags))
            flags = flags[:n]
        if len(pts) == 0 or len(flags) != len(pts):
            return None
        if len(pts) == 1:
            # A single full-360-degree arc is valid and handled by write_path.
            if not flags or flags[0] is None:
                return None
        return ParsedContour(pts, flags)


def contour_tolerance_units(state: GraphicsState, tolerance_um: float) -> float:
    if not state.format.compatible():
        raise RegionError("X/Y 小数位不同，暂不支持几何压缩")
    unit_mm = state.unit_mm / (10 ** state.format.decimals)
    if unit_mm <= 0:
        raise RegionError("无效的 Gerber 单位")
    return max(0.0, tolerance_um * 1e-3 / unit_mm)


def _shape_arc_count(path: PathShape) -> int:
    return sum(1 for a in path.arcs if a is not None)


# Repeated cells/arrays are ubiquitous in IC layouts.  Cache shape detection
# by a translation-invariant sample signature.  A cache hit is always verified
# against all points before it is used, so a key collision can only cost time,
# never change geometry.
_SHAPE_CACHE: dict[tuple, tuple] = {}
_SHAPE_CACHE_MAX = 4096
# Repeated non-standard shapes (rounded rectangles, arbitrary pads, traces)
# are also translation copies in IC layouts.  Cache the fitted path relative
# to the contour origin so repeated instances skip arc fitting / RDP.
_PATH_CACHE: dict[tuple, tuple] = {}
_PATH_CACHE_MAX = 512
_PATH_CACHE_MAX_POINTS = 256


def _shape_key(points: list[tuple[int, int]]) -> tuple:
    n = len(points)
    x0, y0 = points[0]
    minx = maxx = x0
    miny = maxy = y0
    for x, y in points:
        if x < minx:
            minx = x
        elif x > maxx:
            maxx = x
        if y < miny:
            miny = y
        elif y > maxy:
            maxy = y
    ids = (
        0,
        n // 8,
        n // 4,
        (3 * n) // 8,
        n // 2,
        (5 * n) // 8,
        (3 * n) // 4,
        (7 * n) // 8,
    )
    samples = tuple((points[i][0] - x0, points[i][1] - y0) for i in ids)
    return (n, maxx - minx, maxy - miny, samples)


def optimize_contour(
    contour: ParsedContour,
    tol_units: float,
    options: Options,
) -> tuple[str, object]:
    n = len(contour.points)
    if not contour.all_line:
        return "path", preserve_contour(contour)

    # A Gerber cut-in repeats a vertex where the slit meets the outlines.
    # Simplifying such a self-touching contour can close its hole, so preserve
    # it verbatim.  Simple GDS polygons don't hit this branch.
    if n > 3 and len(set(contour.points)) != n:
        return "path", preserve_contour(contour)

    # Exact standard-aperture flashes: rectangles and regular polygons (which
    # includes polygonised circles).  These do not depend on the lossy circle
    # tolerance and are preferred over a round-circle approximation.
    if options.flash_circles:
        rect = fit_axis_rectangle(contour.points, tol_units)
        if rect is not None:
            return "rectangle", rect
        obround = fit_axis_obround(contour.points, tol_units)
        if obround is not None:
            return "obround", obround
        # Gerber's standard P aperture only allows 3..12 vertices.  Skip the
        # expensive trig fit for larger contours (e.g. 64-gon circles); they
        # fall through to the circle fit / cache below.
        poly = fit_regular_polygon(contour.points, tol_units) if n <= 12 else None
        if poly is not None and 3 <= poly.n <= 12:
            return "polygon", poly

    x0, y0 = contour.points[0]
    key = None
    if options.fit_circles or options.recover_capsules:
        key = _shape_key(contour.points)
        cached = _SHAPE_CACHE.get(key)
        if cached is not None:
            kind, values = cached
            if kind == "circle" and options.fit_circles:
                dx, dy, r = values
                cxi, cyi = x0 + dx, y0 + dy
                if validate_circle(contour.points, cxi, cyi, r, tol_units):
                    circle = CircleShape(cxi, cyi, r, {"residual": 0.0})
                    if options.flash_circles or getattr(options, "circle_flashes", False):
                        return "circle", circle
                    if options.fit_arcs:
                        # Keep the real vertex radii: circle_to_path uses
                        # actual contour endpoints, so the emitted arcs must
                        # still pass _emit_verified_path's radius check.
                        return "path", circle_to_path(contour.points, circle)
            elif kind == "capsule" and options.recover_capsules:
                dx1, dy1, dx2, dy2, r = values
                x1, y1, x2, y2 = x0 + dx1, y0 + dy1, x0 + dx2, y0 + dy2
                if validate_capsule(contour.points, x1, y1, x2, y2, r, tol_units):
                    return "capsule", CapsuleShape(x1, y1, x2, y2, r, {"residual": 0.0})

    circle: Optional[CircleShape] = None
    if options.fit_circles:
        circle = fit_full_circle(contour.points, tol_units)
        if circle is not None:
            if key is not None and len(_SHAPE_CACHE) < _SHAPE_CACHE_MAX:
                _SHAPE_CACHE[key] = (
                    "circle",
                    (circle.cx - x0, circle.cy - y0, circle.radius),
                )
            if options.flash_circles or getattr(options, "circle_flashes", False):
                return "circle", circle
            if options.fit_arcs:
                return "path", circle_to_path(contour.points, circle)

    if options.recover_capsules and n >= 8:
        capsule = fit_capsule(contour.points, tol_units)
        if capsule is not None:
            if key is not None and len(_SHAPE_CACHE) < _SHAPE_CACHE_MAX:
                _SHAPE_CACHE[key] = (
                    "capsule",
                    (
                        capsule.x1 - x0,
                        capsule.y1 - y0,
                        capsule.x2 - x0,
                        capsule.y2 - y0,
                        capsule.radius,
                    ),
                )
            return "capsule", capsule

    # Exact translation-invariant cache for fitted paths.  The key includes
    # the tolerance and all flags that affect fit_path, and the full relative
    # point list, so a hit is guaranteed to describe identical geometry.
    rel_key = None
    if (options.fit_arcs or options.simplify_lines) and n <= _PATH_CACHE_MAX_POINTS:
        rel_key = (
            tol_units,
            bool(options.simplify_lines),
            bool(options.fit_arcs),
            tuple((px - x0, py - y0) for px, py in contour.points),
        )
        cached_path = _PATH_CACHE.get(rel_key)
        if cached_path is not None:
            rel_pts, rel_arcs, cached_stats = cached_path
            out_points = [(x0 + dx, y0 + dy) for dx, dy in rel_pts]
            out_arcs = [
                None if a is None else ArcInfo(x0 + a[0], y0 + a[1], a[2])
                for a in rel_arcs
            ]
            return "path", PathShape(out_points, out_arcs, dict(cached_stats))

    if options.recover_merged_strokes and n >= 24:
        merged = recover_stroke(contour.points, tol_units)
        if merged is not None:
            return "merged_stroke", merged

    path = fit_path(
        contour.points,
        tol_units,
        simplify=options.simplify_lines,
        fit_arcs=options.fit_arcs,
        max_arc_sweep=2.6,
    )
    if rel_key is not None and len(path.points) and len(_PATH_CACHE) < _PATH_CACHE_MAX:
        rel_pts = tuple((px - x0, py - y0) for px, py in path.points)
        rel_arcs = tuple(
            None if a is None else (a.cx - x0, a.cy - y0, a.cw)
            for a in path.arcs
        )
        _PATH_CACHE[rel_key] = (rel_pts, rel_arcs, path.stats)
    return "path", path


def write_path(writer: OutputWriter, path: PathShape) -> None:
    n = len(path.points)
    if n == 0:
        return
    if n == 1:
        # A full-circle arc stored as a single self-segment.
        arc = path.arcs[0] if path.arcs else None
        writer.region_start(needs_arcs=arc is not None)
        writer.move(path.points[0][0], path.points[0][1], force=True)
        if arc is not None:
            writer.arc(path.points[0][0], path.points[0][1], arc.cx, arc.cy, arc.cw, force_xy=True)
        writer.region_end()
        return

    has_arc = any(a is not None for a in path.arcs)
    writer.region_start(needs_arcs=has_arc)
    writer.move(path.points[0][0], path.points[0][1], force=True)
    for i in range(n):
        arc = path.arcs[i] if i < len(path.arcs) else None
        x, y = path.points[(i + 1) % n]
        if arc is None:
            writer.line(x, y, inside_region=True)
        else:
            writer.arc(x, y, arc.cx, arc.cy, arc.cw, force_xy=(x == writer.out_x and y == writer.out_y))
    writer.region_end()


def write_circle(writer: OutputWriter, circle: CircleShape) -> bool:
    writer.ensure_identity_transform()
    diameter = 2.0 * circle.radius
    aperture = writer.circle_aperture(diameter)
    if aperture is None:
        return False
    writer.ensure_g01()
    writer.select_aperture(aperture)
    writer.flash(circle.cx, circle.cy)
    return True


def write_rectangle(writer: OutputWriter, shape: RectangleShape) -> bool:
    writer.ensure_identity_transform()
    aperture = writer.rectangle_aperture(shape.width, shape.height)
    if aperture is None:
        return False
    writer.ensure_g01()
    writer.select_aperture(aperture)
    writer.flash(shape.cx, shape.cy)
    return True


def write_regular_polygon(writer: OutputWriter, shape: RegularPolygonShape) -> bool:
    writer.ensure_identity_transform()
    aperture = writer.polygon_aperture(
        2.0 * shape.radius, shape.n, shape.rotation_deg
    )
    if aperture is None:
        return False
    writer.ensure_g01()
    writer.select_aperture(aperture)
    writer.flash(shape.cx, shape.cy)
    return True


def write_obround(writer: OutputWriter, shape: ObroundShape) -> bool:
    writer.ensure_identity_transform()
    aperture = writer.obround_aperture(shape.width, shape.height)
    if aperture is None:
        return False
    writer.ensure_g01()
    writer.select_aperture(aperture)
    writer.flash(shape.cx, shape.cy)
    return True


def write_merged_stroke(writer: OutputWriter, shape: StrokeRecovery) -> bool:
    writer.ensure_identity_transform()
    if len(shape.points) < 2:
        return False
    # Pre-flight every required aperture before emitting anything: a missing
    # pad aperture must never silently drop a pad/flash from the output.
    needed: list[tuple] = []
    seen: set[tuple] = set()
    for diameter in [shape.width] + [2.0 * r for _, _, r in shape.pads]:
        key = writer.circle_aperture_key(diameter)
        if key in writer._apertures or key in seen:
            continue
        seen.add(key)
        needed.append(key)
    if writer._next_aperture + len(needed) > writer._aperture_limit:
        return False
    aperture = writer.circle_aperture(shape.width)
    if aperture is None:
        return False
    writer.ensure_g01()
    writer.select_aperture(aperture)
    x, y = shape.points[0]
    writer.move(x, y)
    for x, y in shape.points[1:]:
        writer.line(x, y)
    for px, py, radius in shape.pads:
        pad_ap = writer.circle_aperture(2.0 * radius)
        if pad_ap is None:
            # Should be unreachable after the pre-flight above; fall back
            # cleanly without emitting partial geometry.
            return False
        writer.select_aperture(pad_ap)
        writer.flash(px, py)
    return True


def write_capsule(writer: OutputWriter, capsule: CapsuleShape) -> bool:
    writer.ensure_identity_transform()
    diameter = 2.0 * capsule.radius
    aperture = writer.circle_aperture(diameter)
    if aperture is None:
        return False
    writer.ensure_g01()
    writer.select_aperture(aperture)
    writer.move(capsule.x1, capsule.y1)
    if (capsule.x2, capsule.y2) != (capsule.x1, capsule.y1):
        writer.line(capsule.x2, capsule.y2)
    return True


def _emit_verified_path(
    writer: OutputWriter,
    shape: PathShape,
    contour: ParsedContour,
    tol_units: float,
    options: Options,
    stats: Stats,
    warnings: list[str],
) -> None:
    """Write *shape* only if it preserves the source contour.

    Any failed check falls back to the exact source contour so a missing
    teardrop or pad can never be silently emitted.
    """
    if not shape.points:
        shape = preserve_contour(contour)
    if (contour.all_line and len(shape.points) > 1
            and not shape.stats.get("verified")):
        ok, dev = verify_path_contour(shape, contour.points, tol_units)
        if not ok:
            if len(warnings) < 50:
                warnings.append(
                    f"轮廓拟合偏差 {dev:.2f} 超过容差，已保留原始轮廓"
                )
            shape = preserve_contour(contour)
        else:
            shape.stats["verified"] = True
    if not shape.points:
        raise RegionError("几何一致性校验失败：轮廓为空，拒绝静默丢失图形")
    write_path(writer, shape)
    stats.vertices_out += len(shape.points)
    stats.arcs += _shape_arc_count(shape)


def _emit_contour(
    contour: ParsedContour,
    writer: OutputWriter,
    tol_units: float,
    options: Options,
    stats: Stats,
    warnings: list[str],
) -> int:
    if not contour.points:
        return 0
    stats.contours += 1
    stats.vertices_in += len(contour.points)
    kind, shape = optimize_contour(contour, tol_units, options)
    verified = True
    dev = 0.0
    if kind == "circle":
        verified, dev = verify_circle(contour.points, shape, tol_units)
    elif kind == "rectangle":
        verified, dev = verify_rectangle(contour.points, shape, tol_units)
    elif kind == "polygon":
        verified, dev = verify_regular_polygon(contour.points, shape, tol_units)
    elif kind == "obround":
        verified, dev = verify_obround(contour.points, shape, tol_units)
    elif kind == "capsule":
        verified, dev = verify_capsule(contour.points, shape, tol_units)
    elif kind == "merged_stroke":
        verified, dev = verify_stroke_recovery(contour.points, shape, tol_units)
    if not verified:
        if len(warnings) < 50:
            warnings.append(
                f"图形识别几何偏差 {dev:.2f} 超过容差，已保留原始轮廓"
            )
        p = fit_path(
            contour.points, tol_units, options.simplify_lines,
            options.fit_arcs, max_arc_sweep=2.6,
        )
        _emit_verified_path(writer, p, contour, tol_units, options, stats, warnings)
        return 1
    if kind == "rectangle":
        if write_rectangle(writer, shape):
            stats.flashes += 1
            stats.vertices_out += 1
        else:
            p = fit_path(contour.points, tol_units, options.simplify_lines,
                         options.fit_arcs, max_arc_sweep=2.6)
            _emit_verified_path(writer, p, contour, tol_units, options, stats, warnings)
        return 1
    if kind == "polygon":
        if write_regular_polygon(writer, shape):
            stats.flashes += 1
            stats.vertices_out += 1
        else:
            p = fit_path(contour.points, tol_units, options.simplify_lines,
                         options.fit_arcs, max_arc_sweep=2.6)
            _emit_verified_path(writer, p, contour, tol_units, options, stats, warnings)
        return 1
    if kind == "obround":
        if write_obround(writer, shape):
            stats.flashes += 1
            stats.vertices_out += 1
        else:
            p = fit_path(contour.points, tol_units, options.simplify_lines,
                         options.fit_arcs, max_arc_sweep=2.6)
            _emit_verified_path(writer, p, contour, tol_units, options, stats, warnings)
        return 1
    if kind == "merged_stroke":
        if write_merged_stroke(writer, shape):
            stats.merged_strokes += 1
            stats.vertices_out += len(shape.points) + len(shape.pads)
        else:
            p = fit_path(contour.points, tol_units, options.simplify_lines,
                         options.fit_arcs, max_arc_sweep=2.6)
            _emit_verified_path(writer, p, contour, tol_units, options, stats, warnings)
        return 1
    if kind == "circle":
        if write_circle(writer, shape):
            stats.circles += 1
            stats.flashes += 1
            stats.vertices_out += 1
        else:
            p = circle_to_path(contour.points, shape)
            p.stats["verified"] = True
            _emit_verified_path(writer, p, contour, tol_units, options, stats, warnings)
        return 1
    if kind == "capsule":
        if write_capsule(writer, shape):
            stats.capsules += 1
            stats.vertices_out += 2
        else:
            p = fit_path(contour.points, tol_units, options.simplify_lines,
                         options.fit_arcs, max_arc_sweep=2.6)
            _emit_verified_path(writer, p, contour, tol_units, options, stats, warnings)
        return 1
    assert isinstance(shape, PathShape)
    path_exact = not contour.all_line
    if len(shape.points) < len(contour.points) or path_exact:
        if path_exact:
            # Arcs supplied by the source are always preserved verbatim.
            shape = preserve_contour(contour)
            stats.vertices_out += len(shape.points)
            stats.arcs += _shape_arc_count(shape)
            write_path(writer, shape)
            return 1
    _emit_verified_path(writer, shape, contour, tol_units, options, stats, warnings)
    if len(shape.points) < len(contour.points):
        stats.line_simplified += 1
    return 1

def process_region(
    stream: StatementStream,
    state: GraphicsState,
    writer: OutputWriter,
    tol_units: float,
    options: Options,
    stats: Stats,
    warnings: list[str],
    cancel_event,
    statement_counter: list[int],
    pause_event=None,
) -> int:
    """Consume an open G36..G37 region and write its optimised form.

    Returns the number of output regions emitted.
    """
    fast = _fast_region(
        stream, state, writer, tol_units, options, stats, warnings,
        pause_event=pause_event, cancel_event=cancel_event,
    )
    if fast is not None:
        return fast

    current: Optional[ContourBuilder] = None
    emitted = 0
    had_extended = False
    total_contours = 0
    pending_contours = []

    def flush() -> None:
        nonlocal current
        if current is None:
            return
        contour = current.build()
        current = None
        if contour is None:
            return
        pending_contours.append(contour)

    while True:
        statement_counter[0] += 1
        if statement_counter[0] & 0x3FF == 0:
            if cancel_event is not None and cancel_event.is_set():
                raise CancelledError()
            _wait_region_paused(pause_event, cancel_event)
        item = stream.next()
        if item is None:
            raise RegionError("文件在 G36 区域内意外结束")
        stmt_start, stmt_end, raw = item
        prev_x, prev_y = state.x, state.y
        prev_interp = state.interp
        p = parse_statement_fast(raw, state)
        if p is None:
            p = parse_statement(raw, state)
        if p.unsupported:
            warnings.append(f"跳过不支持的指令: {p.unsupported}")
        if p.extended:
            apply_statement(p, state)
            had_extended = True
            continue
        if p.comment:
            continue
        if p.g == 36:
            warnings.append("忽略嵌套的 G36")
            continue
        interp_for_move = p.g if p.g in (1, 2, 3) else prev_interp
        apply_statement(p, state)
        if p.g == 37:
            if total_contours == 0 and current is None:
                # Empty region: no output.
                return emitted
            flush()
            if had_extended:
                warnings.append("区域内部的扩展属性未被保留")
            if (len(pending_contours) > 1
                    and _contours_bbox_overlap(pending_contours)):
                if getattr(options, "reject_nested_contours", False):
                    raise RegionError(
                        "G36 区域包含嵌套或重叠轮廓（孔），自定义RS-274X "
                        "单轮廓区域无法无损表示；请改用 Gerber X1/X2/X3 "
                        "或先做布尔/拆孔处理"
                    )
                raise RegionError(
                    "G36 区域包含嵌套或重叠轮廓（孔），当前压缩路径无法"
                    "无损保留填充语义"
                )
            for contour in pending_contours:
                emitted += _emit_contour(
                    contour, writer, tol_units, options, stats, warnings
                )
            pending_contours.clear()
            return emitted

        if p.eof:
            raise RegionError("区域内部遇到 M02 文件结束")

        op = p.d if p.d in (1, 2, 3) else None
        if op is None and p.has_xy:
            op = state.last_op if state.last_op in (1, 2, 3) else 1

        if op == 2:
            flush()
            current = ContourBuilder((state.x, state.y))
            total_contours += 1
            continue

        if op == 3:
            warnings.append("区域内部出现 D03，已忽略")
            continue

        if op == 1 and (p.has_xy or p.has_ij):
            if current is None:
                current = ContourBuilder((prev_x, prev_y))
                total_contours += 1
            arc = None
            if interp_for_move in (2, 3):
                cw = interp_for_move == 2
                if (state.quadrant != "multi"
                        and prev_x == state.x and prev_y == state.y):
                    # Single-quadrant (G74) zero-degree arc is a no-op; do not
                    # convert it into a full circle center=start.
                    continue
                cx, cy = resolve_arc_center(
                    prev_x, prev_y, state.x, state.y,
                    p.i or 0, p.j or 0, cw,
                    state.quadrant == "multi",
                )
                arc = ArcInfo(cx, cy, cw)
            current.add(state.x, state.y, arc, options.max_contour_points)
