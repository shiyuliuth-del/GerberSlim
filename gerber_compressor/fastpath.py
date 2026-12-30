from __future__ import annotations

import bisect
import ctypes
import mmap
import os
import re
import sys
from typing import Iterator

from .gerber_io import StatementStream, apply_statement, parse_statement
from .model import ChunkSpec, GraphicsState

_WIN_TRIM_COUNTER = 0


def drop_mapped_pages(data, start: int, end: int) -> None:
    """Release resident pages after a chunk on platforms that support it.

    A plain mmap of a 10 GB file accumulates every touched page in the
    process RSS.  Sequential scans would otherwise push the machine into swap
    even though the file is never loaded as a Python object.
    """
    if end <= start or getattr(data, "is_chunk_buffer", False):
        return
    fn = getattr(data, "madvise", None)
    flag = getattr(mmap, "MADV_DONTNEED", None)
    if fn is not None and flag is not None:
        try:
            page = getattr(mmap, "PAGESIZE", 4096) or 4096
            a = (start // page) * page
            b = ((end + page - 1) // page) * page
            fn(flag, a, b - a)
        except (OSError, ValueError, AttributeError):
            pass
    if sys.platform == "win32":
        # Windows has no madvise.  Trim the working set occasionally so a
        # sequential scan of a 10 GB mapping does not retain every page.
        global _WIN_TRIM_COUNTER
        _WIN_TRIM_COUNTER += 1
        if _WIN_TRIM_COUNTER % 8 == 0:
            try:
                kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
                psapi = ctypes.WinDLL("psapi", use_last_error=True)
                kernel32.GetCurrentProcess.restype = ctypes.c_void_p
                psapi.EmptyWorkingSet.argtypes = [ctypes.c_void_p]
                psapi.EmptyWorkingSet.restype = ctypes.c_int
                psapi.EmptyWorkingSet(kernel32.GetCurrentProcess())
            except Exception:
                pass


class FastPathUnsupported(RuntimeError):
    pass


# G37* ends a region.  Allow whitespace between the code and the star.
_G37_RE = re.compile(rb"G37\s*\*")
_G36_RE = re.compile(rb"G36\s*\*")
_D02_RE = re.compile(rb"D0?2\s*\*")

# Commands that change modal state.  Coordinates are deliberately excluded;
# this is what makes the producer independent of polygon size.
_G_RE = re.compile(rb"G(?:0?([123])|(7[45]))(?=[XYIJ*\s])")
_APERTURE_RE = re.compile(rb"D([1-9]\d+)\*")


def _is_statement_start(data, pos: int, lo: int = 0) -> bool:
    p = pos - 1
    while p >= lo and data[p] in b" \t\r\n":
        p -= 1
    if p < lo:
        return True
    return data[p] in (0x2A, 0x25)  # '*' or '%'


def _in_ranges(pos: int, ranges: list[tuple[int, int]]) -> bool:
    if not ranges:
        return False
    i = bisect.bisect_right(ranges, (pos, 1 << 62)) - 1
    return i >= 0 and ranges[i][0] <= pos < ranges[i][1]


_G36_SCAN_RE = re.compile(rb"%SR|%|G36\s*\*")


def _scan_region_flags(
    data,
    start: int,
    end: int,
    in_extended: bool = False,
    has_sr: bool = False,
    limit: int | None = None,
):
    """Scan a byte range for G36 regions and %SR blocks.

    `%` characters inside G04 comments or extended blocks are ignored; the
    scanner keeps the extended-block state across callers so a block split by
    a page boundary is handled correctly.
    """
    pos = start
    lo = max(0, start - 64)
    while pos < end:
        m = _G36_SCAN_RE.search(data, pos, end)
        if not m:
            break
        if limit is not None and m.start() >= limit:
            break
        tok = m.group(0)
        at_start = _is_statement_start(data, m.start(), lo)
        if tok.startswith(b"%SR"):
            if at_start and not _in_extended_at(data, m.start(), lo):
                if not _is_comment_statement(data, m.start(), lo):
                    has_sr = True
                    in_extended = True
            pos = m.end()
            continue
        if tok == b"%":
            if at_start and not _is_comment_statement(data, m.start(), lo):
                in_extended = not in_extended
            pos = m.end()
            continue
        # G36 token
        if (not in_extended and at_start
                and not _is_comment_statement(data, m.start(), lo)):
            return True, in_extended, has_sr
        pos = m.end()
    return False, in_extended, has_sr


def _find_g36_region(data, start: int, end: int) -> bool:
    found, _ext, _sr = _scan_region_flags(data, start, end, False, False)
    return found


def _find_region_end(data, start: int, size: int) -> int:
    """Find a G37 token at a statement boundary after *start*."""
    pos = start
    while pos < size:
        m = _G37_RE.search(data, pos, size)
        if not m:
            return size
        if _is_statement_start(data, m.start(), 0):
            if not _is_comment_statement(data, m.start(), 0):
                return m.end()
        pos = m.end()
    return size


def _has_region(data, start: int, end: int) -> bool:
    return _find_g36_region(data, start, end)


def contains_region_anywhere(data, size: int, progress_cb=None, block: int = 64 << 20) -> bool:
    """Scan the whole file for G36 without retaining the mapping in RSS.

    A single ``mmap.find`` over a 10 GB input faults every page and pushes the
    parent process towards the file size.  Scan in blocks and release each
    block with madvise/MADV_DONTNEED.
    """
    found, _sr = scan_gerber_features(data, size, progress_cb=progress_cb, block=block)
    return found


def scan_gerber_features(data, size: int, progress_cb=None, block: int = 64 << 20):
    """Return ``(has_g36_region, has_step_repeat)`` for the whole file."""
    pos = 0
    in_ext = False
    has_sr = False
    has_region = False
    while pos < size:
        end = min(size, pos + block)
        search_end = min(size, end + 256)
        found, in_ext, has_sr = _scan_region_flags(
            data, pos, search_end, in_ext, has_sr, limit=end
        )
        # `_scan_region_flags` processes matches starting in [pos, search_end);
        # avoid double-processing the overlap on the next page by trimming
        # matches that start at or after `end` in the next call.
        has_region = has_region or found
        if has_region:
            # Preserve the fast early exit for typical region files; %SR in a
            # later chunk is detected by iter_fast_chunks during chunk planning.
            if progress_cb is not None:
                progress_cb(size, size)
            return True, has_sr
        drop_mapped_pages(data, pos, end)
        if progress_cb is not None:
            progress_cb(end, size)
        if end >= size:
            break
        pos = end
    return has_region, has_sr


def _inside_extended(data, pos: int, lower: int) -> bool:
    """Best-effort check whether *pos* lies inside a %...% block."""
    count = 0
    p = data.rfind(b"%", lower, pos)
    while p >= lower and count < 64:
        count += 1
        p = data.rfind(b"%", lower, p)
    return (count & 1) == 1


def _in_extended_at(data, pos: int, lower: int) -> bool:
    return _inside_extended(data, pos, lower)


def _find_d02_boundary(data, start: int, size: int, min_pos: int = 0) -> int:
    """Find a safe statement start beginning with D02 after *start*."""
    pos = start
    while pos < size:
        m = _D02_RE.search(data, pos, size)
        if not m:
            return size
        # Split at the beginning of the whole statement, not in the middle of
        # "G01X...Y...D02*".
        p = m.start() - 1
        while p >= 0 and data[p] not in b"*%":
            p -= 1
        stmt = p + 1
        while stmt < m.end() and data[stmt] in b" \t\r\n":
            stmt += 1
        if stmt >= min_pos and stmt < m.end():
            seg = data[stmt:m.end()]
            up = seg[:3].upper()
            if (seg[:1] in b"GXYDMIJ" and b"%" not in seg and b"," not in seg
                    and not up.startswith(b"G04")
                    and not _inside_extended(data, stmt, max(0, min_pos - 1))):
                return stmt
        pos = m.end()
    return size

def _infer_xy(
    data,
    boundary: int,
    state: GraphicsState,
    fallback_x: int,
    fallback_y: int,
    lower: int = 0,
):
    """Recover the modal current point immediately before *boundary*.

    Only absolute notation is supported.  The last X and Y assignments are
    independent under absolute notation, so a statement that omits one axis is
    handled naturally.  Extended %...% blocks and comments are skipped and
    the most recent value for each axis is never overwritten by an older one.
    """
    if state.format.notation != "A":
        raise FastPathUnsupported("增量坐标模式暂不支持快速并行")

    x = y = None
    end = boundary
    probe = GraphicsState(format=state.format)
    lo = max(0, lower)
    attempts = 0
    while end > lo and (x is None or y is None):
        attempts += 1
        if attempts > 4096:
            # Bound backwards modal recovery for pathological files that have
            # thousands of statements without X/Y coordinates.
            raise FastPathUnsupported("无法在合理范围内恢复分块起始坐标")
        p = end - 1
        while p >= lo and data[p] in b" \t\r\n":
            p -= 1
        if p < lo:
            break
        if data[p] == 0x25:  # closing '%' of an extended block: skip it
            q = data.rfind(b"%", lo, p)
            if q < 0:
                break
            end = q
            continue
        if data[p] != 0x2A:  # trailing malformed bytes; seek previous delimiter
            prev_star = data.rfind(b"*", lo, p + 1)
            prev_pct = data.rfind(b"%", lo, p + 1)
            if prev_star < 0 and prev_pct < 0:
                break
            if prev_pct > prev_star:
                q = data.rfind(b"%", lo, prev_pct)
                if q < 0:
                    break
                end = q
                continue
            p = prev_star
        prev_star = data.rfind(b"*", lo, p)
        pct_from = prev_star + 1 if prev_star >= lo else lo
        prev_pct = data.rfind(b"%", pct_from, p)
        q = max(prev_star, prev_pct)
        stmt_start = q + 1 if q >= lo else lo
        raw = data[stmt_start:p + 1]
        ps = parse_statement(raw, probe)
        if x is None and ps.x is not None:
            x = ps.x
        if y is None and ps.y is not None:
            y = ps.y
        end = stmt_start
    if x is None:
        x = fallback_x
    if y is None:
        y = fallback_y
    return x, y

def _statement_start(data, pos: int, lo: int = 0) -> int:
    a = data.rfind(b"*", lo, pos)
    # Only search for '%' after the most recent '*': an older '%' can never
    # be the nearest delimiter.  The old code searched the whole chunk for
    # '%' on every candidate token, which becomes O(n^2) on multi-MB chunks
    # without extended blocks (e.g. 650 MB custom RS-274X files).
    search_from = a + 1 if a >= lo else lo
    b = data.rfind(b"%", search_from, pos)
    q = max(a, b)
    return q + 1 if q >= lo else lo


def _is_comment_statement(data, pos: int, lo: int = 0) -> bool:
    s = _statement_start(data, pos, lo)
    while s < pos and data[s] in b" \t\r\n":
        s += 1
    return data[s:s + 3].upper() == b"G04"


def _scan_modal(data, start: int, end: int, state: GraphicsState) -> None:
    # Extended commands are rare.  Parsing only %...% blocks avoids running a
    # multi-branch regex over every coordinate byte.
    pos = start
    extended_ranges: list[tuple[int, int]] = []
    lo_scan = max(0, start - 1)
    last_ext_unit_pos = -1
    last_ext_unit = None
    while True:
        p0 = data.find(b"%", pos, end)
        if p0 < 0:
            break
        # A '%' inside a G04 comment or not at a statement start must not
        # open an extended block (it would desynchronise all later blocks).
        if (not _is_statement_start(data, p0, lo_scan)
                or _is_comment_statement(data, p0, lo_scan)):
            pos = p0 + 1
            continue
        p1 = data.find(b"%", p0 + 1, end)
        if p1 < 0:
            break
        extended_ranges.append((p0, p1 + 1))
        block = data[p0:p1 + 1]
        p = parse_statement(block, state)
        apply_statement(p, state)
        for cmd in block[1:-1].split(b"*"):
            up = cmd.strip().upper()
            if up.startswith(b"MO"):
                if b"MM" in up[:4]:
                    last_ext_unit_pos = p1
                    last_ext_unit = (1.0, "MM")
                elif b"IN" in up[:4]:
                    last_ext_unit_pos = p1
                    last_ext_unit = (25.4, "IN")
        if state.step_repeat:
            raise FastPathUnsupported("步进重复 (SR) 暂不支持快速并行")
        pos = p1 + 1

    # Interpolation / quadrant: only the LAST valid G01/G02/G03 and G74/G75 in
    # the chunk determine the modal state at the next chunk boundary.  Scan
    # backwards with C-level rfind instead of iterating every G token in the
    # chunk (a 16 MB custom region chunk contains ~450k G tokens; the old
    # forward regex walk took ~2 s per chunk and delayed all progress).
    lo_stmt = max(0, start - 1)

    def _last_valid_g(tokens, lower: int = start):
        candidates = []
        for tok, value in tokens:
            p = data.rfind(tok, lower, end)
            if p >= lower:
                candidates.append([p, tok, value])
        while candidates:
            best_i = 0
            best_p = candidates[0][0]
            for i in range(1, len(candidates)):
                if candidates[i][0] > best_p:
                    best_p = candidates[i][0]
                    best_i = i
            p, tok, value = candidates[best_i]
            after = p + len(tok)
            boundary_ok = after < len(data) and data[after] in b"XYIJ* \t\r\n"
            if (boundary_ok
                    and _is_statement_start(data, p, lo_stmt)
                    and not (extended_ranges and _in_ranges(p, extended_ranges))
                    and not _is_comment_statement(data, p, lo_stmt)):
                return value, p
            prev = data.rfind(tok, lower, p)
            if prev < lower:
                candidates.pop(best_i)
            else:
                candidates[best_i][0] = prev
        return None

    # Interpolation: canonical G01/G02/G03 first, then legacy G1/G2/G3 only
    # in the tail after the canonical hit (or across the chunk when no
    # canonical form exists).  This stays O(1) tail scans for large files
    # while remaining exact when both spellings are mixed.
    interp_val = None
    canonical = _last_valid_g(((b"G01", 1), (b"G02", 2), (b"G03", 3)))
    if canonical is not None:
        interp_val = canonical[0]
        legacy = _last_valid_g(
            ((b"G1", 1), (b"G2", 2), (b"G3", 3)), lower=canonical[1]
        )
        if legacy is not None:
            interp_val = legacy[0]
    else:
        legacy = _last_valid_g(((b"G1", 1), (b"G2", 2), (b"G3", 3)))
        if legacy is not None:
            interp_val = legacy[0]
    if interp_val is not None:
        state.interp = interp_val

    # G7x: quadrant (G74/G75) and unit (G70/G71) are independent modal
    # commands and must each be taken from their own latest valid occurrence.
    def _last_g7(codes):
        p = data.rfind(b"G7", start, end)
        while p >= start:
            after = p + 3
            if (after < len(data) and data[p + 2] in codes
                    and data[after] in b"XYIJ* \t\r\n"
                    and _is_statement_start(data, p, lo_stmt)
                    and not (extended_ranges and _in_ranges(p, extended_ranges))
                    and not _is_comment_statement(data, p, lo_stmt)):
                return p, data[p + 2]
            p = data.rfind(b"G7", start, p)
        return None

    quad_hit = _last_g7((0x34, 0x35))
    if quad_hit is not None:
        state.quadrant = "single" if quad_hit[1] == 0x34 else "multi"
    unit_hit = _last_g7((0x30, 0x31))
    if unit_hit is not None and unit_hit[0] > last_ext_unit_pos:
        if unit_hit[1] == 0x30:
            state.unit_mm = 25.4
            state.unit_name = "IN"
        else:
            state.unit_mm = 1.0
            state.unit_name = "MM"
    elif last_ext_unit is not None:
        state.unit_mm, state.unit_name = last_ext_unit

    # Legacy absolute/incremental notation (G90/G91).  Fast chunking only
    # supports absolute coordinates; reject incremental mode across chunks.
    g9_pos = data.rfind(b"G9", start, end)
    while g9_pos >= start:
        after = g9_pos + 3
        if (after < len(data) and data[g9_pos + 2] in (0x30, 0x31)
                and data[after] in b"XYIJ* \t\r\n"
                and _is_statement_start(data, g9_pos, lo_stmt)
                and not (extended_ranges and _in_ranges(g9_pos, extended_ranges))
                and not _is_comment_statement(data, g9_pos, lo_stmt)):
            if data[g9_pos + 2] == 0x31:
                raise FastPathUnsupported("增量坐标模式暂不支持快速并行")
            break
        g9_pos = data.rfind(b"G9", start, g9_pos)

    # Aperture selections.  D01/D02/D03 don't match because the second digit
    # is zero; D10 and above do.
    ext_idx = 0
    ext_count = len(extended_ranges)
    for m in _APERTURE_RE.finditer(data, start, end):
        begin = m.start()
        # Never interpret D<digits>* text inside a %...% extended block
        # (X2 attributes such as %TO.C,D11*% or %TF.FileFunction,...,D12*%)
        # as an aperture selection.
        while ext_idx < ext_count and extended_ranges[ext_idx][1] <= begin:
            ext_idx += 1
        if ext_idx < ext_count and extended_ranges[ext_idx][0] <= begin < extended_ranges[ext_idx][1]:
            continue
        lo = max(0, start - 1)
        if _is_comment_statement(data, begin, lo):
            continue
        stmt_start = _statement_start(data, begin, lo)
        star = m.end() - 1
        if star < stmt_start:
            continue
        p = parse_statement(data[stmt_start:star + 1], state)
        if p.d is not None and p.d >= 10:
            state.aperture = p.d

    # Track the modal operation code (D01/D02/D03).  Omitting a repeated D
    # code is legal Gerber, so the last explicit operation determines how a
    # coordinate-only statement at the start of the next chunk must behave.
    def _last_valid_op(tokens, lower: int = start):
        candidates = []
        for tok, op in tokens:
            pos = data.rfind(tok, lower, end)
            if pos >= lower:
                candidates.append([pos, tok, op])
        while candidates:
            best_i = 0
            best_pos = candidates[0][0]
            for i in range(1, len(candidates)):
                if candidates[i][0] > best_pos:
                    best_pos = candidates[i][0]
                    best_i = i
            pos, tok, op = candidates[best_i]
            in_ext = False
            if extended_ranges:
                ri = bisect.bisect_right(extended_ranges, (pos, end + 1)) - 1
                if ri >= 0 and extended_ranges[ri][0] <= pos < extended_ranges[ri][1]:
                    in_ext = True
            if not in_ext and not _is_comment_statement(data, pos, lo_bound):
                return op, pos
            prev = data.rfind(tok, lower, pos)
            if prev < lower:
                candidates.pop(best_i)
            else:
                candidates[best_i][0] = prev
        return None

    lo_bound = max(0, start - 1)
    found_op = None
    canon_op = _last_valid_op(((b"D01*", 1), (b"D02*", 2), (b"D03*", 3)))
    if canon_op is not None:
        found_op = canon_op[0]
        legacy_op = _last_valid_op(
            ((b"D1*", 1), (b"D2*", 2), (b"D3*", 3)), lower=canon_op[1]
        )
        if legacy_op is not None:
            found_op = legacy_op[0]
    else:
        legacy_op = _last_valid_op(((b"D1*", 1), (b"D2*", 2), (b"D3*", 3)))
        if legacy_op is not None:
            found_op = legacy_op[0]
    if found_op is not None:
        state.last_op = found_op


def collect_aperture_ids(data, size: int) -> set[int]:
    """Collect aperture numbers from %ADD...% definitions in header blocks.

    Handles combined extended blocks such as %FS...*MO...*ADD10C,...*%.
    """
    out: set[int] = set()
    pos = 0
    while pos < size:
        p0 = data.find(b"%", pos, size)
        if p0 < 0:
            break
        p1 = data.find(b"%", p0 + 1, size)
        if p1 < 0:
            break
        block = data[p0 + 1:p1]
        for cmd in block.split(b"*"):
            cmd = cmd.strip()
            up = cmd.upper()
            if not up.startswith(b"ADD"):
                continue
            q = 3
            e = q
            while e < len(up) and 48 <= up[e] <= 57 and e - q < 10:
                e += 1
            if e > q:
                try:
                    out.add(int(up[q:e]))
                except ValueError:
                    pass
        pos = p1 + 1
    return out


_ADD_C_RE = re.compile(rb"ADD(\d+)C,([0-9.]+)")


def collect_aperture_diameters(data, size: int, decimals: int) -> dict[int, float]:
    """Return C-aperture diameters in file units from header definitions."""
    scale = 10 ** max(0, min(9, decimals))
    out: dict[int, float] = {}
    pos = 0
    while pos < size:
        p0 = data.find(b"%", pos, size)
        if p0 < 0:
            break
        p1 = data.find(b"%", p0 + 1, size)
        if p1 < 0:
            break
        block = data[p0 + 1:p1]
        for m in _ADD_C_RE.finditer(block):
            try:
                out[int(m.group(1))] = float(m.group(2)) * scale
            except ValueError:
                pass
        pos = p1 + 1
    return out

def parse_prefix_state(data, size: int) -> GraphicsState:
    """Parse leading format/unit/aperture definitions for header metadata.

    Unlike parse_header this never raises for incremental notation or step
    repeat; it is used to determine aperture units in compatibility mode.
    """
    state = GraphicsState()
    stream = StatementStream(data, 0, size)
    limit = min(size, 16 << 20)
    while stream.pos < limit:
        item = stream.next()
        if item is None:
            break
        raw = item[2]
        p = parse_statement(raw, state)
        if p.d in (1, 2, 3) or p.g == 36:
            break
        if p.unsupported:
            break
        apply_statement(p, state)
        if p.g in (1, 2, 3) or p.eof:
            break
    return state


def parse_header(data, size: int) -> GraphicsState:
    state = GraphicsState()
    stream = StatementStream(data, 0, size)
    limit = min(size, 16 << 20)
    while stream.pos < limit:
        item = stream.next()
        if item is None:
            break
        start, end, raw = item
        p = parse_statement(raw, state)
        apply_statement(p, state)
        if p.g == 36:
            # A chunk boundary is always outside regions; leaving region=True
            # here would also leak into every later chunk's initial state.
            state.region = False
            break
        if p.unsupported:
            raise FastPathUnsupported(p.unsupported)
    if state.format.seen and state.format.notation != "A":
        raise FastPathUnsupported("增量坐标模式暂不支持快速并行")
    if state.step_repeat:
        raise FastPathUnsupported("步进重复 (SR) 暂不支持快速并行")
    return state


def parse_preamble(data, size: int) -> GraphicsState:
    """Parse modal setup up to the first coordinate operation.

    Files without G36 regions often start drawing immediately.  Scanning a
    large fixed prefix would leave the state at a mid-file coordinate, which
    is wrong for chunk 0.  Stop at the first D01/D02/D03 instead.
    """
    state = GraphicsState()
    stream = StatementStream(data, 0, size)
    limit = min(size, 16 << 20)
    while stream.pos < limit:
        item = stream.next()
        if item is None:
            break
        start, end, raw = item
        p = parse_statement(raw, state)
        if p.d in (1, 2, 3) or p.g == 36:
            break
        if p.unsupported:
            raise FastPathUnsupported(p.unsupported)
        apply_statement(p, state)
    if state.format.seen and state.format.notation != "A":
        raise FastPathUnsupported("增量坐标模式暂不支持快速并行")
    if state.step_repeat:
        raise FastPathUnsupported("步进重复 (SR) 暂不支持快速并行")
    return state


def first_chunk_len(chunk_size: int, file_size: int) -> int:
    """Use a smaller first chunk on large multi-chunk files for quick feedback."""
    if file_size > chunk_size and chunk_size > (2 << 20):
        return min(chunk_size, 1 << 20)
    return chunk_size


def iter_fast_chunks(
    data,
    file_size: int,
    chunk_size: int,
    cancel_event,
    header_state: GraphicsState,
    allow_d02_splits: bool = False,
    known_no_regions: bool = False,
) -> Iterator[ChunkSpec]:
    """Yield self-contained chunk specs without parsing polygon vertices."""
    # `scan_state` starts with the parsed header so modal scans can interpret
    # later chunks, but chunk 0 always starts at byte 0 with a brand-new state.
    # Chunk 0 is scanned from byte 0 with a fresh state so header commands
    # cannot leak backwards or be double-applied; format/unit is filled by the
    # header extended commands in chunk 0.
    state = GraphicsState()
    chunk_start = 0
    index = 0
    while chunk_start < file_size:
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError()
        target_len = (
            first_chunk_len(chunk_size, file_size)
            if index == 0 else chunk_size
        )
        target = chunk_start + target_len
        if target >= file_size:
            chunk_end = file_size
        else:
            # Search a few bytes before the target: the target may land in the
            # middle of a token, and skipping that token would merge an extra
            # region/path into the chunk.
            search_from = max(chunk_start, target - 16)
            if allow_d02_splits:
                chunk_end = _find_d02_boundary(
                    data, search_from, file_size, min_pos=chunk_start + 1
                )
                if chunk_end < target:
                    # Keep every non-final chunk at least chunk_size bytes so
                    # the actual chunk count never exceeds expected_chunks
                    # (each chunk has its own unique D-code block).
                    chunk_end = _find_d02_boundary(
                        data, target, file_size, min_pos=target
                    )
            else:
                chunk_end = _find_region_end(data, search_from, file_size)
                if chunk_end < target:
                    chunk_end = _find_region_end(data, target, file_size)
            if chunk_end <= chunk_start:
                chunk_end = file_size
        contains = False if known_no_regions else _has_region(data, chunk_start, chunk_end)
        # Step-repeat cannot be represented by independent chunks.  Check the
        # current chunk before dispatch (including the final chunk, which is
        # not scanned for the next state).
        if data.find(b"%SR", chunk_start, chunk_end) >= 0:
            raise FastPathUnsupported("步进重复 (SR)")
        # Chunk 0 contains the original header; all later chunks get a state
        # prologue so they are independent of the previous worker's output.
        spec = ChunkSpec(
            index=index,
            start=chunk_start,
            end=chunk_end,
            initial_state=(GraphicsState() if index == 0 else state.clone()),
            contains_region=contains,
            emit_prologue=(index > 0),
        )
        yield spec
        if chunk_end >= file_size:
            return

        # Scan only modal commands to prepare the state of the next chunk.
        _scan_modal(data, chunk_start, chunk_end, state)
        state.x, state.y = _infer_xy(
            data, chunk_end, state, state.x, state.y, chunk_start
        )
        # Boundaries are after G37 (region files) or before D02 (no-region
        # files), so the next chunk always starts outside a G36 region.
        state.region = False
        drop_mapped_pages(data, chunk_start, chunk_end)
        chunk_start = chunk_end
        index += 1
