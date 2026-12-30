from __future__ import annotations

import errno
import gc
import mmap
import multiprocessing as mp
import os
import re
import shutil
import sys
import tempfile
import threading
import time
from collections import deque
from concurrent.futures import ProcessPoolExecutor, wait as futures_wait
from dataclasses import dataclass, replace
from typing import Callable, Optional

from .fastpath import (
    FastPathUnsupported,
    collect_aperture_diameters,
    collect_aperture_ids,
    contains_region_anywhere,
    drop_mapped_pages,
    first_chunk_len,
    iter_fast_chunks,
    parse_header,
    parse_preamble,
    parse_prefix_state,
    scan_gerber_features,
)
from .geometry import (
    RectangleShape, axis_rectangle_order_ok, fit_open_path,
    fit_path, resolve_arc_center,
)
from .gerber_io import (
    StatementStream,
    apply_statement,
    parse_statement,
    parse_statement_fast,
)
from .hardware import HardwareProfile, detect_hardware, effective_options
from .inputs import is_gds_input
from .platform_utils import configure_worker_blas_threads
from .resources import ResourceGuard, ResourceSnapshot
from .model import (
    ChunkSpec,
    format_duration,
    CompressionResult,
    GraphicsState,
    Options,
    Stats,
    WorkerResult,
)
from .region import (
    CancelledError,
    RegionError,
    ParsedContour,
    contour_tolerance_units,
    optimize_contour,
    process_region,
    write_capsule,
    write_circle,
    write_merged_stroke,
    write_obround,
    write_path,
    write_rectangle,
    write_regular_polygon,
)
from .writer import OutputWriter
from .validation import GerberValidationError, validate_gerber_file
from .profiles import get_profile
from .target_format import (
    TargetFormatError,
    rewrite_gerber,
    validate_target_file,
)

try:
    import psutil
except Exception:  # pragma: no cover - psutil is a declared dependency
    psutil = None


# ---------------------------------------------------------------------------
# Chunk scanner
# ---------------------------------------------------------------------------


def _open_readonly(path: str):
    f = open(path, "rb")
    try:
        data = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
    except Exception:
        f.close()
        raise
    return f, data


_WS_BYTES = b" \t\r\n"
# Compact absolute-coordinate D01 statements are the dominant syntax in
# multi-gigabyte path files.  The bulk reader consumes runs of these directly
# from the mmap/bytes buffer and bypasses per-statement slicing/parsing.
_D01_RUN_RE = re.compile(
    rb"\s*(?:G0?1)?(?:X([+-]?\d+)(?:Y([+-]?\d+))?|Y([+-]?\d+))D0?1\*"
)
_SIMPLE_RECT_G36_RE = re.compile(
    rb"\s*X([+-]?\d+)[ \t\r\n]*Y([+-]?\d+)[ \t\r\n]*D02\*"
    rb"\s*X([+-]?\d+)[ \t\r\n]*Y([+-]?\d+)[ \t\r\n]*D01\*"
    rb"\s*X([+-]?\d+)[ \t\r\n]*Y([+-]?\d+)[ \t\r\n]*D01\*"
    rb"\s*X([+-]?\d+)[ \t\r\n]*Y([+-]?\d+)[ \t\r\n]*D01\*"
    rb"\s*X([+-]?\d+)[ \t\r\n]*Y([+-]?\d+)[ \t\r\n]*D01\*"
    rb"\s*G37\*"
)


def _maybe_stall_test_worker() -> None:
    """Test-only hook: hold a worker open so cancellation killing can be tested."""
    value = os.environ.get("GERBERSLIM_TEST_WORKER_STALL", "").strip()
    if not value:
        return
    try:
        time.sleep(max(0.0, float(value)))
    except (ValueError, OSError):
        pass


class _RawFlag:
    """Lock-free shared flag safe to inspect while a peer process is suspended/killed.

    multiprocessing.Event uses a cross-process SemLock: suspending a worker
    while it polls the Event or killing it while it holds the SemLock can
    deadlock the parent permanently.  A shared ctypes byte has no lock.
    """

    __slots__ = ("_raw",)

    def __init__(self, raw):
        self._raw = raw

    @property
    def value(self):
        return self._raw.value

    def is_set(self) -> bool:
        return bool(self._raw.value)

    def set(self) -> None:
        self._raw.value = 1

    def clear(self) -> None:
        self._raw.value = 0

    def wait(self, timeout=None) -> bool:
        if self.is_set():
            return True
        if timeout is None:
            while not self.is_set():
                time.sleep(0.02)
            return True
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            if self.is_set():
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(0.02, remaining))


def _raw_value(flag):
    return getattr(flag, "_raw", flag)


def _wrap_flag(flag):
    if flag is None or hasattr(flag, "is_set"):
        return flag
    return _RawFlag(flag)


_PROCESS_OP_LOCK = threading.RLock()


def _executor_processes(executor) -> list:
    """Snapshot live worker Process objects safely.

    The ProcessPoolExecutor manager thread mutates ``_processes`` while
    recycling workers (max_tasks_per_child), so a single dict view iteration
    can raise RuntimeError.  Retry briefly instead of silently returning []
    (which would make cancel() unable to kill anything).
    """
    if executor is None:
        return []
    procs_map = getattr(executor, "_processes", None)
    if not procs_map:
        return []
    for attempt in range(4):
        try:
            return list(procs_map.values())
        except RuntimeError:
            if attempt == 3:
                try:
                    return [procs_map[k] for k in tuple(procs_map.keys())]
                except Exception:
                    return []
            time.sleep(0.001 * (attempt + 1))
        except Exception:
            return []
    return []


def _terminate_executor_workers(executor) -> None:
    """Best-effort immediate termination of all worker processes."""
    if executor is None:
        return
    with _PROCESS_OP_LOCK:
        for proc in _executor_processes(executor):
            try:
                if proc.is_alive():
                    proc.terminate()
            except Exception:
                pass


def _reap_executor(executor, timeout: float = 2.0) -> None:
    """Kill and join workers, then release the executor without waiting for work."""
    if executor is None:
        return
    with _PROCESS_OP_LOCK:
        # Stop the manager from spawning replacement workers before we
        # enumerate and terminate the existing ones.
        try:
            executor.shutdown(wait=False, cancel_futures=True)
        except TypeError:
            try:
                executor.shutdown(wait=False)
            except Exception:
                pass
        except Exception:
            pass
        procs = _executor_processes(executor)
        for proc in procs:
            try:
                if proc.is_alive():
                    proc.terminate()
            except Exception:
                pass
        # Re-snapshot in case the manager replaced a worker concurrently.
        seen = {id(p) for p in procs}
        for proc in _executor_processes(executor):
            if id(proc) not in seen:
                procs.append(proc)
                try:
                    if proc.is_alive():
                        proc.terminate()
                except Exception:
                    pass
    deadline = time.monotonic() + max(0.0, timeout)
    for proc in procs:
        try:
            remaining = max(0.0, deadline - time.monotonic())
            proc.join(remaining)
            if proc.is_alive():
                with _PROCESS_OP_LOCK:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                try:
                    proc.join(min(0.5, max(0.05, deadline - time.monotonic())))
                except Exception:
                    pass
        except Exception:
            pass
    try:
        executor.shutdown(wait=False, cancel_futures=True)
    except TypeError:
        try:
            executor.shutdown(wait=False)
        except Exception:
            pass
    except Exception:
        pass


def _remove_tree(path: str) -> None:
    """Remove a temporary directory, retrying briefly for Windows lock release."""
    for attempt in range(4):
        try:
            shutil.rmtree(path)
            return
        except FileNotFoundError:
            return
        except OSError:
            if attempt == 3:
                shutil.rmtree(path, ignore_errors=True)
                return
            time.sleep(0.05 * (attempt + 1))


def iter_chunks(
    data,
    file_size: int,
    chunk_size: int,
    cancel_event,
    progress_cb: Optional[Callable[[int], None]] = None,
):
    state = GraphicsState()
    stream = StatementStream(data, 0, file_size)
    chunk_start = 0
    chunk_state = state.clone()
    contains_region = False
    index = 0
    statement_count = 0

    while True:
        if cancel_event is not None and statement_count & 0x3FF == 0 and cancel_event.is_set():
            raise CancelledError()
        item = stream.next()
        if item is None:
            break
        start, end, raw = item
        statement_count += 1
        if progress_cb is not None and statement_count & 0xFFF == 0:
            progress_cb(start)
        p = parse_statement(raw, state)
        apply_statement(p, state)
        if p.unsupported:
            # External includes cannot be resolved by a byte-for-byte tool.
            raise RegionError(f"文件包含无法安全处理的指令: {p.unsupported}")
        if p.g == 36:
            contains_region = True
        if p.g == 37:
            if (end - chunk_start) >= chunk_size and not state.step_repeat:
                yield ChunkSpec(index, chunk_start, end, chunk_state, contains_region)
                index += 1
                chunk_start = end
                chunk_state = state.clone()
                contains_region = False
                if progress_cb:
                    progress_cb(chunk_start)

    if chunk_start < file_size:
        yield ChunkSpec(index, chunk_start, file_size, chunk_state, contains_region)
        if progress_cb:
            progress_cb(file_size)


class _ChunkBuffer:
    """Bounded, mmap-like view of exactly one chunk.

    Workers read only their own chunk into a bytes object.  On Windows this
    avoids mapping the whole multi-gigabyte file in every child process (and
    the working-set trimming issues that can follow), while keeping absolute
    offsets used by the parser/writer unchanged.
    """

    is_chunk_buffer = True

    @property
    def raw(self) -> bytes:
        return self._buf

    @property
    def base(self) -> int:
        return self._base

    def __init__(self, path: str, start: int, end: int):
        with open(path, "rb") as f:
            f.seek(start)
            self._buf = f.read(end - start)
        self._base = start
        self._end = end

    def __len__(self) -> int:
        return len(self._buf)

    def __getitem__(self, key):
        if isinstance(key, slice):
            # Offsets in this buffer are absolute file offsets, matching mmap;
            # negative indices are interpreted relative to the virtual end.
            s = self._base if key.start is None else key.start
            e = self._end if key.stop is None else key.stop
            if s < 0:
                s += self._end
            if e < 0:
                e += self._end
            s = min(max(s, self._base), self._end)
            e = min(max(e, self._base), self._end)
            return self._buf[s - self._base:e - self._base:key.step]
        if key < 0:
            key += self._end
        if key < self._base or key >= self._end:
            raise IndexError("chunk buffer index out of range")
        return self._buf[key - self._base]

    def find(self, sub, start: int = 0, end: int | None = None) -> int:
        s = max(0, start - self._base)
        e = len(self._buf) if end is None else min(len(self._buf), end - self._base)
        if e < 0 or s > len(self._buf):
            return -1
        p = self._buf.find(sub, s, e)
        return -1 if p < 0 else p + self._base

    def rfind(self, sub, start: int = 0, end: int | None = None) -> int:
        s = max(0, start - self._base)
        e = len(self._buf) if end is None else min(len(self._buf), end - self._base)
        if e < 0 or s > len(self._buf):
            return -1
        p = self._buf.rfind(sub, s, e)
        return -1 if p < 0 else p + self._base

    def close(self) -> None:
        self._buf = b""


# ---------------------------------------------------------------------------
# Worker
# ---------------------------------------------------------------------------


_WORKER_CANCEL = None
_WORKER_PAUSE = None


def _init_worker(cancel_event, pause_event=None) -> None:
    """Install the shared cancellation/pause events in a spawned worker.

    multiprocessing synchronization objects cannot be sent through the task
    queue; passing them through the pool initializer is the supported path.
    Also enforces single-threaded BLAS/OpenMP inside every worker to prevent
    thread oversubscription during multi-workspace parallel runs.
    """
    global _WORKER_CANCEL, _WORKER_PAUSE
    configure_worker_blas_threads()
    _WORKER_CANCEL = _wrap_flag(cancel_event)
    _WORKER_PAUSE = _wrap_flag(pause_event)


def _worker_wait_if_paused() -> None:
    pause_event = _WORKER_PAUSE
    if pause_event is None or not pause_event.is_set():
        return
    cancel_event = _WORKER_CANCEL
    while pause_event.is_set():
        if cancel_event is not None and cancel_event.is_set():
            raise CancelledError()
        time.sleep(0.05)


@dataclass
class WorkConfig:
    tolerance_um: float
    simplify_lines: bool
    fit_arcs: bool
    fit_circles: bool
    flash_circles: bool
    recover_capsules: bool
    recover_merged_strokes: bool
    max_contour_points: int
    aperture_base: int = 10
    aperture_limit: int = 1000
    aperture_widths: Optional[dict] = None
    disable_d01_fill: bool = False
    verbose: bool = False


def _normal_quadrant(q):
    return "single" if q in (None, "single") else "multi"


def _maybe_inject_test_fault(spec: ChunkSpec, part_path: str) -> None:
    """Deterministic worker fault injection used only by regression tests.

    Set ``GERBERSLIM_TEST_WORKER_FAULT`` to ``<chunk_index>:<memory|crash>[:always]``.
    The marker file makes the fault happen only on the first attempt for that
    part path, so retry/recovery paths can be exercised end-to-end.
    """
    mode = os.environ.get("GERBERSLIM_TEST_WORKER_FAULT", "").strip()
    if not mode:
        return
    fields = mode.split(":")
    try:
        target = int(fields[0])
    except ValueError:
        return
    if spec.index != target:
        return
    action = fields[1] if len(fields) > 1 else "memory"
    always = len(fields) > 2 and fields[2] == "always"
    marker = part_path + ".fault"
    if not always and os.path.exists(marker):
        return
    try:
        with open(marker, "wb"):
            pass
    except OSError:
        pass
    if action == "crash":
        os._exit(9)
    raise MemoryError("simulated worker memory pressure (test hook)")


def _state_equal(a: GraphicsState, b: GraphicsState) -> bool:
    return (
        a.x == b.x
        and a.y == b.y
        and a.interp == b.interp
        # A source file can use regions without ever selecting an aperture.
        # Our generated flash/stroke apertures are then left selected because
        # Gerber has no "deselect aperture" command.  This is harmless for
        # subsequent regions and for any later explicit Dnn selection.
        and (a.aperture == b.aperture or b.aperture == 0)
        and abs(a.unit_mm - b.unit_mm) < 1e-12
        and a.format.zero == b.format.zero
        and a.format.notation == b.format.notation
        and a.format.x_dec == b.format.x_dec
        and a.format.y_dec == b.format.y_dec
        and _normal_quadrant(a.quadrant) == _normal_quadrant(b.quadrant)
        and getattr(a, "mirror", "N") == getattr(b, "mirror", "N")
        and abs(float(getattr(a, "rotation", 0.0))
                - float(getattr(b, "rotation", 0.0))) < 1e-9
        and abs(float(getattr(a, "scale", 1.0))
                - float(getattr(b, "scale", 1.0))) < 1e-12
    )


def process_chunk(
    input_path: str,
    spec: ChunkSpec,
    cfg: WorkConfig,
    part_path: str,
) -> WorkerResult:
    f = None
    data = None
    warnings: list[str] = []
    stats = Stats()
    cancel_event = _WORKER_CANCEL
    try:
        if cancel_event is not None and cancel_event.is_set():
            raise CancelledError()
        _worker_wait_if_paused()
        _maybe_inject_test_fault(spec, part_path)
        _maybe_stall_test_worker()
        if cancel_event is not None and cancel_event.is_set():
            raise CancelledError()
        with open(part_path, "wb", buffering=1024 * 1024) as out:
            # Bounded per-chunk buffer on Windows (stable under memory/mmap
            # pressure); POSIX keeps direct mmap for maximum speed.
            if os.name == "nt" or os.environ.get("GERBERSLIM_CHUNK_BUFFER") == "1":
                f = None
                data = _ChunkBuffer(input_path, spec.start, spec.end)
            else:
                f, data = _open_readonly(input_path)
            state = spec.initial_state.clone()
            base = spec.aperture_base or cfg.aperture_base
            limit = spec.aperture_limit or cfg.aperture_limit
            writer = OutputWriter(out, state, spec.index, aperture_base=base)
            writer._aperture_limit = max(1, min(1000, limit))
            if spec.emit_prologue:
                writer.state_prologue(state)
            stream = StatementStream(data, spec.start, spec.end)
            if getattr(data, "is_chunk_buffer", False):
                bulk_buf = data.raw
                bulk_base = data.base
            else:
                bulk_buf = data
                bulk_base = 0
            write_cursor = spec.start
            counter = [0]
            options = Options(
                tolerance_um=cfg.tolerance_um,
                simplify_lines=cfg.simplify_lines,
                fit_arcs=cfg.fit_arcs,
                fit_circles=cfg.fit_circles,
                flash_circles=cfg.flash_circles,
                recover_capsules=cfg.recover_capsules,
                recover_merged_strokes=cfg.recover_merged_strokes,
                max_contour_points=cfg.max_contour_points,
            )
            # D01 pad contours are small, clean shapes; skipping the expensive
            # merged-stroke centreline extraction keeps the common flash/region
            # classification fast.  G36 contours still use the full options.
            pad_options = Options(
                tolerance_um=cfg.tolerance_um,
                simplify_lines=cfg.simplify_lines,
                fit_arcs=False,
                fit_circles=cfg.fit_circles,
                flash_circles=cfg.flash_circles,
                recover_capsules=cfg.recover_capsules,
                recover_merged_strokes=False,
                max_contour_points=cfg.max_contour_points,
            )

            path_points: list[tuple[int, int]] = []
            path_point_limit = max(1000, min(int(cfg.max_contour_points), 262144))
            path_start_off = 0
            path_end_off = 0
            path_base_state = None
            path_aperture = 0
            path_active = False

            def flush_path() -> None:
                nonlocal write_cursor, path_active, path_points, path_base_state
                if not path_active or path_base_state is None:
                    return
                # Emit the raw prefix up to the first D02/D01 of this path.
                writer.copy_raw(data, write_cursor, path_start_off, path_base_state)
                writer.sync_from_source(path_base_state)
                write_cursor = path_start_off
                path_transform_active = (
                    getattr(path_base_state, "mirror", "N") != "N"
                    or abs(float(getattr(path_base_state, "rotation", 0.0))) >= 1e-9
                    or abs(float(getattr(path_base_state, "scale", 1.0)) - 1.0) >= 1e-12
                    or getattr(state, "mirror", "N") != "N"
                    or abs(float(getattr(state, "rotation", 0.0))) >= 1e-9
                    or abs(float(getattr(state, "scale", 1.0)) - 1.0) >= 1e-12
                )
                if len(path_points) >= 2 and state.format.seen and not path_transform_active:
                    tol = contour_tolerance_units(state, cfg.tolerance_um)
                    path_closed = (len(path_points) > 3
                                   and path_points[0] == path_points[-1])
                    points_out = 0
                    arcs_out = 0
                    # A closed contour can be either a pad/trace boundary
                    # (large enclosed area) or a thin routing outline.  Filling
                    # thin double-stroked outlines reduces painted coverage and
                    # looks hollow, so only fill shapes whose enclosed area is
                    # a substantial fraction of their bounding box.
                    fill_region = False
                    if path_closed and not cfg.disable_d01_fill:
                        area2 = 0
                        xs0 = ys0 = 10 ** 30
                        xs1 = ys1 = -10 ** 30
                        for (x1, y1), (x2, y2) in zip(path_points, path_points[1:]):
                            area2 += x1 * y2 - x2 * y1
                            if x1 < xs0: xs0 = x1
                            if x1 > xs1: xs1 = x1
                            if y1 < ys0: ys0 = y1
                            if y1 > ys1: ys1 = y1
                        bbox = (xs1 - xs0) * (ys1 - ys0)
                        fill_region = bbox > 0 and (abs(area2) * 0.5 / bbox) >= 0.30

                    width = (cfg.aperture_widths or {}).get(path_aperture)
                    # A filled region replaces the centerline fill but not the
                    # half aperture width of the original stroke.  When that
                    # half width exceeds the geometric tolerance, also stroke
                    # the boundary so the outer edge is preserved.
                    need_boundary_stroke = (
                        fill_region
                        and (width is None or width * 0.5 > tol)
                        and path_aperture > 0
                    )
                    if fill_region and need_boundary_stroke:
                        contour = ParsedContour(list(path_points[:-1]))
                        shape = fit_path(
                            contour.points, tol,
                            simplify=cfg.simplify_lines,
                            fit_arcs=False,
                            max_arc_sweep=2.6,
                        )
                        write_path(writer, shape)
                        pts = shape.points
                        n = len(pts)
                        if n:
                            writer.select_aperture(path_aperture)
                            writer.ensure_g01()
                            writer.move(pts[0][0], pts[0][1], force=True)
                            if n == 1:
                                writer.line(pts[0][0], pts[0][1])
                            else:
                                for i in range(n):
                                    x, y = pts[(i + 1) % n]
                                    writer.line(x, y)
                        points_out = len(pts) * 2
                        stats.filled_paths += 1
                    elif fill_region:
                        # Solid pads are stored as closed D01 boundaries.
                        # Reuse the same standard-aperture/capsule/region
                        # classifier as G36 contours, so a true circle or
                        # rectangle becomes a single D03 flash instead of a
                        # dense filled outline.
                        contour = ParsedContour(list(path_points[:-1]))
                        kind, shape = optimize_contour(contour, tol, pad_options)
                        ok = False
                        if kind == "circle":
                            ok = write_circle(writer, shape)
                            if ok:
                                stats.flashes += 1
                        elif kind == "rectangle":
                            ok = write_rectangle(writer, shape)
                            if ok:
                                stats.flashes += 1
                        elif kind == "obround":
                            ok = write_obround(writer, shape)
                            if ok:
                                stats.flashes += 1
                        elif kind == "polygon":
                            ok = write_regular_polygon(writer, shape)
                            if ok:
                                stats.flashes += 1
                        elif kind == "capsule":
                            ok = write_capsule(writer, shape)
                            if ok:
                                stats.capsules += 1
                        elif kind == "merged_stroke":
                            ok = write_merged_stroke(writer, shape)
                            if ok:
                                stats.merged_strokes += 1
                        if kind == "path":
                            write_path(writer, shape)
                            points_out = len(shape.points)
                            arcs_out = sum(1 for a in shape.arcs if a is not None)
                            ok = True
                        elif not ok:
                            # Generated aperture table exhausted: fall back to
                            # a filled G36 region with arcs.
                            fallback = fit_path(
                                contour.points, tol,
                                simplify=cfg.simplify_lines,
                                fit_arcs=False,
                                max_arc_sweep=2.6,
                            )
                            write_path(writer, fallback)
                            points_out = len(fallback.points)
                            arcs_out = sum(1 for a in fallback.arcs if a is not None)
                        stats.filled_paths += 1
                    else:
                        writer.select_aperture(path_aperture)
                        writer.ensure_g01()
                        # Bound the per-call geometry work for open traces.
                        for offset in range(0, len(path_points) - 1, 20_000):
                            segment = path_points[offset:offset + 20_001]
                            pts, arcs = fit_open_path(
                                segment, tol,
                                simplify=cfg.simplify_lines,
                                fit_arcs=cfg.fit_arcs,
                                max_arc_sweep=2.6,
                            )
                            writer.move(pts[0][0], pts[0][1])
                            for i, arc in enumerate(arcs):
                                x, y = pts[i + 1]
                                if arc is None:
                                    writer.line(x, y)
                                else:
                                    writer.arc(x, y, arc.cx, arc.cy, arc.cw)
                            points_out += len(pts)
                            arcs_out += sum(1 for a in arcs if a is not None)
                    writer.restore_to(state)
                    stats.draw_paths += 1
                    stats.draw_points_in += len(path_points)
                    stats.draw_points_out += points_out
                    stats.arcs += arcs_out
                else:
                    writer.copy_raw(data, path_start_off, path_end_off, state)
                write_cursor = path_end_off
                path_active = False
                path_points = []
                path_base_state = None

            pending_restore = False
            tol_cache_key = None
            tol_units_current = 0.0
            while True:
                counter[0] += 1
                if counter[0] & 0x3FF == 0:
                    if cancel_event is not None and cancel_event.is_set():
                        raise CancelledError()
                    _worker_wait_if_paused()
                item = stream.next()
                if item is None:
                    break
                stmt_start, stmt_end, raw = item
                # Deferred restore: consecutive G36 regions can be emitted back
                # to back without restoring the source modal aperture/point
                # between every region.  Restore before parsing any other
                # statement (before an extended command can mutate state) and
                # avoid cloning a pending_state snapshot for every region.
                if pending_restore and raw != b"G36*":
                    writer.restore_to(state)
                    pending_restore = False
                p = parse_statement_fast(raw, state)
                if p is None:
                    p = parse_statement(raw, state)
                if p.unsupported:
                    raise RegionError(f"无法安全压缩: {p.unsupported}")
                if pending_restore and p.g != 36:
                    writer.restore_to(state)
                    pending_restore = False
                prev_x, prev_y = state.x, state.y
                # D01/D02 are modal in Gerber.  A coordinate-only source
                # statement inherits the previous operation's code; treating
                # it as ordinary raw text while the writer is in D02 mode
                # would turn a draw into a lost move.
                eff_d = p.d
                if eff_d is None and p.has_xy and state.last_op in (1, 2, 3):
                    eff_d = state.last_op
                new_interp = p.g if p.g in (1, 2, 3) else state.interp

                if p.g == 36:
                    # Engine-level fast path for the standard GDS/OAS
                    # rectangle region (single exact 4-edge G36 block).  It
                    # bypasses StatementStream/body slicing/process_region and
                    # emits the same R-aperture flash as _fast_region.
                    if (raw == b"G36*" and options.flash_circles
                            and state.format.seen
                            and state.format.compatible()
                            and state.format.zero == "L"
                            and state.format.notation == "A"
                            and state.interp == 1 and not state.step_repeat):
                        mrect = _SIMPLE_RECT_G36_RE.match(
                            bulk_buf, stream.pos - bulk_base,
                            stream.end - bulk_base,
                        )
                        if mrect is not None:
                            g = mrect.groups()
                            x0, y0 = int(g[0]), int(g[1])
                            x1, y1 = int(g[2]), int(g[3])
                            x2, y2 = int(g[4]), int(g[5])
                            x3, y3 = int(g[6]), int(g[7])
                            x4, y4 = int(g[8]), int(g[9])
                            rect = None
                            if x4 == x0 and y4 == y0:
                                xmin = xmax = x0
                                ymin = ymax = y0
                                for px, py in ((x1, y1), (x2, y2), (x3, y3)):
                                    if px < xmin:
                                        xmin = px
                                    elif px > xmax:
                                        xmax = px
                                    if py < ymin:
                                        ymin = py
                                    elif py > ymax:
                                        ymax = py
                                if xmin != xmax and ymin != ymax:
                                    mask = 0
                                    exact = True
                                    for px, py in ((x0, y0), (x1, y1), (x2, y2), (x3, y3)):
                                        if ((px != xmin and px != xmax)
                                                or (py != ymin and py != ymax)):
                                            exact = False
                                            break
                                        bit = 1 << ((0 if px == xmin else 1)
                                                    + (0 if py == ymin else 2))
                                        if mask & bit:
                                            exact = False
                                            break
                                        mask |= bit
                                    if exact and mask == 15 and axis_rectangle_order_ok(
                                            ((x0, y0), (x1, y1), (x2, y2), (x3, y3))):
                                        cx_half = (xmin + xmax) * 0.5
                                        cy_half = (ymin + ymax) * 0.5
                                        if (abs(cx_half - round(cx_half))
                                                > contour_tolerance_units(
                                                    state, cfg.tolerance_um
                                                )
                                                or abs(cy_half - round(cy_half))
                                                > contour_tolerance_units(
                                                    state, cfg.tolerance_um
                                                )):
                                            exact = False
                                    if exact and mask == 15 and axis_rectangle_order_ok(
                                            ((x0, y0), (x1, y1), (x2, y2), (x3, y3))):
                                        rect = RectangleShape(
                                            int(round((xmin + xmax) * 0.5)),
                                            int(round((ymin + ymax) * 0.5)),
                                            float(xmax - xmin),
                                            float(ymax - ymin),
                                            {"residual": 0.0},
                                        )
                            if rect is not None:
                                key_r = writer.rectangle_aperture_key(
                                    rect.width, rect.height
                                )
                                if (key_r in writer._apertures
                                        or writer._next_aperture < writer._aperture_limit):
                                    flush_path()
                                    if not pending_restore:
                                        writer.copy_raw(data, write_cursor, stmt_start, state)
                                    if write_rectangle(writer, rect):
                                        stats.regions += 1
                                        stats.contours += 1
                                        stats.vertices_in += 4
                                        stats.flashes += 1
                                        stats.vertices_out += 1
                                        state.x, state.y = x4, y4
                                        state.last_op = 1
                                        state.region = False
                                        region_end = mrect.end() + bulk_base
                                        stream.pos = region_end
                                        pending_restore = True
                                        write_cursor = region_end
                                        continue
                    flush_path()
                    if not pending_restore:
                        writer.copy_raw(data, write_cursor, stmt_start, state)
                    # When pending_restore is set the gap is whitespace only
                    # (StatementStream already skipped it); omit it rather than
                    # emitting blank lines between thousands of flashes.
                    apply_statement(p, state)
                    stats.regions += 1
                    if not state.format.seen:
                        raise RegionError("缺少 %FS 坐标格式，无法压缩区域")
                    key = (state.unit_mm, state.format.x_dec, state.format.y_dec)
                    if key != tol_cache_key:
                        tol_cache_key = key
                        tol_units_current = contour_tolerance_units(state, cfg.tolerance_um)
                    tol_units = tol_units_current
                    process_region(
                        stream,
                        state,
                        writer,
                        tol_units,
                        options,
                        stats,
                        warnings,
                        cancel_event,
                        counter,
                        pause_event=_WORKER_PAUSE,
                    )
                    region_end = stream.pos
                    pending_restore = True
                    write_cursor = region_end
                    continue

                # Source statements that omit the modal D code for arcs or
                # flashes must not be raw-copied: the writer's modal operation
                # may currently be D02.  Emit them explicitly instead.
                if (not state.region and p.has_xy and p.d is None
                        and eff_d in (1, 3)):
                    if eff_d == 3:
                        flush_path()
                        writer.copy_raw(data, write_cursor, stmt_start, state)
                        apply_statement(p, state)
                        writer.select_aperture(state.aperture)
                        writer.flash(state.x, state.y)
                        writer.restore_to(state)
                        write_cursor = stmt_end
                        continue
                    if new_interp in (2, 3):
                        flush_path()
                        writer.copy_raw(data, write_cursor, stmt_start, state)
                        cw = new_interp == 2
                        # Resolve the endpoint using the post-statement state
                        # before resolving single-quadrant centre signs.
                        apply_statement(p, state)
                        cx, cy = resolve_arc_center(
                            prev_x, prev_y, state.x, state.y,
                            p.i or 0, p.j or 0, cw,
                            state.quadrant == "multi",
                        )
                        writer.arc(state.x, state.y, cx, cy, cw=cw)
                        writer.restore_to(state)
                        write_cursor = stmt_end
                        continue

                # D02 begins a new draw path.  D01 under G01 extends it.
                if not state.region and p.g not in (2, 3) and eff_d == 2:
                    flush_path()
                    path_base_state = state.clone()
                    apply_statement(p, state)
                    path_points = [(state.x, state.y)]
                    path_start_off = stmt_start
                    path_end_off = stmt_end
                    path_aperture = state.aperture
                    path_active = True
                    continue

                if (not state.region and new_interp == 1 and eff_d == 1
                        and p.has_xy and p.g not in (2, 3)):
                    if not path_active:
                        path_base_state = state.clone()
                        path_points = [(prev_x, prev_y)]
                        path_start_off = stmt_start
                        path_aperture = state.aperture
                        path_active = True
                    apply_statement(p, state)
                    path_points.append((state.x, state.y))
                    path_end_off = stmt_end
                    # Bulk-consume following compact absolute D01 statements.
                    # This keeps the same path_points/offsets/state as the
                    # general statement loop while avoiding per-vertex
                    # allocation and dataclass construction on huge paths.
                    fmt = state.format
                    if fmt.seen and fmt.zero == "L" and fmt.notation == "A":
                        pos = stream.pos
                        stream_end = stream.end
                        sx, sy = state.x, state.y
                        consumed = 0
                        while pos < stream_end:
                            m = _D01_RUN_RE.match(
                                bulk_buf, pos - bulk_base, stream_end - bulk_base
                            )
                            if m is None:
                                break
                            gx, gy, gy_only = m.groups()
                            if gx is not None:
                                sx = int(gx)
                                if gy is not None:
                                    sy = int(gy)
                            else:
                                sy = int(gy_only)
                            path_points.append((sx, sy))
                            pos = m.end() + bulk_base
                            path_end_off = pos
                            consumed += 1
                            if len(path_points) >= path_point_limit:
                                break
                            if (consumed & 0x3FF) == 0:
                                if cancel_event is not None and cancel_event.is_set():
                                    stream.pos = pos
                                    counter[0] += consumed
                                    raise CancelledError()
                                _worker_wait_if_paused()
                        if consumed:
                            state.x, state.y = sx, sy
                            state.last_op = 1
                            state.interp = 1
                            stream.pos = pos
                            counter[0] += consumed
                            if len(path_points) >= path_point_limit:
                                flush_path()
                    if path_active and len(path_points) >= path_point_limit:
                        # Split extremely long single D01 paths into bounded
                        # contiguous strokes to cap memory (continuity is kept
                        # because the next path starts at the current point).
                        flush_path()
                    continue

                flush_path()
                apply_statement(p, state)
                if p.g == 37:
                    warnings.append("G37 位于区域外，已原样保留")

            if pending_restore:
                writer.restore_to(state)
                pending_restore = False
            flush_path()
            writer.copy_raw(data, write_cursor, spec.end, state)
            writer.flush()
            write_cursor = spec.end
            drop_mapped_pages(data, spec.start, spec.end)
            out.flush()

        out_state = writer.state_snapshot()
        # A single-quadrant file may omit G74 entirely; normalize that benign
        # default before comparing modal states.
        if not _state_equal(out_state, state):
            raise RegionError(
                "内部状态校验失败: "
                f"source=({state.x},{state.y},G{state.interp},D{state.aperture}) "
                f"output=({out_state.x},{out_state.y},G{out_state.interp},D{out_state.aperture})"
            )
        return WorkerResult(
            index=spec.index,
            part_path=part_path,
            input_bytes=spec.end - spec.start,
            output_bytes=os.path.getsize(part_path),
            stats=stats,
            warnings=warnings[:50],
            end_state=state,
            output_end_state=out_state,
        )
    except BaseException:
        try:
            if os.path.exists(part_path):
                os.unlink(part_path)
        except OSError:
            pass
        raise
    finally:
        if data is not None:
            try:
                data.close()
            except Exception:
                pass
        if f is not None:
            f.close()


# ---------------------------------------------------------------------------
# Public engine
# ---------------------------------------------------------------------------


class EngineCancelled(RuntimeError):
    pass


@dataclass
class _ChunkTask:
    spec: ChunkSpec
    part_path: str
    attempts: int = 0
    safe_mode: bool = False
    future: object = None
    final_error: Optional[str] = None


def _exception_chain(exc: BaseException):
    seen: set[int] = set()
    out: list[BaseException] = []
    cur: Optional[BaseException] = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        out.append(cur)
        cur = cur.__cause__ or cur.__context__
    return out


def _is_memory_error(exc: BaseException) -> bool:
    for e in _exception_chain(exc):
        if isinstance(e, MemoryError):
            return True
        text = str(e).lower()
        if any(token in text for token in (
            "bad_alloc", "bad alloc", "out of memory", "cannot allocate memory",
            "not enough memory", "paging file", "insufficient memory",
        )):
            return True
        if getattr(e, "winerror", None) in (8, 1455):
            return True
        if getattr(e, "errno", None) == errno.ENOMEM:
            return True
    return False


def _is_disk_error(exc: BaseException) -> bool:
    for e in _exception_chain(exc):
        if not isinstance(e, OSError):
            continue
        if getattr(e, "errno", None) in (errno.ENOSPC, errno.EDQUOT):
            return True
        if getattr(e, "winerror", None) in (39, 112):
            return True
    return False


def _is_pool_broken(exc: BaseException) -> bool:
    for e in _exception_chain(exc):
        name = type(e).__name__
        if name in ("BrokenProcessPool", "BrokenExecutor"):
            return True
        text = str(e).lower()
        if "process pool is broken" in text or "terminated abruptly" in text:
            return True
    return False


def _is_cancel_error(exc: BaseException) -> bool:
    return isinstance(exc, (EngineCancelled, CancelledError, InterruptedError))


def _make_executor(workers: int, ctx, cancel_event, pause_event=None) -> ProcessPoolExecutor:
    # Clear PYINSTALLER_RESET_ENVIRONMENT and cap BLAS/OpenMP threads to 1
    # BEFORE spawning workers so PyInstaller onefile children never re-extract
    # _MEI* and numpy/shapely imports in workers never spawn a thread storm.
    configure_worker_blas_threads()
    kwargs = dict(
        max_workers=max(1, int(workers)),
        mp_context=ctx,
        initializer=_init_worker,
        initargs=(_raw_value(cancel_event), _raw_value(pause_event)),
    )
    if sys.version_info >= (3, 11):
        # Recycle workers during very long runs so allocator fragmentation or
        # third-party leaks cannot accumulate into an OOM crash.  Short jobs
        # usually do not hit this threshold; long jobs get fresh workers.
        kwargs["max_tasks_per_child"] = 128
    return ProcessPoolExecutor(**kwargs)


class CompressionEngine:
    def __init__(
        self,
        input_path: str,
        output_path: str,
        options: Options,
        hardware: HardwareProfile | None = None,
        progress_cb: Optional[Callable[[dict], None]] = None,
        log_cb: Optional[Callable[[str], None]] = None,
    ):
        self.input_path = input_path
        self.output_path = output_path
        self.options = options
        self.hw = hardware or detect_hardware()
        self.progress_cb = progress_cb or (lambda event: None)
        self.log_cb = log_cb or (lambda message: None)
        _mp_ctx = mp.get_context("spawn")
        self._cancel_raw = _mp_ctx.RawValue("B", 0)
        self._cancel = _RawFlag(self._cancel_raw)
        self._worker_result: Optional[CompressionResult] = None
        self.stage = "初始化"
        self.current_error = ""
        self._guard: Optional[ResourceGuard] = None
        self._last_worker_error = ""
        self._executor_lock = threading.RLock()
        self._executor: Optional[ProcessPoolExecutor] = None
        self._pause_raw = _mp_ctx.RawValue("B", 0)
        self._pause = _RawFlag(self._pause_raw)
        self._suspended_pids: set[int] = set()
        self._pause_lock = threading.RLock()

    def pause(self) -> None:
        """Pause scheduling and worker checkpoints without SIGSTOP locks.

        SIGSTOP-ing workers while they hold ProcessPoolExecutor pipe locks can
        deadlock submit/queue threads.  Workers poll the shared pause flag at
        statement/region checkpoints; cancellation still terminates them.
        """
        self._pause.set()

    def resume(self) -> None:
        self._pause.clear()
        self._resume_workers()

    def is_paused(self) -> bool:
        return self._pause.is_set()

    def _suspend_workers(self) -> None:
        if psutil is None:
            return
        with self._executor_lock:
            executor = self._executor
        procs = _executor_processes(executor)
        if not procs:
            return
        with self._pause_lock:
            if not self._pause.is_set() or self._cancel.is_set():
                return
            for proc in procs:
                pid = getattr(proc, "pid", None)
                if not pid or pid in self._suspended_pids:
                    continue
                try:
                    psutil.Process(pid).suspend()
                    self._suspended_pids.add(pid)
                except Exception:
                    pass

    def _resume_workers(self) -> None:
        with self._pause_lock:
            pids = list(self._suspended_pids)
            self._suspended_pids.clear()
        if psutil is None:
            return
        for pid in pids:
            try:
                psutil.Process(pid).resume()
            except Exception:
                pass

    def _wait_if_paused(self) -> None:
        while self._pause.is_set():
            if self._cancel.is_set():
                raise EngineCancelled("用户已取消")
            if self._cancel.wait(0.05):
                raise EngineCancelled("用户已取消")

    def cancel(self) -> None:
        """Cancel immediately and abandon in-flight worker computation.

        Setting the shared event is not enough when a worker is inside a long
        geometry call or C extension: waiting for it to reach a checkpoint can
        take seconds or minutes.  Terminating the worker processes makes the
        UI cancel action stop CPU/memory use right away; partial temp files
        are removed by the run cleanup path.
        """
        self._cancel.set()
        self._pause.clear()
        self._resume_workers()
        with self._executor_lock:
            executor = self._executor
        if executor is not None:
            _terminate_executor_workers(executor)

    def _register_executor(self, executor: Optional[ProcessPoolExecutor]) -> None:
        with self._executor_lock:
            self._executor = executor
            cancelled = self._cancel.is_set()
        if executor is not None and cancelled:
            _terminate_executor_workers(executor)

    def _abort_executor(self, executor: Optional[ProcessPoolExecutor]) -> None:
        if executor is None:
            return
        # Do NOT clear the user-requested pause flag here: rebuilding a broken
        # pool must preserve a pause that was active before the failure.
        self._resume_workers()
        with self._executor_lock:
            if self._executor is executor:
                self._executor = None
        _reap_executor(executor)

    def _log(self, message: str) -> None:
        self.log_cb(message)

    def _progress(self, **event) -> None:
        self.progress_cb(event)

    def diagnostics(self) -> str:
        opts = self.options
        parts = [
            f"阶段: {self.stage}",
            f"输入: {os.path.abspath(self.input_path)}",
            f"输出: {os.path.abspath(self.output_path)}",
            f"参数: 容差={opts.tolerance_um:g}µm 进程={opts.workers or '自动'} "
            f"内存预算={opts.memory_limit_gb or '自动'}GB 分块={opts.chunk_size_mb or '自动'}MB "
            f"兼容模式={not opts.fast_mode}",
            f"系统: {self.hw.summary()}",
        ]
        if self._last_worker_error:
            parts.append(f"最近分块错误: {self._last_worker_error}")
        if self._guard is not None:
            parts.append(f"资源状态: {self._guard.describe()}")
        return "\n".join(parts)

    def run(self) -> CompressionResult:
        started = time.monotonic()
        if self._cancel.is_set():
            raise EngineCancelled("用户已取消")
        self._wait_if_paused()
        self.options.validate()
        profile = get_profile(self.options.output_format)
        no_compress = bool(getattr(self.options, "no_compress", False))
        source_path = os.path.abspath(self.input_path)
        output_path = os.path.abspath(self.output_path)
        if not os.path.isfile(source_path):
            raise FileNotFoundError(source_path)
        if os.path.exists(output_path):
            if not getattr(self.options, "overwrite", True):
                raise ValueError(
                    f"输出文件已存在且 overwrite=false: {output_path}"
                )
            try:
                if os.path.samefile(source_path, output_path):
                    raise ValueError("输出文件不能与输入文件相同")
            except OSError:
                pass

        source_size = os.path.getsize(source_path)
        if source_size <= 0:
            raise ValueError("输入文件为空")
        needs_convert = is_gds_input(source_path)

        out_dir = os.path.dirname(output_path) or "."
        try:
            os.makedirs(out_dir, exist_ok=True)
        except OSError as exc:
            raise OSError(f"无法创建输出目录 {out_dir}: {exc}") from exc
        status_ctx = {
            "total_input": source_size,
            "input_done": 0,
            "chunks_done": 0,
            "stats": {},
        }

        def guard_status(reason: str, snap: ResourceSnapshot) -> None:
            if not reason:
                return
            self._progress(
                stage="wait_resources",
                reason=reason,
                total_input=status_ctx["total_input"],
                input_done=status_ctx["input_done"],
                scanned=status_ctx["input_done"],
                chunks_done=status_ctx["chunks_done"],
                stats=status_ctx["stats"],
                available_memory=snap.available_memory,
                total_memory=snap.total_memory,
                disk_free=snap.disk_free,
                external_cpu=snap.external_cpu,
                waiting=True,
            )

        guard = ResourceGuard(
            self.hw,
            output_dir=out_dir,
            input_size=source_size,
            cancel_event=self._cancel,
            log_cb=self._log,
            status_cb=guard_status,
        )
        self._guard = guard

        stage_names = ["读取输入文件"]
        if no_compress:
            if needs_convert:
                stage_names.append("GDS/OAS 转换为 Gerber")
            else:
                stage_names.append("格式化输出 Gerber")
            stage_names.append("校验输出并完成")
        else:
            if needs_convert:
                stage_names.append("GDS/OAS 转换为 Gerber")
            stage_names += [
                "扫描并规划分块",
                "初始化并行引擎",
                "并行压缩并合并输出",
                "格式化输出 Gerber",
                "校验输出并完成",
            ]
        stage_no = {name: i + 1 for i, name in enumerate(stage_names)}
        stage_total = len(stage_names)

        def log_stage(name: str, suffix: str = "") -> None:
            self.stage = name
            self._log(f"[{stage_no[name]}/{stage_total}] {name}{suffix}")

        log_stage(
            "读取输入文件",
            f"：{os.path.basename(source_path)}（{source_size / 1e6:.2f} MB）",
        )
        temp_dir = tempfile.mkdtemp(prefix=".gerberslim_", dir=out_dir)
        final_fd: Optional[int] = None
        executor: Optional[ProcessPoolExecutor] = None
        completed_ok = False
        f = None
        data = None

        try:
            input_path = source_path
            conv_info: dict = {}
            if needs_convert:
                if self._cancel.is_set():
                    raise EngineCancelled("用户已取消")
                from .converter import (
                    ConversionCancelled,
                    ConversionError,
                    convert_to_gerber,
                )

                # Intermediate converted Gerber lives only inside temp_dir and
                # is never left behind in the output folder.
                converted_tmp = os.path.join(temp_dir, "converted_source.gbr")
                conv_name = "GDS/OAS 转换为 Gerber"
                log_stage(
                    conv_name,
                    f"：{os.path.basename(source_path)} → "
                    f"{os.path.basename(output_path)}"
                    + ("（不压缩模式）" if no_compress else "（临时转换）"),
                )
                self._progress(
                    stage="convert",
                    source_path=source_path,
                    source_size=source_size,
                    total_input=source_size,
                )
                last_conv_log = [0]

                def conv_log(message: str) -> None:
                    self._log(f"[{stage_no[conv_name]}/{stage_total}] {message}")

                def conv_progress(event: dict) -> None:
                    self._progress(**event)
                    if event.get("done"):
                        return
                    polys = int(event.get("polygons", 0))
                    if polys - last_conv_log[0] >= 50000:
                        last_conv_log[0] = polys
                        self._log(
                            f"[{stage_no[conv_name]}/{stage_total}] 转换中："
                            f"{polys:,} 个多边形，"
                            f"{event.get('points', 0)} 点"
                        )

                try:
                    requested_layers = None
                    if self.options.gds_layers.strip():
                        parts = [
                            p.strip()
                            for p in self.options.gds_layers.replace(";", ",")
                            .replace(" ", ",")
                            .split(",")
                            if p.strip()
                        ]
                        if len(parts) > 1:
                            raise ValueError(
                                "一张图纸只能包含一层图形，GDS 层号只能指定单个层号"
                            )
                        try:
                            requested_layers = {int(parts[0])}
                        except ValueError as exc:
                            raise ValueError("GDS 层号必须为非负整数") from exc
                    conv_attempt = 0
                    while True:
                        conv_attempt += 1
                        try:
                            info = convert_to_gerber(
                                source_path,
                                converted_tmp,
                                log_cb=conv_log,
                                progress_cb=conv_progress,
                                cancel_event=self._cancel,
                                layers=requested_layers,
                                keep_library=self.options.keep_gds_library,
                                pause_event=self._pause,
                                output_format=profile.id,
                            )
                            break
                        except ConversionCancelled as exc:
                            raise EngineCancelled("用户已取消") from exc
                        except Exception as exc:
                            if self._cancel.is_set():
                                raise EngineCancelled("用户已取消") from exc
                            memory_exc = _is_memory_error(exc)
                            disk_exc = _is_disk_error(exc)
                            if (memory_exc or disk_exc) and conv_attempt < 6:
                                self.current_error = f"{type(exc).__name__}: {exc}"
                                self._log(
                                    f"[{stage_no[conv_name]}/{stage_total}] 转换阶段资源不足"
                                    f"（第 {conv_attempt} 次）：{self.current_error}；"
                                    "释放内存并等待系统资源恢复后重试…"
                                )
                                gc.collect()
                                try:
                                    from .converter import clear_library_cache
                                    clear_library_cache()
                                except Exception:
                                    pass
                                if disk_exc:
                                    if not guard.wait_disk_ready(
                                        f"磁盘空间不足（{type(exc).__name__}: {exc}）"
                                    ):
                                        raise EngineCancelled("用户已取消")
                                if memory_exc:
                                    delay = min(2.0, 0.35 * conv_attempt)
                                    if self._cancel.wait(delay):
                                        raise EngineCancelled("用户已取消")
                                    self._wait_if_paused()
                                    if not guard.wait_memory_ready():
                                        raise EngineCancelled("用户已取消")
                                if not guard.wait_ready():
                                    raise EngineCancelled("用户已取消")
                                self._wait_if_paused()
                                if self._cancel.is_set():
                                    raise EngineCancelled("用户已取消")
                                continue
                            if isinstance(exc, ConversionError):
                                raise ValueError(str(exc)) from exc
                            raise
                except ConversionCancelled as exc:
                    raise EngineCancelled("用户已取消") from exc
                except ConversionError as exc:
                    raise ValueError(str(exc)) from exc
                if self._cancel.is_set():
                    raise EngineCancelled("用户已取消")
                conv_info = info
                log_stage(
                    conv_name,
                    f" 完成：{info['polygons']:,} 个多边形 · "
                    f"{info['output_size'] / 1e6:.2f} MB",
                )
                input_path = converted_tmp

            if self._cancel.is_set():
                raise EngineCancelled("用户已取消")
            self._wait_if_paused()

            if no_compress:
                self._log("不压缩模式：跳过几何压缩，仅输出压缩前的标准 Gerber 图纸")
                if needs_convert:
                    target_tmp = input_path
                    uncompressed_size = os.path.getsize(target_tmp)
                    uncompressed_stats = Stats(
                        regions=int(conv_info.get("polygons", 0)),
                        contours=int(conv_info.get("polygons", 0)),
                        vertices_in=int(conv_info.get("points", 0)),
                        vertices_out=int(conv_info.get("points", 0)),
                    )
                else:
                    format_name = "格式化输出 Gerber"
                    log_stage(
                        format_name,
                        f"：目标 {profile.label}（不压缩模式）…",
                    )
                    target_tmp = os.path.join(temp_dir, "target_output.gbr")
                    self._progress(
                        stage="format",
                        total_input=source_size,
                        format_done=0,
                        format_total=source_size,
                        profile=profile.short_label,
                    )
                    last_format_event = [0.0]

                    def format_progress_nc(done: int, total: int) -> None:
                        now = time.monotonic()
                        if done < total and now - last_format_event[0] < 0.25:
                            return
                        last_format_event[0] = now
                        self._progress(
                            stage="format",
                            total_input=source_size,
                            format_done=done,
                            format_total=total,
                            profile=profile.short_label,
                        )

                    try:
                        rewrite_gerber(
                            source_path,
                            target_tmp,
                            profile.id,
                            cancel_event=self._cancel,
                            pause_event=self._pause,
                            log_cb=self._log,
                            progress_cb=format_progress_nc,
                            tolerance_um=float(self.options.tolerance_um),
                        )
                    except TargetFormatError as exc:
                        raise ValueError(
                            f"目标 Gerber 格式转换失败（{profile.label}）：{exc}"
                        ) from exc
                    except InterruptedError as exc:
                        raise EngineCancelled("用户已取消") from exc
                    uncompressed_size = source_size
                    uncompressed_stats = Stats()

                final_name = "校验输出并完成"
                log_stage(final_name, "：正在校验目标 Gerber 兼容性并写入最终输出…")
                target_size = os.path.getsize(target_tmp)
                self._progress(
                    stage="validate",
                    total_input=uncompressed_size,
                    validate_done=0,
                    validate_total=target_size,
                    profile=profile.short_label,
                )
                last_validate_event = [0.0]

                def validate_progress_nc(done: int, total: int) -> None:
                    now = time.monotonic()
                    if done < total and now - last_validate_event[0] < 0.25:
                        return
                    last_validate_event[0] = now
                    self._progress(
                        stage="validate",
                        total_input=uncompressed_size,
                        validate_done=done,
                        validate_total=total,
                        profile=profile.short_label,
                    )

                try:
                    validation = validate_target_file(
                        target_tmp,
                        profile.id,
                        cancel_event=self._cancel,
                        progress_cb=validate_progress_nc,
                    )
                except (GerberValidationError, TargetFormatError):
                    if self._cancel.is_set():
                        raise EngineCancelled("用户已取消")
                    raise
                except InterruptedError as exc:
                    raise EngineCancelled("用户已取消") from exc
                self._log(
                    f"[{stage_no[final_name]}/{stage_total}] "
                    f"Gerber 版本校验通过：{validation.display()}"
                )
                elapsed = time.monotonic() - started
                if self._cancel.is_set():
                    raise EngineCancelled("用户已取消")
                os.replace(target_tmp, output_path)
                out_size = os.path.getsize(output_path)
                result = CompressionResult(
                    input_path=source_path,
                    output_path=output_path,
                    input_size=uncompressed_size,
                    output_size=out_size,
                    elapsed_s=elapsed,
                    chunks=0,
                    stats=uncompressed_stats,
                    warnings=[],
                    workers=1,
                    chunk_size_bytes=0,
                    source_path=source_path,
                    source_size=source_size,
                    converted_path="",
                    gerber_version=validation.display(),
                )
                self._log(
                    f"[{stage_no[final_name]}/{stage_total}] 完成（不压缩模式）："
                    f"{os.path.basename(output_path)} · {format_duration(elapsed)}"
                )
                self._progress(
                    stage="done",
                    total_input=uncompressed_size,
                    input_done=uncompressed_size,
                    output_bytes=out_size,
                    chunks_done=0,
                    stats=uncompressed_stats.as_dict(),
                    result=result,
                )
                self._worker_result = result
                completed_ok = True
                return result

            opts, max_pending = effective_options(self.options, self.hw)
            if profile.disabled_options:
                forced = {
                    name: False for name in profile.disabled_options
                    if hasattr(opts, name)
                }
                if forced:
                    opts = replace(opts, **forced)
            file_size = os.path.getsize(input_path)
            if file_size <= 0:
                raise ValueError("转换后的 Gerber 为空")
            status_ctx["total_input"] = file_size
            guard.set_input_size(file_size)

            # Keep small files parallel too: a 16 MB fixed chunk would dispatch a
            # 1.5 MB layout as a single job and leave seven workers idle.
            chunk_size = int(opts.chunk_size_mb * 1024 * 1024)
            if not self.options.chunk_size_mb:
                target = max(256 << 10, file_size // max(1, opts.workers * 4))
                target = (target // (64 << 10)) * (64 << 10)
                chunk_size = min(chunk_size, target)
                self._log(
                    f"自适应分块 {chunk_size / (1024 * 1024):.2f} MB "
                    f"（{max(1, (file_size + chunk_size - 1) // chunk_size)} 块）"
                )

            if self._cancel.is_set():
                raise EngineCancelled("用户已取消")
            tmp_output = os.path.join(temp_dir, "output.tmp")
            stats = Stats()
            warnings: list[str] = []
            chunks_done = 0
            bytes_done = 0
            output_bytes = 0
            ctx = mp.get_context("spawn")
            current_workers = max(1, int(opts.workers))

            self._log(
                f"输入 {file_size / (1024 ** 3):.3f} GB · {opts.workers} 进程 · "
                f"分块 {chunk_size / (1024 * 1024):.2f} MB · "
                f"内存预算 {opts.memory_limit_gb:.2f} GB"
            )
            scan_name = "扫描并规划分块"
            log_stage(scan_name, f"：{file_size / 1e6:.2f} MB")
            self._progress(stage="scan", total_input=file_size, workers=opts.workers,
                           chunk_size=chunk_size / (1024 * 1024))

            f, data = _open_readonly(input_path)
            # The fast path needs absolute coordinates and no step-repeat
            # blocks.  Fall back to the state-carrying streaming parser if
            # either is present.
            fast_ok = bool(opts.fast_mode)
            header_state = None
            last_scan_pct = [-10.0]

            def scan_progress(done: int, total: int) -> None:
                if self._cancel.is_set():
                    raise EngineCancelled("用户已取消")
                self._wait_if_paused()
                if self._cancel.is_set():
                    raise EngineCancelled("用户已取消")
                pct = 100.0 * done / max(1, total)
                self._progress(
                    stage="scan",
                    total_input=total,
                    scanned=done,
                    input_done=done,
                    workers=opts.workers,
                    chunk_size=chunk_size / (1024 * 1024),
                )
                if done >= total or pct >= last_scan_pct[0] + 10.0:
                    last_scan_pct[0] = pct
                    self._log(
                        f"[{stage_no[scan_name]}/{stage_total}] 扫描文件："
                        f"{pct:.0f}%（{done / 1e6:.1f}/{total / 1e6:.1f} MB）"
                    )

            if needs_convert:
                # convert_to_gerber emits canonical G36/G37 region Gerber
                # with no step-repeat; skip the full-file pre-scan.
                has_regions, has_step_repeat = True, False
            else:
                has_regions, has_step_repeat = scan_gerber_features(
                    data, file_size, progress_cb=scan_progress
                )
            if has_step_repeat:
                raise RegionError(
                    "文件包含步进重复 (%SR)，当前版本暂不支持安全压缩该指令；"
                    "请先在 CAM 软件中展开步进重复后重试。"
                )
            no_regions = not has_regions
            try:
                if not fast_ok:
                    raise FastPathUnsupported("用户选择兼容模式")
                if no_regions:
                    self._log("未发现 G36 区域；闭合铜面将转换为填充区域，细走线按 D01 优化")
                    header_state = parse_preamble(data, file_size)
                else:
                    header_state = parse_header(data, file_size)
            except FastPathUnsupported as exc:
                if "步进重复" in str(exc) or "SR" in str(exc):
                    raise RegionError(
                        "文件包含步进重复 (%SR)，当前版本暂不支持安全压缩该指令；"
                        "请先在 CAM 软件中展开步进重复后重试。"
                    ) from exc
                fast_ok = False
                if header_state is None:
                    header_state = parse_prefix_state(data, file_size)
                self._log(f"启用兼容扫描模式：{exc}")
            if fast_ok:
                self._log("引擎：并行独立分块 + 状态前置（快速路径）")
            else:
                self._log("引擎：顺序状态跟踪 + 分块（兼容路径）")
            # Aperture definitions normally live in the header.  Scanning only
            # the header avoids faulting a 10 GB mapping into RSS just to find
            # a handful of D-codes.  The generated range starts at D10000,
            # well above ordinary legacy aperture numbers.
            header_scan_limit = min(file_size, 16 << 20)
            if data.find(b"%AB", 0, header_scan_limit) >= 0:
                raise RegionError(
                    "文件包含块光圈 (%AB)，当前版本暂不支持安全压缩；"
                    "请先在 CAM 软件中展开块光圈后重试。"
                )
            # Always collect source D-codes from the header, including
            # pure-D01 files.  Otherwise a generated aperture can redefine the
            # source aperture (e.g. D10) and corrupt every stroke using it.
            used_apertures = collect_aperture_ids(data, header_scan_limit)
            aperture_widths = collect_aperture_diameters(
                data, header_scan_limit,
                header_state.format.decimals if header_state is not None else 6,
            )
            disable_d01_fill = not bool(
                getattr(opts, "fill_closed_paths", False)
            )
            if not disable_d01_fill:
                try:
                    _ff = data.find(b"%TF.FileFunction", 0, header_scan_limit)
                    if _ff >= 0:
                        _ff_end = data.find(b"*%", _ff, min(header_scan_limit, _ff + 512))
                        if _ff_end < 0:
                            _ff_end = min(header_scan_limit, _ff + 256)
                        _ff_txt = bytes(data[_ff:_ff_end]).upper()
                        if any(tok in _ff_txt for tok in (
                            b",PROFILE", b",LEGEND", b",COMPONENT", b",ASSEMBLY",
                            b",KEEPOUT", b",OTHER",
                        )):
                            disable_d01_fill = True
                except Exception:
                    pass
            # Gerbv's aperture table is limited to D9999.  Find a contiguous
            # free block for generated apertures.  The block is reused in every
            # chunk via redefinition, which avoids collisions and keeps common
            # viewers happy.
            aperture_base = 10
            free_size = 0
            candidates = sorted(x for x in used_apertures if 10 <= x <= 9999)
            cursor = 10
            best = (10, 0)
            for value in candidates + [10000]:
                if value > cursor:
                    gap = value - cursor
                    if gap > best[1]:
                        best = (cursor, gap)
                cursor = max(cursor, value + 1)
            aperture_base, free_size = best
            if free_size < 1:
                # No low D-code available in the source namespace; use a
                # single high fallback.  This is only reachable for pathological
                # files that already exhaust D10..D9999.
                aperture_base = 10000
                free_size = 1000
            if fast_ok:
                first_len = first_chunk_len(chunk_size, file_size)
                if file_size > first_len:
                    expected_chunks = 1 + (
                        (file_size - first_len + chunk_size - 1) // chunk_size
                    )
                else:
                    expected_chunks = 1
            else:
                expected_chunks = max(1, (file_size + chunk_size - 1) // chunk_size)
            if expected_chunks > free_size:
                # Not enough free D-codes for one unique block per chunk.
                # Enlarge chunks so every chunk still gets at least one code
                # instead of silently reusing the first block.
                chunk_size = max(
                    chunk_size, (file_size + free_size - 1) // free_size
                )
                if fast_ok:
                    first_len = first_chunk_len(chunk_size, file_size)
                    if file_size > first_len:
                        expected_chunks = 1 + (
                            (file_size - first_len + chunk_size - 1) // chunk_size
                        )
                    else:
                        expected_chunks = 1
                else:
                    expected_chunks = max(
                        1, (file_size + chunk_size - 1) // chunk_size
                    )
                self._log(
                    f"空闲 D 码不足以分配 {expected_chunks} 个分块；"
                    f"分块增大到 {chunk_size / (1024 * 1024):.2f} MB"
                )
            block = max(1, free_size // expected_chunks)
            self._log(
                f"源文件 D 码 {len(used_apertures)} 个；新增光圈使用 "
                f"D{aperture_base}..D{aperture_base + min(free_size, 1000) - 1}"
            )
            if current_workers > expected_chunks:
                current_workers = expected_chunks
                self._log(
                    f"分块数 {expected_chunks} 少于请求的 {opts.workers} 进程，"
                    f"按 {current_workers} 进程启动以省去空闲 worker。"
                )
            init_name = "初始化并行引擎"
            log_stage(
                init_name,
                f"：{current_workers} 进程 · 分块 {chunk_size / (1024 * 1024):.2f} MB",
            )
            self._progress(
                stage="init",
                total_input=file_size,
                chunks_total=expected_chunks,
                workers=current_workers,
                chunk_size=chunk_size / (1024 * 1024),
            )

            final_fd = os.open(
                tmp_output, os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o644
            )
            executor = _make_executor(current_workers, ctx, self._cancel, self._pause)
            self._register_executor(executor)
            cfg = WorkConfig(
                tolerance_um=opts.tolerance_um,
                simplify_lines=opts.simplify_lines,
                fit_arcs=opts.fit_arcs,
                fit_circles=opts.fit_circles,
                flash_circles=opts.flash_circles,
                recover_capsules=opts.recover_capsules,
                recover_merged_strokes=opts.recover_merged_strokes,
                max_contour_points=opts.max_contour_points,
                aperture_base=aperture_base,
                aperture_limit=max(1, min(1000, free_size)),
                aperture_widths=aperture_widths,
                disable_d01_fill=disable_d01_fill,
                verbose=opts.verbose,
            )
            safe_cfg = replace(
                cfg,
                recover_merged_strokes=False,
                max_contour_points=min(cfg.max_contour_points, 500_000),
            )
            pending: deque[_ChunkTask] = deque()
            pending_limit = max(1, int(max_pending))
            last_report = 0.0
            last_heartbeat = time.monotonic()
            last_status_log = time.monotonic()
            last_complete_at = time.monotonic()
            first_chunk_logged = False
            chunks_submitted = 0
            compress_name = "并行压缩并合并输出"
            last_chunk_pct = [0.0]
            self._log(
                f"[{stage_no[compress_name]}/{stage_total}] {compress_name}："
                f"0/{expected_chunks} 分块"
            )
            # Immediately enter the compress stage in the UI instead of
            # leaving it on "扫描文件…" while planning/queueing chunks.
            self._progress(
                stage="compress",
                total_input=file_size,
                scanned=0,
                input_done=0,
                output_bytes=0,
                chunks_done=0,
                chunks_total=expected_chunks,
                chunks_submitted=0,
                chunks_ready=0,
                in_flight=0,
                waiting_chunk=0 if expected_chunks else None,
                elapsed_s=0.0,
                stats={},
            )

            def pending_counts():
                ready = 0
                for t in pending:
                    if t.final_error is not None:
                        ready += 1
                    elif t.future is not None and t.future.done():
                        ready += 1
                head_idx = pending[0].spec.index if pending else None
                return ready, head_idx

            def report_progress(
                extra_scanned: int = 0,
                *,
                force: bool = False,
                heartbeat: bool = False,
                planning_pos: Optional[int] = None,
            ) -> None:
                nonlocal last_report, last_heartbeat, last_status_log
                nonlocal first_chunk_logged
                status_ctx["total_input"] = file_size
                status_ctx["input_done"] = min(file_size, bytes_done + extra_scanned)
                status_ctx["chunks_done"] = chunks_done
                status_ctx["stats"] = stats.as_dict()
                now = time.monotonic()
                if not force and now - last_report <= 0.15:
                    return
                last_report = now
                if heartbeat:
                    last_heartbeat = now
                ready, head_idx = pending_counts()
                in_flight = max(0, len(pending) - ready)
                elapsed = now - started
                scanned = min(
                    file_size,
                    planning_pos if planning_pos is not None else bytes_done + extra_scanned,
                )
                self._progress(
                    stage="compress",
                    total_input=file_size,
                    scanned=scanned,
                    input_done=bytes_done,
                    output_bytes=output_bytes,
                    chunks_done=chunks_done,
                    chunks_total=expected_chunks,
                    chunks_submitted=chunks_submitted,
                    chunks_ready=ready,
                    in_flight=in_flight,
                    pending_total=len(pending),
                    waiting_chunk=head_idx,
                    elapsed_s=elapsed,
                    stats=stats.as_dict(),
                )
                pct = 100.0 * bytes_done / max(1, file_size)
                log_due = (
                    pct >= last_chunk_pct[0] + 5.0
                    or bytes_done >= file_size
                )
                if force and chunks_done == 1 and not first_chunk_logged:
                    first_chunk_logged = True
                    log_due = True
                if log_due:
                    last_chunk_pct[0] = pct
                    last_status_log = now
                    self._log(
                        f"[{stage_no[compress_name]}/{stage_total}] "
                        f"{compress_name}：{chunks_done}/{expected_chunks} 分块，"
                        f"{pct:.1f}%（{bytes_done / 1e6:.1f}/"
                        f"{file_size / 1e6:.1f} MB）"
                    )
                elif (heartbeat and now - last_status_log >= 5.0
                      and now - last_complete_at >= 5.0):
                    last_status_log = now
                    wait_part = (
                        f"，等待分块 #{head_idx}" if head_idx is not None else ""
                    )
                    self._log(
                        f"[{stage_no[compress_name]}/{stage_total}] "
                        f"{compress_name}：已完成 {chunks_done}/{expected_chunks} 分块，"
                        f"已派发 {chunks_submitted}，处理中 {in_flight}，"
                        f"待合并就绪 {ready}{wait_part}，"
                        f"已用时 {format_duration(elapsed)}"
                    )

            def plan_progress(pos: int) -> None:
                """Called from slow compatibility chunk planning."""
                if self._cancel.is_set():
                    raise EngineCancelled("用户已取消")
                now = time.monotonic()
                if now - last_heartbeat < 0.5:
                    return
                report_progress(
                    force=True,
                    heartbeat=True,
                    planning_pos=min(file_size, pos),
                )

            def wait_for_resources(disk: bool = False) -> None:
                if disk:
                    if not guard.wait_disk_ready():
                        raise EngineCancelled("用户已取消")
                if not guard.wait_ready():
                    raise EngineCancelled("用户已取消")
                self._wait_if_paused()
                if self._cancel.is_set():
                    raise EngineCancelled("用户已取消")

            def write_all(view: bytes, base: int) -> None:
                offset = 0
                while offset < len(view):
                    try:
                        n = os.write(final_fd, view[offset:offset + (8 << 20)])
                        if n <= 0:
                            raise OSError(errno.EIO, "short write")
                        offset += n
                    except OSError as exc:
                        if not _is_disk_error(exc):
                            raise
                        os.ftruncate(final_fd, base)
                        os.lseek(final_fd, base, os.SEEK_SET)
                        self._log(
                            f"写入输出时磁盘空间不足：{type(exc).__name__}: {exc}；"
                            "等待磁盘空间释放后自动重试…"
                        )
                        if not guard.wait_disk_ready(f"磁盘空间不足（{exc}）"):
                            raise EngineCancelled("用户已取消")
                        offset = 0

            use_sendfile = hasattr(os, "sendfile") and os.name != "nt"

            def append_part(part_path: str) -> None:
                nonlocal use_sendfile
                base = os.lseek(final_fd, 0, os.SEEK_CUR)
                while True:
                    try:
                        with open(part_path, "rb", buffering=0) as src:
                            if use_sendfile:
                                try:
                                    # Kernel-side zero-copy copy where supported
                                    # (Linux/macOS): avoids bouncing every output
                                    # byte through Python user-space buffers.
                                    while True:
                                        sent = os.sendfile(
                                            final_fd, src.fileno(), None, 8 << 20
                                        )
                                        if sent == 0:
                                            break
                                    return
                                except OSError as exc:
                                    if _is_disk_error(exc):
                                        raise
                                    # sendfile unsupported on this filesystem;
                                    # reset and use the portable copy loop.
                                    use_sendfile = False
                                    os.ftruncate(final_fd, base)
                                    os.lseek(final_fd, base, os.SEEK_SET)
                                    continue
                            while True:
                                block_data = src.read(8 << 20)
                                if not block_data:
                                    break
                                offset = 0
                                while offset < len(block_data):
                                    n = os.write(final_fd, block_data[offset:])
                                    if n <= 0:
                                        raise OSError(errno.EIO, "short write")
                                    offset += n
                        return
                    except OSError as exc:
                        if not _is_disk_error(exc):
                            raise
                        os.ftruncate(final_fd, base)
                        os.lseek(final_fd, base, os.SEEK_SET)
                        self._log(
                            f"写入输出时磁盘空间不足：{type(exc).__name__}: {exc}；"
                            "等待磁盘空间释放后自动重试…"
                        )
                        if not guard.wait_disk_ready(f"磁盘空间不足（{exc}）"):
                            raise EngineCancelled("用户已取消")

            def append_raw_range(start: int, end: int) -> int:
                base = os.lseek(final_fd, 0, os.SEEK_CUR)
                pos = start
                while pos < end:
                    nbytes = min(8 << 20, end - pos)
                    view = data[pos:pos + nbytes]
                    offset = 0
                    while offset < len(view):
                        try:
                            n = os.write(final_fd, view[offset:])
                            if n <= 0:
                                raise OSError(errno.EIO, "short write")
                            offset += n
                        except OSError as exc:
                            if not _is_disk_error(exc):
                                raise
                            os.ftruncate(final_fd, base)
                            os.lseek(final_fd, base, os.SEEK_SET)
                            self._log(
                                f"写入输出时磁盘空间不足：{type(exc).__name__}: {exc}；"
                                "等待磁盘空间释放后自动重试…"
                            )
                            if not guard.wait_disk_ready(f"磁盘空间不足（{exc}）"):
                                raise EngineCancelled("用户已取消")
                            # Restart this raw range from its beginning.
                            pos = start
                            offset = 0
                            view = data[pos:pos + min(8 << 20, end - pos)]
                            continue
                    pos += nbytes
                return end - start

            def remove_part(path: str) -> None:
                try:
                    os.unlink(path)
                except OSError:
                    pass

            def finish_chunk_success(task: _ChunkTask, result: WorkerResult) -> None:
                nonlocal chunks_done, bytes_done, output_bytes, last_complete_at
                append_part(result.part_path)
                remove_part(result.part_path)
                stats.add(result.stats)
                if result.warnings:
                    for w in result.warnings:
                        if w not in warnings and len(warnings) < 200:
                            warnings.append(w)
                chunks_done += 1
                bytes_done += result.input_bytes
                output_bytes += result.output_bytes
                last_complete_at = time.monotonic()
                report_progress(force=True)

            def fallback_raw_chunk(task: _ChunkTask, short_error: str) -> None:
                nonlocal chunks_done, bytes_done, output_bytes, last_complete_at
                spec = task.spec
                remove_part(task.part_path)
                written = append_raw_range(spec.start, spec.end)
                chunks_done += 1
                bytes_done += spec.end - spec.start
                output_bytes += written
                warning = (
                    f"分块 #{spec.index}（字节 {spec.start}-{spec.end}）"
                    f"连续失败后按原样保留，未压缩该分块：{short_error}"
                )
                if warning not in warnings and len(warnings) < 200:
                    warnings.append(warning)
                self._log(
                    f"[{stage_no[compress_name]}/{stage_total}] 分块 #{spec.index} "
                    f"连续失败，已按原样保留并继续处理其余分块：{short_error}"
                )
                last_complete_at = time.monotonic()
                report_progress(force=True)

            max_resource_retries = 4
            max_other_retries = 1
            try:
                max_resource_retries = max(
                    0, int(os.environ.get("GERBERSLIM_MAX_RESOURCE_RETRIES", "4"))
                )
            except ValueError:
                pass
            try:
                max_other_retries = max(
                    0, int(os.environ.get("GERBERSLIM_MAX_OTHER_RETRIES", "1"))
                )
            except ValueError:
                pass
            pool_broken_count = 0

            def rebuild_executor() -> None:
                nonlocal executor, current_workers, pool_broken_count
                pool_broken_count += 1
                if pool_broken_count >= 2 and current_workers > 1:
                    new_workers = max(1, current_workers // 2)
                    if new_workers != current_workers:
                        self._log(
                            f"并行进程数由 {current_workers} 降为 {new_workers}，"
                            "以降低内存压力并继续完成任务。"
                        )
                        current_workers = new_workers
                old = executor
                executor = None
                self._abort_executor(old)
                if self._cancel.is_set():
                    raise EngineCancelled("用户已取消")
                if not guard.wait_ready():
                    raise EngineCancelled("用户已取消")
                self._wait_if_paused()
                if self._cancel.is_set():
                    raise EngineCancelled("用户已取消")
                gc.collect()
                last_exc = None
                rebuilt = False
                for _attempt in range(6):
                    if self._cancel.is_set():
                        raise EngineCancelled("用户已取消")
                    self._wait_if_paused()
                    try:
                        executor = _make_executor(
                            current_workers, ctx, self._cancel, self._pause
                        )
                        self._register_executor(executor)
                        for queued in pending:
                            if self._cancel.is_set():
                                raise EngineCancelled("用户已取消")
                            if queued.final_error is not None:
                                continue
                            remove_part(queued.part_path)
                            queued.future = executor.submit(
                                process_chunk,
                                input_path,
                                queued.spec,
                                safe_cfg if queued.safe_mode else cfg,
                                queued.part_path,
                            )
                        rebuilt = True
                        break
                    except BaseException as exc:
                        if self._cancel.is_set():
                            raise EngineCancelled("用户已取消")
                        if not _is_pool_broken(exc):
                            raise
                        last_exc = exc
                        pool_broken_count += 1
                        old = executor
                        executor = None
                        self._abort_executor(old)
                        if pool_broken_count >= 2 and current_workers > 1:
                            new_workers = max(1, current_workers // 2)
                            if new_workers != current_workers:
                                self._log(
                                    f"并行进程数由 {current_workers} 降为 "
                                    f"{new_workers}，以降低内存压力并继续完成任务。"
                                )
                                current_workers = new_workers
                        gc.collect()
                if not rebuilt:
                    raise RegionError(
                        "工作进程池多次重建失败，无法继续安全压缩："
                        f"{type(last_exc).__name__}: {last_exc}"
                    )
                self._log(
                    f"工作进程池已重建（{current_workers} 进程），"
                    f"重新提交 {len(pending)} 个待处理分块继续压缩。"
                )

            def handle_task_failure(
                task: _ChunkTask, exc: BaseException, *, from_drain: bool = True
            ) -> None:
                nonlocal pending_limit
                if self._cancel.is_set():
                    raise EngineCancelled("用户已取消")
                task.attempts += 1
                short_error = f"{type(exc).__name__}: {exc}"
                if len(short_error) > 600:
                    short_error = short_error[:600] + "…"
                if any(token in str(exc) for token in (
                    "内部状态校验失败", "几何一致性校验失败", "拒绝静默丢失图形"
                )):
                    # Never downgrade a geometric/state consistency failure to
                    # raw bytes: surface it so the user sees the real problem.
                    raise RegionError(f"压缩校验失败：{short_error}")
                self._last_worker_error = (
                    f"分块 #{task.spec.index} 第 {task.attempts} 次：{short_error}"
                )
                pool_broken = _is_pool_broken(exc)
                mem_error = _is_memory_error(exc)
                disk_error = _is_disk_error(exc)
                resource_error = pool_broken or mem_error or disk_error
                max_retries = max_resource_retries if resource_error else max_other_retries
                self._log(
                    f"[{stage_no[compress_name]}/{stage_total}] 分块 "
                    f"#{task.spec.index} 第 {task.attempts} 次处理失败："
                    f"{type(exc).__name__}: {exc}"
                )
                if task.attempts > max_retries:
                    if from_drain:
                        fallback_raw_chunk(task, short_error)
                    else:
                        # Called while submitting chunk #N (N > 0): never write
                        # its raw bytes ahead of earlier pending chunks.  Queue
                        # it in order and let drain_one emit it when it reaches
                        # the head of the deque.
                        task.final_error = short_error
                        pending.append(task)
                    return

                # Lower concurrency on resource pressure; use safer options
                # from the second attempt onwards.
                if resource_error:
                    new_limit = max(1, min(pending_limit // 2, max(1, current_workers)))
                    if new_limit != pending_limit:
                        pending_limit = new_limit
                        self._log(
                            f"资源受限，并行在途分块上限降为 {pending_limit}，"
                            "等待系统资源释放后继续重试。"
                        )
                if mem_error or task.attempts >= 2:
                    task.safe_mode = True

                remove_part(task.part_path)
                gc.collect()
                if disk_error:
                    wait_for_resources(disk=True)
                elif mem_error:
                    # A MemoryError proves the allocation failed even if a
                    # coarse "available memory" sample still looks healthy
                    # (background heavy processes, fragmentation or OS commit
                    # limits).  Always back off, wait for guard headroom, then
                    # retry with the lower-memory safe options.
                    reason = guard.check()
                    if reason:
                        guard.report(reason)
                    delay = min(2.0, 0.35 * task.attempts)
                    if self._cancel.wait(delay):
                        raise EngineCancelled("用户已取消")
                    self._wait_if_paused()
                    if not guard.wait_memory_ready():
                        raise EngineCancelled("用户已取消")
                    if not guard.wait_ready():
                        raise EngineCancelled("用户已取消")
                    self._wait_if_paused()
                    if self._cancel.is_set():
                        raise EngineCancelled("用户已取消")
                elif resource_error:
                    # Emit a wait status when resources are currently low.
                    reason = guard.check()
                    if reason:
                        guard.report(reason)
                    wait_for_resources()
                else:
                    # Deterministic/unknown chunk error: one clean retry with
                    # reduced options, no need to wait for system resources.
                    pass

                if pool_broken:
                    if from_drain:
                        pending.appendleft(task)
                    else:
                        pending.append(task)
                    rebuild_executor()
                else:
                    try:
                        task.future = executor.submit(
                            process_chunk,
                            input_path,
                            task.spec,
                            safe_cfg if task.safe_mode else cfg,
                            task.part_path,
                        )
                    except BaseException as submit_exc:
                        if self._cancel.is_set():
                            raise EngineCancelled("用户已取消")
                        if _is_pool_broken(submit_exc):
                            if from_drain:
                                pending.appendleft(task)
                            else:
                                pending.append(task)
                            rebuild_executor()
                            return
                        raise
                    if from_drain:
                        pending.appendleft(task)
                    else:
                        pending.append(task)

            def drain_one(block: bool = True, timeout: Optional[float] = None) -> bool:
                nonlocal chunks_done, bytes_done, output_bytes
                if not pending:
                    return False
                task = pending[0]
                if task.final_error is not None:
                    pending.popleft()
                    fallback_raw_chunk(task, task.final_error)
                    return True
                fut = task.future
                if block:
                    if timeout is None:
                        timeout = 0.25
                    while True:
                        if self._cancel.is_set():
                            raise EngineCancelled("用户已取消")
                        if self._pause.is_set():
                            return False
                        done, _ = futures_wait([fut], timeout=timeout)
                        if done:
                            if self._cancel.is_set():
                                raise EngineCancelled("用户已取消")
                            if self._pause.is_set():
                                return False
                            break
                        if self._cancel.is_set():
                            raise EngineCancelled("用户已取消")
                        if self._pause.is_set():
                            return False
                        if task.future is not fut:
                            return False
                        return False
                elif not fut.done():
                    return False
                try:
                    result: WorkerResult = fut.result()
                except BaseException as exc:
                    if pending and pending[0] is task:
                        pending.popleft()
                    if _is_cancel_error(exc) or self._cancel.is_set():
                        raise EngineCancelled("用户已取消")
                    handle_task_failure(task, exc)
                    return True
                if pending and pending[0] is task:
                    pending.popleft()
                finish_chunk_success(task, result)
                return True

            if fast_ok:
                chunk_iter = iter_fast_chunks(
                    data, file_size, chunk_size, self._cancel, header_state,
                    allow_d02_splits=no_regions,
                    known_no_regions=no_regions,
                )
            else:
                chunk_iter = iter_chunks(
                    data, file_size, chunk_size, self._cancel,
                    progress_cb=plan_progress,
                )
            def drain_ready() -> None:
                while pending:
                    head = pending[0]
                    if head.final_error is not None:
                        drain_one(block=False)
                        continue
                    fut = head.future
                    if fut is not None and fut.done():
                        drain_one(block=False)
                        continue
                    break

            exhausted = False
            while not exhausted or pending:
                if self._cancel.is_set():
                    raise EngineCancelled("用户已取消")
                self._wait_if_paused()
                # Submit work only while the OS has headroom.  In-flight tasks
                # are allowed to finish; their completion releases memory.
                while not exhausted and len(pending) < pending_limit:
                    if self._pause.is_set():
                        break
                    reason = guard.check()
                    if reason:
                        guard.report(reason)
                        break
                    if self._pause.is_set():
                        break
                    try:
                        spec = next(chunk_iter)
                    except StopIteration:
                        exhausted = True
                        break
                    except FastPathUnsupported as exc:
                        if "步进重复" in str(exc) or "SR" in str(exc):
                            raise RegionError(
                                "文件包含步进重复 (%SR)，当前版本暂不支持安全压缩该指令；"
                                "请先在 CAM 软件中展开步进重复后重试。"
                            ) from exc
                        raise
                    chunk_base = aperture_base + spec.index * block
                    remaining = aperture_base + free_size - chunk_base
                    if remaining <= 0:
                        raise RegionError(
                            "分块数量超过空闲 D 码容量，无法为每个分块分配独立光圈块；"
                            "请增大分块大小后重试"
                        )
                    chunk_limit = min(1000, block, remaining)
                    spec.aperture_base = chunk_base
                    spec.aperture_limit = max(1, chunk_limit)
                    if self._cancel.is_set():
                        raise EngineCancelled("用户已取消")
                    part_path = os.path.join(temp_dir, f"part_{spec.index:06d}.gbr")
                    task = _ChunkTask(spec, part_path)
                    chunks_submitted += 1
                    try:
                        future = executor.submit(
                            process_chunk,
                            input_path,
                            spec,
                            cfg,
                            part_path,
                        )
                    except BaseException as exc:
                        if self._cancel.is_set():
                            raise EngineCancelled("用户已取消")
                        if _is_pool_broken(exc):
                            # The pool died while submitting: treat as a pool
                            # failure for this task, rebuild and resubmit in
                            # strict chunk order.
                            handle_task_failure(task, exc, from_drain=False)
                            drain_ready()
                            if time.monotonic() - last_heartbeat >= 0.5:
                                report_progress(heartbeat=True)
                            continue
                        raise
                    else:
                        task.future = future
                        pending.append(task)
                    # Interleave draining with submission so completed chunks
                    # are merged and reported while the queue is still filling.
                    drain_ready()
                    if time.monotonic() - last_heartbeat >= 0.5:
                        report_progress(heartbeat=True)
                if pending:
                    drain_ready()
                    if not pending:
                        continue
                    progressed = drain_one(block=True, timeout=0.25)
                    if not progressed:
                        reason = guard.check()
                        if reason:
                            guard.report(reason)
                        status_ctx["total_input"] = file_size
                        status_ctx["input_done"] = bytes_done
                        status_ctx["chunks_done"] = chunks_done
                        status_ctx["stats"] = stats.as_dict()
                        if time.monotonic() - last_heartbeat >= 0.5:
                            report_progress(heartbeat=True)
                elif not exhausted:
                    reason = guard.check()
                    if reason:
                        guard.report(reason)
                        if not guard.wait_ready():
                            raise EngineCancelled("用户已取消")
                        self._wait_if_paused()
                        if self._cancel.is_set():
                            raise EngineCancelled("用户已取消")
                    if time.monotonic() - last_heartbeat >= 0.5:
                        report_progress(heartbeat=True)
                else:
                    break

            if self._cancel.is_set():
                raise EngineCancelled("用户已取消")
            self._wait_if_paused()
            if self._cancel.is_set():
                raise EngineCancelled("用户已取消")
            # final_fd is an intermediate file in the private temp directory
            # that is immediately consumed by rewrite_gerber; forcing a disk
            # fsync here only adds latency without improving final-output
            # durability (the final target file is written/replaced later).
            os.close(final_fd)
            final_fd = None

            profile = get_profile(self.options.output_format)
            format_name = "格式化输出 Gerber"
            log_stage(
                format_name,
                f"：目标 {profile.label}（{os.path.basename(tmp_output)}）…",
            )
            target_tmp = os.path.join(temp_dir, "target_output.gbr")
            self._progress(
                stage="format",
                total_input=file_size,
                format_done=0,
                format_total=os.path.getsize(tmp_output),
                profile=profile.short_label,
            )
            last_format_event = [0.0]

            def format_progress(done: int, total: int) -> None:
                now = time.monotonic()
                if done < total and now - last_format_event[0] < 0.25:
                    return
                last_format_event[0] = now
                self._progress(
                    stage="format",
                    total_input=file_size,
                    format_done=done,
                    format_total=total,
                    profile=profile.short_label,
                )

            try:
                rewrite_gerber(
                    tmp_output,
                    target_tmp,
                    profile.id,
                    cancel_event=self._cancel,
                    pause_event=self._pause,
                    log_cb=self._log,
                    progress_cb=format_progress,
                    tolerance_um=float(opts.tolerance_um),
                )
            except TargetFormatError as exc:
                raise ValueError(
                    f"目标 Gerber 格式转换失败（{profile.label}）：{exc}"
                ) from exc
            except InterruptedError as exc:
                raise EngineCancelled("用户已取消") from exc
            self._log(
                f"[{stage_no[format_name]}/{stage_total}] 目标格式输出完成："
                f"{profile.short_label}"
            )
            final_name = "校验输出并完成"
            log_stage(final_name, "：正在校验目标 Gerber 兼容性并写入最终输出…")
            target_size = os.path.getsize(target_tmp)
            self._progress(
                stage="validate",
                total_input=file_size,
                validate_done=0,
                validate_total=target_size,
                profile=profile.short_label,
            )
            last_validate_event = [0.0]

            def validate_progress(done: int, total: int) -> None:
                now = time.monotonic()
                if done < total and now - last_validate_event[0] < 0.25:
                    return
                last_validate_event[0] = now
                self._progress(
                    stage="validate",
                    total_input=file_size,
                    validate_done=done,
                    validate_total=total,
                    profile=profile.short_label,
                )

            try:
                validation = validate_target_file(
                    target_tmp, profile.id,
                    cancel_event=self._cancel,
                    progress_cb=validate_progress,
                )
            except (GerberValidationError, TargetFormatError):
                if self._cancel.is_set():
                    raise EngineCancelled("用户已取消")
                raise
            except InterruptedError as exc:
                raise EngineCancelled("用户已取消") from exc
            self._log(
                f"[{stage_no[final_name]}/{stage_total}] "
                f"Gerber 版本校验通过：{validation.display()}"
            )
            elapsed = time.monotonic() - started
            if self._cancel.is_set():
                raise EngineCancelled("用户已取消")
            os.replace(target_tmp, output_path)
            result = CompressionResult(
                input_path=source_path,
                output_path=output_path,
                input_size=file_size,
                output_size=os.path.getsize(output_path),
                elapsed_s=elapsed,
                chunks=chunks_done,
                stats=stats,
                warnings=warnings,
                workers=current_workers,
                chunk_size_bytes=int(chunk_size),
                source_path=source_path,
                source_size=source_size,
                converted_path="",
                gerber_version=validation.display(),
            )
            self._log(
                f"[{stage_no[final_name]}/{stage_total}] 完成："
                f"{os.path.basename(output_path)} · {format_duration(elapsed)}"
            )
            self._progress(
                stage="done",
                total_input=file_size,
                input_done=file_size,
                output_bytes=result.output_size,
                chunks_done=chunks_done,
                stats=stats.as_dict(),
                result=result,
            )
            self._worker_result = result
            completed_ok = True
            return result
        except (EngineCancelled, CancelledError, InterruptedError):
            raise EngineCancelled("用户已取消")
        except FastPathUnsupported as exc:
            raise RegionError(
                f"快速引擎无法安全处理该文件：{exc}。请勾选兼容模式后重试。"
            ) from exc
        finally:
            if final_fd is not None:
                try:
                    os.close(final_fd)
                except OSError:
                    pass
            if executor is not None:
                with self._executor_lock:
                    if self._executor is executor:
                        self._executor = None
                if completed_ok:
                    try:
                        executor.shutdown(wait=True, cancel_futures=True)
                    except TypeError:
                        try:
                            executor.shutdown(wait=True)
                        except Exception:
                            pass
                    except Exception:
                        pass
                else:
                    # Cancel/fatal error: kill workers immediately instead of
                    # waiting for in-flight geometry calculations to finish.
                    self._pause.clear()
                    self._resume_workers()
                    _reap_executor(executor)
            if data is not None:
                try:
                    data.close()
                except Exception:
                    pass
            if f is not None:
                f.close()
            _remove_tree(temp_dir)
