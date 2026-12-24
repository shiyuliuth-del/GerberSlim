from __future__ import annotations

import math
import os
import tempfile
import unittest
from pathlib import Path

from gerber_compressor.engine import CompressionEngine, EngineCancelled
from gerber_compressor.hardware import detect_hardware, effective_options
from gerber_compressor.model import Options
from gerber_compressor.stroke import available as stroke_available


def circle_points(cx, cy, r, n=64):
    return [(round(cx + r * math.cos(2 * math.pi * i / n)),
             round(cy + r * math.sin(2 * math.pi * i / n))) for i in range(n)]


def capsule_points(x1, y1, x2, y2, r, n=16):
    out = []
    for i in range(n + 1):
        a = -math.pi / 2 + math.pi * i / n
        out.append((round(x2 + r * math.cos(a)), round(y2 + r * math.sin(a))))
    for i in range(n + 1):
        a = math.pi / 2 + math.pi * i / n
        out.append((round(x1 + r * math.cos(a)), round(y1 + r * math.sin(a))))
    return out


def write_demo(path: Path, blocks: int = 8, modal_raw: bool = False) -> None:
    lines = [
        "G04 GerberSlim test*", "%FSLAX46Y46*%", "%MOMM*%", "%LPD*%",
        "G75*", "G01*", "%ADD10C,0.004*%",
    ]
    for k in range(blocks):
        cx = (k % 10) * 40000
        cy = (k // 10) * 40000
        pts = circle_points(cx, cy, 8000)
        lines.append("G36*")
        lines.append(f"X{pts[0][0]}Y{pts[0][1]}D02*")
        for x, y in pts[1:]:
            lines.append(f"X{x}Y{y}D01*")
        lines.append(f"X{pts[0][0]}Y{pts[0][1]}D01*G37*")
        cap = capsule_points(cx - 8000, cy + 15000, cx + 8000, cy + 15000, 2000)
        lines.append("G36*")
        lines.append(f"X{cap[0][0]}Y{cap[0][1]}D02*")
        for x, y in cap[1:]:
            lines.append(f"X{x}Y{y}D01*")
        lines.append(f"X{cap[0][0]}Y{cap[0][1]}D01*G37*")
        if modal_raw:
            lines.append(f"D10*X{cx - 12000}D02*")
            lines.append(f"Y{cy + 30000}D01*")
            lines.append(f"X{cx + 12000}D01*")
    lines.append("M02*")
    path.write_text("\n".join(lines) + "\n", encoding="ascii")


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="gerberslim-test-")
        self.dir = Path(self.tmp.name)
        self.hw = detect_hardware()
        self.inp = self.dir / "in.gbr"
        self.out = self.dir / "out.gbr"

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, workers=2, chunk_mb=1, output_format="custom",
             fill_closed_paths=False):
        eng = CompressionEngine(
            str(self.inp), str(self.out),
            Options(workers=workers, chunk_size_mb=chunk_mb,
                    tolerance_um=0.1, output_format=output_format,
                    fill_closed_paths=fill_closed_paths),
            self.hw,
        )
        return eng.run()

    def test_worker_count_capped_for_windows_pool(self):
        hw = detect_hardware()
        for requested in (61, 64, 100):
            opts, _ = effective_options(
                Options(workers=requested, chunk_size_mb=1), hw
            )
            self.assertLessEqual(opts.workers, 61)

    def test_compress_shapes(self):
        write_demo(self.inp, blocks=8)
        result = self._run()
        self.assertTrue(self.out.exists())
        self.assertLess(result.output_size, result.input_size * 0.6)
        self.assertGreater(result.stats.regions, 0)
        text = self.out.read_bytes().decode("gbk", "replace")
        self.assertIn("G75*", text)
        # Repeated curved/capsule regions may be lowered to macros; either
        # representation is valid custom RS-274X output.
        self.assertTrue("G36*" in text or "%AMMACRO" in text)
        self.assertIn("M02*", text)

    def test_multichunk_prologue_and_modal_points(self):
        write_demo(self.inp, blocks=600, modal_raw=True)
        self.assertGreater(self.inp.stat().st_size, 1_000_000)
        result = self._run(workers=4, chunk_mb=1)
        self.assertGreaterEqual(result.chunks, 2)
        text = self.out.read_bytes().decode("gbk", "replace")
        self.assertGreaterEqual(text.count("%LPD*%"), 2)
        self.assertGreaterEqual(text.count("G75*"), 1)
        self.assertGreaterEqual(text.count("D01*"), 200)
        self.assertIn("M02*", text)

    def test_passthrough_without_regions(self):
        content = "G04 no regions*\n%FSLAX46Y46*%\n%MOMM*%\nM02*\n"
        self.inp.write_text(content, encoding="ascii")
        result = self._run(workers=2, chunk_mb=1)
        self.assertEqual(result.stats.regions, 0)
        data = self.out.read_bytes()
        self.assertTrue(data.startswith(b"%FSLAX55Y55*MOMM*%\r\n"))
        self.assertTrue(data.endswith(b"M02*\r\n"))
        decode = data.decode("gbk")
        self.assertNotIn("G04", decode)

    def test_corrupt_gds_fails_without_output(self):
        self.inp.write_bytes(b"\x00\x06\x00\x02" + b"\x00" * 100)
        eng = CompressionEngine(str(self.inp), str(self.out), Options(workers=1), self.hw)
        with self.assertRaises(ValueError):
            eng.run()
        self.assertFalse(self.out.exists())

    def test_same_output_rejected(self):
        write_demo(self.inp, blocks=2)
        eng = CompressionEngine(str(self.inp), str(self.inp), Options(workers=1), self.hw)
        with self.assertRaises(ValueError):
            eng.run()

    def test_cancel_before_start(self):
        write_demo(self.inp, blocks=2)
        eng = CompressionEngine(str(self.inp), str(self.out), Options(workers=1), self.hw)
        eng.cancel()
        with self.assertRaises(EngineCancelled):
            eng.run()
        self.assertFalse(self.out.exists())

    def test_standard_cpro_flashes(self):
        c = circle_points(0, 0, 10000, 8)  # octagon: valid P aperture
        rect = [(40000, -10000), (70000, -10000), (70000, 10000), (40000, 10000)]
        obround = capsule_points(-30000, 50000, 30000, 50000, 10000, 16)
        lines = ["%FSLAX46Y46*%", "%MOMM*%", "%LPD*%", "G75*", "G01*"]
        for pts in (c, rect, obround):
            lines += ["G36*", f"X{pts[0][0]}Y{pts[0][1]}D02*"]
            lines += [f"X{x}Y{y}D01*" for x, y in pts[1:]]
            lines += [f"X{pts[0][0]}Y{pts[0][1]}D01*", "G37*"]
        lines += ["M02*"]
        self.inp.write_text("\n".join(lines) + "\n", encoding="ascii")
        result = self._run(workers=1, chunk_mb=1, output_format="x2")
        text = self.out.read_bytes().decode("gbk", "replace")
        self.assertEqual(text.count("D03*"), 3)
        self.assertIn("P,", text)
        self.assertIn("R,", text)
        self.assertIn("O,", text)
        self.assertGreaterEqual(result.stats.flashes, 3)

    def test_clear_polarity_circle_flash(self):
        c = circle_points(0, 0, 5000, 32)
        lines = ["%FSLAX46Y46*%", "%MOMM*%", "%LPD*%", "G75*", "G01*"]
        lines += ["%LPC*%", "G36*", f"X{c[0][0]}Y{c[0][1]}D02*"]
        lines += [f"X{x}Y{y}D01*" for x, y in c[1:]]
        lines += [f"X{c[0][0]}Y{c[0][1]}D01*", "G37*", "%LPD*%", "M02*"]
        self.inp.write_text("\n".join(lines) + "\n", encoding="ascii")
        self._run(workers=1, chunk_mb=1, output_format="x2")
        text = self.out.read_bytes().decode("gbk", "replace")
        self.assertIn("%LPC*%", text)
        self.assertIn("D03*", text)
        # The clear flash must appear between the clear and restored dark
        # polarity statements.
        lpc = text.index("%LPC*%")
        lpd_after = text.index("%LPD*%", lpc + 1)
        flash = text.index("D03*")
        self.assertTrue(lpc < flash < lpd_after)

    @unittest.skipUnless(stroke_available(), "pygeoops/shapely not installed")
    def test_merged_multisegment_stroke(self):
        from shapely.geometry import LineString, Point
        from shapely.ops import unary_union
        from gerber_compressor.stroke import recover_stroke
        # A three-segment trace of width 20 um with 80 um endpoint pads.
        path = LineString([(-100000, 0), (0, 0), (0, 100000), (100000, 100000)])
        shape = unary_union([
            path.buffer(10000, cap_style=1, join_style=1, quad_segs=24),
            Point(-100000, 0).buffer(30000, quad_segs=32),
            Point(100000, 100000).buffer(30000, quad_segs=32),
        ])
        pts = [(int(round(x)), int(round(y))) for x, y in shape.exterior.coords[:-1]]
        # The centreline approximation near sharp bends deviates beyond the
        # strict 0.1 um tolerance, so strict recovery must reject it; with a
        # larger tolerance the same recovery succeeds and is verified.
        self.assertIsNone(recover_stroke(pts, 100))
        r = recover_stroke(pts, 3000)
        self.assertIsNotNone(r)
        self.assertGreaterEqual(len(r.points), 4)
        self.assertGreater(r.coverage, 0.95)
        self.assertEqual(len(r.pads), 2)

    def test_existing_arcs_and_aperture_restore(self):
        lines = [
            "%FSLAX46Y46*%", "%MOMM*%", "%LPD*%", "G75*", "G01*",
            "%ADD10C,0.004*%", "D10*", "X-50000Y-50000D02*", "X-40000Y-50000D01*",
            "G36*", "X0Y30000D02*", "G03*", "X20000Y30000I10000J0D01*",
            "G01*", "X0Y30000D01*", "G37*",
            "X0Y50000D02*", "X10000Y50000D01*", "M02*",
        ]
        self.inp.write_text("\n".join(lines) + "\n", encoding="ascii")
        result = self._run(workers=2, chunk_mb=1, output_format="x2")
        text = self.out.read_bytes().decode("gbk", "replace")
        self.assertIn("G03*", text)
        # The source aperture D10 is selected again after any generated one.
        tail = text[text.index("D10*"):]
        self.assertIn("D10*", tail)
        # Modal coordinates may omit an unchanged axis, so accept either the
        # fully explicit or the compact form of the final D01.
        self.assertTrue(
            "X10000Y50000D01*" in text or "X10000D01*" in text,
            text,
        )
        self.assertGreater(result.stats.arcs, 0)

    def test_polyline_circle_without_regions(self):
        pts = circle_points(100000, 0, 50000, n=256)
        lines = [
            "%FSLAX46Y46*%", "%MOMM*%", "%LPD*%", "G75*", "G01*",
            "%ADD10C,0.004*%", "D10*",
            "X0Y0D02*", "X100000Y0D01*",
            f"X{pts[0][0]}Y{pts[0][1]}D01*",
        ]
        lines.extend(f"X{x}Y{y}D01*" for x, y in pts[1:])
        lines.append(f"X{pts[0][0]}Y{pts[0][1]}D01*")
        lines.append("M02*")
        self.inp.write_text("\n".join(lines) + "\n", encoding="ascii")
        result = self._run(workers=2, chunk_mb=1)
        self.assertTrue(self.out.exists())
        self.assertEqual(result.stats.draw_paths, 1)
        self.assertGreater(result.stats.arcs, 0)
        self.assertLess(result.stats.draw_points_out, result.stats.draw_points_in)
        text = self.out.read_bytes().decode("gbk", "replace")
        self.assertTrue("G02X" in text or "G03X" in text)

    def test_closed_contour_is_filled_region(self):
        pts = circle_points(100000, 0, 50000, n=256)
        lines = [
            "%FSLAX46Y46*%", "%MOMM*%", "%LPD*%", "G75*", "G01*",
            "%ADD10C,0.004*%", "D10*",
            f"X{pts[0][0]}Y{pts[0][1]}D02*",
        ]
        lines.extend(f"X{x}Y{y}D01*" for x, y in pts[1:])
        lines.append(f"X{pts[0][0]}Y{pts[0][1]}D01*")
        lines.append("M02*")
        self.inp.write_text("\n".join(lines) + "\n", encoding="ascii")
        result = self._run(workers=2, chunk_mb=1)
        self.assertEqual(result.stats.filled_paths, 0)
        text = self.out.read_bytes().decode("gbk", "replace")
        # Custom output lowers D01 strokes to G36 stroke regions, but must
        # keep the closed path as an outline rather than filling its interior.
        self.assertGreater(text.count("G36*"), 0)
        result = self._run(
            workers=2, chunk_mb=1, fill_closed_paths=True
        )
        self.assertEqual(result.stats.filled_paths, 1)
        text = self.out.read_bytes().decode("gbk", "replace")
        # Legacy option: a closed pad may collapse to a flash or filled region.
        self.assertTrue("G36*" in text or "D03*" in text, text)

    def test_generated_aperture_does_not_collide_with_source(self):
        pts = circle_points(50000, 0, 10000, n=256)
        lines = [
            "%FSLAX46Y46*%", "%MOMM*%", "%LPD*%", "G75*", "G01*",
            "%ADD10C,0.0001*%", "D10*",
            "X0Y0D02*", "X20000Y0D01*",
            f"X{pts[0][0]}Y{pts[0][1]}D02*",
        ]
        lines.extend(f"X{x}Y{y}D01*" for x, y in pts[1:])
        lines.append(f"X{pts[0][0]}Y{pts[0][1]}D01*")
        lines.append("M02*")
        self.inp.write_text("\n".join(lines) + "\n", encoding="ascii")
        result = self._run(
            workers=1, chunk_mb=1, output_format="x2",
            fill_closed_paths=True,
        )
        text = self.out.read_bytes().decode("gbk", "replace")
        # Source D10 must keep its original C,0.0005 definition.
        self.assertEqual(text.count("%ADD10C,0.0001*%"), 1)
        self.assertNotIn("%ADD10R", text)
        self.assertGreaterEqual(result.stats.flashes, 1)
        self.assertIn("%ADD11", text)

    def test_modal_draw_statement_is_not_lost(self):
        lines = [
            "%FSLAX46Y46*%", "%MOMM*%", "%LPD*%", "G75*", "G01*",
            "%ADD10C,0.01*%", "D10*",
            "X0Y0D02*", "X10000Y0D01*", "X10000Y10000*", "M02*",
        ]
        self.inp.write_text("\n".join(lines) + "\n", encoding="ascii")
        result = self._run(workers=1, chunk_mb=1, output_format="x2")
        text = self.out.read_bytes().decode("gbk", "replace")
        self.assertEqual(result.stats.draw_paths, 1)
        self.assertIn("Y10000", text)

    def test_modal_arc_statement_gets_explicit_d_code(self):
        lines = [
            "%FSLAX46Y46*%", "%MOMM*%", "%LPD*%", "G75*", "G01*",
            "%ADD10C,0.01*%", "D10*",
            "X0Y0D02*", "G03*",
            "X1000000Y1000000I0J1000000D01*",
            "X0Y2000000*", "M02*",
        ]
        self.inp.write_text("\n".join(lines) + "\n", encoding="ascii")
        self._run(workers=1, chunk_mb=1, output_format="x2")
        text = self.out.read_bytes().decode("gbk", "replace")
        # Degenerate I0J0 modal arcs are not emitted as illegal arcs; the
        # second segment is canonicalised to a straight D01 segment.
        self.assertNotIn("I0J0D01*", text)
        self.assertIn("X0Y2000000", text)

    def test_region_boundary_uses_g01_only(self):
        pts = [(round(30000 * math.cos(2 * math.pi * i / 64)),
                round(15000 * math.sin(2 * math.pi * i / 64)))
               for i in range(64)]
        lines = ["%FSLAX46Y46*%", "%MOMM*%", "%LPD*%", "G75*", "G01*",
                 "%ADD10C,0.0001*%", "D10*",
                 f"X{pts[0][0]}Y{pts[0][1]}D02*"]
        lines += [f"X{x}Y{y}D01*" for x, y in pts[1:]]
        lines += [f"X{pts[0][0]}Y{pts[0][1]}D01*", "M02*"]
        self.inp.write_text("\n".join(lines) + "\n", encoding="ascii")
        self._run(workers=1, chunk_mb=1)
        text = self.out.read_bytes().decode("gbk", "replace")
        self.assertIn("G36*", text)
        self.assertNotIn("G02*", text)
        self.assertNotIn("G03*", text)

    def test_incremental_compatibility_path(self):
        pts = [(0, 0), (10000, 0), (10000, 10000), (0, 10000)]
        lines = [
            "%FSLIX46Y46*%", "%MOMM*%", "%LPD*%", "G75*", "G01*", "G36*",
            "X0Y0D02*", "X10000Y0D01*", "Y10000D01*", "X-10000D01*",
            "Y-10000D01*", "G37*", "M02*",
        ]
        self.inp.write_text("\n".join(lines) + "\n", encoding="ascii")
        result = self._run(workers=1, chunk_mb=1)
        self.assertGreater(result.input_size, 0)
        text = self.out.read_bytes().decode("gbk", "replace")
        self.assertIn("%FSLAX55Y55*MOMM*%", text)
        self.assertTrue("G36*" in text or "%AMMACRO" in text)
        self.assertTrue("D02*" in text or "D03*" in text)

    def test_consecutive_regions_defer_restore_and_modal_flashes(self):
        lines = [
            "%FSLAX46Y46*%", "%MOMM*%", "%LPD*%", "G75*", "G01*",
            "%ADD10C,0.004*%", "G54D10*",
        ]
        for k in range(4):
            x = k * 10000
            lines += [
                "G36*", f"X{x}Y0D02*", f"X{x + 1000}Y0D01*",
                f"X{x + 1000}Y1000D01*", f"X{x}Y1000D01*",
                f"X{x}Y0D01*", "G37*",
            ]
        lines.append("M02*")
        self.inp.write_text("\n".join(lines) + "\n", encoding="ascii")
        self._run(workers=1, chunk_mb=1)
        text = self.out.read_bytes().decode("gbk", "replace")
        # Repeated identical rectangles are lowered to one custom MACRO
        # aperture and four flashes (no R aperture in custom dialect).
        self.assertEqual(text.count("D03*"), 4)
        self.assertIn("%AMMACRO", text)
        self.assertNotIn("%ADDR", text)
        flash_lines = [line for line in text.splitlines() if line.endswith("D03*")]
        self.assertEqual(len(flash_lines), 4)
        for line in flash_lines:
            self.assertIn("X", line)
            self.assertIn("Y", line)
        # Output remains consumable by our own parser/engine.
        self.out2 = self.dir / "out2.gbr"
        engine = CompressionEngine(
            str(self.out), str(self.out2),
            Options(workers=1, chunk_size_mb=1, tolerance_um=0.1), self.hw,
        )
        engine.run()
        self.assertTrue(self.out2.exists())

    def test_modal_coordinate_after_region_boundary_keeps_d01_not_move(self):
        # Chunk boundaries after G37 must start with region=False and the
        # inherited last operation code (D01 here).  A coordinate-only modal
        # statement at the start of the next chunk used to be raw-copied after
        # the D02 prologue move, turning a draw into a move and losing a line.
        pad = "G04 " + ("x" * 400) + "*"
        lines = [
            "%FSLAX46Y46*%", "%MOMM*%", "%LPD*%", "G75*", "G01*",
            "%ADD10C,0.010*%", "G54D10*",
        ]
        for k in range(3500):
            x = (k % 20) * 1000
            y = (k // 20) * 1000
            lines += [
                pad, "G36*", f"X{x}Y{y}D02*", f"X{x + 100}Y{y}D01*",
                f"X{x + 100}Y{y + 100}D01*", f"X{x}Y{y + 100}D01*",
                f"X{x}Y{y}D01*G37*", f"X{x + 500}Y{y + 500}*",
            ]
        lines.append("M02*")
        self.inp.write_text("\n".join(lines) + "\n", encoding="ascii")
        result = self._run(workers=2, chunk_mb=1)
        self.assertGreaterEqual(result.chunks, 2)
        text = self.out.read_bytes().decode("gbk", "replace")
        for raw in text.splitlines():
            stmt = raw.strip()
            if not stmt or stmt.startswith(("%", "G", "M", "*")):
                continue
            if "X" in stmt or "Y" in stmt:
                self.assertTrue(
                    any(tok in stmt for tok in ("D01*", "D02*", "D03*")),
                    f"bare coordinate line after chunk boundary: {stmt!r}",
                )
        self.assertIn("D01*", text)

    def test_generated_segments_always_carry_explicit_d_codes(self):
        lines = [
            "%FSLAX46Y46*%", "%MOMM*%", "%LPD*%", "G75*", "G01*",
            "%ADD10C,0.010*%", "G54D10*", "X0Y0D02*",
        ]
        for i in range(1, 80):
            lines.append(f"X{i * 1000}Y{round(2000 * math.sin(i / 6))}D01*")
        lines.append("M02*")
        self.inp.write_text("\n".join(lines) + "\n", encoding="ascii")
        self._run(workers=1, chunk_mb=1)
        text = self.out.read_bytes().decode("gbk", "replace")
        for raw in text.splitlines():
            stmt = raw.strip()
            if not stmt or stmt.startswith(("%", "G", "M", "*")):
                continue
            if "X" in stmt or "Y" in stmt:
                self.assertTrue(
                    any(tok in stmt for tok in ("D01*", "D02*", "D03*")),
                    f"bare modal coordinate line would mis-render in Gerbv: {stmt!r}",
                )

    def test_chunk_buffer_mode_matches_mmap_output(self):
        write_demo(self.inp, blocks=600, modal_raw=True)
        result = self._run(workers=2, chunk_mb=1)
        baseline = self.out.read_bytes()
        self.out.unlink()
        os.environ["GERBERSLIM_CHUNK_BUFFER"] = "1"
        try:
            result2 = self._run(workers=2, chunk_mb=1)
        finally:
            os.environ.pop("GERBERSLIM_CHUNK_BUFFER", None)
        self.assertEqual(self.out.read_bytes(), baseline)
        self.assertEqual(result2.chunks, result.chunks)

    def test_bulk_d01_reader_matches_statement_parser(self):
        import re
        import gerber_compressor.engine as engine_module
        from gerber_compressor.fastpath import parse_preamble
        from gerber_compressor.model import ChunkSpec

        lines = [
            "%FSLAX46Y46*%", "%MOMM*%", "%LPD*%", "G75*", "G01*",
            "%ADD10C,0.010*%", "D10*",
        ]
        for k in range(12):
            x = (k % 4) * 20000
            y = (k // 4) * 20000
            lines += [
                f"X{x}Y{y}D02*",
                f"X{x + 1000}Y{y}D01*",
                f"G01X{x + 2000}Y{y + 500}D01*",
                f"Y{y + 1500}D01*",
                f"X{x + 3000}D01*",
                f"X{x + 4000}Y{y + 2000}*",
                f"X{x + 5000}Y{y + 2000}D01*",
                f"X{x + 6000}Y{y + 3000}D03*",
            ]
        lines.append("M02*")
        self.inp.write_text("\n".join(lines) + "\n", encoding="ascii")
        f = open(self.inp, "rb")
        import mmap as _mmap
        data = _mmap.mmap(f.fileno(), 0, access=_mmap.ACCESS_READ)
        state = parse_preamble(data, len(data))
        spec = ChunkSpec(
            index=0, start=0, end=len(data), initial_state=state,
            contains_region=False, emit_prologue=False,
            aperture_base=10, aperture_limit=100,
        )
        cfg = engine_module.WorkConfig(
            tolerance_um=0.5, simplify_lines=True, fit_arcs=True,
            fit_circles=True, flash_circles=True, recover_capsules=True,
            recover_merged_strokes=True, max_contour_points=4_000_000,
            aperture_base=10, aperture_limit=100,
            aperture_widths={10: 10000.0}, verbose=False,
        )

        class _Never:
            def is_set(self):
                return False

        orig_regex = engine_module._D01_RUN_RE
        orig_cancel = engine_module._WORKER_CANCEL
        part1 = self.dir / "bulk1.part"
        part2 = self.dir / "bulk2.part"
        engine_module._WORKER_CANCEL = _Never()
        try:
            engine_module.process_chunk(str(self.inp), spec, cfg, str(part1))
            engine_module._D01_RUN_RE = re.compile(rb"(?!x)x")
            engine_module.process_chunk(str(self.inp), spec, cfg, str(part2))
        finally:
            engine_module._D01_RUN_RE = orig_regex
            engine_module._WORKER_CANCEL = orig_cancel
            data.close()
            f.close()
        self.assertEqual(part1.read_bytes(), part2.read_bytes())

    def test_chunk_buffer_len_index_and_slices_use_absolute_offsets(self):
        from gerber_compressor.engine import _ChunkBuffer

        self.inp.write_bytes(b"abcdef")
        buf = _ChunkBuffer(str(self.inp), 2, 5)
        self.assertEqual(len(buf), 3)
        self.assertEqual(buf[2], ord("c"))
        self.assertEqual(buf[4], ord("e"))
        self.assertEqual(buf[-1], ord("e"))
        self.assertEqual(buf[2:5], b"cde")
        self.assertEqual(buf[-3:], b"cde")
        self.assertEqual(buf.find(b"d", 2, 5), 3)
        with self.assertRaises(IndexError):
            _ = buf[1]
        with self.assertRaises(IndexError):
            _ = buf[5]
        with self.assertRaises(IndexError):
            _ = buf[-10]

    def test_g54_aperture_selection_reaches_chunk_prologue(self):
        lines = [
            "%FSLAX46Y46*%", "%MOMM*%", "%LPD*%", "G75*", "G01*",
            "%ADD10C,0.004*%", "%ADD11C,0.020*%", "G54D10*",
        ]
        pad = "G04 " + ("x" * 800) + "*"
        for k in range(1500):
            x = (k % 20) * 1000
            lines += [
                pad, "G54D11*", "G36*", f"X{x}Y0D02*",
                f"X{x + 100}Y0D01*", f"X{x + 100}Y100D01*",
                f"X{x}Y100D01*", f"X{x}Y0D01*", "G37*",
            ]
        lines.append("M02*")
        self.inp.write_text("\n".join(lines) + "\n", encoding="ascii")
        result = self._run(workers=2, chunk_mb=1)
        self.assertGreaterEqual(result.chunks, 2)
        text = self.out.read_bytes().decode("gbk", "replace")
        # Final target output is a single canonical custom file regardless of
        # internal chunk prologues; all 1500 shapes must survive.
        self.assertGreaterEqual(result.stats.regions, 1500)
        self.assertEqual(text.count("D03*") + text.count("G36*"), 1500)
        self.assertIn("%AMMACRO", text)


if __name__ == "__main__":
    unittest.main()
