"""Pure-Python startup job planning shared by the GUI and headless modes.

Keeping output-path/conflict/layer-name planning in one place guarantees that
``GerberSlim.json`` produces exactly the same single-layer jobs in GUI and
no-window runs.  Every exported Gerber drawing contains strictly one layer,
and explicit target filenames are used verbatim without adding suffixes.
"""
from __future__ import annotations

from dataclasses import replace
import os
from pathlib import Path

from .autoconfig import AutoConfig
from .inputs import is_gds_input
from .model import Options


class JobPlanError(ValueError):
    """Raised when a startup configuration cannot produce safe jobs."""


def _default_output(path: str, *, no_compress: bool = False) -> str:
    root, ext = os.path.splitext(path)
    suffix = "_uncompressed" if no_compress else "_compressed"
    if is_gds_input(path):
        return root + suffix + ".gbr"
    return root + suffix + (ext or ".gbr")


def _default_layer_filename(name: str) -> str:
    """Ensure auto-generated metadata names have a .gbr default extension."""
    if os.path.splitext(name)[1]:
        return name
    return name + ".gbr"


def build_auto_gds_jobs(
    cfg: AutoConfig,
    options: Options,
    inp: str,
    available_layers: list[int],
) -> list[tuple[str, str, Options, int | None]]:
    """Plan independent single-layer jobs for a GDS/OAS input."""
    inp = os.path.abspath(inp)
    available = [int(x) for x in available_layers]
    if not available:
        raise JobPlanError("GDS/OAS 层列表读取失败或尚未完成")
    if cfg.layers is None:
        layers = list(available)
    else:
        missing = [x for x in cfg.layers if x not in set(available)]
        if missing:
            raise JobPlanError(
                "配置的图层在图纸中不存在：" + ",".join(str(x) for x in missing)
            )
        layers = list(cfg.layers)
    if not layers:
        raise JobPlanError("未选择任何 GDS/OAS 图层")

    base_input_dir = os.path.dirname(os.path.abspath(inp))
    stem = Path(inp).stem
    reserved: dict[str, str] = {inp.casefold(): "输入文件"}

    def resolve_raw(raw: str) -> str:
        expanded = os.path.expanduser(os.path.expandvars(str(raw).strip()))
        if os.path.isabs(expanded):
            return os.path.normpath(expanded)
        if cfg.output_dir is not None:
            return os.path.normpath(os.path.join(cfg.output_dir, expanded))
        if os.path.dirname(expanded):
            return os.path.normpath(os.path.join(cfg.base_dir, expanded))
        return os.path.normpath(os.path.join(base_input_dir, expanded))

    meta_names = cfg.default_layer_names(layers) if cfg.layers is None else {}
    used_auto_names: set[str] = set()
    for layer in layers:
        raw = cfg.layer_outputs.get(layer)
        if raw:
            used_auto_names.add(os.path.basename(str(raw).strip()).casefold())

    jobs: list[tuple[str, str, Options, int | None]] = []
    existing: list[str] = []
    for layer in layers:
        raw = cfg.layer_outputs.get(layer)
        if raw and str(raw).strip():
            # Strictly honor the configured target filename verbatim without
            # appending any extension or suffix.
            target = resolve_raw(str(raw))
        elif cfg.output_path:
            if len(layers) == 1:
                target = os.path.normpath(cfg.output_path)
            else:
                root, ext = os.path.splitext(cfg.output_path)
                target = os.path.normpath(f"{root}_L{layer}{ext or '.gbr'}")
        else:
            candidate = meta_names.get(layer) if cfg.layers is None else None
            if candidate:
                fname = _default_layer_filename(candidate)
                if fname.casefold() in used_auto_names:
                    fname = f"{stem}_L{layer}.gbr"
                else:
                    used_auto_names.add(fname.casefold())
            else:
                fname = f"{stem}_L{layer}.gbr"
            target = os.path.normpath(
                os.path.join(cfg.output_dir or base_input_dir, fname)
            )
        target_abs = os.path.abspath(target)
        key = target_abs.casefold()
        if key in reserved:
            raise JobPlanError(f"第 {layer} 层输出路径冲突：{target_abs}")
        reserved[key] = f"层 {layer} 输出"
        if os.path.exists(target_abs):
            existing.append(target_abs)
        jobs.append((
            inp,
            target_abs,
            replace(options, gds_layers=str(layer), overwrite=bool(cfg.overwrite)),
            layer,
        ))
    if existing and not cfg.overwrite:
        raise JobPlanError("输出文件已存在且 overwrite=false：" + existing[0])
    if len(jobs) > 1:
        jobs = [
            (a, b, replace(c, keep_gds_library=True), d)
            for a, b, c, d in jobs
        ]
    return jobs


def build_auto_jobs(
    cfg: AutoConfig,
    inp: str | None = None,
    available_layers: list[int] | None = None,
    *,
    cancel_event=None,
) -> list[tuple[str, str, Options, int | None]]:
    """Plan all jobs for a startup configuration (GDS/OAS or Gerber)."""
    inp = os.path.abspath(inp or cfg.input_path)
    if not os.path.isfile(inp):
        raise JobPlanError(f"输入文件不存在：{inp}")
    options = cfg.options
    try:
        options.validate()
    except ValueError as exc:
        raise JobPlanError(f"参数无效：{exc}") from exc
    if is_gds_input(inp):
        if available_layers is None:
            from .converter import ConversionCancelled, list_layers
            try:
                available_layers = [
                    layer for layer, _ in list_layers(inp, cancel_event=cancel_event)
                ]
            except ConversionCancelled:
                raise
            except Exception as exc:
                raise JobPlanError(
                    f"GDS/OAS 层列表读取失败：{exc}"
                ) from exc
        return build_auto_gds_jobs(cfg, options, inp, available_layers)

    out = cfg.output_path
    if not out:
        default = _default_output(inp, no_compress=bool(options.no_compress))
        if cfg.output_dir:
            out = os.path.join(cfg.output_dir, os.path.basename(default))
        else:
            out = default
    out = os.path.abspath(out)
    if os.path.normcase(os.path.abspath(inp)) == os.path.normcase(out):
        raise JobPlanError("输出文件不能覆盖输入文件")
    if os.path.exists(out) and not cfg.overwrite:
        raise JobPlanError("输出文件已存在且 overwrite=false：" + out)
    return [(inp, out, replace(options, overwrite=bool(cfg.overwrite)), None)]
