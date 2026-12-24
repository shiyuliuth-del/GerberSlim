"""GDSII / OASIS to RS-274X conversion for the automatic input pipeline.

The converter walks the cell hierarchy itself instead of calling
``Cell.flatten()``.  Deep hierarchies (millions of instances) therefore use
memory proportional to the hierarchy depth, not to the flattened instance
count.  Every polygon is written to the Gerber stream as soon as it is
visited.
"""
from __future__ import annotations

import errno
import gc
import hashlib
import math
import os
import re
import threading
import time
from array import array
from typing import Callable, Optional

import numpy as np

from .layer_spec import LayerSpecError, normalize_layer_specs


class ConversionError(RuntimeError):
    pass


class ConversionCancelled(RuntimeError):
    pass


class _PackageGeometryTooLarge(Exception):
    pass


def _looks_memory_error(exc: BaseException) -> bool:
    seen: set[int] = set()
    cur = exc
    tokens = (
        "bad_alloc", "bad alloc", "out of memory", "cannot allocate memory",
        "not enough memory", "paging file", "insufficient memory",
    )
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, MemoryError):
            return True
        if getattr(cur, "errno", None) == errno.ENOMEM:
            return True
        if getattr(cur, "winerror", None) in (8, 1455):
            return True
        text = str(cur).lower()
        if any(tok in text for tok in tokens):
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def _wait_pause_or_cancel(seconds: float, cancel_event, pause_event) -> None:
    deadline = time.monotonic() + max(0.0, seconds)
    while True:
        if cancel_event is not None and cancel_event.is_set():
            raise ConversionCancelled()
        if pause_event is not None and pause_event.is_set():
            while pause_event.is_set():
                if cancel_event is not None and cancel_event.is_set():
                    raise ConversionCancelled()
                time.sleep(0.05)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(0.05, remaining))


# One-entry library cache: the GUI layer table and the following per-layer
# conversion reuse the same parsed GDS/OAS library instead of decoding a large
# file twice.  _LIB_LOCK only protects the cache pointers and is held for
# microseconds; the expensive gdstk decode runs outside it under a separate
# decode lock.  Therefore GUI-thread cache clearing can never block on a long
# decode, and a cancelled scan can check its event right after decoding.
_LIB_LOCK = threading.RLock()
_LIB_DECODE_LOCK = threading.RLock()
_LIB_CACHE_PATH = ""
_LIB_CACHE_STAMP = None
_LIB_CACHE_LIB = None


def clear_library_cache(blocking: bool = True) -> None:
    """Release the cached GDS/OAS library.

    The cache-pointer lock is never held across gdstk decoding, so this call
    is effectively instant whether ``blocking`` is True or False.
    """
    global _LIB_CACHE_PATH, _LIB_CACHE_STAMP, _LIB_CACHE_LIB
    if not blocking:
        if not _LIB_LOCK.acquire(blocking=False):
            return
        try:
            _LIB_CACHE_PATH = ""
            _LIB_CACHE_STAMP = None
            _LIB_CACHE_LIB = None
        finally:
            _LIB_LOCK.release()
        return
    with _LIB_LOCK:
        _LIB_CACHE_PATH = ""
        _LIB_CACHE_STAMP = None
        _LIB_CACHE_LIB = None


def _load_library(input_path: str, cancel_event=None, pause_event=None):
    global _LIB_CACHE_PATH, _LIB_CACHE_STAMP, _LIB_CACHE_LIB
    import gdstk

    path = os.path.abspath(input_path)
    try:
        st = os.stat(path)
        stamp = (st.st_mtime_ns, st.st_size)
    except OSError:
        stamp = None
    with _LIB_LOCK:
        if _LIB_CACHE_LIB is not None and _LIB_CACHE_PATH == path and _LIB_CACHE_STAMP == stamp:
            return _LIB_CACHE_LIB
    # Serialize expensive decodes, but never hold the cache-pointer lock while
    # gdstk works (a multi-gigabyte read may take seconds).
    while True:
        if cancel_event is not None and cancel_event.is_set():
            raise ConversionCancelled()
        if pause_event is not None and pause_event.is_set():
            _wait_pause_or_cancel(0.0, cancel_event, pause_event)
        if _LIB_DECODE_LOCK.acquire(timeout=0.05):
            break
    try:
        with _LIB_LOCK:
            if _LIB_CACHE_LIB is not None and _LIB_CACHE_PATH == path and _LIB_CACHE_STAMP == stamp:
                return _LIB_CACHE_LIB
        suffix = os.path.splitext(path)[1].lower()
        is_oasis = suffix in (".oas", ".oasis")
        if not is_oasis:
            try:
                with open(path, "rb") as probe_f:
                    is_oasis = probe_f.read(11).startswith(b"%SEMI-OASIS")
            except OSError:
                pass
        attempts = 3
        lib = None
        for attempt in range(attempts):
            if cancel_event is not None and cancel_event.is_set():
                raise ConversionCancelled()
            if pause_event is not None and pause_event.is_set():
                _wait_pause_or_cancel(0.0, cancel_event, pause_event)
            try:
                if is_oasis:
                    lib = gdstk.read_oas(path)
                else:
                    lib = gdstk.read_gds(path)
                break
            except Exception as exc:
                if _looks_memory_error(exc) and attempt + 1 < attempts:
                    # The OS can reject an allocation while coarse free-memory
                    # snapshots still look high (commit limits, background
                    # heavy tasks, fragmentation).  Free cached data, let the
                    # allocator settle and retry before surfacing an error.
                    clear_library_cache()
                    gc.collect()
                    _wait_pause_or_cancel(0.25 * (attempt + 1), cancel_event, pause_event)
                    continue
                raise ConversionError(f"无法读取 GDS/OASIS：{exc}") from exc
        if lib is None:
            raise ConversionError("无法读取 GDS/OASIS：内存不足，重试后仍失败")
        if cancel_event is not None and cancel_event.is_set():
            # Discard the just-decoded library instead of caching stale work.
            raise ConversionCancelled()
        with _LIB_LOCK:
            _LIB_CACHE_PATH = path
            _LIB_CACHE_STAMP = stamp
            _LIB_CACHE_LIB = lib
        return lib
    finally:
        try:
            _LIB_DECODE_LOCK.release()
        except RuntimeError:
            pass


# Affine transform tuple: (a, b, c, d, tx, ty), mapping
#   x' = a*x + b*y + tx
#   y' = c*x + d*y + ty
# Using plain tuples avoids allocating/combining numpy 3x3 matrices for every
# reference and repetition in deep GDS/OAS hierarchies.
_IDENTITY = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)


def _affine(origin, rotation: float, magnification: float, reflection: bool):
    """Local -> parent transform (GDS order: reflect, scale, rotate, move)."""
    c = math.cos(rotation) * magnification
    s = math.sin(rotation) * magnification
    if reflection:
        # y -> -y before rotation: the second matrix column changes sign.
        a, b = c, s
        cc, d = s, -c
    else:
        a, b = c, -s
        cc, d = s, c
    return (a, b, cc, d, float(origin[0]), float(origin[1]))


def _ref_affine(ref):
    return _affine(ref.origin, ref.rotation, ref.magnification, ref.x_reflection)


def _compose(outer, inner):
    """Return outer(inner(p))."""
    oa, ob, oc, od, otx, oty = outer
    ia, ib, ic, id_, itx, ity = inner
    return (
        oa * ia + ob * ic,
        oa * ib + ob * id_,
        oc * ia + od * ic,
        oc * ib + od * id_,
        oa * itx + ob * ity + otx,
        oc * itx + od * ity + oty,
    )


def _iter_offsets(rep):
    """Yield repetition offsets in parent coordinates."""
    if rep is None:
        yield (0.0, 0.0)
        return
    if rep.offsets is not None:
        yield (0.0, 0.0)
        for x, y in rep.offsets:
            yield (float(x), float(y))
        return
    if rep.x_offsets is not None and rep.y_offsets is not None:
        xs = [float(x) for x in rep.x_offsets]
        ys = [float(y) for y in rep.y_offsets]
        yield (0.0, 0.0)
        for x in xs:
            yield (x, 0.0)
        for y in ys:
            yield (0.0, y)
        for x in xs:
            for y in ys:
                yield (x, y)
        return
    if rep.x_offsets is not None:
        yield (0.0, 0.0)
        for x in rep.x_offsets:
            yield (float(x), 0.0)
        return
    if rep.y_offsets is not None:
        yield (0.0, 0.0)
        for y in rep.y_offsets:
            yield (0.0, float(y))
        return
    columns = int(rep.columns or 1)
    rows = int(rep.rows or 1)
    if rep.v1 is not None and rep.v2 is not None:
        v1 = complex(rep.v1[0], rep.v1[1])
        v2 = complex(rep.v2[0], rep.v2[1])
    elif rep.spacing is not None:
        # gdstk exposes the rotated spacing through v1/v2 for references with
        # rotation, so this is only a fallback.
        v1 = complex(rep.spacing[0], 0)
        v2 = complex(0, rep.spacing[1])
    else:
        yield (0.0, 0.0)
        return
    for j in range(rows):
        b = v2 * j
        for i in range(columns):
            p = v1 * i + b
            yield (p.real, p.imag)


def _select_tops(lib):
    tops = lib.top_level()
    if not tops:
        raise ConversionError("GDS/OASIS 中没有顶层单元")
    real = [c for c in tops if not c.name.startswith("$$$")]
    return real or list(tops)


def _has_repetition(rep) -> bool:
    if rep is None:
        return False
    try:
        return int(getattr(rep, "size", 0) or 0) > 0
    except Exception:
        return True


def _safe_comment_name(name: str) -> str:
    ascii_name = name.encode("ascii", "replace").decode("ascii")
    return re.sub(r"[^A-Za-z0-9._() \-]", "_", ascii_name) or "input"


def _polygon_points(poly, xf, ox: float = 0.0, oy: float = 0.0):
    pts = poly.points
    if pts is None or len(pts) < 3:
        return None
    a, b, c, d, tx0, ty0 = xf
    if ox or oy:
        tx = tx0 + a * ox + b * oy
        ty = ty0 + c * ox + d * oy
    else:
        tx, ty = tx0, ty0
    n = len(pts)
    # GDS/OAS files contain millions of small rectangles/polygons.  For those,
    # converting to a Python list once and using a plain comprehension is much
    # faster than iterating numpy scalar rows and avoids per-axis numpy
    # overhead.  Large polygons stay vectorised; diagonal/axis-aligned
    # matrices (the overwhelmingly common case) use a cheaper 2-column path.
    if n <= 16:
        coords = pts.tolist()
        if b == 0.0 and c == 0.0:
            return [(a * x + tx, d * y + ty) for x, y in coords]
        return [(a * x + b * y + tx, c * x + d * y + ty) for x, y in coords]
    xy = np.empty((n, 2), dtype=float)
    if b == 0.0 and c == 0.0:
        xy[:, 0] = pts[:, 0] * a + tx
        xy[:, 1] = pts[:, 1] * d + ty
    else:
        xy[:, 0] = pts[:, 0] * a + pts[:, 1] * b + tx
        xy[:, 1] = pts[:, 0] * c + pts[:, 1] * d + ty
    return xy


def _path_polygons(path):
    try:
        return path.to_polygons()
    except Exception as exc:
        if _looks_memory_error(exc):
            raise ConversionError(f"GDS/OAS 路径多边形化失败：{exc}") from exc
        return []


def _path_points(path, xf, ox: float = 0.0, oy: float = 0.0):
    polys = _path_polygons(path)
    out = []
    for poly in polys:
        pts = _polygon_points(poly, xf, ox, oy)
        if pts is not None:
            out.append((pts, poly.layer, poly.datatype))
    return out



_PACKAGE_PREFIX = "Package_"
_PACKAGE_COORD_LIMIT = 10_000_000_000
_PACKAGE_MAX_SEGMENTS = 5000
_PACKAGE_DCODE_START = 11
# Keep package macro D-codes below the range used for generated apertures by
# Stage 4.  The engine raises its aperture base above this range, so
# converter-emitted macros can never be redefined by chunk-local apertures.
_PACKAGE_DCODE_END = 4000
# Macroizing a package bypasses Stage 4 simplification/arc fitting.  Only
# geometry reused at least this many times earns that trade-off; unique or
# nearly-unique packages stay whole-package G36 regions.
_PACKAGE_MACRO_MIN_REUSE = 3
_PACKAGE_REGION_BEGIN = "G04 GERBERSLIM PACKAGE REGION BEGIN*"
_PACKAGE_REGION_END = "G04 GERBERSLIM PACKAGE REGION END*"
_PACKAGE_PROTECT_FLAG_0 = "G04 GERBERSLIM PACKAGE PROTECT 0*"
_PACKAGE_PROTECT_FLAG_1 = "G04 GERBERSLIM PACKAGE PROTECT 1*"
_PACKAGE_EVIDENCE_FLAG_0 = "G04 GERBERSLIM PACKAGE EVIDENCE 0*"
_PACKAGE_EVIDENCE_FLAG_1 = "G04 GERBERSLIM PACKAGE EVIDENCE 1*"
assert len(_PACKAGE_PROTECT_FLAG_0) == len(_PACKAGE_PROTECT_FLAG_1)
assert len(_PACKAGE_EVIDENCE_FLAG_0) == len(_PACKAGE_EVIDENCE_FLAG_1)


def _is_package_cell(cell) -> bool:
    return bool(cell is not None and str(getattr(cell, "name", "")).startswith(_PACKAGE_PREFIX))


def _ref_child_affines(parent_xf, ref):
    """Yield the composed affine for every instance of one reference."""
    ref_xf = _ref_affine(ref)
    rep = getattr(ref, "repetition", None)
    if not _has_repetition(rep):
        yield _compose(parent_xf, ref_xf)
        return
    pa, pb, pc, pd, ptx, pty = parent_xf
    ra, rb, rc, rd, rtx, rty = ref_xf
    m00 = pa * ra + pb * rc
    m01 = pa * rb + pb * rd
    m10 = pc * ra + pd * rc
    m11 = pc * rb + pd * rd
    base_tx = pa * rtx + pb * rty + ptx
    base_ty = pc * rtx + pd * rty + pty
    for ox, oy in _iter_offsets(rep):
        yield (
            m00, m01, m10, m11,
            base_tx + pa * ox + pb * oy,
            base_ty + pc * ox + pd * oy,
        )


_PACKAGE_QUANT_EPS = 1e-6


def _round_package_units(value: float) -> int:
    """Round FS55 units with a tiny epsilon to absorb transform float noise.

    A GDS library unit of 1e-6 m divided by 1e-9 yields 999.9999999999999,
    which can put geometrically identical package vertices on opposite sides
    of a half-grid boundary.  Snapping by 1e-6 unit (1e-11 mm) makes package
    geometry and macro reuse deterministic.
    """
    if value >= 0.0:
        return int(math.floor(value + 0.5 + _PACKAGE_QUANT_EPS))
    return -int(math.floor(-value + 0.5 + _PACKAGE_QUANT_EPS))


def _target_relative_polygon(pts, anchor, origin_nm=None):
    """Quantize one polygon to FS55 units relative to a package origin.

    Quantization is performed on the relative nanometre offset, not on each
    absolute vertex followed by subtraction.  The latter turns harmless
    floating-point jitter at half-grid positions into one-unit differences
    between geometrically identical package instances, defeating macro reuse.
    """
    if pts is None:
        return None
    if origin_nm is not None:
        ax_nm = float(origin_nm[0])
        ay_nm = float(origin_nm[1])
    else:
        ax_nm = anchor[0] * 10
        ay_nm = anchor[1] * 10
    rel = []
    for x, y in pts:
        if not (math.isfinite(x) and math.isfinite(y)):
            raise ConversionError("GDS 坐标包含非有限数值（NaN/Inf）")
        tx = _round_package_units((x - ax_nm) / 10.0)
        ty = _round_package_units((y - ay_nm) / 10.0)
        if abs(tx) >= _PACKAGE_COORD_LIMIT or abs(ty) >= _PACKAGE_COORD_LIMIT:
            raise ConversionError(
                "GDS 坐标超出 Gerber FSLAX55Y55 范围（±99999.99999 mm）"
            )
        point = (tx, ty)
        if not rel or point != rel[-1]:
            rel.append(point)
    if len(rel) > 1 and rel[0] == rel[-1]:
        rel.pop()
    if len(rel) < 3:
        return None
    return tuple(rel)


def _canonical_package_polygon(pts):
    """Canonical start/winding for a translated package contour."""
    n = len(pts)
    if n < 3:
        return None

    def _norm(seq):
        k = min(range(n), key=lambda i: seq[i])
        return seq[k:] + seq[:k]

    return min(_norm(pts), _norm(tuple(reversed(pts))))


def _package_geometry_digest(key):
    """Return a compact digest for one canonical package geometry."""
    if key is None:
        return None
    h = hashlib.blake2b(digest_size=32)
    for pts in key:
        h.update(len(pts).to_bytes(4, "little"))
        values = [v for point in pts for v in point]
        h.update(array("q", values).tobytes())
    return h.digest()


def _package_geometry_key(polygons):
    keys = []
    for pts in polygons:
        key = _canonical_package_polygon(pts)
        if key is not None:
            keys.append(key)
    if not keys:
        return None
    keys.sort()
    return tuple(keys)


def _format_package_macro_coord(value: int) -> str:
    mm = int(value) * 1e-5
    text = f"{mm:.6f}"
    if text == "-0.000000":
        text = "0.000000"
    return text


def _simplify_macro_polygon(pts, tol_units: float = 0.0):
    """Remove only exactly collinear intermediate vertices from a contour.

    Tolerance-based RDP is deliberately NOT used here: dropping vertices of a
    thin arm/notch can change copper area far beyond the user's expectation
    even when every removed vertex is within tolerance of the shortcut chord.
    Collinear removal is geometrically exact and preserves area/topology.
    """
    points = list(pts)
    if len(points) <= 3:
        return pts
    changed = True
    while changed and len(points) > 3:
        changed = False
        kept = []
        n = len(points)
        for i, cur in enumerate(points):
            prev = points[i - 1]
            nxt = points[(i + 1) % n]
            ax, ay = cur[0] - prev[0], cur[1] - prev[1]
            bx, by = nxt[0] - cur[0], nxt[1] - cur[1]
            cross = ax * by - ay * bx
            if cross == 0 and ax * bx + ay * by >= 0:
                changed = True
                continue
            kept.append(cur)
        if len(kept) < 3:
            return pts
        points = kept
    return tuple(points)


def _estimate_package_v23_bytes(polygons) -> int:
    """Rough lower-bound size of the V23/G36 or C-flash package path."""
    total = 0
    for pts in polygons:
        n = len(pts)
        if n >= 32:
            total += 24
        else:
            total += n * 20 + 40
    return total


def _render_package_macro_lines(dcode: int, polygons, tolerance_um: float = 0.0):
    lines = [f"%AMMACRO{dcode}*"]
    # Only exact collinear vertices are removed; tolerance_um is retained for
    # call-site compatibility with the earlier RDP prototype.
    tol_units = 0.0
    try:
        from .target_format import _polygon_is_simple
    except Exception:  # pragma: no cover - target_format is optional here
        _polygon_is_simple = None
    for pts in polygons:
        pts = _simplify_macro_polygon(pts, tol_units)
        seq = list(pts)
        if not seq:
            raise ConversionError("封装宏轮廓为空")
        if seq[0] != seq[-1]:
            seq.append(seq[0])
        segments = len(seq) - 1
        if segments < 3 or segments > _PACKAGE_MAX_SEGMENTS:
            raise ConversionError(
                f"封装宏轮廓顶点数超出规范范围（{segments}，应为 3..5000）"
            )
        if len(set(seq[:-1])) != segments:
            raise ConversionError("封装宏轮廓包含重复顶点")
        area2 = 0
        for (x1, y1), (x2, y2) in zip(seq, seq[1:]):
            area2 += x1 * y2 - x2 * y1
        if area2 == 0:
            raise ConversionError("封装宏轮廓面积为零")
        if _polygon_is_simple is not None and not _polygon_is_simple(seq[:-1]):
            raise ConversionError("封装宏轮廓自相交，无法生成 Primitive 4 宏")
        coords = ",".join(
            _format_package_macro_coord(v) for point in seq for v in point
        )
        lines.append(f"4,1,{segments},{coords},0*")
    if len(lines) == 1:
        raise ConversionError("封装没有可用的 Primitive 4 轮廓")
    lines.append("%")
    return lines


class _PackageMacroRegistry:
    """Package-macro D-code allocator shared by all output layers.

    D-codes are disjoint from the converter's D10 placeholder and stay below
    ``_PACKAGE_DCODE_END`` so Stage 4's generated apertures can be placed
    above them.  Identical complete package geometry reuses one macro.
    """

    __slots__ = ("by_digest", "next_dcode", "stats")

    def __init__(self):
        # Store only 32-byte digests, never the full quantized geometry of
        # every macro.  128-bit collision probability is negligible and the
        # first representative geometry defines the reusable macro.
        self.by_digest: dict[bytes, int] = {}
        self.next_dcode = _PACKAGE_DCODE_START
        self.stats: dict[bytes, tuple[int, int]] = {}

    def get(self, digest):
        return self.by_digest.get(digest)

    def register(self, digest, polygons, tolerance_um: float = 0.0,
                 primitive_lines=None):
        """Return ``(dcode, lines, add_line)``; new definitions carry lines.

        Returns ``None`` when the D-code budget is exhausted or the package
        cannot be represented as one Primitive-4 macro; the caller must then
        keep the whole package as protected ``G36`` regions.
        """
        if digest is None:
            return None
        dcode = self.by_digest.get(digest)
        if dcode is not None:
            return dcode, None, None
        if self.next_dcode > _PACKAGE_DCODE_END:
            return None
        dcode = self.next_dcode
        try:
            if primitive_lines is not None:
                lines = [f"%AMMACRO{dcode}*"] + list(primitive_lines) + ["%"]
            else:
                lines = _render_package_macro_lines(
                    dcode, polygons, tolerance_um
                )
        except ConversionError:
            return None
        self.next_dcode += 1
        self.by_digest[digest] = dcode
        return dcode, lines, f"%ADD{dcode}MACRO{dcode}*%"

    def used_dcodes(self):
        return sorted(self.by_digest.values())


def _collect_package_geometry(
    cell, xf, layers, anchor, origin_nm, out, path, depth,
    cancel_event, pause_event, max_total_points: int = 0,
):
    """Flatten one package instance relative to its quantized origin."""
    if cell.name in path:
        raise ConversionError(f"GDS 层次存在循环引用：{cell.name}")
    if depth > 512:
        raise ConversionError("GDS 层次过深（超过 512 层）")
    _wait_pause_or_cancel(0.0, cancel_event, pause_event)
    if cancel_event is not None and cancel_event.is_set():
        raise ConversionCancelled()
    checkpoint = [0]
    packet_points = [0]
    path.add(cell.name)
    try:
        def add_points(pts, layer):
            if layers is not None and layer not in layers:
                return
            if max_total_points and pts is not None:
                packet_points[0] += len(pts)
                if packet_points[0] > max_total_points:
                    raise _PackageGeometryTooLarge()
            rel = _target_relative_polygon(pts, anchor, origin_nm)
            if rel is not None:
                out.append(rel)

        for poly in cell.polygons:
            checkpoint[0] += 1
            if checkpoint[0] & 0xFF == 0:
                _wait_pause_or_cancel(0.0, cancel_event, pause_event)
            layer = int(poly.layer)
            if layers is not None and layer not in layers:
                continue
            rep = getattr(poly, "repetition", None)
            pts_base = _polygon_points(poly, xf)
            if not _has_repetition(rep):
                add_points(pts_base, layer)
            else:
                a, b2, c2, d2, _tx, _ty = xf
                list_base = pts_base if isinstance(pts_base, list) else None
                for ox, oy in _iter_offsets(rep):
                    if cancel_event is not None and cancel_event.is_set():
                        raise ConversionCancelled()
                    if ox or oy:
                        if list_base is not None:
                            dox = a * ox + b2 * oy
                            doy = c2 * ox + d2 * oy
                            pts = [(x + dox, y + doy) for x, y in list_base]
                        else:
                            pts = _polygon_points(poly, xf, ox, oy)
                    else:
                        pts = pts_base
                    add_points(pts, layer)

        for gpath in cell.paths:
            layer_list = getattr(gpath, "layers", None)
            if layers is not None:
                if layer_list:
                    if not any(int(x) in layers for x in layer_list):
                        continue
                elif int(getattr(gpath, "layer", 0)) not in layers:
                    continue
            rep = getattr(gpath, "repetition", None)
            if not _has_repetition(rep):
                for sub, layer, _datatype in _path_points(gpath, xf):
                    add_points(sub, layer)
            else:
                base_polys = _path_polygons(gpath)
                for ox, oy in _iter_offsets(rep):
                    if cancel_event is not None and cancel_event.is_set():
                        raise ConversionCancelled()
                    for poly in base_polys:
                        pts = _polygon_points(poly, xf, ox, oy)
                        if pts is not None:
                            add_points(pts, int(poly.layer))

        for ref in cell.references:
            _wait_pause_or_cancel(0.0, cancel_event, pause_event)
            child = ref.cell
            if (child is None or isinstance(child, str)
                    or not hasattr(child, "polygons")):
                continue
            for child_xf in _ref_child_affines(xf, ref):
                if cancel_event is not None and cancel_event.is_set():
                    raise ConversionCancelled()
                _collect_package_geometry(
                    child, child_xf, layers, anchor, origin_nm, out, path,
                    depth + 1, cancel_event, pause_event,
                    max_total_points=max_total_points,
                )
    finally:
        path.discard(cell.name)


def _package_instance_cache_key(cell, xf):
    """Identity of a repeated instance with the same local linear transform.

    Translation is excluded: two placements of the same cell with the same
    rotation/mirror/magnification have identical package-local geometry.
    """
    return (
        id(cell),
        round(xf[0], 9), round(xf[1], 9),
        round(xf[2], 9), round(xf[3], 9),
    )


def _iter_package_instances(tops, base, cancel_event, pause_event):
    """Yield every outermost ``Package_*`` instance as ``(cell, affine)``."""
    def scan(cell, xf, depth, path):
        _wait_pause_or_cancel(0.0, cancel_event, pause_event)
        if cell.name in path:
            raise ConversionError(f"GDS 层次存在循环引用：{cell.name}")
        if depth > 512:
            raise ConversionError("GDS 层次过深（超过 512 层）")
        path.add(cell.name)
        try:
            for ref in cell.references:
                _wait_pause_or_cancel(0.0, cancel_event, pause_event)
                child = ref.cell
                if (child is None or isinstance(child, str)
                        or not hasattr(child, "polygons")):
                    continue
                for child_xf in _ref_child_affines(xf, ref):
                    _wait_pause_or_cancel(0.0, cancel_event, pause_event)
                    if _is_package_cell(child):
                        yield child, child_xf
                    else:
                        yield from scan(child, child_xf, depth + 1, path)
        finally:
            path.discard(cell.name)

    for top in tops:
        if cancel_event is not None and cancel_event.is_set():
            raise ConversionCancelled()
        if _is_package_cell(top):
            yield top, base
        else:
            yield from scan(top, base, 0, set())


def _package_region_text(anchor, polygons, write_limit):
    """Yield one whole package as absolute FS46 ``G36`` regions."""
    yield _PACKAGE_REGION_BEGIN + "\n"
    for rel in polygons:
        ints = [((anchor[0] + x) * 10, (anchor[1] + y) * 10) for x, y in rel]
        for x, y in ints:
            if (x >= write_limit or x <= -write_limit
                    or y >= write_limit or y <= -write_limit):
                raise ConversionError(
                    "GDS 坐标超出 Gerber 4.6 格式范围（±9999.999999 mm）"
                )
        x0, y0 = ints[0]
        if len(ints) == 4:
            (x1, y1), (x2, y2), (x3, y3) = ints[1], ints[2], ints[3]
            yield (
                f"G36*\nX{x0}Y{y0}D02*\n"
                f"X{x1}Y{y1}D01*\nX{x2}Y{y2}D01*\n"
                f"X{x3}Y{y3}D01*\nX{x0}Y{y0}D01*\nG37*\n"
            )
        else:
            body = "".join([f"X{x}Y{y}D01*\n" for x, y in ints[1:]])
            yield (
                f"G36*\nX{x0}Y{y0}D02*\n{body}"
                f"X{x0}Y{y0}D01*\nG37*\n"
            )
    yield _PACKAGE_REGION_END + "\n"


def _convert_named_layers(
    input_path: str,
    output_path: str,
    layer_names,
    log_cb: Optional[Callable[[str], None]] = None,
    progress_cb: Optional[Callable[[dict], None]] = None,
    cancel_event=None,
    keep_library: bool = False,
    pause_event=None,
    package_mode: bool = False,
    package_safe: bool = False,
    macro_tolerance_um: float = 0.0,
    macro_safe: bool = False,
) -> dict:
    """Convert selected GDS/OAS layers into one multi-``%LN`` Gerber file.

    Each layer is converted with the proven single-layer path into one
    temporary body file, then immediately copied into the combined stream under
    a ``%LN<name>*%`` + ``%LPD*%`` sublayer header before being deleted.  The
    combined file shares one header/aperture table; geometry stays bounded in
    memory and temporary disk usage stays close to one layer plus the output.
    """
    log = log_cb or (lambda message: None)
    progress = progress_cb or (lambda event: None)

    try:
        specs = normalize_layer_specs(layer_names)
    except LayerSpecError as exc:
        raise ConversionError(str(exc)) from exc

    if cancel_event is not None and cancel_event.is_set():
        raise ConversionCancelled()
    parent = os.path.dirname(os.path.abspath(output_path)) or "."
    os.makedirs(parent, exist_ok=True)
    combined_tmp = output_path + ".combined.tmp"
    pending_layer_paths: list[str] = []
    total_polygons = 0
    total_points = 0
    total_skipped = 0
    first_info: dict = {}
    layer_summaries: list[dict] = []
    package_registry = _PackageMacroRegistry() if package_mode else None
    package_count = 0
    package_macros = 0
    package_regions = 0
    package_normal = 0
    package_dcodes: set[int] = set()
    package_region_protected = False
    flattened_package_mode = False
    package_evidence = False
    package_cells = False
    read_chunk = 4 << 20

    safe_name = _safe_comment_name(os.path.basename(input_path))
    header = (
        f"G04 GerberSlim GDS/OAS conversion of {safe_name}*\n"
        "%FSLAX46Y46*%\n%MOMM*%\n%LPD*%\n"
        "%ADD10C,0.001*%\nG54D10*\nG75*\nG01*\n"
    ).encode("ascii")

    try:
        with open(combined_tmp, "wb") as out:
            out.write(header)
            for index, (layer, name) in enumerate(specs):
                if cancel_event is not None and cancel_event.is_set():
                    raise ConversionCancelled()
                _wait_pause_or_cancel(0.0, cancel_event, pause_event)
                layer_path = output_path + f".layer{index}.tmp"
                pending_layer_paths.append(layer_path)
                log(f"转换图层 {layer} → %LN{name}*%")
                base_polygons = total_polygons
                base_points = total_points

                def layer_progress(event, bp=base_polygons, bpts=base_points):
                    if event.get("done"):
                        return
                    progress({
                        "stage": "convert",
                        "polygons": bp + int(event.get("polygons", 0)),
                        "points": bpts + int(event.get("points", 0)),
                    })

                try:
                    info = convert_to_gerber(
                        input_path,
                        layer_path,
                        log_cb=None,
                        progress_cb=layer_progress,
                        cancel_event=cancel_event,
                        layers={layer},
                        keep_library=True,
                        pause_event=pause_event,
                        package_mode=package_mode,
                        package_safe=package_safe,
                        package_registry=package_registry,
                        macro_tolerance_um=macro_tolerance_um,
                        macro_safe=macro_safe,
                    )
                except ConversionCancelled:
                    raise
                except ConversionError as exc:
                    raise ConversionError(
                        f"图层 {layer} 转换失败：{exc}"
                    ) from exc
                if not first_info:
                    first_info = dict(info)
                layer_polygons = int(info.get("polygons", 0))
                total_polygons += layer_polygons
                total_points += int(info.get("points", 0))
                total_skipped += int(info.get("skipped", 0))
                package_count += int(info.get("package_count", 0))
                package_macros += int(info.get("package_macros", 0))
                package_regions += int(info.get("package_regions", 0))
                package_normal += int(info.get("package_normal", 0))
                package_dcodes.update(info.get("package_dcodes", ()))
                package_region_protected = (
                    package_region_protected
                    or bool(info.get("package_region_protected"))
                )
                flattened_package_mode = (
                    flattened_package_mode
                    or bool(info.get("flattened_package_mode"))
                )
                package_evidence = (
                    package_evidence or bool(info.get("package_evidence"))
                )
                package_cells = (
                    package_cells or bool(info.get("package_cells"))
                )

                try:
                    name_bytes = name.encode("gbk")
                except UnicodeEncodeError as exc:
                    raise ConversionError(
                        f"图层 {layer} 名称无法用 GBK 编码：{name!r}"
                    ) from exc
                out.write(b"%LN" + name_bytes + b"*%\n%LPD*%\n")
                with open(layer_path, "rb") as fin:
                    header_done = False
                    while True:
                        line = fin.readline()
                        if not line:
                            break
                        if line.rstrip(b"\r\n") == b"G01*":
                            header_done = True
                            break
                    if not header_done:
                        raise ConversionError("临时图层 Gerber 缺少头部")
                    data_start = fin.tell()
                    layer_size = os.path.getsize(layer_path)
                    tail_start = max(0, layer_size - 16)
                    fin.seek(tail_start)
                    tail = fin.read()
                    body_end = None
                    for ending in (b"M02*\r\n", b"M02*\n", b"M02*"):
                        if tail.endswith(ending):
                            body_end = layer_size - len(ending)
                            break
                    if body_end is None or body_end < data_start:
                        raise ConversionError("临时图层 Gerber 缺少结束指令")
                    fin.seek(data_start)
                    remaining = body_end - data_start
                    while remaining > 0:
                        _wait_pause_or_cancel(0.0, cancel_event, pause_event)
                        chunk = fin.read(min(read_chunk, remaining))
                        if not chunk:
                            raise ConversionError("临时图层 Gerber 读取不完整")
                        out.write(chunk)
                        remaining -= len(chunk)
                try:
                    os.unlink(layer_path)
                except OSError:
                    pass
                else:
                    try:
                        pending_layer_paths.remove(layer_path)
                    except ValueError:
                        pass
                layer_summaries.append({"layer": layer, "name": name})
                progress({
                    "stage": "convert",
                    "polygons": total_polygons,
                    "points": total_points,
                })
                log(
                    f"图层 {layer}（{name}）转换完成："
                    f"{layer_polygons:,} 个多边形"
                )
            out.write(b"M02*\n")
        if cancel_event is not None and cancel_event.is_set():
            raise ConversionCancelled()
        os.replace(combined_tmp, output_path)
    except BaseException:
        try:
            if os.path.exists(combined_tmp):
                os.unlink(combined_tmp)
        except OSError:
            pass
        if not keep_library:
            clear_library_cache()
        raise
    finally:
        for layer_path in pending_layer_paths:
            try:
                if os.path.exists(layer_path):
                    os.unlink(layer_path)
            except OSError:
                pass
    out_size = os.path.getsize(output_path)
    if not keep_library:
        clear_library_cache()
    layer_names_text = "、".join(name for _, name in specs)
    if package_mode and package_count:
        log(
            f"封装分组：{package_count:,} 个封装实例 · "
            f"{package_macros:,} 个整包宏 Flash · "
            f"{package_normal:,} 个按 V23 普通流压缩 · "
            f"{package_regions:,} 个整包 G36 区域回退"
        )
    if package_mode and flattened_package_mode:
        if package_safe:
            log(
                "检测到未包裹的平铺图形/封装边框层 127/128/共享封装引用："
                "已启用严格整包安全模式，相关图形保持 G36 区域，"
                "不拆分逐多边形 Flash。"
            )
        else:
            log(
                "检测到平铺封装证据：默认平衡模式对无 Package_* 的图形保持 "
                "V23 C/G36 压缩；宏安全分组仅作用于 Package_* 单元格。"
            )
    elif package_mode and not package_count:
        log(
            "未发现 Package_* 封装单元：输出按普通图形处理；若源数据已平铺，"
            "机台封装计数可能无法保证。请在 RealDataAnalyse 勾选"
            "“结果自动建Cell”后重新输出 OAS。"
        )
    log(
        f"多图层转换完成：{len(specs)} 层（{layer_names_text}）· "
        f"{total_polygons:,} 个多边形 · {total_points:,} 点 · "
        f"{out_size / 1e6:.2f} MB"
    )
    progress({
        "stage": "convert", "polygons": total_polygons, "points": total_points,
        "done": True, "output_size": out_size,
    })
    return {
        "polygons": total_polygons,
        "points": total_points,
        "skipped": total_skipped,
        "output_size": out_size,
        "top_cell": first_info.get("top_cell", ""),
        "layers": layer_summaries,
        "package_count": package_count,
        "package_macros": package_macros,
        "package_regions": package_regions,
        "package_normal": package_normal,
        "package_dcodes": sorted(package_dcodes),
        "package_region_protected": package_region_protected,
        "flattened_package_mode": flattened_package_mode,
        "package_evidence": package_evidence,
        "package_cells": package_cells,
    }


def convert_to_gerber(
    input_path: str,
    output_path: str,
    log_cb: Optional[Callable[[str], None]] = None,
    progress_cb: Optional[Callable[[dict], None]] = None,
    cancel_event=None,
    layers: Optional[set[int]] = None,
    keep_library: bool = False,
    pause_event=None,
    layer_names=None,
    package_mode: bool = False,
    package_safe: bool = False,
    package_registry=None,
    macro_tolerance_um: float = 0.0,
    macro_safe: bool = False,
) -> dict:
    """Convert *input_path* (GDSII or OASIS) to a region Gerber file.

    Returns a small statistics dictionary.  The file is written atomically.
    When *layer_names* is given as an ordered sequence of ``(layer, name)``
    pairs, all listed layers are written into one Gerber file as ``%LN<name>``
    sublayers (shared header/aperture table).
    """
    if layer_names is not None:
        return _convert_named_layers(
            input_path, output_path, layer_names,
            log_cb=log_cb, progress_cb=progress_cb,
            cancel_event=cancel_event, keep_library=keep_library,
            pause_event=pause_event,
            package_mode=package_mode,
            package_safe=package_safe,
            macro_tolerance_um=macro_tolerance_um,
            macro_safe=macro_safe,
        )
    log = log_cb or (lambda message: None)
    progress = progress_cb or (lambda event: None)

    def cancelled() -> bool:
        if pause_event is not None and pause_event.is_set():
            while pause_event.is_set():
                if cancel_event is not None and cancel_event.is_set():
                    return True
                time.sleep(0.05)
        return cancel_event is not None and cancel_event.is_set()

    if cancelled():
        raise ConversionCancelled()
    suffix = os.path.splitext(input_path)[1].lower()
    log(f"读取 {'OASIS' if suffix in ('.oas', '.oasis') else 'GDSII'}：{input_path}")
    lib = _load_library(input_path, cancel_event, pause_event)
    if cancelled():
        raise ConversionCancelled()

    tops = _select_tops(lib)
    if (package_mode and not package_safe
            and not any(_is_package_cell(c) for c in lib.cells)):
        # Balanced macro safety only groups Package_* cells.  Without any
        # package cell, keep the exact V23 conversion path (no extra markers
        # or pre-scan) so flattened drawings cannot regress in size/chunking.
        package_mode = False
    scale = float(lib.unit) / 1e-9  # user units -> nanometres
    layer_text = "全部" if layers is None else ",".join(str(x) for x in sorted(layers))
    if len(tops) == 1:
        top_label = tops[0].name
    else:
        top_label = f"{tops[0].name} 等 {len(tops)} 个顶层单元"
    log(f"顶层单元 {top_label} · 层 {layer_text} · 单位比例 {scale:g} nm/unit")
    if len(tops) > 1:
        desc = ", ".join(
            f"{c.name}({len(c.polygons)}多边形/{len(c.references)}引用)"
            for c in tops[:8]
        )
        if len(tops) > 8:
            desc += f" …共 {len(tops)} 个顶层单元"
        log(f"多顶层单元将全部转换（重复实例会按顶层数展开）：{desc}")

    parent = os.path.dirname(os.path.abspath(output_path)) or "."
    os.makedirs(parent, exist_ok=True)
    tmp = output_path + ".tmp"
    total_polygons = 0
    total_points = 0
    skipped = 0
    last_layer = None
    package_registry = (
        package_registry if package_registry is not None
        else (_PackageMacroRegistry() if package_mode else None)
    )
    package_count = 0
    package_macros = 0
    package_regions = 0
    package_normal = 0
    package_macro_digests: set[bytes] = set()
    package_digest_cache: dict[tuple, bytes] = {}
    package_geometry_stats: dict[bytes, tuple[int, int]] = {}
    package_primitive_lines: dict[bytes, list[str]] = {}
    saw_package_border = False
    saw_unwrapped_geometry = False
    saw_flattened_common = False
    saw_package_cell = False
    normal_package_depth = 0
    # base = unit scale applied to every top-level cell.
    base = (scale, 0.0, 0.0, scale, 0.0, 0.0)
    write_limit = 10_000_000_000
    out_buf: list[str] = []
    out_append = out_buf.append

    # Recursion depth equals hierarchy depth (not instance count).  A path
    # set detects cyclic references, which GDS forbids but damaged files
    # sometimes contain.
    path: set[str] = set()
    cancel_counter = [0]

    def check_cancel_periodic() -> None:
        if cancel_event is None and pause_event is None:
            return
        cancel_counter[0] += 1
        if cancel_counter[0] & 0xFF == 0 and cancelled():
            raise ConversionCancelled()

    def flush_buffer(force: bool = False) -> None:
        if out_buf and (force or len(out_buf) >= 4096):
            f.write("".join(out_buf))
            out_buf.clear()

    def emit(pts, layer: int, datatype: int) -> None:
        nonlocal total_polygons, total_points, skipped, last_layer
        nonlocal saw_unwrapped_geometry
        check_cancel_periodic()
        if layers is not None and layer not in layers:
            return
        if pts is None:
            skipped += 1
            return
        if normal_package_depth == 0:
            saw_unwrapped_geometry = True
        key = (layer, datatype)
        if key != last_layer:
            out_append(f"G04 GDS layer {layer}/{datatype}*\n")
            last_layer = key
        if isinstance(pts, list):
            if len(pts) <= 16:
                ints = []
                append_int = ints.append
                for x, y in pts:
                    if not (math.isfinite(x) and math.isfinite(y)):
                        raise ConversionError("GDS 坐标包含非有限数值（NaN/Inf）")
                    ix = round(x)
                    iy = round(y)
                    if (ix >= write_limit or ix <= -write_limit
                            or iy >= write_limit or iy <= -write_limit):
                        raise ConversionError(
                            "GDS 坐标超出 Gerber 4.6 格式范围（±9999.999999 mm）"
                        )
                    append_int((ix, iy))
            else:
                if not all(math.isfinite(x) and math.isfinite(y) for x, y in pts):
                    raise ConversionError("GDS 坐标包含非有限数值（NaN/Inf）")
                ints = [(round(x), round(y)) for x, y in pts]
                for x, y in ints:
                    if x >= write_limit or x <= -write_limit or y >= write_limit or y <= -write_limit:
                        raise ConversionError(
                            "GDS 坐标超出 Gerber 4.6 格式范围（±9999.999999 mm）"
                        )
            if len(ints) > 1 and ints[0] == ints[-1]:
                ints.pop()
            if len(ints) < 3:
                skipped += 1
                return
            total_polygons += 1
            total_points += len(ints)
            x0, y0 = ints[0]
            if len(ints) == 4:
                # Rectangles are the dominant GDS/OAS primitive: emit the
                # four edges in one preformatted string without join/generator
                # overhead (output remains byte-identical).
                (x1, y1), (x2, y2), (x3, y3) = ints[1], ints[2], ints[3]
                out_append(
                    f"G36*\nX{x0}Y{y0}D02*\n"
                    f"X{x1}Y{y1}D01*\nX{x2}Y{y2}D01*\n"
                    f"X{x3}Y{y3}D01*\nX{x0}Y{y0}D01*\nG37*\n"
                )
            elif len(ints) <= 64:
                body = "".join([f"X{x}Y{y}D01*\n" for x, y in ints[1:]])
                out_append(
                    f"G36*\nX{x0}Y{y0}D02*\n{body}"
                    f"X{x0}Y{y0}D01*\nG37*\n"
                )
            else:
                out_append(f"G36*\nX{x0}Y{y0}D02*\n")
                for x, y in ints[1:]:
                    out_append(f"X{x}Y{y}D01*\n")
                    if len(out_buf) >= 4096:
                        flush_buffer()
                out_append(f"X{x0}Y{y0}D01*\nG37*\n")
        else:
            if not bool(np.isfinite(pts).all()):
                raise ConversionError("GDS 坐标包含非有限数值（NaN/Inf）")
            if pts.size and (float(pts.max()) >= write_limit
                             or float(pts.min()) <= -write_limit):
                raise ConversionError(
                    "GDS 坐标超出 Gerber 4.6 格式范围（±9999.999999 mm）"
                )
            ints_arr = np.empty(pts.shape, dtype=np.int64)
            np.rint(pts, out=ints_arr, casting="unsafe")
            if ints_arr.size and (int(ints_arr.max()) >= write_limit
                                  or int(ints_arr.min()) <= -write_limit):
                raise ConversionError(
                    "GDS 坐标超出 Gerber 4.6 格式范围（±9999.999999 mm）"
                )
            if len(ints_arr) > 1 and np.array_equal(ints_arr[0], ints_arr[-1]):
                ints_arr = ints_arr[:-1]
            if len(ints_arr) < 3:
                skipped += 1
                return
            total_polygons += 1
            total_points += len(ints_arr)
            x0, y0 = (int(v) for v in ints_arr[0])
            out_append(f"G36*\nX{x0}Y{y0}D02*\n")
            # Bounded chunks keep memory flat even for polygons with millions
            # of vertices; tolist() produces fast-to-format Python integers.
            for start in range(1, len(ints_arr), 4096):
                if cancelled():
                    raise ConversionCancelled()
                chunk = ints_arr[start:start + 4096].tolist()
                out_append("".join([f"X{x}Y{y}D01*\n" for x, y in chunk]))
                flush_buffer()
            out_append(f"X{x0}Y{y0}D01*\nG37*\n")
        if total_polygons & 0x3FFF == 0:
            progress({
                "stage": "convert",
                "polygons": total_polygons,
                "points": total_points,
            })
        flush_buffer()

    def emit_package(cell, xf, depth: int) -> None:
        """Emit one package as a compound macro or normal V23 geometry."""
        nonlocal total_polygons, total_points, skipped, last_layer
        nonlocal package_count, package_macros, package_regions, package_normal
        nonlocal package_region_protected
        anchor = (
            _round_package_units(xf[4] / 10.0),
            _round_package_units(xf[5] / 10.0),
        )
        if (abs(anchor[0]) >= _PACKAGE_COORD_LIMIT
                or abs(anchor[1]) >= _PACKAGE_COORD_LIMIT):
            raise ConversionError(
                "GDS 坐标超出 Gerber FSLAX55Y55 范围（±99999.99999 mm）"
            )
        cache_key = _package_instance_cache_key(cell, xf)
        cached_digest = package_digest_cache.get(cache_key)
        if not package_safe:
            if not package_macro_digests:
                package_count += 1
                package_normal += 1
                walk(cell, xf, depth, detect_packages=False)
                return
            if (cached_digest is not None
                    and cached_digest not in package_macro_digests):
                package_count += 1
                package_normal += 1
                walk(cell, xf, depth, detect_packages=False)
                return
        if (cached_digest is not None
                and cached_digest in package_macro_digests
                and package_registry is not None):
            dcode = package_registry.get(cached_digest)
            if dcode is not None:
                package_count += 1
                ax = anchor[0] * 10
                ay = anchor[1] * 10
                if (ax >= write_limit or ax <= -write_limit
                        or ay >= write_limit or ay <= -write_limit):
                    raise ConversionError(
                        "GDS 坐标超出 Gerber 4.6 格式范围（±9999.999999 mm）"
                    )
                out_append(f"G54D{dcode}*\nX{ax}Y{ay}D03*\n")
                n_polys, n_points = package_geometry_stats.get(
                    cached_digest, package_registry.stats.get(
                        cached_digest, (0, 0)
                    )
                )
                total_polygons += n_polys
                total_points += n_points
                package_macros += 1
                last_layer = None
                flush_buffer()
                return
        polygons = []
        _collect_package_geometry(
            cell, xf, layers, anchor, (xf[4], xf[5]), polygons, set(), 0,
            cancel_event, pause_event,
        )
        if not polygons:
            return
        package_count += 1
        key = _package_geometry_key(polygons)
        digest = _package_geometry_digest(key)
        if digest is not None:
            package_digest_cache[_package_instance_cache_key(cell, xf)] = digest
            package_geometry_stats[digest] = (
                len(polygons), sum(len(poly) for poly in polygons)
            )
            if package_registry is not None:
                package_registry.stats[digest] = package_geometry_stats[digest]
        registered = None
        if (package_registry is not None and digest is not None
                and digest in package_macro_digests):
            registered = package_registry.register(
                digest, polygons, macro_tolerance_um,
                primitive_lines=package_primitive_lines.get(digest),
            )
        if registered is not None:
            dcode, macro_lines, add_line = registered
            if macro_lines is not None:
                for line in macro_lines:
                    out_append(line + "\n")
                out_append(add_line + "\n")
            ax = anchor[0] * 10
            ay = anchor[1] * 10
            if (ax >= write_limit or ax <= -write_limit
                    or ay >= write_limit or ay <= -write_limit):
                raise ConversionError(
                    "GDS 坐标超出 Gerber 4.6 格式范围（±9999.999999 mm）"
                )
            out_append(f"G54D{dcode}*\nX{ax}Y{ay}D03*\n")
            total_polygons += len(polygons)
            total_points += sum(len(poly) for poly in polygons)
            package_macros += 1
            last_layer = None
            flush_buffer()
            if total_polygons & 0x3FFF == 0:
                progress({
                    "stage": "convert",
                    "polygons": total_polygons,
                    "points": total_points,
                })
            return

        if not package_safe:
            # Balanced mode: only reusable complete packages become compound
            # macros.  Unique/rare packages keep the V23 streaming path so
            # Stage 4/macro-safe compression is not replaced by raw G36.
            nonlocal normal_package_depth
            package_normal += 1
            normal_package_depth += 1
            try:
                walk(cell, xf, depth, detect_packages=False)
            finally:
                normal_package_depth -= 1
            return

        # Strict whole-package fallback: every polygon stays a G36 region and
        # the markers prevent downstream per-polygon flash/macro splitting.
        for line in _package_region_text(anchor, polygons, write_limit):
            out_append(line)
            if len(out_buf) >= 4096:
                flush_buffer()
        total_polygons += len(polygons)
        total_points += sum(len(poly) for poly in polygons)
        package_regions += 1
        package_region_protected = True
        last_layer = None
        flush_buffer()
        if total_polygons & 0x3FFF == 0:
            progress({
                "stage": "convert",
                "polygons": total_polygons,
                "points": total_points,
            })

    def walk(cell, xf, depth: int, detect_packages: bool = True) -> None:
        nonlocal skipped, saw_package_border, saw_flattened_common
        nonlocal saw_package_cell
        if _is_package_cell(cell):
            saw_package_cell = True
        if package_mode and detect_packages and _is_package_cell(cell):
            if cancelled():
                raise ConversionCancelled()
            emit_package(cell, xf, depth)
            return
        if cell.name in path:
            raise ConversionError(f"GDS 层次存在循环引用：{cell.name}")
        if depth > 512:
            raise ConversionError("GDS 层次过深（超过 512 层）")
        if cancelled():
            raise ConversionCancelled()
        path.add(cell.name)
        try:
            for poly in cell.polygons:
                check_cancel_periodic()
                layer = int(poly.layer)
                datatype = int(poly.datatype)
                if layer in (127, 128):
                    saw_package_border = True
                if layers is not None and layer not in layers:
                    # Per-layer export: skip coordinate transforms/repetitions
                    # for unselected layers entirely.
                    continue
                rep = getattr(poly, "repetition", None)
                pts_base = _polygon_points(poly, xf)
                if not _has_repetition(rep):
                    emit(pts_base, layer, datatype)
                else:
                    a, b2, c2, d2, _tx, _ty = xf
                    list_base = pts_base if isinstance(pts_base, list) else None
                    for ox, oy in _iter_offsets(rep):
                        if cancelled():
                            raise ConversionCancelled()
                        if ox or oy:
                            if list_base is not None:
                                dox = a * ox + b2 * oy
                                doy = c2 * ox + d2 * oy
                                pts = [(x + dox, y + doy) for x, y in list_base]
                            else:
                                pts = _polygon_points(poly, xf, ox, oy)
                        else:
                            pts = pts_base
                        emit(pts, layer, datatype)

            # GDS PATH elements are stroked with their width before export.
            for gpath in cell.paths:
                check_cancel_periodic()
                path_layers = getattr(gpath, "layers", None)
                if path_layers:
                    if any(int(x) in (127, 128) for x in path_layers):
                        saw_package_border = True
                elif int(getattr(gpath, "layer", 0)) in (127, 128):
                    saw_package_border = True
                if layers is not None:
                    layer_list = getattr(gpath, "layers", None)
                    if layer_list:
                        if not any(int(x) in layers for x in layer_list):
                            continue
                    elif int(getattr(gpath, "layer", 0)) not in layers:
                        continue
                rep = getattr(gpath, "repetition", None)
                if not _has_repetition(rep):
                    for sub, layer, datatype in _path_points(gpath, xf):
                        emit(sub, layer, datatype)
                else:
                    # Tessellate the stroked path once, then reuse the
                    # polygons for every repetition offset.
                    base_polys = _path_polygons(gpath)
                    for ox, oy in _iter_offsets(rep):
                        if cancelled():
                            raise ConversionCancelled()
                        for poly in base_polys:
                            pts = _polygon_points(poly, xf, ox, oy)
                            if pts is not None:
                                emit(pts, poly.layer, poly.datatype)

            for ref in cell.references:
                child = ref.cell
                if (child is None or isinstance(child, str)
                        or not hasattr(child, "polygons")):
                    skipped += 1
                    continue
                child_name = str(getattr(child, "name", ""))
                if child_name.startswith(("G_COMMON", "G_DIE_", "G_DIE")):
                    saw_flattened_common = True
                ref_xf = _ref_affine(ref)
                rep = ref.repetition
                if not _has_repetition(rep):
                    walk(
                        child, _compose(xf, ref_xf), depth + 1,
                        detect_packages=detect_packages,
                    )
                else:
                    pa, pb, pc, pd, ptx, pty = xf
                    ra, rb, rc, rd, rtx, rty = ref_xf
                    # Hoist loop-invariant affine products out of repetition.
                    m00 = pa * ra + pb * rc
                    m01 = pa * rb + pb * rd
                    m10 = pc * ra + pd * rc
                    m11 = pc * rb + pd * rd
                    base_tx = pa * rtx + pb * rty + ptx
                    base_ty = pc * rtx + pd * rty + pty
                    for ox, oy in _iter_offsets(rep):
                        if cancelled():
                            raise ConversionCancelled()
                        child_xf = (
                            m00, m01, m10, m11,
                            base_tx + pa * ox + pb * oy,
                            base_ty + pc * ox + pd * oy,
                        )
                        walk(
                            child, child_xf, depth + 1,
                            detect_packages=detect_packages,
                        )
        finally:
            path.discard(cell.name)

    if package_mode:
        # Count exact package-geometry reuse before emission.  Unique or
        # barely-repeated packages stay as whole-package G36 regions, which
        # Stage 4 can simplify and arc-fit; macroizing them would bypass that
        # optimization and inflate the output.  Only genuinely reusable
        # package geometry earns a compound macro.
        try:
            counts: dict[bytes, int] = {}
            macro_ok: dict[bytes, bool] = {}
            macro_bytes: dict[bytes, int] = {}
            macro_v23: dict[bytes, int] = {}
            registered = (
                set(package_registry.by_digest)
                if package_registry is not None else set()
            )
            scanned = 0
            for inst_cell, inst_xf in _iter_package_instances(
                tops, base, cancel_event, pause_event
            ):
                if cancelled():
                    raise ConversionCancelled()
                scanned += 1
                if scanned & 0x3FF == 0:
                    progress({
                        "stage": "convert",
                        "packages_scanned": scanned,
                    })
                cache_key = _package_instance_cache_key(inst_cell, inst_xf)
                digest = package_digest_cache.get(cache_key)
                inst_polys = None
                if digest is None:
                    inst_anchor = (
                        _round_package_units(inst_xf[4] / 10.0),
                        _round_package_units(inst_xf[5] / 10.0),
                    )
                    if (abs(inst_anchor[0]) >= _PACKAGE_COORD_LIMIT
                            or abs(inst_anchor[1]) >= _PACKAGE_COORD_LIMIT):
                        raise ConversionError(
                            "GDS 坐标超出 Gerber FSLAX55Y55 范围"
                            "（±99999.99999 mm）"
                        )
                    inst_polys = []
                    try:
                        _collect_package_geometry(
                            inst_cell, inst_xf, layers, inst_anchor,
                            (inst_xf[4], inst_xf[5]), inst_polys,
                            set(), 0, cancel_event, pause_event,
                            max_total_points=(
                                0 if package_safe else 2_000_000
                            ),
                        )
                    except _PackageGeometryTooLarge:
                        package_digest_cache[cache_key] = b""
                        continue
                    if inst_polys:
                        digest = _package_geometry_digest(
                            _package_geometry_key(inst_polys)
                        )
                    else:
                        digest = b""
                    package_digest_cache[cache_key] = digest
                if not digest:
                    continue
                count = counts.get(digest, 0) + 1
                counts[digest] = count
                if (digest not in registered and count >= _PACKAGE_MACRO_MIN_REUSE
                        and digest not in macro_ok):
                    if inst_polys is None:
                        inst_anchor = (
                            _round_package_units(inst_xf[4] / 10.0),
                            _round_package_units(inst_xf[5] / 10.0),
                        )
                        inst_polys = []
                        _collect_package_geometry(
                            inst_cell, inst_xf, layers, inst_anchor,
                            (inst_xf[4], inst_xf[5]), inst_polys,
                            set(), 0, cancel_event, pause_event,
                        )
                    try:
                        lines = _render_package_macro_lines(
                            0, inst_polys, macro_tolerance_um
                        )
                    except ConversionError:
                        macro_ok[digest] = False
                    else:
                        macro_ok[digest] = True
                        package_primitive_lines[digest] = lines[1:-1]
                        macro_bytes[digest] = sum(
                            len(line) + 2 for line in lines
                        )
                        macro_v23[digest] = _estimate_package_v23_bytes(
                            inst_polys
                        )
            remaining = (
                max(0, _PACKAGE_DCODE_END - package_registry.next_dcode + 1)
                if package_registry is not None else 0
            )
            eligible = []
            for digest, count in counts.items():
                if digest in registered:
                    continue
                if count < _PACKAGE_MACRO_MIN_REUSE:
                    continue
                if not macro_ok.get(digest, False):
                    continue
                if not package_safe:
                    # Balanced mode: skip a compound macro that is clearly
                    # larger than the V23 C-flash/G36 path it replaces.
                    if (count * macro_v23.get(digest, 0)
                            <= macro_bytes.get(digest, 0) + count * 24):
                        continue
                eligible.append((count, digest))
            eligible.sort(reverse=True)
            selected = {digest for _count, digest in eligible[:remaining]}
            package_macro_digests = registered | selected
            for _digest in list(package_primitive_lines):
                if _digest not in package_macro_digests:
                    del package_primitive_lines[_digest]
            log(
                f"封装复用预扫描：{scanned:,} 个实例 · "
                f"{len(counts):,} 种封装几何 · "
                f"{len(selected):,} 种新宏 / "
                f"{len(registered):,} 种已注册 · "
                f"剩余 D 码 {remaining:,}"
            )
            # Release the potentially large pre-scan dictionaries before
            # emission starts; only package_macro_digests is needed later.
            del counts, macro_ok, macro_bytes, macro_v23
            del eligible, selected, registered
        except BaseException:
            if not keep_library:
                clear_library_cache()
            raise

    package_region_protected = False
    flattened_package_mode = False
    protect_flag_pos = None
    try:
        with open(tmp, "w", encoding="ascii", buffering=1 << 20) as f:
            safe_name = _safe_comment_name(os.path.basename(input_path))
            f.write(f"G04 GerberSlim GDS/OAS conversion of {safe_name}*\n")
            f.write("%FSLAX46Y46*%\n%MOMM*%\n%LPD*%\n")
            # A placeholder aperture keeps strict CAM readers happy; region
            # fill does not use it.  D10 is therefore reserved and generated
            # apertures start above it.
            f.write("%ADD10C,0.001*%\nG54D10*\nG75*\nG01*\n")
            if package_mode and package_safe:
                protect_flag_pos = f.tell()
                f.write(_PACKAGE_PROTECT_FLAG_0 + "\n")
            for top in tops:
                if cancelled():
                    raise ConversionCancelled()
                walk(top, base, 0)
            flush_buffer(force=True)
            if cancelled():
                raise ConversionCancelled()
            has_package_evidence = bool(
                saw_package_cell or saw_package_border
                or saw_flattened_common or package_region_protected
            )
            needs_global_protect = package_region_protected
            flat_evidence = saw_package_border or saw_flattened_common
            if package_mode:
                if not package_safe:
                    # Balanced/macro-safe mode: keep V23 C-flash compression.
                    # Only record evidence so re-compression also disables
                    # per-shape macros.
                    if package_count == 0 and flat_evidence:
                        flattened_package_mode = True
                elif protect_flag_pos is not None:
                    if package_count == 0 and flat_evidence:
                        # Strict flattened RealData-style safety.
                        flattened_package_mode = True
                        needs_global_protect = True
                    elif saw_unwrapped_geometry and flat_evidence:
                        # Strict mixed hierarchy + flattened members.
                        flattened_package_mode = True
                        needs_global_protect = True
                    if needs_global_protect:
                        package_region_protected = True
                        f.seek(protect_flag_pos)
                        f.write(_PACKAGE_PROTECT_FLAG_1 + "\n")
                        f.seek(0, os.SEEK_END)
            if ((saw_package_cell and (package_mode or macro_safe))
                    or package_region_protected):
                # Flattened border-only drawings intentionally keep the
                # exact V23 stream (macro_safe is inactive there), so do not
                # perturb chunk planning with an extra comment.
                f.write(_PACKAGE_EVIDENCE_FLAG_1 + "\n")
            f.write("M02*\n")
        if cancelled():
            raise ConversionCancelled()
        if total_polygons == 0:
            raise ConversionError("所选 GDS/OAS 层没有可转换的图形")
        os.replace(tmp, output_path)
    except BaseException:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass
        clear_library_cache()
        raise

    out_size = os.path.getsize(output_path)
    if not keep_library:
        clear_library_cache()
    if package_mode and package_count:
        log(
            f"封装分组：{package_count:,} 个封装实例 · "
            f"{package_macros:,} 个整包宏 Flash · "
            f"{package_normal:,} 个按 V23 普通流压缩 · "
            f"{package_regions:,} 个整包 G36 区域回退"
        )
    if package_mode and flattened_package_mode:
        if package_safe:
            log(
                "检测到未包裹的平铺图形/封装边框层 127/128/共享封装引用："
                "已启用严格整包安全模式，相关图形保持 G36 区域，"
                "不拆分逐多边形 Flash。"
            )
        else:
            log(
                "检测到平铺封装证据：默认平衡模式对无 Package_* 的图形保持 "
                "V23 C/G36 压缩；宏安全分组仅作用于 Package_* 单元格。"
            )
    elif package_mode and not package_count:
        log(
            "未发现 Package_* 封装单元：输出按普通图形处理；若源数据已平铺，"
            "机台封装计数可能无法保证。请在 RealDataAnalyse 勾选"
            "“结果自动建Cell”后重新输出 OAS。"
        )
    log(f"转换完成：{total_polygons:,} 个多边形 · {total_points:,} 点 · {out_size / 1e6:.2f} MB")
    progress({"stage": "convert", "polygons": total_polygons, "points": total_points,
              "done": True, "output_size": out_size})
    return {
        "polygons": total_polygons,
        "points": total_points,
        "skipped": skipped,
        "output_size": out_size,
        "top_cell": tops[0].name if len(tops) == 1 else f"{tops[0].name}+{len(tops) - 1}",
        "package_count": package_count,
        "package_macros": package_macros,
        "package_regions": package_regions,
        "package_normal": package_normal,
        "package_dcodes": (
            package_registry.used_dcodes() if package_registry is not None else []
        ),
        "package_region_protected": package_region_protected,
        "flattened_package_mode": flattened_package_mode,
        "package_evidence": bool(
            saw_package_cell or saw_package_border
            or saw_flattened_common or package_region_protected
        ),
        "package_cells": bool(saw_package_cell or package_region_protected),
    }


def list_layers(
    input_path: str, cancel_event=None
) -> list[tuple[int, int]]:
    """Return ``[(layer, shape_count), ...]`` across all cells without flattening.

    Used by the GUI to build the per-layer conversion table.  Counts are raw
    shape definitions in the library (not multiplied by hierarchy instances),
    which is sufficient to identify the available layers without an expensive
    recursive expansion.  ``cancel_event`` lets a superseded/closing GUI scan
    stop iterating as soon as possible.
    """
    lib = _load_library(input_path, cancel_event)
    counts: dict[int, int] = {}
    checked = 0
    for cell in lib.cells:
        if cancel_event is not None and cancel_event.is_set():
            raise ConversionCancelled()
        for poly in getattr(cell, "polygons", ()):
            checked += 1
            if (cancel_event is not None and checked & 0xFFF == 0
                    and cancel_event.is_set()):
                raise ConversionCancelled()
            counts[int(poly.layer)] = counts.get(int(poly.layer), 0) + 1
        for path in getattr(cell, "paths", ()):
            checked += 1
            if (cancel_event is not None and checked & 0xFFF == 0
                    and cancel_event.is_set()):
                raise ConversionCancelled()
            layer_list = getattr(path, "layers", None)
            if layer_list:
                for layer in set(int(x) for x in layer_list):
                    counts[layer] = counts.get(layer, 0) + 1
            else:
                layer = int(getattr(path, "layer", 0))
                counts[layer] = counts.get(layer, 0) + 1
    if cancel_event is not None and cancel_event.is_set():
        raise ConversionCancelled()
    if not counts:
        raise ConversionError("GDS/OASIS 中没有可转换的图形层")
    return sorted(counts.items())
