from __future__ import annotations

import json
import multiprocessing as mp
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from gerber_compressor.autoconfig import load_startup_config
from gerber_compressor.engine import _make_executor
from gerber_compressor.hardware import (
    detect_hardware,
    effective_options,
    env_memory_limit_gb,
    env_worker_limit,
    startup_json_quotas,
)
from gerber_compressor.model import Options
from gerber_compressor.platform_utils import (
    BLAS_THREAD_ENV_VARS,
    prepare_multiprocessing_env,
)

try:
    from PyQt5.QtCore import QSettings
    from PyQt5.QtWidgets import QApplication
except Exception:  # pragma: no cover
    QApplication = None
    QSettings = None


def _inspect_worker_env() -> dict[str, str | None]:
    """Top-level picklable worker probe for spawn ProcessPoolExecutor."""
    keys = ("PYINSTALLER_RESET_ENVIRONMENT",) + BLAS_THREAD_ENV_VARS
    return {k: os.environ.get(k) for k in keys}


class PyInstallerAndBlasWorkerTests(unittest.TestCase):
    def test_prepare_multiprocessing_env_and_entrypoints_pop_pyinstaller_reset(self):
        with mock.patch.dict(
            os.environ,
            {"PYINSTALLER_RESET_ENVIRONMENT": "1"},
            clear=False,
        ):
            prepare_multiprocessing_env(force_single_thread=False)
            self.assertNotIn("PYINSTALLER_RESET_ENVIRONMENT", os.environ)
            for var in BLAS_THREAD_ENV_VARS:
                self.assertIn(var, os.environ)

        # Verify main.main() clears PYINSTALLER_RESET_ENVIRONMENT right after freeze_support.
        import main as entry
        with mock.patch.dict(
            os.environ,
            {"PYINSTALLER_RESET_ENVIRONMENT": "1"},
            clear=False,
        ):
            rc = entry.main(["--version"])
            self.assertEqual(rc, 0)
            self.assertNotIn("PYINSTALLER_RESET_ENVIRONMENT", os.environ)

    def test_make_executor_clears_pyinstaller_reset_and_caps_worker_blas_threads(self):
        polluted = {"PYINSTALLER_RESET_ENVIRONMENT": "1"}
        for var in BLAS_THREAD_ENV_VARS:
            polluted[var] = "16"

        ctx = mp.get_context("spawn")
        cancel_raw = ctx.RawValue("B", 0)
        pause_raw = ctx.RawValue("B", 0)
        with mock.patch.dict(os.environ, polluted, clear=False):
            executor = _make_executor(1, ctx, cancel_raw, pause_raw)
            try:
                # Immediately cleared in parent before spawning workers.
                self.assertNotIn("PYINSTALLER_RESET_ENVIRONMENT", os.environ)
                for var in BLAS_THREAD_ENV_VARS:
                    self.assertEqual(os.environ.get(var), "1")
                # Verified inside the real spawned worker process.
                worker_env = executor.submit(_inspect_worker_env).result(timeout=30)
            finally:
                executor.shutdown(wait=True)

        self.assertIsNone(worker_env["PYINSTALLER_RESET_ENVIRONMENT"])
        for var in BLAS_THREAD_ENV_VARS:
            self.assertEqual(worker_env[var], "1", f"worker {var} was not capped to 1")


class WorkbenchQuotaTests(unittest.TestCase):
    def _clean_quota_env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = dict(os.environ)
        for key in (
            "PLP_WF_WORKERS",
            "PLP_WF_MEMORY_LIMIT_GB",
            "PLP_WF_MEMORY_LIMIT_MB",
            "PLP_WF_STARTUP_CONFIG",
            "GERBERSLIM_CONFIG_PATH",
        ):
            env.pop(key, None)
        if extra:
            env.update(extra)
        return env

    def test_detect_hardware_and_effective_options_enforce_env_hard_caps(self):
        fake_vm = SimpleNamespace(total=64 * (1024 ** 3), available=48 * (1024 ** 3))
        fake_proc = SimpleNamespace(cpu_affinity=lambda: list(range(32)))

        with mock.patch("os.cpu_count", return_value=32), \
             mock.patch("gerber_compressor.hardware.psutil.cpu_count", return_value=16), \
             mock.patch("gerber_compressor.hardware.psutil.Process", return_value=fake_proc), \
             mock.patch("gerber_compressor.hardware.psutil.virtual_memory", return_value=fake_vm):
            with mock.patch.dict(os.environ, self._clean_quota_env(), clear=True):
                unbounded = detect_hardware()
                self.assertGreater(unbounded.workers, 4)
                self.assertGreater(unbounded.memory_budget_gb, 10.0)
                self.assertIsNone(unbounded.worker_limit)
                self.assertIsNone(unbounded.memory_limit_cap_gb)

            with mock.patch.dict(
                os.environ,
                self._clean_quota_env({
                    "PLP_WF_WORKERS": "2",
                    "PLP_WF_MEMORY_LIMIT_GB": "1.5",
                }),
                clear=True,
            ):
                self.assertEqual(env_worker_limit(), 2)
                self.assertAlmostEqual(env_memory_limit_gb(), 1.5)
                hw = detect_hardware()
                self.assertEqual(hw.worker_limit, 2)
                self.assertAlmostEqual(hw.memory_limit_cap_gb, 1.5)
                self.assertLessEqual(hw.workers, 2)
                self.assertLessEqual(hw.memory_budget_gb, 1.5)

                # Explicit larger requests in Options are still hard-capped.
                opts, _ = effective_options(
                    Options(workers=16, memory_limit_gb=32.0), hw
                )
                self.assertEqual(opts.workers, 2)
                self.assertLessEqual(opts.memory_limit_gb, 1.5)

            # Small memory cap (< 0.35 GB) must never be bumped above the cap.
            with mock.patch.dict(
                os.environ,
                self._clean_quota_env({"PLP_WF_MEMORY_LIMIT_GB": "0.25"}),
                clear=True,
            ):
                hw_small = detect_hardware()
                self.assertLessEqual(hw_small.memory_budget_gb, 0.25)
                self.assertEqual(hw_small.workers, 1)
                opts_small, _ = effective_options(Options(workers=0, memory_limit_gb=0.0), hw_small)
                self.assertLessEqual(opts_small.memory_limit_gb, 0.25)
                self.assertEqual(opts_small.workers, 1)

    def test_startup_json_workers_and_memory_mb_act_as_hard_caps(self):
        fake_vm = SimpleNamespace(total=64 * (1024 ** 3), available=48 * (1024 ** 3))
        fake_proc = SimpleNamespace(cpu_affinity=lambda: list(range(32)))

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            drawing = d / "a.gbr"
            drawing.write_text("%FSLAX46Y46*%\n%MOMM*%\nM02*\n", encoding="ascii")
            cfg_path = d / "GerberSlim.json"
            cfg_path.write_text(json.dumps({
                "input": "a.gbr",
                "workers": 3,
                "memory_mb": 1536,
            }), encoding="utf-8")

            with mock.patch("os.cpu_count", return_value=32), \
                 mock.patch("gerber_compressor.hardware.psutil.cpu_count", return_value=16), \
                 mock.patch("gerber_compressor.hardware.psutil.Process", return_value=fake_proc), \
                 mock.patch("gerber_compressor.hardware.psutil.virtual_memory", return_value=fake_vm):
                with mock.patch.dict(
                    os.environ,
                    self._clean_quota_env({"PLP_WF_STARTUP_CONFIG": str(cfg_path)}),
                    clear=True,
                ):
                    cfg = load_startup_config(str(cfg_path))
                    self.assertEqual(cfg.options.workers, 3)
                    self.assertAlmostEqual(cfg.options.memory_limit_gb, 1.5)

                    w_cap, m_cap = startup_json_quotas()
                    self.assertEqual(w_cap, 3)
                    self.assertAlmostEqual(m_cap, 1.5)

                    hw = detect_hardware()
                    self.assertEqual(hw.worker_limit, 3)
                    self.assertAlmostEqual(hw.memory_limit_cap_gb, 1.5)
                    self.assertLessEqual(hw.workers, 3)
                    self.assertLessEqual(hw.memory_budget_gb, 1.5)

                    opts, _ = effective_options(Options(workers=12, memory_limit_gb=16.0), hw)
                    self.assertLessEqual(opts.workers, 3)
                    self.assertLessEqual(opts.memory_limit_gb, 1.5)

                # When both JSON and env are present, the stricter cap wins.
                with mock.patch.dict(
                    os.environ,
                    self._clean_quota_env({
                        "PLP_WF_STARTUP_CONFIG": str(cfg_path),
                        "PLP_WF_WORKERS": "2",
                        "PLP_WF_MEMORY_LIMIT_GB": "1.0",
                    }),
                    clear=True,
                ):
                    cfg2 = load_startup_config(str(cfg_path))
                    self.assertEqual(cfg2.options.workers, 2)
                    self.assertAlmostEqual(cfg2.options.memory_limit_gb, 1.0)
                    hw2 = detect_hardware()
                    self.assertEqual(hw2.workers, 1)  # 1.0 GB / 0.55 GB -> 1 worker
                    self.assertLessEqual(hw2.memory_budget_gb, 1.0)
                    opts2, _ = effective_options(Options(workers=8, memory_limit_gb=8.0), hw2)
                    self.assertLessEqual(opts2.workers, 2)
                    self.assertLessEqual(opts2.memory_limit_gb, 1.0)


@unittest.skipIf(QApplication is None or QSettings is None, "PyQt5 not available")
class WorkbenchQSettingsIsolationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _seed_ini(self, ini_path: Path) -> None:
        s = QSettings(str(ini_path), QSettings.IniFormat)
        s.setValue("tolerance_v3", 0.77)
        s.setValue("output_format", "x3")
        s.setValue("workers", 4)
        s.setValue("no_compress", False)
        s.sync()

    def _read_ini(self, ini_path: Path) -> dict[str, object]:
        s = QSettings(str(ini_path), QSettings.IniFormat)
        return {
            "tolerance_v3": s.value("tolerance_v3", type=float),
            "output_format": s.value("output_format", type=str),
            "workers": s.value("workers", type=int),
            "no_compress": s.value("no_compress", type=bool),
        }

    def test_workbench_env_skips_global_qsettings_writes(self):
        from gerber_compressor.ui import MainWindow

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            ini = d / "global.ini"
            self._seed_ini(ini)
            with mock.patch(
                "gerber_compressor.ui.QSettings",
                side_effect=lambda *a, **kw: QSettings(str(ini), QSettings.IniFormat),
            ), mock.patch(
                "gerber_compressor.ui.find_startup_config", return_value=None
            ), mock.patch.dict(
                os.environ,
                {
                    "DIE_SHIFT_WORKBENCH": "1",
                    "GERBERSLIM_LOG_PATH": str(d / "wb.log"),
                },
                clear=False,
            ):
                w = MainWindow()
                try:
                    self.assertIsNone(w.settings)
                    self.assertFalse(w._should_persist_settings())
                    w.tol_spin.setValue(0.99)
                    w.format_combo.setCurrentIndex(w.format_combo.findData("x2"))
                    w.chk_no_compress.setChecked(True)
                    w._save_settings()
                finally:
                    w._run_log.close()
                    w.close()
                    self.app.processEvents()

            after = self._read_ini(ini)
            self.assertAlmostEqual(after["tolerance_v3"], 0.77)
            self.assertEqual(after["output_format"], "x3")
            self.assertEqual(after["workers"], 4)
            self.assertFalse(after["no_compress"])

    def test_startup_json_skips_global_qsettings_writes_but_standalone_saves(self):
        from gerber_compressor.ui import MainWindow

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            ini = d / "global.ini"
            self._seed_ini(ini)
            drawing = d / "board.gbr"
            drawing.write_text("%FSLAX46Y46*%\n%MOMM*%\nM02*\n", encoding="ascii")
            cfg = d / "GerberSlim.json"
            cfg.write_text(json.dumps({
                "input": "board.gbr",
                "output": "out.gbr",
                "auto_start": False,
                "tolerance_um": 0.33,
                "output_format": "x2",
                "no_compress": True,
            }), encoding="utf-8")

            env_clean = dict(os.environ)
            env_clean.pop("DIE_SHIFT_WORKBENCH", None)
            env_clean["GERBERSLIM_LOG_PATH"] = str(d / "json_run.log")

            # 1) Launched via startup JSON: must NEVER overwrite global QSettings.
            with mock.patch(
                "gerber_compressor.ui.QSettings",
                side_effect=lambda *a, **kw: QSettings(str(ini), QSettings.IniFormat),
            ), mock.patch.dict(os.environ, env_clean, clear=True):
                w = MainWindow(startup_config_path=str(cfg))
                try:
                    self.assertFalse(w._should_persist_settings())
                    w.tol_spin.setValue(0.88)
                    w._save_settings()
                finally:
                    w._run_log.close()
                    w.close()
                    self.app.processEvents()

            after_json = self._read_ini(ini)
            self.assertAlmostEqual(after_json["tolerance_v3"], 0.77)
            self.assertEqual(after_json["output_format"], "x3")
            self.assertEqual(after_json["workers"], 4)
            self.assertFalse(after_json["no_compress"])

            # 2) Standalone user launch (no DIE_SHIFT_WORKBENCH, no startup JSON):
            # normal QSettings persistence continues to work.
            with mock.patch(
                "gerber_compressor.ui.QSettings",
                side_effect=lambda *a, **kw: QSettings(str(ini), QSettings.IniFormat),
            ), mock.patch(
                "gerber_compressor.ui.find_startup_config", return_value=None
            ), mock.patch.dict(os.environ, env_clean, clear=True):
                w2 = MainWindow()
                try:
                    self.assertTrue(w2._should_persist_settings())
                    w2.tol_spin.setValue(0.45)
                finally:
                    w2._run_log.close()
                    w2.close()
                    self.app.processEvents()

            after_standalone = self._read_ini(ini)
            self.assertAlmostEqual(after_standalone["tolerance_v3"], 0.45)


class RunLogTempFallbackIsolationTests(unittest.TestCase):
    def test_temp_fallback_uses_pid_suffix_and_avoids_multi_instance_collision(self):
        from gerber_compressor.runlog import RunLog, _candidate_paths

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            blocker = d / "not_a_dir"
            blocker.write_text("x", encoding="utf-8")
            tmp_dir = d / "tmp"
            tmp_dir.mkdir()

            env_clean = dict(os.environ)
            env_clean.pop("GERBERSLIM_LOG_PATH", None)
            with mock.patch.dict(os.environ, env_clean, clear=True), \
                 mock.patch("gerber_compressor.runlog._software_dir", return_value=str(blocker)), \
                 mock.patch("os.getcwd", return_value=str(blocker)), \
                 mock.patch("tempfile.gettempdir", return_value=str(tmp_dir)):
                with mock.patch("os.getpid", return_value=11111):
                    cands1 = _candidate_paths()
                    self.assertTrue(cands1[-1].endswith("GerberSlim-11111.log"))
                    log1 = RunLog().open()
                    try:
                        self.assertTrue(log1.available)
                        self.assertEqual(Path(log1.path), (tmp_dir / "GerberSlim-11111.log").resolve())
                        log1.write("INSTANCE-1")
                    finally:
                        log1.close()

                with mock.patch("os.getpid", return_value=22222):
                    cands2 = _candidate_paths()
                    self.assertTrue(cands2[-1].endswith("GerberSlim-22222.log"))
                    log2 = RunLog().open()
                    try:
                        self.assertTrue(log2.available)
                        self.assertEqual(Path(log2.path), (tmp_dir / "GerberSlim-22222.log").resolve())
                        log2.write("INSTANCE-2")
                    finally:
                        log2.close()

            self.assertIn("INSTANCE-1", (tmp_dir / "GerberSlim-11111.log").read_text(encoding="utf-8"))
            self.assertIn("INSTANCE-2", (tmp_dir / "GerberSlim-22222.log").read_text(encoding="utf-8"))
            self.assertFalse((tmp_dir / "GerberSlim.log").exists())


if __name__ == "__main__":
    unittest.main()
