from __future__ import annotations

import math
import re
import tempfile
import unittest
from pathlib import Path

import numpy as np

from gerber_compressor.converter import ConversionError, convert_to_gerber

try:
    import gdstk
except Exception:  # pragma: no cover - optional dependency
    gdstk = None


def _canon(poly):
    variants = []
    for seq in (poly, list(reversed(poly))):
        for k in range(len(seq)):
            variants.append(tuple(map(tuple, seq[k:] + seq[:k])))
    return min(variants)


def _parse_regions(path: Path):
    regions = []
    cur = []
    for line in path.read_text("ascii").splitlines():
        if line.startswith("G36"):
            cur = []
        elif line.startswith("G37"):
            if len(cur) > 1 and cur[0] == cur[-1]:
                cur = cur[:-1]
            regions.append(cur)
        else:
            m = re.match(r"(?:X(-?\d+))?(?:Y(-?\d+))?D0[12]\*", line)
            if m:
                cur.append([int(m.group(1) or 0), int(m.group(2) or 0)])
    return regions


@unittest.skipIf(gdstk is None, "gdstk is not installed")
class ConverterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="gerberslim-gds-")
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_nested_references_match_gdstk_flatten(self):
        child = gdstk.Cell("CHILD")
        child.add(gdstk.rectangle((0, 0), (2, 2)))
        rep = gdstk.rectangle((5, 0), (6, 1))
        rep.repetition = gdstk.Repetition(columns=2, rows=1, spacing=(3, 0))
        child.add(rep)
        mid = gdstk.Cell("MID")
        mid.add(gdstk.Reference(
            child, origin=(10, 0), rotation=math.pi / 2,
            magnification=2, x_reflection=True,
        ))
        top = gdstk.Cell("TOP")
        top.add(gdstk.Reference(
            mid, origin=(100, 50), rotation=math.pi,
            columns=2, rows=2, spacing=(20, 30),
        ))
        lib = gdstk.Library("LIB", unit=1e-6, precision=1e-9)
        lib.add(child, mid, top)
        gds = self.dir / "nested.gds"
        gbr = self.dir / "nested.gbr"
        lib.write_gds(str(gds))

        convert_to_gerber(str(gds), str(gbr))

        lib2 = gdstk.read_gds(str(gds))
        top2 = next(c for c in lib2.top_level() if not c.name.startswith("$$$"))
        top2.flatten()
        expected = sorted(
            _canon(np.rint(p.points * 1000).astype(np.int64).tolist())
            for p in top2.polygons
        )
        got = sorted(_canon(p) for p in _parse_regions(gbr))
        self.assertEqual(expected, got)

    def test_gds_path_is_stroked_to_region(self):
        cell = gdstk.Cell("TOP")
        cell.add(gdstk.FlexPath([(0, 0), (10, 0), (10, 10)], 1))
        lib = gdstk.Library("LIB", unit=1e-6, precision=1e-9)
        lib.add(cell)
        gds = self.dir / "path.gds"
        gbr = self.dir / "path.gbr"
        lib.write_gds(str(gds))
        stats = convert_to_gerber(str(gds), str(gbr))
        self.assertGreater(stats["polygons"], 0)

    def test_oasis_input_is_converted(self):
        cell = gdstk.Cell("TOP")
        cell.add(gdstk.rectangle((0, 0), (4, 4)))
        lib = gdstk.Library("LIB", unit=1e-6, precision=1e-9)
        lib.add(cell)
        oas = self.dir / "simple.oas"
        gbr = self.dir / "simple.gbr"
        lib.write_oas(str(oas))
        stats = convert_to_gerber(str(oas), str(gbr))
        self.assertEqual(stats["polygons"], 1)
        self.assertIn("G36*", gbr.read_text("ascii"))

    def test_empty_layer_filter_raises(self):
        cell = gdstk.Cell("TOP")
        cell.add(gdstk.rectangle((0, 0), (4, 4)))
        lib = gdstk.Library("LIB", unit=1e-6, precision=1e-9)
        lib.add(cell)
        gds = self.dir / "one_layer.gds"
        gbr = self.dir / "missing_layer.gbr"
        lib.write_gds(str(gds))
        with self.assertRaises(ConversionError):
            convert_to_gerber(str(gds), str(gbr), layers={99})
        self.assertFalse(gbr.exists())

    def test_multiple_top_cells_on_same_layer_are_all_converted(self):
        child = gdstk.Cell("CHILD")
        child.add(gdstk.rectangle((0, 0), (1, 1), layer=1))
        top1 = gdstk.Cell("TOP1")
        top1.add(gdstk.Reference(child))
        top1.add(gdstk.Reference(child, origin=(10, 0), magnification=2))
        top2 = gdstk.Cell("TOP2")
        top2.add(gdstk.rectangle((0, 0), (2, 3), layer=1))
        lib = gdstk.Library("LIB", unit=1e-6, precision=1e-9)
        lib.add(child, top1, top2)
        gds = self.dir / "multi_top.gds"
        gbr = self.dir / "multi_top.gbr"
        lib.write_gds(str(gds))

        info = convert_to_gerber(str(gds), str(gbr))
        self.assertEqual(info["polygons"], 3)
        self.assertEqual(gbr.read_text("ascii").count("G36*"), 3)

    def test_multi_layer_gds_is_rejected_for_single_drawing(self):
        cell = gdstk.Cell("TOP")
        cell.add(gdstk.rectangle((0, 0), (1, 1), layer=1))
        cell.add(gdstk.rectangle((2, 0), (3, 1), layer=2))
        lib = gdstk.Library("LIB", unit=1e-6, precision=1e-9)
        lib.add(cell)
        gds = self.dir / "two_layers.gds"
        gbr = self.dir / "two_layers.gbr"
        lib.write_gds(str(gds))

        with self.assertRaises(ConversionError):
            convert_to_gerber(str(gds), str(gbr))
        self.assertFalse(gbr.exists())
        with self.assertRaises(ConversionError):
            convert_to_gerber(str(gds), str(gbr), layers={1, 2})
        self.assertFalse(gbr.exists())
        # Selecting a single layer succeeds.
        info = convert_to_gerber(str(gds), str(gbr), layers={2})
        self.assertEqual(info["polygons"], 1)
        self.assertTrue(gbr.exists())

    def test_conversion_cancel_removes_partial_temp_file(self):
        from gerber_compressor.converter import ConversionCancelled

        cell = gdstk.Cell("BIG")
        for i in range(20000):
            cell.add(gdstk.rectangle((i, 0), (i + 0.5, 0.5), layer=3))
        lib = gdstk.Library("LIB", unit=1e-6, precision=1e-9)
        lib.add(cell)
        gds = self.dir / "cancel.gds"
        gbr = self.dir / "cancel.gbr"
        lib.write_gds(str(gds))

        flag = [False]

        def progress(event):
            if event.get("polygons", 0) >= 16384:
                flag[0] = True

        class CancelEvent:
            def is_set(self):
                return flag[0]

        with self.assertRaises(ConversionCancelled):
            convert_to_gerber(
                str(gds), str(gbr), progress_cb=progress, cancel_event=CancelEvent()
            )
        self.assertFalse(gbr.exists())
        self.assertFalse(Path(str(gbr) + ".tmp").exists())

    def test_engine_converts_gds_without_keeping_precompression_file(self):
        from gerber_compressor.engine import CompressionEngine
        from gerber_compressor.hardware import detect_hardware
        from gerber_compressor.model import Options
        from gerber_compressor.target_format import validate_target_file

        cell = gdstk.Cell("TOP")
        for i in range(4):
            cell.add(gdstk.rectangle((i * 5000, 0), (i * 5000 + 3000, 3000)))
        lib = gdstk.Library("LIB", unit=1e-6, precision=1e-9)
        lib.add(cell)
        gds = self.dir / "auto.gds"
        lib.write_gds(str(gds))

        out = self.dir / "auto_compressed.gbr"
        result = CompressionEngine(
            str(gds), str(out),
            Options(workers=2, chunk_size_mb=1, tolerance_um=0.2),
            detect_hardware(),
        ).run()

        self.assertTrue(out.exists())
        self.assertEqual(result.converted_path, "")
        self.assertEqual(result.source_path, str(gds.absolute()))
        self.assertGreater(result.source_size, 0)
        self.assertEqual(
            sorted(p.name for p in self.dir.iterdir()),
            ["auto.gds", "auto_compressed.gbr"],
        )
        validate_target_file(str(out), "x1")

    def test_transient_memory_error_during_read_retries_and_succeeds(self):
        from unittest import mock
        import gerber_compressor.converter as conv

        cell = gdstk.Cell("TOP")
        cell.add(gdstk.rectangle((0, 0), (4, 4)))
        lib = gdstk.Library("LIB", unit=1e-6, precision=1e-9)
        lib.add(cell)
        gds = self.dir / "memretry.gds"
        gbr = self.dir / "memretry.gbr"
        lib.write_gds(str(gds))
        original = gdstk.read_gds
        calls = [0]

        def flaky_read(path, *args, **kwargs):
            calls[0] += 1
            if calls[0] == 1:
                raise MemoryError("simulated transient read pressure")
            return original(path, *args, **kwargs)

        conv.clear_library_cache()
        with mock.patch("gdstk.read_gds", flaky_read):
            info = convert_to_gerber(str(gds), str(gbr))
        self.assertEqual(info["polygons"], 1)
        self.assertGreaterEqual(calls[0], 2)
        self.assertTrue(gbr.exists())
        conv.clear_library_cache()

    def test_engine_retries_transient_conversion_memory_error(self):
        from unittest import mock
        import gerber_compressor.converter as conv
        from gerber_compressor.engine import CompressionEngine
        from gerber_compressor.hardware import detect_hardware
        from gerber_compressor.model import Options

        cell = gdstk.Cell("TOP")
        cell.add(gdstk.rectangle((0, 0), (4, 4)))
        lib = gdstk.Library("LIB", unit=1e-6, precision=1e-9)
        lib.add(cell)
        gds = self.dir / "engine_mem.gds"
        out = self.dir / "engine_mem.gbr"
        lib.write_gds(str(gds))
        original = conv.convert_to_gerber
        calls = [0]

        def flaky(*args, **kwargs):
            calls[0] += 1
            if calls[0] == 1:
                raise MemoryError("simulated conversion pressure with free RAM")
            return original(*args, **kwargs)

        logs = []
        conv.clear_library_cache()
        with mock.patch.object(conv, "convert_to_gerber", flaky):
            result = CompressionEngine(
                str(gds), str(out),
                Options(workers=1, chunk_size_mb=1, tolerance_um=0.5),
                detect_hardware(), log_cb=logs.append,
            ).run()
        self.assertEqual(calls[0], 2)
        self.assertTrue(out.exists())
        self.assertEqual(result.converted_path, "")
        self.assertTrue(any("转换阶段资源不足" in line for line in logs))
        conv.clear_library_cache()

    def test_clear_cache_does_not_block_during_decode_and_cancel_stops_scan(self):
        import threading
        import time
        from unittest import mock
        import gerber_compressor.converter as conv
        from gerber_compressor.converter import ConversionCancelled

        cell = gdstk.Cell("TOP")
        cell.add(gdstk.rectangle((0, 0), (1, 1)))
        lib = gdstk.Library("LIB", unit=1e-6, precision=1e-9)
        lib.add(cell)
        gds = self.dir / "slow.gds"
        lib.write_gds(str(gds))
        original_read = gdstk.read_gds
        gate = threading.Event()
        started = threading.Event()

        def slow_read(path, *args, **kwargs):
            started.set()
            gate.wait(5)
            return original_read(path, *args, **kwargs)

        with mock.patch("gdstk.read_gds", slow_read):
            conv.clear_library_cache()
            out = []
            errors = []
            cancel = threading.Event()

            def scan():
                try:
                    out.append(conv.list_layers(str(gds), cancel_event=cancel))
                except BaseException as exc:
                    errors.append(exc)

            t = threading.Thread(target=scan)
            t.start()
            self.assertTrue(started.wait(2))
            begin = time.monotonic()
            conv.clear_library_cache(blocking=True)
            self.assertLess(time.monotonic() - begin, 0.5)
            cancel.set()
            gate.set()
            t.join(5)
            self.assertFalse(t.is_alive())
        conv.clear_library_cache()
        self.assertEqual(out, [])
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], ConversionCancelled)


if __name__ == "__main__":
    unittest.main()
