from __future__ import annotations

import os
import shutil
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Optional

from PyQt5.QtCore import QSettings, Qt, QThread, QTimer, QUrl, pyqtSignal
from PyQt5.QtGui import QColor, QDesktopServices, QDragEnterEvent, QDropEvent, QIcon, QPainter, QPixmap
from PyQt5.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QAbstractItemView,
    QTableWidget,
    QTableWidgetItem,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from . import __app_name__, __version__
from .autoconfig import (
    AutoConfig,
    AutoConfigError,
    find_startup_config,
    load_startup_config,
)
from .diagnostics import format_error_report
from .engine import CompressionEngine, EngineCancelled
from .hardware import HardwareProfile, detect_hardware
from .inputs import is_gds_input
from .layer_spec import LayerSpecError, normalize_layer_name, normalize_layer_specs
from .model import CompressionResult, Options, Stats, format_duration
from .profiles import DEFAULT_PROFILE_ID, PROFILE_ORDER, PROFILES, get_profile
from .runlog import RunLog


def _fmt_bytes(n: int) -> str:
    if n >= 1 << 30:
        return f"{n / (1 << 30):.3f} GB"
    if n >= 1 << 20:
        return f"{n / (1 << 20):.2f} MB"
    if n >= 1 << 10:
        return f"{n / (1 << 10):.1f} KB"
    return f"{n} B"


def _software_dir() -> str:
    """Directory containing the packaged exe or the source software folder."""
    try:
        if getattr(sys, "frozen", False):
            return os.path.dirname(os.path.abspath(sys.executable))
        return str(Path(__file__).resolve().parent.parent)
    except Exception:
        return os.getcwd()


def _assets_dir() -> Path:
    """Locate packaged/source assets in both PyInstaller and source runs."""
    candidates = [Path(__file__).resolve().with_name("assets")]
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "gerber_compressor" / "assets")
        candidates.append(Path(meipass) / "assets")
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    return candidates[0]


def _app_icon() -> QIcon:
    """Load the application icon, with a tiny painted fallback."""
    assets = _assets_dir()
    for name in ("app_icon.png", "app_icon.ico", "app_icon.svg"):
        path = assets / name
        if path.is_file():
            icon = QIcon(str(path))
            if not icon.isNull():
                return icon
    pm = QPixmap(64, 64)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.setPen(Qt.NoPen)
    p.setBrush(QColor(0x17679E))
    p.drawRoundedRect(4, 4, 56, 56, 14, 14)
    p.setPen(QColor(0xFFFFFF))
    p.setBrush(Qt.NoBrush)
    p.drawEllipse(16, 16, 32, 32)
    p.setBrush(QColor(0xFFFFFF))
    p.setPen(Qt.NoPen)
    p.drawEllipse(26, 26, 12, 12)
    p.end()
    return QIcon(pm)


_WIN_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
_WIN_BAD_CHARS = set('<>:"|?*')


def _filename_problem(name: str) -> str:
    """Return a user-facing error for unsafe cross-platform output names."""
    if not name:
        return "目标文件名为空。"
    if os.path.isabs(name) or "/" in name or "\\" in name:
        return "只填写文件名，保存位置固定为输入文件所在目录。"
    if name in (".", "..") or name.endswith((" ", ".")):
        return "文件名不能以空格或句点结尾。"
    if any((ord(ch) < 32) or (ch in _WIN_BAD_CHARS) for ch in name):
        return "文件名包含 Windows 不允许的字符。"
    stem = os.path.splitext(name)[0].strip().upper()
    if stem in _WIN_RESERVED_NAMES or name.strip().upper() in _WIN_RESERVED_NAMES:
        return "文件名是 Windows 保留设备名（CON/PRN/AUX/NUL/COM1..9/LPT1..9）。"
    return ""


def _predicted_converted_path(path: str) -> str:
    root, ext = os.path.splitext(path)
    if root.lower().endswith("_compressed"):
        root = root[: -len("_compressed")]
    return root + "_converted.gbr"


def _strip_gbr_suffix(name: str) -> str:
    """Return the editable Gerber name without the automatic .gbr suffix."""
    text = str(name).strip()
    if text.lower().endswith(".gbr"):
        text = text[:-4]
    return text


def _display_layer_name(raw: str) -> str:
    """Best-effort basename/stem for layer names from config values."""
    if not raw:
        return ""
    base = os.path.basename(str(raw).strip().replace("\\", "/"))
    return _strip_gbr_suffix(base)


def _default_multi_gds_output(path: str, selected) -> str:
    """Default combined output path for the checked GDS layer names.

    One selected layer keeps the historical target-filename semantics; two or
    more selected layers produce one combined ``<stem>_compressed.gbr``.
    """
    base_dir = os.path.dirname(os.path.abspath(path))
    stem = Path(path).stem
    if len(selected) == 1:
        filename = selected[0][1] + ".gbr"
    else:
        filename = stem + "_compressed.gbr"
    return os.path.abspath(os.path.join(base_dir, filename))


class LayerScanThread(QThread):
    done = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(self, path: str, parent=None):
        super().__init__(parent)
        self.path = path
        self._cancel_event = threading.Event()

    def cancel(self) -> None:
        self._cancel_event.set()

    def run(self) -> None:
        try:
            from .converter import ConversionCancelled, list_layers
            layers = list_layers(self.path, cancel_event=self._cancel_event)
            if self._cancel_event.is_set():
                return
            self.done.emit(layers)
        except ConversionCancelled:
            return
        except Exception as exc:
            if self._cancel_event.is_set():
                return
            self.failed.emit(f"{type(exc).__name__}: {exc}")


class CompressionThread(QThread):
    progress = pyqtSignal(object)
    log = pyqtSignal(str)
    completed = pyqtSignal(object)
    failed = pyqtSignal(str)
    cancelled = pyqtSignal()

    def __init__(self, inp: str, out: str, options: Options, hw: HardwareProfile,
                 parent=None, jobs=None):
        super().__init__(parent)
        self.inp = inp
        self.out = out
        self.options = options
        self.hw = hw
        # jobs: [(input_path, output_path, Options, layer_label_or_None), ...]
        self.jobs = jobs or [(inp, out, options, None)]
        self.current_inp = inp
        self.current_out = out
        self.current_options = options
        self.engine: Optional[CompressionEngine] = None
        self._cancel_requested = False
        self._pause_requested = False
        self.last_results = []
        self._state_lock = threading.RLock()
        self._log_lines: list[str] = []

    def _emit_log(self, message: str) -> None:
        stamp = time.strftime("%H:%M")
        lines = message.splitlines() or [""]
        stamped = f"[{stamp}] {lines[0]}"
        if len(lines) > 1:
            stamped += "\n" + "\n".join(lines[1:])
        self._log_lines.append(stamped)
        if len(self._log_lines) > 1000:
            del self._log_lines[: len(self._log_lines) - 1000]
        self.log.emit(stamped)

    def _emit_progress(self, event: dict) -> None:
        self.progress.emit(event)

    def run(self) -> None:
        try:
            total_jobs = len(self.jobs)
            if total_jobs > 1:
                self._emit_log(f"共选择 {total_jobs} 个 GDS/OAS 层，将逐层转换并压缩。")
            results = []
            for index, (jinp, jout, joptions, layer) in enumerate(self.jobs, 1):
                with self._state_lock:
                    paused = self._pause_requested
                    cancelled = self._cancel_requested
                while paused and not cancelled:
                    time.sleep(0.05)
                    with self._state_lock:
                        paused = self._pause_requested
                        cancelled = self._cancel_requested
                if cancelled:
                    self.last_results = list(results)
                    self.cancelled.emit()
                    return
                self.current_inp = jinp
                self.current_out = jout
                self.current_options = joptions
                if total_jobs > 1:
                    self._emit_log(
                        f"──── [{index}/{total_jobs}] 层 {layer} → {jout} ────"
                    )
                engine = CompressionEngine(
                    jinp,
                    jout,
                    joptions,
                    self.hw,
                    progress_cb=self._emit_progress,
                    log_cb=self._emit_log,
                )
                # Serialize engine creation with pause()/resume()/cancel() so
                # a click between "engine assigned" and "flag checked" can
                # never be overwritten by the opposite state.
                with self._state_lock:
                    self.engine = engine
                    if self._cancel_requested:
                        engine.cancel()
                    elif self._pause_requested:
                        engine.pause()
                result = engine.run()
                results.append((layer, result))
            if len(results) == 1 and results[0][0] is None:
                self.completed.emit(results[0][1])
            else:
                self.completed.emit(results)
        except EngineCancelled:
            self.last_results = list(locals().get("results", []))
            self.cancelled.emit()
        except Exception as exc:
            engine = self.engine
            stage = getattr(engine, "stage", "启动")
            diagnostics = ""
            if engine is not None and hasattr(engine, "diagnostics"):
                try:
                    diagnostics = engine.diagnostics()
                except Exception:
                    diagnostics = ""
            details = format_error_report(
                exc,
                input_path=self.current_inp,
                output_path=self.current_out,
                options=self.current_options,
                hw=self.hw,
                stage=stage,
                diagnostics=diagnostics,
                log_lines=self._log_lines,
            )
            self.failed.emit(details)
        finally:
            self._clear_gds_cache()

    @staticmethod
    def _clear_gds_cache() -> None:
        try:
            from .converter import clear_library_cache
            clear_library_cache()
        except Exception:
            pass

    def pause(self) -> None:
        with self._state_lock:
            self._pause_requested = True
            engine = self.engine
            if engine is not None:
                engine.pause()

    def resume(self) -> None:
        with self._state_lock:
            self._pause_requested = False
            engine = self.engine
            if engine is not None:
                engine.resume()

    def is_paused(self) -> bool:
        with self._state_lock:
            return self._pause_requested

    def cancel(self) -> None:
        with self._state_lock:
            self._cancel_requested = True
            self._pause_requested = False
            engine = self.engine
            if engine is not None:
                engine.cancel()


class StatCard(QFrame):
    def __init__(self, title: str, value: str = "—", parent=None):
        super().__init__(parent)
        self.setObjectName("statCard")
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(9, 6, 9, 6)
        lay.setSpacing(1)
        self.title = QLabel(title)
        self.title.setObjectName("statTitle")
        self.value = QLabel(value)
        self.value.setObjectName("statValue")
        lay.addWidget(self.title)
        lay.addWidget(self.value)

    def set_value(self, text: str) -> None:
        self.value.setText(text)


class ErrorDialog(QDialog):
    """Resizable, fully selectable/copyable error dialog.

    Qt's stock QMessageBox often truncates long diagnostics and can be awkward
    to copy on Windows.  This dialog shows the complete report in a read-only
    text editor (Ctrl+C / right-click copy / Ctrl+A work) and adds explicit
    one-click copy and save buttons.
    """

    def __init__(self, parent, title: str, message: str, log_text: str = ""):
        super().__init__(parent)
        self._message = message
        self._log_text = log_text
        self.setWindowTitle(title)
        self.setModal(True)
        self.resize(880, 620)
        layout = QVBoxLayout(self)
        header = QLabel("压缩失败。以下为完整错误信息，可直接选择复制，或使用下方按钮复制/保存：")
        header.setWordWrap(True)
        layout.addWidget(header)

        self.text_view = QPlainTextEdit(self)
        self.text_view.setReadOnly(True)
        self.text_view.setPlainText(message)
        self.text_view.setTextInteractionFlags(
            Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard
        )
        self.text_view.setLineWrapMode(QPlainTextEdit.NoWrap)
        self.text_view.setObjectName("logView")
        self.text_view.setMinimumHeight(220)
        layout.addWidget(self.text_view, 1)

        buttons = QHBoxLayout()
        self.copy_button = QPushButton("复制错误信息", self)
        self.copy_button.clicked.connect(self.copy_error)
        buttons.addWidget(self.copy_button)
        self.copy_log_button = QPushButton("复制运行日志", self)
        self.copy_log_button.setEnabled(bool(log_text))
        self.copy_log_button.clicked.connect(self.copy_log)
        buttons.addWidget(self.copy_log_button)
        self.save_button = QPushButton("保存错误报告…", self)
        self.save_button.clicked.connect(self.save_report)
        buttons.addWidget(self.save_button)
        buttons.addStretch(1)
        close_button = QPushButton("关闭", self)
        close_button.clicked.connect(self.accept)
        buttons.addWidget(close_button)
        layout.addLayout(buttons)

    def error_text(self) -> str:
        return self._message

    def copy_error(self) -> None:
        QApplication.clipboard().setText(self._message)
        self.copy_button.setText("已复制错误信息")

    def copy_log(self) -> None:
        QApplication.clipboard().setText(self._log_text)
        self.copy_log_button.setText("已复制运行日志")

    def save_report(self) -> None:
        default_name = os.path.join(
            os.path.expanduser("~"),
            f"{__app_name__}_错误报告_{time.strftime('%Y%m%d_%H%M%S')}.txt",
        )
        path, _ = QFileDialog.getSaveFileName(
            self, "保存错误报告", default_name, "文本文件 (*.txt);;所有文件 (*)"
        )
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(self._message)
        except OSError as exc:
            QMessageBox.warning(self, "保存失败", f"无法保存错误报告：\n{exc}")


class MainWindow(QMainWindow):
    def __init__(
        self,
        hw: HardwareProfile | None = None,
        startup_config_path: Optional[str] = None,
    ):
        super().__init__()
        self.hw = hw or detect_hardware()
        self._startup_config_path = startup_config_path
        self._auto_config: Optional[AutoConfig] = None
        self._auto_options: Optional[Options] = None
        self._auto_options_input = ""
        self._auto_start_pending = False
        self._auto_started = False
        self._auto_mode = False
        self._auto_config_error = ""
        self._auto_layers_ready = False
        self.thread: Optional[CompressionThread] = None
        self.result: Optional[CompressionResult] = None
        self.last_output = ""
        self._auto_output = ""
        self._closing = False
        self._cancelling = False
        self._profile_disabled_saved: dict[str, bool] = {}
        self._run_started = 0.0
        self._elapsed_timer = QTimer(self)
        self._elapsed_timer.setInterval(250)
        self._elapsed_timer.timeout.connect(self._update_elapsed_timer)
        self.last_error_text = ""
        self._layer_thread: Optional[LayerScanThread] = None
        self._layer_pending_path = ""
        self._layer_path = ""
        self._layer_generation = 0
        self._layer_loaded = False
        self.settings = QSettings("GerberSlim", "GerberSlim")
        self._run_log = RunLog()
        self._startup_config_loaded_path: Optional[str] = None

        self.setWindowTitle(f"{__app_name__} {__version__}")
        self.setMinimumSize(920, 640)
        self.resize(1020, 780)
        self.setAcceptDrops(True)
        self._build_ui()
        self._apply_style()
        self.setWindowIcon(_app_icon())
        self._load_settings()
        self._refresh_hardware_labels()
        self._init_startup_config()
        self._open_run_log()
        if self._run_log.available:
            self._append_log(f"运行日志：{self._run_log.path}")
        self._run_log.status(
            "启动",
            f"版本 {__version__} · 配置文件 "
            f"{getattr(self._auto_config, 'config_path', '未使用')}",
        )

    # ------------------------------------------------------------------
    # UI
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        root = QWidget()
        scroll = QScrollArea()
        scroll.setObjectName("mainScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setWidget(root)
        self.setCentralWidget(scroll)
        outer = QVBoxLayout(root)
        outer.setContentsMargins(14, 12, 14, 10)
        outer.setSpacing(8)

        # Files card
        files_card = QFrame()
        files_card.setObjectName("card")
        fl = QGridLayout(files_card)
        fl.setContentsMargins(12, 10, 12, 10)
        fl.setHorizontalSpacing(8)
        fl.setVerticalSpacing(6)
        lab_in = QLabel("输入文件")
        lab_in.setObjectName("fieldLabel")
        self.lab_out = QLabel("输出文件")
        self.lab_out.setObjectName("fieldLabel")
        self.input_edit = QLineEdit()
        self.input_edit.setPlaceholderText("拖入 .gbr / .ger / .gds / .oas 文件，或点击浏览")
        self.output_edit = QLineEdit()
        self.output_edit.setPlaceholderText("留空自动生成 *_compressed.gbr；GDS/OAS 另存 *_converted.gbr")
        self.btn_in = QPushButton("浏览…")
        self.btn_out = QPushButton("浏览…")
        self.btn_in.clicked.connect(self._browse_input)
        self.btn_out.clicked.connect(self._browse_output)
        fl.addWidget(lab_in, 0, 0)
        fl.addWidget(self.input_edit, 0, 1)
        fl.addWidget(self.btn_in, 0, 2)
        fl.addWidget(self.lab_out, 1, 0)
        fl.addWidget(self.output_edit, 1, 1)
        fl.addWidget(self.btn_out, 1, 2)

        # GDS/OAS layer table (hidden for Gerber input).  Checked rows are
        # exported together when 多层Gerber is checked (the default), or as
        # one independent Gerber per row when unchecked.
        self.gds_panel = QWidget()
        gl = QVBoxLayout(self.gds_panel)
        gl.setContentsMargins(0, 2, 0, 0)
        gl.setSpacing(4)
        self.gds_status = QLabel("选择 GDS/OAS 文件后读取层列表…")
        self.gds_status.setObjectName("hint")
        gl.addWidget(self.gds_status)
        self.chk_multi_layer = QCheckBox("多层Gerber")
        self.chk_multi_layer.setChecked(True)
        self.chk_multi_layer.setToolTip(
            "默认勾选：把选中的 GDS/OAS 层导出到同一个 Gerber 图纸中，"
            "图层名（%LN）使用表格中的目标 Gerber 名称；"
            "取消勾选：每个选中层分别输出一个 Gerber 文件。"
        )
        self.chk_multi_layer.toggled.connect(self._on_multi_layer_toggled)
        gl.addWidget(self.chk_multi_layer)
        self.gds_table = QTableWidget(0, 4)
        self.gds_table.setHorizontalHeaderLabels(
            ["转换", "层号", "图形定义数", "目标 Gerber 文件名"]
        )
        self.gds_table.verticalHeader().setVisible(False)
        self.gds_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.gds_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.gds_table.setMinimumHeight(96)
        self.gds_table.setMaximumHeight(210)
        self.gds_table.itemChanged.connect(self._on_gds_table_item_changed)
        header = self.gds_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(3, QHeaderView.Stretch)
        gl.addWidget(self.gds_table)
        fl.addWidget(self.gds_panel, 2, 0, 1, 3)
        self.gds_panel.setVisible(False)
        fl.setColumnStretch(1, 1)
        self.input_edit.editingFinished.connect(self._on_input_changed)
        outer.addWidget(files_card)

        # Settings / stats split
        mid = QHBoxLayout()
        mid.setSpacing(8)

        settings_card = QFrame()
        settings_card.setObjectName("card")
        sl = QVBoxLayout(settings_card)
        sl.setContentsMargins(12, 10, 12, 10)
        sl.setSpacing(6)
        sh = QLabel("压缩策略")
        sh.setObjectName("cardTitle")
        sl.addWidget(sh)

        fmt_row = QHBoxLayout()
        fmt_row.addWidget(QLabel("输出 Gerber 版本"))
        self.format_combo = QComboBox()
        for pid in PROFILE_ORDER:
            prof = PROFILES[pid]
            self.format_combo.addItem(prof.label, pid)
            self.format_combo.setItemData(
                self.format_combo.count() - 1, prof.description, Qt.ToolTipRole
            )
        self.format_combo.setToolTip(
            "选择目标 Gerber 版本；不兼容的压缩选项会自动禁用。"
        )
        self.format_combo.currentIndexChanged.connect(self._update_format_capabilities)
        fmt_row.addWidget(self.format_combo, 1)
        sl.addLayout(fmt_row)

        tol_row = QHBoxLayout()
        tol_row.addWidget(QLabel("最大几何偏差"))
        self.tol_spin = QDoubleSpinBox()
        self.tol_spin.setRange(0.0, 100.0)
        self.tol_spin.setDecimals(3)
        self.tol_spin.setSingleStep(0.01)
        self.tol_spin.setValue(0.5)
        self.tol_spin.setSuffix(" µm")
        tol_row.addWidget(self.tol_spin, 1)
        sl.addLayout(tol_row)

        self.chk_lines = QCheckBox("折线/共线点简化")
        self.chk_arcs = QCheckBox("圆弧拟合（G02/G03）")
        self.chk_circles = QCheckBox("识别整圆（C 光圈）")
        self.chk_flashes = QCheckBox("标准光圈闪光（C/P/R/O）")
        self.chk_strokes = QCheckBox("胶囊笔画还原为 D 码线")
        self.chk_merged = QCheckBox("合并图形等宽笔画还原")
        self.chk_compat = QCheckBox("兼容模式（慢）")
        self.chk_package_safe = QCheckBox("封装安全模式（严格/低压缩）")
        self.chk_macro_safe = QCheckBox("封装图纸禁用逐图形宏（可选）")
        self.chk_package_group = QCheckBox("重复封装整包宏分组")
        checks = QGridLayout()
        checks.setHorizontalSpacing(14)
        checks.setVerticalSpacing(6)
        checks.addWidget(self.chk_lines, 0, 0)
        checks.addWidget(self.chk_arcs, 0, 1)
        checks.addWidget(self.chk_circles, 1, 0)
        checks.addWidget(self.chk_flashes, 1, 1)
        checks.addWidget(self.chk_strokes, 2, 0)
        checks.addWidget(self.chk_merged, 2, 1)
        checks.addWidget(self.chk_compat, 3, 0)
        checks.addWidget(self.chk_package_safe, 3, 1)
        checks.addWidget(self.chk_macro_safe, 4, 0)
        checks.addWidget(self.chk_package_group, 4, 1)
        sl.addLayout(checks)
        for cb in (self.chk_lines, self.chk_arcs, self.chk_circles, self.chk_flashes,
                   self.chk_strokes, self.chk_merged, self.chk_compat,
                   self.chk_package_safe):
            cb.setChecked(False)
        self.chk_macro_safe.setChecked(False)
        self.chk_package_group.setChecked(True)
        for cb in (self.chk_lines, self.chk_arcs, self.chk_circles, self.chk_flashes,
                   self.chk_strokes, self.chk_merged):
            cb.setChecked(True)
        self._option_checkboxes = {
            "simplify_lines": self.chk_lines,
            "fit_arcs": self.chk_arcs,
            "fit_circles": self.chk_circles,
            "flash_circles": self.chk_flashes,
            "recover_capsules": self.chk_strokes,
            "recover_merged_strokes": self.chk_merged,
        }
        self.chk_flashes.setToolTip(
            "整圆、规则多边形、矩形和长圆孔使用标准 C/P/R/O 光圈闪光"
        )
        self.chk_strokes.setToolTip("圆形端帽的单段笔画还原为 D01 圆形光圈线")
        self.chk_merged.setToolTip(
            "从整面 Merge 的复杂多边形中提取高收益多段等宽路径；\n"
            "还原结果会逐点校验边界偏差不超过几何容差，超限则保留原始区域"
        )
        self.chk_package_safe.setToolTip(
            "默认关闭：保留 V23 的高压缩路径。\n"
            "开启后每个封装只输出一个复合宏 Flash 或整包 G36，严格保证封装计数，但压缩率较低。"
        )
        self.chk_package_group.setToolTip(
            "默认开启：完整几何复用 ≥3 次且更省字节的 Package_* 封装生成整包复合宏，\n"
            "每包只输出一条 D03；关闭后完全沿用 V23 逐图形逻辑。"
        )
        self.chk_macro_safe.setToolTip(
            "默认关闭：保持 V23 逐图形压缩率（重复封装仍会整包宏分组）。\n"
            "开启后在含 Package_* 的图纸中禁用逐图形宏化，保留 C 闪光/G36，\n"
            "可降低封装计数风险，但矩形类图纸可能变大。"
        )


        adv = QGroupBox("资源（自动优先）")
        adv.setObjectName("advGroup")
        adv.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
        adv.setMaximumHeight(160)
        ag = QGridLayout(adv)
        ag.setContentsMargins(8, 8, 8, 8)
        ag.setHorizontalSpacing(8)
        ag.setVerticalSpacing(4)
        ag.addWidget(QLabel("并行进程"), 0, 0)
        self.workers_combo = QComboBox()
        self.workers_combo.setMaximumWidth(260)
        self.workers_combo.setToolTip("自动：根据逻辑 CPU、物理核和可用内存分配")
        for value in (0, 1, 2, 4, 6, 8, 12, 16, 24, 32, 48, 60):
            self.workers_combo.addItem(
                f"自动（{self.hw.workers} 进程）" if value == 0 else f"{value} 进程", value
            )
        ag.addWidget(self.workers_combo, 0, 1)
        ag.addWidget(QLabel("内存预算"), 1, 0)
        self.mem_combo = QComboBox()
        self.mem_combo.setMaximumWidth(260)
        for value in (0, 1, 2, 4, 6, 8, 12, 16, 24, 32, 48, 64, 96, 128):
            self.mem_combo.addItem(
                f"自动（{self.hw.memory_budget_gb:.1f} GB）" if value == 0 else f"{value} GB", value
            )
        ag.addWidget(self.mem_combo, 1, 1)
        ag.addWidget(QLabel("分块大小"), 2, 0)
        self.chunk_combo = QComboBox()
        self.chunk_combo.setMaximumWidth(260)
        for value in (0, 4, 8, 16, 24, 32, 48, 64, 96, 128):
            self.chunk_combo.addItem(
                f"自动（{self.hw.chunk_size_mb} MB）" if value == 0 else f"{value} MB", value
            )
        ag.addWidget(self.chunk_combo, 2, 1)
        ag.setColumnStretch(0, 1)
        self.hw_detail = QLabel("")
        self.hw_detail.setObjectName("hint")
        self.hw_detail.setWordWrap(True)
        ag.addWidget(self.hw_detail, 3, 0, 1, 2)
        sl.addWidget(adv)
        sl.addStretch(1)
        mid.addWidget(settings_card, 3)

        right = QVBoxLayout()
        right.setSpacing(8)

        action_card = QFrame()
        action_card.setObjectName("card")
        action_card.setMinimumHeight(165)
        al = QVBoxLayout(action_card)
        al.setContentsMargins(12, 10, 12, 10)
        al.setSpacing(6)
        at = QLabel("运行")
        at.setObjectName("cardTitle")
        al.addWidget(at)
        self.start_btn = QPushButton("开始压缩")
        self.start_btn.setObjectName("primaryButton")
        self.start_btn.setMinimumHeight(36)
        self.start_btn.clicked.connect(lambda: self._start())
        self.cancel_btn = QPushButton("取消")
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.clicked.connect(self._cancel)
        self.pause_btn = QPushButton("暂停")
        self.pause_btn.setEnabled(False)
        self.pause_btn.setToolTip("暂停/恢复当前转换或压缩任务（关闭软件后不保留暂停状态）")
        self.pause_btn.clicked.connect(self._toggle_pause)
        self.open_btn = QPushButton("打开输出位置")
        self.open_btn.setEnabled(False)
        self.open_btn.clicked.connect(self._open_output)
        al.addWidget(self.start_btn)
        row = QHBoxLayout()
        row.addWidget(self.pause_btn)
        row.addWidget(self.cancel_btn)
        row.addWidget(self.open_btn)
        al.addLayout(row)

        self.progress = QProgressBar()
        self.progress.setRange(0, 1000)
        self.progress.setValue(0)
        self.progress.setFormat("%p%")
        self.progress.setMinimumHeight(16)
        al.addWidget(self.progress)
        right.addWidget(action_card)

        stats_card = QFrame()
        stats_card.setObjectName("card")
        stl = QVBoxLayout(stats_card)
        stl.setContentsMargins(10, 8, 10, 8)
        stl.setSpacing(6)
        st = QLabel("压缩结果")
        st.setObjectName("cardTitle")
        stl.addWidget(st)
        grid = QGridLayout()
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(8)
        self.card_in = StatCard("输入")
        self.card_out = StatCard("输出")
        self.card_ratio = StatCard("体积缩减")
        self.card_time = StatCard("用时")
        self.card_shapes = StatCard("闪光 / 笔画")
        self.card_arcs = StatCard("圆弧 / 轮廓")
        self.card_version = StatCard("Gerber 版本")
        grid.addWidget(self.card_in, 0, 0)
        grid.addWidget(self.card_out, 0, 1)
        grid.addWidget(self.card_ratio, 0, 2)
        grid.addWidget(self.card_time, 1, 0)
        grid.addWidget(self.card_shapes, 1, 1)
        grid.addWidget(self.card_arcs, 1, 2)
        grid.addWidget(self.card_version, 2, 0, 1, 3)
        stl.addLayout(grid)
        right.addWidget(stats_card)
        right.addStretch(1)
        mid.addLayout(right, 2)
        outer.addLayout(mid, 1)

        # Log
        log_card = QFrame()
        log_card.setObjectName("card")
        ll = QVBoxLayout(log_card)
        ll.setContentsMargins(10, 8, 10, 8)
        ll.setSpacing(4)
        lh = QHBoxLayout()
        lt = QLabel("运行日志")
        lt.setObjectName("cardTitle")
        lh.addWidget(lt)
        lh.addStretch(1)
        self.engine_label = QLabel("引擎待机")
        self.engine_label.setObjectName("hint")
        lh.addWidget(self.engine_label)
        self.copy_log_btn = QPushButton("复制日志")
        self.copy_log_btn.setToolTip("复制完整运行日志到剪贴板")
        self.copy_log_btn.clicked.connect(self._copy_log)
        lh.addWidget(self.copy_log_btn)
        ll.addLayout(lh)
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(3000)
        self.log_view.setMinimumHeight(80)
        self.log_view.setObjectName("logView")
        ll.addWidget(self.log_view)
        log_card.setMinimumHeight(120)
        log_card.setMaximumHeight(150)
        outer.addWidget(log_card, 0)

        footer = QLabel("流式内存控制 · 多进程几何并行 · 原子写入 · 不修改源文件")
        footer.setObjectName("footer")
        footer.setAlignment(Qt.AlignRight)
        outer.addWidget(footer)

        self._apply_hardware_defaults()

    def _apply_style(self) -> None:
        assets = _assets_dir().as_posix()
        self.setStyleSheet(
            """
            QMainWindow, QWidget {
                background: #ffffff;
                color: #203040;
                font-family: "Microsoft YaHei UI", "Noto Sans CJK SC", "Segoe UI", sans-serif;
                font-size: 9pt;
            }
            QScrollArea#mainScroll { background: #ffffff; border: none; }
            QScrollArea#mainScroll > QWidget > QWidget { background: #ffffff; }
            QFrame#card {
                background: #ffffff; border: 1px solid #d8e0e8; border-radius: 5px;
            }
            QLabel#cardTitle { font-size: 10pt; font-weight: 600; color: #1b3449; }
            QLabel#fieldLabel { color: #4f6072; }
            QLabel#hint { color: #6b7c8e; font-size: 8.4pt; }
            QLabel#footer { color: #8a98a8; font-size: 8pt; }
            QLabel#statTitle { color: #6f8092; font-size: 7.8pt; }
            QLabel#statValue { color: #172b3e; font-size: 10.5pt; font-weight: 600; }
            QFrame#statCard { background: #f8fafc; border: 1px solid #e0e6ec; border-radius: 4px; }
            QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox {
                background: #ffffff; border: 1px solid #c9d4df; border-radius: 3px;
                padding: 3px 6px; selection-background-color: #cfe3f5;
                selection-color: #13283c;
            }
            QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus {
                border: 1px solid #4d86b8;
            }
            QComboBox { padding-right: 22px; }
            QComboBox::drop-down {
                subcontrol-origin: padding; subcontrol-position: top right;
                width: 20px; border-left: 1px solid #d5dee7; background: #f8fafc;
            }
            QComboBox::down-arrow {
                image: url("__ASSETS__/chevron-down.svg"); width: 12px; height: 8px;
            }
            QComboBox QAbstractItemView {
                background: #ffffff; color: #203040; selection-background-color: #e4eef8;
                border: 1px solid #c9d4df;
            }
            QDoubleSpinBox::up-button {
                subcontrol-origin: border; subcontrol-position: top right;
                width: 17px; border-left: 1px solid #d5dee7;
                border-bottom: 1px solid #eef2f6; background: #f8fafc;
            }
            QDoubleSpinBox::down-button {
                subcontrol-origin: border; subcontrol-position: bottom right;
                width: 17px; border-left: 1px solid #d5dee7; background: #f8fafc;
            }
            QDoubleSpinBox::up-arrow {
                image: url("__ASSETS__/chevron-up.svg"); width: 8px; height: 6px;
            }
            QDoubleSpinBox::down-arrow {
                image: url("__ASSETS__/chevron-small-down.svg"); width: 8px; height: 6px;
            }
            QPushButton {
                background: #ffffff; border: 1px solid #c4d0dc; border-radius: 4px;
                padding: 4px 8px; color: #263b50;
            }
            QPushButton:hover { background: #f1f6fb; border-color: #86a8c7; }
            QPushButton:disabled { color: #9aa8b6; background: #f5f7f9; border-color: #e2e7ed; }
            QPushButton#primaryButton {
                background: #17679e; border: 1px solid #17679e; color: #ffffff;
                font-weight: 600; font-size: 9.5pt;
            }
            QPushButton#primaryButton:hover { background: #12547f; border-color: #12547f; }
            QPushButton#primaryButton:disabled { background: #a9bdcd; border-color: #a9bdcd; }
            QCheckBox { spacing: 7px; color: #31475b; }
            QGroupBox#advGroup {
                border: 1px solid #d8e0e8; border-radius: 4px; margin-top: 9px;
                padding-top: 8px; color: #40556a;
            }
            QGroupBox#advGroup::title { subcontrol-origin: margin; left: 9px; padding: 0 4px; }
            QProgressBar {
                background: #eef2f6; border: 1px solid #d3dde6; border-radius: 3px;
                text-align: center; color: #25445f; font-size: 8.5pt;
            }
            QProgressBar::chunk { background: #2f7fb5; border-radius: 2px; }
            QPlainTextEdit#logView {
                background: #fbfcfd; border: 1px solid #d8e0e8; border-radius: 4px;
                color: #3a4d60; font-family: "Cascadia Mono", "Consolas", "DejaVu Sans Mono", monospace;
                font-size: 8pt;
            }
            QScrollBar:vertical { background: #f1f4f7; width: 10px; margin: 0; }
            QScrollBar::handle:vertical { background: #b8c6d4; min-height: 30px; border-radius: 4px; }
            QScrollBar::handle:vertical:hover { background: #9fb1c2; }
            QToolTip { background: #ffffff; color: #203040; border: 1px solid #b9c8d6; padding: 4px; }
            """.replace("__ASSETS__", assets)
        )

    def _apply_hardware_defaults(self) -> None:
        hw = self.hw
        self.workers_combo.setCurrentIndex(0)
        self.mem_combo.setCurrentIndex(0)
        self.chunk_combo.setCurrentIndex(0)
        self.hw_detail.setText(
            f"自动：{hw.workers} 进程 · 内存 {hw.memory_budget_gb:.1f} GB · 分块 {hw.chunk_size_mb} MB"
        )

    def _refresh_hardware_labels(self) -> None:
        hw = self.hw
        self.hw_detail.setText(
            f"自动：{hw.workers} 进程 · 内存 {hw.memory_budget_gb:.1f} GB · "
            f"分块 {hw.chunk_size_mb} MB"
        )

    @staticmethod
    def _set_combo(combo: QComboBox, value) -> None:
        idx = combo.findData(value)
        combo.setCurrentIndex(idx if idx >= 0 else 0)

    def _format_profile_id(self) -> str:
        return str(self.format_combo.currentData() or DEFAULT_PROFILE_ID)

    def _format_option_disabled(self, option: str) -> bool:
        try:
            return option in get_profile(self._format_profile_id()).disabled_options
        except Exception:
            return False

    def _update_format_capabilities(self, *_args) -> None:
        try:
            prof = get_profile(self._format_profile_id())
        except Exception:
            return
        disabled = set(prof.disabled_options)
        busy = hasattr(self, "start_btn") and not self.start_btn.isEnabled()
        for opt, cb in getattr(self, "_option_checkboxes", {}).items():
            if busy:
                cb.setEnabled(False)
                continue
            if opt in disabled:
                if opt not in self._profile_disabled_saved:
                    self._profile_disabled_saved[opt] = cb.isChecked()
                if cb.isChecked():
                    cb.setChecked(False)
                cb.setEnabled(False)
                cb.setToolTip(
                    f"当前输出格式“{prof.short_label}”不支持该压缩方式，已禁用"
                )
            else:
                cb.setEnabled(True)
                if opt in self._profile_disabled_saved:
                    cb.setChecked(bool(self._profile_disabled_saved.pop(opt)))
                if opt == "flash_circles":
                    cb.setToolTip(
                        "整圆、规则多边形、矩形和长圆孔使用标准 C/P/R/O 光圈闪光"
                    )
                else:
                    cb.setToolTip("")
        if hasattr(self, "format_combo"):
            self.format_combo.setToolTip(prof.description)

    # ------------------------------------------------------------------
    # Startup JSON configuration (next to executable / project root)
    # ------------------------------------------------------------------
    def _init_startup_config(self) -> None:
        """Load an optional JSON next to the executable and auto-configure.

        No JSON or an unreadable JSON file leaves every widget at its normal
        default/persisted state.  A valid JSON selects the drawing, layers,
        all compression options and (by default) starts compression.
        """
        path = self._startup_config_path
        if path is None:
            try:
                path = find_startup_config(_software_dir())
            except Exception:
                path = None
        if not path:
            return
        self._startup_config_loaded_path = path
        try:
            cfg = load_startup_config(path)
        except Exception as exc:
            self._auto_config_error = str(exc)
            try:
                self._append_log(
                    f"启动配置 {path} 无效，保持默认状态：{exc}"
                )
            except Exception:
                pass
            return
        self._auto_config = cfg
        self._auto_start_pending = bool(cfg.auto_start)
        self._append_log(f"加载启动配置：{cfg.config_path}")
        self._auto_options_input = cfg.input_path
        self._apply_auto_config_to_ui(cfg)

    def _open_run_log(self) -> None:
        protected = [
            self._startup_config_path,
            self._startup_config_loaded_path,
            self.input_edit.text().strip(),
            self.output_edit.text().strip(),
        ]
        cfg = self._auto_config
        if cfg is not None:
            protected.extend([
                cfg.config_path, cfg.input_path, cfg.output_path,
                cfg.output_dir,
            ])
        for raw in list(protected):
            if not raw:
                continue
            path = os.path.abspath(str(raw))
            root, ext = os.path.splitext(path)
            protected.extend([
                root + "_converted.gbr",
                root + "_compressed" + (ext or ".gbr"),
            ])
        self._run_log.update_protected(protected)
        self._run_log.open()

    @staticmethod
    def _set_combo_arbitrary(combo, value, label) -> None:
        for i in range(combo.count()):
            data = combo.itemData(i)
            try:
                if data == value or float(data) == float(value):
                    combo.setCurrentIndex(i)
                    return
            except Exception:
                pass
        combo.addItem(label, value)
        combo.setCurrentIndex(combo.count() - 1)

    def _apply_auto_config_to_ui(self, cfg: AutoConfig) -> None:
        opts = cfg.options
        self._auto_options = opts
        self.chk_multi_layer.setChecked(bool(cfg.multi_layer))
        # Format first: capability rules are derived from the selected profile.
        self._set_combo(self.format_combo, opts.output_format)
        self._update_format_capabilities()
        try:
            self.tol_spin.setRange(0.0, max(100.0, float(opts.tolerance_um)))
        except Exception:
            pass
        self.tol_spin.setValue(float(opts.tolerance_um))
        self.chk_lines.setChecked(bool(opts.simplify_lines))
        self.chk_arcs.setChecked(bool(opts.fit_arcs))
        self.chk_circles.setChecked(bool(opts.fit_circles))
        self.chk_flashes.setChecked(bool(opts.flash_circles))
        self.chk_strokes.setChecked(bool(opts.recover_capsules))
        self.chk_merged.setChecked(bool(opts.recover_merged_strokes))
        self.chk_compat.setChecked(not bool(opts.fast_mode))
        self.chk_package_safe.setChecked(bool(getattr(opts, "package_safe", False)))
        self.chk_macro_safe.setChecked(bool(getattr(opts, "macro_safe", False)))
        self.chk_package_group.setChecked(
            bool(getattr(opts, "package_group", True))
        )
        self._profile_disabled_saved.clear()
        self._update_format_capabilities()
        self._set_combo_arbitrary(
            self.workers_combo, int(opts.workers),
            f"{int(opts.workers)} 进程" if opts.workers else
            f"自动（{self.hw.workers} 进程）",
        )
        mem = float(opts.memory_limit_gb)
        self._set_combo_arbitrary(
            self.mem_combo, mem,
            f"{mem:g} GB" if mem else f"自动（{self.hw.memory_budget_gb:.1f} GB）",
        )
        chunk = opts.chunk_size_mb
        try:
            chunk_key = int(chunk) if float(chunk) == int(float(chunk)) else float(chunk)
        except Exception:
            chunk_key = chunk
        self._set_combo_arbitrary(
            self.chunk_combo, chunk_key,
            f"{float(chunk):g} MB" if chunk else f"自动（{self.hw.chunk_size_mb} MB）",
        )
        # Now select the input drawing; GDS/OAS layer list loads asynchronously.
        self.input_edit.setText(cfg.input_path)
        self._on_input_changed()
        if not is_gds_input(cfg.input_path):
            if cfg.output_path:
                self.output_edit.setText(cfg.output_path)
            if cfg.auto_start:
                QTimer.singleShot(0, self._start_auto_if_ready)
        else:
            if cfg.output_path:
                self.output_edit.setText(cfg.output_path)
                self._auto_output = ""
            if self._layer_loaded:
                self._apply_auto_layers_to_table(cfg)
                if cfg.auto_start:
                    QTimer.singleShot(0, self._start_auto_if_ready)

    def _sync_auto_gds_output_display(self, cfg: AutoConfig) -> None:
        if not cfg.multi_layer:
            return
        inp = cfg.input_path
        base_input_dir = os.path.dirname(os.path.abspath(inp))
        stem = Path(inp).stem

        def resolve_raw(raw: str) -> str:
            expanded = os.path.expanduser(os.path.expandvars(str(raw)))
            if os.path.isabs(expanded):
                return os.path.normpath(expanded)
            if cfg.output_dir is not None:
                return os.path.normpath(os.path.join(cfg.output_dir, expanded))
            if os.path.dirname(expanded):
                return os.path.normpath(os.path.join(cfg.base_dir, expanded))
            return os.path.normpath(os.path.join(base_input_dir, expanded))

        if cfg.output_path:
            target = os.path.normpath(cfg.output_path)
        else:
            if cfg.layers is not None:
                layers = list(cfg.layers)
            else:
                layers = []
                for row in range(self.gds_table.rowCount()):
                    item = self.gds_table.item(row, 1)
                    if item is not None:
                        try:
                            layers.append(int(item.text()))
                        except ValueError:
                            pass
            if len(layers) == 1:
                layer = layers[0]
                raw = cfg.layer_outputs.get(layer)
                if raw:
                    target = resolve_raw(raw)
                else:
                    target = os.path.join(
                        cfg.output_dir or base_input_dir,
                        f"{stem}_L{layer}.gbr",
                    )
            else:
                target = os.path.join(
                    cfg.output_dir or base_input_dir,
                    f"{stem}_compressed.gbr",
                )
        if not os.path.splitext(target)[1]:
            target += ".gbr"
        self.output_edit.setText(os.path.normpath(target))
        self._auto_output = ""

    def _apply_auto_layers_to_table(self, cfg: AutoConfig) -> None:
        if self.gds_table.rowCount() == 0:
            return
        wanted = None if cfg.layers is None else set(cfg.layers)
        for row in range(self.gds_table.rowCount()):
            layer_item = self.gds_table.item(row, 1)
            if layer_item is None:
                continue
            try:
                layer = int(layer_item.text())
            except ValueError:
                continue
            chk = self.gds_table.item(row, 0)
            if chk is not None:
                chk.setCheckState(
                    Qt.Checked if wanted is None or layer in wanted else Qt.Unchecked
                )
            edit = self.gds_table.cellWidget(row, 3)
            if edit is not None and layer in cfg.layer_outputs:
                raw = cfg.layer_outputs[layer]
                # Cell shows only the name (no .gbr suffix); absolute/custom
                # directories are resolved by the auto job builder below.
                display = _display_layer_name(raw)
                if display:
                    edit.setText(display)
        self._sync_auto_gds_output_display(cfg)
        self._auto_layers_ready = True

    def _start_auto_if_ready(self) -> None:
        cfg = self._auto_config
        if cfg is None or not cfg.auto_start or self._auto_started:
            return
        if self.thread is not None and self.thread.isRunning():
            return
        if is_gds_input(cfg.input_path) and not self._layer_loaded:
            return
        self._auto_started = True
        self._start(auto_config=cfg)

    def _auto_log_error(self, message: str) -> None:
        self._append_log("自动配置：" + message)
        self.engine_label.setText("自动配置失败（详见日志）")
        self.engine_label.setToolTip(message)

    def _build_auto_gds_jobs(self, cfg: AutoConfig, options: Options, inp: str):
        if not self._layer_loaded or self.gds_table.rowCount() == 0:
            self._auto_log_error("GDS/OAS 层列表读取失败或尚未完成")
            return None
        available: list[int] = []
        for row in range(self.gds_table.rowCount()):
            layer_item = self.gds_table.item(row, 1)
            if layer_item is None:
                continue
            try:
                available.append(int(layer_item.text()))
            except ValueError:
                continue
        if cfg.layers is None:
            layers = available
        else:
            missing = [x for x in cfg.layers if x not in set(available)]
            if missing:
                self._auto_log_error(
                    "配置的图层在图纸中不存在：" + ",".join(str(x) for x in missing)
                )
                return None
            layers = list(cfg.layers)
        if not layers:
            self._auto_log_error("未选择任何 GDS/OAS 图层")
            return None
        base_input_dir = os.path.dirname(os.path.abspath(inp))
        stem = Path(inp).stem
        reserved: dict[str, str] = {
            os.path.abspath(inp).casefold(): "输入文件"
        }

        def resolve_raw(raw: str) -> str:
            expanded = os.path.expanduser(os.path.expandvars(str(raw)))
            if os.path.isabs(expanded):
                return os.path.normpath(expanded)
            if cfg.output_dir is not None:
                return os.path.normpath(os.path.join(cfg.output_dir, expanded))
            if os.path.dirname(expanded):
                return os.path.normpath(os.path.join(cfg.base_dir, expanded))
            return os.path.normpath(os.path.join(base_input_dir, expanded))

        def ensure_gbr(target: str) -> str:
            if not os.path.splitext(target)[1]:
                target += ".gbr"
            return target

        if cfg.multi_layer:
            mapping_raw: list[tuple[int, str]] = []
            for layer in layers:
                raw = cfg.layer_outputs.get(layer)
                if raw:
                    name = _display_layer_name(str(raw))
                    if not name:
                        self._auto_log_error(
                            f"第 {layer} 层配置的目标名称为空：{raw!r}"
                        )
                        return None
                else:
                    name = f"{stem}_L{layer}"
                mapping_raw.append((layer, name))
            try:
                mapping = normalize_layer_specs(mapping_raw)
            except LayerSpecError as exc:
                self._auto_log_error(str(exc))
                return None
            if (len(mapping) > 1
                    and get_profile(options.output_format).id != "custom"):
                self._auto_log_error("多层 Gerber 仅支持自定义RS-274X 输出格式")
                return None
            if cfg.output_path:
                target = os.path.normpath(cfg.output_path)
            elif len(mapping) == 1:
                layer = mapping[0][0]
                raw = cfg.layer_outputs.get(layer)
                if raw:
                    target = resolve_raw(raw)
                else:
                    target = os.path.normpath(os.path.join(
                        cfg.output_dir or base_input_dir,
                        mapping[0][1] + ".gbr",
                    ))
            else:
                target = os.path.normpath(os.path.join(
                    cfg.output_dir or base_input_dir,
                    f"{stem}_compressed.gbr",
                ))
            target = ensure_gbr(target)
            target_abs = os.path.abspath(target)
            key = target_abs.casefold()
            if key in reserved:
                self._auto_log_error(
                    f"多层 Gerber 输出路径与{reserved[key]}冲突：{target_abs}"
                )
                return None
            converted = os.path.abspath(_predicted_converted_path(target_abs)).casefold()
            if converted in reserved:
                self._auto_log_error(
                    f"多层 Gerber 转换中间文件与{reserved[converted]}冲突：{converted}"
                )
                return None
            if os.path.exists(target_abs) and not cfg.overwrite:
                self._auto_log_error(
                    "输出文件已存在且 overwrite=false：" + target_abs
                )
                return None
            return [(
                inp, target_abs,
                replace(
                    options,
                    gds_layers=",".join(str(x) for x in layers),
                    gds_layer_names=mapping,
                ),
                None,
            )]

        jobs = []
        existing = []
        for layer in layers:
            raw = cfg.layer_outputs.get(layer)
            if raw:
                target = resolve_raw(raw)
            elif cfg.output_path:
                if len(layers) == 1:
                    target = os.path.normpath(cfg.output_path)
                else:
                    root, ext = os.path.splitext(cfg.output_path)
                    target = os.path.normpath(
                        f"{root}_L{layer}{ext or '.gbr'}"
                    )
            else:
                name = f"{stem}_L{layer}.gbr"
                target = os.path.normpath(
                    os.path.join(cfg.output_dir or base_input_dir, name)
                )
            target = ensure_gbr(target)
            key = target.casefold()
            if key in reserved:
                self._auto_log_error(
                    f"第 {layer} 层输出路径冲突：{target}"
                )
                return None
            converted = os.path.abspath(_predicted_converted_path(target)).casefold()
            if converted in reserved:
                self._auto_log_error(
                    f"第 {layer} 层转换中间文件路径冲突：{converted}"
                )
                return None
            reserved[key] = f"层 {layer} 输出"
            if converted != key:
                reserved[converted] = f"层 {layer} 转换文件"
            if os.path.exists(target):
                existing.append(target)
            jobs.append((
                inp, target,
                replace(options, gds_layers=str(layer)), layer,
            ))
        if existing and not cfg.overwrite:
            self._auto_log_error(
                "输出文件已存在且 overwrite=false：" + existing[0]
            )
            return None
        if len(jobs) > 1:
            jobs = [
                (a, b, replace(c, keep_gds_library=True), d)
                for a, b, c, d in jobs
            ]
        return jobs

    def _load_settings(self) -> None:
        tol = self.settings.value("tolerance_v2", 0.5, type=float)
        self.tol_spin.setValue(float(tol))
        self.chk_lines.setChecked(self.settings.value("lines", True, type=bool))
        self.chk_arcs.setChecked(self.settings.value("arcs", True, type=bool))
        self.chk_circles.setChecked(self.settings.value("circles", True, type=bool))
        self.chk_flashes.setChecked(self.settings.value("flashes", True, type=bool))
        self.chk_strokes.setChecked(self.settings.value("strokes", True, type=bool))
        self.chk_merged.setChecked(self.settings.value("merged_strokes", True, type=bool))
        self.chk_compat.setChecked(self.settings.value("compat", False, type=bool))
        self.chk_package_safe.setChecked(
            self.settings.value("package_safe", False, type=bool)
        )
        self.chk_macro_safe.setChecked(
            self.settings.value("macro_safe", False, type=bool)
        )
        self.chk_package_group.setChecked(
            self.settings.value("package_group", True, type=bool)
        )
        fmt = self.settings.value("output_format", DEFAULT_PROFILE_ID, type=str)
        if fmt not in PROFILES:
            fmt = DEFAULT_PROFILE_ID
        self._set_combo(self.format_combo, fmt)
        self._update_format_capabilities()
        self._set_combo(self.workers_combo, self.settings.value("workers", 0, type=int))
        self._set_combo(self.mem_combo, self.settings.value("memory", 0, type=int))
        self._set_combo(self.chunk_combo, self.settings.value("chunk", 0, type=int))

    def _save_settings(self) -> None:
        self.settings.setValue("tolerance_v2", self.tol_spin.value())
        self.settings.setValue("lines", self.chk_lines.isChecked())
        self.settings.setValue("arcs", self.chk_arcs.isChecked())
        self.settings.setValue("circles", self.chk_circles.isChecked())
        self.settings.setValue("flashes", self.chk_flashes.isChecked())
        self.settings.setValue("strokes", self.chk_strokes.isChecked())
        self.settings.setValue("merged_strokes", self.chk_merged.isChecked())
        self.settings.setValue("compat", self.chk_compat.isChecked())
        self.settings.setValue("package_safe", self.chk_package_safe.isChecked())
        self.settings.setValue("macro_safe", self.chk_macro_safe.isChecked())
        self.settings.setValue(
            "package_group", self.chk_package_group.isChecked()
        )
        self.settings.setValue("output_format", self._format_profile_id())
        self.settings.setValue("workers", self.workers_combo.currentData())
        self.settings.setValue("memory", self.mem_combo.currentData())
        self.settings.setValue("chunk", self.chunk_combo.currentData())

    # ------------------------------------------------------------------
    # File handling
    # ------------------------------------------------------------------
    def _browse_input(self) -> None:
        if self.thread is not None and self.thread.isRunning():
            return
        path, _ = QFileDialog.getOpenFileName(
            self, "选择输入文件", _software_dir(),
            "Gerber / GDS / OAS (*.gbr *.ger *.art *.pho *.gtl *.gbl *.gko *.gts *.gbs *.gds *.gds2 *.gdsii *.oas *.oasis);;所有文件 (*)",
        )
        if path:
            self.input_edit.setText(path)
            self._on_input_changed()

    def _browse_output(self) -> None:
        start_dir = _software_dir()
        path, _ = QFileDialog.getSaveFileName(
            self, "选择输出文件", start_dir,
            "Gerber (*.gbr *.ger);;所有文件 (*)",
        )
        if path:
            self.output_edit.setText(path)

    def _clear_library_cache(self, blocking: bool = True) -> None:
        try:
            from .converter import clear_library_cache
            clear_library_cache(blocking=blocking)
        except Exception:
            pass

    def _start_layer_scan(self, path: str) -> None:
        if self._layer_thread is not None and self._layer_thread.isRunning():
            # Older scan is superseded: signal cancellation.  If it is inside
            # gdstk's C decoder it stops right after decoding; otherwise it
            # stops at the next cell iteration.
            self._layer_thread.cancel()
        self._layer_generation += 1
        self._layer_path = path
        self._layer_loaded = False
        self._layer_pending_path = path
        self.gds_table.setRowCount(0)
        self.gds_status.setText("正在读取 GDS/OAS 层列表…")
        self._append_log("正在读取 GDS/OAS 层列表…")
        # Serialize scans: a huge GDS/OAS decode can take a while, and spawning
        # overlapping scans would duplicate memory use and race the one-entry
        # library cache.  The newest path wins as soon as the active scan ends.
        if self._layer_thread is None or not self._layer_thread.isRunning():
            self._launch_pending_layer_scan()

    def _launch_pending_layer_scan(self) -> None:
        path = self._layer_pending_path
        if not path:
            return
        self._layer_pending_path = ""
        gen = self._layer_generation
        thread = LayerScanThread(path, self)
        thread.done.connect(
            lambda layers, p=path, g=gen: self._on_layers_done(p, g, layers)
        )
        thread.failed.connect(
            lambda message, p=path, g=gen: self._on_layers_failed(p, g, message)
        )
        thread.finished.connect(lambda t=thread: self._on_layer_thread_finished(t))
        self._layer_thread = thread
        thread.start()

    def _on_layer_thread_finished(self, thread: "LayerScanThread") -> None:
        if self._layer_thread is thread:
            self._layer_thread = None
        try:
            thread.deleteLater()
        except Exception:
            pass
        if self._closing:
            self._layer_pending_path = ""
            self._clear_library_cache(blocking=False)
            self._maybe_close_when_idle()
            return
        if self._layer_pending_path:
            self._launch_pending_layer_scan()
        elif not self._layer_path:
            # A superseded GDS scan may have populated the library cache just
            # before its result was ignored; release it when no GDS is active.
            self._clear_library_cache(blocking=False)

    def _on_layers_done(self, path: str, gen: int, layers) -> None:
        if gen != self._layer_generation or path != self._layer_path:
            return
        self.gds_table.setRowCount(len(layers))
        stem = Path(path).stem
        for row, (layer, count) in enumerate(layers):
            chk = QTableWidgetItem()
            chk.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled)
            chk.setCheckState(Qt.Checked)
            layer_item = QTableWidgetItem(str(layer))
            layer_item.setFlags(Qt.ItemIsEnabled)
            count_item = QTableWidgetItem(f"{count:,}")
            count_item.setFlags(Qt.ItemIsEnabled)
            edit = QLineEdit(f"{stem}_L{layer}")
            edit.setToolTip(
                "该层的目标 Gerber 名称（不含 .gbr，输出时自动补后缀）；"
                "多层Gerber 勾选时作为合并图纸中的图层名，取消勾选时作为单独输出文件名"
            )
            edit.editingFinished.connect(
                lambda e=edit: self._normalize_gds_layer_edit(e)
            )
            self.gds_table.setItem(row, 0, chk)
            self.gds_table.setItem(row, 1, layer_item)
            self.gds_table.setItem(row, 2, count_item)
            self.gds_table.setCellWidget(row, 3, edit)
        self._layer_loaded = True
        self._update_gds_status()
        self._append_log(f"读取到 {len(layers)} 个 GDS/OAS 层。")
        if self._auto_config is not None and os.path.abspath(path) == os.path.abspath(self._auto_config.input_path):
            self._apply_auto_layers_to_table(self._auto_config)
            if self._auto_config.auto_start:
                QTimer.singleShot(0, self._start_auto_if_ready)
        self._refresh_gds_output_default()

    def _on_layers_failed(self, path: str, gen: int, message: str) -> None:
        if gen != self._layer_generation or path != self._layer_path:
            return
        self._layer_loaded = False
        self.gds_status.setText("读取层列表失败：" + message)
        self._append_log("读取 GDS/OAS 层列表失败：" + message)
        if self._auto_config is not None and os.path.abspath(path) == os.path.abspath(self._auto_config.input_path):
            self._auto_log_error("读取 GDS/OAS 层列表失败：" + message)

    def _on_gds_table_item_changed(self, item) -> None:
        if (item is not None and item.column() == 0
                and getattr(self, "_layer_loaded", False)):
            self._refresh_gds_output_default()

    def _normalize_gds_layer_edit(self, edit) -> None:
        if edit is None:
            return
        raw = edit.text().strip()
        stripped = _strip_gbr_suffix(raw)
        if stripped != edit.text():
            edit.setText(stripped)
        self._refresh_gds_output_default()

    def _checked_gds_entries(self) -> list[tuple[int, str]]:
        """Return checked rows with normalized names, skipping invalid ones."""
        entries: list[tuple[int, str]] = []
        for row in range(self.gds_table.rowCount()):
            chk = self.gds_table.item(row, 0)
            if chk is None or chk.checkState() != Qt.Checked:
                continue
            layer_item = self.gds_table.item(row, 1)
            if layer_item is None:
                continue
            try:
                layer = int(layer_item.text())
            except ValueError:
                continue
            edit = self.gds_table.cellWidget(row, 3)
            raw = edit.text().strip() if edit is not None else ""
            try:
                name = normalize_layer_name(raw)
            except LayerSpecError:
                return []
            entries.append((layer, name))
        return entries

    def _refresh_gds_output_default(self) -> None:
        if not self.chk_multi_layer.isChecked():
            return
        path = self.input_edit.text().strip() or self._layer_path
        if not path or not is_gds_input(path):
            return
        checked = self._checked_gds_entries()
        default = _default_multi_gds_output(path, checked)
        current = self.output_edit.text().strip()
        old_default = getattr(self, "_auto_output", "")
        if not current or current == old_default:
            self._auto_output = default
            self.output_edit.setText(default)

    def _update_gds_status(self) -> None:
        if not getattr(self, "_layer_loaded", False):
            return
        n = self.gds_table.rowCount()
        if self.chk_multi_layer.isChecked():
            self.gds_status.setText(
                f"共 {n} 层；勾选要转换的层，将按目标名称合并导出到同一个 Gerber 图纸中。"
            )
        else:
            self.gds_status.setText(
                f"共 {n} 层；勾选要转换的层，每层输出一个 Gerber 文件。"
            )

    def _on_multi_layer_toggled(self, checked: bool) -> None:
        path = self.input_edit.text().strip()
        if not path or not is_gds_input(path):
            self._update_gds_status()
            return
        for widget in (self.lab_out, self.output_edit, self.btn_out):
            widget.setVisible(bool(checked))
        if checked:
            self._refresh_gds_output_default()
        # Keep user-entered output paths across mode toggles; the hidden field
        # is simply ignored when unchecked.
        self._update_gds_status()

    def _on_input_changed(self) -> None:
        if self.thread is not None and self.thread.isRunning():
            return
        path = self.input_edit.text().strip()
        if not path or not os.path.isfile(path):
            return
        size = os.path.getsize(path)
        is_gds = is_gds_input(path)
        if is_gds:
            multi = self.chk_multi_layer.isChecked()
            for widget in (self.lab_out, self.output_edit, self.btn_out):
                widget.setVisible(multi)
            self.gds_panel.setVisible(True)
            base_dir = os.path.dirname(os.path.abspath(path))
            default = os.path.abspath(os.path.join(
                base_dir, Path(path).stem + "_compressed.gbr"
            ))
            old_auto = self._auto_output
            current = self.output_edit.text().strip()
            self._auto_output = default
            if not current or current == old_auto:
                self.output_edit.setText(default)
            self._start_layer_scan(path)
        else:
            for widget in (self.lab_out, self.output_edit, self.btn_out):
                widget.setVisible(True)
            self.gds_panel.setVisible(False)
            if self._layer_thread is not None and self._layer_thread.isRunning():
                self._layer_thread.cancel()
            self._layer_generation += 1
            self._layer_pending_path = ""
            self._layer_path = ""
            self._layer_loaded = False
            self._clear_library_cache(blocking=False)
            stem, ext = os.path.splitext(path)
            auto = stem + "_compressed" + (ext or ".gbr")
            if not self.output_edit.text().strip() or self.output_edit.text().strip() == self._auto_output:
                self._auto_output = auto
                self.output_edit.setText(auto)
        self._append_log(f"已选择输入：{path}  ({_fmt_bytes(size)})")

    def _collect_gds_jobs(self, options: Options, inp: str):
        if not self._layer_loaded or self.gds_table.rowCount() == 0:
            QMessageBox.warning(self, "层列表未就绪", "请等待 GDS/OAS 层列表读取完成。")
            return None
        base_dir = os.path.dirname(os.path.abspath(inp))
        if (not self._layer_path
                or os.path.abspath(self._layer_path) != os.path.abspath(inp)):
            QMessageBox.warning(
                self, "层列表已过期",
                "输入文件已变化，请等待层列表重新读取完成后再开始。",
            )
            return None
        selected: list[tuple[int, str]] = []
        for row in range(self.gds_table.rowCount()):
            chk = self.gds_table.item(row, 0)
            if chk is None or chk.checkState() != Qt.Checked:
                continue
            layer_item = self.gds_table.item(row, 1)
            if layer_item is None:
                continue
            layer = int(layer_item.text())
            edit = self.gds_table.cellWidget(row, 3)
            raw = edit.text().strip() if edit is not None else ""
            if not raw:
                QMessageBox.warning(
                    self, "缺少目标名称", f"第 {layer} 层没有设置目标 Gerber 名称。"
                )
                return None
            try:
                name = normalize_layer_name(raw)
            except LayerSpecError as exc:
                QMessageBox.warning(self, "文件名无效", f"第 {layer} 层：{exc}")
                return None
            if edit is not None and edit.text() != name:
                edit.setText(name)
            selected.append((layer, name))
        if not selected:
            QMessageBox.warning(self, "未选择层", "请至少勾选一个要转换的 GDS/OAS 层。")
            return None
        try:
            selected = list(normalize_layer_specs(selected))
        except LayerSpecError as exc:
            QMessageBox.critical(self, "图层配置无效", str(exc))
            return None
        reserved: dict[str, str] = {
            os.path.abspath(inp).casefold(): "输入文件"
        }
        multi = self.chk_multi_layer.isChecked()
        if multi:
            if len(selected) > 1 and get_profile(options.output_format).id != "custom":
                QMessageBox.warning(
                    self, "输出格式不支持",
                    "多个图层合并到同一个 Gerber 仅支持自定义RS-274X 输出格式。\n"
                    "请取消勾选「多层Gerber」分别输出，或选择自定义RS-274X。",
                )
                return None
            out_text = self.output_edit.text().strip()
            if out_text:
                expanded = os.path.expanduser(os.path.expandvars(out_text))
                target = os.path.abspath(
                    expanded if os.path.isabs(expanded)
                    else os.path.join(base_dir, expanded)
                )
            else:
                target = _default_multi_gds_output(inp, selected)
            if not os.path.splitext(target)[1]:
                target += ".gbr"
            key = target.casefold()
            if key in reserved:
                QMessageBox.critical(
                    self, "路径冲突",
                    f"多层 Gerber 输出文件不能覆盖{reserved[key]}：\n{target}",
                )
                return None
            converted = os.path.abspath(_predicted_converted_path(target)).casefold()
            if converted in reserved:
                QMessageBox.critical(
                    self, "路径冲突",
                    f"多层 Gerber 转换中间文件与{reserved[converted]}冲突：\n{converted}",
                )
                return None
            jobs = [(
                inp, target,
                replace(
                    options,
                    gds_layers=",".join(str(layer) for layer, _ in selected),
                    gds_layer_names=tuple(selected),
                ),
                None,
            )]
        else:
            jobs = []
            for layer, name in selected:
                target = os.path.abspath(os.path.join(base_dir, name + ".gbr"))
                key = target.casefold()
                if key in reserved:
                    QMessageBox.critical(
                        self, "路径冲突",
                        f"层 {layer} 的目标文件与{reserved[key]}或其它层的转换文件冲突：\n{target}",
                    )
                    return None
                converted = os.path.abspath(_predicted_converted_path(target)).casefold()
                if converted in reserved:
                    QMessageBox.critical(
                        self, "路径冲突",
                        f"层 {layer} 的转换中间文件与{reserved[converted]}或其它层输出冲突：\n{converted}",
                    )
                    return None
                reserved[key] = f"层 {layer} 输出"
                if converted != key:
                    reserved[converted] = f"层 {layer} 转换文件"
                jobs.append((inp, target, replace(options, gds_layers=str(layer)), layer))
            if len(jobs) > 1:
                jobs = [
                    (a, target, replace(jopt, keep_gds_library=True), layer)
                    for a, target, jopt, layer in jobs
                ]
        existing = [job[1] for job in jobs if os.path.exists(job[1])]
        if existing:
            listing = "\n".join(existing[:8])
            if len(existing) > 8:
                listing += f"\n… 另有 {len(existing) - 8} 个"
            ans = QMessageBox.question(
                self, "覆盖输出",
                f"以下目标文件已存在：\n{listing}\n\n是否全部覆盖？",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if ans != QMessageBox.Yes:
                return None
        return jobs

    def _get_output(self) -> str:
        out = self.output_edit.text().strip()
        if out:
            return out
        inp = self.input_edit.text().strip()
        if inp:
            stem, ext = os.path.splitext(inp)
            out_ext = ".gbr" if is_gds_input(inp) else (ext or ".gbr")
            return stem + "_compressed" + out_ext
        return ""

    def _current_options(self) -> Options:
        def opt(name: str, checked: bool) -> bool:
            return bool(checked and not self._format_option_disabled(name))
        try:
            chunk_value = float(self.chunk_combo.currentData())
        except (TypeError, ValueError):
            chunk_value = 0.0
        values = dict(
            tolerance_um=self.tol_spin.value(),
            simplify_lines=opt("simplify_lines", self.chk_lines.isChecked()),
            fit_arcs=opt("fit_arcs", self.chk_arcs.isChecked()),
            fit_circles=opt("fit_circles", self.chk_circles.isChecked()),
            flash_circles=opt("flash_circles", self.chk_flashes.isChecked()),
            recover_capsules=opt("recover_capsules", self.chk_strokes.isChecked()),
            recover_merged_strokes=opt(
                "recover_merged_strokes", self.chk_merged.isChecked()
            ),
            workers=int(self.workers_combo.currentData()),
            memory_limit_gb=float(self.mem_combo.currentData()),
            chunk_size_mb=chunk_value,
            output_format=self._format_profile_id(),
            fast_mode=not self.chk_compat.isChecked(),
            package_safe=self.chk_package_safe.isChecked(),
            macro_safe=self.chk_macro_safe.isChecked(),
            package_group=self.chk_package_group.isChecked(),
        )
        current_input = os.path.abspath(self.input_edit.text().strip()) if self.input_edit.text().strip() else ""
        base = self._auto_options
        if (base is not None and self._auto_options_input
                and current_input == os.path.abspath(self._auto_options_input)):
            # Preserve configured fields that have no visible widget
            # (max_contour_points, verbose, package_group, overwrite, ...).
            return replace(base, **values)
        return Options(**values)

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------
    def _start(self, auto_config: Optional[AutoConfig] = None) -> None:
        if auto_config is not None and not isinstance(auto_config, AutoConfig):
            auto_config = None
        if self.thread is not None and self.thread.isRunning():
            return
        auto = auto_config is not None
        self._auto_mode = auto
        if auto:
            inp = auto_config.input_path
            options = auto_config.options
            try:
                options.validate()
            except ValueError as exc:
                self._auto_log_error(f"参数无效：{exc}")
                return
        else:
            inp = self.input_edit.text().strip()
            if not inp or not os.path.isfile(inp):
                QMessageBox.warning(self, "缺少输入", "请选择一个存在的输入文件。")
                return
            options = replace(self._current_options(), overwrite=True)
            try:
                options.validate()
            except ValueError as exc:
                QMessageBox.warning(self, "参数无效", str(exc))
                return

        is_gds = is_gds_input(inp)
        jobs = None
        if is_gds:
            if auto:
                jobs = self._build_auto_gds_jobs(auto_config, options, inp)
            else:
                jobs = self._collect_gds_jobs(options, inp)
            if not jobs:
                return
            out = jobs[-1][1]
        else:
            out = (auto_config.output_path if auto and auto_config.output_path
                   else self._get_output())
            if not out:
                if auto:
                    self._auto_log_error("无法确定输出文件路径")
                    return
                QMessageBox.warning(self, "缺少输出", "请选择输出文件。")
                return
            out = os.path.abspath(out)
            if os.path.normcase(os.path.abspath(inp)) == os.path.normcase(out):
                if auto:
                    self._auto_log_error("输出文件不能覆盖输入文件")
                    return
                QMessageBox.critical(self, "路径冲突", "输出文件不能覆盖输入文件。")
                return
            if os.path.exists(out):
                if auto:
                    if not auto_config.overwrite:
                        self._auto_log_error(
                            "输出文件已存在且 overwrite=false：" + out
                        )
                        return
                else:
                    ans = QMessageBox.question(
                        self, "覆盖输出",
                        f"输出文件已存在：\n{out}\n\n是否覆盖？",
                        QMessageBox.Yes | QMessageBox.No,
                        QMessageBox.No,
                    )
                    if ans != QMessageBox.Yes:
                        return
            jobs = [(inp, out, options, None)]

        try:
            in_size = os.path.getsize(inp)
            free = shutil.disk_usage(os.path.dirname(os.path.abspath(out)) or ".").free
            min_free = max(200 << 20, int(in_size * 0.25))
            if free < min_free:
                if auto:
                    self._append_log(
                        f"警告：输出目录仅剩 {_fmt_bytes(free)}，"
                        f"低于建议的 {_fmt_bytes(min_free)}，自动任务继续执行。"
                    )
                else:
                    ans = QMessageBox.warning(
                        self, "磁盘空间不足",
                        f"输出目录剩余 {_fmt_bytes(free)}，建议至少预留输入大小的 25% 以上。\n"
                        "仍要继续吗？",
                        QMessageBox.Yes | QMessageBox.No,
                        QMessageBox.No,
                    )
                    if ans != QMessageBox.Yes:
                        return
        except OSError:
            pass
        if not auto:
            self._save_settings()
        self._run_started = time.monotonic()
        self._elapsed_timer.start()
        self._cancelling = False
        self.result = None
        self.last_output = out
        self.open_btn.setEnabled(False)
        self._set_busy(True)
        self.progress.setValue(0)
        for card in (self.card_in, self.card_out, self.card_ratio, self.card_time,
                     self.card_shapes, self.card_arcs, self.card_version):
            card.set_value("—")
            card.setToolTip("")
        self.engine_label.setText("启动中")
        self._append_log("")
        self._append_log(f"开始处理：{inp}")
        if is_gds:
            if (len(jobs) == 1 and jobs[0][3] is None
                    and getattr(jobs[0][2], "gds_layer_names", ())):
                mapping = jobs[0][2].gds_layer_names
                self._append_log(
                    f"多层 Gerber：选中 {len(mapping)} 层，合并输出到同一个 Gerber：{out}"
                )
                for layer, layer_name in mapping:
                    self._append_log(f"层 {layer} → 图层名 {layer_name}")
            else:
                self._append_log(f"选中 {len(jobs)} 层，将输出 {len(jobs)} 个 Gerber 文件")
                for _, target, _, layer in jobs:
                    self._append_log(f"层 {layer} → {target}")
        else:
            self._append_log(f"输出：{out}")
        self._append_log(f"输出 Gerber 版本：{get_profile(self._format_profile_id()).label}")
        self._run_log.status("运行中", f"输入 {inp} · 输出 {out}")
        if auto:
            self._append_log(
                "自动配置模式：已按启动 JSON 配置提交压缩任务"
            )
        self.thread = CompressionThread(inp, out, options, self.hw, self, jobs=jobs)
        self.thread.progress.connect(self._on_progress)
        self.thread.log.connect(self._append_log)
        self.thread.completed.connect(self._on_completed)
        self.thread.failed.connect(self._on_failed)
        self.thread.cancelled.connect(self._on_cancelled)
        self.thread.finished.connect(self._on_thread_finished)
        self.thread.start()

    def _cancel(self) -> None:
        if self.thread is not None and self.thread.isRunning():
            self._cancelling = True
            self.cancel_btn.setEnabled(False)
            self.pause_btn.setEnabled(False)
            self.engine_label.setText("正在终止后台计算…")
            self._append_log("正在立即终止后台计算并清理临时文件…")
            self.thread.cancel()

    def _toggle_pause(self) -> None:
        thread = self.thread
        if thread is None or not thread.isRunning() or self._cancelling:
            return
        if thread.is_paused():
            thread.resume()
            self.pause_btn.setText("暂停")
            self.engine_label.setText("继续运行…")
            self._run_log.status("继续运行")
            self.engine_label.setToolTip("")
            self._append_log("已继续运行。")
        else:
            thread.pause()
            self.pause_btn.setText("继续")
            self.engine_label.setText("已暂停")
            self._run_log.status("已暂停")
            self.engine_label.setToolTip("任务已暂停，点击“继续”恢复计算")
            self._append_log("已暂停，点击“继续”恢复计算。")

    def _open_output(self) -> None:
        if self.last_output and os.path.exists(self.last_output):
            QDesktopServices.openUrl(QUrl.fromLocalFile(os.path.dirname(os.path.abspath(self.last_output))))

    def _set_busy(self, busy: bool) -> None:
        self.start_btn.setEnabled(not busy)
        self.cancel_btn.setEnabled(busy)
        self.pause_btn.setEnabled(busy and not getattr(self, "_cancelling", False))
        if not busy:
            self.pause_btn.setText("暂停")
        for w in (
            self.input_edit, self.output_edit, self.btn_in, self.btn_out,
            self.tol_spin, self.gds_panel, self.format_combo,
            self.workers_combo, self.mem_combo, self.chunk_combo,
            self.chk_lines, self.chk_arcs, self.chk_circles, self.chk_flashes,
            self.chk_strokes, self.chk_merged, self.chk_compat,
            self.chk_package_safe, self.chk_macro_safe,
            self.chk_package_group,
        ):
            w.setEnabled(not busy)
        if not busy:
            self._update_format_capabilities()

    # ------------------------------------------------------------------
    # Worker callbacks
    # ------------------------------------------------------------------
    def _update_elapsed_timer(self) -> None:
        """Tick the elapsed-time card independently of worker progress events.

        A slow first chunk, planning scan, resource wait or format/validate
        pass may produce no progress event for many seconds; the timer keeps
        the elapsed time visibly advancing so the UI never looks frozen.
        """
        thread = self.thread
        if (self._run_started and thread is not None and thread.isRunning()
                and not getattr(self, "_cancelling", False)):
            elapsed = max(0.0, time.monotonic() - self._run_started)
            self.card_time.set_value(format_duration(elapsed))

    def _on_progress(self, event: dict) -> None:
        total = max(1, int(event.get("total_input", 1)))
        done = int(event.get("input_done", event.get("scanned", 0)))
        stage = event.get("stage", "")
        if getattr(self, "_cancelling", False):
            if stage == "done":
                return
            if self._run_started:
                elapsed = max(0.0, time.monotonic() - self._run_started)
                self.card_time.set_value(format_duration(elapsed))
            return
        if self.thread is not None and self.thread.is_paused():
            if self.progress.maximum() == 0:
                self.progress.setRange(0, 1000)
            if stage not in ("done",):
                pct = min(100.0, done * 100.0 / total)
                self.progress.setValue(int(pct * 10))
            if self._run_started:
                elapsed = max(0.0, time.monotonic() - self._run_started)
                self.card_time.set_value(format_duration(elapsed))
            return
        if stage == "convert":
            if self.progress.maximum() != 0:
                self.progress.setRange(0, 0)
            self.engine_label.setText("GDS/OAS 转换中…")
            if self._run_started:
                elapsed = max(0.0, time.monotonic() - self._run_started)
                self.card_time.set_value(format_duration(elapsed))
            return
        if stage == "wait_resources":
            reason = event.get("reason", "系统资源紧张")
            self.engine_label.setText("等待系统资源释放…")
            self.engine_label.setToolTip(reason)
            if self._run_started:
                elapsed = max(0.0, time.monotonic() - self._run_started)
                self.card_time.set_value(format_duration(elapsed))
            return
        if stage == "init":
            if self.progress.maximum() == 0:
                self.progress.setRange(0, 1000)
            workers = event.get("workers", "")
            total_chunks = event.get("chunks_total", "")
            self.engine_label.setText(
                f"初始化并行引擎…（{workers} 进程 / {total_chunks} 分块）"
            )
            self.engine_label.setToolTip("")
            return
        if stage in ("format", "validate"):
            if self.progress.maximum() == 0:
                self.progress.setRange(0, 1000)
            if stage == "format":
                d = int(event.get("format_done", 0))
                t = max(1, int(event.get("format_total", 1)))
                pct = min(100.0, d * 100.0 / t)
                profile = event.get("profile", "")
                self.engine_label.setText(
                    f"格式化输出 Gerber{'：' + profile if profile else ''} · {pct:.0f}%"
                )
            else:
                d = int(event.get("validate_done", 0))
                t = max(1, int(event.get("validate_total", 1)))
                pct = min(100.0, d * 100.0 / t)
                profile = event.get("profile", "")
                self.engine_label.setText(
                    f"校验目标 Gerber{'：' + profile if profile else ''} · {pct:.0f}%"
                )
            self.engine_label.setToolTip("")
            self.progress.setValue(int(pct * 10))
            if self._run_started:
                elapsed = max(0.0, time.monotonic() - self._run_started)
                self.card_time.set_value(format_duration(elapsed))
            return
        if self.progress.maximum() == 0:
            self.progress.setRange(0, 1000)
        if stage == "scan":
            self.engine_label.setText("扫描并规划分块…")
            self.engine_label.setToolTip("")
        elif stage == "compress":
            chunks_done = event.get("chunks_done")
            chunks_total = event.get("chunks_total")
            in_flight = event.get("in_flight", 0)
            ready = event.get("chunks_ready", 0)
            submitted = event.get("chunks_submitted", 0)
            waiting = event.get("waiting_chunk")
            if chunks_total:
                label = (
                    f"压缩中 · 已完成 {chunks_done}/{chunks_total} 分块"
                    f" · 处理中 {in_flight}"
                )
                if ready:
                    label += f" · 待合并 {ready}"
                self.engine_label.setText(label)
                tip = (
                    f"已派发 {submitted}/{chunks_total}，在途 {in_flight}，"
                    f"已完成待合并 {ready}"
                )
                if waiting is not None:
                    tip += f"，等待分块 #{waiting} 合并"
                if event.get("planning"):
                    tip += "（正在规划分块边界）"
                if event.get("elapsed_s") is not None:
                    tip += f"，已用时 {format_duration(float(event['elapsed_s']))}"
                self.engine_label.setToolTip(tip)
            else:
                self.engine_label.setText("压缩中")
                self.engine_label.setToolTip("")
        pct = min(100.0, done * 100.0 / total)
        self.progress.setValue(int(pct * 10))
        if self._run_started:
            elapsed = max(0.0, time.monotonic() - self._run_started)
            self.card_time.set_value(format_duration(elapsed))
        st = event.get("stats") or {}
        if st:
            self.card_arcs.set_value(f"{st.get('arcs', 0):,} / {st.get('contours', 0):,}")
            self.card_shapes.set_value(f"{st.get('flashes', 0):,} / {st.get('capsules', 0) + st.get('merged_strokes', 0):,}")

    def _append_log(self, message: str) -> None:
        run_log = getattr(self, "_run_log", None)
        if run_log is not None:
            run_log.write(message)
        if not message:
            self.log_view.appendPlainText("")
            return
        lines = message.splitlines()
        already_stamped = (
            len(message) >= 7
            and message[0] == "["
            and message[3] == ":"
            and message[4].isdigit()
            and message[6] == "]"
        )
        if already_stamped:
            first = lines[0]
        else:
            first = f"[{time.strftime('%H:%M')}] {lines[0]}"
        self.log_view.appendPlainText(first)
        for line in lines[1:]:
            self.log_view.appendPlainText(line)
        sb = self.log_view.verticalScrollBar()
        sb.setValue(sb.maximum())

    def _copy_log(self) -> None:
        QApplication.clipboard().setText(self.log_view.toPlainText())
        self.copy_log_btn.setText("已复制")

    def _on_completed(self, payload) -> None:
        self._cancelling = False
        self._elapsed_timer.stop()
        labeled = None
        if isinstance(payload, list):
            labeled = payload
            results = [r for _, r in payload]
            stats = Stats()
            for r in results:
                stats.add(r.stats)
            warnings = []
            for r in results:
                for w in r.warnings:
                    if w not in warnings:
                        warnings.append(w)
            first = results[0]
            result = CompressionResult(
                input_path=first.input_path,
                output_path=results[-1].output_path,
                input_size=sum(r.input_size for r in results),
                output_size=sum(r.output_size for r in results),
                elapsed_s=sum(r.elapsed_s for r in results),
                chunks=sum(r.chunks for r in results),
                stats=stats,
                warnings=warnings[:200],
                workers=max(r.workers for r in results),
                chunk_size_bytes=first.chunk_size_bytes,
                source_path=first.source_path,
                source_size=first.source_size,
                converted_path="\n".join(
                    r.converted_path for r in results if r.converted_path
                ),
                gerber_version=results[0].gerber_version if results else "",
            )
        else:
            result = payload
        self.result = result
        self.progress.setRange(0, 1000)
        self.progress.setValue(1000)
        self.last_output = result.output_path
        self.open_btn.setEnabled(True)
        self._set_busy(False)
        self._fill_stats(result)
        self.engine_label.setText(f"完成 · {result.workers} 进程 · {result.chunks} 分块")
        self._append_log(
            f"完成：{_fmt_bytes(result.input_size)} → {_fmt_bytes(result.output_size)}，"
            f"缩减 {result.ratio * 100:.2f}%，用时 {format_duration(result.elapsed_s)}"
        )
        self._run_log.status(
            "完成",
            f"{result.output_path} · "
            f"{_fmt_bytes(result.input_size)} → {_fmt_bytes(result.output_size)}",
        )
        if result.gerber_version:
            self._append_log(f"Gerber 版本校验通过：{result.gerber_version}")
        if labeled is not None:
            for layer, r in labeled:
                self._append_log(
                    f"层 {layer} 完成：{_fmt_bytes(r.input_size)} → "
                    f"{_fmt_bytes(r.output_size)}，输出 {r.output_path}"
                )
                if r.converted_path:
                    self._append_log(f"层 {layer} 转换 Gerber：{r.converted_path}")
        for w in result.warnings[:20]:
            self._append_log(f"警告：{w}")
        if labeled is not None:
            lines = [f"层 {layer}：{r.output_path}" for layer, r in labeled[:12]]
            if len(labeled) > 12:
                lines.append(f"… 另有 {len(labeled) - 12} 个文件，详见运行日志")
            extra = "输出 Gerber：\n" + "\n".join(lines) + "\n\n"
        else:
            converted = getattr(result, "converted_path", "")
            extra = f"转换后的 Gerber：{converted}\n" if converted else ""
        warning_text = ""
        if result.warnings:
            warning_text = f"提示：{len(result.warnings)} 条警告，详见运行日志。\n\n"
        if self._auto_mode:
            self._append_log("自动压缩任务完成。")
            return
        QMessageBox.information(
            self, "压缩完成",
            f"{extra}"
            f"体积：{_fmt_bytes(result.input_size)} → {_fmt_bytes(result.output_size)}\n"
            f"缩减：{result.ratio * 100:.2f}%\n"
            f"用时：{format_duration(result.elapsed_s)}\n"
            f"Gerber 版本：{result.gerber_version or '未知'}\n"
            f"闪光 {result.stats.flashes:,} · 笔画 {result.stats.capsules + result.stats.merged_strokes:,} · 圆弧 {result.stats.arcs:,}\n"
            f"{warning_text}",
        )

    def _fill_stats(self, result: CompressionResult) -> None:
        self.card_in.set_value(_fmt_bytes(result.input_size))
        self.card_out.set_value(_fmt_bytes(result.output_size))
        self.card_ratio.set_value(f"{result.ratio * 100:.2f}%")
        self.card_time.set_value(format_duration(result.elapsed_s))
        self.card_shapes.set_value(f"{result.stats.flashes:,} / {result.stats.capsules + result.stats.merged_strokes:,}")
        self.card_arcs.set_value(f"{result.stats.arcs:,} / {result.stats.contours:,}")
        if result.gerber_version:
            short = result.gerber_version.split("（", 1)[0]
            self.card_version.set_value(short)
            self.card_version.setToolTip(result.gerber_version)
            self.card_version.value.setToolTip(result.gerber_version)
        else:
            self.card_version.set_value("—")
            self.card_version.setToolTip("")
            self.card_version.value.setToolTip("")

    def _on_failed(self, message: str) -> None:
        self._cancelling = False
        self._elapsed_timer.stop()
        self.last_error_text = message
        self.progress.setRange(0, 1000)
        self._set_busy(False)
        self.engine_label.setText("失败")
        self.engine_label.setToolTip("")
        self._append_log("失败：\n" + message)
        self._run_log.status("失败", message.splitlines()[0] if message else "")
        if self._auto_mode:
            self.engine_label.setToolTip("自动压缩失败，详见运行日志")
            return
        dialog = ErrorDialog(self, "压缩失败", message, self.log_view.toPlainText())
        dialog.exec_()

    def _on_cancelled(self) -> None:
        self._cancelling = False
        self._elapsed_timer.stop()
        self.progress.setRange(0, 1000)
        self.progress.setValue(0)
        completed = list(getattr(self.thread, "last_results", []) or [])
        if completed:
            finished_paths = []
            for _layer, result in completed:
                path = getattr(result, "output_path", "")
                if path:
                    finished_paths.append(path)
            self.last_output = finished_paths[-1] if finished_paths else ""
            self.open_btn.setEnabled(bool(self.last_output))
            self._append_log(
                f"已取消：此前已完成的 {len(completed)} 个输出已保留："
                + "、".join(finished_paths)
            )
        else:
            self.last_output = ""
            self.open_btn.setEnabled(False)
            self._append_log("已取消：后台计算已终止，最终压缩输出未写入。")
        self._set_busy(False)
        self.engine_label.setText("已取消")
        self.engine_label.setToolTip("")
        self._run_log.status("已取消")

    def _on_thread_finished(self) -> None:
        self._elapsed_timer.stop()
        if self.thread is not None:
            self.thread.deleteLater()
            self.thread = None
        self._maybe_close_when_idle()

    def _maybe_close_when_idle(self) -> None:
        if self.thread is not None and self.thread.isRunning():
            return
        if self._layer_thread is not None and self._layer_thread.isRunning():
            return
        if self._closing:
            self._closing = False
            self.close()

    # ------------------------------------------------------------------
    # Drag-drop / close
    # ------------------------------------------------------------------
    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event: QDropEvent) -> None:
        if self.thread is not None and self.thread.isRunning():
            event.ignore()
            return
        urls = event.mimeData().urls()
        if urls:
            path = urls[0].toLocalFile()
            if os.path.isfile(path):
                self.input_edit.setText(path)
                self._on_input_changed()
                event.acceptProposedAction()

    def closeEvent(self, event) -> None:
        if self._closing:
            event.ignore()
            return
        if self.thread is not None and self.thread.isRunning():
            ans = QMessageBox.question(
                self, "正在压缩",
                "压缩仍在运行。立即终止并退出？",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if ans != QMessageBox.Yes:
                event.ignore()
                return
            self._closing = True
            self._cancel()
            # The thread might have finished while the confirmation dialog was
            # open, so the finished signal will never arrive again.
            if self.thread is None or not self.thread.isRunning():
                self._save_settings()
                self._clear_library_cache(blocking=False)
                self._run_log.status("退出", "压缩中直接退出")
                self._run_log.close()
                event.accept()
                return
            event.ignore()
            return
        if self._layer_thread is not None and self._layer_thread.isRunning():
            # Never destroy a running QThread (Qt aborts the process).  Ask the
            # scan to cancel, show honest status, and close automatically once
            # the thread returns; its result is ignored via the generation guard.
            self._closing = True
            self._layer_thread.cancel()
            self._layer_generation += 1
            self._layer_path = ""
            self._layer_pending_path = ""
            self._layer_loaded = False
            self._clear_library_cache(blocking=False)
            self.gds_status.setText("正在结束 GDS/OAS 读取，完成后自动退出…")
            self.engine_label.setText("正在结束 GDS/OAS 读取…")
            self.start_btn.setEnabled(False)
            self.input_edit.setEnabled(False)
            self.btn_in.setEnabled(False)
            self.gds_table.setEnabled(False)
            event.ignore()
            return
        self._save_settings()
        self._clear_library_cache(blocking=False)
        self._run_log.status("退出")
        self._run_log.close()
        event.accept()


def run_gui() -> int:
    import sys

    QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
    QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)
    app = QApplication(sys.argv)
    app.setApplicationName(__app_name__)
    app.setOrganizationName("GerberSlim")
    app.setApplicationVersion(__version__)
    app.setWindowIcon(_app_icon())
    w = MainWindow()
    w.show()
    return app.exec_()
