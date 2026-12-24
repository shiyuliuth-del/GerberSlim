"""Target Gerber format rewriter and profile validators.

The compression engine first emits an optimized intermediate Gerber file.
This module stream-rewrites that intermediate file into the exact requested
output profile (custom RS-274X, Gerber X1/X2/X3): fixed coordinate grid,
canonical headers, syntax, aperture table ordering, encoding and line endings.
"""
from __future__ import annotations

import math
import mmap
import os
import re
import tempfile
import time
from dataclasses import dataclass, field
from typing import Optional

from .gerber_io import parse_statement
from .model import GraphicsState
from .profiles import (
    CUSTOM,
    PROFILES,
    X1,
    X2,
    X3,
    OutputProfile,
    get_profile,
)
from .validation import GerberValidation, _PagedReader


_FAST_COORD_RE = re.compile(
    rb"^(?:G0?([123]))?"
    rb"(?:X([+-]?\d+))?(?:Y([+-]?\d+))?"
    rb"(?:I([+-]?\d+))?(?:J([+-]?\d+))?"
    rb"(?:D0?([123]))?\*$"
)


def _fast_coord_parse(raw: bytes, state: GraphicsState):
    """Fast parse of absolute leading-zero coordinate statements."""
    fmt = state.format
    if not (fmt.seen and fmt.zero == "L" and fmt.notation == "A"):
        return None
    m = _FAST_COORD_RE.match(raw)
    if m is None:
        return None
    g_s, x_s, y_s, i_s, j_s, d_s = m.groups()
    if g_s is None and x_s is None and y_s is None and i_s is None and j_s is None and d_s is None:
        return None
    return (
        int(g_s) if g_s is not None else None,
        int(x_s) if x_s is not None else None,
        int(y_s) if y_s is not None else None,
        int(i_s) if i_s is not None else None,
        int(j_s) if j_s is not None else None,
        int(d_s) if d_s is not None else None,
    )


class _FastLineReader:
    """In-memory statement reader for small/medium outputs (fast path).

    Statements are delimited by '*' (or by matching '%' for extended blocks),
    not by newlines: multiple Gerber statements may share one physical line.
    """

    _WS = b" \t\r\n"

    def __init__(self, path: str, max_bytes: int = 48 << 20):
        self._data = None
        self._pos = 0
        self._n = 0
        self._fallback = None
        try:
            size = os.path.getsize(path)
        except OSError:
            size = max_bytes + 1
        if size <= max_bytes:
            with open(path, "rb") as f:
                self._data = f.read()
            self._n = len(self._data)
        else:
            self._fallback = _PagedReader(path)

    @property
    def pos(self) -> int:
        if self._fallback is not None:
            return self._fallback.pos
        return self._pos

    def take_region_block(self):
        if self._fallback is not None:
            return self._fallback.take_region_block()
        data = self._data
        if data is None:
            return None
        start = self._pos
        p = start
        ws = self._WS
        while True:
            p = data.find(b"G37*", p)
            if p < 0:
                return None
            q = p - 1
            while q >= start and data[q] in ws:
                q -= 1
            if q < start or data[q] in (0x2a, 0x25):
                end = p + 4
                raw = data[start:end]
                self._pos = end
                return raw
            p += 4

    def next_statement(self):
        if self._fallback is not None:
            return self._fallback.next_statement()
        data = self._data
        n = self._n
        pos = self._pos
        while pos < n and data[pos] in self._WS:
            pos += 1
        if pos >= n:
            self._pos = n
            return None
        if data[pos] == 0x25:  # '%' extended block
            close = data.find(b"%", pos + 1)
            if close < 0:
                end = n
            else:
                end = close + 1
        else:
            star = data.find(b"*", pos)
            if star < 0:
                end = n
            else:
                end = star + 1
        raw = data[pos:end]
        self._pos = end
        return pos, raw

    def close(self):
        if self._fallback is not None:
            self._fallback.close()
        self._data = None


_FAST_REGION_LINE_RE = re.compile(
    rb"^(?:G0?([123]))?(?:X(-?\d+))?(?:Y(-?\d+))?"
    rb"(?:I(-?\d+))?(?:J(-?\d+))?D0?([123])\*$"
)
_FAST_REGION_START_RE = re.compile(rb"^(?:G01)?X(-?\d+)Y(-?\d+)D02\*$")

# Exact canonical custom-RS-274X region grammar emitted by the identity fast
# path.  Already-canonical inputs (P26-style FSLAX55 MOMM files) can be
# validated in one C-level match and copied raw when they are not candidates
# for arc macroization.
_CANON_COORD = rb"(?:0|-?[1-9]\d{0,9})"
_CANON_IJ = rb"(?:0|-?[1-9]\d{0,10})"
_CANON_XY = rb"X" + _CANON_COORD + rb"Y" + _CANON_COORD
_CANON_BARE = _CANON_XY + rb"D01\*\r\n"
_CANON_G01LINE = rb"G01" + _CANON_XY + rb"D01\*\r\n"
_CANON_ARCLINE = (
    rb"G0[23]" + _CANON_XY + rb"I" + _CANON_IJ + rb"J" + _CANON_IJ
    + rb"D01\*\r\n"
)
_CANON_HEADER = rb"G01" + _CANON_XY + rb"D02\*\r\n"
_CANON_REGION_RE = re.compile(
    rb"G36\*\r\n" + _CANON_HEADER
    + rb"(?:" + _CANON_BARE + rb")*"
    + rb"(?:(?:" + _CANON_ARCLINE + rb")+"
    + rb"(?:" + _CANON_G01LINE + rb"(?:" + _CANON_BARE + rb")*)?)*"
    + rb"G37\*\r\n"
)
_CANON_HEADER_MATCH_RE = re.compile(
    rb"^G36\*\r\nG01X(-?\d+)Y(-?\d+)D02\*\r\n"
)
_CANON_LINE_FINDALL_RE = re.compile(
    rb"(G0([23]))?X(-?\d+)Y(-?\d+)(?:I(-?\d+)J(-?\d+))?D01\*\r\n"
)


_CANON_HEADER_STRICT_RE = re.compile(
    rb"^G36\*\r\nG01X(" + _CANON_COORD + rb")Y(" + _CANON_COORD
    + rb")D02\*\r\n"
)
_CANON_SCAN_LINE_RE = re.compile(
    rb"(?:(G0[23])|(G01))?X(" + _CANON_COORD + rb")Y(" + _CANON_COORD
    + rb")(?:I(" + _CANON_IJ + rb")J(" + _CANON_IJ + rb"))?D01\*\r\n"
)


def _parse_canonical_region_block(block: bytes, need_sig: bool = True):
    """Single-pass validator/parser for canonical CRLF custom regions.

    Returns (start_x, start_y, final_mode, sig_bytes_or_None, has_arc) when
    the block exactly matches the formatter's canonical grammar and passes
    closure/zero-length/arc-radius checks; otherwise None.  This is the
    quality-preserving replacement for fullmatch + findall + Python reloops.
    """
    hm = _CANON_HEADER_STRICT_RE.match(block)
    if hm is None or not block.endswith(b"G37*\r\n"):
        return None
    start_x = int(hm.group(1))
    start_y = int(hm.group(2))
    cur_x, cur_y = start_x, start_y
    mode = 1
    sig = bytearray() if need_sig else None
    has_arc = False
    seg_count = 0
    pos = hm.end()
    body_end = len(block) - 6
    if pos > body_end:
        return None
    for m in _CANON_SCAN_LINE_RE.finditer(block, pos, body_end):
        if m.start() != pos:
            return None
        garc, g01, xs, ys, is_, js = m.groups()
        if garc is not None:
            if not is_ or not js:
                return None
            nx, ny = int(xs), int(ys)
            io, jo = int(is_), int(js)
            if io == 0 and jo == 0:
                return None
            r1sq = io * io + jo * jo
            dx = nx - (cur_x + io)
            dy = ny - (cur_y + jo)
            r2sq = dx * dx + dy * dy
            rd = r1sq - r2sq
            rmin = r1sq if r1sq < r2sq else r2sq
            if rd * rd > 36 * rmin:
                if abs(math.sqrt(r1sq) - math.sqrt(r2sq)) > 3.0 + 1e-9:
                    return None
            mode = 2 if garc == b"G02" else 3
            if sig is not None:
                sig.append(mode)
            has_arc = True
            seg_count += 1
        else:
            if is_ or js:
                return None  # I/J are illegal on straight segments
            nx, ny = int(xs), int(ys)
            if g01 is not None:
                if mode == 1:
                    return None  # formatter omits redundant G01
            elif mode != 1:
                return None  # straight after arc must be explicit G01
            if nx == cur_x and ny == cur_y:
                return None
            mode = 1
            if sig is not None:
                sig.append(0)
            seg_count += 1
        cur_x, cur_y = nx, ny
        pos = m.end()
    if (pos != body_end or seg_count == 0
            or cur_x != start_x or cur_y != start_y):
        return None
    if sig is not None and not has_arc:
        return None
    return (start_x, start_y, mode, bytes(sig) if sig is not None else None,
            has_arc)


def _split_region_statements(block: bytes) -> list[bytes]:
    """Split a raw region body into Gerber statement byte strings."""
    out: list[bytes] = []
    i = 0
    n = len(block)
    ws = b" \t\r\n"
    while i < n:
        while i < n and block[i] in ws:
            i += 1
        if i >= n:
            break
        if block[i] == 0x25:
            close = block.find(b"%", i + 1)
            end = n if close < 0 else close + 1
        else:
            star = block.find(b"*", i)
            end = n if star < 0 else star + 1
        out.append(block[i:end])
        i = end
    return out


class _ArcTemplate:
    __slots__ = (
        "sig", "qpts", "qsegs", "max_radius", "angle_step", "disabled"
    )

    def __init__(self, sig, qpts, qsegs, max_radius, angle_step):
        self.sig = sig
        self.qpts = qpts
        self.qsegs = qsegs
        self.max_radius = max_radius
        self.angle_step = angle_step
        self.disabled = False


class _SimpleBucket:
    __slots__ = ("key", "anchor", "nverts", "dcode", "pending", "disabled", "need")

    def __init__(self, key, anchor, nverts):
        self.key = key
        self.anchor = anchor
        self.nverts = nverts
        self.dcode = 0
        self.pending: list = []
        self.disabled = False
        self.need = 2 if nverts <= 8 else 3


class _ArcBucket:
    __slots__ = ("template", "angle", "dcode", "pending", "disabled", "need")

    def __init__(self, template, angle):
        self.template = template
        self.angle = angle
        self.dcode = 0
        self.pending: list = []
        self.disabled = False
        self.need = 3


class TargetFormatError(ValueError):
    pass


@dataclass(frozen=True)
class TargetValidation:
    version: str
    compatibility: str
    spec_revision: str
    statements: int = 0
    regions: int = 0

    def display(self) -> str:
        return f"{self.version}（{self.compatibility}，{self.spec_revision} 校验通过）"


def _sanitize_layer_name(name: str) -> str:
    name = name.strip()
    out = []
    for ch in name:
        if ch in "*%\r\n" or ord(ch) < 32:
            out.append("_")
        else:
            try:
                ch.encode("gbk")
                out.append(ch)
            except UnicodeEncodeError:
                out.append("_")
    return "".join(out) or "FL1"


def _fmt_target_int(v: int) -> str:
    return str(int(v))


def _fmt_ad_custom(mm: float) -> str:
    if abs(mm) < 0.5e-9:
        return "0.000000"
    s = f"{mm:.6f}"
    if s == "0.000000" or s == "-0.000000":
        return "0.000000"
    if 0.0 < mm < 1.0 and s.startswith("0."):
        return s[1:]
    return s


def _fmt_mm6(mm: float) -> str:
    if abs(mm) < 0.5e-9:
        return "0"
    s = f"{mm:.6f}".rstrip("0").rstrip(".")
    return s if s and s != "-0" else "0"


def _fmt_am_coord(mm: float) -> str:
    if abs(mm) < 5e-7:
        return "0.000000"
    s = f"{mm:.6f}"
    if s == "-0.000000":
        return "0.000000"
    return s


@dataclass
class ApertureInfo:
    number: int
    kind: str  # C, R, O, P, macro, block
    params: tuple = ()
    macro_name: str = ""
    macro_primitives: list = field(default_factory=list)
    source_kind: str = ""
    source_params: tuple = ()
    raw_extra: bytes = b""
    attrs: tuple[str, ...] = ()


@dataclass
class MacroDef:
    name: str
    primitives: list  # list of list[(x_mm, y_mm)] closed polygons


def _parse_macro_primitive4(tokens: bytes, unit_mm: float) -> list[tuple[float, float]]:
    fields = [f.strip() for f in tokens.split(b",")]
    try:
        code = int(fields[0])
        exposure = int(fields[1])
        n = int(fields[2])
    except Exception as exc:
        raise TargetFormatError(f"非法 %AM 宏图元: {tokens[:80]!r}") from exc
    if code != 4:
        raise TargetFormatError(
            f"自定义RS-274X 仅允许 Primitive 4 轮廓宏，遇到图元码 {code}"
        )
    if exposure != 1:
        raise TargetFormatError("自定义RS-274X 宏仅允许曝光标志 1")
    if n < 3 or n > 5000:
        raise TargetFormatError(f"宏轮廓段数超出 3..5000: {n}")
    expected = 2 * n + 6
    if len(fields) != expected:
        raise TargetFormatError(
            f"宏 Primitive 4 字段数 {len(fields)} != 2*N+6 ({expected})"
        )
    try:
        nums = [float(x) for x in fields[3:-1]]
        rot = float(fields[-1])
    except ValueError as exc:
        raise TargetFormatError(f"宏坐标不是数值: {tokens[:80]!r}") from exc
    if len(nums) != 2 * (n + 1):
        raise TargetFormatError("宏轮廓坐标数量不正确")
    if not math.isfinite(rot):
        raise TargetFormatError("宏旋转角不是有限数值")
    pts = []
    for i in range(0, len(nums), 2):
        x = nums[i] * unit_mm
        y = nums[i + 1] * unit_mm
        pts.append((x, y))
    if abs(rot) > 1e-12:
        rad = math.radians(rot)
        ca, sa = math.cos(rad), math.sin(rad)
        pts = [(x * ca - y * sa, x * sa + y * ca) for x, y in pts]
    if pts and pts[0] != pts[-1]:
        pts.append(pts[0])
    if len(pts) - 1 != n:
        # Closing point was added/recounted: Primitive 4 expects N segments.
        n = len(pts) - 1
    if not (3 <= n <= 5000):
        raise TargetFormatError(f"宏闭合后段数非法: {n}")
    return [(round(x, 9), round(y, 9)) for x, y in pts]


def _parse_macro_block(raw: bytes, unit_mm: float) -> MacroDef:
    s = raw.strip()
    if s.startswith(b"%"):
        s = s[1:]
    if s.endswith(b"%"):
        s = s[:-1]
    star = s.find(b"*")
    if star < 0:
        raise TargetFormatError("AM 宏缺少首行星号")
    header = s[:star].strip()
    if not header.upper().startswith(b"AM"):
        raise TargetFormatError("AM 宏头非法")
    try:
        name = header[2:].decode("ascii")
    except UnicodeDecodeError as exc:
        raise TargetFormatError("AM 宏名称必须为 ASCII") from exc
    if not name:
        raise TargetFormatError("AM 宏缺少名称")
    body = s[star + 1:]
    primitives = []
    for token in body.split(b"*"):
        token = token.strip()
        if not token:
            continue
        # Primitive 0 is a macro comment line; ignore it.
        first = token.split(b",", 1)[0].strip()
        if first == b"0":
            continue
        primitives.append(_parse_macro_primitive4(token, unit_mm))
    if not primitives:
        raise TargetFormatError(f"AM 宏 {name} 没有图元")
    return MacroDef(name, primitives)


def _render_macro_lines_custom(name: str, primitives: list) -> list[str]:
    lines = [f"%AM{name}*"]
    for pts in primitives:
        # Format first, then enforce string-exact closure and remove
        # consecutive duplicates that collapse after 6-decimal rounding.
        pairs = []
        for x, y in pts:
            pair = (_fmt_am_coord(x), _fmt_am_coord(y))
            if not pairs or pair != pairs[-1]:
                pairs.append(pair)
        if len(pairs) >= 2 and pairs[0] == pairs[-1]:
            pairs = pairs[:-1]
        if not pairs:
            continue
        pairs.append(pairs[0])  # string-exact closure
        n = len(pairs) - 1
        if n < 3:
            raise TargetFormatError(f"宏 {name} 轮廓在格式化后退化")
        if n > 5000:
            raise TargetFormatError(f"宏 {name} 轮廓段数超过 5000")
        parts = []
        for x_s, y_s in pairs:
            parts.append(x_s)
            parts.append(y_s)
        lines.append(f"4,1,{n}," + ",".join(parts) + ",0*")
    if len(lines) <= 1:
        raise TargetFormatError(f"宏 {name} 没有有效轮廓")
    lines.append("%")
    return lines

def _render_macro_lines_modern(name: str, primitives: list) -> list[str]:
    lines = [f"%AM{name}*"]
    for pts in primitives:
        if pts[0] != pts[-1]:
            pts = list(pts) + [pts[0]]
        n = len(pts) - 1
        parts = []
        for x, y in pts:
            parts.append(_fmt_am_coord(x))
            parts.append(_fmt_am_coord(y))
        lines.append(f"4,1,{n}," + ",".join(parts) + ",0*")
    lines.append("%")
    return lines


@dataclass
class CustomDefinitionSet:
    macros_lines: list[list[str]]
    table_lines: list[str]
    defs: dict[int, ApertureInfo]
    placeholder_d: int
    aliases: dict[int, int] = field(default_factory=dict)


_EXT_BLOCK_RE = re.compile(rb"(?s)%.*?%")
_ADD_RE = re.compile(rb"^ADD(\d+)([A-Za-z_$.][A-Za-z0-9_$.]*)(?:,(.*))?$", re.I)


def _iter_extended_blocks(data):
    """Yield %...% blocks whose opening % starts a Gerber statement.

    A literal '%' inside a G04 comment (for example ``G04 50% done*``) is
    not a command delimiter; the previous regex paired it with the next
    real extended block and corrupted header definition scanning.  Checking
    the preceding non-whitespace byte (start of file, '*' or previous '%')
    mirrors the statement reader and is also faster on multi-hundred-MB
    intermediate files because bytes.find runs at C speed.
    """
    pos = 0
    last_close = -1
    ws = b" \t\r\n"
    while True:
        start = data.find(b"%", pos)
        if start < 0:
            return
        q = start - 1
        while q >= 0 and data[q] in ws:
            q -= 1
        boundary_ok = (
            q < 0 or data[q] == 0x2a
            or (data[q] == 0x25 and q == last_close)
            or (start == 3 and data[:3] == b"\xef\xbb\xbf")
        )
        if not boundary_ok:
            pos = start + 1
            continue
        end = data.find(b"%", start + 1)
        if end < 0:
            return
        yield bytes(data[start:end + 1])
        last_close = end
        pos = end + 1


def _split_params(raw: bytes) -> list[float]:
    try:
        return [float(x) for x in re.split(r"[Xx]", raw.decode("ascii")) if x != ""]
    except Exception as exc:
        raise TargetFormatError(f"非法光圈参数: {raw[:80]!r}") from exc


def _obround_macro_points(w_mm: float, h_mm: float, chord_mm: float) -> Optional[list[tuple[float, float]]]:
    """Flatten an obround aperture into a closed CCW polygon in mm."""
    if w_mm <= 0 or h_mm <= 0:
        return None
    if w_mm >= h_mm:
        r = h_mm * 0.5
        half = max(0.0, (w_mm - h_mm) * 0.5)
        cx_l, cx_r = -half, half
        cy_l = cy_r = 0.0
        horizontal = True
    else:
        r = w_mm * 0.5
        half = max(0.0, (h_mm - w_mm) * 0.5)
        cy_l, cy_r = -half, half
        cx_l = cx_r = 0.0
        horizontal = False
    if chord_mm <= 0:
        return None
    c = 1.0 - chord_mm / r
    if c <= -1.0:
        max_step = math.pi
    elif c >= 1.0:
        return None
    else:
        max_step = 2.0 * math.acos(c)
    if max_step <= 1e-7:
        return None
    steps = max(1, int(math.ceil(math.pi / max_step)))
    if steps > 512:
        return None
    pts: list[tuple[float, float]] = []
    if horizontal:
        pts.append((cx_l, -r))
        pts.append((cx_r, -r))
        # right cap from -pi/2 to +pi/2
        for k in range(1, steps):
            a = -math.pi / 2 + math.pi * k / steps
            pts.append((cx_r + r * math.cos(a), r * math.sin(a)))
        pts.append((cx_r, r))
        pts.append((cx_l, r))
        # left cap from +pi/2 to +3pi/2
        for k in range(1, steps):
            a = math.pi / 2 + math.pi * k / steps
            pts.append((cx_l + r * math.cos(a), r * math.sin(a)))
        pts.append((cx_l, -r))
    else:
        # left straight side bottom->top
        pts.append((-r, cy_l))
        pts.append((-r, cy_r))
        # top cap from pi to 0 (clockwise via +pi/2)
        for k in range(1, steps):
            a = math.pi - math.pi * k / steps
            pts.append((r * math.cos(a), cy_r + r * math.sin(a)))
        pts.append((r, cy_r))
        pts.append((r, cy_l))
        # bottom cap from 0 to -pi (clockwise via -pi/2)
        for k in range(1, steps):
            a = -math.pi * k / steps
            pts.append((r * math.cos(a), cy_l + r * math.sin(a)))
        pts.append((-r, cy_l))
    # collapse consecutive duplicates
    cleaned: list[tuple[float, float]] = []
    for pt in pts:
        if not cleaned or pt != cleaned[-1]:
            cleaned.append(pt)
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1]:
        cleaned.pop()
    return cleaned if len(cleaned) >= 3 else None


def _macro_polygon_from_aperture(info: ApertureInfo, tolerance_um: float):
    """Return (macro_name, primitives) for R/P/O, or None if unsupported."""
    kind = info.kind
    params = info.params
    if kind == "R":
        if len(params) < 2:
            return None
        w, h = float(params[0]), float(params[1])
        if w <= 0 or h <= 0:
            return None
        hw, hh = w * 0.5, h * 0.5
        pts = [(-hw, -hh), (hw, -hh), (hw, hh), (-hw, hh)]
    elif kind == "P":
        if len(params) < 3:
            return None
        diam, n_f, rot = float(params[0]), float(params[1]), float(params[2])
        n = int(round(n_f))
        if not (3 <= n <= 12) or diam <= 0:
            return None
        r = diam * 0.5
        rad = math.radians(rot)
        pts = [
            (r * math.cos(rad + 2 * math.pi * i / n),
             r * math.sin(rad + 2 * math.pi * i / n))
            for i in range(n)
        ]
    elif kind == "O":
        if len(params) < 2 or tolerance_um <= 0:
            return None
        # Use a conservative quarter of the user tolerance for chord sagitta;
        # 6-decimal macro rounding adds <0.001 µm.
        chord_mm = max(1e-6, tolerance_um * 1e-3 * 0.25)
        pts = _obround_macro_points(float(params[0]), float(params[1]), chord_mm)
        if pts is None:
            return None
    else:
        return None
    return f"MACRO{info.number}", [pts]


def _scan_definitions(
    path: str,
    profile: OutputProfile,
    cancel_event=None,
    tolerance_um: float = 0.5,
    macro_safe: bool = False,
) -> CustomDefinitionSet:
    """Scan only extended blocks for macro/aperture definitions (fast)."""
    unit_mm = 1.0
    macros: dict[str, MacroDef] = {}
    defs_order: list[ApertureInfo] = []
    defs_by_num: dict[int, ApertureInfo] = {}
    with open(path, "rb") as f:
        size = os.path.getsize(path)
        if size <= 0:
            raise TargetFormatError("中间 Gerber 为空")
        data = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
        try:
            protect_flashes = False
            if not macro_safe:
                protect_flashes = (
                    data.find(b"GERBERSLIM PACKAGE PROTECT 1") >= 0
                    or data.find(b"GERBERSLIM PACKAGE REGION BEGIN") >= 0
                )
            for raw_block in _iter_extended_blocks(data):
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError()
                raw = raw_block.strip()
                if not raw.startswith(b"%") or not raw.endswith(b"%"):
                    continue
                inner = raw[1:-1]
                if inner.lstrip().upper().startswith(b"AM"):
                    md = _parse_macro_block(raw, unit_mm)
                    old_md = macros.get(md.name)
                    if old_md is not None and old_md.primitives != md.primitives:
                        raise TargetFormatError(
                            f"宏 {md.name} 被重复定义为不同轮廓，无法安全转换"
                        )
                    macros[md.name] = md
                    # Import unit state is normally defined before AM; if MO
                    # appears in the same block it is handled below.
                    continue
                for cmd in inner.split(b"*"):
                    cmd = cmd.strip()
                    if not cmd:
                        continue
                    up = cmd.upper()
                    if up.startswith(b"MO"):
                        if b"MM" in up[:4]:
                            unit_mm = 1.0
                        elif b"IN" in up[:4]:
                            unit_mm = 25.4
                    elif up.startswith(b"ADD"):
                        am = _ADD_RE.match(cmd)
                        if not am:
                            raise TargetFormatError(f"非法光圈定义: {cmd[:80]!r}")
                        num = int(am.group(1))
                        kind_txt = am.group(2).decode("ascii")
                        params_txt = am.group(3) or b""
                        ku = kind_txt.upper()
                        if ku in ("C", "R", "O", "P"):
                            vals = _split_params(params_txt)
                            expected_n = {"C": 1, "R": 2, "O": 2, "P": 2}[ku]
                            if len(vals) < expected_n:
                                raise TargetFormatError(f"{ku} 光圈缺少参数")
                            max_n = 3 if ku == "P" else expected_n
                            if len(vals) > max_n:
                                raise TargetFormatError(
                                    f"自定义RS-274X 不支持带孔/多余参数的 {ku} 光圈"
                                )
                            if ku == "C":
                                diam_mm = vals[0] * unit_mm
                                # Values that serialize as 0.000000 must use
                                # the single placeholder slot, not create a
                                # duplicate zero-diameter aperture.
                                if f"{diam_mm:.6f}" == "0.000000":
                                    diam_mm = 0.0
                                vals_mm = (diam_mm,)
                            elif ku in ("R", "O"):
                                vals_mm = (vals[0] * unit_mm, vals[1] * unit_mm)
                            else:
                                # P accepts the standard 2-parameter form with
                                # an implicit rotation of zero, or 3 explicit
                                # parameters.
                                vals_mm = (
                                    vals[0] * unit_mm,
                                    vals[1],
                                    vals[2] if len(vals) == 3 else 0.0,
                                )
                            info = ApertureInfo(num, ku, vals_mm)
                        else:
                            # Macro aperture reference; case-insensitive lookup.
                            md = macros.get(kind_txt)
                            if md is None:
                                for mk, mv in macros.items():
                                    if mk.upper() == kind_txt.upper():
                                        md = mv
                                        break
                            if md is None:
                                raise TargetFormatError(
                                    f"光圈 D{num} 引用了未定义的宏 {kind_txt}"
                                )
                            info = ApertureInfo(
                                num, "macro", (), macro_name=md.name,
                                macro_primitives=md.primitives,
                            )
                        if num in defs_by_num:
                            old_info = defs_by_num[num]
                            if (old_info.kind == info.kind
                                    and old_info.params == info.params
                                    and old_info.macro_name.upper() == info.macro_name.upper()
                                    and old_info.macro_primitives == info.macro_primitives):
                                continue
                            raise TargetFormatError(
                                f"光圈 D{num} 被重复定义为不同参数，无法安全转换为"
                                "单一光圈表；请先合并/重命名重复光圈"
                            )
                        defs_order.append(info)
                        defs_by_num[num] = info
                # A combined block changing MO before AM is rare; rescan MO
                # commands if AM was in a combined block is not needed.
        finally:
            data.close()

    if profile.id != CUSTOM.id:
        return CustomDefinitionSet([], [], defs_by_num, 0)

    # Cross-chunk generated apertures reuse unique D-code blocks per chunk;
    # collapse apertures with identical geometry to one canonical D code so
    # the final custom header/table stays compact and independent of chunk
    # count.  Flash selections are remapped through ``aliases``.
    def _aperture_sig(info: ApertureInfo):
        kind = info.kind
        if kind == "C":
            return ("C", _fmt_ad_custom(float(info.params[0])))
        if kind in ("R", "O"):
            return (kind, round(float(info.params[0]), 6),
                    round(float(info.params[1]), 6))
        if kind == "P":
            return ("P", round(float(info.params[0]), 6),
                    int(round(float(info.params[1]))),
                    round(float(info.params[2]), 6))
        if kind == "macro":
            prims = tuple(
                tuple((round(float(x), 6), round(float(y), 6)) for x, y in poly)
                for poly in info.macro_primitives
            )
            return ("macro", prims)
        return None

    canonical_by_sig: dict = {}
    kept_order: list[ApertureInfo] = []
    kept_defs: dict[int, ApertureInfo] = {}
    aliases: dict[int, int] = {}
    for info in defs_order:
        sig = _aperture_sig(info)
        if sig is not None and sig in canonical_by_sig:
            aliases[info.number] = canonical_by_sig[sig].number
            continue
        if sig is not None:
            canonical_by_sig[sig] = info
        kept_order.append(info)
        kept_defs[info.number] = info
    if aliases:
        # Ensure transitive remapping if duplicate source D-codes were nested.
        for key, target in list(aliases.items()):
            seen = {key}
            while target in aliases and target not in seen:
                seen.add(target)
                target = aliases[target]
            aliases[key] = target

    # Build custom macro blocks and aperture table.
    macro_lines: list[list[str]] = []
    c_lines: list[tuple[int, str]] = []
    macro_table: list[tuple[int, str]] = []
    zero_candidates: list[int] = []
    for info in kept_order:
        d = info.number
        if info.kind == "C":
            diam = info.params[0]
            if abs(diam) < 0.5e-9:
                zero_candidates.append(d)
            else:
                c_lines.append((d, f"%ADD{d}C,{_fmt_ad_custom(diam)}*%"))
        elif info.kind == "macro":
            new_name = f"MACRO{d}"
            # Duplicate macro definitions per D-code are valid and keep the
            # required MACRO<D> naming convention.
            prims = info.macro_primitives
            info.macro_name = new_name
            macro_lines.append(_render_macro_lines_custom(new_name, prims))
            macro_table.append((d, f"%ADD{d}{new_name}*%"))
        elif info.kind in ("R", "P", "O") and not protect_flashes and not macro_safe:
            converted = _macro_polygon_from_aperture(info, tolerance_um)
            if converted is not None:
                new_name, prims = converted
                try:
                    lines = _render_macro_lines_custom(new_name, prims)
                except TargetFormatError:
                    lines = None
                if lines is not None:
                    info.source_kind = info.kind
                    info.source_params = tuple(info.params)
                    info.kind = "macro"
                    info.macro_name = new_name
                    info.macro_primitives = prims
                    macro_lines.append(lines)
                    macro_table.append((d, f"%ADD{d}{new_name}*%"))
                # If rendering fails, leave original kind so _handle_flash
                # falls back to the exact G36 region conversion path.

    emitted_nums = [d for d, _line in c_lines + macro_table]
    max_num = max(emitted_nums, default=9)
    def _free_d(start: int) -> int:
        candidate = max(10, int(start))
        while candidate in kept_defs and candidate < 9999:
            candidate += 1
        if candidate > 9999:
            # Search a lower unused D code (table order still places the
            # placeholder last; this avoids invalid D10000 on huge chunked
            # files whose generated apertures span up to D9999).
            for d in range(10, 10000):
                if d not in kept_defs:
                    return d
            return 9999
        return candidate

    if zero_candidates:
        # Prefer the highest zero-diameter aperture if it is already >= others;
        # otherwise allocate a fresh higher D code so placeholder is last.
        cand = max(zero_candidates)
        if cand > max((d for d, _ in c_lines + macro_table), default=9):
            placeholder_d = cand
        else:
            placeholder_d = _free_d(max(max_num, 9) + 1)
    else:
        placeholder_d = _free_d(max(max_num, 9) + 1)
    if not c_lines and not macro_table and not zero_candidates:
        # Minimal compliant custom table: D10 mark circle + zero placeholder.
        c_lines.append((10, "%ADD10C,.600000*%"))
        placeholder_d = 11
    c_lines.sort(key=lambda x: x[0])
    macro_table.sort(key=lambda x: x[0])
    table_lines = [line for _, line in c_lines]
    table_lines += [line for _, line in macro_table]
    table_lines.append(f"%ADD{placeholder_d}C,0.000000*%")
    return CustomDefinitionSet(
        macro_lines, table_lines, kept_defs, placeholder_d, aliases
    )


def _is_x3_attribute(cmd: bytes) -> bool:
    up = cmd.upper()
    if up.startswith(b"TF.FILEFUNCTION") and b",COMPONENT" in up:
        return True
    if up.startswith(b"TA.APERFUNCTION") and b",COMPONENT" in up:
        return True
    if up.startswith(b"TO.C"):
        # X3 component object attributes (.C,.CRot,.CMfr,.CMPN,...)
        key = up[2:].split(b",", 1)[0]
        if key.startswith(b".C") and key not in (b".CN",):
            return True
    if b".APERFUNCTION,COMPONENT" in up:
        return True
    if up.startswith(b"TO") and (b".CMNT" in up or b".CR0T" in up):
        return True
    return False


def _convert_aperture_def(cmd: bytes, unit_mm: float) -> tuple[int, str, str, tuple]:
    am = _ADD_RE.match(cmd)
    if not am:
        raise TargetFormatError(f"非法光圈定义: {cmd[:80]!r}")
    num = int(am.group(1))
    kind_txt = am.group(2).decode("ascii")
    params_txt = am.group(3) or b""
    ku = kind_txt.upper()
    if ku not in ("C", "R", "O", "P"):
        return num, "macro", kind_txt, ()
    vals = _split_params(params_txt)
    if ku == "C":
        if not vals:
            raise TargetFormatError("C 光圈缺少直径")
        defn = "C," + "X".join(_fmt_mm6(v * unit_mm) for v in vals)
    elif ku in ("R", "O"):
        if len(vals) < 2:
            raise TargetFormatError(f"{ku} 光圈缺少尺寸")
        defn = f"{ku}," + "X".join(_fmt_mm6(v * unit_mm) for v in vals)
    else:
        if len(vals) < 3:
            raise TargetFormatError("P 光圈缺少参数")
        parts = [_fmt_mm6(vals[0] * unit_mm), str(int(round(vals[1]))),
                 _fmt_mm6(vals[2])]
        for v in vals[3:]:
            parts.append(_fmt_mm6(v * unit_mm))
        defn = "P," + "X".join(parts)
    return num, ku, defn, tuple(vals)


def _scan_modern_header(path: str, profile: OutputProfile, cancel_event=None) -> list[str]:
    """Collect and canonically format header macros/apertures/attributes."""
    unit_mm = 1.0
    macros_lines: list[list[str]] = []
    macro_names: dict[str, list[str]] = {}
    apertures: list[ApertureInfo] = []
    by_num: dict[int, ApertureInfo] = {}
    ta_attrs: dict[bytes, str] = {}
    file_attrs: dict[bytes, str] = {}
    generated_attr = (
        f"TF.GenerationSoftware,GerberSlim,GerberSlim,"
        f"{__import__('gerber_compressor', fromlist=['__version__']).__version__}"
    )
    with open(path, "rb") as f:
        size = os.path.getsize(path)
        if size <= 0:
            raise TargetFormatError("中间 Gerber 为空")
        data = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
        try:
            for raw_block in _iter_extended_blocks(data):
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError()
                raw = raw_block.strip()
                if not raw.startswith(b"%") or not raw.endswith(b"%"):
                    continue
                inner = raw[1:-1]
                if inner.lstrip().upper().startswith(b"AM"):
                    if abs(unit_mm - 1.0) < 1e-9:
                        text = raw.decode("utf-8", "replace")
                        text = text.replace("\r\n", "\n").replace("\r", "\n")
                        lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
                        # Extract macro name for duplicate detection.
                        head = lines[0] if lines else ""
                        if head.startswith("%"):
                            head2 = head[1:]
                        else:
                            head2 = head
                        if head2.upper().startswith("AM") and "*" in head2:
                            mname = head2[2:head2.index("*")]
                        else:
                            mname = head2[2:].split("*", 1)[0]
                        prev = macro_names.get(mname)
                        if prev is not None:
                            if prev != lines:
                                raise TargetFormatError(
                                    f"宏 {mname} 被重复定义为不同几何"
                                )
                            continue
                        macro_names[mname] = lines
                        macros_lines.append(lines)
                    else:
                        md = _parse_macro_block(raw, unit_mm)
                        lines = _render_macro_lines_modern(md.name, md.primitives)
                        prev = macro_names.get(md.name)
                        if prev is not None:
                            if prev != lines:
                                raise TargetFormatError(
                                    f"宏 {md.name} 被重复定义为不同几何"
                                )
                            continue
                        macro_names[md.name] = lines
                        macros_lines.append(lines)
                    continue
                for cmd in inner.split(b"*"):
                    cmd = cmd.strip()
                    if not cmd:
                        continue
                    up = cmd.upper()
                    if up.startswith(b"MO"):
                        if b"MM" in up[:4]:
                            unit_mm = 1.0
                        elif b"IN" in up[:4]:
                            unit_mm = 25.4
                    elif up.startswith(b"TA"):
                        if profile.allow_attributes:
                            text = cmd.decode("utf-8", "replace")
                            if profile.id == "x2" and _is_x3_attribute(cmd):
                                continue
                            key = cmd[2:].split(b",", 1)[0]
                            ta_attrs[key] = text
                    elif up.startswith(b"TD"):
                        if not profile.allow_attributes:
                            continue
                        key = cmd[2:].strip()
                        if not key:
                            ta_attrs.clear()
                        else:
                            ta_attrs.pop(key, None)
                    elif up.startswith(b"TF"):
                        if not profile.allow_attributes:
                            continue
                        key = cmd[2:].split(b",", 1)[0]
                        if key.upper() == b".MD5":
                            continue
                        if key.upper() == b".GENERATIONSOFTWARE":
                            continue
                        if profile.id == "x2" and _is_x3_attribute(cmd):
                            continue
                        text = cmd.decode("utf-8", "replace")
                        if profile.id == "x3" and ".CMnt,Fiducial" in text:
                            text = text.replace(".CMnt,Fiducial", ".CMnt,Pressfit")
                        file_attrs[key] = text
                    elif up.startswith(b"ADD"):
                        num, ku, defn, vals = _convert_aperture_def(cmd, unit_mm)
                        attrs = tuple(ta_attrs.values()) if profile.allow_attributes else ()
                        info = ApertureInfo(num, ku, vals, macro_name=defn, attrs=attrs)
                        if num in by_num:
                            old = by_num[num]
                            if (old.kind == ku and old.macro_name == defn
                                    and old.attrs == attrs):
                                continue
                            raise TargetFormatError(
                                f"光圈 D{num} 被重复定义为不同参数，违反 Gerber 规范"
                            )
                        by_num[num] = info
                        apertures.append(info)
                    elif up.startswith(b"AB"):
                        raise TargetFormatError("块光圈 (%AB) 暂不支持目标格式重写")
        finally:
            data.close()
    lines: list[str] = []
    if profile.allow_attributes:
        lines.append(f"%{generated_attr}*%")
        lines.extend(f"%{text}*%" for text in file_attrs.values())
    for block in macros_lines:
        lines.extend(block)
    for info in apertures:
        for a in info.attrs:
            lines.append(f"%{a}*%")
        lines.append(f"%ADD{info.number}{info.macro_name}*%")
        if info.attrs:
            lines.append("%TD*%")
    return lines


def _scale_params(unit_mm: float, src_dec: int, target_dec: int):
    if src_dec <= target_dec:
        mul = 10 ** (target_dec - src_dec)
        den = 1
    else:
        mul = 1
        den = 10 ** (src_dec - target_dec)
    # unit_mm is 1 (mm) or 25.4 (inch).  Keep inch as rational 254/10.
    if abs(unit_mm - 25.4) < 1e-9:
        num = 254 * mul
        den *= 10
    else:
        num = int(round(unit_mm)) * mul
    return num, den


def _rescale(v: int, num: int, den: int) -> int:
    if den == 1:
        return int(v) * num
    a = abs(int(v)) * num
    q, r = divmod(a, den)
    if r * 2 >= den:
        q += 1
    return -q if v < 0 else q


_CUSTOM_COORD_LIMIT = 10_000_000_000


def _axis_converter(num: int, den: int):
    """Return a fast int->target-grid converter with FS55 range checking."""
    g = math.gcd(int(num), int(den))
    num //= g
    den //= g
    limit = _CUSTOM_COORD_LIMIT
    if den == 1:
        if num == 1:
            def conv_identity(v: int) -> int:
                if v <= -limit or v >= limit:
                    raise TargetFormatError(
                        "坐标超出自定义RS-274X FSLAX55Y55 范围（±99999.99999 mm）"
                    )
                return v
            return conv_identity

        def conv_mul(v: int) -> int:
            o = v * num
            if o <= -limit or o >= limit:
                raise TargetFormatError(
                    "坐标超出自定义RS-274X FSLAX55Y55 范围（±99999.99999 mm）"
                )
            return o
        return conv_mul
    half = den // 2

    def conv_ratio(v: int) -> int:
        if v >= 0:
            o = (v * num + half) // den
        else:
            o = -((-v * num + half) // den)
        if o <= -limit or o >= limit:
            raise TargetFormatError(
                "坐标超出自定义RS-274X FSLAX55Y55 范围（±99999.99999 mm）"
            )
        return o
    return conv_ratio


def _parse_fs_token(fs: bytes, state: GraphicsState) -> None:
    # Let the shared extended parser update format/notation/zero suppression.
    try:
        parse_statement(b"%" + fs + b"*%", state)
    except Exception:
        pass


def _wait_if_paused(pause_event, cancel_event) -> None:
    if pause_event is None:
        return
    while pause_event.is_set():
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError()
        time.sleep(0.05)


class _CustomEmitter:
    _OUT_FLUSH_BYTES = 1 << 20

    def __init__(
        self, out_fp, defs: CustomDefinitionSet, newline: str,
        temp_dir: Optional[str] = None,
    ):
        self.out = out_fp
        self.newline = newline
        self.defs = defs
        self.current_layer: Optional[str] = None
        self.layer_header_written = False
        self.layer_has_region = False
        self.saw_glass = False
        self.buf_fp = tempfile.TemporaryFile(dir=temp_dir, buffering=1 << 20)
        self.saw_any_layer = False
        # Dark flashes are buffered per aperture so all flashes using the
        # same G54D<n> are emitted contiguously (custom spec 4.8 rule 3).
        self._flash_groups: dict[int, list[str]] = {}
        self._flash_order: list[int] = []
        self._current_ap = 0
        self._out_buf = bytearray()

    def _flush_out(self) -> None:
        if self._out_buf:
            self.out.write(self._out_buf)
            self._out_buf.clear()

    def write_raw(self, data) -> None:
        self._out_buf.extend(data)
        if len(self._out_buf) >= self._OUT_FLUSH_BYTES:
            self._flush_out()

    def write_line(self, line: str, fp=None) -> None:
        text = line + self.newline
        data = text.encode("ascii") if text.isascii() else text.encode("gbk")
        if fp is None or fp is self.out:
            self.write_raw(data)
        else:
            fp.write(data)

    def _write_layer_header(self, fp, name: str) -> None:
        self.write_line(f"%LN{name}*%", fp)
        self.write_line("%LPD*%", fp)
        if name == "玻璃MARK":
            self.saw_glass = True

    def switch_layer(self, name: str) -> None:
        name = name or "FL1"
        if self.current_layer == name:
            return
        self.flush_layer()
        self.current_layer = name
        self.layer_header_written = False
        self.layer_has_region = False
        self.saw_any_layer = True
        self._current_ap = 0
        self.buf_fp.seek(0)
        self.buf_fp.truncate(0)

    def ensure_layer(self) -> None:
        if self.current_layer is None:
            self.switch_layer("FL1")

    def select_aperture(self, d: int) -> None:
        self._current_ap = int(d)

    def emit_flash(self, x: int, y: int) -> None:
        self.ensure_layer()
        d = self._current_ap
        group = self._flash_groups.get(d)
        if group is None:
            group = []
            self._flash_groups[d] = group
            self._flash_order.append(d)
        group.append(f"X{x}Y{y}D03*")

    def ensure_region_header(self) -> None:
        self.ensure_layer()
        if not self.layer_header_written:
            self._write_layer_header(self.out, self.current_layer)
            self.layer_header_written = True
        self.layer_has_region = True

    def emit_region(self, line: str) -> None:
        self.ensure_region_header()
        self.write_line(line, self.out)

    def emit_other(self, line: str) -> None:
        self.ensure_layer()
        stripped = line.strip()
        if stripped.startswith("G54D") and stripped.endswith("*"):
            try:
                self._current_ap = int(stripped[4:-1])
            except ValueError:
                pass
            return
        if stripped.endswith("D03*"):
            d = self._current_ap
            group = self._flash_groups.get(d)
            if group is None:
                group = []
                self._flash_groups[d] = group
                self._flash_order.append(d)
            group.append(line)
            return
        # Any other non-region statement (none produced today) must keep its
        # relative order with flashes: flush buffered groups first.
        self._flush_flash_groups()
        self.write_line(line, self.buf_fp)

    def _flush_flash_groups(self) -> None:
        if not self._flash_groups:
            return
        nl = self.newline
        chunks: list[bytes] = []
        for d in self._flash_order:
            lines = [f"G54D{d}*"]
            lines.extend(self._flash_groups[d])
            text = nl.join(lines) + nl
            chunks.append(
                text.encode("ascii") if text.isascii() else text.encode("gbk")
            )
        if chunks:
            self.buf_fp.write(b"".join(chunks))
        self._flash_groups.clear()
        self._flash_order.clear()

    def _copy_buf(self, fp) -> None:
        if fp is self.out:
            self._flush_out()
        self.buf_fp.flush()
        self.buf_fp.seek(0)
        while True:
            chunk = self.buf_fp.read(8 << 20)
            if not chunk:
                break
            fp.write(chunk)
        self.buf_fp.seek(0)
        self.buf_fp.truncate(0)

    def flush_layer(self) -> None:
        if self.current_layer is None:
            return
        self._flush_flash_groups()
        if self.layer_header_written:
            self._flush_out()
            self._copy_buf(self.out)
            self._flush_out()
            self.out.flush()
        else:
            self.buf_fp.flush()
            self.buf_fp.seek(0)
            first = self.buf_fp.read(1)
            self.buf_fp.seek(0)
            if first:
                self._write_layer_header(self.out, self.current_layer)
                self._flush_out()
                self._copy_buf(self.out)
                self._flush_out()
                self.out.flush()
            else:
                self.buf_fp.seek(0)
                self.buf_fp.truncate(0)

    def finish(self) -> None:
        self.flush_layer()
        if not self.saw_glass:
            self._write_layer_header(self.out, "玻璃MARK")
        self._flush_out()
        try:
            self.out.flush()
        except Exception:
            pass
        try:
            self.buf_fp.close()
        except Exception:
            pass

def _format_aperture_modem(info: ApertureInfo, unit_mm_src: float) -> str:
    if info.kind == "C":
        return _fmt_mm6(info.params[0] * 1.0)
    if info.kind in ("R", "O"):
        return f"{_fmt_mm6(info.params[0])}X{_fmt_mm6(info.params[1])}"
    if info.kind == "P":
        return f"{_fmt_mm6(info.params[0])}X{int(round(info.params[1]))}X{_fmt_mm6(info.params[2])}"
    return ""


PAIR_RE = re.compile(
    rb"^(?:G0?([123]))?"
    rb"(?:X([+-]?(?:\d+(?:\.\d*)?|\.\d+)))?"
    rb"(?:Y([+-]?(?:\d+(?:\.\d*)?|\.\d+)))?"
    rb"(?:I([+-]?(?:\d+(?:\.\d*)?|\.\d+)))?"
    rb"(?:J([+-]?(?:\d+(?:\.\d*)?|\.\d+)))?"
    rb"(?:D0?(\d+))?\*$",
    re.I,
)

_DATA_XY_RE = re.compile(rb"^X(-?\d+)Y(-?\d+)D0?([123])\*$")


def _canonical_polygon_key(pts: list[tuple[int, int]]):
    """Translation/rotation/reversal invariant key for simple polygons.

    The polygon is normalised by rotating each traversal direction so its
    lexicographically smallest vertex is first, then translating that vertex
    to the origin.  This matches identical shapes at any flash position,
    starting corner, or winding direction.
    """
    if len(pts) < 3:
        return None
    def norm(seq):
        k = min(range(len(seq)), key=lambda i: seq[i])
        rot = list(seq[k:]) + list(seq[:k])
        x0, y0 = rot[0]
        return tuple((x - x0, y - y0) for x, y in rot)
    return min(norm(pts), norm(list(reversed(pts))))


def _polygon_is_simple(pts: list[tuple[int, int]]) -> bool:
    """Return False for self-intersecting or repeated-vertex polygons."""
    n = len(pts)
    if n < 3:
        return False
    if len(set(pts)) != n:
        return False
    if n > 32:
        # O(n log n) GEOS validity check for large GDS polygons; the pure
        # Python O(n^2) segment loop below would dominate target formatting.
        try:
            from shapely.geometry import Polygon
            poly = Polygon(pts)
            return bool(poly.is_valid and not poly.is_empty)
        except Exception:
            pass
    def orient(a, b, c):
        return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
    def on_seg(a, b, c):
        return (min(a[0], b[0]) <= c[0] <= max(a[0], b[0])
                and min(a[1], b[1]) <= c[1] <= max(a[1], b[1]))
    def intersects(a, b, c, d):
        o1 = orient(a, b, c)
        o2 = orient(a, b, d)
        o3 = orient(c, d, a)
        o4 = orient(c, d, b)
        if ((o1 > 0 and o2 < 0) or (o1 < 0 and o2 > 0)) and (
                (o3 > 0 and o4 < 0) or (o3 < 0 and o4 > 0)):
            return True
        if o1 == 0 and on_seg(a, b, c):
            return True
        if o2 == 0 and on_seg(a, b, d):
            return True
        if o3 == 0 and on_seg(c, d, a):
            return True
        if o4 == 0 and on_seg(c, d, b):
            return True
        return False
    for i in range(n):
        a, b = pts[i], pts[(i + 1) % n]
        for j in range(i + 1, n):
            if j == i or (j + 1) % n == i or (i + 1) % n == j:
                continue
            c, d = pts[j], pts[(j + 1) % n]
            if intersects(a, b, c, d):
                return False
    return True


def _count_simple_region_shapes(
    path: str, cancel_event=None, target_dec: int = 5
) -> dict:
    """Count repeated simple all-line closed G36 contours (fast prepass)."""
    counts: dict = {}
    try:
        if os.path.getsize(path) > (64 << 20):
            return counts
    except OSError:
        return counts
    reader = _FastLineReader(path)
    state = GraphicsState()
    src_notation = "A"
    cur_x = cur_y = 0
    interp = 1
    last_op = 2
    in_region = False
    regions_seen = 0
    simple_seen = 0
    points: list[tuple[int, int]] = []
    bad = False
    nstmts = 0
    try:
        while True:
            item = reader.next_statement()
            if item is None:
                break
            nstmts += 1
            if cancel_event is not None and nstmts & 0x1FFF == 0 and cancel_event.is_set():
                raise InterruptedError()
            raw = item[1].strip()
            if not raw:
                continue
            if raw.startswith(b"%"):
                # Track FS/MO/LN only; any other state doesn't affect simple regions.
                inner = raw[1:-1] if raw.endswith(b"%") else raw[1:]
                for cmd in inner.split(b"*"):
                    up = cmd.strip().upper()
                    if up.startswith((b"FS", b"MO")):
                        parse_statement(b"%" + cmd.strip() + b"*%", state)
                        src_notation = state.format.notation
                continue
            up = raw.upper()
            if up.startswith(b"G04"):
                continue
            fp = _fast_coord_parse(raw, state)
            if fp is not None:
                g, xv, yv, iv, jv, d = fp
                has_xy = xv is not None or yv is not None
                has_ij = iv is not None or jv is not None
                p = None
            else:
                p = parse_statement(raw, state)
                if p.eof or p.comment:
                    continue
                g, d = p.g, p.d
                xv, yv, iv, jv = p.x, p.y, p.i, p.j
                has_xy, has_ij = p.has_xy, p.has_ij
            if g is not None:
                if g in (1, 2, 3):
                    interp = g
                elif g == 36:
                    in_region = True
                    points = []
                    bad = False
                elif g == 37:
                    regions_seen += 1
                    if in_region and not bad and len(points) >= 4 and points[-1] == points[0]:
                        verts = points[:-1]
                        fmt = state.format
                        numx, denx = _scale_params(state.unit_mm, fmt.x_dec, target_dec)
                        numy, deny = _scale_params(state.unit_mm, fmt.y_dec, target_dec)
                        tverts = [
                            (_rescale(x, numx, denx), _rescale(y, numy, deny))
                            for x, y in verts
                        ]
                        if _polygon_is_simple(tverts):
                            key = _canonical_polygon_key(tverts)
                            if key is not None:
                                counts[key] = counts.get(key, 0) + 1
                                simple_seen += 1
                    in_region = False
                    points = []
                    bad = False
                    if regions_seen == 32 and simple_seen == 0:
                        return {}
                    if regions_seen == 256 and simple_seen * 4 < regions_seen:
                        return {}
                elif g == 74:
                    pass
                elif g == 75:
                    pass
                elif g in (70, 71):
                    state.unit_mm = 1.0 if g == 71 else 25.4
                    state.unit_name = "MM" if g == 71 else "IN"
                elif g in (90, 91):
                    src_notation = "A" if g == 90 else "I"
            if d is not None and d >= 10:
                continue
            if not (has_xy or has_ij or d in (1, 2, 3)):
                continue
            op = d if d in (1, 2, 3) else None
            if op is None and (has_xy or has_ij):
                op = last_op if last_op in (1, 2, 3) else 1
            if op == 2:
                last_op = 2
                nx = cur_x
                ny = cur_y
                if xv is not None:
                    nx = cur_x + xv if src_notation == "I" else xv
                if yv is not None:
                    ny = cur_y + yv if src_notation == "I" else yv
                cur_x, cur_y = nx, ny
                if in_region:
                    if points:
                        bad = True
                    points = [(cur_x, cur_y)]
            elif op == 1:
                last_op = 1
                nx = cur_x
                ny = cur_y
                if xv is not None:
                    nx = cur_x + xv if src_notation == "I" else xv
                if yv is not None:
                    ny = cur_y + yv if src_notation == "I" else yv
                cur_x, cur_y = nx, ny
                if in_region:
                    if interp != 1 or has_ij or len(points) > 130:
                        bad = True
                    elif not bad:
                        points.append((cur_x, cur_y))
            elif op == 3:
                last_op = 3
                if in_region:
                    bad = True
    except InterruptedError:
        raise
    except Exception:
        return {}
    finally:
        reader.close()
    return counts


class _Rewriter:
    def __init__(
        self,
        in_path: str,
        out_path: str,
        profile: OutputProfile,
        cancel_event=None,
        pause_event=None,
        log_cb=None,
        progress_cb=None,
        tolerance_um: float = 0.5,
        layer_encoding: Optional[str] = None,
        macro_safe: bool = False,
    ):
        self.in_path = in_path
        self.out_path = out_path
        self.profile = profile
        self.layer_encoding = (
            layer_encoding.lower() if isinstance(layer_encoding, str) else None
        )
        self.cancel = cancel_event
        self.pause = pause_event
        self.log = log_cb or (lambda m: None)
        self.progress_cb = progress_cb
        self._progress_total = os.path.getsize(in_path)
        self._last_progress_at = 0.0
        self._last_progress_pos = 0
        self.tolerance_um = max(0.0, float(tolerance_um))
        self.custom = profile.id == CUSTOM.id
        self.target_dec = profile.coord_decimals
        self._scale_cache: dict[tuple, tuple[int, int]] = {}
        self._scale_key = None
        self._scale_xy = None
        self._conv_xy_key = None
        self._conv_xy = None

        # Source parsing state
        self.src_state = GraphicsState()
        self.src_state.format.seen = False
        self.src_x = 0
        self.src_y = 0
        self.src_interp = 1
        self.src_quadrant = "single"
        self.src_notation = "A"
        self.src_last_op = 2
        self.src_aperture = 0
        self.src_polarity_dark = True
        self.src_region = False
        self.src_eof = False

        # Defininitions (custom prepass)
        self.defs: Optional[CustomDefinitionSet] = None
        self.custom_emitter: Optional[_CustomEmitter] = None
        self.out_fp = None
        self.out_aperture = 0
        self.out_mode = 1
        self.out_quadrant = "multi"
        self.out_x = 0
        self.out_y = 0
        self.out_point_defined = False
        self.pending_move = None
        self.graphics_started = False
        self.region_open = False
        self.region_emitted = False
        self.region_contour_started = False
        self.region_contour_start = (0, 0)
        self.region_cur_mode = 1
        self.region_point = (0, 0)
        self.region_count = 0
        self.out_layer: Optional[str] = None
        self.out_polarity_dark = True
        self.out_mirror = "N"
        self.out_rotation = 0.0
        self.out_scale = 1.0
        self.statements = 0
        self.max_abs_coord = 0
        self.modern_macro_defs: set[str] = set()
        self.seen_any_attribute = False
        self.modern_header_lines: list[str] = []
        self.macro_counts: dict = {}
        self.custom_new_macros: list[list[str]] = []
        self.custom_new_adds: list[str] = []
        self.custom_macro_map: dict = {}
        self.custom_d_counter = 9
        self._used_output_dcodes: set[int] = set()
        self._gap_dcode_cursor = 9
        self._layer_aperture_map: dict[int, int] = {}
        self._canonical_aperture_used: set[int] = set()
        self._seen_target_layers: set[str] = set()
        self.body_fp = None
        self._pushback: list[bytes] = []
        self._package_region_depth = 0
        self._package_protect_all = False
        self._macro_safe = bool(macro_safe)
        self._id_xform = False
        self._fast_region_ok = False
        # Arc-bearing repeated-region macroization state (custom identity mode).
        self._arc_templates: dict[bytes, list[_ArcTemplate]] = {}
        self._arc_buckets: dict[tuple[int, int], _ArcBucket] = {}
        self._arc_sig_disabled: set[bytes] = set()
        self._simple_buckets: dict[tuple, _SimpleBucket] = {}
        self._simple_pending_bytes = 0
        self._simple_pending_limit = 32 << 20
        self._simple_bucket_limit = 4096
        self._arc_macro_budget_ready = False
        self._arc_macro_enabled = False
        self._arc_pending_bytes = 0
        self._arc_pending_limit = 64 << 20
        self._arc_bucket_limit = 8192

    # ------------------------------------------------------------------
    # source helpers
    # ------------------------------------------------------------------
    def _check_cancel(self) -> None:
        if self.cancel is not None and self.cancel.is_set():
            raise InterruptedError()
        _wait_if_paused(self.pause, self.cancel)

    def _scale(self, axis: str):
        fmt = self.src_state.format
        dec = fmt.x_dec if axis == "x" else fmt.y_dec
        key = (round(float(self.src_state.unit_mm), 9), dec, axis == "y")
        cached = self._scale_cache.get(key)
        if cached is None:
            cached = _scale_params(self.src_state.unit_mm, dec, self.target_dec)
            if len(self._scale_cache) < 32:
                self._scale_cache[key] = cached
        return cached

    def _invalidate_scale(self) -> None:
        self._scale_key = None
        self._scale_xy = None
        f = self.src_state.format
        self._fast_region_ok = bool(
            self.custom and self.src_quadrant == "multi"
            and f.seen and f.zero == "L"
            and f.notation == "A" and f.compatible()
            and self.src_state.unit_mm > 0
        )
        self._id_xform = bool(
            self.custom and self.src_state.unit_mm == 1.0
            and f.zero == "L" and f.notation == "A"
            and f.x_dec == 5 and f.y_dec == 5
        )
        self._arc_macro_enabled = bool(
            self._fast_region_ok and self.tolerance_um > 0
        )

    def _to_target(self, v: int, axis: str) -> int:
        fmt = self.src_state.format
        key = (self.src_state.unit_mm, fmt.x_dec, fmt.y_dec)
        if key != self._scale_key:
            self._scale_key = key
            self._scale_xy = (
                _scale_params(self.src_state.unit_mm, fmt.x_dec, self.target_dec),
                _scale_params(self.src_state.unit_mm, fmt.y_dec, self.target_dec),
            )
        num, den = self._scale_xy[0 if axis == "x" else 1]
        out = _rescale(v, num, den)
        if out < 0:
            if self.custom and -out >= 10_000_000_000:
                raise TargetFormatError(
                    "坐标超出自定义RS-274X FSLAX55Y55 范围（±99999.99999 mm）"
                )
            if -out > self.max_abs_coord:
                self.max_abs_coord = -out
        else:
            if self.custom and out >= 10_000_000_000:
                raise TargetFormatError(
                    "坐标超出自定义RS-274X FSLAX55Y55 范围（±99999.99999 mm）"
                )
            if out > self.max_abs_coord:
                self.max_abs_coord = out
        if not self.custom and abs(out) >= 1_000_000_000_000:
            raise TargetFormatError("坐标超出 Gerber 最大坐标范围")
        return out

    def _src_point_mm(self, x: int, y: int) -> tuple[float, float]:
        fmt = self.src_state.format
        u = self.src_state.unit_mm
        return (
            x * u / (10 ** fmt.x_dec),
            y * u / (10 ** fmt.y_dec),
        )

    def _write_out(self, line: str) -> None:
        text = line + self.profile.newline
        if text.isascii():
            self.out_fp.write(text.encode("ascii"))
        else:
            self.out_fp.write(text.encode(self.profile.encoding))

    def _emit_custom(self, line: str, region: bool = False) -> None:
        if self.custom_emitter is None:
            raise TargetFormatError("内部错误：自定义输出器未初始化")
        if region:
            self.custom_emitter.emit_region(line)
        else:
            self.custom_emitter.emit_other(line)

    def _emit_custom_flash(self, tx: int, ty: int) -> None:
        if self.custom_emitter is None:
            raise TargetFormatError("内部错误：自定义输出器未初始化")
        self.custom_emitter.emit_flash(tx, ty)

    def _ensure_graphics_started(self) -> None:
        if self.graphics_started:
            return
        if self.custom:
            self._write_out("G75*")
        else:
            self._write_out("G75*")
            self._write_out("G01*")
            self.out_mode = 1
        self.graphics_started = True

    def _ensure_out_aperture(self, d_new: int) -> None:
        if self.out_aperture == d_new:
            return
        if self.custom:
            self.custom_emitter.ensure_layer()
            self.custom_emitter.select_aperture(d_new)
        else:
            self._ensure_graphics_started()
            self._write_out(f"D{d_new}*")
        self.out_aperture = d_new

    # ------------------------------------------------------------------
    # extended commands
    # ------------------------------------------------------------------
    def _handle_extended(self, raw: bytes) -> None:
        s = raw.strip()
        if s.startswith(b"%"):
            s = s[1:]
        if s.endswith(b"%"):
            s = s[:-1]
        if s.lstrip().upper().startswith(b"AM"):
            # Macros are hoisted into the canonical header by the prepass.
            return
        for cmd in s.split(b"*"):
            cmd = cmd.strip()
            if not cmd:
                continue
            up = cmd.upper()
            # Update shared extended state (FS/MO/LP/LM/LR/LS) by parsing one
            # command as a standalone extended block.
            if up.startswith((b"FS", b"MO", b"LP", b"LM", b"LR", b"LS")):
                parse_statement(b"%" + cmd + b"*%", self.src_state)
                if up.startswith((b"FS", b"MO")):
                    self._invalidate_scale()
            if up.startswith(b"FS"):
                self.src_notation = self.src_state.format.notation
                continue
            if up.startswith(b"MO"):
                continue
            if up.startswith(b"LP"):
                dark = self.src_state.polarity_dark
                if self.custom:
                    # Active clear polarity is rejected lazily when a visible
                    # object is emitted; a dead LPC immediately followed by
                    # LPD can be stripped safely.
                    continue
                if dark != self.out_polarity_dark or self.out_polarity_dark != dark:
                    self._ensure_graphics_started()
                    self._write_out("%LPD*%" if dark else "%LPC*%")
                    self.out_polarity_dark = dark
                continue
            if up.startswith(b"LM"):
                if not self.profile.allow_transforms:
                    r = self.src_state.mirror
                    if r != "N":
                        raise TargetFormatError(
                            f"{self.profile.label} 不支持光圈镜像 %LM{r}*%；"
                            "请选择 Gerber X2/X3 或先展开变换"
                        )
                    continue
                if self.src_state.mirror != self.out_mirror:
                    self._ensure_graphics_started()
                    self._write_out(f"%LM{self.src_state.mirror}*%")
                    self.out_mirror = self.src_state.mirror
                continue
            if up.startswith(b"LR"):
                if not self.profile.allow_transforms:
                    if abs(self.src_state.rotation) > 1e-9:
                        raise TargetFormatError(
                            f"{self.profile.label} 不支持光圈旋转 %LR；"
                            "请选择 Gerber X2/X3 或先展开变换"
                        )
                    continue
                if abs(self.src_state.rotation - self.out_rotation) >= 1e-9:
                    self._ensure_graphics_started()
                    val = f"{self.src_state.rotation:.9f}".rstrip("0").rstrip(".") or "0"
                    self._write_out(f"%LR{val}*%")
                    self.out_rotation = self.src_state.rotation
                continue
            if up.startswith(b"LS"):
                if not self.profile.allow_transforms:
                    if abs(self.src_state.scale - 1.0) > 1e-12:
                        raise TargetFormatError(
                            f"{self.profile.label} 不支持光圈缩放 %LS；"
                            "请选择 Gerber X2/X3 或先展开变换"
                        )
                    continue
                if abs(self.src_state.scale - self.out_scale) >= 1e-12:
                    self._ensure_graphics_started()
                    val = f"{self.src_state.scale:.9f}".rstrip("0").rstrip(".") or "1"
                    self._write_out(f"%LS{val}*%")
                    self.out_scale = self.src_state.scale
                continue
            if up.startswith((b"TF", b"TA")):
                # File and aperture attributes are hoisted by the header prepass.
                continue
            if up.startswith((b"TO", b"TD")):
                if not self.profile.allow_attributes:
                    continue
                if self.src_region:
                    raise TargetFormatError("G36/G37 区域内不允许属性指令")
                if self.profile.id == "x2" and _is_x3_attribute(cmd):
                    continue
                text = cmd.decode("utf-8", "replace")
                if self.profile.id == "x3" and ".CMnt,Fiducial" in text:
                    text = text.replace(".CMnt,Fiducial", ".CMnt,Pressfit")
                self._write_out(f"%{text}*%")
                self.seen_any_attribute = True
                continue
            if up.startswith(b"AB"):
                raise TargetFormatError(
                    "块光圈 (%AB) 暂不支持目标格式重写；请先展开块光圈"
                )
            if up.startswith(b"LN"):
                if not self.custom:
                    continue
                if self.src_region:
                    raise TargetFormatError(
                        "%LN 子层声明不允许出现在未闭合的 G36/G37 区域内"
                    )
                name_raw = cmd[2:].strip()
                name = None
                if self.layer_encoding in ("gbk", "cp936"):
                    try:
                        name = name_raw.decode("gbk")
                    except UnicodeDecodeError as exc:
                        raise TargetFormatError(
                            f"%LN 子层名不是合法 GBK 编码: {name_raw[:80]!r}"
                        ) from exc
                elif self.layer_encoding in ("utf-8", "utf8"):
                    try:
                        name = name_raw.decode("utf-8")
                    except UnicodeDecodeError as exc:
                        raise TargetFormatError(
                            f"%LN 子层名不是合法 UTF-8 编码: {name_raw[:80]!r}"
                        ) from exc
                elif name_raw.isascii():
                    name = name_raw.decode("ascii")
                else:
                    # Prefer GBK when the bytes form valid GBK CJK text;
                    # fall back to UTF-8 for truly UTF-8 source files.
                    glass_gbk = "玻璃MARK".encode("gbk")
                    glass_utf8 = "玻璃MARK".encode("utf-8")
                    if name_raw == glass_gbk:
                        name = "玻璃MARK"
                    elif name_raw == glass_utf8:
                        name = "玻璃MARK"
                    else:
                        gbk_ok = None
                        try:
                            gbk_ok = name_raw.decode("gbk")
                        except UnicodeDecodeError:
                            gbk_ok = None
                        utf_ok = None
                        try:
                            utf_ok = name_raw.decode("utf-8")
                        except UnicodeDecodeError:
                            utf_ok = None
                        gb2312_ok = None
                        try:
                            gb2312_ok = name_raw.decode("gb2312")
                        except UnicodeDecodeError:
                            gb2312_ok = None
                        if utf_ok is not None and gb2312_ok is None:
                            # UTF-8 Chinese almost never survives strict
                            # GB2312 decoding; e.g. UTF-8 "玻璃" decodes as
                            # GBK mojibake "鐜荤拑" but fails GB2312 cleanly.
                            name = utf_ok
                        elif gbk_ok is not None and utf_ok is not None:
                            def _clean_utf8_layer_text(t: str) -> bool:
                                return all(
                                    0x20 <= ord(ch) < 0x7F
                                    or 0x4E00 <= ord(ch) <= 0x9FFF
                                    or 0x3000 <= ord(ch) <= 0x303F
                                    or 0xFF00 <= ord(ch) <= 0xFFEF
                                    for ch in t
                                )

                            # GB2312 level-2 chars use lead bytes D8-F7.  UTF-8
                            # 3-byte Chinese bytes (E4-E9...) interpreted as
                            # GBK almost always produce such rare chars, while
                            # ordinary GBK names mostly stay in B0-D7.
                            def _gbk_has_rare_lead(raw: bytes) -> bool:
                                i = 0
                                n = len(raw)
                                while i < n:
                                    b = raw[i]
                                    if b < 0x80:
                                        i += 1
                                        continue
                                    if i + 1 < n:
                                        if 0xD8 <= b <= 0xF7:
                                            return True
                                        i += 2
                                    else:
                                        i += 1
                                return False

                            if (_clean_utf8_layer_text(utf_ok)
                                    and _gbk_has_rare_lead(name_raw)):
                                name = utf_ok
                            else:
                                # Both decode: prefer the one whose characters are
                                # mostly CJK/fullwidth (avoids mojibake such as
                                # GBK "丝印" decoding as UTF-8 '˿ӡ').
                                def cjk_score(t):
                                    return sum(1 for ch in t if 0x4E00 <= ord(ch) <= 0x9FFF or 0x3000 <= ord(ch) <= 0x303F or 0xFF00 <= ord(ch) <= 0xFFEF)
                                if cjk_score(gbk_ok) >= cjk_score(utf_ok):
                                    name = gbk_ok
                                else:
                                    name = utf_ok
                        elif gbk_ok is not None:
                            name = gbk_ok
                        elif utf_ok is not None:
                            name = utf_ok
                        else:
                            name = name_raw.decode("gbk", "replace")
                # Geometry emitted before the first %LN opens an implicit
                # FL1 layer; register it so an explicit %LNFL1*% cannot
                # silently merge into it or produce a duplicate header.
                if self.custom_emitter.current_layer is not None:
                    self._seen_target_layers.add(
                        self.custom_emitter.current_layer
                    )
                layer_name = _sanitize_layer_name(name)
                if layer_name in self._seen_target_layers:
                    raise TargetFormatError(
                        f"子层名重复或编码冲突：{layer_name!r}"
                    )
                self._seen_target_layers.add(layer_name)
                self.flush_arc_macro_pending(layer_reset=True)
                self._package_protect_all = False
                self._package_region_depth = 0
                self.custom_macro_map.clear()
                self._layer_aperture_map.clear()
                self.pending_move = None
                self.custom_emitter.switch_layer(layer_name)
                self.out_aperture = 0
                self.out_mode = 1
                self.out_x = self.out_y = 0
                continue
            if up.startswith(b"AD"):
                # Aperture definitions are hoisted by the header prepass.
                continue
            if up.startswith((b"OF", b"SF", b"IR", b"MI", b"AS", b"IN")):
                def _nums(after: int):
                    return [
                        float(x) for x in re.findall(
                            rb"[+-]?(?:\d+(?:\.\d*)?|\.\d+)", cmd[after:]
                        )
                    ]
                if up.startswith(b"IR"):
                    vals = _nums(2)
                    if any(abs(v) > 1e-12 for v in vals):
                        raise TargetFormatError("非零图像旋转 IR 不支持目标格式重写")
                elif up.startswith(b"OF"):
                    vals = _nums(2)
                    if any(abs(v) > 1e-12 for v in vals):
                        raise TargetFormatError("非零图像偏移 OF 不支持目标格式重写")
                elif up.startswith(b"SF"):
                    vals = _nums(2)
                    if any(abs(v - 1.0) > 1e-12 for v in vals):
                        raise TargetFormatError("非单位图像缩放 SF 不支持目标格式重写")
                elif up.startswith(b"MI"):
                    vals = _nums(2)
                    if any(abs(v) > 1e-12 for v in vals):
                        raise TargetFormatError("非零图像镜像 MI 不支持目标格式重写")
                elif up.startswith(b"AS"):
                    if up != b"ASAXBY" and up != b"AS":
                        raise TargetFormatError("非默认轴选择 AS 不支持目标格式重写")
                continue
            if up.startswith(b"SR"):
                raise TargetFormatError("%SR 步进重复不支持目标格式重写")
            if up.startswith(b"IP"):
                if up.startswith(b"IPNEG"):
                    raise TargetFormatError("负图像极性不支持目标格式重写")
                continue
            if up.startswith(b"IF"):
                raise TargetFormatError("%IF 外部包含不支持目标格式重写")
            # Unknown/ignored extended commands (e.g., LN handled above).
            continue

    def _ensure_header_attrs_written(self) -> None:
        # Modern headers are emitted from the definition prepass.
        return

    # ------------------------------------------------------------------
    # region handling
    # ------------------------------------------------------------------
    def _open_region_if_needed(self) -> None:
        if self.region_emitted:
            return
        if self.custom:
            self.custom_emitter.ensure_layer()
            self._emit_custom("G36*", region=True)
        else:
            self._ensure_graphics_started()
            if self.out_mode != 1:
                self._write_out("G01*")
                self.out_mode = 1
            self._write_out("G36*")
        self.region_emitted = True
        self.region_contour_started = False
        self.region_cur_mode = 1
        self.region_open = True

    def _close_region(self, emit_g37: bool = True) -> None:
        if self.region_contour_started and emit_g37:
            if self.custom:
                ce = self.custom_emitter
                if not ce.layer_header_written:
                    ce.ensure_region_header()
                if self.region_point != self.region_contour_start:
                    sx, sy = self.region_contour_start
                    if self.region_cur_mode == 1:
                        ce.write_raw(f"X{sx}Y{sy}D01*\r\n".encode("ascii"))
                    else:
                        ce.write_raw(f"G01X{sx}Y{sy}D01*\r\n".encode("ascii"))
                        self.region_cur_mode = 1
                    self.region_point = self.region_contour_start
                ce.write_raw(b"G37*\r\n")
            else:
                self._write_out("G37*")
        self.region_open = False
        self.region_emitted = False
        self.region_contour_started = False
        self.region_open = False

    def _start_contour(self, tx: int, ty: int) -> None:
        if self.custom:
            if self.region_contour_started:
                # Custom format: strictly one contour per G36/G37.
                self._close_region(emit_g37=True)
                self._open_region_if_needed()
            else:
                self._open_region_if_needed()
            self._emit_custom(f"G01X{tx}Y{ty}D02*", region=True)
            self.region_cur_mode = 1
        else:
            self._open_region_if_needed()
            # PEG grammar: G36 { D02 ... } G37; do not insert G01* between
            # G36* and the first D02*.
            self._write_out(f"X{tx}Y{ty}D02*")
        self.region_contour_started = True
        self.region_contour_start = (tx, ty)
        self.region_point = (tx, ty)
        self.out_point_defined = True

    def _ensure_g01_region(self) -> None:
        if self.custom:
            if self.region_cur_mode != 1:
                self._emit_custom("G01*", region=True)
                self.region_cur_mode = 1
        else:
            if self.out_mode != 1:
                self._write_out("G01*")
                self.out_mode = 1
            self.region_cur_mode = 1

    def _region_line(self, tx: int, ty: int) -> None:
        px, py = self.region_point
        if tx == px and ty == py:
            return
        if self.custom:
            if self.region_cur_mode == 1:
                self._emit_custom(f"X{tx}Y{ty}D01*", region=True)
            else:
                self._emit_custom(f"G01X{tx}Y{ty}D01*", region=True)
                self.region_cur_mode = 1
        else:
            self._ensure_g01_region()
            self._write_out(f"X{tx}Y{ty}D01*")
        self.region_point = (tx, ty)

    def _region_arc(
        self, tx: int, ty: int, cx: int, cy: int, cw: bool
    ) -> None:
        px, py = self.region_point
        io = cx - px
        jo = cy - py
        if io == 0 and jo == 0:
            # Degenerate source arc (centre == start): replace by straight
            # segment to endpoint instead of emitting illegal I0J0.
            self._region_line(tx, ty)
            return
        if self.custom:
            # Keep radius difference within 3 target units (0.03 um for 5.5).
            # Skip the expensive search when the integer sufficient test
            # already proves |r1 - r2| <= 3 (the caller usually tuned once).
            r1sq = (cx - px) * (cx - px) + (cy - py) * (cy - py)
            r2sq = (cx - tx) * (cx - tx) + (cy - ty) * (cy - ty)
            rd = r1sq - r2sq
            rmin = r1sq if r1sq < r2sq else r2sq
            if rd * rd > 36 * rmin:
                ncx, ncy = _tune_arc_center(px, py, tx, ty, cx, cy, 3)
            else:
                ncx, ncy = cx, cy
            io = ncx - px
            jo = ncy - py
            if io == 0 and jo == 0:
                self._region_line(tx, ty)
                return
            g = "G02" if cw else "G03"
            self._emit_custom(f"{g}X{tx}Y{ty}I{io}J{jo}D01*", region=True)
            self.region_cur_mode = 2 if cw else 3
        else:
            gmode = 2 if cw else 3
            if self.out_mode != gmode:
                self._write_out("G02*" if cw else "G03*")
                self.out_mode = gmode
            self.region_cur_mode = gmode
            self._write_out(f"X{tx}Y{ty}I{io}J{jo}D01*")
        self.region_point = (tx, ty)

    # ------------------------------------------------------------------
    # primitive geometry for custom flash conversion
    # ------------------------------------------------------------------
    def _emit_custom_points_region(self, pts: list[tuple[int, int]]) -> None:
        """Emit a closed all-line single contour, dropping degenerate edges."""
        cleaned: list[tuple[int, int]] = []
        for p in pts:
            if not cleaned or cleaned[-1] != p:
                cleaned.append(p)
        while len(cleaned) > 1 and cleaned[-1] == cleaned[0]:
            cleaned.pop()
        if len(cleaned) < 3:
            return
        if not _polygon_is_simple(cleaned):
            raise TargetFormatError("闪光转换为区域后轮廓自相交")
        ce = self.custom_emitter
        ce.ensure_layer()
        if not ce.layer_header_written:
            ce.ensure_region_header()
        nl = ce.newline
        parts = [f"G36*{nl}G01X{cleaned[0][0]}Y{cleaned[0][1]}D02*{nl}"]
        base = f"X{{x}}Y{{y}}D01*{nl}"
        for x, y in cleaned[1:]:
            parts.append(f"X{x}Y{y}D01*" + nl)
        parts.append(f"X{cleaned[0][0]}Y{cleaned[0][1]}D01*" + nl)
        parts.append(f"G37*{nl}")
        text = "".join(parts)
        ce.write_raw(text.encode("ascii"))

    def _emit_custom_rect_region(self, cx: int, cy: int, w_mm: float, h_mm: float) -> None:
        half_w = w_mm * 0.5 * (10 ** self.target_dec)
        half_h = h_mm * 0.5 * (10 ** self.target_dec)
        x0 = int(round(cx - half_w))
        x1 = int(round(cx + half_w))
        y0 = int(round(cy - half_h))
        y1 = int(round(cy + half_h))
        pts = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
        self._emit_custom_points_region(pts)

    def _emit_custom_obround_region(self, cx: int, cy: int, w_mm: float, h_mm: float) -> None:
        s = 10 ** self.target_dec
        wt = w_mm * s
        ht = h_mm * s
        if wt >= ht:
            r = ht * 0.5
            half = max(0.0, (wt - ht) * 0.5)
            lc = (int(round(cx - half)), cy)
            rc = (int(round(cx + half)), cy)
        else:
            r = wt * 0.5
            half = max(0.0, (ht - wt) * 0.5)
            lc = (cx, int(round(cy - half)))
            rc = (cx, int(round(cy + half)))
        if wt >= ht:
            r_i = max(1, int(round(r)))
            bottom_l = (lc[0], lc[1] - r_i)
            bottom_r = (rc[0], rc[1] - r_i)
            top_r = (rc[0], rc[1] + r_i)
            top_l = (lc[0], lc[1] + r_i)
            segs = []
            if bottom_r != bottom_l:
                segs.append(("L", bottom_r[0], bottom_r[1]))
            segs.append(("G03", top_r[0], top_r[1], rc[0], rc[1], "G03"))
            if top_l != top_r:
                segs.append(("L", top_l[0], top_l[1]))
            segs.append(("G03", bottom_l[0], bottom_l[1], lc[0], lc[1], "G03"))
            self._emit_custom_obround_path(bottom_l, segs)
        else:
            r_i = max(1, int(round(r)))
            left_b = (lc[0] - r_i, lc[1])
            right_b = (rc[0] - r_i, rc[1])
            right_t = (rc[0] + r_i, rc[1])
            left_t = (lc[0] + r_i, lc[1])
            segs = []
            if right_b != left_b:
                segs.append(("L", right_b[0], right_b[1]))
            # The tuple's first item is used by _emit_custom_region_path as
            # a line marker when "L"; arcs store (g, ex, ey, cx, cy, g2).
            segs.append(("G02", right_t[0], right_t[1], rc[0], rc[1], "G02"))
            if left_t != right_t:
                segs.append(("L", left_t[0], left_t[1]))
            segs.append(("G02", left_b[0], left_b[1], lc[0], lc[1], "G02"))
            self._emit_custom_obround_path(left_b, segs)

    def _emit_custom_obround_path(self, start, raw_segs) -> None:
        segs = []
        for seg in raw_segs:
            if seg[0] == "L":
                segs.append(seg)
            else:
                _, ex, ey, cx, cy, g = seg
                segs.append((g, ex, ey, cx, cy))
        self._emit_custom_region_path(start, segs)

    def _emit_custom_polygon_region(
        self, cx: int, cy: int, diam_mm: float, n: int, rot_deg: float
    ) -> None:
        n = int(round(n))
        if not (3 <= n <= 12):
            raise TargetFormatError("P 光圈顶点数非法")
        r = diam_mm * 0.5 * (10 ** self.target_dec)
        rot = math.radians(rot_deg)
        pts = [
            (
                int(round(cx + r * math.cos(rot + 2 * math.pi * i / n))),
                int(round(cy + r * math.sin(rot + 2 * math.pi * i / n))),
            )
            for i in range(n)
        ]
        self._emit_custom_points_region(pts)

    def _emit_custom_circle_region(
        self, cx: int, cy: int, diam_mm: float
    ) -> None:
        """Emit a standard circular flash as a two-arc filled G36 region."""
        r = int(round(diam_mm * 0.5 * (10 ** self.target_dec)))
        if r <= 0:
            return
        start = (cx + r, cy)
        segments = [
            ("G03", cx - r, cy, cx, cy),
            ("G03", start[0], start[1], cx, cy),
        ]
        self._emit_custom_region_path(start, segments)

    def _emit_custom_region_path(self, start: tuple[int, int], segments: list) -> None:
        """Emit one single-contour custom G36/G37 region from lines/arcs."""
        if not segments:
            return
        ce = self.custom_emitter
        ce.ensure_layer()
        if not ce.layer_header_written:
            ce.ensure_region_header()
        nl = ce.newline
        out = bytearray()
        out.extend(b"G36*" + nl.encode("ascii"))
        out.extend(
            f"G01X{start[0]}Y{start[1]}D02*{nl}".encode("ascii")
        )
        cur = start
        cur_mode = 1
        for seg in segments:
            kind = seg[0]
            if kind == "L":
                ex, ey = seg[1], seg[2]
                if (ex, ey) == cur:
                    continue
                if cur_mode == 1:
                    out.extend(f"X{ex}Y{ey}D01*{nl}".encode("ascii"))
                else:
                    out.extend(f"G01X{ex}Y{ey}D01*{nl}".encode("ascii"))
                    cur_mode = 1
                cur = (ex, ey)
            else:
                g, ex, ey, cx, cy = seg
                io = cx - cur[0]
                jo = cy - cur[1]
                if io == 0 and jo == 0:
                    raise TargetFormatError("圆弧 I=J=0 非法")
                out.extend(
                    f"{g}X{ex}Y{ey}I{io}J{jo}D01*{nl}".encode("ascii")
                )
                cur_mode = 2 if g == "G02" else 3
                cur = (ex, ey)
        if cur != start:
            if cur_mode == 1:
                out.extend(f"X{start[0]}Y{start[1]}D01*{nl}".encode("ascii"))
            else:
                out.extend(f"G01X{start[0]}Y{start[1]}D01*{nl}".encode("ascii"))
        out.extend(b"G37*" + nl.encode("ascii"))
        ce.write_raw(out)

    def _emit_custom_capsule_region(
        self, sx: int, sy: int, ex: int, ey: int, diam_mm: float
    ) -> None:
        scale = 10 ** self.target_dec
        r = diam_mm * 0.5 * scale
        if r <= 0:
            return
        dx, dy = ex - sx, ey - sy
        if dx == 0 and dy == 0:
            return
        if dx == 0:
            # Vertical segment: normal is horizontal; avoid hypot/div.
            rx = -r if dy > 0 else r
            ry = 0.0
        elif dy == 0:
            # Horizontal segment: normal is vertical.
            rx = 0.0
            ry = r if dx > 0 else -r
        else:
            length = math.hypot(dx, dy)
            inv_len = 1.0 / length
            rx = -dy * inv_len * r
            ry = dx * inv_len * r
        p1x, p1y = int(round(sx + rx)), int(round(sy + ry))
        p2x, p2y = int(round(ex + rx)), int(round(ey + ry))
        p3x, p3y = int(round(ex - rx)), int(round(ey - ry))
        p4x, p4y = int(round(sx - rx)), int(round(sy - ry))
        ce = self.custom_emitter
        if not ce.layer_header_written:
            ce.ensure_region_header()
        out = bytearray()
        out.extend(b"G36*\r\nG01X%dY%dD02*\r\n" % (p1x, p1y))
        curx, cury = p1x, p1y
        mode = 1
        if (p2x, p2y) != (curx, cury):
            out.extend(b"X%dY%dD01*\r\n" % (p2x, p2y))
            curx, cury = p2x, p2y

        def add_arc(ax: int, ay: int, cx0: int, cy0: int):
            nonlocal curx, cury, mode
            r1 = math.hypot(cx0 - curx, cy0 - cury)
            r2 = math.hypot(cx0 - ax, cy0 - ay)
            if abs(r1 - r2) <= 3.0:
                tx, ty = cx0, cy0
            else:
                tx, ty = _tune_arc_center(curx, cury, ax, ay, cx0, cy0, 3)
            if tx == curx and ty == cury:
                raise TargetFormatError("胶囊圆弧圆心与起点重合")
            out.extend(
                b"G02X%dY%dI%dJ%dD01*\r\n"
                % (ax, ay, tx - curx, ty - cury)
            )
            curx, cury = ax, ay
            mode = 2

        add_arc(p3x, p3y, ex, ey)
        if (p4x, p4y) != (curx, cury):
            if mode == 1:
                out.extend(b"X%dY%dD01*\r\n" % (p4x, p4y))
            else:
                out.extend(b"G01X%dY%dD01*\r\n" % (p4x, p4y))
                mode = 1
            curx, cury = p4x, p4y
        add_arc(p1x, p1y, sx, sy)
        if (curx, cury) != (p1x, p1y):
            if mode == 1:
                out.extend(b"X%dY%dD01*\r\n" % (p1x, p1y))
            else:
                out.extend(b"G01X%dY%dD01*\r\n" % (p1x, p1y))
        out.extend(b"G37*\r\n")
        ce.write_raw(out)

    def _emit_custom_arc_stroke_region(
        self,
        sx: int,
        sy: int,
        ex: int,
        ey: int,
        cx: int,
        cy: int,
        cw: bool,
        diam_mm: float,
    ) -> None:
        scale = 10 ** self.target_dec
        r = diam_mm * 0.5 * scale
        R = math.hypot(sx - cx, sy - cy)
        if r <= 0 or R <= 0:
            return
        if R <= r + 1.0:
            raise TargetFormatError(
                "自定义RS-274X：圆弧描边内半径退化为负，无法无损转为单轮廓区域"
            )
        a0 = math.atan2(sy - cy, sx - cx)
        a1 = math.atan2(ey - cy, ex - cx)
        if sx == ex and sy == ey:
            raise TargetFormatError(
                "自定义RS-274X：完整圆环描边（带孔）无法由单轮廓区域无损表示；"
                "请选择 Gerber X2/X3"
            )
        Ro, Ri = R + r, R - r
        cos0, sin0 = math.cos(a0), math.sin(a0)
        cos1, sin1 = math.cos(a1), math.sin(a1)
        so = (int(round(cx + Ro * cos0)), int(round(cy + Ro * sin0)))
        eo = (int(round(cx + Ro * cos1)), int(round(cy + Ro * sin1)))
        ei = (int(round(cx + Ri * cos1)), int(round(cy + Ri * sin1)))
        si = (int(round(cx + Ri * cos0)), int(round(cy + Ri * sin0)))
        outer_g = "G02" if cw else "G03"
        inner_g = "G03" if cw else "G02"
        cap_g = outer_g
        segs = []

        def tuned_arc(g, curp, endp, ccx, ccy):
            r1 = math.hypot(ccx - curp[0], ccy - curp[1])
            r2 = math.hypot(ccx - endp[0], ccy - endp[1])
            if abs(r1 - r2) <= 3.0:
                tx, ty = ccx, ccy
            else:
                tx, ty = _tune_arc_center(curp[0], curp[1], endp[0], endp[1], ccx, ccy, 3)
            if tx == curp[0] and ty == curp[1]:
                raise TargetFormatError("圆弧描边圆心与起点重合")
            return (g, endp[0], endp[1], tx, ty)

        segs.append(tuned_arc(outer_g, so, eo, cx, cy))
        segs.append(tuned_arc(cap_g, eo, ei, ex, ey))
        segs.append(tuned_arc(inner_g, ei, si, cx, cy))
        segs.append(tuned_arc(cap_g, si, so, sx, sy))
        self._emit_custom_region_path(so, segs)

    # ------------------------------------------------------------------
    # statement emission
    # ------------------------------------------------------------------
    def _current_target_point(self) -> tuple[int, int]:
        return (
            self._to_target(self.src_x, "x"),
            self._to_target(self.src_y, "y"),
        )

    def _check_visible_polarity(self) -> None:
        if self.custom and not self.src_state.polarity_dark:
            raise TargetFormatError(
                "自定义RS-274X 仅允许正极性 %LPD*%；"
                "源文件在 %LPC*% 清除极性下包含图形，无法无损转换"
            )

    def _handle_flash(self, tx: int, ty: int) -> None:
        self._check_visible_polarity()
        self.pending_move = None
        self.out_x, self.out_y = tx, ty
        self.out_point_defined = True
        self.src_last_op = 3
        d = self.src_aperture
        info = None
        if self.defs is not None:
            info = self.defs.defs.get(d)
        if self.custom:
            if info is None:
                raise TargetFormatError(f"闪光使用了未定义光圈 D{d}")
            protected = bool(
                self._package_protect_all or self._package_region_depth
            )
            if info.kind == "C":
                if abs(info.params[0]) < 0.5e-9:
                    return  # zero placeholder is not called
                if protected:
                    self._emit_custom_circle_region(
                        tx, ty, float(info.params[0])
                    )
                    return
                self._ensure_out_aperture(self._layer_output_aperture(d))
                self._emit_custom_flash(tx, ty)
            elif info.kind == "macro":
                if protected and info.source_kind in ("R", "O", "P"):
                    if info.source_kind == "R":
                        self._emit_custom_rect_region(
                            tx, ty, info.source_params[0],
                            info.source_params[1],
                        )
                    elif info.source_kind == "O":
                        self._emit_custom_obround_region(
                            tx, ty, info.source_params[0],
                            info.source_params[1],
                        )
                    else:
                        self._emit_custom_polygon_region(
                            tx, ty, info.source_params[0],
                            info.source_params[1], info.source_params[2],
                        )
                    return
                self._ensure_out_aperture(self._layer_output_aperture(d))
                self._emit_custom_flash(tx, ty)
            elif info.kind == "R":
                self.custom_emitter.ensure_layer()
                self._emit_custom_rect_region(tx, ty, info.params[0], info.params[1])
            elif info.kind == "O":
                self.custom_emitter.ensure_layer()
                self._emit_custom_obround_region(tx, ty, info.params[0], info.params[1])
            elif info.kind == "P":
                self.custom_emitter.ensure_layer()
                self._emit_custom_polygon_region(
                    tx, ty, info.params[0], info.params[1], info.params[2]
                )
            else:
                raise TargetFormatError("自定义RS-274X 闪光光圈类型不支持")
        else:
            if d <= 0:
                raise TargetFormatError("闪光前未选择光圈")
            self._ensure_graphics_started()
            self._ensure_out_aperture(d)
            self._write_out(f"X{tx}Y{ty}D03*")

    def _handle_move(self, old_sx: int, old_sy: int, new_sx: int, new_sy: int) -> None:
        if self.src_region:
            self._check_visible_polarity()
        tx, ty = self._to_target(new_sx, "x"), self._to_target(new_sy, "y")
        self.src_x, self.src_y = new_sx, new_sy
        self.src_last_op = 2
        if self.src_region:
            self.pending_move = None
            self._start_contour(tx, ty)
            return
        # Defer redundant moves: a move is only needed before a drawn stroke;
        # flashes/regions have explicit coordinates and supersede it.
        self.pending_move = (tx, ty)

    def _source_arc_center(
        self, old_sx: int, old_sy: int, new_sx: int, new_sy: int,
        i_off: int, j_off: int, cw: bool,
    ) -> tuple[int, int, bool]:
        if self.src_quadrant == "multi":
            csx, csy = old_sx + i_off, old_sy + j_off
            full = old_sx == new_sx and old_sy == new_sy
            return csx, csy, full
        from .geometry import resolve_arc_center
        csx, csy = resolve_arc_center(
            old_sx, old_sy, new_sx, new_sy, i_off, j_off, cw, False
        )
        # In single-quadrant mode start==end is a zero-degree (no-op) arc.
        return csx, csy, False

    def _collapsed_arc_split(
        self,
        old_sx: int, old_sy: int, new_sx: int, new_sy: int,
        csx: int, csy: int, cw: bool,
    ):
        """Split a non-full arc whose target endpoints quantise together.

        Returns a list of two (start_target, end_target, center_target)
        segments when the source arc has meaningful sweep and its midpoint
        maps to a distinct target point; returns [] only for arcs genuinely
        below the target grid resolution.  This prevents nearly-full large
        arcs from being silently discarded.
        """
        r = math.hypot(old_sx - csx, old_sy - csy)
        if r <= 0:
            return []
        a0 = math.atan2(old_sy - csy, old_sx - csx)
        a1 = math.atan2(new_sy - csy, new_sx - csx)
        if cw:
            sweep = (a0 - a1) % (2.0 * math.pi)
            direction = -1.0
        else:
            sweep = (a1 - a0) % (2.0 * math.pi)
            direction = 1.0
        if sweep <= 1e-12:
            return []
        amid = a0 + direction * sweep * 0.5
        msx = int(round(csx + r * math.cos(amid)))
        msy = int(round(csy + r * math.sin(amid)))
        stx, sty = self._to_target(old_sx, "x"), self._to_target(old_sy, "y")
        tx, ty = self._to_target(new_sx, "x"), self._to_target(new_sy, "y")
        mtx, mty = self._to_target(msx, "x"), self._to_target(msy, "y")
        if mtx == stx and mty == sty:
            return []
        cxt, cyt = self._to_target(csx, "x"), self._to_target(csy, "y")
        return [
            ((stx, sty), (mtx, mty), (cxt, cyt)),
            ((mtx, mty), (tx, ty), (cxt, cyt)),
        ]

    def _handle_draw(
        self,
        old_sx: int,
        old_sy: int,
        new_sx: int,
        new_sy: int,
        interp: int,
        i_off: int,
        j_off: int,
    ) -> None:
        self._check_visible_polarity()
        tx, ty = self._to_target(new_sx, "x"), self._to_target(new_sy, "y")
        stx, sty = self._to_target(old_sx, "x"), self._to_target(old_sy, "y")
        same_src = old_sx == new_sx and old_sy == new_sy
        if self.src_region:
            if not self.region_contour_started:
                # Be permissive with malformed regions missing initial D02.
                self._start_contour(stx, sty)
            if interp == 1:
                self._region_line(tx, ty)
            else:
                cw = interp == 2
                if self.src_quadrant != "multi" and same_src:
                    self.src_x, self.src_y = new_sx, new_sy
                    self.src_last_op = 1
                    return
                csx, csy, full = self._source_arc_center(
                    old_sx, old_sy, new_sx, new_sy, i_off, j_off, cw
                )
                if not full and tx == stx and ty == sty:
                    parts = self._collapsed_arc_split(
                        old_sx, old_sy, new_sx, new_sy, csx, csy, cw
                    )
                    for _sp, _ep, _cp in parts:
                        ncx, ncy = _tune_arc_center(
                            _sp[0], _sp[1], _ep[0], _ep[1],
                            _cp[0], _cp[1], 3 if self.custom else 10**9,
                        )
                        if ncx == _sp[0] and ncy == _sp[1]:
                            ncx, ncy = _sp
                        self._region_arc(_ep[0], _ep[1], ncx, ncy, cw)
                    self.src_x, self.src_y = new_sx, new_sy
                    self.src_last_op = 1
                    return
                ncx, ncy = _tune_arc_center(
                    stx, sty, tx, ty,
                    self._to_target(csx, "x"), self._to_target(csy, "y"),
                    3 if self.custom else 10**9,
                )
                if ncx == stx and ncy == sty:
                    ncx, ncy = stx, sty
                self._region_arc(tx, ty, ncx, ncy, cw)
        else:
            if self.pending_move is not None:
                if self.custom:
                    self.pending_move = None
                else:
                    pmx, pmy = self.pending_move
                    self.pending_move = None
                    self._ensure_graphics_started()
                    self._write_out(f"X{pmx}Y{pmy}D02*")
                    if self.out_mode != 1:
                        self._write_out("G01*")
                        self.out_mode = 1
                    self.out_x, self.out_y = pmx, pmy
                    self.out_point_defined = True
            if self.custom:
                info = self.defs.defs.get(self.src_aperture) if self.defs else None
                if info is None or info.kind != "C":
                    raise TargetFormatError(
                        "自定义RS-274X 仅支持圆形光圈进行描边；"
                        "其它光圈描边请选择 Gerber X2/X3"
                    )
                diam = info.params[0]
                self.custom_emitter.ensure_layer()
                if interp == 1:
                    if stx == tx and sty == ty:
                        if diam > 0.5e-9:
                            if (self._package_protect_all
                                    or self._package_region_depth):
                                self._emit_custom_circle_region(tx, ty, diam)
                            else:
                                self._ensure_out_aperture(
                                    self._layer_output_aperture(
                                        self.src_aperture
                                    )
                                )
                                self._emit_custom_flash(tx, ty)
                    else:
                        self._emit_custom_capsule_region(stx, sty, tx, ty, diam)
                else:
                    cw = interp == 2
                    if self.src_quadrant != "multi" and same_src:
                        self.src_x, self.src_y = new_sx, new_sy
                        self.src_last_op = 1
                        return
                    csx, csy, full = self._source_arc_center(
                        old_sx, old_sy, new_sx, new_sy, i_off, j_off, cw
                    )
                    if not full and tx == stx and ty == sty:
                        parts = self._collapsed_arc_split(
                            old_sx, old_sy, new_sx, new_sy, csx, csy, cw
                        )
                        for _sp, _ep, _cp in parts:
                            ncx, ncy = _tune_arc_center(
                                _sp[0], _sp[1], _ep[0], _ep[1],
                                _cp[0], _cp[1], 3,
                            )
                            if ncx == _sp[0] and ncy == _sp[1]:
                                self._emit_custom_capsule_region(
                                    _sp[0], _sp[1], _ep[0], _ep[1], diam
                                )
                            else:
                                self._emit_custom_arc_stroke_region(
                                    _sp[0], _sp[1], _ep[0], _ep[1],
                                    ncx, ncy, cw, diam
                                )
                        self.out_x, self.out_y = tx, ty
                        self.src_x, self.src_y = new_sx, new_sy
                        self.src_last_op = 1
                        return
                    ncx, ncy = _tune_arc_center(
                        stx, sty, tx, ty,
                        self._to_target(csx, "x"), self._to_target(csy, "y"), 3,
                    )
                    if ncx == stx and ncy == sty:
                        self._emit_custom_capsule_region(stx, sty, tx, ty, diam)
                    else:
                        self._emit_custom_arc_stroke_region(
                            stx, sty, tx, ty, ncx, ncy, cw, diam
                        )
                self.out_x, self.out_y = tx, ty
            else:
                self._ensure_graphics_started()
                if not self.out_point_defined:
                    self._write_out(f"X{stx}Y{sty}D02*")
                    self.out_x, self.out_y = stx, sty
                    self.out_point_defined = True
                if self.src_aperture > 0:
                    self._ensure_out_aperture(self.src_aperture)
                if interp == 1:
                    if self.out_mode != 1:
                        self._write_out("G01*")
                        self.out_mode = 1
                    if tx != self.out_x or ty != self.out_y:
                        self._write_out(f"X{tx}Y{ty}D01*")
                else:
                    cw = interp == 2
                    if self.src_quadrant != "multi" and same_src:
                        self.src_x, self.src_y = new_sx, new_sy
                        self.src_last_op = 1
                        return
                    csx, csy, full = self._source_arc_center(
                        old_sx, old_sy, new_sx, new_sy, i_off, j_off, cw
                    )
                    if not full and tx == stx and ty == sty:
                        parts = self._collapsed_arc_split(
                            old_sx, old_sy, new_sx, new_sy, csx, csy, cw
                        )
                        target_mode = 2 if cw else 3
                        for _sp, _ep, _cp in parts:
                            ncx, ncy = _tune_arc_center(
                                _sp[0], _sp[1], _ep[0], _ep[1],
                                _cp[0], _cp[1], 10**9,
                            )
                            io, jo = ncx - _sp[0], ncy - _sp[1]
                            if io == 0 and jo == 0:
                                if self.out_mode != 1:
                                    self._write_out("G01*")
                                    self.out_mode = 1
                                if _ep[0] != self.out_x or _ep[1] != self.out_y:
                                    self._write_out(f"X{_ep[0]}Y{_ep[1]}D01*")
                            else:
                                if self.out_mode != target_mode:
                                    self._write_out("G02*" if cw else "G03*")
                                    self.out_mode = target_mode
                                self._write_out(
                                    f"X{_ep[0]}Y{_ep[1]}I{io}J{jo}D01*"
                                )
                            self.out_x, self.out_y = _ep
                        self.out_x, self.out_y = tx, ty
                        self.src_x, self.src_y = new_sx, new_sy
                        self.src_last_op = 1
                        return
                    ncx, ncy = _tune_arc_center(
                        stx, sty, tx, ty,
                        self._to_target(csx, "x"), self._to_target(csy, "y"), 10**9,
                    )
                    io, jo = ncx - stx, ncy - sty
                    if io == 0 and jo == 0:
                        # Degenerate source arc: replace by straight segment.
                        if self.out_mode != 1:
                            self._write_out("G01*")
                            self.out_mode = 1
                        if tx != self.out_x or ty != self.out_y:
                            self._write_out(f"X{tx}Y{ty}D01*")
                    else:
                        target_mode = 2 if cw else 3
                        if self.out_mode != target_mode:
                            self._write_out("G02*" if cw else "G03*")
                            self.out_mode = target_mode
                        self._write_out(f"X{tx}Y{ty}I{io}J{jo}D01*")
                self.out_x, self.out_y = tx, ty
        self.src_x, self.src_y = new_sx, new_sy
        self.src_last_op = 1

    # ------------------------------------------------------------------
    # repeated arc-region -> Primitive-4 macro lowering
    # ------------------------------------------------------------------
    def _arc_macro_disable_template(self, t: _ArcTemplate) -> None:
        if t.disabled:
            return
        t.disabled = True
        for b in list(self._arc_buckets.values()):
            if b.template is t and b.dcode == 0:
                self._flush_arc_bucket_pending(b)
                b.disabled = True

    def _flush_arc_bucket_pending(self, b: _ArcBucket) -> None:
        pending = b.pending
        if not pending:
            return
        b.pending = []
        self._arc_pending_bytes -= sum(len(rec[2]) for rec in pending)
        ce = self.custom_emitter
        if ce is None:
            return
        if not ce.layer_header_written:
            ce.ensure_region_header()
        for _ax, _ay, raw in pending:
            if raw:
                ce.write_raw(raw)
                self.region_count += 1

    def flush_arc_macro_pending(self, layer_reset: bool = True) -> None:
        """Write buffered non-macroized regions (called at layer boundaries).

        On a layer transition all layer-scoped macroization caches are
        discarded after pending regions are written into the old layer, so a
        later layer can never emit flashes against an earlier layer's macro
        aperture or reuse its approximate arc template.
        """
        for b in list(self._arc_buckets.values()):
            self._flush_arc_bucket_pending(b)
        for b in list(self._simple_buckets.values()):
            self._flush_simple_bucket_pending(b)
        if layer_reset:
            self._arc_templates.clear()
            self._arc_buckets.clear()
            self._arc_sig_disabled.clear()
            self._simple_buckets.clear()
            self._arc_pending_bytes = 0
            self._simple_pending_bytes = 0

    def _find_free_custom_d(self, allow_gaps: bool = False) -> int:
        """Find a free output D-code without mutating allocator state."""
        used = self._used_output_dcodes
        # D10..D9999 contains 9990 slots; always keep at least one free slot
        # for the mandatory trailing zero placeholder aperture.
        if len(used) >= 9989:
            in_range = sum(1 for d in used if 10 <= d <= 9999)
            if in_range >= 9989:
                return 0
        cand = self.custom_d_counter + 1
        if 10 <= cand <= 9998 and cand not in used:
            return cand
        if not allow_gaps:
            return 0
        # Source canonical apertures (especially from chunked Stage4 output)
        # can occupy high D-codes up to D9998.  Layer-private clones and
        # online macroization reuse free gaps once the sequential cursor is
        # exhausted instead of failing; normal-range single-layer output keeps
        # the original sequential numbering byte-for-byte.
        start = max(10, self._gap_dcode_cursor + 1)
        for cand in range(start, 9999):
            if cand not in used:
                return cand
        for cand in range(10, start):
            if cand not in used:
                return cand
        return 0

    def _commit_custom_d(self, dcode: int) -> None:
        self._used_output_dcodes.add(dcode)
        if dcode == self.custom_d_counter + 1:
            self.custom_d_counter = dcode
        else:
            self._gap_dcode_cursor = dcode

    def _layer_output_aperture(self, canonical_d: int) -> int:
        """Return a D-code for *canonical_d* private to the current layer.

        The production custom Gerber convention uses disjoint aperture
        numbers per ``%LN`` sublayer.  The first layer that uses a canonical
        source aperture keeps its original D-code; later layers receive a
        cloned definition under a fresh D-code so no aperture/flash is shared
        across layer sections.
        """
        if self.defs is not None:
            canonical_d = self.defs.aliases.get(canonical_d, canonical_d)
        mapped = self._layer_aperture_map.get(canonical_d)
        if mapped is not None:
            return mapped
        if canonical_d not in self._canonical_aperture_used:
            self._canonical_aperture_used.add(canonical_d)
            self._layer_aperture_map[canonical_d] = canonical_d
            return canonical_d
        info = self.defs.defs.get(canonical_d) if self.defs is not None else None
        if info is None:
            self._layer_aperture_map[canonical_d] = canonical_d
            return canonical_d
        new_d = self._find_free_custom_d(allow_gaps=True)
        if not new_d:
            raise TargetFormatError(
                f"光圈 D 码空间不足，无法为当前图层独立分配 D{canonical_d} 的等效光圈"
            )
        if info.kind == "C":
            diam = float(info.params[0])
            self._commit_custom_d(new_d)
            self.custom_new_adds.append(
                f"%ADD{new_d}C,{_fmt_ad_custom(diam)}*%"
            )
        elif info.kind == "macro":
            new_name = f"MACRO{new_d}"
            try:
                lines = _render_macro_lines_custom(
                    new_name, info.macro_primitives
                )
            except TargetFormatError as exc:
                raise TargetFormatError(
                    f"无法为图层独立复制宏光圈 D{canonical_d}：{exc}"
                ) from exc
            self._commit_custom_d(new_d)
            self.custom_new_macros.append(lines)
            self.custom_new_adds.append(f"%ADD{new_d}{new_name}*%")
        else:
            raise TargetFormatError(
                f"光圈 D{canonical_d} 类型 {info.kind} 无法按图层独立复制"
            )
        self._layer_aperture_map[canonical_d] = new_d
        return new_d

    def _emit_arc_macro_flash(self, dcode: int, ax: int, ay: int) -> None:
        self.custom_emitter.ensure_layer()
        self._ensure_out_aperture(dcode)
        self._emit_custom_flash(ax, ay)
        self.out_x, self.out_y = ax, ay
        self.out_point_defined = True

    def _flatten_arc_template_polygon(self, t: _ArcTemplate, angle: float):
        """Return anchored mm polygon vertices (open, no duplicate closure)."""
        tol_units = self.tolerance_um * (10.0 ** self.target_dec) * 1e-3
        chord_budget = 0.12 * tol_units
        pts = t.qpts
        segs = t.qsegs
        raw: list[tuple[float, float]] = [(pts[0][0], pts[0][1])]
        for j, seg in enumerate(segs):
            sx, sy = pts[j]
            ex, ey = pts[j + 1]
            if seg is None:
                raw.append((ex, ey))
                continue
            cx, cy, cw = seg
            if sx == ex and sy == ey:
                raise TargetFormatError("整圆无法离散为单轮廓宏")
            r1 = math.hypot(sx - cx, sy - cy)
            r2 = math.hypot(ex - cx, ey - cy)
            r = 0.5 * (r1 + r2)
            if r <= 1e-9:
                raw.append((ex, ey))
                continue
            a0 = math.atan2(sy - cy, sx - cx)
            a1 = math.atan2(ey - cy, ex - cx)
            if cw:
                sweep = (a0 - a1) % (2.0 * math.pi)
            else:
                sweep = (a1 - a0) % (2.0 * math.pi)
            if sweep <= 1e-12:
                raw.append((ex, ey))
                continue
            c = 1.0 - chord_budget / r
            if c <= -1.0:
                max_step = 2.0 * math.pi
            elif c >= 1.0:
                raise TargetFormatError("宏圆弧离散容差过小")
            else:
                max_step = 2.0 * math.acos(c)
            if max_step <= 1e-7:
                raise TargetFormatError("宏圆弧离散步长过小")
            steps = max(1, int(math.ceil(sweep / max_step)))
            if steps > 512:
                raise TargetFormatError("宏圆弧离散段数过多")
            sign = -1.0 if cw else 1.0
            step = sweep / steps
            for k in range(1, steps + 1):
                if k == steps:
                    raw.append((ex, ey))
                else:
                    ang = a0 + sign * step * k
                    raw.append((cx + r * math.cos(ang), cy + r * math.sin(ang)))
        # Remove duplicate closure vertex if present.
        if len(raw) >= 2 and raw[-1] == raw[0]:
            raw.pop()
        # Collapse consecutive duplicates (float exact).
        cleaned: list[tuple[float, float]] = []
        for p in raw:
            if not cleaned or p != cleaned[-1]:
                cleaned.append(p)
        if len(cleaned) < 3:
            raise TargetFormatError("宏轮廓顶点不足")
        cs, sn = math.cos(angle), math.sin(angle)
        scale_mm = 10.0 ** (-self.target_dec)
        return [
            ((x * cs - y * sn) * scale_mm, (x * sn + y * cs) * scale_mm)
            for x, y in cleaned
        ]

    @staticmethod
    def _macro_lines_simple(lines: list[str]) -> bool:
        """Check rendered Primitive-4 lines form simple closed polygons."""
        for line in lines[1:-1]:
            if not line.startswith("4,1,"):
                return False
            fields = line[:-1].split(",")
            if len(fields) < 6 or fields[-1] != "0":
                return False
            try:
                n = int(fields[2])
            except ValueError:
                return False
            coords_s = fields[3:-1]
            if len(coords_s) != 2 * (n + 1):
                return False
            pts: list[tuple[int, int]] = []
            for k in range(0, len(coords_s), 2):
                xs = coords_s[k]
                ys = coords_s[k + 1]
                try:
                    xi = int(round(float(xs) * 1_000_000))
                    yi = int(round(float(ys) * 1_000_000))
                except ValueError:
                    return False
                pts.append((xi, yi))
            if not pts or pts[0] != pts[-1]:
                return False
            if not _polygon_is_simple(pts[:-1]):
                return False
        return True

    def _finalize_arc_bucket(self, bucket: _ArcBucket) -> bool:
        t = bucket.template
        if t.disabled:
            self._flush_arc_bucket_pending(bucket)
            bucket.disabled = True
            return False
        pending = bucket.pending
        count = len(pending)
        if count < 3:
            return False
        dcode = self._find_free_custom_d(allow_gaps=True)
        if not dcode:
            self._flush_arc_bucket_pending(bucket)
            bucket.disabled = True
            return False
        macro_name = f"MACRO{dcode}"
        try:
            prims = self._flatten_arc_template_polygon(t, bucket.angle)
            lines = _render_macro_lines_custom(macro_name, [prims])
        except TargetFormatError:
            self._arc_macro_disable_template(t)
            return False
        if not self._macro_lines_simple(lines):
            self._arc_macro_disable_template(t)
            return False
        macro_bytes = sum(len(line) + 2 for line in lines)
        region_bytes = sum(len(rec[2]) for rec in pending)
        flash_bytes = 24 * count + 9
        if region_bytes - flash_bytes <= macro_bytes:
            # Not yet profitable at this count: keep buffering instances until
            # the macro definition cost is amortised (capped to bound RAM).
            avg = region_bytes / count
            net = avg - 24.0
            if net <= 0.0:
                self._flush_arc_bucket_pending(bucket)
                bucket.disabled = True
                return False
            need = max(count + 1, int((macro_bytes + 9) / net) + 1)
            if need > 64:
                self._flush_arc_bucket_pending(bucket)
                bucket.disabled = True
                return False
            bucket.need = need
            return False
        self._commit_custom_d(dcode)
        self.custom_new_macros.append(lines)
        self.custom_new_adds.append(f"%ADD{dcode}{macro_name}*%")
        bucket.dcode = dcode
        bucket.pending = []
        self._arc_pending_bytes -= sum(len(rec[2]) for rec in pending)
        for ax, ay, _raw in pending:
            self._emit_arc_macro_flash(dcode, ax, ay)
        return True

    def _flush_simple_bucket_pending(self, b: _SimpleBucket) -> None:
        pending = b.pending
        if not pending:
            return
        b.pending = []
        ce = self.custom_emitter
        if ce is None:
            return
        if not ce.layer_header_written:
            ce.ensure_region_header()
        for _ax, _ay, raw in pending:
            if raw:
                self._simple_pending_bytes -= len(raw)
                ce.write_raw(raw)
                self.region_count += 1

    def _simple_macro_disable_bucket(self, b: _SimpleBucket) -> None:
        b.disabled = True
        self._flush_simple_bucket_pending(b)

    def _finalize_simple_bucket(self, b: _SimpleBucket) -> None:
        if b.disabled:
            return
        pending = b.pending
        count = len(pending)
        if count < b.need:
            return
        dcode = self._find_free_custom_d(allow_gaps=True)
        if not dcode:
            self._simple_macro_disable_bucket(b)
            return
        # Verify simplicity once per shape before rendering the macro.
        # key entries are relative offsets from the first vertex (including
        # the first vertex (0, 0)).
        try:
            if not _polygon_is_simple(list(b.key)):
                self._simple_macro_disable_bucket(b)
                return
        except Exception:
            self._simple_macro_disable_bucket(b)
            return
        macro_name = f"MACRO{dcode}"
        scale_mm = 10.0 ** (-self.target_dec)
        prims = [
            (dx * scale_mm, dy * scale_mm) for dx, dy in b.key
        ]
        try:
            lines = _render_macro_lines_custom(macro_name, [prims])
        except TargetFormatError:
            self._simple_macro_disable_bucket(b)
            return
        macro_bytes = sum(len(line) + 2 for line in lines)
        region_bytes = sum(len(rec[2]) for rec in pending)
        flash_bytes = 24 * count + 9
        if region_bytes - flash_bytes <= macro_bytes:
            avg = region_bytes / count
            net = avg - 24.0
            if net <= 0.0:
                self._simple_macro_disable_bucket(b)
                return
            need = max(count + 1, int((macro_bytes + 9) / net) + 1)
            if need > 64:
                self._simple_macro_disable_bucket(b)
                return
            b.need = need
            return
        self._commit_custom_d(dcode)
        self.custom_new_macros.append(lines)
        self.custom_new_adds.append(f"%ADD{dcode}{macro_name}*%")
        b.dcode = dcode
        b.pending = []
        self._simple_pending_bytes -= region_bytes
        for ax, ay, _raw in pending:
            self._emit_arc_macro_flash(dcode, ax, ay)

    def _try_simple_polygon_macro(
        self, out_bytes: bytes, seg_pts: list[tuple[int, int]]
    ) -> bool:
        if self._macro_safe:
            return False
        if not (self.custom and self._fast_region_ok):
            return False
        if len(seg_pts) < 4 or seg_pts[0] != seg_pts[-1]:
            return False
        anchor = seg_pts[0]
        verts = seg_pts[:-1]
        if len(verts) > 128:
            return False
        key = tuple((x - anchor[0], y - anchor[1]) for x, y in verts)
        b = self._simple_buckets.get(key)
        if b is None:
            if (len(self._simple_buckets) >= self._simple_bucket_limit
                    or self._simple_pending_bytes + len(out_bytes)
                    >= self._simple_pending_limit):
                return False
            b = _SimpleBucket(key, anchor, len(verts))
            self._simple_buckets[key] = b
        if b.disabled:
            return False
        if b.dcode:
            self._emit_arc_macro_flash(b.dcode, anchor[0], anchor[1])
            return True
        b.pending.append((anchor[0], anchor[1], out_bytes))
        self._simple_pending_bytes += len(out_bytes)
        if len(b.pending) >= b.need:
            old_count = len(b.pending)
            self._finalize_simple_bucket(b)
            # If finalized to a macro, pending was emitted as flashes.
            # Otherwise pending remains buffered (or was flushed by disable).
        return True

    def _try_arc_macro_region(
        self, out_bytes: bytes, pts: list[tuple[int, int]], segs: list
    ) -> bool:
        if self._macro_safe:
            return False
        if not (self.custom and self._fast_region_ok and self.tolerance_um > 0):
            return False
        if len(pts) < 4 or len(segs) != len(pts) - 1:
            return False
        for j, seg in enumerate(segs):
            if seg is not None and pts[j] == pts[j + 1]:
                return False
            if seg is None and pts[j] == pts[j + 1]:
                return False
        tol_units = self.tolerance_um * (10.0 ** self.target_dec) * 1e-3
        if tol_units < 4.0:
            return False
        sig_b = bytearray()
        for seg in segs:
            if seg is None:
                sig_b.append(0)
            else:
                sig_b.append(2 if seg[2] else 3)
        # Exact all-line polygons use the separate O(1) exact hash bucket
        # above; arc-bearing templates keep a topology-only key so
        # micro-rotated/deformed copies cannot explode the number of distinct
        # signatures (and thus the 32-template per-signature cap).
        sig = bytes(sig_b)
        if sig in self._arc_sig_disabled:
            return False
        x0, y0 = pts[0]
        x1, y1 = pts[1]
        dx, dy = x1 - x0, y1 - y0
        if dx == 0 and dy == 0:
            return False
        phi = math.atan2(dy, dx)
        if phi < 0.0:
            phi += 2.0 * math.pi
        cosf, sinf = math.cos(phi), math.sin(phi)
        qpts: list[tuple[float, float]] = []
        for x, y in pts:
            ddx = x - x0
            ddy = y - y0
            qpts.append((ddx * cosf + ddy * sinf, -ddx * sinf + ddy * cosf))
        qsegs: list = []
        for j, seg in enumerate(segs):
            if seg is None:
                qsegs.append(None)
            else:
                cx, cy, cw = seg
                cdx = cx - x0
                cdy = cy - y0
                qsegs.append((
                    cdx * cosf + cdy * sinf,
                    -cdx * sinf + cdy * cosf,
                    bool(cw),
                ))
        shape_budget = 0.55 * tol_units
        angle_budget = 0.30 * tol_units
        dev_limit = max(0.0, shape_budget - 2.0)
        dev_limit_sq = dev_limit * dev_limit
        tlist = self._arc_templates.get(sig)

        def _arc_mid(pts, segs, j):
            seg = segs[j]
            if seg is None:
                return None
            sx, sy = pts[j]
            ex, ey = pts[j + 1]
            cx, cy, cw = seg
            r = math.hypot(sx - cx, sy - cy)
            if r <= 1e-9:
                return None
            a0 = math.atan2(sy - cy, sx - cx)
            a1 = math.atan2(ey - cy, ex - cx)
            if cw:
                sweep = (a0 - a1) % (2.0 * math.pi)
                amid = a0 - 0.5 * sweep
            else:
                sweep = (a1 - a0) % (2.0 * math.pi)
                amid = a0 + 0.5 * sweep
            if sweep <= 1e-12:
                return None
            return (cx + r * math.cos(amid), cy + r * math.sin(amid))
        matched: Optional[_ArcTemplate] = None
        if tlist:
            for t in tlist:
                if t.disabled:
                    continue
                # Compare canonical points and arc centers, aborting as soon
                # as the shape budget is exceeded.
                max_dev = 0.0
                tq = t.qpts
                ok = True
                for (ax, ay), (bx, by) in zip(qpts, tq):
                    d2 = (ax - bx) * (ax - bx) + (ay - by) * (ay - by)
                    if d2 > dev_limit_sq:
                        ok = False
                        break
                    if d2 > max_dev:
                        max_dev = d2
                if not ok:
                    continue
                tsq = t.qsegs
                for qa, qb in zip(qsegs, tsq):
                    if qa is None or qb is None:
                        if qa is not qb:
                            ok = False
                            break
                        continue
                    d2 = ((qa[0] - qb[0]) ** 2 + (qa[1] - qb[1]) ** 2)
                    if d2 > dev_limit_sq:
                        ok = False
                        break
                    if d2 > max_dev:
                        max_dev = d2
                if not ok:
                    continue
                # Also verify the actual arc midpoints; this catches local
                # deformations near arc bulges that endpoints/centres miss.
                for j, qa in enumerate(qsegs):
                    if qa is None:
                        continue
                    ma = _arc_mid(qpts, qsegs, j)
                    mb = _arc_mid(t.qpts, t.qsegs, j)
                    if ma is None or mb is None:
                        continue
                    d2 = (ma[0] - mb[0]) ** 2 + (ma[1] - mb[1]) ** 2
                    if d2 > dev_limit_sq:
                        ok = False
                        break
                    if d2 > max_dev:
                        max_dev = d2
                if not ok:
                    continue
                shape_err = math.sqrt(max_dev) + 2.0
                if shape_err <= shape_budget:
                    matched = t
                    break
        if matched is None:
            if tlist is not None and len(tlist) >= 32:
                self._arc_sig_disabled.add(sig)
                return False
            # Compute a conservative maximum radius from the anchor.
            max_radius = 0.0
            for qx, qy in qpts:
                r = math.hypot(qx, qy)
                if r > max_radius:
                    max_radius = r
            for j, qs in enumerate(qsegs):
                if qs is None:
                    continue
                p0 = qpts[j]
                r = math.hypot(qs[0] - p0[0], qs[1] - p0[1])
                bound = math.hypot(qs[0], qs[1]) + r
                if bound > max_radius:
                    max_radius = bound
            if max_radius <= 1e-6:
                return False
            angle_step = 2.0 * angle_budget / max_radius
            if angle_step <= 1e-12 or angle_step > math.pi:
                return False
            matched = _ArcTemplate(sig, qpts, qsegs, max_radius, angle_step)
            if tlist is None:
                self._arc_templates[sig] = [matched]
            else:
                tlist.append(matched)
        # Deterministic bucket for this orientation.  Bucket representatives
        # are exact multiples of angle_step (rather than bin centres shifted by
        # half a step) so common axis-aligned/0-degree copies stay bit-exact;
        # worst-case orientation error is still <= half an angle step.
        b_idx = int(math.floor(phi / matched.angle_step + 0.5))
        angle_center = b_idx * matched.angle_step
        key = (id(matched), b_idx)
        bucket = self._arc_buckets.get(key)
        if bucket is None:
            if len(self._arc_buckets) >= self._arc_bucket_limit:
                return False
            bucket = _ArcBucket(matched, angle_center)
            self._arc_buckets[key] = bucket
        if bucket.disabled or matched.disabled:
            return False
        if bucket.dcode:
            self._emit_arc_macro_flash(bucket.dcode, x0, y0)
            return True
        # Bound total pending raw-region memory; when the budget is full this
        # region is emitted directly through the normal raw path instead.
        if self._arc_pending_bytes + len(out_bytes) > self._arc_pending_limit:
            return False
        # Verify orientation error + shape error stays within tolerance.
        # (Shape error was already bounded against shape_budget; bucket half
        # width contributes <= angle_budget by construction.)
        bucket.pending.append((x0, y0, out_bytes))
        self._arc_pending_bytes += len(out_bytes)
        if len(bucket.pending) >= bucket.need:
            self._finalize_arc_bucket(bucket)
        return True

    def _fast_region_block_identity_canonical(self, block: bytes):
        """Fast path for input regions already in exact canonical custom form.

        One contiguous regex pass validates syntax, bounds, arc radii,
        closure and topology signature.  If the topology signature is already
        disabled for arc macroization, the raw block is emitted unchanged
        (the same bytes the line-by-line identity path would rebuild).
        Active macroization signatures, non-canonical syntax, bad radii or
        edge cases return None and use the full path.
        """
        fast_raw = bool(
            self._macro_safe or self._package_protect_all
            or self._package_region_depth
        )
        if not fast_raw and not self._arc_sig_disabled:
            return None
        idx = block.rfind(b"G37*")
        if idx < 0:
            return None
        tail = block[idx + 4:]
        if tail not in (b"", b"\r\n"):
            return None
        out_bytes = b"G36*" + block[:idx + 4] + b"\r\n"
        parsed = _parse_canonical_region_block(
            out_bytes, need_sig=not fast_raw
        )
        if parsed is None:
            return None
        start_x, start_y, final_mode, sig, _has_arc = parsed
        if not fast_raw and (sig is None or sig not in self._arc_sig_disabled):
            return None
        ce = self.custom_emitter
        if not ce.layer_header_written:
            ce.ensure_region_header()
        ce.write_raw(out_bytes)
        self.src_x, self.src_y = start_x, start_y
        self.src_last_op = 1
        self.src_interp = final_mode
        self.out_point_defined = True
        self.region_point = (start_x, start_y)
        self.region_count += 1
        return True

    def _fast_region_block_identity(self, block: bytes) -> bool:
        """Lean identity-coordinate (FSLAX55 MM -> FSLAX55 MM) block path.

        Mirrors the pre-V17 hot loop without per-line rescaling branches so
        the common P26-style source keeps its original throughput, while
        keeping V17's integer arc-radius check, bounds guard and buffered
        writer.
        """
        canonical = self._fast_region_block_identity_canonical(block)
        if canonical is not None:
            return canonical
        if b"%" in block or b"G04" in block or b"G36*" in block:
            return False
        idx = block.rfind(b"G37*")
        if idx < 0:
            return False
        if block.count(b"D02*") != 1:
            return False
        body = block[:idx]
        lines = body.split(b"\n")
        start_x = None
        start_y = 0
        start_i = 0
        for i, line in enumerate(lines):
            line = line.strip()
            if not line:
                continue
            m = _FAST_REGION_START_RE.match(line)
            if not m:
                return False
            start_x, start_y = int(m.group(1)), int(m.group(2))
            start_i = i + 1
            break
        if start_x is None:
            return False
        if abs(start_x) >= _CUSTOM_COORD_LIMIT or abs(start_y) >= _CUSTOM_COORD_LIMIT:
            raise TargetFormatError(
                "坐标超出自定义RS-274X FSLAX55Y55 范围（±99999.99999 mm）"
            )
        cur_x, cur_y = start_x, start_y
        src_mode = 1
        pending_mode = None
        out_mode = 1
        out: list[bytes] = []
        append = out.append
        seg_pts: list[tuple[int, int]] = [(start_x, start_y)]
        seg_infos: list = []
        append(b"G36*\r\nG01X%dY%dD02*\r\n" % (start_x, start_y))
        for line in lines[start_i:]:
            line = line.strip()
            if not line:
                continue
            if line == b"G01*":
                pending_mode = 1
                continue
            if line == b"G02*":
                pending_mode = 2
                continue
            if line == b"G03*":
                pending_mode = 3
                continue
            m = _FAST_REGION_LINE_RE.match(line)
            if m is None:
                return False
            gs, xs, ys, is_, js, ds = m.groups()
            d = int(ds)
            if d != 1:
                return False
            if xs is not None:
                nx = int(xs)
                if abs(nx) >= _CUSTOM_COORD_LIMIT:
                    raise TargetFormatError(
                        "坐标超出自定义RS-274X FSLAX55Y55 范围（±99999.99999 mm）"
                    )
            else:
                nx = cur_x
            if ys is not None:
                ny = int(ys)
                if abs(ny) >= _CUSTOM_COORD_LIMIT:
                    raise TargetFormatError(
                        "坐标超出自定义RS-274X FSLAX55Y55 范围（±99999.99999 mm）"
                    )
            else:
                ny = cur_y
            has_ij = is_ is not None or js is not None
            if gs is not None:
                g = int(gs)
            elif pending_mode is not None:
                g = pending_mode
            elif has_ij:
                g = src_mode if src_mode in (2, 3) else 1
            else:
                g = 1
            if has_ij and g == 1:
                return False
            if g in (2, 3):
                io = int(is_) if is_ is not None else 0
                jo = int(js) if js is not None else 0
                if io == 0 and jo == 0:
                    if nx != cur_x or ny != cur_y:
                        if out_mode == 1:
                            append(b"X%dY%dD01*\r\n" % (nx, ny))
                        else:
                            append(b"G01X%dY%dD01*\r\n" % (nx, ny))
                        out_mode = 1
                        seg_pts.append((nx, ny))
                        seg_infos.append(None)
                    cur_x, cur_y = nx, ny
                    src_mode = g
                    pending_mode = None
                    continue
                cx, cy = cur_x + io, cur_y + jo
                r1sq = io * io + jo * jo
                dx = nx - cx
                dy = ny - cy
                r2sq = dx * dx + dy * dy
                rd = r1sq - r2sq
                rmin = r1sq if r1sq < r2sq else r2sq
                if rd * rd > 36 * rmin:
                    if abs(math.sqrt(r1sq) - math.sqrt(r2sq)) > 3.0 + 1e-9:
                        cx, cy = _tune_arc_center(
                            cur_x, cur_y, nx, ny, cx, cy, 3
                        )
                        io = cx - cur_x
                        jo = cy - cur_y
                        if io == 0 and jo == 0:
                            if nx != cur_x or ny != cur_y:
                                if out_mode == 1:
                                    append(b"X%dY%dD01*\r\n" % (nx, ny))
                                else:
                                    append(b"G01X%dY%dD01*\r\n" % (nx, ny))
                                out_mode = 1
                                seg_pts.append((nx, ny))
                                seg_infos.append(None)
                            cur_x, cur_y = nx, ny
                            src_mode = g
                            pending_mode = None
                            continue
                append(
                    b"G0%dX%dY%dI%dJ%dD01*\r\n"
                    % (g, nx, ny, io, jo)
                )
                seg_pts.append((nx, ny))
                seg_infos.append((cx, cy, g == 2))
                out_mode = g
                src_mode = g
                cur_x, cur_y = nx, ny
            else:
                if nx != cur_x or ny != cur_y:
                    if out_mode == 1:
                        append(b"X%dY%dD01*\r\n" % (nx, ny))
                    else:
                        append(b"G01X%dY%dD01*\r\n" % (nx, ny))
                    out_mode = 1
                    seg_pts.append((nx, ny))
                    seg_infos.append(None)
                    cur_x, cur_y = nx, ny
                src_mode = 1
            pending_mode = None
        src_end = (cur_x, cur_y)
        if (cur_x, cur_y) != (start_x, start_y):
            if out_mode == 1:
                append(b"X%dY%dD01*\r\n" % (start_x, start_y))
            else:
                append(b"G01X%dY%dD01*\r\n" % (start_x, start_y))
            out_mode = 1
            seg_pts.append((start_x, start_y))
            seg_infos.append(None)
        append(b"G37*\r\n")
        out_bytes = b"".join(out)
        handled_macro = False
        all_line = not seg_infos or all(info is None for info in seg_infos)
        if not self._package_region_depth and not self._package_protect_all:
            if all_line:
                handled_macro = self._try_simple_polygon_macro(out_bytes, seg_pts)
            elif self._arc_macro_enabled:
                handled_macro = self._try_arc_macro_region(
                    out_bytes, seg_pts, seg_infos
                )
        if not handled_macro:
            ce = self.custom_emitter
            if not ce.layer_header_written:
                ce.ensure_region_header()
            ce.write_raw(out_bytes)
        self.src_x, self.src_y = src_end
        self.src_last_op = 1
        self.src_interp = src_mode
        self.out_point_defined = True
        self.region_point = (start_x, start_y)
        self.region_count += 1
        return True

    def _reject_nested_region_block(self, block: bytes) -> None:
        if not self.custom:
            return
        d02_count = block.count(b"D02") + block.count(b"D2*")
        if d02_count <= 1:
            return
        matches = re.findall(
            rb"X([+-]?\d+)Y([+-]?\d+)D0?([12])\*", block
        )
        if not matches:
            return
        contours: list[list[tuple[int, int]]] = []
        cur: list[tuple[int, int]] = []
        for xs, ys, ds in matches:
            point = (int(xs), int(ys))
            if ds == b"2":
                if cur:
                    contours.append(cur)
                cur = [point]
            else:
                if not cur:
                    cur = [point]
                elif point != cur[-1]:
                    cur.append(point)
        if cur:
            contours.append(cur)
        if len(contours) <= 1:
            return
        boxes = []
        for pts in contours:
            if len(pts) < 2:
                continue
            xs = [p[0] for p in pts]
            ys = [p[1] for p in pts]
            boxes.append((min(xs), min(ys), max(xs), max(ys)))
        for i in range(len(boxes)):
            ax0, ay0, ax1, ay1 = boxes[i]
            for j in range(i + 1, len(boxes)):
                bx0, by0, bx1, by1 = boxes[j]
                if ax0 <= bx1 and bx0 <= ax1 and ay0 <= by1 and by0 <= ay1:
                    raise TargetFormatError(
                        "G36 区域包含嵌套或重叠轮廓（孔），自定义RS-274X "
                        "单轮廓区域无法无损表示；请改用 X1/X2/X3 或先做布尔处理"
                    )

    def _fast_region_block(self, block: bytes) -> bool:
        """Transform a whole G36..G37 block from the intermediate stream.

        Works for any custom-profile source format that uses absolute
        leading-zero integer coordinates (including FSLAX46 MM from GDS/OAS
        conversion and inch-unit LinkCAD files), rescaling coordinates into
        the fixed FSLAX55 MOMM target grid in one pass.  Returns False without
        emitting anything if the block uses any feature that needs the general
        per-statement path; the caller then replays the block through the
        normal loop.
        """
        self._reject_nested_region_block(block)
        fmt = self.src_state.format
        key = (self.src_state.unit_mm, fmt.x_dec, fmt.y_dec)
        if key != self._scale_key:
            self._scale_key = key
            self._scale_xy = (
                _scale_params(self.src_state.unit_mm, fmt.x_dec, self.target_dec),
                _scale_params(self.src_state.unit_mm, fmt.y_dec, self.target_dec),
            )
            self._conv_xy_key = None
        if key != self._conv_xy_key:
            (numx, denx), (numy, deny) = self._scale_xy
            id_xy = (numx == denx and numy == deny)
            self._conv_xy = (
                id_xy,
                None if id_xy else _axis_converter(numx, denx),
                None if id_xy else _axis_converter(numy, deny),
            )
            self._conv_xy_key = key
        id_xy, conv_x, conv_y = self._conv_xy
        if id_xy:
            return self._fast_region_block_identity(block)
        if b"%" in block or b"G04" in block or b"G36*" in block:
            return False
        idx = block.rfind(b"G37*")
        if idx < 0:
            return False
        if block.count(b"D02*") != 1:
            return False
        body = block[:idx]
        lines = body.split(b"\n")
        limit = _CUSTOM_COORD_LIMIT

        start_sx = None
        start_sy = 0
        start_i = 0
        for i, line in enumerate(lines):
            line = line.strip()
            if not line:
                continue
            m = _FAST_REGION_START_RE.match(line)
            if not m:
                return False
            start_sx, start_sy = int(m.group(1)), int(m.group(2))
            start_i = i + 1
            break
        if start_sx is None:
            return False
        if id_xy:
            if (start_sx <= -limit or start_sx >= limit
                    or start_sy <= -limit or start_sy >= limit):
                raise TargetFormatError(
                    "坐标超出自定义RS-274X FSLAX55Y55 范围（±99999.99999 mm）"
                )
            start_tx, start_ty = start_sx, start_sy
        else:
            start_tx, start_ty = conv_x(start_sx), conv_y(start_sy)
        cur_sx, cur_sy = start_sx, start_sy
        cur_tx, cur_ty = start_tx, start_ty
        src_mode = 1
        pending_mode = None
        out_mode = 1
        out: list[bytes] = []
        append = out.append
        seg_pts: list[tuple[int, int]] = [(start_tx, start_ty)]
        seg_infos: list = []
        append(b"G36*\r\nG01X%dY%dD02*\r\n" % (start_tx, start_ty))
        for line in lines[start_i:]:
            line = line.strip()
            if not line:
                continue
            if line == b"G01*":
                pending_mode = 1
                continue
            if line == b"G02*":
                pending_mode = 2
                continue
            if line == b"G03*":
                pending_mode = 3
                continue
            m = _FAST_REGION_LINE_RE.match(line)
            if m is None:
                return False
            gs, xs, ys, is_, js, ds = m.groups()
            d = int(ds)
            if d != 1:
                return False
            if xs is not None:
                src_nx = int(xs)
                if id_xy:
                    if src_nx <= -limit or src_nx >= limit:
                        raise TargetFormatError(
                            "坐标超出自定义RS-274X FSLAX55Y55 范围（±99999.99999 mm）"
                        )
                    tx = src_nx
                else:
                    tx = conv_x(src_nx)
            else:
                src_nx = cur_sx
                tx = cur_tx
            if ys is not None:
                src_ny = int(ys)
                if id_xy:
                    if src_ny <= -limit or src_ny >= limit:
                        raise TargetFormatError(
                            "坐标超出自定义RS-274X FSLAX55Y55 范围（±99999.99999 mm）"
                        )
                    ty = src_ny
                else:
                    ty = conv_y(src_ny)
            else:
                src_ny = cur_sy
                ty = cur_ty
            has_ij = is_ is not None or js is not None
            if gs is not None:
                g = int(gs)
            elif pending_mode is not None:
                g = pending_mode
            elif has_ij:
                g = src_mode if src_mode in (2, 3) else 1
            else:
                g = 1
            if has_ij and g == 1:
                return False
            if g in (2, 3):
                io = int(is_) if is_ is not None else 0
                jo = int(js) if js is not None else 0
                if io == 0 and jo == 0:
                    if tx != cur_tx or ty != cur_ty:
                        if out_mode == 1:
                            append(b"X%dY%dD01*\r\n" % (tx, ty))
                        else:
                            append(b"G01X%dY%dD01*\r\n" % (tx, ty))
                        out_mode = 1
                        seg_pts.append((tx, ty))
                        seg_infos.append(None)
                    cur_sx, cur_sy = src_nx, src_ny
                    cur_tx, cur_ty = tx, ty
                    src_mode = g
                    pending_mode = None
                    continue
                src_cx = cur_sx + io
                src_cy = cur_sy + jo
                # Endpoints that quantise together can still represent a
                # nearly-full arc; split at a representable midpoint instead
                # of silently dropping it.  Truly sub-grid arcs collapse to
                # an empty split list and are dropped as before.
                if ((src_nx != cur_sx or src_ny != cur_sy)
                        and tx == cur_tx and ty == cur_ty):
                    parts = self._collapsed_arc_split(
                        cur_sx, cur_sy, src_nx, src_ny,
                        src_cx, src_cy, g == 2,
                    )
                    if not parts:
                        cur_sx, cur_sy = src_nx, src_ny
                        src_mode = g
                        pending_mode = None
                        continue
                    for _sp, _ep, _cp in parts:
                        ncx, ncy = _tune_arc_center(
                            _sp[0], _sp[1], _ep[0], _ep[1],
                            _cp[0], _cp[1], 3,
                        )
                        tio = ncx - _sp[0]
                        tjo = ncy - _sp[1]
                        if tio == 0 and tjo == 0:
                            if _ep[0] != _sp[0] or _ep[1] != _sp[1]:
                                if out_mode == 1:
                                    append(b"X%dY%dD01*\r\n" % _ep)
                                else:
                                    append(b"G01X%dY%dD01*\r\n" % _ep)
                                out_mode = 1
                                seg_pts.append(_ep)
                                seg_infos.append(None)
                        else:
                            append(
                                b"G0%dX%dY%dI%dJ%dD01*\r\n"
                                % (g, _ep[0], _ep[1], tio, tjo)
                            )
                            seg_pts.append(_ep)
                            seg_infos.append((ncx, ncy, g == 2))
                            out_mode = g
                        cur_tx, cur_ty = _ep
                    cur_sx, cur_sy = src_nx, src_ny
                    src_mode = g
                    pending_mode = None
                    continue
                if id_xy:
                    if (src_cx <= -limit or src_cx >= limit
                            or src_cy <= -limit or src_cy >= limit):
                        raise TargetFormatError(
                            "坐标超出自定义RS-274X FSLAX55Y55 范围（±99999.99999 mm）"
                        )
                    cx, cy = src_cx, src_cy
                else:
                    cx, cy = conv_x(src_cx), conv_y(src_cy)
                tio = cx - cur_tx
                tjo = cy - cur_ty
                r1sq = tio * tio + tjo * tjo
                dx = tx - cx
                dy = ty - cy
                r2sq = dx * dx + dy * dy
                rd = r1sq - r2sq
                rmin = r1sq if r1sq < r2sq else r2sq
                # Fast integer sufficient test for |r1-r2| <= 3; fall back
                # to sqrt only for genuinely borderline/large mismatches.
                if rd * rd > 36 * rmin:
                    if abs(math.sqrt(r1sq) - math.sqrt(r2sq)) > 3.0 + 1e-9:
                        cx, cy = _tune_arc_center(
                            cur_tx, cur_ty, tx, ty, cx, cy, 3
                        )
                        tio = cx - cur_tx
                        tjo = cy - cur_ty
                        if tio == 0 and tjo == 0:
                            if tx != cur_tx or ty != cur_ty:
                                if out_mode == 1:
                                    append(b"X%dY%dD01*\r\n" % (tx, ty))
                                else:
                                    append(b"G01X%dY%dD01*\r\n" % (tx, ty))
                                out_mode = 1
                                seg_pts.append((tx, ty))
                                seg_infos.append(None)
                            cur_sx, cur_sy = src_nx, src_ny
                            cur_tx, cur_ty = tx, ty
                            src_mode = g
                            pending_mode = None
                            continue
                append(
                    b"G0%dX%dY%dI%dJ%dD01*\r\n"
                    % (g, tx, ty, tio, tjo)
                )
                seg_pts.append((tx, ty))
                seg_infos.append((cx, cy, g == 2))
                out_mode = g
                src_mode = g
                cur_sx, cur_sy = src_nx, src_ny
                cur_tx, cur_ty = tx, ty
            else:
                if tx != cur_tx or ty != cur_ty:
                    if out_mode == 1:
                        append(b"X%dY%dD01*\r\n" % (tx, ty))
                    else:
                        append(b"G01X%dY%dD01*\r\n" % (tx, ty))
                        out_mode = 1
                    seg_pts.append((tx, ty))
                    seg_infos.append(None)
                    cur_tx, cur_ty = tx, ty
                cur_sx, cur_sy = src_nx, src_ny
                src_mode = 1
            pending_mode = None
        src_end = (cur_sx, cur_sy)
        if (cur_tx, cur_ty) != (start_tx, start_ty):
            if out_mode == 1:
                append(b"X%dY%dD01*\r\n" % (start_tx, start_ty))
            else:
                append(b"G01X%dY%dD01*\r\n" % (start_tx, start_ty))
            out_mode = 1
            seg_pts.append((start_tx, start_ty))
            seg_infos.append(None)
            cur_tx, cur_ty = start_tx, start_ty
        append(b"G37*\r\n")
        out_bytes = b"".join(out)
        handled_macro = False
        all_line = not seg_infos or all(info is None for info in seg_infos)
        if not self._package_region_depth and not self._package_protect_all:
            if all_line:
                handled_macro = self._try_simple_polygon_macro(
                    out_bytes, seg_pts
                )
            elif self._arc_macro_enabled:
                handled_macro = self._try_arc_macro_region(
                    out_bytes, seg_pts, seg_infos
                )
        if not handled_macro:
            ce = self.custom_emitter
            if not ce.layer_header_written:
                ce.ensure_region_header()
            ce.write_raw(out_bytes)
        self.src_x, self.src_y = src_end
        self.src_last_op = 1
        self.src_interp = src_mode
        self.out_point_defined = True
        self.region_point = (start_tx, start_ty)
        self.region_count += 1
        return True

    def _capture_simple_region(self, reader):
        """Try to consume one G36..G37 region as a simple all-line polygon.

        Returns (captured_raw_statements, vertices_source_closed, end_point,
        interp) or None.  The caller pushes the raw statements back if the
        region is not lowered to a macro.
        """
        raw_list: list[bytes] = []
        probe = self.src_state
        cur_x, cur_y = self.src_x, self.src_y
        notation = self.src_notation
        interp = self.src_interp
        last_op = self.src_last_op
        points: list[tuple[int, int]] = []
        state_xy_set = False
        guard = 0
        while True:
            item = reader.next_statement()
            if item is None:
                return raw_list, None
            guard += 1
            raw = item[1]
            raw_list.append(raw)
            rs = raw.strip()
            if not rs:
                continue
            if rs.startswith(b"%") or rs.upper().startswith(b"G04"):
                return raw_list, None
            fp = _fast_coord_parse(rs, probe)
            if fp is not None:
                g, xv, yv, iv, jv, d = fp
                has_xy = xv is not None or yv is not None
                has_ij = iv is not None or jv is not None
            else:
                p = parse_statement(rs, probe)
                if p.unsupported or p.eof or p.comment:
                    return raw_list, None
                g, d = p.g, p.d
                xv, yv, iv, jv = p.x, p.y, p.i, p.j
                has_xy, has_ij = p.has_xy, p.has_ij
            if g == 36:
                return raw_list, None
            if g is not None:
                if g in (1, 2, 3):
                    interp = g
                elif g == 37:
                    if len(points) < 4 or points[-1] != points[0]:
                        return raw_list, None
                    return raw_list, points
                elif g in (74, 75):
                    pass
                else:
                    return raw_list, None
            if d is not None and d >= 10:
                return raw_list, None
            if d is not None and d not in (1, 2, 3):
                return raw_list, None
            if not (has_xy or has_ij or d in (1, 2, 3)):
                continue
            op = d if d in (1, 2, 3) else None
            if op is None and (has_xy or has_ij):
                op = last_op if last_op in (1, 2, 3) else 1
            nx, ny = cur_x, cur_y
            if xv is not None:
                nx = cur_x + xv if notation == "I" else xv
            if yv is not None:
                ny = cur_y + yv if notation == "I" else yv
            if op == 2:
                if d == 2:
                    last_op = 2
                cur_x, cur_y = nx, ny
                if points:
                    return raw_list, None
                points = [(cur_x, cur_y)]
                if len(points) > 128:
                    return raw_list, None
            elif op == 1:
                if d == 1:
                    last_op = 1
                if interp != 1 or has_ij or not has_xy:
                    return raw_list, None
                cur_x, cur_y = nx, ny
                points.append((cur_x, cur_y))
                if len(points) > 129:
                    return raw_list, None
            elif op == 3:
                return raw_list, None
            if guard > 260:
                return raw_list, None

    def _lower_region_to_macro(self, points: list[tuple[int, int]]) -> bool:
        if self._macro_safe or self._package_region_depth or self._package_protect_all:
            return False
        verts = points[:-1]
        tverts = [
            (self._to_target(x, "x"), self._to_target(y, "y"))
            for x, y in verts
        ]
        if not _polygon_is_simple(tverts):
            return False
        key = _canonical_polygon_key(tverts)
        if key is None:
            return False
        need = 2 if len(tverts) <= 8 else 3
        if self.macro_counts.get(key, 0) < need:
            return False
        self._check_visible_polarity()
        dcode = self.custom_macro_map.get(key)
        if dcode is None:
            # Leave one D code free for the required trailing zero placeholder.
            dcode = self._find_free_custom_d(allow_gaps=True)
            if not dcode:
                return False
            # Target-grid polygon relative to the first vertex (flash point).
            x0, y0 = tverts[0]
            scale_mm = 10.0 ** (-self.target_dec)
            prims = [
                ((px - x0) * scale_mm, (py - y0) * scale_mm)
                for px, py in tverts
            ]
            macro_name = f"MACRO{dcode}"
            try:
                lines = _render_macro_lines_custom(macro_name, [prims])
            except TargetFormatError:
                return False
            self._commit_custom_d(dcode)
            self.custom_new_macros.append(lines)
            self.custom_new_adds.append(f"%ADD{dcode}{macro_name}*%")
            self.custom_macro_map[key] = dcode
        # Emit flash at first vertex.
        tx0, ty0 = tverts[0]
        self.custom_emitter.ensure_layer()
        self._ensure_out_aperture(dcode)
        self._emit_custom_flash(tx0, ty0)
        self.out_x, self.out_y = tx0, ty0
        self.out_point_defined = True
        return True

    # ------------------------------------------------------------------
    # main loop
    # ------------------------------------------------------------------
    def run(self) -> None:
        self.out_fp = None
        tmp = None
        try:
            if self.custom:
                self.defs = _scan_definitions(
                    self.in_path, self.profile, self.cancel,
                    tolerance_um=self.tolerance_um,
                    macro_safe=self._macro_safe,
                )
                reserved_ds = [
                    d for d, _info in self.defs.defs.items()
                    if d != self.defs.placeholder_d
                    and _info.kind not in ("R", "P", "O")
                ]
                # The minimal synthetic table (when the input has no %ADD at
                # all) reserves D10 for its C aperture without adding an
                # ApertureInfo entry to defs; include all table D codes except
                # the reusable trailing placeholder.
                for _line in self.defs.table_lines:
                    if (_line.startswith("%ADD")
                            and not _line.endswith("C,0.000000*%")):
                        _m = re.match(r"^%ADD(\d+)", _line)
                        if _m:
                            reserved_ds.append(int(_m.group(1)))
                self.custom_d_counter = max(reserved_ds + [9])
                if self.custom_d_counter >= self.defs.placeholder_d:
                    # Keep new macro D codes above every existing table entry
                    # by reusing the old placeholder first when it is highest;
                    # custom_d_counter stays at the last reserved code.
                    self.custom_d_counter = max(
                        d for d in reserved_ds if d != self.defs.placeholder_d
                    ) if any(d != self.defs.placeholder_d for d in reserved_ds) else 9
                # Non-placeholder D codes already referenced by the canonical
                # aperture table.  The trailing zero placeholder is omitted
                # here so the legacy behaviour of reusing that D-code for the
                # first generated aperture remains byte-compatible.
                self._used_output_dcodes = set()
                for _line in self.defs.table_lines[:-1]:
                    _m = re.match(r"^%ADD(\d+)", _line)
                    if _m:
                        self._used_output_dcodes.add(int(_m.group(1)))
                self._gap_dcode_cursor = 9
                # Online pending/payback macroization in _fast_region_block
                # replaces the old full-file prepass for both simple all-line
                # polygons and arc-bearing regions; avoids a second full Python
                # scan of converted GDS/OAS region files.
                self.macro_counts = {}
                temp_dir = os.path.dirname(os.path.abspath(self.out_path)) or None
                self.body_fp = tempfile.TemporaryFile(
                    dir=temp_dir, buffering=1 << 20
                )
                self.out_fp = self.body_fp
                self.custom_emitter = _CustomEmitter(
                    self.body_fp, self.defs, self.profile.newline,
                    temp_dir=temp_dir,
                )
            else:
                self.out_fp = open(self.out_path, "wb", buffering=1 << 20)
                self.modern_header_lines = _scan_modern_header(
                    self.in_path, self.profile, self.cancel
                )
                self._write_out("%FSLAX46Y46*%")
                self._write_out("%MOMM*%")
                for line in self.modern_header_lines:
                    self._write_out(line)

            reader = _FastLineReader(self.in_path)
            try:
                while True:
                    from_pushback = bool(self._pushback)
                    if from_pushback:
                        raw = self._pushback.pop()
                        pos = 0
                    else:
                        item = reader.next_statement()
                        if item is None:
                            break
                        pos, raw = item
                    self.statements += 1
                    if self.statements & 0x3FF == 0:
                        self._check_cancel()
                        if self.progress_cb is not None:
                            now = time.monotonic()
                            if now - self._last_progress_at >= 0.25:
                                self._last_progress_at = now
                                p = max(self._last_progress_pos, pos)
                                self._last_progress_pos = p
                                self.progress_cb(min(p, self._progress_total), self._progress_total)
                    raw_s = raw.strip()
                    if not raw_s:
                        continue
                    if raw_s.startswith(b"%"):
                        self._handle_extended(raw_s)
                        continue
                    upper = raw_s.upper()
                    if (self.custom and not from_pushback and raw_s == b"G36*"
                            and self.macro_counts and not self.src_region):
                        captured, pts = self._capture_simple_region(reader)
                        if pts is not None and self._lower_region_to_macro(pts):
                            self.src_x, self.src_y = pts[-1]
                            self.src_last_op = 1
                            self.src_interp = 1
                            continue
                        # Not lowered: replay G36 + statements via normal path
                        # in original order (pop() takes from the list end).
                        self._pushback.extend(reversed(captured))
                        self._pushback.append(raw_s)
                        continue
                    if (self.custom and self._fast_region_ok and not from_pushback
                            and raw_s == b"G36*" and not self.src_region
                            and not self.macro_counts and self.src_state.polarity_dark
                            and hasattr(reader, "take_region_block")):
                        block = reader.take_region_block()
                        if block is not None:
                            block_stars = block.count(b"*")
                            self.statements += block_stars
                            if self._fast_region_block(block):
                                if self.statements & 0x3FF < block_stars:
                                    self._check_cancel()
                                    if self.progress_cb is not None:
                                        now = time.monotonic()
                                        if now - self._last_progress_at >= 0.25:
                                            self._last_progress_at = now
                                            p = max(self._last_progress_pos, reader.pos)
                                            self._last_progress_pos = p
                                            self.progress_cb(
                                                min(p, self._progress_total),
                                                self._progress_total,
                                            )
                                continue
                            self._pushback.extend(
                                reversed(_split_region_statements(block))
                            )
                    if upper.startswith(b"G04"):
                        if self.custom:
                            marker = (
                                raw_s[3:].strip().rstrip(b"*").strip().upper()
                            )
                            if marker == b"GERBERSLIM PACKAGE PROTECT 1":
                                self._package_protect_all = True
                                self.flush_arc_macro_pending(
                                    layer_reset=False
                                )
                                continue
                            if marker == b"GERBERSLIM PACKAGE PROTECT 0":
                                self.flush_arc_macro_pending(
                                    layer_reset=False
                                )
                                self._package_protect_all = False
                                continue
                            if marker == b"GERBERSLIM PACKAGE REGION BEGIN":
                                if self._package_region_depth == 0:
                                    self.flush_arc_macro_pending(
                                        layer_reset=False
                                    )
                                self._package_region_depth += 1
                                continue
                            if marker == b"GERBERSLIM PACKAGE REGION END":
                                if self._package_region_depth:
                                    self._package_region_depth -= 1
                                    if self._package_region_depth == 0:
                                        self.flush_arc_macro_pending(
                                            layer_reset=False
                                        )
                                continue
                        if upper.startswith(b"G04 GERBERSLIM PACKAGE "):
                            continue
                        if self.profile.allow_comments and not self.custom:
                            text = raw_s.decode("utf-8", "replace")
                            self._write_out(text)
                        continue
                    # Fast aperture selection (D10+, G54D10+) avoids the
                    # generic statement parser on flash-heavy layouts.
                    if raw_s.endswith(b"*"):
                        fast_d = None
                        if raw_s[:1] == b"D":
                            digits = raw_s[1:-1]
                            if digits.isdigit():
                                fast_d = int(digits)
                        elif raw_s.startswith(b"G54D"):
                            digits = raw_s[4:-1]
                            if digits.isdigit():
                                fast_d = int(digits)
                        if fast_d is not None and fast_d >= 10:
                            if self.src_region:
                                raise TargetFormatError("区域内不允许选择光圈")
                            if self.custom and self.defs is not None:
                                fast_d = self.defs.aliases.get(fast_d, fast_d)
                            self.src_aperture = fast_d
                            continue
                    # Normal statements: fast absolute leading-zero path
                    # avoids ParsedStatement allocation and per-axis parsing
                    # for millions of coordinate/arc lines.
                    fp = _fast_coord_parse(raw_s, self.src_state)
                    if fp is not None:
                        g, xv, yv, iv, jv, d = fp
                        has_xy = xv is not None or yv is not None
                        has_ij = iv is not None or jv is not None
                        p = None
                    else:
                        p = parse_statement(raw_s, self.src_state)
                        if p.unsupported:
                            raise TargetFormatError(
                                f"无法安全压缩/转换的语句: {p.unsupported}"
                            )
                        if p.eof:
                            self.src_eof = True
                            break
                        if p.comment:
                            if self.profile.allow_comments and not self.custom:
                                text = raw_s.decode("utf-8", "replace")
                                self._write_out(text)
                            continue
                        g = p.g
                        d = p.d
                        xv, yv, iv, jv = p.x, p.y, p.i, p.j
                        has_xy, has_ij = p.has_xy, p.has_ij
                    # Update mode/state commands.
                    if g is not None:
                        if g in (1, 2, 3):
                            self.src_interp = g
                        elif g == 36:
                            if self.src_region:
                                raise TargetFormatError("G36 区域嵌套")
                            self.src_region = True
                            self.pending_move = None
                            self.region_emitted = False
                            self.region_contour_started = False
                            self.region_open = False
                        elif g == 37:
                            if not self.src_region:
                                raise TargetFormatError("G37 没有对应 G36")
                            self.src_region = False
                            self._close_region(emit_g37=True)
                        elif g == 70:
                            self.src_state.unit_mm = 25.4
                            self.src_state.unit_name = "IN"
                            self._invalidate_scale()
                        elif g == 71:
                            self.src_state.unit_mm = 1.0
                            self.src_state.unit_name = "MM"
                            self._invalidate_scale()
                        elif g == 74:
                            if self.src_quadrant != "single":
                                self.src_quadrant = "single"
                                self._invalidate_scale()
                        elif g == 75:
                            if self.src_quadrant != "multi":
                                self.src_quadrant = "multi"
                                self._invalidate_scale()
                        elif g in (54, 55):
                            pass
                        elif g in (90, 91):
                            notation = "A" if g == 90 else "I"
                            if (self.src_notation != notation
                                    or self.src_state.format.notation != notation):
                                self.src_notation = notation
                                self.src_state.format.notation = notation
                                self._invalidate_scale()
                        elif g in (1, 2, 3):
                            pass
                        else:
                            raise TargetFormatError(f"不支持的 G 代码 G{g:02d}")
                    if d is not None and d >= 10:
                        if self.src_region:
                            raise TargetFormatError("区域内不允许选择光圈")
                        if self.custom and self.defs is not None:
                            d = self.defs.aliases.get(d, d)
                        self.src_aperture = d
                        d = None
                    if d is not None and d not in (1, 2, 3):
                        raise TargetFormatError(f"非法 D 代码 D{d}")

                    if has_xy or has_ij or d in (1, 2, 3):
                        op = d if d in (1, 2, 3) else None
                        if op is None and (has_xy or has_ij):
                            op = self.src_last_op if self.src_last_op in (1, 2, 3) else 1
                        if op not in (1, 2, 3):
                            continue
                        old_x, old_y = self.src_x, self.src_y
                        notation = self.src_notation
                        nx = old_x
                        ny = old_y
                        if xv is not None:
                            nx = old_x + xv if notation == "I" else xv
                        if yv is not None:
                            ny = old_y + yv if notation == "I" else yv
                        fast_done = False
                        if (self.custom and self._id_xform and self.src_region
                                and not from_pushback and op in (1, 2)):
                            if abs(nx) >= 10_000_000_000 or abs(ny) >= 10_000_000_000:
                                raise TargetFormatError(
                                    "坐标超出自定义RS-274X FSLAX55Y55 范围（±99999.99999 mm）"
                                )
                            if not self.src_state.polarity_dark:
                                self._check_visible_polarity()
                            if op == 2:
                                self.src_x, self.src_y = nx, ny
                                self.src_last_op = 2
                                self.pending_move = None
                                if (not self.region_contour_started
                                        and not self.region_emitted):
                                    ce = self.custom_emitter
                                    if not ce.layer_header_written:
                                        ce.ensure_region_header()
                                    ce.write_raw(
                                        f"G36*\r\nG01X{nx}Y{ny}D02*\r\n".encode("ascii")
                                    )
                                    self.region_emitted = True
                                    self.region_open = True
                                    self.region_contour_started = True
                                    self.region_contour_start = (nx, ny)
                                    self.region_point = (nx, ny)
                                    self.region_cur_mode = 1
                                    self.out_point_defined = True
                                else:
                                    self._start_contour(nx, ny)
                                fast_done = True
                            else:
                                interp = g if g in (1, 2, 3) else self.src_interp
                                if not (has_ij and not has_xy):
                                    if interp == 1:
                                        if not self.region_contour_started:
                                            self._start_contour(old_x, old_y)
                                        if nx != old_x or ny != old_y:
                                            ce = self.custom_emitter
                                            if self.region_cur_mode == 1:
                                                ce.write_raw(
                                                    f"X{nx}Y{ny}D01*\r\n".encode("ascii")
                                                )
                                            else:
                                                ce.write_raw(
                                                    f"G01X{nx}Y{ny}D01*\r\n".encode("ascii")
                                                )
                                                self.region_cur_mode = 1
                                            self.region_point = (nx, ny)
                                        self.src_x, self.src_y = nx, ny
                                        self.src_last_op = 1
                                    else:
                                        same_src = old_x == nx and old_y == ny
                                        if self.src_quadrant != "multi" and same_src:
                                            self.src_x, self.src_y = nx, ny
                                            self.src_last_op = 1
                                        else:
                                            cw = interp == 2
                                            if self.src_quadrant == "multi":
                                                csx, csy = old_x + (iv or 0), old_y + (jv or 0)
                                                full = same_src
                                            else:
                                                from .geometry import resolve_arc_center
                                                csx, csy = resolve_arc_center(
                                                    old_x, old_y, nx, ny,
                                                    iv or 0, jv or 0, cw, False,
                                                )
                                                full = False
                                            if not full and nx == old_x and ny == old_y:
                                                self.src_x, self.src_y = nx, ny
                                                self.src_last_op = 1
                                            else:
                                                if not self.region_contour_started:
                                                    self._start_contour(old_x, old_y)
                                                r1 = math.hypot(csx - old_x, csy - old_y)
                                                r2 = math.hypot(nx - csx, ny - csy)
                                                if abs(r1 - r2) > 3.0:
                                                    csx, csy = _tune_arc_center(
                                                        old_x, old_y, nx, ny, csx, csy, 3
                                                    )
                                                io = csx - old_x
                                                jo = csy - old_y
                                                ce = self.custom_emitter
                                                if io == 0 and jo == 0:
                                                    if nx != old_x or ny != old_y:
                                                        if self.region_cur_mode == 1:
                                                            ce.write_raw(
                                                                f"X{nx}Y{ny}D01*\r\n".encode("ascii")
                                                            )
                                                        else:
                                                            ce.write_raw(
                                                                f"G01X{nx}Y{ny}D01*\r\n".encode("ascii")
                                                            )
                                                            self.region_cur_mode = 1
                                                        self.region_point = (nx, ny)
                                                else:
                                                    ce.write_raw(
                                                        f"{'G02' if cw else 'G03'}X{nx}Y{ny}I{io}J{jo}D01*\r\n".encode("ascii")
                                                    )
                                                    self.region_cur_mode = 2 if cw else 3
                                                    self.region_point = (nx, ny)
                                                self.src_x, self.src_y = nx, ny
                                                self.src_last_op = 1
                                    fast_done = True
                        if fast_done:
                            continue
                        if op == 2:
                            self._handle_move(old_x, old_y, nx, ny)
                        elif op == 3:
                            if self.src_region:
                                raise TargetFormatError("区域内不允许 D03 闪光")
                            tx, ty = self._to_target(nx, "x"), self._to_target(ny, "y")
                            self.src_x, self.src_y = nx, ny
                            self._handle_flash(tx, ty)
                        elif op == 1:
                            interp = g if g in (1, 2, 3) else self.src_interp
                            self._handle_draw(
                                old_x, old_y, nx, ny, interp,
                                iv or 0, jv or 0,
                            )
                    # Standalone G75/G01 etc already handled above.
            finally:
                reader.close()

            # Close any still-open region leniently (should not occur in valid input).
            if self.src_region and self.region_emitted:
                self._close_region(emit_g37=True)
            if self.custom:
                self.flush_arc_macro_pending(layer_reset=False)
                self.custom_emitter.finish()
                self._write_out("M02*")
                self.out_fp.flush()
                # Assemble final custom file: canonical header + macros +
                # aperture table (new macro apertures before placeholder) +
                # G75 + already formatted body (GBK/CRLF).
                table = list(self.defs.table_lines)
                placeholder_line = table[-1] if table else ""
                macros = list(self.defs.macros_lines) + list(self.custom_new_macros)
                def _add_sort_key(line: str):
                    m = re.match(r"^%ADD(\d+)([A-Za-z])", line)
                    if not m:
                        return (2, 0)
                    kind = 0 if m.group(2).upper() == "C" else 1
                    return (kind, int(m.group(1)))
                adds = sorted(
                    table[:-1] + list(self.custom_new_adds),
                    key=_add_sort_key,
                )
                if self.custom_new_adds:
                    used_final = set(self._used_output_dcodes)
                    max_code = max(used_final, default=9)
                    if max_code < 9999:
                        placeholder_d = max_code + 1
                    else:
                        placeholder_d = next(
                            (
                                d for d in range(10, 10000)
                                if d not in used_final
                            ),
                            0,
                        )
                    if not placeholder_d:
                        raise TargetFormatError(
                            "光圈 D 码空间不足，无法安排零尺寸占位光圈"
                        )
                    table_placeholder = (
                        f"%ADD{placeholder_d}C,0.000000*%"
                    )
                else:
                    table_placeholder = placeholder_line
                with open(self.out_path, "wb", buffering=1 << 20) as final_fp:
                    def wline(text: str):
                        data = (text + self.profile.newline)
                        final_fp.write(
                            data.encode("ascii") if data.isascii()
                            else data.encode("gbk")
                        )
                    wline("%FSLAX55Y55*MOMM*%")
                    wline("%IR0*IPPOS*OFA0.00000B0.00000*MIA0B0*SFA1.00000B1.00000*%")
                    for block in macros:
                        for line in block:
                            wline(line)
                    for line in adds:
                        wline(line)
                    wline(table_placeholder)
                    wline("G75*")
                    self.out_fp.seek(0)
                    while True:
                        chunk = self.out_fp.read(8 << 20)
                        if not chunk:
                            break
                        final_fp.write(chunk)
                    final_fp.flush()
            else:
                self._write_out("M02*")
                self.out_fp.flush()
                digits = 4
                if self.max_abs_coord >= 9_999_999_999:
                    digits = 5
                if self.max_abs_coord >= 99_999_999_999:
                    digits = 6
                if digits != 4:
                    self.out_fp.seek(0)
                    hdr = f"%FSLAX{digits}6Y{digits}6*%"
                    self.out_fp.write((hdr + self.profile.newline).encode("ascii"))
                    self.out_fp.seek(0, os.SEEK_END)
            if self.progress_cb is not None:
                self.progress_cb(self._progress_total, self._progress_total)
        finally:
            try:
                if self.custom_emitter is not None:
                    if self.custom_emitter.buf_fp and not self.custom_emitter.buf_fp.closed:
                        self.custom_emitter.buf_fp.close()
            except Exception:
                pass
            try:
                if self.out_fp is not None:
                    self.out_fp.close()
            except Exception:
                pass
            try:
                if self.body_fp is not None:
                    self.body_fp.close()
            except Exception:
                pass


def _tune_arc_center(
    sx: int, sy: int, ex: int, ey: int, cx: int, cy: int, max_diff: int
) -> tuple[int, int]:
    """Pick an integer centre whose start/end radii match within limits.

    Original writers often round the centre independently from endpoints, so
    when coordinates are rescaled to a different grid the radius mismatch can
    exceed the custom dialect's 3-unit rule.  Project the centre onto the
    chord's perpendicular bisector (preserving the signed sagitta/curvature)
    and search nearby integer grid points for minimal radius difference.
    """
    if max_diff >= 10 ** 8:
        return cx, cy
    dx, dy = ex - sx, ey - sy
    if dx == 0 and dy == 0:
        # Full-circle arc: start == end so both radii are identical.
        return cx, cy
    r1 = math.hypot(cx - sx, cy - sy)
    r2 = math.hypot(cx - ex, cy - ey)
    if abs(r1 - r2) <= max_diff:
        return cx, cy
    mx = (sx + ex) * 0.5
    my = (sy + ey) * 0.5
    length2 = dx * dx + dy * dy
    # Signed perpendicular distance from chord midpoint to centre, along
    # n = (-dy, dx) / |d|; this preserves arc bulge/sagitta.
    vx, vy = cx - mx, cy - my
    h = (-dy * vx + dx * vy) / math.sqrt(length2)
    inv = 1.0 / math.sqrt(length2)
    px = mx + (-dy) * inv * h
    py = my + (dx) * inv * h
    cand = set()
    base_x, base_y = int(math.floor(px)), int(math.floor(py))
    for ix in range(base_x - 2, base_x + 4):
        for iy in range(base_y - 2, base_y + 4):
            cand.add((ix, iy))
    for ix in range(cx - 2, cx + 3):
        for iy in range(cy - 2, cy + 3):
            cand.add((ix, iy))
    best = None
    best_ok = None
    for tx, ty in cand:
        rr1 = math.hypot(tx - sx, ty - sy)
        rr2 = math.hypot(tx - ex, ty - ey)
        d = abs(rr1 - rr2)
        dist_orig = abs(tx - cx) + abs(ty - cy)
        item = (d, dist_orig, tx, ty)
        if best is None or item < best:
            best = item
        if d <= max_diff:
            if best_ok is None or (dist_orig, d) < (best_ok[1], best_ok[0]):
                best_ok = item
    if best_ok is not None:
        # Prefer the closest-to-original centre among those satisfying the
        # strict radius rule, so geometry remains as close as possible.
        return best_ok[2], best_ok[3]
    return best[2], best[3]

def rewrite_gerber(
    input_path: str,
    output_path: str,
    profile_id: str = CUSTOM.id,
    *,
    cancel_event=None,
    pause_event=None,
    log_cb=None,
    progress_cb=None,
    tolerance_um: float = 0.5,
    layer_encoding: Optional[str] = None,
    macro_safe: bool = False,
) -> OutputProfile:
    profile = get_profile(profile_id)
    if output_path == input_path:
        raise TargetFormatError("目标格式化输出路径不能与中间文件相同")
    rw = _Rewriter(
        input_path, output_path, profile, cancel_event, pause_event, log_cb,
        progress_cb, tolerance_um=tolerance_um,
        layer_encoding=layer_encoding, macro_safe=macro_safe,
    )
    try:
        rw.run()
    except BaseException:
        try:
            if os.path.exists(output_path):
                os.unlink(output_path)
        except OSError:
            pass
        raise
    return profile


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

_CUSTOM_MACRO_HEAD_RE = re.compile(r"^%AMMACRO(\d+)\*$")
_CUSTOM_ADD_RE = re.compile(r"^%ADD(\d+)(C|MACRO\d+)(?:,(.*))?\*%$")
_CUSTOM_INT = r"-?\d+"
_CUSTOM_START_RE = re.compile(rf"^G01X({_CUSTOM_INT})Y({_CUSTOM_INT})D02\*$")
_CUSTOM_MOVE_RE = re.compile(rf"^(?:G01)?X({_CUSTOM_INT})Y({_CUSTOM_INT})D02\*$")
_CUSTOM_LINE_RE = re.compile(rf"^(G01)?X({_CUSTOM_INT})Y({_CUSTOM_INT})D01\*$")
_CUSTOM_ARC_RE = re.compile(
    rf"^(G02|G03)X({_CUSTOM_INT})Y({_CUSTOM_INT})"
    rf"I({_CUSTOM_INT})J({_CUSTOM_INT})D01\*$"
)
_CUSTOM_FLASH_RE = re.compile(rf"^X({_CUSTOM_INT})Y({_CUSTOM_INT})D03\*$")
_CUSTOM_SELECT_RE = re.compile(r"^G54D(\d+)\*$")
_CUSTOM_AM_COORD_RE = re.compile(r"^-?\d+\.\d{6}$")
_CUSTOM_AD_DIAM_RE = re.compile(r"^(?:0\.\d{6}|\.\d{6}|\d+\.\d{6})$")


def _custom_ad_diam_ok(text: str) -> bool:
    if not _CUSTOM_AD_DIAM_RE.match(text):
        return False
    if text.startswith("."):
        return 0.0 < float("0" + text) < 1.0
    val = float(text)
    if val == 0.0:
        return text == "0.000000"
    if 0.0 < val < 1.0:
        # Must omit the leading zero per custom spec.
        return False
    return True


_CUSTOM_START_B = re.compile(rb"^G01X(-?\d+)Y(-?\d+)D02\*$")
_CUSTOM_LINE_B = re.compile(rb"^(G01)?X(-?\d+)Y(-?\d+)D01\*$")
_CUSTOM_ARC_B = re.compile(
    rb"^(G02|G03)X(-?\d+)Y(-?\d+)I(-?\d+)J(-?\d+)D01\*$"
)
_CUSTOM_FLASH_B = re.compile(rb"^X(-?\d+)Y(-?\d+)D03\*$")
_CUSTOM_SELECT_B = re.compile(rb"^G54D(\d+)\*$")
_CUSTOM_RAW_D_B = re.compile(rb"^D\d+\*$")
_CUSTOM_AM_COORD_B = re.compile(rb"^-?\d+\.\d{6}$")
_CUSTOM_MACRO_HEAD_B = re.compile(rb"^%AMMACRO(\d+)\*$")
_CUSTOM_ADD_B = re.compile(rb"^%ADD(\d+)(C|MACRO\d+)(?:,(.*))?\*%$")


def _iter_crlf_lines(f, total: int, cancel_event, progress_cb):
    """Yield (line_no, body, ending_ok) from a file in large byte chunks.

    Fast path validates all CRLF endings with C-level bytes operations and
    only touches Python per line; the slow path reports exact malformed-line
    errors.  GBK decoding is deferred to the caller (ASCII bulk lines never
    need decoding).
    """
    line_no = 0
    consumed = 0
    buf = b""
    last_progress = 0.0
    while True:
        chunk = f.read(4 << 20)
        if not chunk:
            break
        consumed += len(chunk)
        if cancel_event is not None and cancel_event.is_set():
            raise TargetFormatError("自定义RS-274X 校验已取消")
        if progress_cb is not None:
            now = time.monotonic()
            if now - last_progress >= 0.25:
                last_progress = now
                progress_cb(consumed, total)
        buf += chunk
        cut = buf.rfind(b"\n")
        if cut < 0:
            if len(buf) > (16 << 20):
                # Very long single line/binary garbage: still report bounded.
                pass
            continue
        part = buf[:cut + 1]
        buf = buf[cut + 1:]
        # Every newline is part of CRLF iff the three C-level byte counts
        # match; this avoids allocating a multi-megabyte probe copy per chunk.
        if (part.count(b"\r\n") == part.count(b"\r")
                == part.count(b"\n")):
            # Valid CRLF chunk. part ends with \r\n.
            bodies = part[:-2].split(b"\r\n")
            for body in bodies:
                line_no += 1
                yield line_no, body, True
        else:
            # Slow diagnostic path for malformed endings.
            pos = 0
            n = len(part)
            while pos < n:
                nl = part.find(b"\n", pos)
                if nl < 0:
                    raw = part[pos:]
                    pos = n
                else:
                    raw = part[pos:nl + 1]
                    pos = nl + 1
                line_no += 1
                if raw.endswith(b"\r\n"):
                    body = raw[:-2]
                    if b"\r" in body or b"\n" in body:
                        yield line_no, body.replace(b"\r", b"").replace(b"\n", b""), False
                    else:
                        yield line_no, body, True
                else:
                    body = raw.rstrip(b"\r\n")
                    yield line_no, body, False
    if buf:
        line_no += 1
        yield line_no, buf.rstrip(b"\r\n"), False
    if progress_cb is not None:
        progress_cb(total, total)


def validate_custom_rs274x(path: str, cancel_event=None, progress_cb=None) -> TargetValidation:
    errors: list[str] = []
    statements = 0
    regions = 0

    def err(line_no: int, msg: str) -> None:
        if len(errors) < 20:
            errors.append(f"第 {line_no} 行: {msg}")

    if not os.path.isfile(path) or os.path.getsize(path) <= 0:
        raise TargetFormatError("自定义RS-274X 校验失败：输出文件为空")
    total_size = os.path.getsize(path)
    with open(path, "rb") as head_f:
        if head_f.read(3) == b"\xef\xbb\xbf":
            raise TargetFormatError("自定义RS-274X 校验失败：文件包含 UTF-8 BOM")

    macros: dict[str, int] = {}
    apertures: dict[int, tuple[str, str]] = {}
    placeholder_d = None
    saw_g75 = False
    saw_layer = False
    saw_glass = False
    saw_glass_bytes = False
    current_layer = None
    seen_layers: set[str] = set()
    expect_lpd_from = None
    in_region = False
    contour_started = False
    contour_start = (0, 0)
    cur_point = (0, 0)
    cur_mode = 1
    selected_ap = 0
    seen_aperture_use = False
    end_line = None
    last_line_no = 0
    in_macro = False
    macro_head_line = 0
    macro_name = None
    macro_prims = 0
    glass_expected = b"%LN" + "玻璃MARK".encode("gbk") + b"*%"

    try:
        with open(path, "rb") as f:
            for ln, body, ending_ok in _iter_crlf_lines(
                f, total_size, cancel_event, progress_cb
            ):
                last_line_no = ln
                if not ending_ok:
                    err(ln, "行尾必须为 CRLF (\\r\\n)")
                if not body:
                    err(ln, "不允许空行")
                    continue
                if end_line is not None:
                    err(ln, "M02* 后仍有内容")
                    continue

                # Macro body lines are consumed until a standalone '%' line.
                if in_macro:
                    if body == b"%":
                        in_macro = False
                        if macro_prims == 0:
                            err(macro_head_line, "宏定义没有图元")
                        if macro_name is not None:
                            if macro_name in macros:
                                err(
                                    macro_head_line,
                                    f"宏名重复定义: {macro_name}",
                                )
                            else:
                                macros[macro_name] = macro_prims
                        continue
                    ptext = body.decode("gbk", "replace")
                    prims = macro_prims + 1
                    macro_prims = prims
                    fields = ptext.split(",")
                    if len(fields) < 6 or fields[0] != "4" or fields[1] != "1":
                        err(ln, "宏图元必须为 Primitive 4,1")
                        continue
                    try:
                        n = int(fields[2])
                    except ValueError:
                        err(ln, "宏顶点段数非法")
                        continue
                    if not (3 <= n <= 5000) or len(fields) != 2 * n + 6:
                        err(ln, f"宏 Primitive 4 字段数/段数非法 (N={n})")
                        continue
                    coords = fields[3:-1]
                    if any(not _CUSTOM_AM_COORD_RE.match(v) for v in coords):
                        err(ln, "宏坐标必须为 6 位小数且保留前导零")
                    if coords[0] != coords[-2] or coords[1] != coords[-1]:
                        err(ln, "宏轮廓必须严格闭合 (xN==x0 且 yN==y0)")
                    if fields[-1] != "0*":
                        err(ln, "宏旋转角必须写作 0*")
                    continue

                # Header lines 1 and 2 are fixed combined blocks.
                if ln == 1:
                    if body != b"%FSLAX55Y55*MOMM*%":
                        err(ln, "第 1 行必须为 %FSLAX55Y55*MOMM*%")
                    continue
                if ln == 2:
                    if body != (
                        b"%IR0*IPPOS*OFA0.00000B0.00000*MIA0B0*SFA1.00000B1.00000*%"
                    ):
                        err(ln, "第 2 行图像参数合并头不正确")
                    continue
                # Handle the mandatory %LPD*% line following %LN.
                if expect_lpd_from is not None:
                    expect_from = expect_lpd_from
                    expect_lpd_from = None
                    if body == b"%LPD*%":
                        continue
                    err(expect_from, "%LN 后必须紧跟 %LPD*%")

                # Fast in-region line handling (99.9%+ of large region files).
                if in_region:
                    if body == b"G37*":
                        if not contour_started:
                            err(ln, "空 G36 区域")
                        elif cur_point != contour_start:
                            err(ln, "G36 轮廓未闭合到起点")
                        in_region = False
                        contour_started = False
                        regions += 1
                        continue
                    if not contour_started:
                        m = _CUSTOM_START_B.match(body)
                        if not m:
                            err(ln, "区域起始语句必须为 G01X...Y...D02*")
                            continue
                        sx_s, sy_s = m.groups()
                        cur_point = (int(sx_s), int(sy_s))
                        contour_start = cur_point
                        contour_started = True
                        cur_mode = 1
                        continue
                    if body[0] == 0x47:  # 'G': arc or explicit G01 line
                        if body.startswith(b"G01"):
                            m_line = _CUSTOM_LINE_B.match(body)
                            if m_line:
                                _gp, xs_s, ys_s = m_line.groups()
                                cur_mode = 1
                                ex, ey = int(xs_s), int(ys_s)
                                if (ex, ey) == cur_point:
                                    err(ln, "禁止零长度直线段")
                                cur_point = (ex, ey)
                                continue
                        m_arc = _CUSTOM_ARC_B.match(body)
                        if m_arc:
                            g, xs_s, ys_s, is_s, js_s = m_arc.groups()
                            ex, ey = int(xs_s), int(ys_s)
                            io, jo = int(is_s), int(js_s)
                            if io == 0 and jo == 0:
                                err(ln, "圆弧 I0J0 非法")
                            else:
                                r1sq = io * io + jo * jo
                                dx = ex - (cur_point[0] + io)
                                dy = ey - (cur_point[1] + jo)
                                r2sq = dx * dx + dy * dy
                                rd = r1sq - r2sq
                                rmin = r1sq if r1sq < r2sq else r2sq
                                # Sufficient integer test for |r1-r2| <= 3;
                                # sqrt only in the vanishingly rare fallback.
                                if rd * rd > 36 * rmin:
                                    r1 = math.sqrt(r1sq)
                                    r2 = math.sqrt(r2sq)
                                    if abs(r1 - r2) > 3.0 + 1e-9:
                                        err(ln, f"圆弧起终点半径差 {abs(r1 - r2):.2f} 超过 3 单位")
                            cur_point = (ex, ey)
                            cur_mode = 2 if g == b"G02" else 3
                            continue
                        err(ln, f"区域内部语句不符合规范: {body[:60].decode('gbk', 'replace')!r}")
                        continue
                    m_line = _CUSTOM_LINE_B.match(body)
                    if m_line:
                        gp, xs_s, ys_s = m_line.groups()
                        if gp == b"G01":
                            cur_mode = 1
                        elif cur_mode != 1:
                            err(ln, "圆弧后直线必须显式写 G01X...Y...D01*")
                        ex, ey = int(xs_s), int(ys_s)
                        if (ex, ey) == cur_point:
                            err(ln, "禁止零长度直线段")
                        cur_point = (ex, ey)
                        continue
                    err(ln, f"区域内部语句不符合规范: {body[:60].decode('gbk', 'replace')!r}")
                    continue

                # Macro start.
                if body.startswith(b"%AM"):
                    if saw_g75 or apertures or saw_layer:
                        err(ln, "%AM 宏必须位于光圈表和图形之前")
                    m = _CUSTOM_MACRO_HEAD_B.match(body)
                    if not m:
                        err(ln, "宏名必须为 %AMMACRO<D码>*")
                        macro_name = None
                    else:
                        macro_name = f"MACRO{m.group(1).decode('ascii')}"
                    in_macro = True
                    macro_head_line = ln
                    macro_prims = 0
                    continue
                if body.startswith(b"%ADD"):
                    if saw_g75 or saw_layer:
                        err(ln, "%AD 光圈表必须位于 G75*/子层之前")
                    if placeholder_d is not None:
                        err(ln, "零尺寸占位光圈必须位于光圈表末尾")
                    m = _CUSTOM_ADD_B.match(body)
                    if not m:
                        err(ln, "非法 %AD 光圈定义（仅允许 C 或 MACRO<D>）")
                        continue
                    d = int(m.group(1))
                    kind = m.group(2).decode("ascii")
                    param_b = m.group(3) or b""
                    param = param_b.decode("gbk", "replace")
                    if kind == "C":
                        if not _custom_ad_diam_ok(param):
                            err(ln, f"C 光圈直径格式不符合规范: {param!r}")
                        if float(param) == 0.0:
                            if placeholder_d is not None:
                                err(ln, "重复的零尺寸占位光圈")
                            placeholder_d = d
                        elif placeholder_d is not None:
                            err(ln, "零尺寸占位光圈必须位于光圈表末尾")
                    else:
                        md = re.match(r"^MACRO(\d+)$", kind)
                        if not md or int(md.group(1)) != d:
                            err(ln, "宏光圈名必须为 MACRO<D码> 且与 D 码一致")
                        elif kind not in macros:
                            err(ln, f"光圈 D{d} 引用了未定义的宏 {kind}")
                    if d in apertures:
                        err(ln, f"光圈 D{d} 重复定义")
                    else:
                        apertures[d] = (kind, param)
                    continue
                if body == b"G75*":
                    if saw_g75:
                        err(ln, "G75* 只能声明一次")
                    if placeholder_d is None:
                        err(ln, "光圈表末尾缺少零尺寸占位圆光圈")
                    saw_g75 = True
                    continue
                if body.startswith(b"%LN"):
                    if not saw_g75:
                        err(ln, "%LN 必须位于 G75* 之后")
                    if not body.endswith(b"*%") or len(body) < 5:
                        err(ln, "非法 %LN 子层声明")
                        continue
                    # Compare decoded GBK text to detect glass layer and
                    # avoid mojibake; raw byte equality is checked below.
                    try:
                        text_ln = body.decode("gbk")
                    except UnicodeDecodeError:
                        err(ln, "内容不是合法 GBK 编码")
                        text_ln = body.decode("gbk", "replace")
                    if text_ln == "%LN玻璃MARK*%":
                        if raw_bad_glass(body, glass_expected):
                            err(ln, "%LN玻璃MARK*% 必须是 GBK 编码字节（无 BOM）")
                        else:
                            saw_glass = True
                            saw_glass_bytes = True
                    if text_ln in seen_layers:
                        err(ln, "重复的 %LN 子层声明")
                    seen_layers.add(text_ln)
                    current_layer = text_ln
                    saw_layer = True
                    selected_ap = 0
                    seen_aperture_use = False
                    expect_lpd_from = ln
                    continue
                if body == b"%LPD*%":
                    err(ln, "多余的 %LPD*%（应紧跟 %LN）")
                    continue
                if body.startswith(b"%"):
                    try:
                        text_err = body.decode("gbk", "replace")
                    except Exception:
                        text_err = repr(body)
                    err(ln, f"自定义RS-274X 禁止扩展指令: {text_err[:50]!r}")
                    continue
                if body.startswith(b"G04"):
                    err(ln, "自定义RS-274X 禁止 G04 注释")
                    continue
                statements += 1
                if body.startswith((b"%TF", b"%TA", b"%TO", b"%TD")):
                    err(ln, "禁止 X2 属性指令")
                if body == b"%LPC*%":
                    err(ln, "自定义RS-274X 仅允许正极性 %LPD*%")
                if body.startswith((b"%LM", b"%LR", b"%LS")):
                    err(ln, "禁止光圈变换指令")
                if body == b"M02*":
                    end_line = ln
                    continue
                if not saw_g75 or not saw_layer:
                    err(ln, "图形语句必须位于 G75* 与 %LN/%LPD 之后")
                if body == b"G36*":
                    if not saw_g75 or not saw_layer:
                        err(ln, "G36 必须位于 G75*/子层声明之后")
                    if in_region:
                        err(ln, "G36 区域不能嵌套")
                        continue
                    if seen_aperture_use:
                        err(ln, "自定义RS-274X 区域必须位于光圈/Flash 使用之前")
                    in_region = True
                    contour_started = False
                    cur_mode = 1
                    continue
                if body == b"G37*":
                    err(ln, "G37 没有对应 G36")
                    continue
                m_sel = _CUSTOM_SELECT_B.match(body)
                if m_sel:
                    d = int(m_sel.group(1))
                    if d not in apertures:
                        err(ln, f"选择了未定义光圈 D{d}")
                    selected_ap = d
                    seen_aperture_use = True
                    continue
                if _CUSTOM_RAW_D_B.match(body):
                    err(ln, "光圈切换必须使用 G54D<n>* 前缀")
                    continue
                m_flash = _CUSTOM_FLASH_B.match(body)
                if m_flash:
                    if selected_ap <= 0:
                        err(ln, "D03 闪光前未选择光圈")
                    if selected_ap in apertures:
                        kind, param = apertures[selected_ap]
                        if kind == "C" and float(param) == 0.0:
                            err(ln, "零尺寸占位光圈不得被调用")
                    fx_s, fy_s = m_flash.groups()
                    cur_point = (int(fx_s), int(fy_s))
                    continue
                if _CUSTOM_LINE_B.match(body) or _CUSTOM_ARC_B.match(body):
                    err(ln, "自定义RS-274X 区域外不允许 D01 描边（仅允许 G36/G37 区域与 D03 闪光）")
                    continue
                if _CUSTOM_START_B.match(body):
                    err(ln, "自定义RS-274X 区域外不允许 D02 移动（仅允许 G36/G37 区域与 D03 闪光）")
                    continue
                text_err = body.decode("gbk", "replace")
                err(ln, f"不符合自定义RS-274X 语法的语句: {text_err[:70]!r}")

        if in_macro:
            err(macro_head_line, "宏定义缺少独占一行的结束 %")
        if expect_lpd_from is not None:
            err(expect_lpd_from, "%LN 后必须紧跟 %LPD*%")
        if last_line_no == 0:
            err(1, "没有内容")
        elif last_line_no < 2:
            err(last_line_no, "第 2 行图像参数合并头不正确")
        if end_line is None:
            err(last_line_no or 1, "缺少 M02* 文件结束指令")
        elif last_line_no != end_line:
            err(end_line, "M02* 必须是最后一行")
        if not saw_glass:
            err(last_line_no or 1, "缺少 %LN玻璃MARK*% 子层")
        elif not saw_glass_bytes:
            err(last_line_no or 1, "%LN玻璃MARK*% GBK 字节校验失败")
        if in_region:
            err(last_line_no or 1, "G36/G37 区域未闭合")
        if not saw_g75:
            err(last_line_no or 1, "缺少 G75* 多象限声明")
    finally:
        pass
    if errors:
        raise TargetFormatError(
            "自定义RS-274X 格式校验失败：\n- " + "\n- ".join(errors)
        )
    return TargetValidation(
        version="自定义RS-274X",
        compatibility="GBK/CRLF，FSLAX55Y55 MOMM，8 项硬约束与样板语句规范",
        spec_revision="自定义RS-274X Gerber 格式规范",
        statements=statements,
        regions=regions,
    )


def raw_bad_glass(body: bytes, expected: bytes) -> bool:
    return body != expected


def validate_target_file(
    path: str, profile_id: str, cancel_event=None, progress_cb=None
) -> TargetValidation:
    profile = get_profile(profile_id)
    if profile.id == CUSTOM.id:
        return validate_custom_rs274x(
            path, cancel_event=cancel_event, progress_cb=progress_cb
        )
    from .validation import validate_gerber_file

    info = validate_gerber_file(
        path, cancel_event=cancel_event, strict_profile=profile.id,
        progress_cb=progress_cb,
    )
    if profile.id == "x1":
        version = "Gerber X1 / RS-274X Extended"
        compat = "无 X2 属性/无光圈变换，100% 兼容 Gerber X1"
    elif profile.id == "x2":
        version = "Gerber X2 / RS-274X Extended"
        compat = "100% 兼容 Gerber X1/X2"
    else:
        version = "Gerber X3 / RS-274X Extended"
        compat = "含 X3 元件属性扩展，向下兼容 X2/X1"
    return TargetValidation(
        version=version,
        compatibility=compat,
        spec_revision="Ucamco Gerber Layer Format Specification 2024.05",
        statements=info.statements,
        regions=info.regions,
    )
