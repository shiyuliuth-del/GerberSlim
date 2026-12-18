from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from gerber_compressor.autoconfig import load_startup_config
from gerber_compressor.converter import (
    ConversionCancelled,
    ConversionError,
    _convert_named_layers,
    convert_to_gerber,
)
from gerber_compressor.engine import CompressionEngine
from gerber_compressor.hardware import detect_hardware
from gerber_compressor.layer_spec import (
    LayerSpecError,
    normalize_layer_name,
    normalize_layer_specs,
)
from gerber_compressor.model import Options
from gerber_compressor.target_format import rewrite_gerber, validate_custom_rs274x

try:
    import gdstk
except Exception:  # pragma: no cover - optional dependency
    gdstk = None

try:
    from PyQt5.QtCore import Qt
    from PyQt5.QtWidgets import QApplication, QMessageBox
except Exception:  # pragma: no cover - optional dependency
    QApplication = None
    QMessageBox = None
    Qt = None


def _write_gds(path: Path, layer1_count: int = 5, layer2_count: int = 1,
               layer1_datatype1: bool = False,
               layer2_triangle: bool = False) -> None:
    lib = gdstk.Library("LIB", unit=1e-6, precision=1e-9)
    cell = gdstk.Cell("TOP")
    for k in range(layer1_count):
        cell.add(
            gdstk.rectangle(
                (k * 200, 0), (k * 200 + 100, 80), layer=1, datatype=0
            )
        )
    if layer1_datatype1:
        cell.add(
            gdstk.Polygon(
                [(0, 150), (40, 150), (40, 190)], layer=1, datatype=1
            )
        )
    for k in range(layer2_count):
        if layer2_triangle:
            cell.add(
                gdstk.Polygon(
                    [(k * 200, 300), (k * 200 + 60, 300),
                     (k * 200 + 30, 380)],
                    layer=2, datatype=0,
                )
            )
        else:
            cell.add(
                gdstk.rectangle(
                    (k * 200, 300), (k * 200 + 60, 400), layer=2, datatype=0
                )
            )
    lib.add(cell)
    lib.write_gds(str(path))


def _layer_sections(text: str):
    order: list[str] = []
    sections: dict[str, list[str]] = {}
    current = None
    for line in text.splitlines():
        if line.startswith("%LN") and line.endswith("*%"):
            current = line[3:-2]
            order.append(current)
            sections[current] = []
        elif current is not None and line != "M02*":
            sections[current].append(line)
    return order, sections


def _fake_layer_writer(body_extra: bytes = b"", newline: bytes = b"\r\n"):
    def fake(inp, out, **kwargs):
        layer = next(iter(kwargs.get("layers") or {1}))
        body = (
            f"G04 layer {layer}*".encode("ascii") + newline
            + b"%FSLAX46Y46*%" + newline
            + b"%MOMM*%" + newline
            + b"%LPD*%" + newline
            + b"%ADD10C,0.001*%" + newline
            + b"G54D10*" + newline
            + b"G75*" + newline
            + b"G01*" + newline
            + b"G04 GDS layer 1/0*" + newline
            + b"G36*" + newline
            + b"G01X0Y0D02*" + newline
            + b"X100Y0D01*" + newline
            + b"X100Y100D01*" + newline
            + b"X0Y100D01*" + newline
            + b"X0Y0D01*" + newline
            + b"G37*" + newline
            + body_extra
            + b"M02*" + newline
        )
        Path(out).write_bytes(body)
        return {
            "polygons": 1,
            "points": 4,
            "skipped": 0,
            "output_size": len(body),
            "top_cell": "TOP",
        }
    return fake


class LayerSpecV21Tests(unittest.TestCase):
    def test_normalize_names_strips_gbr_and_rejects_unsafe_names(self):
        self.assertEqual(normalize_layer_name("layer2.GbR"), "layer2")
        self.assertEqual(normalize_layer_name(" 板层A "), "板层A")
        for bad in (
            "", ".gbr", "bad*name", "bad%name", "bad/name", "bad\\name",
            "CON.gbr", "COM1", "bad:name", "bad?name", "bad😀name",
            "name.", "name. ", "..",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(LayerSpecError):
                    normalize_layer_name(bad)

    def test_normalize_specs_preserves_order_and_rejects_duplicates(self):
        specs = normalize_layer_specs([(9, " top.gbr "), (2, "板层2")])
        self.assertEqual(specs, ((9, "top"), (2, "板层2")))
        with self.assertRaises(LayerSpecError):
            normalize_layer_specs([(1, "A"), (2, "a")])
        with self.assertRaises(LayerSpecError):
            normalize_layer_specs([(1, "A"), (1, "B")])
        with self.assertRaises(LayerSpecError):
            normalize_layer_specs([(1, "A"), (2, "B%")])
        with self.assertRaises(ValueError):
            Options(gds_layer_names=((1, "A"), (2, "😀"))).validate()


@unittest.skipIf(gdstk is None, "gdstk not installed")
class MultiLayerConverterV21Tests(unittest.TestCase):
    def test_convert_named_layers_pools_datatypes_and_writes_gbk_sections(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "two.gds"
            out = d / "combined.gbr"
            _write_gds(inp, layer1_count=2, layer2_count=1, layer1_datatype1=True)
            info = convert_to_gerber(
                str(inp), str(out),
                layer_names=[(1, "板层一.gbr"), (2, "Layer2")],
            )
            self.assertEqual(
                [entry["name"] for entry in info["layers"]],
                ["板层一", "Layer2"],
            )
            data = out.read_bytes()
            glass_gbk = "板层一".encode("gbk")
            self.assertIn(b"%LN" + glass_gbk + b"*%\n%LPD*%\n", data)
            text = data.decode("gbk")
            self.assertEqual(text.count("M02*"), 1)
            first, second = text.split("%LNLayer2*%", 1)
            self.assertGreaterEqual(first.count("G36*"), 3)
            self.assertIn("G04 GDS layer 1/0*", first)
            self.assertIn("G04 GDS layer 1/1*", first)
            self.assertEqual(second.count("G36*"), 1)
            self.assertIn("%LPD*%", second)
            self.assertNotIn("%FSLAX", second)

    def test_combined_engine_validates_layer_order_and_mixed_regions_flashes(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "mixed.gds"
            out = d / "mixed.gbr"
            _write_gds(inp, layer1_count=5, layer2_count=1,
                       layer2_triangle=True)
            opts = Options(
                workers=2, chunk_size_mb=1, tolerance_um=0.5,
                output_format="custom", gds_layers="2,1",
                gds_layer_names=((2, "LayerB"), (1, "板层A")),
            )
            result = CompressionEngine(
                str(inp), str(out), opts, detect_hardware()
            ).run()
            validate_custom_rs274x(str(out))
            self.assertEqual(result.warnings, [])
            text = out.read_bytes().decode("gbk")
            order, sections = _layer_sections(text)
            self.assertEqual(
                order, ["LayerB", "板层A", "玻璃MARK"]
            )
            layer_b = "\n".join(sections["LayerB"])
            layer_a = "\n".join(sections["板层A"])
            self.assertIn("G36*", layer_b)
            self.assertNotIn("G36*", layer_a)
            self.assertGreater(layer_a.count("D03*"), 0)

    def test_explicit_glass_mark_layer_keeps_geometry_without_duplicate(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "glass.gds"
            out = d / "glass.gbr"
            _write_gds(inp, layer1_count=3, layer2_count=1)
            opts = Options(
                workers=1, chunk_size_mb=1, tolerance_um=0.5,
                output_format="custom", gds_layers="1,2",
                gds_layer_names=((1, "玻璃MARK"), (2, "Other")),
            )
            CompressionEngine(str(inp), str(out), opts, detect_hardware()).run()
            validate_custom_rs274x(str(out))
            text = out.read_bytes().decode("gbk")
            self.assertEqual(text.count("%LN玻璃MARK*%"), 1)
            order, sections = _layer_sections(text)
            self.assertEqual(order, ["玻璃MARK", "Other"])
            self.assertTrue(sections["玻璃MARK"])
            self.assertTrue(sections["Other"])

    def test_engine_rejects_non_custom_multilayer_and_invalid_specs(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "x.gds"
            out = d / "x.gbr"
            _write_gds(inp)
            opts = Options(
                workers=1, chunk_size_mb=1, output_format="x2",
                gds_layer_names=((1, "A"), (2, "B")),
            )
            with self.assertRaises(ValueError) as ctx:
                CompressionEngine(str(inp), str(out), opts, detect_hardware()).run()
            self.assertIn("多层 Gerber", str(ctx.exception))
            self.assertFalse(out.exists())
            with self.assertRaises(ConversionError):
                convert_to_gerber(
                    str(inp), str(d / "dup.gbr"),
                    layer_names=[(1, "Same"), (2, "same")],
                )

    def test_crlf_intermediates_and_cancel_cleanup_preserve_output(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            out = d / "combined.gbr"
            with mock.patch(
                "gerber_compressor.converter.convert_to_gerber",
                side_effect=_fake_layer_writer(),
            ):
                info = _convert_named_layers(
                    str(d / "fake.gds"), str(out),
                    [(1, "LayerA"), (2, "LayerB")],
                )
            self.assertEqual(info["polygons"], 2)
            data = out.read_bytes()
            self.assertEqual(data.count(b"%LN"), 2)
            self.assertEqual(data.count(b"G36*"), 2)
            self.assertEqual(data.count(b"M02*"), 1)
            rewritten = d / "rewritten.gbr"
            rewrite_gerber(str(out), str(rewritten), "custom", tolerance_um=0.5)
            validate_custom_rs274x(str(rewritten))
            self.assertEqual(
                sorted(p.name for p in d.iterdir()),
                ["combined.gbr", "rewritten.gbr"],
            )

            # Cancel after the first 4 MiB chunk has been copied: existing
            # output must survive and every temporary file must be removed.
            existing = d / "existing.gbr"
            existing.write_bytes(b"KEEP_ME")
            big_extra = b"G04 " + (b"X" * (4 << 20)) + b"\r\n"

            class CancelAfter:
                def __init__(self, limit):
                    self.limit = limit
                    self.calls = 0

                def is_set(self):
                    self.calls += 1
                    return self.calls >= self.limit

            with mock.patch(
                "gerber_compressor.converter.convert_to_gerber",
                side_effect=_fake_layer_writer(big_extra),
            ):
                with self.assertRaises(ConversionCancelled):
                    _convert_named_layers(
                        str(d / "fake.gds"), str(existing),
                        [(1, "LayerA")], cancel_event=CancelAfter(5),
                    )
            self.assertEqual(existing.read_bytes(), b"KEEP_ME")
            leftovers = [
                p.name for p in d.iterdir()
                if p.name.endswith((".tmp", ".combined.tmp"))
                or ".layer" in p.name
            ]
            self.assertEqual(leftovers, [])

    def test_empty_layer_selection_preserves_existing_output(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "one.gds"
            out = d / "out.gbr"
            _write_gds(inp, layer1_count=1, layer2_count=0)
            out.write_bytes(b"PREVIOUS_OUTPUT")
            with self.assertRaises(ConversionError):
                convert_to_gerber(str(inp), str(out), layers={99})
            self.assertEqual(out.read_bytes(), b"PREVIOUS_OUTPUT")
            with self.assertRaises(ConversionError):
                convert_to_gerber(
                    str(inp), str(out), layer_names=[(99, "Empty")]
                )
            self.assertEqual(out.read_bytes(), b"PREVIOUS_OUTPUT")
            self.assertEqual(
                sorted(p.name for p in d.iterdir()),
                ["one.gds", "out.gbr"],
            )


class AutoConfigMultiLayerV21Tests(unittest.TestCase):
    def test_multi_layer_parser_default_and_aliases(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "drawing.gbr"
            inp.write_text(
                "%FSLAX46Y46*%\n%MOMM*%\n%LPD*%\nG75*\nG01*\nM02*\n",
                encoding="ascii",
            )
            cfg_path = d / "GerberSlim.json"
            cfg_path.write_text(
                json.dumps({"input": "drawing.gbr"}), encoding="utf-8"
            )
            self.assertTrue(load_startup_config(str(cfg_path)).multi_layer)
            cfg_path.write_text(
                json.dumps({"input": "drawing.gbr", "multi_layer": False}),
                encoding="utf-8",
            )
            self.assertFalse(load_startup_config(str(cfg_path)).multi_layer)
            cfg_path.write_text(
                json.dumps({"input": "drawing.gbr", "多层Gerber": "关"}),
                encoding="utf-8",
            )
            self.assertFalse(load_startup_config(str(cfg_path)).multi_layer)


@unittest.skipIf(QApplication is None, "PyQt5 not available")
class UIMultiLayerV21Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _make_window(self, d: Path, inp: Path):
        from gerber_compressor.ui import MainWindow

        w = MainWindow()
        w.input_edit.setText(str(inp))
        w._layer_path = str(inp)
        w._layer_generation = 7
        return w

    def test_checkbox_default_names_and_job_modes(self):
        from gerber_compressor.ui import MainWindow

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "design.gds"
            inp.write_bytes(b"x")
            w = MainWindow()
            try:
                self.assertEqual(w.chk_multi_layer.text(), "多层Gerber")
                self.assertTrue(w.chk_multi_layer.isChecked())
                panel_layout = w.gds_panel.layout()
                self.assertLess(
                    panel_layout.indexOf(w.chk_multi_layer),
                    panel_layout.indexOf(w.gds_table),
                )
                w.input_edit.setText(str(inp))
                w._layer_path = str(inp)
                w._layer_generation = 7
                w._on_layers_done(str(inp), 7, [(2, 5), (7, 9)])
                e0 = w.gds_table.cellWidget(0, 3)
                e1 = w.gds_table.cellWidget(1, 3)
                self.assertEqual(e0.text(), "design_L2")
                self.assertEqual(e1.text(), "design_L7")
                self.assertEqual(
                    w.output_edit.text(), str(inp.parent / "design_compressed.gbr")
                )
                jobs = w._collect_gds_jobs(Options(), str(inp))
                self.assertEqual(len(jobs), 1)
                self.assertEqual(jobs[0][1], str(inp.parent / "design_compressed.gbr"))
                self.assertEqual(
                    jobs[0][2].gds_layer_names,
                    ((2, "design_L2"), (7, "design_L7")),
                )

                # EditingFinished strips .gbr from the displayed table cell;
                # selecting one layer switches the default output filename.
                e0.setText("MY_NAME.gbr")
                e0.editingFinished.emit()
                self.assertEqual(e0.text(), "MY_NAME")
                w.gds_table.item(1, 0).setCheckState(Qt.Unchecked)
                self.assertEqual(
                    w.output_edit.text(), str(inp.parent / "MY_NAME.gbr")
                )
                jobs = w._collect_gds_jobs(Options(), str(inp))
                self.assertEqual(jobs[0][1], str(inp.parent / "MY_NAME.gbr"))
                self.assertEqual(
                    jobs[0][2].gds_layer_names, ((2, "MY_NAME"),)
                )
                self.assertIsNone(jobs[0][3])

                # User-entered output paths survive multi-layer toggles.
                custom_out = inp.parent / "custom_out.gbr"
                w.output_edit.setText(str(custom_out))
                w.chk_multi_layer.setChecked(False)
                self.assertTrue(w.output_edit.isHidden())
                w.chk_multi_layer.setChecked(True)
                self.assertEqual(w.output_edit.text(), str(custom_out))
                self.assertFalse(w.output_edit.isHidden())
                w.gds_table.item(1, 0).setCheckState(Qt.Checked)
                with mock.patch.object(QMessageBox, "warning") as warn:
                    self.assertIsNone(
                        w._collect_gds_jobs(Options(output_format="x2"), str(inp))
                    )
                    self.assertTrue(warn.called)

                # Toggle unchecked: one independent output per layer.
                w.chk_multi_layer.setChecked(False)
                jobs = w._collect_gds_jobs(Options(), str(inp))
                self.assertEqual(
                    [(job[1], job[3]) for job in jobs],
                    [
                        (str(inp.parent / "MY_NAME.gbr"), 2),
                        (str(inp.parent / "design_L7.gbr"), 7),
                    ],
                )

                # Duplicate names (case-insensitive) and invalid names reject.
                w.chk_multi_layer.setChecked(True)
                e1.setText("my_name.gbr")
                with mock.patch.object(QMessageBox, "critical") as crit:
                    self.assertIsNone(w._collect_gds_jobs(Options(), str(inp)))
                    self.assertTrue(crit.called)
                e1.setText("bad%name")
                with mock.patch.object(QMessageBox, "warning") as warn:
                    self.assertIsNone(w._collect_gds_jobs(Options(), str(inp)))
                    self.assertTrue(warn.called)
                e1.setText("bad😀")
                with mock.patch.object(QMessageBox, "warning") as warn:
                    self.assertIsNone(w._collect_gds_jobs(Options(), str(inp)))
                    self.assertTrue(warn.called)
                e1.setText("design_L7")
                jobs = w._collect_gds_jobs(Options(), str(inp))
                self.assertEqual(
                    jobs[0][2].gds_layer_names,
                    ((2, "MY_NAME"), (7, "design_L7")),
                )
            finally:
                w.close()
                self.app.processEvents()

    def test_auto_builder_combined_single_and_legacy_modes(self):
        from gerber_compressor.ui import MainWindow

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "tiny.gds"
            inp.write_bytes(b"x")
            w = self._make_window(d, inp)
            try:
                w._on_layers_done(str(inp), 7, [(1, 2), (2, 3)])
                cfg_path = d / "GerberSlim.json"

                def load(extra):
                    base = {
                        "input": "tiny.gds",
                        "auto_start": False,
                        "output_format": "custom",
                    }
                    base.update(extra)
                    cfg_path.write_text(json.dumps(base), encoding="utf-8")
                    return load_startup_config(str(cfg_path))

                cfg = load({
                    "layers": [2, 1],
                    "layer_outputs": {"1": "alpha.gbr", "2": "beta.gbr"},
                })
                jobs = w._build_auto_gds_jobs(cfg, cfg.options, str(inp))
                self.assertIsNotNone(jobs)
                self.assertEqual(
                    jobs[0][1], str(inp.parent / "tiny_compressed.gbr")
                )
                self.assertEqual(
                    jobs[0][2].gds_layer_names,
                    ((2, "beta"), (1, "alpha")),
                )
                self.assertIsNone(jobs[0][3])

                cfg = load({"layers": [2]})
                jobs = w._build_auto_gds_jobs(cfg, cfg.options, str(inp))
                self.assertEqual(jobs[0][1], str(inp.parent / "tiny_L2.gbr"))
                self.assertEqual(
                    jobs[0][2].gds_layer_names, ((2, "tiny_L2"),)
                )

                cfg = load({
                    "layers": [2],
                    "layer_outputs": {"2": "sub/out_file.gbr"},
                })
                jobs = w._build_auto_gds_jobs(cfg, cfg.options, str(inp))
                self.assertEqual(
                    jobs[0][1], str(inp.parent / "sub" / "out_file.gbr")
                )
                self.assertEqual(
                    jobs[0][2].gds_layer_names, ((2, "out_file"),)
                )

                cfg = load({
                    "layers": [1, 2], "multi_layer": False,
                })
                jobs = w._build_auto_gds_jobs(cfg, cfg.options, str(inp))
                self.assertEqual(
                    [(job[1], job[3]) for job in jobs],
                    [
                        (str(inp.parent / "tiny_L1.gbr"), 1),
                        (str(inp.parent / "tiny_L2.gbr"), 2),
                    ],
                )

                cfg = load({
                    "layers": [1, 2], "output_format": "x2",
                })
                self.assertIsNone(
                    w._build_auto_gds_jobs(cfg, cfg.options, str(inp))
                )
            finally:
                w.close()
                self.app.processEvents()

    def test_auto_start_gds_combined_and_table_display(self):
        from gerber_compressor.ui import MainWindow

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "tiny.gds"
            _write_gds(inp, layer1_count=2, layer2_count=2)
            cfg_path = d / "GerberSlim.json"
            cfg_path.write_text(json.dumps({
                "input": "tiny.gds",
                "layers": [2, 1],
                "layer_outputs": {"1": "alpha.gbr", "2": "beta.gbr"},
                "output_format": "custom",
                "workers": 1,
                "chunk_size_mb": 1,
                "auto_start": True,
                "overwrite": True,
            }), encoding="utf-8")
            w = MainWindow(startup_config_path=str(cfg_path))
            try:
                target = d / "tiny_compressed.gbr"
                deadline = time.monotonic() + 30.0
                while time.monotonic() < deadline:
                    self.app.processEvents()
                    if (target.exists() and w.thread is None
                            and w._auto_started
                            and w.engine_label.text().startswith("完成")):
                        break
                    time.sleep(0.02)
                self.assertTrue(w._auto_started)
                self.assertTrue(target.exists(), "auto combined output missing")
                validate_custom_rs274x(str(target))
                text = target.read_bytes().decode("gbk")
                order, _ = _layer_sections(text)
                self.assertEqual(order, ["beta", "alpha", "玻璃MARK"])
                self.assertFalse((d / "alpha.gbr").exists())
                self.assertFalse((d / "beta.gbr").exists())
                self.assertEqual(w.output_edit.text(), str(target))
                cells = {
                    int(w.gds_table.item(r, 1).text()):
                    w.gds_table.cellWidget(r, 3).text()
                    for r in range(w.gds_table.rowCount())
                }
                self.assertEqual(cells, {1: "alpha", 2: "beta"})
            finally:
                if w.thread is not None and w.thread.isRunning():
                    w.thread.cancel()
                    w.thread.wait(3000)
                w.close()
                self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
