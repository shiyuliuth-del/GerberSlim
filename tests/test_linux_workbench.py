from __future__ import annotations

import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from gerber_compressor.autoconfig import (
    find_startup_config,
    load_startup_config,
    software_config_dir,
)
from gerber_compressor.platform_utils import (
    find_companion_executable,
    has_gui_display,
    open_in_file_manager,
    sanitized_subprocess_env,
    software_dir,
)
from gerber_compressor.target_format import validate_target_file

try:
    from PyQt5.QtWidgets import QApplication
except Exception:  # pragma: no cover
    QApplication = None


ROOT = Path(__file__).resolve().parent.parent
_HEAD = "%FSLAX46Y46*%\n%MOMM*%\n%LPD*%\nG75*\nG01*\n"


def _write_rect_gerber(path: Path, count: int = 8) -> None:
    lines = [_HEAD.rstrip()]
    for k in range(count):
        x = (k % 50) * 200000
        y = (k // 50) * 200000
        lines += [
            "G36*",
            f"X{x}Y{y}D02*",
            f"X{x + 100000}Y{y}D01*",
            f"X{x + 100000}Y{y + 50000}D01*",
            f"X{x}Y{y + 50000}D01*",
            f"X{x}Y{y}D01*",
            "G37*",
        ]
    lines.append("M02*")
    path.write_text("\n".join(lines) + "\n", encoding="ascii")


class LinuxPackagingScriptTests(unittest.TestCase):
    def test_build_linux_script_lf_executable_offline_and_syntax(self):
        script = ROOT / "BUILD_LINUX.sh"
        self.assertTrue(script.is_file(), "BUILD_LINUX.sh missing")
        raw = script.read_bytes()
        self.assertNotIn(b"\r", raw, "BUILD_LINUX.sh must use LF line endings only")
        text = raw.decode("utf-8")
        self.assertTrue(text.startswith("#!/usr/bin/env bash\n"))
        # Strictly offline: never runs pip install / curl / wget.
        self.assertNotIn("pip install", text)
        self.assertNotIn("pip3 install", text)
        self.assertNotIn("curl ", text)
        self.assertNotIn("wget ", text)
        self.assertIn("GerberSlim.spec", text)
        self.assertIn("chmod +x", text)
        self.assertIn("*.exe", text)
        mode = script.stat().st_mode
        self.assertTrue(mode & stat.S_IXUSR, "BUILD_LINUX.sh must be executable")
        if sys.platform != "win32":
            proc = subprocess.run(
                ["bash", "-n", str(script)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_spec_preserves_windows_and_configures_linux_output(self):
        version = (ROOT / "VERSION").read_text(encoding="ascii").strip()
        spec = (ROOT / "GerberSlim.spec").read_text(encoding="utf-8")
        self.assertIn('name=f"GerberSlim_{VERSION}"', spec)
        self.assertIn('_IS_WIN = sys.platform == "win32"', spec)
        self.assertIn("app_icon.ico", spec)
        self.assertIn("if _IS_WIN else None", spec)
        self.assertIn("console=False if _IS_WIN else True", spec)
        # Expected Linux binary name matches Windows exe stem with version.
        self.assertRegex(f"GerberSlim_{version}", r"^GerberSlim_V\d+$")
        # Windows build script remains untouched and valid.
        bat = (ROOT / "build_windows.bat").read_text(encoding="ascii")
        self.assertIn("GerberSlim.spec", bat)
        self.assertIn("dist\\GerberSlim_%VERSION%.exe", bat)


class CrossPlatformUtilsTests(unittest.TestCase):
    def test_frozen_software_dir_resolves_executable_parent_not_meipass_or_cwd(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            real_dir = root / "real_install"
            link_dir = root / "bin_link"
            meipass_dir = root / "meipass_tmp"
            cwd_dir = root / "random_cwd"
            for d in (real_dir, link_dir, meipass_dir, cwd_dir):
                d.mkdir()
            exe_real = real_dir / "GerberSlim_V30"
            exe_real.write_bytes(b"\x7fELF")
            exe_link = link_dir / "GerberSlim"
            if sys.platform != "win32":
                os.symlink(exe_real, exe_link)
                target_exec = str(exe_link)
            else:
                target_exec = str(exe_real)
            old_cwd = os.getcwd()
            try:
                os.chdir(cwd_dir)
                with mock.patch.object(sys, "frozen", True, create=True), \
                     mock.patch.object(sys, "executable", target_exec), \
                     mock.patch.object(sys, "_MEIPASS", str(meipass_dir), create=True):
                    self.assertEqual(software_dir(), real_dir.resolve())
                    self.assertEqual(software_config_dir(), str(real_dir.resolve()))
            finally:
                os.chdir(old_cwd)

    def test_find_startup_config_supports_startup_json_variants(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            custom_startup = d / "job.startup.json"
            custom_startup.write_text("{}", encoding="utf-8")
            (d / "unrelated.json").write_text("{}", encoding="utf-8")
            self.assertEqual(find_startup_config(str(d)), str(custom_startup))
            std_startup = d / "startup_config.json"
            std_startup.write_text("{}", encoding="utf-8")
            self.assertEqual(find_startup_config(str(d)), str(std_startup))
            gs_startup = d / "GerberSlim.startup.json"
            gs_startup.write_text("{}", encoding="utf-8")
            self.assertEqual(find_startup_config(str(d)), str(gs_startup))
            primary = d / "GerberSlim.json"
            primary.write_text("{}", encoding="utf-8")
            self.assertEqual(find_startup_config(str(d)), str(primary))

    def test_sanitized_subprocess_env_restores_ld_library_path_and_strips_pyi(self):
        with mock.patch.object(sys, "_MEIPASS", "/tmp/_MEI9999", create=True), \
             mock.patch.object(sys, "frozen", True, create=True):
            # Case A: LD_LIBRARY_PATH_ORIG present -> restored verbatim.
            env_a = {
                "PATH": "/usr/bin",
                "LD_LIBRARY_PATH": "/tmp/_MEI9999:/opt/lib",
                "LD_LIBRARY_PATH_ORIG": "/opt/lib",
                "_MEIPASS2": "/tmp/_MEI9999",
                "_PYI_APPLICATION_HOME_DIR": "/tmp/_MEI9999",
                "QT_PLUGIN_PATH": "/tmp/_MEI9999/PyQt5/Qt5/plugins",
            }
            out_a = sanitized_subprocess_env(env_a)
            self.assertEqual(out_a.get("LD_LIBRARY_PATH"), "/opt/lib")
            self.assertNotIn("LD_LIBRARY_PATH_ORIG", out_a)
            self.assertNotIn("_MEIPASS2", out_a)
            self.assertNotIn("_PYI_APPLICATION_HOME_DIR", out_a)
            self.assertNotIn("QT_PLUGIN_PATH", out_a)

            # Case B: no _ORIG -> only _MEIPASS segments are removed.
            env_b = {
                "LD_LIBRARY_PATH": "/tmp/_MEI9999:/usr/local/lib:/tmp/_MEI9999/sub",
                "QT_PLUGIN_PATH": "/tmp/_MEI9999/qt:/usr/lib/qt/plugins",
            }
            out_b = sanitized_subprocess_env(env_b)
            self.assertEqual(out_b.get("LD_LIBRARY_PATH"), "/usr/local/lib")
            self.assertEqual(out_b.get("QT_PLUGIN_PATH"), "/usr/lib/qt/plugins")

            # Case C: empty LD_LIBRARY_PATH_ORIG clears LD_LIBRARY_PATH.
            env_c = {
                "LD_LIBRARY_PATH": "/tmp/_MEI9999",
                "LD_LIBRARY_PATH_ORIG": "",
            }
            out_c = sanitized_subprocess_env(env_c)
            self.assertNotIn("LD_LIBRARY_PATH", out_c)

    @unittest.skipIf(sys.platform == "win32", "POSIX executable test")
    def test_find_companion_executable_accepts_extensionless_and_exe_elf_and_chmods(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            elf_exe = d / "HelperTool_V30.exe"
            elf_exe.write_bytes(b"\x7fELF\x02\x01\x01\x00")
            os.chmod(elf_exe, 0o644)
            found = find_companion_executable(d, "HelperTool")
            self.assertEqual(found, elf_exe)
            self.assertTrue(os.access(elf_exe, os.X_OK))

            # Extensionless Linux ELF is preferred when both exist.
            elf_plain = d / "HelperTool_V30"
            elf_plain.write_bytes(b"\x7fELF\x02\x01\x01\x00")
            os.chmod(elf_plain, 0o644)
            found2 = find_companion_executable(d, "HelperTool")
            self.assertEqual(found2, elf_plain)
            self.assertTrue(os.access(elf_plain, os.X_OK))

    @unittest.skipIf(not sys.platform.startswith("linux"), "Linux DISPLAY check")
    def test_has_gui_display_and_open_in_file_manager_linux(self):
        self.assertFalse(has_gui_display({}))
        self.assertTrue(has_gui_display({"DISPLAY": ":0"}))
        self.assertTrue(has_gui_display({"WAYLAND_DISPLAY": "wayland-0"}))
        self.assertTrue(has_gui_display({"QT_QPA_PLATFORM": "offscreen"}))

        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "out.gbr"
            f.write_text("M02*\n", encoding="ascii")
            clean_env = {
                k: v for k, v in os.environ.items()
                if k not in ("DISPLAY", "WAYLAND_DISPLAY", "QT_QPA_PLATFORM")
            }
            with mock.patch.dict(os.environ, clean_env, clear=True):
                self.assertFalse(open_in_file_manager(f))
            with mock.patch.dict(
                os.environ,
                {"DISPLAY": ":0", "LD_LIBRARY_PATH": "/tmp/_MEI1:/usr/lib"},
                clear=True,
            ), mock.patch.object(sys, "_MEIPASS", "/tmp/_MEI1", create=True), \
               mock.patch("shutil.which", return_value="/usr/bin/xdg-open"), \
               mock.patch("subprocess.Popen") as popen:
                self.assertTrue(open_in_file_manager(f))
                popen.assert_called_once()
                args, kwargs = popen.call_args
                self.assertEqual(args[0], ["/usr/bin/xdg-open", str(Path(td).resolve())])
                self.assertEqual(kwargs["env"].get("LD_LIBRARY_PATH"), "/usr/lib")


class NoDisplayLinuxAndWorkbenchProtocolTests(unittest.TestCase):
    def _clean_no_display_env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = dict(os.environ)
        for key in (
            "DISPLAY",
            "WAYLAND_DISPLAY",
            "QT_QPA_PLATFORM",
            "PLP_WF_HEADLESS",
            "GERBERSLIM_HEADLESS",
            "PLP_WF_STARTUP_CONFIG",
            "GERBERSLIM_CONFIG_PATH",
            "PLP_WF_INPUT_DIR",
            "PLP_WF_OUTPUT_DIR",
            "PLP_WF_JOB_DIR",
            "PLP_WF_JOB_NAME",
            "PLP_WF_STATUS_FILE",
            "PLP_WF_RESULT_FILE",
            "PLP_WF_CANCEL_FILE",
            "PLP_WF_AUTO_CLOSE_ON_ERROR",
            "PLP_WF_AUTO_CLOSE_ON_FINISH",
            "PLP_WF_INITIAL_TAB",
            "DIE_SHIFT_WORKBENCH",
            "GERBERSLIM_LOG_PATH",
        ):
            env.pop(key, None)
        if extra:
            env.update(extra)
        return env

    @unittest.skipIf(not sys.platform.startswith("linux"), "Linux no-DISPLAY test")
    def test_no_display_auto_triggers_zero_qt_headless_without_flags(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "drawing.gbr"
            _write_rect_gerber(inp)
            cfg_path = d / "GerberSlim.startup.json"
            cfg_path.write_text(json.dumps({
                "input": "drawing.gbr",
                "output": "out_nodisp.gbr",
                "log_file": "run.log",
                "status_file": "status.json",
                "result_file": "result.json",
                "options": {"workers": 1, "chunk_size_mb": 1},
            }), encoding="utf-8")
            # Neither --headless nor PLP_WF_HEADLESS nor JSON headless=true is set:
            # missing DISPLAY + WAYLAND_DISPLAY alone must trigger zero-Qt headless!
            script = (
                "import sys, main\n"
                "rc = main.main([])\n"
                "qt = any(m == 'PyQt5' or m.startswith('PyQt5.') for m in sys.modules)\n"
                "print('RESULT_MARKER', rc, qt)\n"
            )
            env = self._clean_no_display_env({
                "PLP_WF_STARTUP_CONFIG": str(cfg_path),
                "DIE_SHIFT_WORKBENCH": "1",
                "PLP_WF_JOB_NAME": "NoDispJob",
            })
            proc = subprocess.run(
                [sys.executable, "-c", script],
                cwd=str(ROOT),
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("RESULT_MARKER 0 False", proc.stdout)
            self.assertIn("[PROGRESS]", proc.stdout)
            self.assertIn("[STATUS] STATUS 完成", proc.stdout)
            out = d / "out_nodisp.gbr"
            self.assertTrue(out.is_file())
            validate_target_file(str(out), "x1")
            status = json.loads((d / "status.json").read_text(encoding="utf-8"))
            self.assertEqual(status["state"], "completed")
            self.assertEqual(status["progress"], 100)
            result = json.loads((d / "result.json").read_text(encoding="utf-8"))
            self.assertEqual(result["ok"], True)
            self.assertEqual(result["outputs"], [str(out.resolve())])

    @unittest.skipIf(not sys.platform.startswith("linux"), "Linux Workbench env test")
    def test_workbench_env_vars_drive_paths_status_and_result(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            in_dir = d / "WorkflowInput"
            out_dir = d / "WorkflowOutput"
            job_dir = d / "Jobs" / "Job01"
            in_dir.mkdir(parents=True)
            out_dir.mkdir(parents=True)
            job_dir.mkdir(parents=True)
            inp = in_dir / "board.gbr"
            _write_rect_gerber(inp)
            cfg_path = job_dir / "startup_config.json"
            cfg_path.write_text(json.dumps({
                "log_file": str(job_dir / "run.log"),
                "options": {"workers": 1, "chunk_size_mb": 1},
            }), encoding="utf-8")
            status_path = job_dir / "status.json"
            result_path = job_dir / "result.json"

            env = self._clean_no_display_env({
                "DIE_SHIFT_WORKBENCH": "1",
                "PLP_WF_INPUT_DIR": str(in_dir),
                "PLP_WF_OUTPUT_DIR": str(out_dir),
                "PLP_WF_JOB_DIR": str(job_dir),
                "PLP_WF_JOB_NAME": "Job01",
                "PLP_WF_STATUS_FILE": str(status_path),
                "PLP_WF_RESULT_FILE": str(result_path),
                "PLP_WF_HEADLESS": "1",
                "PLP_WF_AUTO_CLOSE_ON_ERROR": "1",
                "PLP_WF_INITIAL_TAB": "main",
            })
            # Config parsing directly verifies all workbench fields.
            with mock.patch.dict(os.environ, env, clear=True):
                cfg = load_startup_config(str(cfg_path))
                self.assertEqual(cfg.input_path, str(inp.resolve()))
                self.assertEqual(cfg.output_dir, str(out_dir.resolve()))
                self.assertEqual(cfg.status_file, str(status_path.resolve()))
                self.assertEqual(cfg.result_file, str(result_path.resolve()))
                self.assertTrue(cfg.workbench_mode)
                self.assertTrue(cfg.auto_close_on_error)
                self.assertEqual(cfg.job_name, "Job01")
                self.assertEqual(cfg.initial_tab, "main")

            proc = subprocess.run(
                [sys.executable, str(ROOT / "main.py")],
                cwd=str(ROOT),
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out_file = out_dir / "board_compressed.gbr"
            self.assertTrue(out_file.is_file())
            validate_target_file(str(out_file), "x1")
            status = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(status["state"], "completed")
            self.assertEqual(status["progress"], 100)
            result = json.loads(result_path.read_text(encoding="utf-8"))
            self.assertTrue(result["ok"])
            self.assertEqual(result["outputs"], [str(out_file.resolve())])

    @unittest.skipIf(sys.platform == "win32", "POSIX cancel_file & SIGTERM test")
    def test_cancel_file_preexisting_and_midrun_aborts_cleanly(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            # 1) Pre-existing cancel_file immediately cancels without running.
            inp1 = d / "small.gbr"
            _write_rect_gerber(inp1, count=4)
            cancel1 = d / "cancel1.flag"
            cancel1.write_text("cancel", encoding="utf-8")
            cfg1 = d / "cfg1.json"
            cfg1.write_text(json.dumps({
                "input": str(inp1),
                "output": str(d / "out1.gbr"),
                "headless": True,
                "log_file": str(d / "run1.log"),
                "status_file": str(d / "status1.json"),
                "result_file": str(d / "result1.json"),
                "cancel_file": str(cancel1),
                "options": {"workers": 1, "chunk_size_mb": 1},
            }), encoding="utf-8")
            env = self._clean_no_display_env()
            proc1 = subprocess.run(
                [sys.executable, str(ROOT / "main.py"), "--config", str(cfg1)],
                cwd=str(ROOT),
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(proc1.returncode, 130, proc1.stderr)
            self.assertFalse((d / "out1.gbr").exists())
            st1 = json.loads((d / "status1.json").read_text(encoding="utf-8"))
            self.assertEqual(st1["state"], "cancelled")
            res1 = json.loads((d / "result1.json").read_text(encoding="utf-8"))
            self.assertFalse(res1["ok"])

            # 2) Mid-run cancel_file terminates workers and leaves no temp dirs.
            sub = d / "midrun"
            sub.mkdir()
            inp2 = sub / "big.gbr"
            _write_rect_gerber(inp2, count=14000)
            cancel2 = sub / "cancel.flag"
            status2 = sub / "status.json"
            result2 = sub / "result.json"
            cfg2 = sub / "cfg2.json"
            cfg2.write_text(json.dumps({
                "input": str(inp2),
                "output": str(sub / "out2.gbr"),
                "headless": True,
                "log_file": str(sub / "run2.log"),
                "status_file": str(status2),
                "result_file": str(result2),
                "cancel_file": str(cancel2),
                "options": {"workers": 1, "chunk_size_mb": 1},
            }), encoding="utf-8")
            env2 = self._clean_no_display_env({"GERBERSLIM_TEST_WORKER_STALL": "4.0"})
            proc2 = subprocess.Popen(
                [sys.executable, str(ROOT / "main.py"), "--config", str(cfg2)],
                cwd=str(ROOT),
                env=env2,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                deadline = time.monotonic() + 20.0
                while time.monotonic() < deadline:
                    if status2.is_file():
                        try:
                            cur = json.loads(status2.read_text(encoding="utf-8"))
                            if cur.get("state") == "running" and cur.get("progress", 0) >= 20:
                                break
                        except Exception:
                            pass
                    time.sleep(0.05)
                cancel2.write_text("stop", encoding="utf-8")
                out_s, err_s = proc2.communicate(timeout=15)
            finally:
                if proc2.poll() is None:
                    proc2.kill()
                    proc2.wait(5)
            self.assertEqual(proc2.returncode, 130, err_s)
            self.assertFalse((sub / "out2.gbr").exists())
            st2 = json.loads(status2.read_text(encoding="utf-8"))
            self.assertEqual(st2["state"], "cancelled")
            leftovers = [
                p.name for p in sub.iterdir()
                if p.name.startswith(".gerberslim_") or p.name.endswith((".tmp", ".part"))
            ]
            self.assertEqual(leftovers, [])

    @unittest.skipIf(sys.platform == "win32", "POSIX SIGTERM test")
    def test_sigterm_stops_headless_process_and_cleans_temp_files(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "big.gbr"
            _write_rect_gerber(inp, count=14000)
            status_path = d / "status.json"
            result_path = d / "result.json"
            cfg = d / "cfg.json"
            cfg.write_text(json.dumps({
                "input": str(inp),
                "output": str(d / "out.gbr"),
                "headless": True,
                "log_file": str(d / "run.log"),
                "status_file": str(status_path),
                "result_file": str(result_path),
                "options": {"workers": 1, "chunk_size_mb": 1},
            }), encoding="utf-8")
            env = self._clean_no_display_env({"GERBERSLIM_TEST_WORKER_STALL": "4.0"})
            proc = subprocess.Popen(
                [sys.executable, str(ROOT / "main.py"), "--config", str(cfg)],
                cwd=str(ROOT),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                deadline = time.monotonic() + 20.0
                while time.monotonic() < deadline:
                    if status_path.is_file():
                        try:
                            cur = json.loads(status_path.read_text(encoding="utf-8"))
                            if cur.get("state") == "running" and cur.get("progress", 0) >= 20:
                                break
                        except Exception:
                            pass
                    time.sleep(0.05)
                os.kill(proc.pid, signal.SIGTERM)
                out_s, err_s = proc.communicate(timeout=15)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(5)
            self.assertEqual(proc.returncode, 130, err_s)
            self.assertFalse((d / "out.gbr").exists())
            st = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(st["state"], "cancelled")
            res = json.loads(result_path.read_text(encoding="utf-8"))
            self.assertFalse(res["ok"])
            leftovers = [
                p.name for p in d.iterdir()
                if p.name.startswith(".gerberslim_") or p.name.endswith((".tmp", ".part"))
            ]
            self.assertEqual(leftovers, [])


@unittest.skipIf(QApplication is None, "PyQt5 not available")
class GuiWorkbenchLifecycleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_gui_auto_close_on_finish_and_error_with_status_files(self):
        from gerber_compressor.ui import MainWindow

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            # 1) Invalid config with PLP_WF_AUTO_CLOSE_ON_ERROR=1 writes failed
            # status/result and schedules non-blocking exit.
            bad_cfg = d / "bad.json"
            bad_cfg.write_text(json.dumps({"output": "x.gbr"}), encoding="utf-8")
            st_bad = d / "status_bad.json"
            res_bad = d / "result_bad.json"
            with mock.patch.dict(
                os.environ,
                {
                    "GERBERSLIM_LOG_PATH": str(d / "gui_bad.log"),
                    "PLP_WF_AUTO_CLOSE_ON_ERROR": "1",
                    "PLP_WF_STATUS_FILE": str(st_bad),
                    "PLP_WF_RESULT_FILE": str(res_bad),
                },
                clear=False,
            ):
                w = MainWindow(startup_config_path=str(bad_cfg))
                try:
                    w.show()
                    self.app.processEvents()
                    self.assertEqual(w._exit_code, 2)
                    self.assertTrue(w._force_close)
                    self.assertEqual(
                        json.loads(st_bad.read_text(encoding="utf-8"))["state"],
                        "failed",
                    )
                    self.assertFalse(
                        json.loads(res_bad.read_text(encoding="utf-8"))["ok"]
                    )
                finally:
                    w._run_log.close()
                    w.close()
                    self.app.processEvents()

            # 2) Valid config with auto_close_on_finish=True completes, writes
            # status/result, and closes the window automatically.
            inp = d / "drawing.gbr"
            _write_rect_gerber(inp, count=4)
            out = d / "done.gbr"
            st_ok = d / "status_ok.json"
            res_ok = d / "result_ok.json"
            ok_cfg = d / "ok.json"
            ok_cfg.write_text(json.dumps({
                "input": str(inp),
                "output": str(out),
                "auto_start": True,
                "auto_close_on_finish": True,
                "status_file": str(st_ok),
                "result_file": str(res_ok),
                "options": {"workers": 1, "chunk_size_mb": 1},
            }), encoding="utf-8")
            with mock.patch.dict(
                os.environ,
                {"GERBERSLIM_LOG_PATH": str(d / "gui_ok.log")},
                clear=False,
            ):
                w = MainWindow(startup_config_path=str(ok_cfg))
                try:
                    w.show()
                    deadline = time.monotonic() + 25.0
                    while time.monotonic() < deadline:
                        self.app.processEvents()
                        if out.is_file() and res_ok.is_file() and not w.isVisible():
                            break
                        time.sleep(0.02)
                    self.assertTrue(out.is_file())
                    self.assertFalse(w.isVisible())
                    self.assertEqual(w._exit_code, 0)
                    st_data = json.loads(st_ok.read_text(encoding="utf-8"))
                    self.assertEqual(st_data["state"], "completed")
                    self.assertEqual(st_data["progress"], 100)
                    res_data = json.loads(res_ok.read_text(encoding="utf-8"))
                    self.assertTrue(res_data["ok"])
                    self.assertEqual(res_data["outputs"], [str(out.resolve())])
                finally:
                    if w.thread is not None and w.thread.isRunning():
                        w.thread.cancel()
                        w.thread.wait(3000)
                    w._run_log.close()
                    w.close()
                    self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
