"""Target Gerber format rewriter and profile validators for standard Gerber.

The compression engine produces an intermediate Gerber stream (or passes an
uncompressed stream in no-compress mode).  This module stream-rewrites that
file into the requested standard Gerber profile (X1, X2, or X3): fixed metric
coordinate grid, canonical header, strict single-layer semantics, syntax
normalization, and Ucamco 2024.05 conformance validation.
"""
from __future__ import annotations

import math
import mmap
import os
import re
import time
from dataclasses import dataclass, field
from typing import Optional

from . import __version__
from .gerber_io import parse_statement
from .model import GraphicsState
from .profiles import (
    DEFAULT_PROFILE_ID,
    OutputProfile,
    get_profile,
)
from .validation import _PagedReader, validate_gerber_file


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
    """In-memory statement reader for small/medium outputs (fast path)."""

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
            end = n if close < 0 else close + 1
        else:
            star = data.find(b"*", pos)
            end = n if star < 0 else star + 1
        raw = data[pos:end]
        self._pos = end
        return pos, raw

    def close(self):
        if self._fallback is not None:
            self._fallback.close()
        self._data = None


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
    kind: str  # C, R, O, P, macro
    params: tuple = ()
    macro_name: str = ""
    macro_primitives: list = field(default_factory=list)
    attrs: tuple[str, ...] = ()


@dataclass
class MacroDef:
    name: str
    primitives: list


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
            f"英寸单位宏转换暂仅支持 Primitive 4 轮廓宏，遇到图元码 {code}"
        )
    if exposure != 1:
        raise TargetFormatError("英寸单位宏转换仅允许曝光标志 1")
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
        pts.append((nums[i] * unit_mm, nums[i + 1] * unit_mm))
    if abs(rot) > 1e-12:
        rad = math.radians(rot)
        ca, sa = math.cos(rad), math.sin(rad)
        pts = [(x * ca - y * sa, x * sa + y * ca) for x, y in pts]
    if pts and pts[0] != pts[-1]:
        pts.append(pts[0])
    if len(pts) - 1 != n:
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
        first = token.split(b",", 1)[0].strip()
        if first == b"0":
            continue
        primitives.append(_parse_macro_primitive4(token, unit_mm))
    if not primitives:
        raise TargetFormatError(f"AM 宏 {name} 没有图元")
    return MacroDef(name, primitives)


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


_ADD_RE = re.compile(rb"^ADD(\d+)([A-Za-z_$.][A-Za-z0-9_$.]*)(?:,(.*))?$", re.I)


def _iter_extended_blocks(data):
    """Yield %...% blocks whose opening % starts a Gerber statement."""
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


def _is_x3_attribute(cmd: bytes) -> bool:
    up = cmd.upper()
    if up.startswith(b"TF.FILEFUNCTION") and b",COMPONENT" in up:
        return True
    if up.startswith(b"TA.APERFUNCTION") and b",COMPONENT" in up:
        return True
    if up.startswith(b"TO.C"):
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
        if len(vals) < 2:
            raise TargetFormatError("P 光圈缺少参数")
        rot = vals[2] if len(vals) >= 3 else 0.0
        parts = [_fmt_mm6(vals[0] * unit_mm), str(int(round(vals[1]))),
                 _fmt_mm6(rot)]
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
    generated_attr = f"TF.GenerationSoftware,GerberSlim,GerberSlim,{__version__}"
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
                        head = lines[0] if lines else ""
                        head2 = head[1:] if head.startswith("%") else head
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
                        if key.upper() in (b".MD5", b".GENERATIONSOFTWARE"):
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


def _wait_if_paused(pause_event, cancel_event) -> None:
    if pause_event is None:
        return
    while pause_event.is_set():
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError()
        time.sleep(0.05)


def _tune_arc_center(
    sx: int, sy: int, ex: int, ey: int, cx: int, cy: int, max_diff: int
) -> tuple[int, int]:
    """Pick an integer centre whose start/end radii match within limits."""
    if max_diff >= 10 ** 8:
        return cx, cy
    dx, dy = ex - sx, ey - sy
    if dx == 0 and dy == 0:
        return cx, cy
    r1 = math.hypot(cx - sx, cy - sy)
    r2 = math.hypot(cx - ex, cy - ey)
    if abs(r1 - r2) <= max_diff:
        return cx, cy
    mx = (sx + ex) * 0.5
    my = (sy + ey) * 0.5
    length = math.hypot(dx, dy)
    vx, vy = cx - mx, cy - my
    h = (-dy * vx + dx * vy) / length
    inv = 1.0 / length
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
        return best_ok[2], best_ok[3]
    return best[2], best[3]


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
        tolerance_um: float = 0.2,
    ):
        self.in_path = in_path
        self.out_path = out_path
        self.profile = profile
        self.cancel = cancel_event
        self.pause = pause_event
        self.log = log_cb or (lambda m: None)
        self.progress_cb = progress_cb
        self._progress_total = os.path.getsize(in_path)
        self._last_progress_at = 0.0
        self._last_progress_pos = 0
        self.tolerance_um = max(0.0, float(tolerance_um))
        self.target_dec = profile.coord_decimals
        self._scale_key = None
        self._scale_xy = None
        self._rescaling = False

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
        self.src_region = False
        self.src_eof = False

        # Output state
        self.out_fp = None
        self.out_aperture = 0
        self.out_mode = 1
        self.out_x = 0
        self.out_y = 0
        self.out_point_defined = False
        self.pending_move = None
        self.graphics_started = False
        self.region_open = False
        self.region_emitted = False
        self.region_contour_started = False
        self.region_contour_start = (0, 0)
        self.region_point = (0, 0)
        self.out_polarity_dark = True
        self.out_mirror = "N"
        self.out_rotation = 0.0
        self.out_scale = 1.0
        self.statements = 0
        self.max_abs_coord = 0
        self.modern_header_lines: list[str] = []
        # Single-layer enforcement for Gerber inputs with %LN declarations.
        self._current_ln: Optional[bytes] = None
        self._graphic_lns: set[bytes] = set()

    def _check_cancel(self) -> None:
        if self.cancel is not None and self.cancel.is_set():
            raise InterruptedError()
        _wait_if_paused(self.pause, self.cancel)

    def _invalidate_scale(self) -> None:
        self._scale_key = None
        self._scale_xy = None
        f = self.src_state.format
        self._rescaling = not (
            abs(self.src_state.unit_mm - 1.0) < 1e-9
            and f.x_dec == self.target_dec
            and f.y_dec == self.target_dec
        )

    def _record_graphic_layer(self) -> None:
        key = self._current_ln if self._current_ln is not None else b""
        if key not in self._graphic_lns:
            self._graphic_lns.add(key)
            if len(self._graphic_lns) > 1:
                raise TargetFormatError(
                    "输入 Gerber 包含多个图形图层（%LN），一张图纸只能有一层图形，"
                    "请先拆分为单层图纸"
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
            self._rescaling = not (
                abs(self.src_state.unit_mm - 1.0) < 1e-9
                and fmt.x_dec == self.target_dec
                and fmt.y_dec == self.target_dec
            )
        num, den = self._scale_xy[0 if axis == "x" else 1]
        out = _rescale(v, num, den)
        a = -out if out < 0 else out
        if a > self.max_abs_coord:
            self.max_abs_coord = a
        if a >= 1_000_000_000_000:
            raise TargetFormatError("坐标超出 Gerber 最大坐标范围")
        return out

    def _write_out(self, line: str) -> None:
        text = line + self.profile.newline
        if text.isascii():
            self.out_fp.write(text.encode("ascii"))
        else:
            self.out_fp.write(text.encode(self.profile.encoding))

    def _ensure_graphics_started(self) -> None:
        if self.graphics_started:
            return
        self._write_out("%LPD*%")
        self._write_out("G75*")
        self._write_out("G01*")
        self.out_mode = 1
        self.graphics_started = True

    def _ensure_out_aperture(self, d_new: int) -> None:
        if self.out_aperture == d_new:
            return
        self._ensure_graphics_started()
        self._write_out(f"D{d_new}*")
        self.out_aperture = d_new

    def _handle_extended(self, raw: bytes) -> None:
        s = raw.strip()
        if s.startswith(b"%"):
            s = s[1:]
        if s.endswith(b"%"):
            s = s[:-1]
        if s.lstrip().upper().startswith(b"AM"):
            return
        for cmd in s.split(b"*"):
            cmd = cmd.strip()
            if not cmd:
                continue
            up = cmd.upper()
            if up.startswith((b"FS", b"MO", b"LP", b"LM", b"LR", b"LS")):
                parse_statement(b"%" + cmd + b"*%", self.src_state)
                if up.startswith((b"FS", b"MO")):
                    self._invalidate_scale()
            if up.startswith((b"FS", b"MO")):
                if up.startswith(b"FS"):
                    self.src_notation = self.src_state.format.notation
                continue
            if up.startswith(b"LP"):
                dark = self.src_state.polarity_dark
                if dark != self.out_polarity_dark:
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
                continue
            if up.startswith(b"AB"):
                raise TargetFormatError(
                    "块光圈 (%AB) 暂不支持目标格式重写；请先展开块光圈"
                )
            if up.startswith(b"LN"):
                if self.src_region:
                    raise TargetFormatError(
                        "%LN 子层声明不允许出现在未闭合的 G36/G37 区域内"
                    )
                self._current_ln = cmd[2:].strip()
                continue
            if up.startswith(b"AD"):
                continue
            if up.startswith((b"OF", b"SF", b"IR", b"MI", b"AS", b"IN")):
                def _nums(after: int):
                    return [
                        float(x) for x in re.findall(
                            rb"[+-]?(?:\d+(?:\.\d*)?|\.\d+)", cmd[after:]
                        )
                    ]
                if up.startswith(b"IR"):
                    if any(abs(v) > 1e-12 for v in _nums(2)):
                        raise TargetFormatError("非零图像旋转 IR 不支持目标格式重写")
                elif up.startswith(b"OF"):
                    if any(abs(v) > 1e-12 for v in _nums(2)):
                        raise TargetFormatError("非零图像偏移 OF 不支持目标格式重写")
                elif up.startswith(b"SF"):
                    if any(abs(v - 1.0) > 1e-12 for v in _nums(2)):
                        raise TargetFormatError("非单位图像缩放 SF 不支持目标格式重写")
                elif up.startswith(b"MI"):
                    if any(abs(v) > 1e-12 for v in _nums(2)):
                        raise TargetFormatError("非零图像镜像 MI 不支持目标格式重写")
                elif up.startswith(b"AS"):
                    if up not in (b"ASAXBY", b"AS"):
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

    # ------------------------------------------------------------------
    # region handling
    # ------------------------------------------------------------------
    def _open_region_if_needed(self) -> None:
        if self.region_emitted:
            return
        self._record_graphic_layer()
        self._ensure_graphics_started()
        if self.out_mode != 1:
            self._write_out("G01*")
            self.out_mode = 1
        self._write_out("G36*")
        self.region_emitted = True
        self.region_contour_started = False
        self.region_open = True

    def _close_region(self, emit_g37: bool = True) -> None:
        if self.region_contour_started and emit_g37:
            self._write_out("G37*")
        self.region_open = False
        self.region_emitted = False
        self.region_contour_started = False

    def _start_contour(self, tx: int, ty: int) -> None:
        self._open_region_if_needed()
        self._write_out(f"X{tx}Y{ty}D02*")
        self.region_contour_started = True
        self.region_contour_start = (tx, ty)
        self.region_point = (tx, ty)
        self.out_point_defined = True

    def _ensure_g01_region(self) -> None:
        if self.out_mode != 1:
            self._write_out("G01*")
            self.out_mode = 1

    def _region_line(self, tx: int, ty: int) -> None:
        px, py = self.region_point
        if tx == px and ty == py:
            return
        self._ensure_g01_region()
        self._write_out(f"X{tx}Y{ty}D01*")
        self.region_point = (tx, ty)

    def _region_arc(self, tx: int, ty: int, cx: int, cy: int, cw: bool) -> None:
        px, py = self.region_point
        io = cx - px
        jo = cy - py
        if io == 0 and jo == 0:
            self._region_line(tx, ty)
            return
        gmode = 2 if cw else 3
        if self.out_mode != gmode:
            self._write_out("G02*" if cw else "G03*")
            self.out_mode = gmode
        self._write_out(f"X{tx}Y{ty}I{io}J{jo}D01*")
        self.region_point = (tx, ty)

    # ------------------------------------------------------------------
    # statement emission
    # ------------------------------------------------------------------
    def _handle_flash(self, tx: int, ty: int) -> None:
        self._record_graphic_layer()
        self.pending_move = None
        self.out_x, self.out_y = tx, ty
        self.out_point_defined = True
        self.src_last_op = 3
        d = self.src_aperture
        if d <= 0:
            raise TargetFormatError("闪光前未选择光圈")
        self._ensure_graphics_started()
        self._ensure_out_aperture(d)
        self._write_out(f"X{tx}Y{ty}D03*")

    def _handle_move(self, old_sx: int, old_sy: int, new_sx: int, new_sy: int) -> None:
        tx, ty = self._to_target(new_sx, "x"), self._to_target(new_sy, "y")
        self.src_x, self.src_y = new_sx, new_sy
        self.src_last_op = 2
        if self.src_region:
            self.pending_move = None
            self._start_contour(tx, ty)
            return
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
        return csx, csy, False

    def _collapsed_arc_split(
        self,
        old_sx: int, old_sy: int, new_sx: int, new_sy: int,
        csx: int, csy: int, cw: bool,
    ):
        """Split a non-full arc whose target endpoints quantise together."""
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
        self._record_graphic_layer()
        tx, ty = self._to_target(new_sx, "x"), self._to_target(new_sy, "y")
        stx, sty = self._to_target(old_sx, "x"), self._to_target(old_sy, "y")
        same_src = old_sx == new_sx and old_sy == new_sy
        tune_limit = 3
        if self.src_region:
            if not self.region_contour_started:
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
                            _cp[0], _cp[1], tune_limit,
                        )
                        self._region_arc(_ep[0], _ep[1], ncx, ncy, cw)
                    self.src_x, self.src_y = new_sx, new_sy
                    self.src_last_op = 1
                    return
                ncx, ncy = _tune_arc_center(
                    stx, sty, tx, ty,
                    self._to_target(csx, "x"), self._to_target(csy, "y"),
                    tune_limit,
                )
                self._region_arc(tx, ty, ncx, ncy, cw)
        else:
            if self.pending_move is not None:
                pmx, pmy = self.pending_move
                self.pending_move = None
                self._ensure_graphics_started()
                self._write_out(f"X{pmx}Y{pmy}D02*")
                if self.out_mode != 1:
                    self._write_out("G01*")
                    self.out_mode = 1
                self.out_x, self.out_y = pmx, pmy
                self.out_point_defined = True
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
                            _cp[0], _cp[1], tune_limit,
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
                    self._to_target(csx, "x"), self._to_target(csy, "y"),
                    tune_limit,
                )
                io, jo = ncx - stx, ncy - sty
                if io == 0 and jo == 0:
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
    # main loop
    # ------------------------------------------------------------------
    def run(self) -> None:
        self.out_fp = None
        try:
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
                                self.progress_cb(
                                    min(p, self._progress_total),
                                    self._progress_total,
                                )
                    raw_s = raw.strip()
                    if not raw_s:
                        continue
                    if raw_s.startswith(b"%"):
                        self._handle_extended(raw_s)
                        continue
                    upper = raw_s.upper()
                    if upper.startswith(b"G04"):
                        if self.profile.allow_comments:
                            text = raw_s.decode("utf-8", "replace")
                            self._write_out(text)
                        continue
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
                            self.src_aperture = fast_d
                            continue
                    fp = _fast_coord_parse(raw_s, self.src_state)
                    if fp is not None:
                        g, xv, yv, iv, jv, d = fp
                        has_xy = xv is not None or yv is not None
                        has_ij = iv is not None or jv is not None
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
                            if self.profile.allow_comments:
                                text = raw_s.decode("utf-8", "replace")
                                self._write_out(text)
                            continue
                        g = p.g
                        d = p.d
                        xv, yv, iv, jv = p.x, p.y, p.i, p.j
                        has_xy, has_ij = p.has_xy, p.has_ij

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
                        else:
                            raise TargetFormatError(f"不支持的 G 代码 G{g:02d}")
                    if d is not None and d >= 10:
                        if self.src_region:
                            raise TargetFormatError("区域内不允许选择光圈")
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
            finally:
                reader.close()

            if self.src_region and self.region_emitted:
                self._close_region(emit_g37=True)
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
                if self.out_fp is not None:
                    self.out_fp.close()
            except Exception:
                pass


def rewrite_gerber(
    input_path: str,
    output_path: str,
    profile_id: str = DEFAULT_PROFILE_ID,
    *,
    cancel_event=None,
    pause_event=None,
    log_cb=None,
    progress_cb=None,
    tolerance_um: float = 0.2,
) -> OutputProfile:
    profile = get_profile(profile_id)
    if output_path == input_path:
        raise TargetFormatError("目标格式化输出路径不能与中间文件相同")
    rw = _Rewriter(
        input_path, output_path, profile, cancel_event, pause_event, log_cb,
        progress_cb, tolerance_um=tolerance_um,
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


def validate_target_file(
    path: str,
    profile_id: str = DEFAULT_PROFILE_ID,
    cancel_event=None,
    progress_cb=None,
) -> TargetValidation:
    profile = get_profile(profile_id)
    info = validate_gerber_file(
        path,
        cancel_event=cancel_event,
        strict_profile=profile.id,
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
