from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


class ErrorDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            from PyQt5.QtWidgets import QApplication
        except Exception as exc:  # pragma: no cover - optional GUI dependency
            raise unittest.SkipTest(f"PyQt5 unavailable: {exc}")
        cls.app = QApplication.instance() or QApplication([])

    def test_error_report_is_selectable_and_copyable(self):
        from PyQt5.QtCore import Qt
        from PyQt5.QtWidgets import QApplication
        from gerber_compressor.ui import ErrorDialog

        message = (
            "GerberSlim 9.9.9 压缩失败报告\n"
            "错误类型: MemoryError\n"
            "错误信息: 内存不足\n"
            "错误堆栈:\nTraceback (most recent call last):\n  ...\nMemoryError: 内存不足\n"
        )
        log_text = "第一行日志\n第二行日志\n"
        dialog = ErrorDialog(None, "压缩失败", message, log_text)
        try:
            self.assertTrue(dialog.text_view.isReadOnly())
            self.assertEqual(dialog.text_view.toPlainText(), message)
            flags = dialog.text_view.textInteractionFlags()
            self.assertTrue(flags & Qt.TextSelectableByMouse)
            self.assertTrue(flags & Qt.TextSelectableByKeyboard)
            self.assertTrue(dialog.copy_log_button.isEnabled())

            dialog.copy_error()
            self.assertEqual(QApplication.clipboard().text(), message)
            self.assertEqual(dialog.copy_button.text(), "已复制错误信息")

            dialog.copy_log()
            self.assertEqual(QApplication.clipboard().text(), log_text)
            self.assertEqual(dialog.copy_log_button.text(), "已复制运行日志")
        finally:
            dialog.deleteLater()

    def test_dialog_disables_log_copy_without_log(self):
        from gerber_compressor.ui import ErrorDialog

        dialog = ErrorDialog(None, "压缩失败", "错误信息")
        try:
            self.assertFalse(dialog.copy_log_button.isEnabled())
            dialog.copy_error()
            self.assertEqual(dialog.error_text(), "错误信息")
        finally:
            dialog.deleteLater()


class MainWindowLayerTableTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PyQt5.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_layer_table_defaults_and_log_timestamp(self):
        import re
        from gerber_compressor.ui import MainWindow

        w = MainWindow()
        try:
            path = "/tmp/example_input.gds"
            w._layer_path = path
            w._layer_generation = 7
            w._on_layers_done(path, 7, [(2, 12), (5, 3)])
            self.assertTrue(w._layer_loaded)
            self.assertEqual(w.gds_table.rowCount(), 2)
            self.assertEqual(w.gds_table.item(0, 1).text(), "2")
            self.assertEqual(w.gds_table.item(1, 1).text(), "5")
            edit0 = w.gds_table.cellWidget(0, 3)
            edit1 = w.gds_table.cellWidget(1, 3)
            self.assertEqual(edit0.text(), "example_input_L2")
            self.assertEqual(edit1.text(), "example_input_L5")
            self.assertTrue(w.gds_table.item(0, 0).checkState())
            self.assertTrue(w.chk_multi_layer.isChecked())
            self.assertEqual(w.chk_multi_layer.text(), "多层Gerber")
            w._append_log("测试日志")
            last = w.log_view.toPlainText().splitlines()[-1]
            self.assertRegex(last, r"^\[\d{2}:\d{2}\] 测试日志$")
        finally:
            w.close()

    def test_duration_formats_as_hours_minutes_seconds(self):
        from gerber_compressor.model import format_duration
        self.assertEqual(format_duration(0), "00:00:00")
        self.assertEqual(format_duration(59.9), "00:00:59")
        self.assertEqual(format_duration(61), "00:01:01")
        self.assertEqual(format_duration(3661), "01:01:01")
        self.assertEqual(format_duration(90061), "25:01:01")
        self.assertEqual(format_duration(-3), "00:00:00")

    def test_browse_dialogs_default_to_software_directory(self):
        import os
        from unittest import mock
        from gerber_compressor import ui as ui_mod
        from gerber_compressor.ui import MainWindow, _software_dir

        expected = str(Path(__file__).resolve().parent.parent)
        self.assertEqual(os.path.normpath(_software_dir()), os.path.normpath(expected))
        w = MainWindow()
        try:
            with mock.patch.object(ui_mod.QFileDialog, "getOpenFileName",
                                   return_value=("", "")) as dlg_in, \
                 mock.patch.object(ui_mod.QFileDialog, "getSaveFileName",
                                   return_value=("", "")) as dlg_out:
                w._browse_input()
                w._browse_output()
            self.assertEqual(os.path.normpath(dlg_in.call_args[0][2]), os.path.normpath(expected))
            self.assertEqual(os.path.normpath(dlg_out.call_args[0][2]), os.path.normpath(expected))
        finally:
            w.close()

    def test_software_dir_uses_exe_directory_when_frozen(self):
        import os
        from unittest import mock
        from gerber_compressor.ui import _software_dir

        with mock.patch.object(sys, "frozen", True, create=True), \
             mock.patch.object(sys, "executable", "/tmp/app/dist/GerberSlim_v0.4.9.exe"):
            self.assertEqual(_software_dir(), "/tmp/app/dist")

    def test_gds_target_column_is_filename_only_and_saves_beside_input(self):
        import tempfile
        from unittest import mock
        from PyQt5.QtWidgets import QMessageBox
        from gerber_compressor.model import Options
        from gerber_compressor.ui import MainWindow

        with tempfile.TemporaryDirectory(prefix="gerberslim-ui-") as td:
            inp = Path(td) / "design.gds"
            inp.write_bytes(b"x")
            # avoid touching network/model loader by calling the done handler
            w = MainWindow()
            try:
                w.input_edit.setText(str(inp))
                w._layer_path = str(inp)
                w._layer_generation = 3
                w._on_layers_done(str(inp), 3, [(2, 5), (7, 9)])
                edit = w.gds_table.cellWidget(0, 3)
                self.assertEqual(edit.text(), "design_L2")
                self.assertNotIn(td, edit.text())
                self.assertNotIn(".gbr", edit.text())
                # Default 多层Gerber: both checked layers combine into one file.
                self.assertTrue(w.chk_multi_layer.isChecked())
                jobs = w._collect_gds_jobs(Options(), str(inp))
                self.assertIsNotNone(jobs)
                self.assertEqual(len(jobs), 1)
                self.assertEqual(jobs[0][1], str(inp.parent / "design_compressed.gbr"))
                self.assertEqual(
                    jobs[0][2].gds_layer_names,
                    ((2, "design_L2"), (7, "design_L7")),
                )
                self.assertIsNone(jobs[0][3])
                # Paths are rejected; only a file name is accepted.
                edit.setText("/tmp/elsewhere.gbr")
                with mock.patch.object(QMessageBox, "warning") as warn:
                    self.assertIsNone(w._collect_gds_jobs(Options(), str(inp)))
                    self.assertTrue(warn.called)
                edit.setText("custom_name")
                jobs = w._collect_gds_jobs(Options(), str(inp))
                self.assertEqual(
                    jobs[0][2].gds_layer_names,
                    ((2, "custom_name"), (7, "design_L7")),
                )
                # Unchecked 多层Gerber keeps one output per selected layer.
                w.chk_multi_layer.setChecked(False)
                jobs = w._collect_gds_jobs(Options(), str(inp))
                self.assertIsNotNone(jobs)
                self.assertEqual(
                    [job[1] for job in jobs],
                    [str(inp.parent / "custom_name.gbr"),
                     str(inp.parent / "design_L7.gbr")],
                )
                # Editing a cell strips a typed .gbr suffix immediately.
                edit.setText("typed_name.gbr")
                edit.editingFinished.emit()
                self.assertEqual(edit.text(), "typed_name")
            finally:
                w.close()

    def test_pause_button_toggles_thread_pause_and_resume(self):
        from unittest import mock
        from gerber_compressor.ui import MainWindow

        w = MainWindow()
        try:
            thread = mock.Mock()
            thread.isRunning.return_value = True
            thread.is_paused.return_value = False
            w.thread = thread
            w.pause_btn.setEnabled(True)
            w._toggle_pause()
            thread.pause.assert_called_once()
            self.assertEqual(w.pause_btn.text(), "继续")
            self.assertEqual(w.engine_label.text(), "已暂停")
            thread.is_paused.return_value = True
            thread.isRunning.return_value = True
            # Keep Mock truthy for is_paused after UI state changes.
            w._toggle_pause()
            thread.resume.assert_called_once()
            self.assertEqual(w.pause_btn.text(), "暂停")
            self.assertNotEqual(w.engine_label.text(), "已暂停")
        finally:
            w.thread = None
            w.close()

    def test_gerber_version_card_shows_short_version_and_full_tooltip(self):
        from gerber_compressor.model import CompressionResult, Stats
        from gerber_compressor.ui import MainWindow

        w = MainWindow()
        try:
            result = CompressionResult(
                input_path="a.gbr", output_path="b.gbr",
                input_size=1000, output_size=100, elapsed_s=1.0,
                chunks=1, stats=Stats(), warnings=[], workers=1,
                chunk_size_bytes=1, source_path="a.gbr", source_size=1000,
                gerber_version=(
                    "Gerber X2 / RS-274X Extended（100% 兼容 Gerber X1，"
                    "Ucamco Gerber Layer Format Specification 2024.05 校验通过）"
                ),
            )
            w._fill_stats(result)
            self.assertEqual(w.card_version.value.text(), "Gerber X2 / RS-274X Extended")
            self.assertIn("100% 兼容 Gerber X1", w.card_version.toolTip())
        finally:
            w.close()

    def test_cancel_clears_previous_output_and_open_button(self):
        from gerber_compressor.ui import MainWindow

        w = MainWindow()
        try:
            w.last_output = "/tmp/old_output.gbr"
            w.open_btn.setEnabled(True)
            w._on_cancelled()
            self.assertEqual(w.last_output, "")
            self.assertFalse(w.open_btn.isEnabled())
            self.assertEqual(w.engine_label.text(), "已取消")
        finally:
            w.close()

    def test_close_waits_for_running_layer_scan_without_destroying_qthread(self):
        import threading
        import time
        from unittest import mock
        from gerber_compressor.ui import MainWindow

        gate = threading.Event()
        started = threading.Event()

        def slow_list_layers(path, *args, **kwargs):
            started.set()
            gate.wait(5)
            return [(2, 1)]

        with mock.patch("gerber_compressor.converter.list_layers", slow_list_layers):
            w = MainWindow()
            w.show()
            self.app.processEvents()
            w._start_layer_scan("/tmp/fake_scan.gds")
            deadline = time.monotonic() + 3
            while not started.is_set() and time.monotonic() < deadline:
                self.app.processEvents()
                time.sleep(0.005)
            self.assertTrue(started.is_set())
            self.assertIsNotNone(w._layer_thread)
            w.close()
            self.app.processEvents()
            self.assertTrue(w._closing)
            self.assertIn("正在结束", w.gds_status.text())
            self.assertFalse(w.start_btn.isEnabled())
            self.assertFalse(w.input_edit.isEnabled())
            gate.set()
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                self.app.processEvents()
                if w._layer_thread is None and not w._closing:
                    break
                time.sleep(0.005)
            self.assertIsNone(w._layer_thread)
            self.assertFalse(w._closing)
            self.assertFalse(w.isVisible())


if __name__ == "__main__":
    unittest.main()
