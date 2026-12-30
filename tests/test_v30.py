from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from gerber_compressor.autoconfig import load_startup_config

try:
    from PyQt5.QtWidgets import QApplication
except Exception:  # pragma: no cover
    QApplication = None


_HEAD = "%FSLAX46Y46*%\n%MOMM*%\n%LPD*%\nG75*\nG01*\n"


def _small_gerber(path: Path) -> None:
    path.write_text(
        _HEAD
        + "G36*\nX0Y0D02*\nX100000Y0D01*\nX100000Y50000D01*\n"
        "X0Y50000D01*\nX0Y0D01*\nG37*\nM02*\n",
        encoding="ascii",
    )


def _run_main(argv, env_extra=None):
    import main as entry
    out = io.StringIO()
    err = io.StringIO()
    env_patch = env_extra or {}
    with mock.patch.dict(os.environ, env_patch, clear=False):
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = entry.main(argv)
    return rc, out.getvalue(), err.getvalue()


class HeadlessConfigV30Tests(unittest.TestCase):
    def test_startup_config_headless_paths_and_layer_metadata(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "drawing.gbr"
            _small_gerber(inp)
            cfg_path = d / "GerberSlim.json"
            cfg_path.write_text(json.dumps({
                "input": "drawing.gbr",
                "headless": True,
                "log_file": "logs/run.log",
                "status_file": "state/status.json",
                "result_file": "state/result.json",
                "layer_definition": {
                    "layers": [
                        {"layer_key": "10/0", "name": "RDL_Fixed",
                         "function": "线路", "reconstruct": "固定RDL",
                         "compensation_um": 1.5},
                        {"layer_key": "20/0", "name": "RDL_Move",
                         "function": "线路", "reconstruct": "运动RDL",
                         "compensation_um": -2.0},
                        {"layer_key": "11/0", "name": "Via_0",
                         "function": "过孔", "reconstruct": "固定过孔"},
                    ],
                },
                "layer_roles_summary": {
                    "fixed_rdl_layers": ["10/0"],
                    "moving_rdl_layers": ["20/0"],
                    "via_layers": ["11/0"],
                    "rdl_layers": ["10/0", "20/0"],
                    "layer_compensation": {"10/0": 1.5, "20/0": -2.0},
                },
            }, ensure_ascii=False), encoding="utf-8")
            cfg = load_startup_config(str(cfg_path))
            self.assertTrue(cfg.headless)
            self.assertTrue(cfg.no_window)
            self.assertEqual(cfg.log_file, str((d / "logs/run.log").resolve()))
            self.assertEqual(cfg.status_file, str((d / "state/status.json").resolve()))
            self.assertEqual(cfg.result_file, str((d / "state/result.json").resolve()))
            self.assertEqual(cfg.layer_display_name(10), "RDL_Fixed")
            self.assertEqual(cfg.layer_compensation_um(10), 1.5)
            self.assertEqual(cfg.layer_compensation_um(20), -2.0)
            self.assertIn("固定RDL", cfg.layer_roles(10))
            self.assertIn("过孔", cfg.layer_roles(11))
            self.assertIn("补偿", cfg.layer_tooltip(10))
            summary = cfg.metadata_summary_text()
            self.assertIn("RDL_Fixed", summary)
            self.assertIn("补偿", summary)
            self.assertEqual(
                cfg.default_layer_names([10, 11, 20]),
                {10: "RDL_Fixed", 11: "Via_0", 20: "RDL_Move"},
            )
            # Raw summary keys stay compatible with the Workbench payload.
            self.assertEqual(cfg.layer_roles_summary["fixed_rdl_layers"], ["10/0"])
            self.assertEqual(cfg.layer_roles_summary["layer_compensation"]["10/0"], 1.5)

    def test_no_window_alias_triggers_headless_flag(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "drawing.gbr"
            _small_gerber(inp)
            cfg_path = d / "GerberSlim.json"
            cfg_path.write_text(json.dumps({
                "input": "drawing.gbr",
                "no_window": "true",
            }), encoding="utf-8")
            cfg = load_startup_config(str(cfg_path))
            self.assertTrue(cfg.headless)
            self.assertTrue(cfg.no_window)


class HeadlessRunV30Tests(unittest.TestCase):
    def _write_job_config(self, d: Path, extra=None):
        inp = d / "drawing.gbr"
        _small_gerber(inp)
        cfg_path = d / "GerberSlim.json"
        payload = {
            "input": "drawing.gbr",
            "output": "out.gbr",
            "headless": True,
            "log_file": "run.log",
            "status_file": "status.json",
            "result_file": "result.json",
            "options": {
                "workers": 1,
                "chunk_size_mb": 1,
                "tolerance_um": 0.2,
                "output_format": "x1",
            },
        }
        if extra:
            payload.update(extra)
        cfg_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return inp, cfg_path

    def test_cli_no_window_config_streams_outputs_and_atomic_json(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp, cfg_path = self._write_job_config(d)
            rc, stdout, stderr = _run_main(
                ["--no-window", "--config", str(cfg_path)]
            )
            self.assertEqual(rc, 0, stderr)
            out = d / "out.gbr"
            self.assertTrue(out.is_file())
            self.assertIn("[PROGRESS]", stdout)
            self.assertRegex(stdout, r"\[PROGRESS\] \d{1,3}% \|")
            self.assertIn("[STATUS] STATUS 完成 |", stdout)
            self.assertIn(f"[OUTPUT] {out.resolve()}", stdout)
            log_text = (d / "run.log").read_text(encoding="utf-8")
            self.assertIn("[PROGRESS]", log_text)
            self.assertIn("[STATUS] STATUS 完成 |", log_text)
            self.assertIn(f"[OUTPUT] {out.resolve()}", log_text)
            status = json.loads((d / "status.json").read_text(encoding="utf-8"))
            self.assertEqual(status["state"], "completed")
            self.assertEqual(status["progress"], 100)
            self.assertIn("完成", status["message"])
            result = json.loads((d / "result.json").read_text(encoding="utf-8"))
            self.assertEqual(result, {
                "ok": True,
                "state": "completed",
                "outputs": [str(out.resolve())],
                "errors": [],
            })
            leftovers = [p.name for p in d.iterdir() if p.name.endswith(".tmp")]
            self.assertEqual(leftovers, [])

    def test_env_headless_triggers_without_cli_flags(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp, cfg_path = self._write_job_config(d)
            rc, stdout, stderr = _run_main(
                [],
                {"PLP_WF_STARTUP_CONFIG": str(cfg_path),
                 "PLP_WF_HEADLESS": "1"},
            )
            self.assertEqual(rc, 0, stderr)
            self.assertTrue((d / "out.gbr").is_file())
            self.assertIn("[STATUS] STATUS 完成", stdout)
            self.assertEqual(
                json.loads((d / "result.json").read_text(encoding="utf-8"))["ok"],
                True,
            )

    def test_config_no_window_without_cli_flag_runs_headless(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp, cfg_path = self._write_job_config(
                d, {"headless": False, "no_window": True}
            )
            rc, stdout, stderr = _run_main(
                [],
                {"PLP_WF_STARTUP_CONFIG": str(cfg_path),
                 "GERBERSLIM_HEADLESS": "1"},
            )
            self.assertEqual(rc, 0, stderr)
            self.in_log_or_stdout = "[STATUS] STATUS 完成" in (d / "run.log").read_text(
                encoding="utf-8"
            )
            self.assertTrue(self.in_log_or_stdout)

    def test_cli_module_headless_dispatch(self):
        from gerber_compressor.cli import main as cli_main
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp, cfg_path = self._write_job_config(d)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = cli_main(["--headless", "--config", str(cfg_path)])
            self.assertEqual(rc, 0)
            self.assertTrue((d / "out.gbr").is_file())
            self.assertIn("[STATUS] STATUS 完成", out.getvalue())

    def test_invalid_config_writes_failed_status_result_and_log(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            cfg_path = d / "GerberSlim.json"
            cfg_path.write_text(json.dumps({
                "headless": True,
                "log_file": "run.log",
                "status_file": "status.json",
                "result_file": "result.json",
            }), encoding="utf-8")
            rc, stdout, stderr = _run_main(
                ["--headless", "--config", str(cfg_path)]
            )
            self.assertEqual(rc, 2)
            self.assertIn("[STATUS] STATUS 失败", stdout)
            status = json.loads((d / "status.json").read_text(encoding="utf-8"))
            self.assertEqual(status["state"], "failed")
            self.assertEqual(status["progress"], 0)
            self.assertIn("input", status["message"])
            result = json.loads((d / "result.json").read_text(encoding="utf-8"))
            self.assertFalse(result["ok"])
            self.assertEqual(result["state"], "failed")
            self.assertEqual(result["outputs"], [])
            self.assertTrue(result["errors"])
            self.assertIn("[STATUS] STATUS 失败", (d / "run.log").read_text(encoding="utf-8"))

    def test_headless_never_imports_qt(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp, cfg_path = self._write_job_config(d)
            repo = Path(__file__).resolve().parent.parent
            script = (
                "import sys, main\n"
                f"rc = main.main(['--headless', '--config', {str(cfg_path)!r}])\n"
                "qt = any(m == 'PyQt5' or m.startswith('PyQt5.') for m in sys.modules)\n"
                "print('RC', rc, 'QT', qt)\n"
            )
            proc = subprocess.run(
                [sys.executable, "-c", script],
                cwd=str(repo),
                capture_output=True,
                text=True,
                timeout=180,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("RC 0 QT False", proc.stdout)
            self.assertTrue((d / "out.gbr").is_file())

    def test_gds_per_layer_uses_metadata_layer_names_when_layers_omitted(self):
        try:
            import gdstk
        except Exception:
            self.skipTest("gdstk not installed")
        from gerber_compressor.target_format import validate_target_file
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            lib = gdstk.Library("LIB", unit=1e-6, precision=1e-9)
            top = gdstk.Cell("TOP")
            top.add(gdstk.rectangle((0, 0), (100, 50), layer=10, datatype=0))
            top.add(gdstk.rectangle((0, 0), (50, 50), layer=20, datatype=0))
            lib.add(top)
            inp = d / "panel.gds"
            lib.write_gds(str(inp))
            cfg_path = d / "GerberSlim.json"
            cfg_path.write_text(json.dumps({
                "input": "panel.gds",
                "headless": True,
                "log_file": "run.log",
                "status_file": "status.json",
                "result_file": "result.json",
                "layer_definition": {"layers": [
                    {"layer_key": "10/0", "name": "RDL_Fixed",
                     "function": "线路", "reconstruct": "固定RDL",
                     "compensation_um": 1.5},
                    {"layer_key": "20/0", "name": "RDL_Move",
                     "function": "线路", "reconstruct": "运动RDL",
                     "compensation_um": -2.0},
                ]},
                "layer_roles_summary": {
                    "fixed_rdl_layers": ["10/0"],
                    "moving_rdl_layers": ["20/0"],
                    "via_layers": [],
                    "rdl_layers": ["10/0", "20/0"],
                    "layer_compensation": {"10/0": 1.5, "20/0": -2.0},
                },
                "options": {"workers": 1, "chunk_size_mb": 1},
            }, ensure_ascii=False), encoding="utf-8")
            rc, stdout, stderr = _run_main(
                ["--no-window", "--config", str(cfg_path)]
            )
            self.assertEqual(rc, 0, stderr)
            out1 = d / "RDL_Fixed.gbr"
            out2 = d / "RDL_Move.gbr"
            self.assertTrue(out1.is_file())
            self.assertTrue(out2.is_file())
            self.assertFalse((d / "RDL_Fixed_converted.gbr").exists())
            self.assertFalse((d / "RDL_Move_converted.gbr").exists())
            for p in (out1, out2):
                validate_target_file(str(p), "x1")
                self.assertNotIn("%LN", p.read_text("ascii"))
            result = json.loads((d / "result.json").read_text(encoding="utf-8"))
            self.assertEqual(
                result["outputs"],
                [str(out1.resolve()), str(out2.resolve())],
            )
            log_text = (d / "run.log").read_text(encoding="utf-8")
            self.assertIn("层名=", log_text)
            self.assertIn("补偿=", log_text)

    def test_metadata_layer_names_ignored_when_layers_explicit(self):
        try:
            import gdstk
        except Exception:
            self.skipTest("gdstk not installed")
        from gerber_compressor.target_format import validate_target_file
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            lib = gdstk.Library("LIB", unit=1e-6, precision=1e-9)
            top = gdstk.Cell("TOP")
            top.add(gdstk.rectangle((0, 0), (100, 50), layer=10, datatype=0))
            top.add(gdstk.rectangle((0, 0), (50, 50), layer=20, datatype=0))
            lib.add(top)
            inp = d / "panel.gds"
            lib.write_gds(str(inp))
            cfg_path = d / "GerberSlim.json"
            cfg_path.write_text(json.dumps({
                "input": "panel.gds",
                "output": "out.gbr",
                "layers": [10],
                "headless": True,
                "log_file": "run.log",
                "status_file": "status.json",
                "result_file": "result.json",
                "layer_definition": {"layers": [
                    {"layer_key": "10/0", "name": "ShouldNotOverride"},
                ]},
                "options": {"workers": 1, "chunk_size_mb": 1},
            }), encoding="utf-8")
            rc, stdout, stderr = _run_main(
                ["--no-window", "--config", str(cfg_path)]
            )
            self.assertEqual(rc, 0, stderr)
            out = d / "out.gbr"
            self.assertTrue(out.is_file())
            self.assertFalse((d / "ShouldNotOverride.gbr").exists())
            validate_target_file(str(out), "x1")
            text = out.read_text("ascii")
            self.assertNotIn("%LN", text)
            self.assertNotIn("ShouldNotOverride", text)


@unittest.skipIf(QApplication is None, "PyQt5 not installed")
class LayerMetadataGuiV30Tests(unittest.TestCase):
    def test_gui_displays_metadata_layer_names_and_compensation(self):
        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "panel.gds"
            inp.write_bytes(b"x")
            cfg_path = d / "GerberSlim.json"
            cfg_path.write_text(json.dumps({
                "input": "panel.gds",
                "auto_start": False,
                "output_format": "x1",
                "layer_definition": {"layers": [
                    {"layer_key": "10/0", "name": "RDL_Fixed",
                     "function": "线路", "reconstruct": "固定RDL",
                     "compensation_um": 1.5},
                    {"layer_key": "20/0", "name": "RDL_Move",
                     "function": "线路", "reconstruct": "运动RDL",
                     "compensation_um": -2.0},
                ]},
                "layer_roles_summary": {
                    "fixed_rdl_layers": ["10/0"],
                    "moving_rdl_layers": ["20/0"],
                    "via_layers": [],
                    "rdl_layers": ["10/0", "20/0"],
                    "layer_compensation": {"10/0": 1.5, "20/0": -2.0},
                },
            }, ensure_ascii=False), encoding="utf-8")
            with mock.patch.dict(
                os.environ,
                {"GERBERSLIM_LOG_PATH": str(d / "run.log")},
                clear=False,
            ):
                from gerber_compressor.ui import MainWindow
                w = MainWindow(startup_config_path=str(cfg_path))
                try:
                    w.input_edit.setText(str(inp))
                    w._layer_path = str(inp)
                    w._layer_generation = 1
                    w._on_layers_done(str(inp), 1, [(10, 5), (20, 7)])
                    e0 = w.gds_table.cellWidget(0, 3)
                    e1 = w.gds_table.cellWidget(1, 3)
                    self.assertEqual(e0.text(), "RDL_Fixed.gbr")
                    self.assertEqual(e1.text(), "RDL_Move.gbr")
                    self.assertIn("补偿：+1.5 µm", e0.toolTip())
                    self.assertIn("补偿：-2 µm", e1.toolTip())
                    self.assertIn("图层定义", w.gds_status.toolTip())
                    self.assertIn("RDL_Fixed", w.log_view.toPlainText())
                finally:
                    w._run_log.close()
                    w.close()
                    app.processEvents()


if __name__ == "__main__":
    unittest.main()
