from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Optional


def format_duration(seconds: float) -> str:
    """Format an elapsed time as HH:MM:SS (hours may exceed two digits)."""
    total = int(max(0.0, float(seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


@dataclass(slots=True)
class GerberFormat:
    """Coordinate format from %FS...%.

    Coordinates are stored internally as integers in the smallest file unit:
    10**-dec of the active unit (mm or inch).
    """

    zero: str = "L"          # L = leading zeros omitted, T = trailing zeros omitted, D = decimal
    notation: str = "A"      # A = absolute, I = incremental
    x_int: int = 4
    x_dec: int = 6
    y_int: int = 4
    y_dec: int = 6
    seen: bool = False

    @property
    def decimals(self) -> int:
        return max(self.x_dec, self.y_dec)

    @property
    def x_decimals(self) -> int:
        return self.x_dec

    def compatible(self) -> bool:
        return self.x_dec == self.y_dec

    def parse_axis(self, text: bytes | str, axis: str) -> int:
        """Parse one X/Y token into integer file units.

        Supports standard L/T suppression, decimal notation, and explicit
        decimal points.  I/J offsets use the same fractional resolution but are
        always relative, independent of the A/I notation.
        """
        if isinstance(text, bytes):
            text = text.decode("ascii")
        text = text.strip()
        if not text:
            return 0
        sign = -1 if text[0] == "-" else 1
        raw = text.lstrip("+-")
        dec = self.x_dec if axis == "x" else self.y_dec
        int_digits = self.x_int if axis == "x" else self.y_int

        if "." in raw or self.zero == "D":
            try:
                value = float(raw)
                if not math.isfinite(value):
                    return 0
                scaled = round(value * (10 ** dec))
                if not math.isfinite(scaled) or abs(scaled) > 10 ** 18:
                    return 0
                return int(scaled) * sign
            except (ValueError, OverflowError):
                return 0

        if not raw.isdigit():
            return 0

        try:
            if self.zero == "L":
                return int(raw) * sign

            if self.zero == "T":
                width = int_digits + dec
                # Only trailing zeros are omitted.  Leading zeros are significant
                # place-holders and must be preserved before right-padding.
                if len(raw) < width:
                    raw = raw + "0" * (width - len(raw))
                return int(raw) * sign

            # Unknown suppression: treat as leading suppression, the most common.
            return int(raw) * sign
        except (ValueError, OverflowError):
            return 0

    def parse_offset(self, text: bytes | str, axis: str) -> int:
        return self.parse_axis(text, axis)

    def format_axis(self, value: int, axis: str) -> str:
        """Format integer file units using the file's zero suppression."""
        sign = "-" if value < 0 else ""
        v = abs(int(value))
        dec = self.x_dec if axis == "x" else self.y_dec
        int_digits = self.x_int if axis == "x" else self.y_int

        if self.zero == "D":
            text = f"{v / (10 ** dec):.{dec}f}".rstrip("0").rstrip(".")
            return sign + (text or "0")

        if self.zero == "T":
            width = int_digits + dec
            digits = str(v).rjust(width, "0")
            if len(digits) > width:
                # Values with more integer digits than the nominal format are
                # unusual but legal; never truncate them.
                return sign + digits
            digits = digits.rstrip("0")
            return sign + (digits or "0")

        return sign + str(v)

@dataclass(slots=True)
class GraphicsState:
    x: int = 0
    y: int = 0
    interp: int = 1          # 1 linear, 2 clockwise, 3 counter-clockwise
    aperture: int = 0
    polarity_dark: bool = True
    region: bool = False
    quadrant: Optional[str] = None  # "multi" / "single" / None
    last_op: int = 2
    step_repeat: bool = False
    mirror: str = "N"          # aperture mirror LM: N / X / Y / XY
    rotation: float = 0.0      # aperture rotation LR (degrees)
    scale: float = 1.0         # aperture scale LS
    format: GerberFormat = field(default_factory=GerberFormat)
    unit_mm: float = 1.0     # mm per file unit (MOMM = 1.0)
    unit_name: str = "MM"

    def clone(self) -> "GraphicsState":
        f = self.format
        return GraphicsState(
            x=self.x,
            y=self.y,
            interp=self.interp,
            aperture=self.aperture,
            polarity_dark=self.polarity_dark,
            region=self.region,
            quadrant=self.quadrant,
            last_op=self.last_op,
            step_repeat=self.step_repeat,
            mirror=self.mirror,
            rotation=self.rotation,
            scale=self.scale,
            format=GerberFormat(
                f.zero, f.notation, f.x_int, f.x_dec, f.y_int, f.y_dec, f.seen
            ),
            unit_mm=self.unit_mm,
            unit_name=self.unit_name,
        )

    @property
    def unit_per_coord(self) -> float:
        """Physical millimetres represented by one internal coordinate unit."""
        return self.unit_mm / (10 ** self.format.decimals)


@dataclass(slots=True)
class ChunkSpec:
    index: int
    start: int
    end: int
    initial_state: GraphicsState
    contains_region: bool = True
    emit_prologue: bool = False
    # Per-chunk generated-aperture block.  Zero means use the engine default.
    aperture_base: int = 0
    aperture_limit: int = 0


@dataclass
class Options:
    tolerance_um: float = 0.5
    simplify_lines: bool = True
    fit_arcs: bool = True
    fit_circles: bool = True
    flash_circles: bool = True
    # Internal profile capability: allow native C-aperture circle flashes
    # even when R/O/P standard aperture flashes are disabled (custom RS-274X
    # supports C flashes natively but not R/O/P apertures).
    circle_flashes: bool = False
    recover_capsules: bool = True
    recover_merged_strokes: bool = True
    workers: int = 0
    memory_limit_gb: float = 0.0
    chunk_size_mb: float = 0.0
    max_contour_points: int = 4_000_000
    gds_layers: str = ""
    # Ordered (layer_number, layer_name) pairs for multi-layer single-Gerber
    # export; when non-empty, all listed layers are exported as %LN sublayers.
    gds_layer_names: tuple[tuple[int, str], ...] = ()
    output_format: str = "custom"
    # Internal GUI batch hint: keep the parsed GDS/OAS library across the
    # per-layer runs, then release it when the batch finishes.
    keep_gds_library: bool = False
    fast_mode: bool = True
    verbose: bool = False
    # Opt-in V24+ package-aware safety.  The default is the V23-compatible
    # per-polygon compression path for maximum compression ratio; enabling
    # this keeps each package as one compound macro flash or whole-package G36.
    package_safe: bool = False
    # Group repeated complete Package_* geometry into one compound macro per
    # package.  This is a pure compression/safety win over V23.
    package_group: bool = True
    overwrite: bool = True
    # Legacy inferred fill for closed D01 outlines.  Off by default: a
    # stroked closed outline is hollow in Gerber unless explicitly filled.
    fill_closed_paths: bool = False
    # Internal: custom RS-274X supports one contour per G36 region; reject
    # nested/hole contours instead of silently filling them.
    reject_nested_contours: bool = False
    # Optional extra safety: suppress per-shape macroization for package
    # drawings, keeping standard C flashes/G36.  Disabled by default so
    # compression never regresses on unique rectangle-heavy packages.
    macro_safe: bool = False

    def validate(self) -> None:
        if not math.isfinite(self.tolerance_um) or self.tolerance_um < 0:
            raise ValueError("几何容差必须是非负的有限数值")
        if not math.isfinite(self.memory_limit_gb) or self.memory_limit_gb < 0:
            raise ValueError("内存预算必须是非负的有限数值")
        if not math.isfinite(self.chunk_size_mb) or self.chunk_size_mb < 0:
            raise ValueError("分块大小必须是非负的有限数值")
        if self.workers < 0:
            raise ValueError("并行进程数不能为负数")
        if self.max_contour_points < 1000:
            raise ValueError("单个轮廓点数上限过小")
        if self.gds_layer_names:
            from .layer_spec import LayerSpecError, normalize_layer_specs
            try:
                normalize_layer_specs(self.gds_layer_names)
            except LayerSpecError as exc:
                raise ValueError(str(exc)) from exc
        from .profiles import get_profile
        get_profile(self.output_format)


@dataclass
class Stats:
    regions: int = 0
    contours: int = 0
    vertices_in: int = 0
    vertices_out: int = 0
    arcs: int = 0
    circles: int = 0
    capsules: int = 0
    merged_strokes: int = 0
    flashes: int = 0
    draw_paths: int = 0
    filled_paths: int = 0
    draw_points_in: int = 0
    draw_points_out: int = 0
    line_simplified: int = 0
    raw_contours: int = 0
    aperture_defs: int = 0

    def add(self, other: "Stats") -> None:
        for name in self.__dataclass_fields__:
            setattr(self, name, getattr(self, name) + getattr(other, name))

    def as_dict(self) -> dict:
        return {k: getattr(self, k) for k in self.__dataclass_fields__}


@dataclass
class WorkerResult:
    index: int
    part_path: str
    input_bytes: int
    output_bytes: int
    stats: Stats
    warnings: list[str]
    end_state: Optional[GraphicsState] = None
    output_end_state: Optional[GraphicsState] = None


@dataclass
class CompressionResult:
    input_path: str
    output_path: str
    input_size: int
    output_size: int
    elapsed_s: float
    chunks: int
    stats: Stats
    warnings: list[str]
    workers: int
    chunk_size_bytes: int
    output_sha256: str = ""
    source_path: str = ""
    source_size: int = 0
    converted_path: str = ""
    gerber_version: str = ""

    @property
    def ratio(self) -> float:
        if self.input_size <= 0:
            return 0.0
        return 1.0 - (self.output_size / self.input_size)

    @property
    def speed_mb_s(self) -> float:
        return (self.input_size / 1_000_000) / self.elapsed_s if self.elapsed_s > 0 else 0.0
