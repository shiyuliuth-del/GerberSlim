from __future__ import annotations

import copy
from typing import BinaryIO, Optional

from .model import GerberFormat, GraphicsState


class OutputWriter:
    """Writes a transformed Gerber fragment while tracking its modal state."""

    def __init__(
        self,
        fp: BinaryIO,
        initial: GraphicsState,
        chunk_index: int = 0,
        aperture_base: int = 10,
    ):
        self.fp = fp
        self.out_x = initial.x
        self.out_y = initial.y
        self.out_interp = initial.interp
        self.out_aperture = initial.aperture
        self.out_quadrant = initial.quadrant
        self.out_polarity = initial.polarity_dark
        self.out_mirror = getattr(initial, "mirror", "N")
        self.out_rotation = float(getattr(initial, "rotation", 0.0))
        self.out_scale = float(getattr(initial, "scale", 1.0))
        self.format: GerberFormat = copy.deepcopy(initial.format)
        self.unit_mm = initial.unit_mm
        self.unit_name = initial.unit_name
        self._apertures: dict[tuple, int] = {}
        self._rect_key_cache: dict[tuple, tuple] = {}
        self._next_aperture = 0
        # Gerbv and several legacy CAM readers cap D-codes at 9999.  Generated
        # apertures use a free low block and are redefined at each chunk; this
        # is valid Gerber and keeps files readable by common viewers.
        self._aperture_base = aperture_base
        self._aperture_limit = 1000
        # Last emitted operation D-code (kept for restore/debug state; every
        # line/arc emits its D-code explicitly for maximum viewer compatibility).
        self._modal_d = 0
        # Bounded text buffer: batch many generated statements into one
        # encode/write while preserving ordering around raw source copies.
        self._buf: list[str] = []
        self._buf_chars = 0

    # ------------------------------------------------------------------
    # formatting helpers
    # ------------------------------------------------------------------

    def _fmt(self, value: int, axis: str) -> str:
        # Leading-zero suppression (the overwhelmingly common Gerber mode)
        # formats integer file units exactly as str(value).
        fmt = self.format
        if fmt.zero == "L":
            return str(value)
        return fmt.format_axis(value, axis)

    def _xy(self, x: int, y: int, force_both: bool = False) -> str:
        fmt = self._fmt
        if self.format.notation == "I":
            dx = x - self.out_x
            dy = y - self.out_y
            if force_both or (dx and dy):
                return "X" + fmt(dx, "x") + "Y" + fmt(dy, "y")
            if dx:
                return "X" + fmt(dx, "x")
            if dy:
                return "Y" + fmt(dy, "y")
            return ""
        if force_both or (x != self.out_x and y != self.out_y):
            return "X" + fmt(x, "x") + "Y" + fmt(y, "y")
        if x != self.out_x:
            return "X" + fmt(x, "x")
        if y != self.out_y:
            return "Y" + fmt(y, "y")
        return ""

    def _append(self, text: str) -> None:
        self._buf.append(text)
        self._buf_chars += len(text)
        if self._buf_chars >= 262144 or len(self._buf) >= 8192:
            self.flush()

    def flush(self) -> None:
        if self._buf:
            self.fp.write("".join(self._buf).encode("ascii"))
            self._buf.clear()
            self._buf_chars = 0

    def _write(self, text: str) -> None:
        self._append(text)

    def _newline(self) -> None:
        self._append("\n")

    def emit(self, command: str) -> None:
        self._append(command + "\n")
        # Any standalone command (G01/G02/G03/G75/G74/G36/... or aperture
        # selection) can break modal-D support in strict readers.  Only bare
        # consecutive D01 line segments are allowed to omit D01.
        self._modal_d = 0

    # ------------------------------------------------------------------
    # raw copy
    # ------------------------------------------------------------------

    def copy_raw(self, data, start: int, end: int, source: GraphicsState, chunk: int = 8 << 20) -> None:
        if end <= start:
            return
        # Flush generated text before interleaving raw source bytes.
        self.flush()
        # Write in bounded slices so a 10 GB raw span never becomes one bytes
        # object.
        pos = start
        while pos < end:
            n = min(chunk, end - pos)
            self.fp.write(data[pos:pos + n])
            pos += n
        self.sync_from_source(source)


    def sync_from_source(self, source: GraphicsState) -> None:
        self._modal_d = 0
        self.out_x = source.x
        self.out_y = source.y
        self.out_interp = source.interp
        self.out_aperture = source.aperture
        self.out_quadrant = source.quadrant
        self.out_polarity = source.polarity_dark
        self.out_mirror = getattr(source, "mirror", "N")
        self.out_rotation = float(getattr(source, "rotation", 0.0))
        self.out_scale = float(getattr(source, "scale", 1.0))
        f = source.format
        cur = self.format
        if (cur.zero != f.zero or cur.notation != f.notation
                or cur.x_int != f.x_int or cur.x_dec != f.x_dec
                or cur.y_int != f.y_int or cur.y_dec != f.y_dec):
            self.format = GerberFormat(
                f.zero, f.notation, f.x_int, f.x_dec, f.y_int, f.y_dec, f.seen
            )
        self.unit_mm = source.unit_mm
        self.unit_name = source.unit_name

    # ------------------------------------------------------------------
    # graphics commands
    # ------------------------------------------------------------------

    def ensure_g01(self) -> None:
        if self.out_interp != 1:
            self.emit("G01*")
            self.out_interp = 1

    def ensure_multi_quadrant(self) -> None:
        if self.out_quadrant != "multi":
            self.emit("G75*")
            self.out_quadrant = "multi"

    def emit_polarity(self, dark: bool) -> None:
        if dark != self.out_polarity:
            self.emit("%LPD*%" if dark else "%LPC*%")
            self.out_polarity = dark

    @staticmethod
    def _transform_equiv(a_mirror, a_rot, a_scale, b_mirror, b_rot, b_scale) -> bool:
        return (a_mirror == b_mirror
                and abs(a_rot - b_rot) < 1e-9
                and abs(a_scale - b_scale) < 1e-12)

    @staticmethod
    def _num_text(value: float) -> str:
        text = f"{value:.9f}".rstrip("0").rstrip(".")
        return text if text and text != "-0" else "0"

    def _emit_transform(
        self, mirror: str, rotation: float, scale: float, force: bool = False
    ) -> None:
        if force or mirror != self.out_mirror:
            self.emit(f"%LM{mirror}*%")
            self.out_mirror = mirror
        if force or abs(rotation - self.out_rotation) >= 1e-9:
            self.emit(f"%LR{self._num_text(rotation)}*%")
            self.out_rotation = float(rotation)
        if force or abs(scale - self.out_scale) >= 1e-12:
            self.emit(f"%LS{self._num_text(scale)}*%")
            self.out_scale = float(scale)

    def ensure_identity_transform(self) -> None:
        """Generated apertures are defined/used in untransformed coordinates."""
        if (self.out_mirror != "N" or abs(self.out_rotation) >= 1e-9
                or abs(self.out_scale - 1.0) >= 1e-12):
            self._emit_transform("N", 0.0, 1.0)

    def restore_transform(self, source: GraphicsState, force: bool = False) -> None:
        self._emit_transform(
            getattr(source, "mirror", "N"),
            float(getattr(source, "rotation", 0.0)),
            float(getattr(source, "scale", 1.0)),
            force=force,
        )

    def state_prologue(self, source: GraphicsState) -> None:
        """Make the output stream match *source* before an independent chunk.

        Fast-path chunks are processed out of order, so each output fragment
        starts by restoring polarity, quadrant mode, aperture and current
        point.  The coordinate format is absolute in this path.
        """
        # These commands are emitted unconditionally.  The previous fragment
        # may have left a dynamically created aperture selected, and the
        # writer's initial state is only an assumption about the concatenated
        # stream, not observed output state.
        self.emit("%LPD*%" if source.polarity_dark else "%LPC*%")
        self.out_polarity = source.polarity_dark
        # Transform state must be emitted unconditionally too: the previous
        # fragment may have left a non-identity LM/LR/LS active and the fresh
        # writer's state only mirrors source, so a diff-based restore would
        # emit nothing.
        self.restore_transform(source, force=True)
        if source.quadrant == "multi":
            self.emit("G75*")
            self.out_quadrant = "multi"
        else:
            # Gerber's historical default is single-quadrant; make it
            # explicit so our generated G75 arcs cannot leak into the next
            # source arc.
            self.emit("G74*")
            self.out_quadrant = "single"
        if source.interp == 1:
            self.emit("G01*")
        elif source.interp == 2:
            self.emit("G02*")
        else:
            self.emit("G03*")
        self.out_interp = source.interp
        self._modal_d = 0
        if source.aperture > 0:
            self.emit(f"D{source.aperture}*")
            self.out_aperture = source.aperture
        self.move(source.x, source.y, force=True)

    def region_start(self, needs_arcs: bool) -> None:
        # G75/G01 are file/plot-state commands and must precede the region
        # opening; the PEG grammar expects D02 immediately after G36*.
        if needs_arcs:
            self.ensure_multi_quadrant()
        self.ensure_g01()
        self.emit("G36*")

    def region_end(self) -> None:
        self.emit("G37*")

    def move(self, x: int, y: int, force: bool = False, inside_region: bool = False) -> None:
        if not force and x == self.out_x and y == self.out_y:
            return
        # force=True is used for state prologues / restores where both axes
        # should be explicit; ordinary moves can omit an unchanged axis.
        self._append(self._xy(x, y, force_both=force) + "D02*\n")
        self.out_x, self.out_y = x, y
        self._modal_d = 2

    def line(self, x: int, y: int, inside_region: bool = False) -> None:
        if x == self.out_x and y == self.out_y:
            return
        self.ensure_g01()
        # Always emit D01* explicitly.  Gerbv (and some legacy CAM readers)
        # do not reliably implement modal D01 omission for bare coordinate
        # statements: omitting D01 can mis-render segments or create spurious
        # bumps/gaps even though modern Gerber allows it.  X/Y modal omission
        # (unchanged axis) is supported correctly and is kept.
        self._append(self._xy(x, y) + "D01*\n")
        self.out_x, self.out_y = x, y
        self._modal_d = 1

    def arc(self, x: int, y: int, cx: int, cy: int, cw: bool, force_xy: bool = False) -> None:
        self.ensure_multi_quadrant()
        g = "G02*" if cw else "G03*"
        target_interp = 2 if cw else 3
        if self.out_interp != target_interp:
            self.emit(g)
            self.out_interp = target_interp
        i = cx - self.out_x
        j = cy - self.out_y
        # Always write both I and J.  Omitting a zero offset is legal in the
        # specification, but several CAM readers emit warnings for it.
        # Gerbv and some other viewers do not preserve modal D01 across
        # G02/G03 mode switches reliably; arcs always carry an explicit D01.
        self._append(
            self._xy(x, y, force_both=force_xy)
            + "I" + self._fmt(i, "x")
            + "J" + self._fmt(j, "y")
            + "D01*\n"
        )
        self.out_x, self.out_y = x, y
        self._modal_d = 1

    def flash(self, x: int, y: int) -> None:
        self.ensure_g01()
        xy = self._xy(x, y, force_both=False)
        if not xy:
            # Flash at the current point needs explicit coordinates for strict
            # legacy readers; otherwise omit an unchanged axis modally.
            xy = self._xy(x, y, force_both=True)
        self._append(xy + "D03*\n")
        self.out_x, self.out_y = x, y
        self._modal_d = 3

    def select_aperture(self, number: int) -> None:
        if number <= 0 or number == self.out_aperture:
            return
        self.emit(f"D{number}*")
        self.out_aperture = number
        self._modal_d = 0

    # ------------------------------------------------------------------
    # dynamic circular apertures
    # ------------------------------------------------------------------

    def _aperture_decimal(self, diameter_units: float) -> str:
        value = diameter_units * self.unit_mm / (10 ** self.format.decimals)
        if self.unit_name == "IN":
            value /= 25.4
        # Nanometre-level precision while keeping the file compact.
        text = f"{value:.9f}".rstrip("0").rstrip(".")
        return text if text else "0"

    def _new_aperture(self, key: tuple, definition: str) -> Optional[int]:
        if key in self._apertures:
            return self._apertures[key]
        if self._next_aperture >= self._aperture_limit:
            return None
        number = self._aperture_base + self._next_aperture
        self._next_aperture += 1
        self._apertures[key] = number
        self.emit(f"%ADD{number}{definition}*%")
        return number

    def _aperture_context(self) -> tuple:
        return (
            str(self.unit_name),
            round(float(self.unit_mm), 9),
            int(self.format.x_dec),
            int(self.format.y_dec),
        )

    def circle_aperture_key(self, diameter_units: float) -> tuple:
        return ("C", self._aperture_decimal(diameter_units), self._aperture_context())

    def circle_aperture(self, diameter_units: float) -> Optional[int]:
        # Key by the physical definition text plus the active unit/format
        # context: the same numeric text has a different physical size after
        # MOMM -> MOIN, and reusing it would silently scale the geometry.
        definition = self._aperture_decimal(diameter_units)
        key = ("C", definition, self._aperture_context())
        cached = self._apertures.get(key)
        if cached is not None:
            return cached
        return self._new_aperture(key, f"C,{definition}")

    def rectangle_aperture_key(self, width_units: float, height_units: float) -> tuple:
        ctx = self._aperture_context()
        units = (ctx, width_units, height_units)
        key = self._rect_key_cache.get(units)
        if key is None:
            key = (
                "R",
                self._aperture_decimal(width_units),
                self._aperture_decimal(height_units),
                ctx,
            )
            if len(self._rect_key_cache) < 2048:
                self._rect_key_cache[units] = key
        return key

    def rectangle_aperture(self, width_units: float, height_units: float) -> Optional[int]:
        key = self.rectangle_aperture_key(width_units, height_units)
        cached = self._apertures.get(key)
        if cached is not None:
            return cached
        return self._new_aperture(key, f"R,{key[1]}X{key[2]}")

    def obround_aperture(self, width_units: float, height_units: float) -> Optional[int]:
        w = self._aperture_decimal(width_units)
        h = self._aperture_decimal(height_units)
        key = ("O", w, h, self._aperture_context())
        cached = self._apertures.get(key)
        if cached is not None:
            return cached
        return self._new_aperture(key, f"O,{w}X{h}")

    def polygon_aperture(self, diameter_units: float, n: int,
                         rotation_deg: float) -> Optional[int]:
        if not (3 <= n <= 12):
            return None
        rot = f"{rotation_deg:.9f}".rstrip("0").rstrip(".")
        d = self._aperture_decimal(diameter_units)
        key = ("P", d, n, rot, self._aperture_context())
        return self._new_aperture(
            key,
            f"P,{d}X{n}X{rot}",
        )

    # ------------------------------------------------------------------
    # restore source modal state after an optimised object
    # ------------------------------------------------------------------

    def restore_to(self, source: GraphicsState) -> None:
        # Adopt source format/units first: the sync D02 below must use the
        # format that applies to the raw stream after this region.
        f = source.format
        cur = self.format
        if (cur.zero != f.zero or cur.notation != f.notation
                or cur.x_int != f.x_int or cur.x_dec != f.x_dec
                or cur.y_int != f.y_int or cur.y_dec != f.y_dec):
            self.format = GerberFormat(
                f.zero, f.notation, f.x_int, f.x_dec, f.y_int, f.y_dec, f.seen
            )
        self.unit_mm = source.unit_mm
        self.unit_name = source.unit_name

        # Restore single/multi-quadrant mode first so a later source arc is
        # interpreted with the original semantics.
        if source.quadrant != self.out_quadrant:
            if source.quadrant == "multi":
                self.emit("G75*")
                self.out_quadrant = "multi"
            else:
                self.emit("G74*")
                self.out_quadrant = "single"

        if source.interp != self.out_interp:
            if source.interp == 1:
                self.emit("G01*")
            elif source.interp == 2:
                self.emit("G02*")
            else:
                self.emit("G03*")
            self.out_interp = source.interp

        if source.aperture and source.aperture != self.out_aperture:
            self.emit(f"D{source.aperture}*")
            self.out_aperture = source.aperture
            self._modal_d = 0

        if source.x != self.out_x or source.y != self.out_y:
            self.move(source.x, source.y, force=True)
        self.restore_transform(source)
        self.out_polarity = source.polarity_dark

    # ------------------------------------------------------------------
    # validation
    # ------------------------------------------------------------------

    def state_snapshot(self) -> GraphicsState:
        return GraphicsState(
            x=self.out_x,
            y=self.out_y,
            interp=self.out_interp,
            aperture=self.out_aperture,
            polarity_dark=self.out_polarity,
            region=False,
            quadrant=self.out_quadrant,
            mirror=self.out_mirror,
            rotation=self.out_rotation,
            scale=self.out_scale,
            format=copy.deepcopy(self.format),
            unit_mm=self.unit_mm,
            unit_name=self.unit_name,
        )
