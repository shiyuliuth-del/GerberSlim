from __future__ import annotations

import math
import os
import re
import tempfile
import time
import unittest
from pathlib import Path

from gerber_compressor.engine import CompressionEngine
from gerber_compressor.fastpath import scan_gerber_features, _scan_modal, _infer_xy
from gerber_compressor.gerber_io import parse_statement, apply_statement
from gerber_compressor.hardware import detect_hardware
from gerber_compressor.model import GraphicsState, Options
from gerber_compressor.target_format import (
    TargetFormatError,
    rewrite_gerber,
    validate_target_file,
)

try:
    from PyQt5.QtWidgets import QApplication
except Exception:  # pragma: no cover
    QApplication = None


def _write_rect_file(path: Path, blocks: int = 1400) -> None:
    lines = ["%FSLAX46Y46*%", "%MOMM*%", "%LPD*%", "G75*", "G01*"]
    for k in range(blocks):
        x = (k % 50) * 20000
        y = (k // 50) * 20000
        lines += [
            "G36*", f"X{x}Y{y}D02*", f"X{x + 10000}Y{y}D01*",
            f"X{x + 10000}Y{y + 5000}D01*", f"X{x}Y{y + 5000}D01*",
            f"X{x}Y{y}D01*", "G37*",
        ]
    lines.append("M02*")
    path.write_text("\n".join(lines) + "\n", encoding="ascii")


class FastPathV16Tests(unittest.TestCase):
    def test_scan_modal_mixed_canonical_and_legacy_forms(self):
        state = GraphicsState()
        data = b"G01*X0Y0D01*\nG2*\nX10Y0D01*\n"
        _scan_modal(data, 0, len(data), state)
        self.assertEqual(state.interp, 2)
        data2 = b"D01*X0Y0D01*\nD2*\n"
        state2 = GraphicsState()
        _scan_modal(data2, 0, len(data2), state2)
        self.assertEqual(state2.last_op, 2)

    def test_scan_features_overlap_percent_parity(self):
        # '%' closing block starts inside the 256-byte overlap of chunk 1;
        # double-processing it used to invert in_ext and hide the later G36.
        prefix = b"G01*\n" + b"X0Y0D01*\n" * 2
        data = bytearray(prefix)
        data += b"%TF.Note,"
        # ensure opening % at 23 and close % at 72 (inside overlap [64,320))
        target_close = 72
        data += b"x" * max(0, target_close - len(data)) + b"*%\n"
        data += b"G01*\n" * 5 + b"G36*\nX0Y0D02*\nG37*\nM02*\n"
        found, has_sr = scan_gerber_features(bytes(data), len(data), block=64)
        self.assertTrue(found)
        self.assertFalse(has_sr)

    def test_infer_xy_scan_is_bounded(self):
        from gerber_compressor.fastpath import FastPathUnsupported
        state = GraphicsState()
        state.format.seen = True
        state.format.zero = "L"
        state.format.notation = "A"
        data = b"D01*\n" * 5000
        with self.assertRaises(FastPathUnsupported):
            _infer_xy(data, len(data), state, 0, 0, 0)


class ProgressV16Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="gerberslim-v16-progress-")
        cls.inp = Path(cls.tmp.name) / "in.gbr"
        _write_rect_file(cls.inp, 14000)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def tearDown(self):
        os.environ.pop("GERBERSLIM_TEST_WORKER_STALL", None)

    def test_engine_emits_immediate_and_heartbeat_compress_progress(self):
        os.environ["GERBERSLIM_TEST_WORKER_STALL"] = "0.9"
        out = Path(self.tmp.name) / "out.gbr"
        events = []
        logs = []

        def on_progress(ev):
            events.append((time.monotonic(), dict(ev)))

        eng = CompressionEngine(
            str(self.inp), str(out),
            Options(workers=1, chunk_size_mb=1, tolerance_um=0.2,
                    output_format="x2"),
            detect_hardware(),
            progress_cb=on_progress,
            log_cb=logs.append,
        )
        t0 = time.monotonic()
        eng.run()
        self.assertTrue(out.exists())
        comp = [(ts, e) for ts, e in events if e.get("stage") == "compress"]
        self.assertGreaterEqual(len(comp), 3)
        first_ts, first = comp[0]
        self.assertLess(first_ts - t0, 0.6)
        self.assertEqual(first.get("chunks_done"), 0)
        self.assertGreaterEqual(first.get("chunks_total"), 2)
        self.assertIn("chunks_submitted", first)
        self.assertIn("in_flight", first)
        self.assertIn("chunks_ready", first)
        # At least one heartbeat arrived while chunk 0 was still executing.
        zeros = [e for _ts, e in comp if e.get("chunks_done") == 0]
        self.assertGreaterEqual(len(zeros), 2)
        self.assertTrue(any((e.get("elapsed_s") or 0) >= 0.25 for e in zeros))
        # Stage progress events exist for format and validate too.
        self.assertTrue(any(e.get("stage") == "format" for _ts, e in events))
        self.assertTrue(any(e.get("stage") == "validate" for _ts, e in events))

    def test_rewriter_progress_callback_covers_format_and_validator(self):
        out = Path(self.tmp.name) / "u_out.gbr"
        fmt_events = []
        val_events = []
        rewrite_gerber(
            str(self.inp), str(out), "custom",
            progress_cb=lambda d, t: fmt_events.append((d, t)),
            tolerance_um=0.2,
        )
        self.assertTrue(fmt_events)
        self.assertEqual(fmt_events[-1][0], fmt_events[-1][1])
        validate_target_file(
            str(out), "custom",
            progress_cb=lambda d, t: val_events.append((d, t)),
        )
        self.assertTrue(val_events)
        self.assertEqual(val_events[-1][0], val_events[-1][1])


@unittest.skipIf(QApplication is None, "PyQt5 not available")
class UITimerV16Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_elapsed_timer_updates_without_progress_events(self):
        from gerber_compressor.ui import MainWindow
        from gerber_compressor.model import format_duration
        from unittest import mock
        w = MainWindow()
        try:
            fake = mock.Mock()
            fake.isRunning.return_value = True
            fake.is_paused.return_value = False
            w.thread = fake
            w._run_started = time.monotonic() - 5.0
            w._update_elapsed_timer()
            self.assertTrue(w.card_time.value.text().startswith("00:00:05"))
            w._on_progress({
                "stage": "format", "format_done": 50, "format_total": 100,
                "profile": "自定义RS-274X",
            })
            self.assertIn("格式化输出 Gerber", w.engine_label.text())
            self.assertIn("50%", w.engine_label.text())
            w._on_progress({
                "stage": "validate", "validate_done": 25, "validate_total": 100,
                "profile": "自定义RS-274X",
            })
            self.assertIn("校验目标 Gerber", w.engine_label.text())
            w._on_progress({
                "stage": "compress", "total_input": 1000, "input_done": 0,
                "chunks_done": 0, "chunks_total": 129, "chunks_submitted": 64,
                "in_flight": 40, "chunks_ready": 24, "waiting_chunk": 0,
                "elapsed_s": 12.0, "stats": {},
            })
            self.assertIn("已完成 0/129", w.engine_label.text())
            self.assertIn("处理中 40", w.engine_label.text())
            self.assertIn("待合并 24", w.engine_label.text())
            self.assertIn("等待分块 #0", w.engine_label.toolTip())
            w.thread = None
            w._elapsed_timer.stop()
        finally:
            w.thread = None
            w.close()
            self.app.processEvents()

    def test_timer_lifecycle_on_start_and_finish(self):
        from gerber_compressor.ui import MainWindow
        w = MainWindow()
        try:
            self.assertFalse(w._elapsed_timer.isActive())
            w._elapsed_timer.start()
            self.assertTrue(w._elapsed_timer.isActive())
            w._on_thread_finished()
            self.assertFalse(w._elapsed_timer.isActive())
        finally:
            w.close()
            self.app.processEvents()


class CustomFormatV16Tests(unittest.TestCase):
    def _run_engine(self, inp: Path, out: Path, **kw):
        return CompressionEngine(
            str(inp), str(out),
            Options(workers=1, chunk_size_mb=1, tolerance_um=kw.pop("tolerance_um", 0.5),
                    output_format=kw.pop("output_format", "custom"), **kw),
            detect_hardware(),
        ).run()

    def test_gbk_layer_name_bytes_preserved(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "in.gbr"
            out = d / "out.gbr"
            content = (
                "%FSLAX55Y55*MOMM*%\r\n"
                "%IR0*IPPOS*OFA0.00000B0.00000*MIA0B0*SFA1.00000B1.00000*%\r\n"
                "%ADD10C,.600000*%\r\nG75*\r\n"
                "%LN丝印*%\r\n%LPD*%\r\nG54D10*\r\nX0Y0D03*\r\n"
                "%LN玻璃MARK*%\r\n%LPD*%\r\nM02*\r\n"
            )
            raw = content.encode("gbk")
            inp.write_bytes(raw)
            rewrite_gerber(str(inp), str(out), "custom")
            data = out.read_bytes()
            self.assertIn("%LN丝印*%".encode("gbk"), data)
            self.assertNotIn("%LN__*%".encode("ascii"), data)
            self.assertIn("%LN玻璃MARK*%".encode("gbk"), data)
            validate_target_file(str(out), "custom")

    def test_vertical_obround_uses_clockwise_caps(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "in.gbr"
            out = d / "out.gbr"
            inp.write_text(
                "%FSLAX46Y46*%\n%MOMM*%\n%ADD10O,0.2X0.4*%\n"
                "G01*\nD10*\nX100000Y100000D03*\nM02*\n",
                encoding="ascii",
            )
            # tolerance=0 keeps the exact true-arc G36 conversion path;
            # tolerance>0 lowers the O aperture once to a %AM macro instead.
            rewrite_gerber(str(inp), str(out), "custom", tolerance_um=0.0)
            text = out.read_bytes().decode("gbk")
            # Vertical obround: two G02 semicircular caps, not inward G03.
            self.assertEqual(text.count("G02X"), 2)
            self.assertNotIn("G03X", text)
            validate_target_file(str(out), "custom")

    def test_unclosed_region_closes_and_tiny_flashes_do_not_emit_zero_lines(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "in.gbr"
            out = d / "out.gbr"
            inp.write_text(
                "%FSLAX46Y46*%\n%MOMM*%\n%ADD10R,0.0000001X0.0000001*%\n"
                "%ADD11C,0.5*%\nG75*\nG01*\n"
                "G36*\nX0Y0D02*\nX100000Y0D01*\nX100000Y100000D01*\nG37*\n"
                "D10*\nX0Y0D03*\nD11*\nM02*\n",
                encoding="ascii",
            )
            rewrite_gerber(str(inp), str(out), "custom")
            validate_target_file(str(out), "custom")
            text = out.read_bytes().decode("gbk")
            self.assertNotIn("I0J0D01*", text)
            self.assertEqual(text.count("G36*"), 1)

    def test_duplicate_aperture_redefinition_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "in.gbr"
            out = d / "out.gbr"
            inp.write_text(
                "%FSLAX46Y46*%\n%MOMM*%\n%ADD10C,0.1*%\n"
                "%ADD10C,0.2*%\nD10*\nX0Y0D03*\nM02*\n",
                encoding="ascii",
            )
            with self.assertRaises(TargetFormatError):
                rewrite_gerber(str(inp), str(out), "custom")

    def test_multiple_extended_blocks_on_one_line_are_scanned(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "in.gbr"
            out = d / "out.gbr"
            inp.write_text(
                "%FSLAX55Y55*MOMM*%%ADD10C,.5*%%ADD11C,0.000000*%\n"
                "G75*\n%LNFL1*%\n%LPD*%\n%LN玻璃MARK*%\n%LPD*%\n"
                "G54D10*\nX0Y0D03*\nM02*\n",
                encoding="gbk",
            )
            rewrite_gerber(str(inp), str(out), "custom")
            validate_target_file(str(out), "custom")
            self.assertIn("%ADD10C,.500000*%", out.read_bytes().decode("gbk"))

    def test_custom_validator_rejects_duplicate_layer_and_macro_after_placeholder(self):
        base = (
            "%FSLAX55Y55*MOMM*%\r\n"
            "%IR0*IPPOS*OFA0.00000B0.00000*MIA0B0*SFA1.00000B1.00000*%\r\n"
            "%ADD10C,.600000*%\r\n%ADD11C,0.000000*%\r\nG75*\r\n"
            "%LNFL1*%\r\n%LPD*%\r\nG36*\r\nG01X0Y0D02*\r\n"
            "X100000Y0D01*\r\nX100000Y100000D01*\r\nX0Y100000D01*\r\n"
            "X0Y0D01*\r\nG37*\r\n"
        ).encode("gbk")
        suffix = "%LN玻璃MARK*%\r\n%LPD*%\r\nM02*\r\n".encode("gbk")
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "x.gbr"
            # non-consecutive duplicate layer name
            p.write_bytes(base + suffix.replace(
                b"M02*", b"%LNFL1*%\r\n%LPD*%\r\nM02*"))
            with self.assertRaises(TargetFormatError):
                validate_target_file(str(p), "custom")
            # MACRO aperture defined after zero placeholder
            bad = base.replace(
                b"%ADD11C,0.000000*%\r\n",
                b"%AMMACRO11*\r\n4,1,3,0.000000,0.000000,0.100000,0.000000,"
                b"0.000000,0.100000,0.000000,0.000000,0*\r\n%\r\n"
                b"%ADD11C,0.000000*%\r\n%ADD12MACRO11*%\r\n",
            )
            p.write_bytes(bad + suffix)
            with self.assertRaises(TargetFormatError):
                validate_target_file(str(p), "custom")

    def test_decimal_step_repeat_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "sr.gbr"
            out = d / "out.gbr"
            inp.write_text(
                "%FSLAX46Y46*%\n%MOMM*%\n%ADD10C,0.1*%\nD10*\nG75*\n"
                "X0Y0D03*\n%SRX2Y2I1.5J2.5*%\nM02*\n",
                encoding="ascii",
            )
            with self.assertRaises(Exception):
                self._run_engine(inp, out, output_format="x1")


class MacroizationV16Tests(unittest.TestCase):
    def test_repeated_arc_regions_lower_to_macros_and_validate(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "arcs.gbr"
            out = d / "out.gbr"
            lines = [
                "%FSLAX55Y55*MOMM*%",
                "%IR0*IPPOS*OFA0.00000B0.00000*MIA0B0*SFA1.00000B1.00000*%",
                "%ADD10C,.600000*%",
                "%ADD11C,0.000000*%",
                "G75*", "%LNFL1*%", "%LPD*%",
            ]
            for k in range(12):
                dx = k * 100000
                dy = (k % 2) * 50000
                lines += [
                    "G36*",
                    f"G01X{dx + 10000}Y{dy + 0}D02*",
                    f"X{dx + 30000}Y{dy + 0}D01*",
                    f"G03X{dx + 40000}Y{dy + 10000}I0J10000D01*",
                    f"G01X{dx + 40000}Y{dy + 20000}D01*",
                    f"G03X{dx + 30000}Y{dy + 30000}I-10000J0D01*",
                    f"G01X{dx + 10000}Y{dy + 30000}D01*",
                    f"G03X{dx + 0}Y{dy + 20000}I0J-10000D01*",
                    f"G01X{dx + 0}Y{dy + 10000}D01*",
                    f"G03X{dx + 10000}Y{dy + 0}I10000J0D01*",
                    "G37*",
                ]
            lines += ["%LN玻璃MARK*%", "%LPD*%", "M02*"]
            inp.write_bytes(("\r\n".join(lines) + "\r\n").encode("gbk"))
            before = inp.stat().st_size
            rewrite_gerber(str(inp), str(out), "custom", tolerance_um=0.5)
            data = out.read_bytes()
            validate_target_file(str(out), "custom")
            text = data.decode("gbk")
            self.assertIn("%AMMACRO", text)
            self.assertEqual(text.count("G36*"), 0)
            self.assertEqual(text.count("D03*"), 12)
            self.assertLess(len(data), before)

            # With tolerance=0 no lossy arc macroization is emitted.
            out0 = d / "out0.gbr"
            rewrite_gerber(str(inp), str(out0), "custom", tolerance_um=0.0)
            validate_target_file(str(out0), "custom")
            self.assertEqual(out0.read_bytes().decode("gbk").count("G36*"), 12)

    def test_flashes_grouped_by_aperture_contiguously(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "flashes.gbr"
            out = d / "out.gbr"
            lines = [
                "%FSLAX55Y55*MOMM*%",
                "%IR0*IPPOS*OFA0.00000B0.00000*MIA0B0*SFA1.00000B1.00000*%",
                "%ADD10C,.600000*%", "%ADD11C,0.700000*%",
                "%ADD21C,0.000000*%", "G75*",
                "%LNFL1*%", "%LPD*%",
                "G54D10*", "X0Y0D03*",
                "G54D11*", "X100000Y0D03*",
                "G54D10*", "X200000Y0D03*",
                "%LN玻璃MARK*%", "%LPD*%", "M02*",
            ]
            inp.write_bytes(("\r\n".join(lines) + "\r\n").encode("gbk"))
            rewrite_gerber(str(inp), str(out), "custom")
            validate_target_file(str(out), "custom")
            text = out.read_bytes().decode("gbk")
            fl1 = text.split("%LNFL1*%", 1)[1].split("%LN玻璃MARK*%", 1)[0]
            self.assertEqual(fl1.count("G54D10*"), 1)
            self.assertEqual(fl1.count("G54D11*"), 1)
            a = fl1.index("G54D10*")
            b = fl1.index("G54D11*")
            self.assertLess(fl1.index("X0Y0D03*", a), b)
            self.assertLess(fl1.index("X200000Y0D03*", a), b)

    def test_macroization_flushes_pending_regions_when_below_threshold(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "one.gbr"
            out = d / "out.gbr"
            lines = [
                "%FSLAX55Y55*MOMM*%",
                "%IR0*IPPOS*OFA0.00000B0.00000*MIA0B0*SFA1.00000B1.00000*%",
                "%ADD10C,.600000*%", "%ADD11C,0.000000*%", "G75*",
                "%LNFL1*%", "%LPD*%",
                "G36*", "G01X0Y0D02*", "X200000Y0D01*",
                "G03X300000Y100000I0J100000D01*",
                "X200000Y200000D01*", "G03X100000Y300000I-100000J0D01*",
                "X0Y200000D01*", "G03X-100000Y100000I0J-100000D01*",
                "X0Y0D01*", "G37*",
                "%LN玻璃MARK*%", "%LPD*%", "M02*",
            ]
            inp.write_bytes(("\r\n".join(lines) + "\r\n").encode("gbk"))
            rewrite_gerber(str(inp), str(out), "custom", tolerance_um=0.5)
            validate_target_file(str(out), "custom")
            text = out.read_bytes().decode("gbk")
            self.assertEqual(text.count("G36*"), 1)
            self.assertNotIn("%AMMACRO", text)


class AuditV16Tests(unittest.TestCase):
    def test_writer_state_prologue_restores_non_identity_transform(self):
        import io
        from gerber_compressor.writer import OutputWriter
        state = GraphicsState()
        state.format.seen = True
        state.format.zero = "L"
        state.format.notation = "A"
        state.mirror = "X"
        state.rotation = 45.0
        state.scale = 2.0
        buf = io.BytesIO()
        w = OutputWriter(buf, state)
        w.out_rotation = 0.0  # simulate previous chunk leaving a different state
        w.state_prologue(state)
        w.flush()
        text = buf.getvalue().decode("ascii")
        self.assertIn("%LMX*%", text)
        self.assertIn("%LR45*%", text)
        self.assertIn("%LS2*%", text)

    def test_converter_2d_xy_offsets_expand_full_grid(self):
        from types import SimpleNamespace
        from gerber_compressor.converter import _iter_offsets
        rep = SimpleNamespace(
            offsets=None, x_offsets=[1.0, 2.0], y_offsets=[3.0, 4.0],
            columns=1, rows=1, v1=None, v2=None, spacing=None, size=4,
        )
        offs = list(_iter_offsets(rep))
        self.assertEqual(len(offs), 9)
        self.assertEqual(set(offs), {
            (0.0, 0.0), (1.0, 0.0), (2.0, 0.0),
            (0.0, 3.0), (0.0, 4.0), (1.0, 3.0),
            (1.0, 4.0), (2.0, 3.0), (2.0, 4.0),
        })

    def test_legacy_g12g3_and_d1d2d3_mixed_scan(self):
        state = GraphicsState()
        data = b"G02*X0Y0D01*\nG1*\nX1Y0D1*\nD3*\n"
        _scan_modal(data, 0, len(data), state)
        self.assertEqual(state.interp, 1)
        self.assertEqual(state.last_op, 3)


if __name__ == "__main__":
    unittest.main()
