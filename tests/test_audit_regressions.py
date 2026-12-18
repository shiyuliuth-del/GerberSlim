from __future__ import annotations

import math
import mmap
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from gerber_compressor.engine import CompressionEngine, _RawFlag
from gerber_compressor.fastpath import (
    _find_d02_boundary,
    _infer_xy,
    _scan_modal,
    iter_fast_chunks,
    parse_header,
    parse_preamble,
    scan_gerber_features,
)
from gerber_compressor.geometry import (
    ParsedContour,
    axis_rectangle_order_ok,
    fit_axis_rectangle,
    fit_path,
    resolve_arc_center,
)
from gerber_compressor.gerber_io import apply_statement, parse_statement
from gerber_compressor.hardware import detect_hardware
from gerber_compressor.model import GraphicsState, Options
from gerber_compressor.region import ContourBuilder, _emit_contour, optimize_contour
from gerber_compressor.resources import ResourceGuard, ResourceSnapshot
from gerber_compressor.stroke import recover_stroke, verify_stroke_recovery
from gerber_compressor.validation import GerberValidationError, validate_gerber_file
from gerber_compressor.writer import OutputWriter


HEAD = "%FSLAX46Y46*%\n%MOMM*%\n%LPD*%\nG75*\nG01*\n"


class _Never:
    def is_set(self):
        return False


def _engine(inp: Path, out: Path, **kw) -> CompressionEngine:
    return CompressionEngine(
        str(inp), str(out),
        Options(workers=kw.pop("workers", 1), chunk_size_mb=kw.pop("chunk_size_mb", 1),
                tolerance_um=kw.pop("tolerance_um", 0.5), **kw),
        detect_hardware(),
    )


class TeardropGeometryTests(unittest.TestCase):
    def _teardrop_contour(self):
        from shapely.geometry import LineString, Point, Polygon
        from shapely.ops import unary_union

        R, half, A = 500000, 50000, 530000
        circle = Point(0, 0).buffer(R, quad_segs=64)
        alpha = math.acos(R / A)
        arc_pts = [
            (R * math.cos(-alpha + 2 * alpha * i / 64),
             R * math.sin(-alpha + 2 * alpha * i / 64))
            for i in range(65)
        ]
        teardrop = Polygon(arc_pts + [(A, 0)])
        trace = LineString([
            (0, 0), (800000, 0), (1300000, 500000), (1300000, 1000000)
        ]).buffer(half, cap_style=1, join_style=1, quad_segs=32)
        shape = unary_union([circle, trace, teardrop])
        return [
            (int(round(x)), int(round(y)))
            for x, y in list(shape.exterior.coords)[:-1]
        ]

    @unittest.skipUnless(
        __import__("importlib").util.find_spec("shapely") is not None,
        "shapely not installed",
    )
    def test_teardrop_fillet_is_not_dropped_by_merged_stroke(self):
        pts = self._teardrop_contour()
        # The old 95%-area heuristic accepted these points and emitted only a
        # plain bent stroke + pad, silently losing the teardrop fillet.
        self.assertIsNone(recover_stroke(pts, 500))
        kind, shape = optimize_contour(ParsedContour(pts), 500, Options())
        self.assertNotEqual(kind, "merged_stroke")
        self.assertTrue(verify_stroke_recovery(pts, None, 500)[0] is False)

    @unittest.skipUnless(
        __import__("importlib").util.find_spec("shapely") is not None,
        "shapely not installed",
    )
    def test_engine_preserves_teardrop_region(self):
        pts = self._teardrop_contour()
        with tempfile.TemporaryDirectory() as td:
            inp = Path(td) / "tear.gbr"
            out = Path(td) / "tear_out.gbr"
            lines = [HEAD.rstrip(), "%ADD10C,0.400000*%", "%ADD11C,0.100000*%",
                     "D10*", "X0Y0D03*", "D11*", "G36*", "G01*"]
            for i, (x, y) in enumerate(pts):
                lines.append(f"X{x}Y{y}D0{2 if i == 0 else 1}*")
            lines += ["G37*", "M02*"]
            inp.write_text("\n".join(lines) + "\n", encoding="ascii")
            result = _engine(inp, out, tolerance_um=0.5).run()
            text = out.read_bytes().decode("gbk", "replace")
            self.assertIn("G36*", text)
            self.assertEqual(result.stats.merged_strokes, 0)
            # A lost teardrop used to be replaced by a D03 pad + a plain
            # stroke only; verify the preservation verifier agrees the output
            # still covers the source teardrop wings.
            self.assertGreater(len(text), 300)
            from gerber_compressor.target_format import validate_target_file
            validate_target_file(str(out), "custom")

    def test_full_circle_arc_region_is_not_dropped(self):
        builder = ContourBuilder((500000, 0))
        from gerber_compressor.geometry import ArcInfo
        builder.add(500000, 0, ArcInfo(0, 0, False))
        c = builder.build()
        self.assertIsNotNone(c)
        self.assertEqual(len(c.points), 1)
        self.assertEqual(len(c.arcs), 1)
        # Full end-to-end region with a single 360 degree G03 arc.
        text = (
            HEAD + "%ADD10C,0.100000*%\nG54D10*\nG36*\nG01*\n"
            "X500000Y0D02*\nG03*\nX500000Y0I-500000J0D01*\nG37*\n"
            "X1000000Y0D02*\nX1200000Y0D01*\nM02*\n"
        )
        with tempfile.TemporaryDirectory() as td:
            inp = Path(td) / "full.gbr"
            out = Path(td) / "full_out.gbr"
            inp.write_text(text, encoding="ascii")
            result = _engine(inp, out).run()
            out_text = out.read_bytes().decode("gbk", "replace")
            self.assertEqual(result.stats.regions, 1)
            self.assertEqual(result.stats.contours, 1)
            self.assertIn("G36*", out_text)
            self.assertGreaterEqual(out_text.count("G03X") + out_text.count("G02X"), 1)
            self.assertIn("G37*", out_text)
            from gerber_compressor.target_format import validate_target_file
            validate_target_file(str(out), "custom")

    def test_write_merged_stroke_never_drops_pad_when_apertures_exhausted(self):
        import io
        from gerber_compressor.stroke import StrokeRecovery

        out = io.BytesIO()
        state = GraphicsState()
        state.format.seen = True
        state.format.zero = "L"
        state.format.notation = "A"
        writer = OutputWriter(out, state, aperture_base=10)
        writer._aperture_limit = 1
        shape = StrokeRecovery(
            points=[(0, 0), (1000, 0), (2000, 1000), (3000, 1000)],
            width=100.0,
            pads=[(0, 0, 300.0), (3000, 1000, 300.0)],
            coverage=0.999,
            source_points=100,
        )
        from gerber_compressor.region import write_merged_stroke
        self.assertFalse(write_merged_stroke(writer, shape))
        writer.flush()
        self.assertEqual(out.getvalue(), b"")


class FastPathAuditTests(unittest.TestCase):
    def test_contains_region_ignores_comments_and_extended_attributes(self):
        data = (
            b"%FSLAX46Y46*%\n%MOMM*%\n"
            b"%TF.Note,a*G36*b*%\n"
            b"G04 comment G36* ignored*\n"
            b"X0Y0D02*\nX10Y0D01*\nM02*\n"
        )
        self.assertEqual(scan_gerber_features(data, len(data)), (False, False))
        fake = b"%TF.A*G36*B*%\nM02*\n"
        self.assertEqual(scan_gerber_features(fake, len(fake)), (False, False))
        real = b"G36*\nX0Y0D02*\nX1Y0D01*\nG37*\nM02*\n"
        self.assertEqual(scan_gerber_features(real, len(real)), (True, False))

    def test_scan_detects_step_repeat(self):
        data = b"%FSLAX46Y46*%\n%MOMM*%\n%SRX2Y2I1.0J1.0*%\nM02*\n"
        self.assertEqual(scan_gerber_features(data, len(data)), (False, True))

    def test_chunk0_has_fresh_initial_state(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "c.gbr"
            p.write_text(
                "%FSLAX46Y46*%\n%MOMM*%\n%LPD*%\n%ADD10C,0.1*%\n"
                "D10*\nX100Y200D02*\nG36*\nX100Y200D02*\nX200Y200D01*\n"
                "X200Y300D01*\nX100Y300D01*\nX100Y200D01*\nG37*\nM02*\n",
                encoding="ascii",
            )
            data = p.read_bytes()
            h = parse_header(data, len(data))
            self.assertEqual((h.x, h.y, h.aperture), (100, 200, 10))
            specs = list(iter_fast_chunks(data, len(data), 50, _Never(), h))
            self.assertGreaterEqual(len(specs), 2)
            self.assertEqual((specs[0].initial_state.x, specs[0].initial_state.y,
                              specs[0].initial_state.aperture), (0, 0, 0))
            self.assertEqual((specs[1].initial_state.x, specs[1].initial_state.y,
                              specs[1].initial_state.aperture), (100, 200, 10))

    def test_scan_modal_quadrant_and_g_codes(self):
        data = (
            b"G74*\nX0Y0D02*\nX100Y0D01*\n%LR90*%\nG03X0Y100I0J50D01*\n"
            b"G04 G75* fake*\nG01X10Y10D01*\n%TF.X,G75*Y*%\nD11*\nG75*\n"
        )
        state = GraphicsState()
        state.format.seen = True
        state.format.zero = "L"
        state.format.notation = "A"
        _scan_modal(data, 0, len(data), state)
        self.assertEqual(state.quadrant, "multi")
        self.assertEqual(state.interp, 1)
        self.assertEqual(state.aperture, 11)
        self.assertAlmostEqual(state.rotation, 90.0)
        # A comment-only G75 must not switch the quadrant.
        data2 = b"G04 G75*\nX0Y0D02*\n"
        st2 = GraphicsState()
        st2.format.seen = True
        _scan_modal(data2, 0, len(data2), st2)
        self.assertIsNone(st2.quadrant)

    def test_infer_xy_independent_modal_axes_and_extended_skip(self):
        data = (
            b"X100Y200D02*\nX300*\nY400*\n%TF.X,999*%\nG04 X777*"
        )
        state = GraphicsState()
        state.format.seen = True
        state.format.zero = "L"
        state.format.notation = "A"
        x, y = _infer_xy(data, len(data), state, 0, 0, 0)
        self.assertEqual((x, y), (300, 400))

    def test_find_d02_boundary_respects_lower_bound_and_never_loops(self):
        data = b"X0Y0D02*\nX1Y1D01*\nX2Y2D02*\nX3Y3D01*\n"
        first = data.index(b"X0")
        boundary = _find_d02_boundary(data, 0, len(data), min_pos=1)
        self.assertGreater(boundary, first)
        self.assertTrue(data[boundary:].startswith(b"X2"))
        # No D02 at/after the lower bound must terminate without forever loops.
        self.assertEqual(_find_d02_boundary(data, 0, len(data), min_pos=len(data)), len(data))


class ValidationAuditTests(unittest.TestCase):
    def _write(self, text: str):
        td = tempfile.TemporaryDirectory(prefix="gerberslim-audit-val-")
        self.addCleanup(td.cleanup)
        p = Path(td.name) / "x.gbr"
        p.write_text(text, encoding="ascii")
        return p

    def test_td_sr_decimal_and_block_aperture_are_accepted(self):
        text = (
            "%FSLAX46Y46*%\n%MOMM*%\n%ADD10C,0.1*%\n"
            "%TD*%\n%SRX2Y2I1.0J2.5*%\nSR*%\n"
            "%ABD12*%\nG36*\nX0Y0D02*\nX10Y0D01*\nX10Y10D01*\nG37*\n%AB*%\n"
            "D12*\nX0Y0D03*\nM02*\n"
        )
        # %SR...*% then SR*% closes step repeat within one % block.
        text = text.replace("%SRX2Y2I1.0J2.5*%\nSR*%", "%SRX2Y2I1.0J2.5*SR*%")
        info = validate_gerber_file(str(self._write(text)))
        self.assertTrue(info.x1_compatible)

    def test_transform_output_does_not_claim_x1_compatibility(self):
        text = (
            "%FSLAX46Y46*%\n%MOMM*%\n%ADD10C,0.1*%\n%LR45*%\n"
            "D10*\nX0Y0D03*\n%LR0*%\nM02*\n"
        )
        info = validate_gerber_file(str(self._write(text)))
        self.assertFalse(info.x1_compatible)
        self.assertNotIn("100% 兼容 Gerber X1", info.compatibility)

    def test_validation_pages_across_chunk_boundaries_and_rejects_bad_tail(self):
        lines = ["%FSLAX46Y46*%", "%MOMM*%", "%ADD10C,0.1*%", "G54D10*", "G01*"]
        for i in range(400):
            lines.append(f"X{i * 10}Y0D02*")
            lines.append(f"X{i * 10 + 5}Y5D01*")
        lines.append("M02*")
        good = "\n".join(lines) + "\n"
        p = self._write(good)
        info = validate_gerber_file(str(p), chunk_size=4096)
        self.assertGreater(info.statements, 800)
        bad = self._write(good.replace("M02*", "Z999*"))
        with self.assertRaises(GerberValidationError):
            validate_gerber_file(str(bad), chunk_size=4096)

    def test_validation_cancellation(self):
        lines = ["%FSLAX46Y46*%", "%MOMM*%", "%ADD10C,0.1*%", "G54D10*"]
        for i in range(4000):
            lines.append(f"X{i}Y0D02*")
        lines.append("M02*")
        p = self._write("\n".join(lines) + "\n")

        class CancelEvent:
            def is_set(self):
                return True

        with self.assertRaises(GerberValidationError):
            validate_gerber_file(str(p), cancel_event=CancelEvent())


class AuditMiscTests(unittest.TestCase):
    def test_oasis_offsets_include_origin(self):
        from gerber_compressor.converter import _iter_offsets

        rep = SimpleNamespace(
            offsets=[(1, 2), (3, 4)], x_offsets=None, y_offsets=None,
            columns=None, rows=None, v1=None, v2=None, spacing=None, size=3,
        )
        self.assertEqual(list(_iter_offsets(rep)), [(0.0, 0.0), (1.0, 2.0), (3.0, 4.0)])
        rep2 = SimpleNamespace(
            offsets=None, x_offsets=[5, -5], y_offsets=None,
            columns=None, rows=None, v1=None, v2=None, spacing=None, size=3,
        )
        self.assertEqual(list(_iter_offsets(rep2)), [(0.0, 0.0), (5.0, 0.0), (-5.0, 0.0)])
        rep3 = SimpleNamespace(
            offsets=None, x_offsets=None, y_offsets=[7],
            columns=None, rows=None, v1=None, v2=None, spacing=None, size=2,
        )
        self.assertEqual(list(_iter_offsets(rep3)), [(0.0, 0.0), (0.0, 7.0)])

    def test_converted_path_never_overwrites_source_gds(self):
        try:
            import gdstk
        except Exception:
            self.skipTest("gdstk not installed")
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            cell = gdstk.Cell("TOP")
            cell.add(gdstk.rectangle((0, 0), (2, 2)))
            lib = gdstk.Library("LIB", unit=1e-6, precision=1e-9)
            lib.add(cell)
            source = d / "foo_converted.gbr"  # GDS content with .gbr suffix
            lib.write_gds(str(source))
            original = source.read_bytes()
            out = d / "foo.gbr"
            result = _engine(source, out).run()
            self.assertEqual(source.read_bytes(), original)
            self.assertNotEqual(Path(result.converted_path).resolve(),
                                source.resolve())
            self.assertTrue(Path(result.converted_path).exists())

    def test_fit_axis_rectangle_rejects_bowtie_and_tiny_polygon_survives(self):
        bow = [(0, 0), (100, 100), (100, 0), (0, 100)]
        self.assertIsNone(fit_axis_rectangle(bow, 1))
        self.assertFalse(axis_rectangle_order_ok(bow))
        tiny = [(0, 0), (10, 0), (5, 1)]
        path = fit_path(tiny, 100000, simplify=True, fit_arcs=True)
        self.assertGreaterEqual(len(path.points), 3)

    def test_g74_single_quadrant_arc_center_resolution(self):
        self.assertEqual(
            resolve_arc_center(10000, 0, 0, 10000, 10000, 0, False, False),
            (0, 0),
        )
        text = (
            HEAD + "%ADD10C,0.1*%\nG54D10*\nG74*\nG36*\n"
            "X10000Y0D02*\nG03X0Y10000I10000J0D01*\n"
            "G01X0Y0D01*\nX10000Y0D01*\nG37*\nM02*\n"
        )
        with tempfile.TemporaryDirectory() as td:
            inp = Path(td) / "g74.gbr"
            out = Path(td) / "g74_out.gbr"
            inp.write_text(text, encoding="ascii")
            _engine(inp, out).run()
            out_text = out.read_bytes().decode("gbk", "replace")
            # Output uses multi-quadrant G75 in the fixed FSLAX55 grid
            # (source 4.6 -> target 5.5 divides coordinates by 10).
            self.assertIn("G75*", out_text)
            self.assertIn("G03X0Y1000I-1000J0D01*", out_text)
            self.assertNotIn("G74", out_text)

    def test_disk_wait_after_error_sleeps_and_terminates(self):
        state = {"snap": ResourceSnapshot(
            available_memory=8 << 30, total_memory=16 << 30,
            disk_free=10 << 30, external_cpu=0.0,
        )}
        sleeps = []
        hw = SimpleNamespace(total_ram_gb=16.0, logical_cpus=8)
        guard = ResourceGuard(
            hw, output_dir=".", input_size=1 << 20,
            sampler=lambda: state["snap"], clock=lambda: 0.0,
            sleep=lambda s: sleeps.append(s), poll_interval=0.01,
        )
        self.assertTrue(guard.wait_disk_ready("ENOSPC test"))
        self.assertGreaterEqual(len(sleeps), 1)
        # Without an explicit error and with plenty of space it returns at once.
        sleeps.clear()
        self.assertTrue(guard.wait_disk_ready())
        self.assertEqual(sleeps, [])

    def test_low_memory_floor_is_clamped_below_total(self):
        hw = SimpleNamespace(total_ram_gb=0.05, logical_cpus=1)
        guard = ResourceGuard(hw, output_dir=".", input_size=1 << 20)
        self.assertLess(guard.memory_floor, guard.total_memory)
        self.assertLessEqual(guard.memory_resume, guard.total_memory)

    def test_options_reject_nan_and_parse_axis_huge_digits(self):
        with self.assertRaises(ValueError):
            Options(tolerance_um=float("nan")).validate()
        with self.assertRaises(ValueError):
            Options(tolerance_um=float("inf")).validate()
        fmt = GraphicsState().format
        fmt.seen = True
        self.assertEqual(fmt.parse_axis("9" * 5000, "x"), 0)

    def test_engine_raw_flags_are_lock_free(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "in.gbr"
            p.write_text(HEAD + "M02*\n", encoding="ascii")
            eng = _engine(p, Path(td) / "out.gbr")
            self.assertIsInstance(eng._cancel, _RawFlag)
            self.assertFalse(hasattr(eng._cancel_raw, "get_lock"))

    def test_abort_executor_preserves_user_pause(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "in.gbr"
            p.write_text(HEAD + "M02*\n", encoding="ascii")
            eng = _engine(p, Path(td) / "out.gbr")
            eng.pause()
            fake = SimpleNamespace(_processes={}, shutdown=lambda **kw: None)
            eng._abort_executor(fake)
            self.assertTrue(eng.is_paused())

    def test_writer_aperture_cache_is_unit_sensitive(self):
        import io

        out = io.BytesIO()
        state = GraphicsState()
        state.format.seen = True
        state.format.zero = "L"
        state.format.notation = "A"
        writer = OutputWriter(out, state, aperture_base=10)
        a1 = writer.circle_aperture(100000)
        writer.unit_mm = 25.4
        writer.unit_name = "IN"
        a2 = writer.circle_aperture(100000)
        writer.flush()
        self.assertNotEqual(a1, a2)
        self.assertIn(b"%ADD10C,0.1*%", out.getvalue())
        self.assertIn(b"%ADD11C,0.1*%", out.getvalue())

    def test_ui_filename_validation_and_paused_progress(self):
        from PyQt5.QtWidgets import QApplication
        from gerber_compressor.ui import MainWindow, _filename_problem, _predicted_converted_path

        self.assertTrue(_filename_problem("CON.gbr"))
        self.assertTrue(_filename_problem("bad:name.gbr"))
        self.assertTrue(_filename_problem("../x.gbr"))
        self.assertEqual(_filename_problem("good_layer.gbr"), "")
        self.assertTrue(_predicted_converted_path("/tmp/a_compressed.gbr").endswith("a_converted.gbr"))

        app = QApplication.instance() or QApplication([])
        w = MainWindow()
        try:
            thread = mock.Mock()
            thread.isRunning.return_value = True
            thread.is_paused.return_value = True
            w.thread = thread
            w.engine_label.setText("已暂停")
            w._run_started = time.monotonic()
            w._on_progress({"stage": "compress", "total_input": 100,
                            "input_done": 50, "chunks_done": 1, "stats": {}})
            self.assertEqual(w.engine_label.text(), "已暂停")
            w._cancel()
            self.assertFalse(w.pause_btn.isEnabled())
        finally:
            w.thread = None
            w.close()
            app.processEvents()


class ConverterAndWriterAuditTests(unittest.TestCase):
    def test_converter_non_ascii_name_and_bin_oasis_magic(self):
        try:
            import gdstk
        except Exception:
            self.skipTest("gdstk not installed")
        from gerber_compressor.converter import convert_to_gerber, list_layers

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            cell = gdstk.Cell("TOP")
            cell.add(gdstk.rectangle((0, 0), (2, 2)))
            lib = gdstk.Library("LIB", unit=1e-6, precision=1e-9)
            lib.add(cell)
            gds = d / "测试 图纸.gds"
            lib.write_gds(str(gds))
            out = d / "out.gbr"
            convert_to_gerber(str(gds), str(out))
            first = out.read_bytes().decode("gbk", "replace").splitlines()[0]
            self.assertTrue(first.startswith("G04 "))
            self.assertTrue(first.endswith("*"))
            self.assertNotIn("图纸", first)
            # OASIS content stored under a .bin filename is detected by magic.
            oas_bin = d / "hidden.bin"
            lib.write_oas(str(oas_bin))
            out2 = d / "out2.gbr"
            info = convert_to_gerber(str(oas_bin), str(out2))
            self.assertEqual(info["polygons"], 1)
            self.assertEqual(list_layers(str(oas_bin)), [(0, 1)])

    def test_converter_explicit_offsets_keep_origin(self):
        try:
            import gdstk
        except Exception:
            self.skipTest("gdstk not installed")
        from gerber_compressor.converter import convert_to_gerber

        cell = gdstk.Cell("TOP")
        rect = gdstk.rectangle((0, 0), (1, 1))
        rect.repetition = gdstk.Repetition(offsets=[(3, 0), (0, 4)])
        cell.add(rect)
        lib = gdstk.Library("LIB", unit=1e-6, precision=1e-9)
        lib.add(cell)
        gds = Path(tempfile.mkdtemp(prefix="gerberslim-audit-oas-")) / "off.gds"
        self.addCleanup(lambda: __import__("shutil").rmtree(gds.parent, ignore_errors=True))
        lib.write_gds(str(gds))
        out = gds.with_suffix(".gbr")
        info = convert_to_gerber(str(gds), str(out))
        self.assertEqual(info["polygons"], 3)
        self.assertEqual(out.read_bytes().decode("gbk", "replace").count("G36*"), 3)

    def test_transform_applies_identity_to_generated_flash_and_restores(self):
        text = (
            HEAD + "%ADD10R,0.100000X0.200000*%\n"
            "%LR90*%\nD10*\nX100000Y100000D03*\n"
            "G36*\nX0Y0D02*\nX400000Y0D01*\nX400000Y200000D01*\n"
            "X0Y200000D01*\nX0Y0D01*\nG37*\n"
            "%LR0*%\nD10*\nX200000Y300000D03*\nM02*\n"
        )
        with tempfile.TemporaryDirectory() as td:
            inp = Path(td) / "tf.gbr"
            out = Path(td) / "tf_out.gbr"
            inp.write_text(text, encoding="ascii")
            result = _engine(inp, out, output_format="x2").run()
            out_text = out.read_bytes().decode("gbk", "replace")
            self.assertIn("%LR90*%", out_text)
            self.assertIn("%LR0*%", out_text)
            self.assertIn("X200000Y100000D03*", out_text)
            self.assertIn("Gerber X2", result.gerber_version)
            validate_gerber_file(str(out), strict_profile="x2")

    def test_engine_rejects_step_repeat_with_clear_error(self):
        text = (
            "%FSLAX46Y46*%\n%MOMM*%\n%LPD*%\n%SRX2Y2I1.0J1.0*%\n"
            "%ADD10C,0.1*%\nD10*\nX0Y0D02*\nX10Y10D01*\nM02*\n"
        )
        with tempfile.TemporaryDirectory() as td:
            inp = Path(td) / "sr.gbr"
            out = Path(td) / "sr_out.gbr"
            inp.write_text(text, encoding="ascii")
            with self.assertRaises(Exception) as ctx:
                _engine(inp, out).run()
            self.assertIn("步进重复", str(ctx.exception))
            self.assertNotIn("兼容模式", str(ctx.exception))
            self.assertFalse(out.exists())

    def test_pure_d01_respects_compatibility_mode(self):
        with tempfile.TemporaryDirectory() as td:
            inp = Path(td) / "d01.gbr"
            out = Path(td) / "d01_out.gbr"
            lines = [HEAD.rstrip(), "%ADD10C,0.010000*%", "G54D10*",
                     "X0Y0D02*"]
            for i in range(1, 100):
                lines.append(f"X{i * 1000}Y{(i % 7) * 500}D01*")
            lines.append("M02*")
            inp.write_text("\n".join(lines) + "\n", encoding="ascii")
            result = _engine(inp, out, fast_mode=False).run()
            self.assertGreater(result.output_size, 0)
            validate_gerber_file(str(out))

    def test_fit_axis_obround_rejects_tiny_taper_beyond_tolerance(self):
        from gerber_compressor.geometry import fit_axis_obround

        r = 10000
        pts = []
        for i in range(17):
            a = -math.pi / 2 + math.pi * i / 16
            pts.append((round(20000 + r * math.cos(a)), round(r * math.sin(a))))
        for i in range(17):
            a = math.pi / 2 + math.pi * i / 16
            pts.append((round(-20000 + r * math.cos(a)), round(r * math.sin(a))))
        # Slightly taper one flank by 1.5% of the radius: old code allowed 2.5%.
        pts = [(x, y + (150 if x > 0 else 0)) for x, y in pts]
        self.assertIsNone(fit_axis_obround(pts, 100.0))

    def test_split_arc_segments_has_strictly_increasing_endpoints(self):
        from gerber_compressor.geometry import _split_arc_segments

        n = 65
        pts = [
            (round(100000 * math.cos(math.pi * i / (n - 1))),
             round(100000 * math.sin(math.pi * i / (n - 1))))
            for i in range(n)
        ]
        out = _split_arc_segments(pts, 0, n - 1, 0.0, 0.0, True, 0.5)
        idxs = [i for i, _ in out]
        self.assertEqual(idxs[-1], n - 1)
        self.assertEqual(len(idxs), len(set(idxs)))
        self.assertEqual(idxs, sorted(idxs))


class UIAuditTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PyQt5.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_gds_target_collisions_and_reserved_names_rejected(self):
        from PyQt5.QtWidgets import QApplication, QMessageBox
        from gerber_compressor.ui import MainWindow

        app = self.app
        with tempfile.TemporaryDirectory() as td:
            inp = Path(td) / "design.gds"
            inp.write_bytes(b"x")
            w = MainWindow()
            try:
                w._layer_path = str(inp)
                w._layer_generation = 1
                w._on_layers_done(str(inp), 1, [(1, 1), (2, 1)])
                e0 = w.gds_table.cellWidget(0, 3)
                e1 = w.gds_table.cellWidget(1, 3)
                for bad in ("CON.gbr", "a:b.gbr", "../outside.gbr", "name. "):
                    e0.setText(bad)
                    with mock.patch.object(QMessageBox, "warning") as warn:
                        self.assertIsNone(w._collect_gds_jobs(Options(), str(inp)))
                        self.assertTrue(warn.called)
                # Case-insensitive duplicate names are rejected.
                e0.setText("Layer.gbr")
                e1.setText("layer.gbr")
                with mock.patch.object(QMessageBox, "critical") as crit:
                    self.assertIsNone(w._collect_gds_jobs(Options(), str(inp)))
                    self.assertTrue(crit.called)
                # A layer output colliding with another layer's derived
                # _converted.gbr path is rejected in per-layer mode.
                w.chk_multi_layer.setChecked(False)
                e0.setText("board_compressed.gbr")
                e1.setText("board_converted.gbr")
                with mock.patch.object(QMessageBox, "critical") as crit:
                    self.assertIsNone(w._collect_gds_jobs(Options(), str(inp)))
                    self.assertTrue(crit.called)
                e0.setText("board_L1.gbr")
                e1.setText("board_L2.gbr")
                self.assertIsNotNone(w._collect_gds_jobs(Options(), str(inp)))
            finally:
                w.close()
                app.processEvents()

    def test_close_race_when_thread_finishes_during_confirmation(self):
        from PyQt5.QtWidgets import QMessageBox
        from gerber_compressor.ui import MainWindow

        w = MainWindow()
        w.show()
        try:
            thread = mock.Mock()
            state = {"running": True}
            thread.isRunning.side_effect = lambda: state["running"]
            thread.is_paused.return_value = False
            w.thread = thread

            def answer(*args, **kwargs):
                state["running"] = False
                return QMessageBox.Yes

            event = mock.Mock()
            with mock.patch.object(QMessageBox, "question", side_effect=answer):
                w.closeEvent(event)
            event.accept.assert_called_once()
            event.ignore.assert_not_called()
        finally:
            w.thread = None
            w.close()

    def test_close_confirmation_no_keeps_window_open(self):
        from PyQt5.QtWidgets import QMessageBox
        from gerber_compressor.ui import MainWindow

        w = MainWindow()
        try:
            thread = mock.Mock()
            thread.isRunning.return_value = True
            thread.is_paused.return_value = False
            w.thread = thread
            event = mock.Mock()
            with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.No):
                w.closeEvent(event)
            event.ignore.assert_called_once()
            event.accept.assert_not_called()
            self.assertFalse(w._closing)
        finally:
            w.thread = None
            w.close()


if __name__ == "__main__":
    unittest.main()
