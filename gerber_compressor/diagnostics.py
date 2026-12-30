from __future__ import annotations

import os
import platform
import sys
import time
import traceback
from typing import Iterable, Optional

from . import __app_name__, __version__


def _system_summary(hw=None) -> str:
    parts = [
        f"系统: {platform.platform()} ({platform.machine()})",
        f"Python: {sys.version.split()[0]}",
    ]
    if hw is not None:
        try:
            parts.append(f"硬件: {hw.summary()}")
        except Exception:
            pass
    return " | ".join(parts)


def format_error_report(
    exc: BaseException,
    *,
    input_path: str = "",
    output_path: str = "",
    options=None,
    hw=None,
    stage: str = "",
    diagnostics: str = "",
    log_lines: Optional[Iterable[str]] = None,
    max_log_lines: int = 80,
) -> str:
    """Build a complete, clipboard-friendly failure report.

    The report is plain UTF-8 text containing the exception type/message,
    processing stage, input/output paths, options, system information, the
    complete Python traceback and the latest run-log lines.  Nothing here is
    truncated except an explicitly bounded log tail; the traceback is intact
    so bug reports can be copied verbatim.
    """
    lines: list[str] = []
    lines.append(f"{__app_name__} {__version__} 压缩失败报告")
    lines.append(f"时间: {time.strftime('%Y-%m-%d %H:%M:%S')}")
    lines.append(f"错误类型: {type(exc).__name__}")
    message = str(exc).strip() or "(无错误信息)"
    lines.append(f"错误信息: {message}")
    if stage:
        lines.append(f"失败阶段: {stage}")
    if input_path:
        lines.append(f"输入文件: {os.path.abspath(input_path)}")
    if output_path:
        lines.append(f"输出文件: {os.path.abspath(output_path)}")
    if options is not None:
        try:
            lines.append(
                "压缩参数: "
                f"容差={options.tolerance_um:g}µm, "
                f"不压缩模式={bool(getattr(options, 'no_compress', False))}, "
                f"格式={options.output_format}, "
                f"进程={options.workers or '自动'}, "
                f"内存预算={options.memory_limit_gb or '自动'}GB, "
                f"分块={options.chunk_size_mb or '自动'}MB, "
                f"兼容模式={not options.fast_mode}, "
                f"单轮廓上限={options.max_contour_points:,}"
            )
        except Exception:
            pass
    lines.append(_system_summary(hw))
    if diagnostics:
        lines.append("")
        lines.append("引擎诊断:")
        lines.append(diagnostics.strip())
    lines.append("")
    lines.append("错误堆栈:")
    tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)).strip()
    lines.append(tb if tb else f"{type(exc).__name__}: {message}")
    logs = [line for line in (log_lines or []) if line is not None]
    if logs:
        if max_log_lines > 0 and len(logs) > max_log_lines:
            shown = logs[-max_log_lines:]
            lines.append("")
            lines.append(f"最近运行日志（末尾 {len(shown)} 行，共 {len(logs)} 行）:")
        else:
            shown = logs
            lines.append("")
            lines.append("运行日志:")
        lines.extend(str(line) for line in shown)
    return "\n".join(lines) + "\n"
