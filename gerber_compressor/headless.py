"""Zero-Qt no-window / headless runner for GerberSlim.

Entry points:
* ``main.py --no-window --config GerberSlim.json`` (or ``--headless``)
* automatic JSON ``"headless": true`` / ``"no_window": true``
* environment ``PLP_WF_HEADLESS=1`` / ``GERBERSLIM_HEADLESS=1``
* ``python -m gerber_compressor.cli --no-window --config ...``

This module intentionally never imports PyQt5/QtWidgets.  It streams the
standard machine-readable lines ``[PROGRESS]`` / ``[STATUS]`` / ``[OUTPUT]``
to stdout and the single run log, and atomically updates ``status_file`` and
``result_file`` for DieShiftWorkbench integration.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import signal
import sys
import tempfile
import threading
import time
import traceback
from typing import Any, Optional

from . import __version__
from .autoconfig import (
    AutoConfig,
    AutoConfigError,
    _discover_single_drawing,
    find_startup_config,
    load_startup_config,
    software_config_dir,
)
from .converter import ConversionCancelled
from .engine import CompressionEngine, EngineCancelled
from .hardware import detect_hardware
from .inputs import is_gds_input
from .jobplan import JobPlanError, build_auto_jobs
from .model import Options, format_duration
from .platform_utils import configure_stdio_utf8, has_gui_display, is_frozen
from .runlog import RunLog


_HEADLESS_TRUE = ("1", "true", "yes", "on", "y", "是", "开启", "启用", "开")
_HEADLESS_FALSE = ("", "0", "false", "no", "off", "n", "否", "关闭", "禁用", "关")


def _env_true(name: str) -> bool:
    value = os.environ.get(name, "").strip().lower()
    return value in _HEADLESS_TRUE


def _raw_bool(value: Any) -> Optional[bool]:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        token = value.strip().lower()
        if token in _HEADLESS_TRUE:
            return True
        if token in _HEADLESS_FALSE:
            return False
    return None


def _config_source(raw: Any) -> dict:
    if not isinstance(raw, dict):
        return {}
    source = dict(raw)
    nested = raw.get("options", raw.get("选项"))
    if isinstance(nested, dict):
        merged = dict(nested)
        for k, v in raw.items():
            if k not in ("options", "选项"):
                merged[k] = v
        source = merged
    return source


def _read_raw_config(path: Optional[str]) -> Optional[dict]:
    if not path or not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            raw = json.load(f)
        return raw if isinstance(raw, dict) else None
    except Exception:
        return None


def _raw_first(mapping: dict, names: tuple[str, ...], default: Any = None) -> Any:
    for name in names:
        if name in mapping and mapping[name] is not None:
            return mapping[name]
    return default


def _raw_config_path_value(
    source: dict, names: tuple[str, ...], base_dir: str
) -> Optional[str]:
    value = _raw_first(source, names, None)
    if value is None or isinstance(value, (dict, list, tuple)):
        return None
    text = str(value).strip()
    if not text:
        return None
    expanded = os.path.expanduser(os.path.expandvars(text))
    if os.path.isabs(expanded):
        return os.path.normpath(expanded)
    return os.path.normpath(os.path.join(base_dir, expanded))


def _cli_path(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    expanded = os.path.expanduser(os.path.expandvars(text))
    return os.path.abspath(expanded)


def _env_path(name: str) -> Optional[str]:
    value = os.environ.get(name, "").strip()
    if not value:
        return None
    return _cli_path(value)


def _raw_headless_flag(path: Optional[str]) -> bool:
    raw = _read_raw_config(path)
    if not raw:
        return False
    source = _config_source(raw)
    for key in ("headless", "no_window", "no_gui", "no-window"):
        if key in source and _raw_bool(source.get(key)) is True:
            return True
    return False


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="GerberSlim",
        description="GerberSlim 无窗口模式（不创建 Qt 窗口）",
        add_help=False,
    )
    p.add_argument("positional", nargs="?", help=argparse.SUPPRESS)
    p.add_argument(
        "--no-window", "--headless", "--no-gui", "--cli",
        dest="headless", action="store_true",
        help="启用完全无窗口模式",
    )
    p.add_argument(
        "-c", "--config", dest="config", default=None,
        help="GerberSlim.json 配置文件路径",
    )
    p.add_argument(
        "--input", "--input-file", dest="input", default=None,
        help="覆盖配置中的输入文件路径",
    )
    p.add_argument(
        "-o", "--output", "--output-file", dest="output", default=None,
        help="覆盖配置中的输出文件路径",
    )
    p.add_argument(
        "--log", "--log-file", dest="log", default=None,
        help="覆盖配置中的运行日志文件路径",
    )
    p.add_argument(
        "--status-file", dest="status_file", default=None,
        help="原子状态 JSON 路径",
    )
    p.add_argument(
        "--result", "--result-file", "--result-json",
        dest="result_file", default=None,
        help="原子结果 JSON 路径",
    )
    p.add_argument(
        "--cancel-file", dest="cancel_file", default=None,
        help="协同取消标记文件路径（文件出现时立即中止计算）",
    )
    p.add_argument("--quiet", action="store_true", help="静默 stdout 输出（文件仍写入）")
    p.add_argument(
        "--log-format", choices=("text", "jsonl"), default="text",
        help=argparse.SUPPRESS,
    )
    p.add_argument("--force", action="store_true", help="覆盖已有输出")
    p.add_argument(
        "--no-compress", dest="no_compress", action="store_true",
        help="不压缩模式：跳过几何压缩，仅输出压缩前的标准 Gerber 图纸",
    )
    p.add_argument("--version", action="store_true", help="打印版本号并退出")
    p.add_argument("-h", "--help", action="store_true", help="显示帮助并退出")
    return p


def _selected_config_path(args) -> Optional[str]:
    if args.config:
        return _cli_path(args.config)
    for env_name in ("PLP_WF_STARTUP_CONFIG", "GERBERSLIM_CONFIG_PATH"):
        cand = _env_path(env_name)
        if cand:
            return cand
    found = find_startup_config(software_config_dir())
    if found:
        return found
    job_dir = _env_path("PLP_WF_JOB_DIR")
    if job_dir:
        found = find_startup_config(job_dir)
        if found:
            return found
    # Only fall back to CWD in non-frozen source runs; frozen binaries must
    # strictly resolve sibling configs from Path(sys.executable).resolve().parent.
    if not is_frozen():
        try:
            return find_startup_config(os.getcwd())
        except Exception:
            return None
    return None


def _headless_requested(
    args, config_path: Optional[str], *, cli_mode: bool = False
) -> bool:
    if (args.headless or args.config or args.status_file
            or args.result_file or getattr(args, "cancel_file", None)):
        return True
    if _env_true("PLP_WF_HEADLESS") or _env_true("GERBERSLIM_HEADLESS"):
        return True
    if config_path and _raw_headless_flag(config_path):
        return True
    # When launched via main.py on a Linux server without DISPLAY /
    # WAYLAND_DISPLAY (and without an explicit QT_QPA_PLATFORM override),
    # automatically use the zero-Qt headless path instead of launching GUI.
    # Classic CLI invocations (cli_mode=True) are already Qt-free.
    if not cli_mode and not has_gui_display():
        return True
    return False


def _write_stdout(line: str) -> None:
    text = str(line)
    stream = sys.stdout
    if stream is not None:
        try:
            stream.write(text + "\n")
            stream.flush()
            return
        except Exception:
            pass
    try:
        os.write(1, (text + "\n").encode("utf-8", errors="replace"))
    except Exception:
        pass


def _write_stderr(line: str) -> None:
    text = str(line)
    stream = sys.stderr
    if stream is not None:
        try:
            stream.write(text + "\n")
            stream.flush()
            return
        except Exception:
            pass
    try:
        os.write(2, (text + "\n").encode("utf-8", errors="replace"))
    except Exception:
        pass


def atomic_write_json(path: Optional[str], payload: Any) -> bool:
    """Atomically write JSON (UTF-8) via a same-directory temp + os.replace."""
    if not path:
        return False
    target = os.path.abspath(path)
    parent = os.path.dirname(target) or "."
    tmp_path = None
    try:
        os.makedirs(parent, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(
            prefix="." + os.path.basename(target) + ".",
            suffix=".tmp",
            dir=parent,
        )
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fp:
            json.dump(payload, fp, ensure_ascii=False, indent=2)
            fp.write("\n")
            fp.flush()
            try:
                os.fsync(fp.fileno())
            except OSError:
                pass
        os.replace(tmp_path, target)
        tmp_path = None
        return True
    except BaseException as exc:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        if not isinstance(exc, Exception):
            raise
        return False


class HeadlessReporter:
    """Owns stdout/log standard lines + atomic status/result files."""

    def __init__(
        self,
        runlog: RunLog,
        status_path: Optional[str],
        result_path: Optional[str],
        quiet: bool = False,
    ):
        self.runlog = runlog
        self.status_path = status_path
        self.result_path = result_path
        self.quiet = bool(quiet)
        self.state = "running"
        self.progress_value = 0
        self.message = ""
        self._lock = threading.RLock()
        self._last_emit_pct = -1
        self._last_emit_msg = ""
        self._last_emit_time = 0.0
        self._last_status_pct = -1
        self._last_status_msg = ""
        self._last_status_time = 0.0
        self.final_outputs: list[str] = []
        self.final_errors: list[str] = []

    def emit_standard(self, line: str) -> None:
        if self.runlog is not None and self.runlog.available:
            self.runlog.write(str(line), stamp=False)
        if not self.quiet:
            _write_stdout(str(line))

    def emit_info(self, message: str) -> None:
        text = str(message)
        if self.runlog is not None and self.runlog.available:
            self.runlog.write(text)
        if not self.quiet:
            lines = text.splitlines() or [""]
            stamp = time.strftime("%H:%M")
            _write_stdout(f"[{stamp}] {lines[0]}")
            for line in lines[1:]:
                _write_stdout(line)

    def write_status(
        self,
        state: Optional[str] = None,
        progress: Optional[float] = None,
        message: Optional[str] = None,
        *,
        force: bool = False,
    ) -> None:
        with self._lock:
            if state is not None:
                self.state = str(state)
            if progress is not None:
                try:
                    value = float(progress)
                except (TypeError, ValueError):
                    value = 0.0
                if not math.isfinite(value):
                    value = 0.0
                self.progress_value = max(0, min(100, int(round(value))))
            if message is not None:
                self.message = str(message)
            if not self.status_path:
                return
            now = time.monotonic()
            changed = (
                self.progress_value != self._last_status_pct
                or self.message != self._last_status_msg
            )
            if not force and not changed:
                return
            if (not force and self.state == "running"
                    and self.progress_value == self._last_status_pct
                    and now - self._last_status_time < 0.15):
                return
            atomic_write_json(
                self.status_path,
                {
                    "state": self.state,
                    "progress": self.progress_value,
                    "message": self.message,
                },
            )
            self._last_status_pct = self.progress_value
            self._last_status_msg = self.message
            self._last_status_time = now

    def write_result(
        self,
        ok: bool,
        state: str,
        outputs: Optional[list[str]] = None,
        errors: Optional[list[str]] = None,
    ) -> None:
        outs = [str(x) for x in (outputs or []) if x]
        errs = [str(x) for x in (errors or []) if x]
        self.final_outputs = outs
        self.final_errors = errs
        if self.result_path:
            atomic_write_json(
                self.result_path,
                {
                    "ok": bool(ok),
                    "state": str(state),
                    "outputs": outs,
                    "errors": errs,
                },
            )

    def progress(self, pct: float, message: str = "", *, force: bool = False) -> None:
        with self._lock:
            try:
                value = float(pct)
            except (TypeError, ValueError):
                value = 0.0
            if not math.isfinite(value):
                value = 0.0
            pct_int = max(0, min(100, int(round(value))))
            msg = str(message or "").strip()
            now = time.monotonic()
            changed = pct_int != self._last_emit_pct or msg != self._last_emit_msg
            should_emit = force or changed
            if not should_emit:
                return
            if (not force and pct_int == self._last_emit_pct
                    and now - self._last_emit_time < 0.05):
                return
            self.progress_value = pct_int
            self.message = msg
            line = f"[PROGRESS] {pct_int}%"
            if msg:
                line += f" | {msg}"
            self.emit_standard(line)
            self._last_emit_pct = pct_int
            self._last_emit_msg = msg
            self._last_emit_time = now
            self.write_status("running", pct_int, msg)

    def emit_output(self, path: str) -> None:
        self.emit_standard(f"[OUTPUT] {path}")

    def status_line(self, state: str, detail: str = "") -> None:
        line = f"[STATUS] STATUS {state}"
        if detail:
            line += f" | {detail}"
        self.emit_standard(line)


def _same_path(a: Optional[str], b: Optional[str]) -> bool:
    if not a or not b:
        return False
    try:
        na = os.path.normcase(os.path.abspath(a))
        nb = os.path.normcase(os.path.abspath(b))
        if na == nb:
            return True
        return os.path.exists(na) and os.path.exists(nb) and os.path.samefile(na, nb)
    except OSError:
        return False


def _format_error(exc: BaseException) -> str:
    text = str(exc).strip()
    if isinstance(exc, (AutoConfigError, JobPlanError)):
        return text or type(exc).__name__
    if text:
        return f"{type(exc).__name__}: {text}"
    return type(exc).__name__


class _ProgressMapper:
    """Translate engine stage events into a monotonic global percentage."""

    def __init__(self, reporter: HeadlessReporter, job_index: int, job_total: int):
        self.reporter = reporter
        self.job_total = max(1, int(job_total))
        self.base = (job_index / self.job_total) * 100.0
        self.span = 100.0 / self.job_total
        self.local = 0.0
        self.global_max = 0.0
        self.last_stage = ""

    def _emit(self, local_pct: float, message: str, *, force: bool = False) -> None:
        local_pct = max(0.0, min(100.0, float(local_pct)))
        if local_pct >= self.local:
            self.local = local_pct
        global_pct = self.base + (self.local / 100.0) * self.span
        # Hold 100% for the final completion line only.
        global_pct = min(99.0, global_pct)
        if global_pct < self.global_max:
            global_pct = self.global_max
        else:
            self.global_max = global_pct
        self.reporter.progress(global_pct, message, force=force)

    def callback(self, event: dict) -> None:
        if not isinstance(event, dict):
            return
        stage = str(event.get("stage") or "")
        if stage == "convert":
            polys = int(event.get("polygons", 0) or 0)
            pts = int(event.get("points", 0) or 0)
            if event.get("done"):
                local = 25.0
            else:
                local = min(24.0, 4.0 + math.log10(max(1, polys) + 1) * 4.0)
            self._emit(local, f"GDS/OAS 转换中：{polys:,} 个多边形 / {pts:,} 点")
        elif stage == "scan":
            total = max(1, int(event.get("total_input", 1) or 1))
            done = int(event.get("input_done", event.get("scanned", 0)) or 0)
            ratio = max(0.0, min(1.0, done / total))
            self._emit(25.0 + 20.0 * ratio, f"扫描并规划分块 {ratio * 100:.0f}%")
        elif stage == "init":
            workers = event.get("workers", "")
            chunks = event.get("chunks_total", "")
            self._emit(46.0, f"初始化并行引擎：{workers} 进程 / {chunks} 分块", force=True)
        elif stage == "compress":
            chunks_total = int(event.get("chunks_total", 0) or 0)
            chunks_done = int(event.get("chunks_done", 0) or 0)
            total = max(1, int(event.get("total_input", 1) or 1))
            done = int(event.get("input_done", 0) or 0)
            if chunks_total > 0:
                ratio = max(0.0, min(1.0, chunks_done / chunks_total))
                msg = f"压缩中 {chunks_done}/{chunks_total} 分块"
            else:
                ratio = max(0.0, min(1.0, done / total))
                msg = "压缩中"
            self._emit(48.0 + 34.0 * ratio, msg)
        elif stage == "format":
            total = max(1, int(event.get("format_total", 1) or 1))
            done = int(event.get("format_done", 0) or 0)
            ratio = max(0.0, min(1.0, done / total))
            profile = str(event.get("profile") or "")
            self._emit(
                82.0 + 10.0 * ratio,
                f"格式化输出 Gerber{'：' + profile if profile else ''} {ratio * 100:.0f}%",
            )
        elif stage == "validate":
            total = max(1, int(event.get("validate_total", 1) or 1))
            done = int(event.get("validate_done", 0) or 0)
            ratio = max(0.0, min(1.0, done / total))
            profile = str(event.get("profile") or "")
            self._emit(
                93.0 + 5.0 * ratio,
                f"校验目标 Gerber{'：' + profile if profile else ''} {ratio * 100:.0f}%",
            )
        elif stage == "wait_resources":
            reason = str(event.get("reason") or "系统资源紧张")
            self._emit(self.local, f"等待系统资源：{reason}")
        elif stage == "done":
            self._emit(100.0, "压缩与校验完成")
        else:
            return
        self.last_stage = stage


def _failure_outputs(reporter: HeadlessReporter, outputs: list[str]) -> None:
    reporter.write_status("failed", reporter.progress_value, reporter.message, force=True)
    reporter.write_result(False, "failed", outputs, reporter.final_errors or [reporter.message])


def _run_headless(args) -> int:
    configure_stdio_utf8()

    config_path = _selected_config_path(args)
    raw = _read_raw_config(config_path)
    source = _config_source(raw) if raw else {}
    base_dir = os.path.dirname(os.path.abspath(config_path)) if config_path else software_config_dir()

    cli_log = _cli_path(args.log)
    cfg_log = _raw_config_path_value(
        source, ("log_file", "log_path", "log"), base_dir
    ) if source else None
    log_path = cli_log or cfg_log

    cli_status = _cli_path(args.status_file)
    cfg_status = _raw_config_path_value(
        source, ("status_file", "status_path", "status_json"), base_dir
    ) if source else None
    status_path = (
        cli_status
        or cfg_status
        or _env_path("PLP_WF_STATUS_FILE")
        or _env_path("GERBERSLIM_STATUS_FILE")
    )

    cli_result = _cli_path(args.result_file)
    cfg_result = _raw_config_path_value(
        source,
        ("result_file", "result_path", "result_json", "result"),
        base_dir,
    ) if source else None
    result_path = (
        cli_result
        or cfg_result
        or _env_path("PLP_WF_RESULT_FILE")
        or _env_path("GERBERSLIM_RESULT_FILE")
    )

    cli_cancel = _cli_path(getattr(args, "cancel_file", None))
    cfg_cancel = _raw_config_path_value(
        source,
        ("cancel_file", "cancel_path", "stop_file", "abort_file", "取消文件"),
        base_dir,
    ) if source else None
    cancel_path = (
        cli_cancel
        or cfg_cancel
        or _env_path("PLP_WF_CANCEL_FILE")
        or _env_path("GERBERSLIM_CANCEL_FILE")
    )

    raw_input = _raw_config_path_value(
        source,
        ("input", "input_path", "input_file", "file", "drawing", "source",
         "输入", "输入文件", "图纸", "图纸路径"),
        base_dir,
    ) if source else None
    raw_output = _raw_config_path_value(
        source,
        ("output", "output_path", "output_file", "输出", "输出文件", "输出路径"),
        base_dir,
    ) if source else None

    cli_input = _cli_path(args.input) or _cli_path(getattr(args, "positional", None))
    if not cli_input and not config_path:
        wf_in = _env_path("PLP_WF_INPUT_DIR")
        if wf_in:
            cli_input = _discover_single_drawing(wf_in)
    cli_output = _cli_path(args.output)
    wf_output_dir = _env_path("PLP_WF_OUTPUT_DIR")

    protected = [
        config_path, status_path, result_path, cancel_path,
        raw_input, raw_output, cli_input, cli_output,
    ]
    for raw_p in list(protected):
        if not raw_p or os.path.isdir(raw_p):
            continue
        root, ext = os.path.splitext(os.path.abspath(raw_p))
        protected.append(root + "_compressed" + (ext or ".gbr"))
    runlog = RunLog(log_path, protected_paths=protected)
    runlog.open()
    reporter = HeadlessReporter(runlog, status_path, result_path, quiet=bool(args.quiet))

    if not runlog.available:
        message = (
            "日志路径不可写或与输入/输出/配置文件冲突: "
            f"{log_path or '(默认日志路径)'}"
        )
        reporter.emit_standard(f"[STATUS] STATUS 失败 | {message}")
        reporter.write_status("failed", 0, message, force=True)
        reporter.write_result(False, "failed", [], [message])
        _write_stderr(f"[ERR] {message}")
        return 2

    # Load the startup config (or build an equivalent config from CLI args).
    cfg: Optional[AutoConfig] = None
    try:
        if config_path:
            cfg = load_startup_config(config_path)
        elif cli_input:
            inp = cli_input
            if not os.path.isfile(inp):
                raise JobPlanError(f"输入文件不存在: {inp}")
            out = cli_output
            if not out and not is_gds_input(inp):
                from .jobplan import _default_output
                out = _default_output(inp, no_compress=bool(args.no_compress))
                if wf_output_dir:
                    out = os.path.join(wf_output_dir, os.path.basename(out))
            cfg = AutoConfig(
                config_path="",
                base_dir=os.path.dirname(inp) or software_config_dir(),
                input_path=inp,
                output_path=out,
                output_dir=wf_output_dir if not out else None,
                options=Options(
                    overwrite=bool(args.force),
                    no_compress=bool(args.no_compress),
                ),
                overwrite=bool(args.force),
                auto_start=True,
                headless=True,
                no_window=True,
                log_file=log_path,
                status_file=status_path,
                result_file=result_path,
                cancel_file=cancel_path,
                quiet=bool(args.quiet),
                workbench_mode=_env_true("DIE_SHIFT_WORKBENCH"),
                job_dir=_env_path("PLP_WF_JOB_DIR"),
                job_name=os.environ.get("PLP_WF_JOB_NAME", "").strip() or None,
            )
        else:
            raise JobPlanError(
                "无窗口模式需要 --config <GerberSlim.json> 或 --input 输入文件"
            )
    except (AutoConfigError, JobPlanError, ValueError) as exc:
        message = _format_error(exc)
        reporter.progress(0, "配置错误", force=True)
        reporter.status_line("失败", message)
        reporter.progress_value = 0
        reporter.message = message
        reporter.write_status("failed", 0, message, force=True)
        reporter.write_result(False, "failed", [], [message])
        _write_stderr(f"[ERR] {message}")
        runlog.close()
        return 2

    # CLI overrides take precedence over JSON values.
    if cli_input:
        cfg.input_path = cli_input
    if cli_output:
        cfg.output_path = cli_output
    if bool(args.force):
        cfg.overwrite = True
        cfg.options.overwrite = True
    if bool(getattr(args, "no_compress", False)):
        cfg.options.no_compress = True
    if cli_log:
        cfg.log_file = cli_log
    if cli_status:
        cfg.status_file = cli_status
    if cli_result:
        cfg.result_file = cli_result
    if cli_cancel:
        cfg.cancel_file = cli_cancel
    reporter.quiet = bool(args.quiet or cfg.quiet)
    if status_path is None:
        status_path = cfg.status_file
        reporter.status_path = status_path
    if result_path is None:
        result_path = cfg.result_file
        reporter.result_path = result_path
    if cancel_path is None:
        cancel_path = cfg.cancel_file

    # Never let status/result JSON overwrite the config, input, or target.
    for label, candidate in (("状态文件", status_path), ("结果文件", result_path)):
        for protected_label, protected_path in (
            ("配置", cfg.config_path),
            ("输入", cfg.input_path),
            ("输出", cfg.output_path),
            ("取消标记", cancel_path),
        ):
            if _same_path(candidate, protected_path):
                message = f"{label}路径与{protected_label}文件冲突：{candidate}"
                if label == "状态文件":
                    reporter.status_path = None
                    status_path = None
                else:
                    reporter.result_path = None
                    result_path = None
                reporter.status_line("失败", message)
                reporter.write_status("failed", 0, message, force=True)
                reporter.write_result(False, "failed", [], [message])
                _write_stderr(f"[ERR] {message}")
                runlog.close()
                return 2

    # Protect all config/source/target files from log truncation.
    protect_extra = [
        cfg.config_path, cfg.input_path, cfg.output_path,
        cfg.log_file, cfg.status_file, cfg.result_file, cancel_path,
    ]
    runlog.update_protected([p for p in protect_extra if isinstance(p, str) and p])
    if status_path and os.path.abspath(status_path) == os.path.abspath(runlog.path or ""):
        message = "状态文件路径与日志文件冲突"
        reporter.status_line("失败", message)
        reporter.write_status("failed", 0, message, force=True)
        reporter.write_result(False, "failed", [], [message])
        _write_stderr(f"[ERR] {message}")
        runlog.close()
        return 2

    if not os.path.isfile(cfg.input_path):
        message = f"输入图纸不存在或不是文件: {cfg.input_path}"
        reporter.status_line("失败", message)
        reporter.write_status("failed", 0, message, force=True)
        reporter.write_result(False, "failed", [], [message])
        _write_stderr(f"[ERR] {message}")
        runlog.close()
        return 2

    reporter.write_status("running", 0, "启动", force=True)
    start_parts = [f"版本 {__version__}", f"输入 {cfg.input_path}", "无窗口模式"]
    if cfg.job_name:
        start_parts.append(f"任务 {cfg.job_name}")
    reporter.status_line("启动", " · ".join(start_parts))
    reporter.progress(0, "启动", force=True)
    if cfg.job_dir:
        reporter.emit_info(f"[INFO] 工作台任务目录：{cfg.job_dir}")
    meta_summary = cfg.metadata_summary_text()
    if meta_summary:
        reporter.emit_info(meta_summary)
    mode_label = "不压缩模式" if cfg.options.no_compress else f"容差 {cfg.options.tolerance_um:g}µm"
    reporter.emit_info(f"输出格式：{cfg.options.output_format} · {mode_label}")

    cancel_event = threading.Event()
    cancel_reason = [""]
    engine_lock = threading.Lock()
    engine_holder: list[Optional[CompressionEngine]] = [None]
    watch_stop = threading.Event()
    watcher_thread: Optional[threading.Thread] = None

    def _trigger_cancel(reason: str) -> None:
        if not cancel_reason[0]:
            cancel_reason[0] = reason
        cancel_event.set()
        with engine_lock:
            eng_ref = engine_holder[0]
        if eng_ref is not None:
            try:
                eng_ref.cancel()
            except Exception:
                pass

    if cancel_path and os.path.exists(cancel_path):
        cancel_reason[0] = f"检测到取消文件：{cancel_path}"
        cancel_event.set()

    old_handlers: dict[int, Any] = {}

    def _handle_signal(signum, frame):
        try:
            sig_label = signal.Signals(signum).name
        except Exception:
            sig_label = str(signum)
        if not cancel_reason[0]:
            cancel_reason[0] = f"收到终止信号 {sig_label}"
        cancel_event.set()
        # Only touch the lock-free shared cancellation byte inside the signal
        # handler; full process termination happens in the exception handler.
        eng_ref = engine_holder[0]
        if eng_ref is not None:
            try:
                eng_ref._cancel.set()
            except Exception:
                pass
        raise KeyboardInterrupt

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                old_handlers[sig] = signal.signal(sig, _handle_signal)
            except Exception:
                pass

    if cancel_path and not cancel_event.is_set():
        def _watch_cancel_file() -> None:
            while not watch_stop.wait(0.15):
                try:
                    if os.path.exists(cancel_path):
                        _trigger_cancel(f"检测到取消文件：{cancel_path}")
                        return
                except OSError:
                    pass

        watcher_thread = threading.Thread(
            target=_watch_cancel_file,
            name="gerberslim-cancel-watcher",
            daemon=True,
        )
        watcher_thread.start()

    outputs: list[str] = []
    planned_targets: list[str] = []
    cancelled = cancel_event.is_set()
    failed_message = ""
    config_error_rc = 0
    started_at = time.monotonic()

    try:
        if not cancelled:
            # Plan jobs (including GDS/OAS layer list scan).
            reporter.progress(1, "规划任务", force=True)
            try:
                jobs = build_auto_jobs(
                    cfg, cfg.input_path, cancel_event=cancel_event
                )
            except (ConversionCancelled, KeyboardInterrupt):
                cancelled = True
                jobs = []
            except Exception as exc:
                failed_message = _format_error(exc)
                config_error_rc = 2
                jobs = []
        else:
            jobs = []

        if not cancelled and not failed_message:
            protect_jobs: list[str] = []
            for jinp, jout, _jopts, _layer in jobs:
                protect_jobs.append(jinp)
                protect_jobs.append(jout)
                planned_targets.append(jout)
            for label, candidate in (("状态文件", status_path), ("结果文件", result_path)):
                for job_path in protect_jobs:
                    if _same_path(candidate, job_path):
                        failed_message = f"{label}路径与输入/输出路径冲突：{candidate}"
                        if label == "状态文件":
                            reporter.status_path = None
                            status_path = None
                        else:
                            reporter.result_path = None
                            result_path = None
                        config_error_rc = 2
                        break
                if failed_message:
                    break
            if not failed_message:
                runlog.update_protected(protect_jobs)

        if not cancelled and not failed_message:
            hw = detect_hardware(config_path=cfg.config_path or None)
            reporter.emit_info(hw.summary())
            if len(jobs) == 1:
                reporter.emit_info(f"输出：{jobs[0][1]}")
            else:
                reporter.emit_info(f"共 {len(jobs)} 个任务，将逐个转换并压缩。")

            total_jobs = len(jobs)
            for idx, (jinp, jout, jopts, layer) in enumerate(jobs, 1):
                if cancel_event.is_set() or (cancel_path and os.path.exists(cancel_path)):
                    if not cancel_reason[0] and cancel_path:
                        cancel_reason[0] = f"检测到取消文件：{cancel_path}"
                    cancelled = True
                    break
                if total_jobs > 1:
                    reporter.emit_info(
                        f"[{idx}/{total_jobs}] 层 {layer} -> {jout}"
                    )
                else:
                    reporter.emit_info(f"开始处理：{jinp} -> {jout}")
                reporter.status_line(
                    "运行中",
                    f"{jinp} -> {jout}" + (
                        f" · 任务 {idx}/{total_jobs}" if total_jobs > 1 else ""
                    ),
                )
                mapper = _ProgressMapper(reporter, idx - 1, total_jobs)

                def log_cb(message: str) -> None:
                    reporter.emit_info(message)

                def progress_cb(event: dict) -> None:
                    mapper.callback(event)

                eng = CompressionEngine(
                    jinp, jout, jopts, hw, progress_cb, log_cb
                )
                with engine_lock:
                    engine_holder[0] = eng
                if cancel_event.is_set():
                    eng.cancel()
                    cancelled = True
                    break
                try:
                    result = eng.run()
                except EngineCancelled:
                    cancelled = True
                    break
                except KeyboardInterrupt:
                    try:
                        eng.cancel()
                    except Exception:
                        pass
                    cancelled = True
                    break
                except Exception as exc:
                    failed_message = _format_error(exc)
                    stage = getattr(eng, "stage", "")
                    if stage:
                        failed_message += f"（阶段：{stage}）"
                    runlog.write(traceback.format_exc(), level="ERROR")
                    break
                finally:
                    with engine_lock:
                        if engine_holder[0] is eng:
                            engine_holder[0] = None
                out_path = os.path.abspath(result.output_path)
                outputs.append(out_path)
                reporter.emit_output(out_path)
                if jopts.no_compress:
                    reporter.emit_info(
                        f"完成（不压缩模式）：{result.output_size} bytes · "
                        f"用时 {format_duration(result.elapsed_s)}"
                    )
                else:
                    reporter.emit_info(
                        f"完成：{result.output_size} bytes · "
                        f"缩减 {result.ratio * 100:.2f}% · 用时 {format_duration(result.elapsed_s)}"
                    )
    finally:
        watch_stop.set()
        if watcher_thread is not None:
            watcher_thread.join(timeout=1.0)
        for sig, handler in old_handlers.items():
            try:
                signal.signal(sig, handler)
            except Exception:
                pass
        if cancelled:
            for target in planned_targets:
                for suffix in (".tmp", ".part"):
                    stale = target + suffix
                    if os.path.isfile(stale):
                        try:
                            os.unlink(stale)
                        except OSError:
                            pass

    if cancelled:
        reason = cancel_reason[0] or "用户取消"
        reporter.progress_value = max(0, min(100, reporter.progress_value))
        reporter.message = f"已取消（{reason}）" if cancel_reason[0] else "已取消"
        reporter.status_line("已取消", reason)
        reporter.write_status("cancelled", reporter.progress_value, reporter.message, force=True)
        reporter.write_result(False, "failed", outputs, [reporter.message])
        runlog.status("已取消", reason)
        runlog.close()
        return 130

    if failed_message:
        reporter.message = failed_message
        reporter.status_line("失败", failed_message)
        reporter.write_status("failed", reporter.progress_value, failed_message, force=True)
        reporter.write_result(False, "failed", outputs, [failed_message])
        _write_stderr(f"[ERR] {failed_message}")
        runlog.close()
        return config_error_rc or 1

    elapsed = max(0.0, time.monotonic() - started_at)
    reporter.progress(100, "完成", force=True)
    elapsed_text = format_duration(elapsed)
    if outputs:
        summary = (
            f"{outputs[0]} · {len(outputs)} 个输出 · 用时 {elapsed_text}"
            if len(outputs) > 1
            else f"{outputs[0]} · 用时 {elapsed_text}"
        )
    else:
        summary = f"完成 · 用时 {elapsed_text}"
    reporter.status_line("完成", summary)
    reporter.write_status("completed", 100, f"完成 | {summary}", force=True)
    reporter.write_result(True, "completed", outputs, [])
    runlog.status("完成", summary)
    runlog.close()
    return 0


def maybe_run_headless(argv=None, *, cli_mode: bool = False) -> Optional[int]:
    """Run headless mode when requested; return None to allow normal startup."""
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    parser = _build_parser()
    try:
        args, _unknown = parser.parse_known_args(raw_argv)
    except SystemExit as exc:
        code = exc.code
        return int(code) if isinstance(code, int) else 2
    if getattr(args, "help", False):
        parser.print_help()
        return 0
    if getattr(args, "version", False):
        _write_stdout(f"GerberSlim {__version__}")
        return 0
    config_path = _selected_config_path(args)
    if not _headless_requested(args, config_path, cli_mode=cli_mode):
        return None
    return _run_headless(args)


if __name__ == "__main__":
    raise SystemExit(maybe_run_headless() or 0)
