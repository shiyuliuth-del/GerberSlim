from __future__ import annotations

import math
import mmap
import re
from dataclasses import dataclass
from typing import Optional

from .model import GerberFormat, GraphicsState


# ---------------------------------------------------------------------------
# Fast statement reader
# ---------------------------------------------------------------------------

_WS = b" \t\r\n"


class StatementStream:
    """Iterate Gerber statements without loading the file into RAM.

    The underlying file is memory-mapped read-only.  Only the requested byte
    range is parsed; enormous files therefore do not consume physical RAM just
    by being mapped.
    """

    def __init__(self, data: mmap.mmap, start: int, end: int):
        self.data = data
        self.pos = start
        self.end = end
        self.last_start = start

    def next(self) -> Optional[tuple[int, int, bytes]]:
        data = self.data
        end = self.end
        pos = self.pos
        while pos < end and data[pos] in _WS:
            pos += 1
        if pos >= end:
            self.pos = end
            return None

        if data[pos] == 0x25:  # '%'
            close = data.find(b"%", pos + 1, end)
            if close < 0:
                # Be permissive with a truncated trailing extended command.
                close = end - 1
            stmt_end = close + 1
        else:
            close = data.find(b"*", pos, end)
            if close < 0:
                # Truncated final statement.  Preserve it; validation will warn.
                close = end - 1
                stmt_end = end
            else:
                stmt_end = close + 1

        raw = data[pos:stmt_end]
        self.pos = stmt_end
        self.last_start = pos
        return pos, stmt_end, raw


# ---------------------------------------------------------------------------
# Statement parser
# ---------------------------------------------------------------------------

# Full-match fast path for the overwhelmingly common single-line syntax.
_NORMAL_RE = re.compile(
    rb"^"
    rb"(?:G0?(?P<g>\d{1,2}))?"
    rb"(?:X(?P<x>[+-]?(?:\d+(?:\.\d*)?|\.\d+)))?"
    rb"(?:Y(?P<y>[+-]?(?:\d+(?:\.\d*)?|\.\d+)))?"
    rb"(?:I(?P<i>[+-]?(?:\d+(?:\.\d*)?|\.\d+)))?"
    rb"(?:J(?P<j>[+-]?(?:\d+(?:\.\d*)?|\.\d+)))?"
    rb"(?:D0?(?P<d>\d+))?"
    rb"$"
)

_TOKEN_RE = re.compile(rb"([A-Z])([+-]?(?:\d+(?:\.\d*)?|\.\d+))")
_FS_RE = re.compile(
    rb"FS(?:([LTD]?)([AI])(?:N\d+)?(?:G\d+)?X(\d)(\d)Y(\d)(\d)|"
    rb"([LTD]?)([AI]))"
)
_MO_RE = re.compile(rb"MO(MM|IN)")
_LP_RE = re.compile(rb"LP([DC])")
_SR_RE = re.compile(rb"SR(?:X\d+Y\d+I[+-]?(?:\d+(?:\.\d*)?|\.\d+)J[+-]?(?:\d+(?:\.\d*)?|\.\d+))?")
_ADD_RE = re.compile(rb"ADD(\d+)")
_LM_RE = re.compile(rb"LM(N|X|Y|XY)")
_LR_RE = re.compile(rb"LR(" + rb"[+-]?(?:\d+(?:\.\d*)?|\.\d+)" + rb")")
_LS_RE = re.compile(rb"LS(" + rb"[+-]?(?:\d+(?:\.\d*)?|\.\d+)" + rb")")


@dataclass(slots=True)
class ParsedStatement:
    raw_start: int = 0
    raw_end: int = 0
    g: Optional[int] = None
    d: Optional[int] = None
    x_tok: Optional[bytes] = None
    y_tok: Optional[bytes] = None
    i_tok: Optional[bytes] = None
    j_tok: Optional[bytes] = None
    x: Optional[int] = None
    y: Optional[int] = None
    i: Optional[int] = None
    j: Optional[int] = None
    has_xy: bool = False
    has_ij: bool = False
    comment: bool = False
    eof: bool = False
    malformed: bool = False
    extended: bool = False
    aperture_defined: Optional[int] = None
    unsupported: Optional[str] = None


def _strip_body(raw: bytes) -> bytes:
    s = raw.strip()
    if s.startswith(b"%"):
        if s.endswith(b"%"):
            s = s[1:-1]
        else:
            s = s[1:]
        return s.strip().rstrip(b"*").strip()
    if s.endswith(b"*"):
        s = s[:-1]
    return s.strip()


def _parse_fs(fs: bytes, state: GraphicsState) -> None:
    m = _FS_RE.match(fs)
    if not m:
        return
    if m.group(3) is not None:
        zero = (m.group(1) or b"L").decode()
        notation = (m.group(2) or b"A").decode()
        x_int, x_dec, y_int, y_dec = (int(m.group(i)) for i in range(3, 7))
        state.format = GerberFormat(zero, notation, x_int, x_dec, y_int, y_dec, True)
    else:
        # Very old FS without digit counts.  Keep the previous resolution.
        state.format.zero = (m.group(7) or b"L").decode()
        state.format.notation = (m.group(8) or b"A").decode()
        state.format.seen = True


def _apply_extended(body: bytes, state: GraphicsState, out: ParsedStatement) -> None:
    """Apply the stateful extended commands in one %...% block.

    A single extended block may contain several *-terminated commands (some
    writers combine FS/MO).  Aperture macro bodies are ignored after the AM
    declaration.
    """
    out.extended = True
    commands = body.split(b"*")
    in_macro = False
    for cmd in commands:
        cmd = cmd.strip()
        if not cmd:
            continue
        if in_macro:
            # AM body is a sequence of primitives; it ends at the end of the
            # block.  Nothing here changes graphics state.
            continue
        up = cmd.upper()
        if up.startswith(b"FS"):
            _parse_fs(up, state)
        elif up.startswith(b"MO"):
            m = _MO_RE.match(up)
            if m:
                if m.group(1) == b"MM":
                    state.unit_mm = 1.0
                    state.unit_name = "MM"
                else:
                    state.unit_mm = 25.4
                    state.unit_name = "IN"
        elif up.startswith(b"LP"):
            m = _LP_RE.match(up)
            if m:
                state.polarity_dark = m.group(1) == b"D"
        elif up.startswith(b"SR"):
            m = _SR_RE.match(up)
            if m:
                if up == b"SR":
                    state.step_repeat = False
                else:
                    state.step_repeat = True
        elif up.startswith(b"ADD"):
            m = _ADD_RE.match(up)
            if m:
                out.aperture_defined = int(m.group(1))
        elif up.startswith(b"LM"):
            m = _LM_RE.match(up)
            if m:
                state.mirror = m.group(1).decode("ascii")
        elif up.startswith(b"LR"):
            m = _LR_RE.match(up)
            if m:
                try:
                    state.rotation = float(m.group(1))
                except ValueError:
                    pass
        elif up.startswith(b"LS"):
            m = _LS_RE.match(up)
            if m:
                try:
                    value = float(m.group(1))
                    if value > 0 and math.isfinite(value):
                        state.scale = value
                except ValueError:
                    pass
        elif up.startswith(b"AM"):
            in_macro = True
        elif up.startswith(b"IF"):
            out.unsupported = "%IF (external include)"
        # IP, OF, IR, MI, SF, AS, LN, attributes and comments do not alter the
        # coordinate interpolation state we need.


_SIMPLE_RE = re.compile(
    rb"^(?:G0?([123]))?"
    rb"(?:X([+-]?\d+))?"
    rb"(?:Y([+-]?\d+))?"
    rb"(?:I([+-]?\d+))?"
    rb"(?:J([+-]?\d+))?"
    rb"D0?([123])\*$"
)
# Fastest path for the overwhelmingly common absolute leading-zero Gerber
# coordinate statement "X...Y...D01*".  Avoids optional groups and token
# bookkeeping for every vertex of multi-gigabyte path files.
_SIMPLE_XY_D_RE = re.compile(
    rb"^X([+-]?\d+)Y([+-]?\d+)D0?([123])\*$"
)


def parse_statement_fast(raw: bytes, state: GraphicsState) -> Optional[ParsedStatement]:
    """Parse the common ``X..Y..D01*`` form without decoding or upper-casing.

    Returns None when the statement is not a bare coordinate operation, so
    the caller can fall back to the full parser.
    """
    if raw == b"G36*":
        out = ParsedStatement()
        out.g = 36
        return out
    if raw == b"G37*":
        out = ParsedStatement()
        out.g = 37
        return out
    fmt = state.format
    if (fmt.seen and fmt.zero == "L" and fmt.notation == "A"
            and raw[:1] == b"X"):
        m0 = _SIMPLE_XY_D_RE.match(raw)
        if m0 is not None:
            out = ParsedStatement()
            out.x = int(m0.group(1))
            out.y = int(m0.group(2))
            out.d = int(m0.group(3))
            out.has_xy = True
            return out
    m = _SIMPLE_RE.match(raw)
    if m is None:
        return None
    fmt = state.format
    if not fmt.seen:
        return None
    out = ParsedStatement()
    g, x_tok, y_tok, i_tok, j_tok, d = m.groups()
    out.g = int(g) if g is not None else None
    out.d = int(d)
    out.x_tok = x_tok
    out.y_tok = y_tok
    out.i_tok = i_tok
    out.j_tok = j_tok
    # Leading-zero suppression with absolute notation is the overwhelmingly
    # common case; the integer token is already in file units.
    if fmt.zero == "L" and fmt.notation == "A":
        if x_tok is not None:
            out.x = int(x_tok)
        if y_tok is not None:
            out.y = int(y_tok)
        if i_tok is not None:
            out.i = int(i_tok)
        if j_tok is not None:
            out.j = int(j_tok)
    else:
        if x_tok is not None:
            out.x = fmt.parse_axis(x_tok, "x")
        if y_tok is not None:
            out.y = fmt.parse_axis(y_tok, "y")
        if i_tok is not None:
            out.i = fmt.parse_offset(i_tok, "x")
        if j_tok is not None:
            out.j = fmt.parse_offset(j_tok, "y")
    out.has_xy = x_tok is not None or y_tok is not None
    out.has_ij = i_tok is not None or j_tok is not None
    return out


def parse_statement(raw: bytes, state: GraphicsState) -> ParsedStatement:
    out = ParsedStatement()
    body = _strip_body(raw)
    if not body:
        return out

    if body.startswith(b"%"):
        body = body[1:].rstrip(b"%").strip()
    if not body:
        return out

    if body.startswith(b"%"):
        # Defensive: strip an extra percent from malformed nesting.
        body = body.strip(b"%")

    if body.startswith(b"%") or (raw.lstrip().startswith(b"%")):
        _apply_extended(body, state, out)
        return out

    up = body.upper()
    if up.startswith(b"G04"):
        out.comment = True
        return out
    if up.startswith(b"M"):
        if up.startswith((b"M02", b"M2")):
            out.eof = True
        elif up.startswith((b"M00", b"M0", b"M01", b"M1")):
            out.eof = True
        return out

    m = _NORMAL_RE.match(up)
    if m:
        g = m.group("g")
        d = m.group("d")
        out.g = int(g) if g is not None else None
        out.d = int(d) if d is not None else None
        if out.g is not None:
            # G01 is written as G1, G36 as G36.  int() covers both.
            pass
        out.x_tok = m.group("x")
        out.y_tok = m.group("y")
        out.i_tok = m.group("i")
        out.j_tok = m.group("j")
    else:
        # Slow but permissive fallback for unusual ordering/whitespace.
        tokens = _TOKEN_RE.findall(up)
        if not tokens:
            return out
        seen = set()
        for code, value in tokens:
            if code in seen and code in b"XYIJ":
                # Repeated axis token: last one wins, like most parsers.
                pass
            seen.add(code)
            try:
                if code == b"G":
                    out.g = int(float(value))
                elif code == b"D":
                    out.d = int(float(value))
                elif code == b"X":
                    out.x_tok = value
                elif code == b"Y":
                    out.y_tok = value
                elif code == b"I":
                    out.i_tok = value
                elif code == b"J":
                    out.j_tok = value
                elif code == b"M":
                    if int(float(value)) in (0, 1, 2):
                        out.eof = True
            except ValueError:
                out.malformed = True

    fmt = state.format
    if not fmt.seen and (out.x_tok or out.y_tok or out.i_tok or out.j_tok):
        out.unsupported = "missing %FS coordinate format"
    else:
        if out.x_tok is not None:
            out.x = fmt.parse_axis(out.x_tok, "x")
        if out.y_tok is not None:
            out.y = fmt.parse_axis(out.y_tok, "y")
        if out.i_tok is not None:
            out.i = fmt.parse_offset(out.i_tok, "x")
        if out.j_tok is not None:
            out.j = fmt.parse_offset(out.j_tok, "y")
    out.has_xy = out.x_tok is not None or out.y_tok is not None
    out.has_ij = out.i_tok is not None or out.j_tok is not None
    return out


def apply_statement(p: ParsedStatement, state: GraphicsState) -> None:
    """Update graphics state for a parsed normal statement."""
    if p.extended or p.comment:
        return

    g = p.g
    if g is not None:
        if g == 1:
            state.interp = 1
        elif g == 2:
            state.interp = 2
        elif g == 3:
            state.interp = 3
        elif g == 74:
            state.quadrant = "single"
        elif g == 75:
            state.quadrant = "multi"
        elif g == 36:
            state.region = True
        elif g == 37:
            state.region = False
        elif g == 70:
            state.unit_mm = 25.4
            state.unit_name = "IN"
        elif g == 71:
            state.unit_mm = 1.0
            state.unit_name = "MM"
        elif g == 90:
            state.format.notation = "A"
        elif g == 91:
            state.format.notation = "I"

    d = p.d
    op: Optional[int] = None
    if d is not None:
        if d >= 10:
            state.aperture = d
        elif d in (1, 2, 3):
            op = d
            state.last_op = d

    if p.has_xy:
        if op is None:
            # Most real-world files are explicit.  This tolerant fallback
            # matches common CAM output that omits a repeated D01.
            op = state.last_op if state.last_op in (1, 2, 3) else 1
            state.last_op = op
        new_x = state.x
        new_y = state.y
        if p.x is not None:
            new_x = state.x + p.x if state.format.notation == "I" else p.x
        if p.y is not None:
            new_y = state.y + p.y if state.format.notation == "I" else p.y
        if op in (1, 2, 3):
            state.x = new_x
            state.y = new_y



