"""Pure-Python startup job planning shared by the GUI and headless modes.

Keeping output-path/conflict/layer-name planning in one place guarantees that
``GerberSlim.json`` produces exactly the same jobs in GUI and no-window runs.
"""
from __future__ import annotations

from dataclasses import replace
import os
from pathlib import Path

from .autoconfig import AutoConfig
from .inputs import is_gds_input
from .layer_spec import LayerSpecError, normalize_layer_specs
from .model import Options
from .profiles import get_profile


class JobPlanError(ValueError):
    """Raised when a startup configuration cannot produce safe jobs."""


def _default_output(path: str) -> str:
    root, ext = os.path.splitext(path)
    if is_gds_input(path):
        return root + "_compressed.gbr"
    return root + "_compressed" + (ext or ".gbr")


def _predicted_converted_path(path: str) -> str:
    root, ext = os.path.splitext(path)
    if root.lower().endswith("_compressed"):
        root = root[: -len("_compressed")]
    return root + "_converted.gbr"


def _display_layer_name(raw: str) -> str:
    if not raw:
        return ""
    base = os.path.basename(str(raw).strip().replace("\\", "/"))
    text = base
    if text.lower().endswith(".gbr"):
        text = text[:-4]
    return text


def _ensure_gbr(target: str) -> str:
    if not os.path.splitext(target)[1]:
        target += ".gbr"
    return target


def build_auto_gds_jobs(
    cfg: AutoConfig,
    options: Options,
    inp: str,
    available_layers: list[int],
) -> list[tuple[str, str, Options, int | None]]:
    """Plan jobs for a GDS/OAS input exactly like the auto-config GUI path."""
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
        expanded = os.path.expanduser(os.path.expandvars(str(raw)))
        if os.path.isabs(expanded):
            return os.path.normpath(expanded)
        if cfg.output_dir is not None:
            return os.path.normpath(os.path.join(cfg.output_dir, expanded))
        if os.path.dirname(expanded):
            return os.path.normpath(os.path.join(cfg.base_dir, expanded))
        return os.path.normpath(os.path.join(base_input_dir, expanded))

    if cfg.multi_layer:
        meta_names = (
            cfg.default_layer_names(layers) if cfg.layers is None else {}
        )
        explicit_names: dict[int, str] = {}
        used_names: set[str] = set()
        for layer in layers:
            raw = cfg.layer_outputs.get(layer)
            if raw:
                name = _display_layer_name(str(raw))
                if not name:
                    raise JobPlanError(
                        f"第 {layer} 层配置的目标名称为空：{raw!r}"
                    )
                explicit_names[layer] = name
                used_names.add(name.casefold())
        mapping_raw: list[tuple[int, str]] = []
        for layer in layers:
            raw = cfg.layer_outputs.get(layer)
            if raw:
                name = explicit_names[layer]
            else:
                candidate = meta_names.get(layer) if cfg.layers is None else None
                if candidate and candidate.casefold() not in used_names:
                    name = candidate
                    used_names.add(name.casefold())
                else:
                    name = f"{stem}_L{layer}"
            mapping_raw.append((layer, name))
        try:
            mapping = normalize_layer_specs(mapping_raw)
        except LayerSpecError as exc:
            raise JobPlanError(str(exc)) from exc
        if (len(mapping) > 1
                and get_profile(options.output_format).id != "custom"):
            raise JobPlanError("多层 Gerber 仅支持自定义RS-274X 输出格式")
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
        target = _ensure_gbr(target)
        target_abs = os.path.abspath(target)
        key = target_abs.casefold()
        if key in reserved:
            raise JobPlanError(
                f"多层 Gerber 输出路径与{reserved[key]}冲突：{target_abs}"
            )
        converted = os.path.abspath(_predicted_converted_path(target_abs)).casefold()
        if converted in reserved:
            raise JobPlanError(
                f"多层 Gerber 转换中间文件与{reserved[converted]}冲突：{converted}"
            )
        if os.path.exists(target_abs) and not cfg.overwrite:
            raise JobPlanError("输出文件已存在且 overwrite=false：" + target_abs)
        return [(
            inp,
            target_abs,
            replace(
                options,
                gds_layers=",".join(str(x) for x in layers),
                gds_layer_names=mapping,
                overwrite=bool(cfg.overwrite),
            ),
            None,
        )]

    jobs: list[tuple[str, str, Options, int | None]] = []
    existing: list[str] = []
    for layer in layers:
        raw = cfg.layer_outputs.get(layer)
        if raw:
            target = resolve_raw(raw)
        elif cfg.output_path:
            if len(layers) == 1:
                target = os.path.normpath(cfg.output_path)
            else:
                root, ext = os.path.splitext(cfg.output_path)
                target = os.path.normpath(f"{root}_L{layer}{ext or '.gbr'}")
        else:
            name = f"{stem}_L{layer}.gbr"
            target = os.path.normpath(
                os.path.join(cfg.output_dir or base_input_dir, name)
            )
        target = _ensure_gbr(target)
        key = target.casefold()
        if key in reserved:
            raise JobPlanError(f"第 {layer} 层输出路径冲突：{target}")
        converted = os.path.abspath(_predicted_converted_path(target)).casefold()
        if converted in reserved:
            raise JobPlanError(
                f"第 {layer} 层转换中间文件路径冲突：{converted}"
            )
        reserved[key] = f"层 {layer} 输出"
        if converted != key:
            reserved[converted] = f"层 {layer} 转换文件"
        if os.path.exists(target):
            existing.append(target)
        jobs.append((
            inp,
            target,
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
            from .converter import list_layers
            try:
                available_layers = [layer for layer, _ in list_layers(inp)]
            except Exception as exc:
                raise JobPlanError(
                    f"GDS/OAS 层列表读取失败：{exc}"
                ) from exc
        return build_auto_gds_jobs(cfg, options, inp, available_layers)

    out = cfg.output_path
    if not out:
        default = _default_output(inp)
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
