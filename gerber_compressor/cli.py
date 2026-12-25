from __future__ import annotations

import argparse
import multiprocessing as mp
import os
import sys
import time
import traceback

from . import __version__
from .engine import CompressionEngine, EngineCancelled
from .hardware import detect_hardware
from .inputs import is_gds_input
from .model import Options, format_duration
from .runlog import RunLog


def _default_output(path: str) -> str:
    root, ext = os.path.splitext(path)
    if is_gds_input(path):
        return root + "_compressed.gbr"
    return root + "_compressed" + (ext or ".gbr")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="gerberslim",
        description="超大 Gerber (RS-274X/X2) 流式几何压缩器",
    )
    p.add_argument("input", nargs="?", help="输入 Gerber 文件")
    p.add_argument("-o", "--output", help="输出文件（默认加 _compressed）")
    p.add_argument("--tolerance-um", type=float, default=0.5,
                   help="最大几何偏差，单位 µm（默认 0.5）")
    p.add_argument("--workers", type=int, default=0,
                   help="并行进程数，0=自动（上限 61，兼容 Windows 进程池）")
    p.add_argument("--memory-gb", type=float, default=0.0,
                   help="内存预算 GB，0=自动")
    p.add_argument("--chunk-mb", type=int, default=0,
                   help="分块大小 MB，0=自动")
    p.add_argument("--no-lines", action="store_true", help="关闭折线简化")
    p.add_argument("--no-arcs", action="store_true", help="关闭圆弧拟合")
    p.add_argument("--no-circles", action="store_true", help="关闭圆识别")
    p.add_argument("--no-flashes", action="store_true", help="不生成 C/P/R/O D03 闪光")
    p.add_argument("--no-strokes", action="store_true", help="不还原圆形端帽笔画")
    p.add_argument("--no-merged-strokes", action="store_true",
                   help="不识别合并图形中的多段等宽笔画")
    p.add_argument("--max-contour-points", type=int, default=4_000_000)
    p.add_argument("--fill-closed-paths", action="store_true",
                   help="兼容旧行为：把闭合 D01 轮廓推断填充为区域")
    p.add_argument("--gds-layers", default="",
                   help="GDS/OAS 只转换指定层，例如 2 或 1,2,3；默认全部")
    p.add_argument("--format", "--gerber-version", dest="output_format",
                   default="custom",
                   choices=("custom", "x1", "x2", "x3"),
                   help="输出 Gerber 版本格式：custom(默认 自定义RS-274X) / x1 / x2 / x3")
    p.add_argument("--package-safe", action="store_true",
                   help="严格封装安全：整包复合宏/整包 G36（默认关闭，优先压缩率）")
    p.add_argument("--macro-safe", action="store_true",
                   help="封装图纸禁用逐图形宏（可能降低部分矩形类图纸压缩率）")
    p.add_argument("--no-package-group", action="store_true",
                   help="关闭重复封装整包宏分组")
    p.add_argument("--v23-exact", action="store_true",
                   help="完全使用 V23 逻辑，允许逐图形宏化且关闭整包宏分组")
    p.add_argument("--compat", action="store_true",
                   help="兼容模式：逐语句跟踪状态，速度较慢但覆盖更多非标准文件")
    p.add_argument("--force", action="store_true", help="覆盖已有输出")
    p.add_argument("--log", default=None,
                   help="运行日志文件（默认与 exe/项目同目录的 GerberSlim.log）")
    p.add_argument("--no-window", "--headless", dest="headless",
                   action="store_true",
                   help="无窗口模式（等同 GerberSlim.json headless=true）")
    p.add_argument("-c", "--config", default=None,
                   help="无窗口模式配置文件 GerberSlim.json")
    p.add_argument("--status-file", default=None,
                   help="无窗口模式原子状态 JSON 输出路径")
    p.add_argument("--result", "--result-file", "--result-json",
                   dest="result_file", default=None,
                   help="无窗口模式结果 JSON 输出路径")
    p.add_argument("--quiet", action="store_true")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return p


def main(argv=None) -> int:
    mp.freeze_support()
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    # Intercept headless invocations (--no-window/--headless/--config,
    # PLP_WF_HEADLESS / GERBERSLIM_HEADLESS env, or JSON headless=true)
    # before argparse requires the legacy positional input argument.
    from .headless import maybe_run_headless
    headless_rc = maybe_run_headless(raw_argv, cli_mode=True)
    if headless_rc is not None:
        return headless_rc
    parser = build_parser()
    args = parser.parse_args(raw_argv)
    if not args.input:
        parser.error("the following arguments are required: input")
    inp = os.path.abspath(args.input)
    if not os.path.isfile(inp):
        print(f"输入文件不存在: {inp}", file=sys.stderr)
        return 2
    out = os.path.abspath(args.output or _default_output(inp))
    if os.path.exists(out) and not args.force:
        print(f"输出文件已存在（使用 --force 覆盖）: {out}", file=sys.stderr)
        return 2
    options = Options(
        tolerance_um=args.tolerance_um,
        simplify_lines=not args.no_lines,
        fit_arcs=not args.no_arcs,
        fit_circles=not args.no_circles,
        flash_circles=not args.no_flashes,
        recover_capsules=not args.no_strokes,
        recover_merged_strokes=not args.no_merged_strokes,
        workers=args.workers,
        memory_limit_gb=args.memory_gb,
        chunk_size_mb=args.chunk_mb,
        max_contour_points=args.max_contour_points,
        fill_closed_paths=bool(args.fill_closed_paths),
        gds_layers=args.gds_layers,
        output_format=args.output_format,
        fast_mode=not args.compat,
        package_safe=bool(args.package_safe),
        package_group=not bool(args.no_package_group or args.v23_exact),
        macro_safe=bool(args.macro_safe) and not bool(args.v23_exact),
    )
    try:
        options.validate()
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    hw = detect_hardware()
    protected_log = [inp, out]
    root_out, ext_out = os.path.splitext(out)
    protected_log.extend([
        root_out + "_converted.gbr",
        root_out + "_source" + (ext_out or ".gbr"),
    ])
    runlog = RunLog(args.log, protected_paths=protected_log)
    if args.log:
        runlog.update_protected([inp, out])
    runlog.open()
    if not runlog.available:
        print(
            "日志路径不可写或与输入/输出文件冲突: "
            f"{args.log or '(默认日志路径)'}",
            file=sys.stderr,
        )
        return 2
    runlog.status("启动", f"版本 {__version__} · 输入 {inp}")
    last = [0.0]

    def log(message: str) -> None:
        runlog.write(message)
        if not args.quiet:
            print(f"[{time.strftime('%H:%M')}] {message}", flush=True)

    def progress(event: dict) -> None:
        if args.quiet or event.get("stage") in ("done", "wait_resources"):
            return
        now = time.monotonic()
        if now - last[0] < 0.6:
            return
        last[0] = now
        if event.get("stage") == "convert":
            print(
                f"\r转换: {event.get('polygons', 0):,} 个多边形",
                end="",
                flush=True,
            )
            return
        total = max(1, event.get("total_input", 1))
        done = event.get("input_done", event.get("scanned", 0))
        pct = 100.0 * done / total
        print(
            f"\r{pct:6.2f}%  {done / 1e6:9.1f}/{total / 1e6:.1f} MB  "
            f"chunks={event.get('chunks_done', 0)}",
            end="",
            flush=True,
        )

    if not args.quiet:
        log(hw.summary())
        log(f"输入 {inp}")
        log(f"输出 {out}")
    engine = CompressionEngine(inp, out, options, hw, progress, log)
    try:
        result = engine.run()
    except EngineCancelled:
        runlog.status("已取消")
        print("\n已取消", file=sys.stderr)
        return 130
    except KeyboardInterrupt:
        engine.cancel()
        runlog.status("已取消", "键盘中断")
        print("\n已取消", file=sys.stderr)
        return 130
    except Exception as exc:
        runlog.write(traceback.format_exc(), level="ERROR")
        runlog.status("失败", f"{type(exc).__name__}: {exc}")
        if not args.quiet:
            traceback.print_exc()
        print(f"\n失败: {type(exc).__name__}: {exc}", file=sys.stderr)
        stage = getattr(engine, "stage", "")
        if stage:
            print(f"阶段: {stage}", file=sys.stderr)
        print(f"输入: {inp}", file=sys.stderr)
        print(f"输出: {out}", file=sys.stderr)
        if hasattr(engine, "diagnostics"):
            try:
                print(engine.diagnostics(), file=sys.stderr)
            except Exception:
                pass
        return 1
    runlog.status(
        "完成",
        f"{out} · {result.output_size} bytes",
    )
    if not args.quiet:
        print()
    print("完成")
    if result.converted_path:
        print(f"  转换: {result.converted_path}")
        print(f"  原始: {result.source_size / 1e6:,.2f} MB")
    print(f"  输入: {result.input_size / 1e6:,.2f} MB")
    print(f"  输出: {result.output_size / 1e6:,.2f} MB")
    print(f"  缩减: {result.ratio * 100:.2f}%  ({result.input_size / max(1, result.output_size):.2f}×)")
    print(f"  用时: {format_duration(result.elapsed_s)}")
    if result.gerber_version:
        print(f"  Gerber 版本: {result.gerber_version}")
    print(f"  进程: {result.workers}  分块: {result.chunks}")
    st = result.stats
    print(
        f"  区域: {st.regions}  轮廓: {st.contours}  闪光: {st.flashes}  "
        f"笔画: {st.capsules + st.merged_strokes}  填充: {st.filled_paths}  "
        f"圆弧: {st.arcs}"
    )
    print(f"  顶点: {st.vertices_in:,} -> {st.vertices_out:,}")
    if st.draw_paths:
        print(f"  笔画路径: {st.draw_paths:,} ({st.draw_points_in:,} -> {st.draw_points_out:,} 点)")
    for warning in result.warnings[:20]:
        print(f"  警告: {warning}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
