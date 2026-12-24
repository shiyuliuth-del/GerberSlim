"""Startup JSON configuration for unattended GUI runs.

The GUI looks for a JSON file next to the executable (or next to ``main.py``
when running from source).  When no configuration file exists the application
starts in its normal default state; when a valid file is found the drawing,
layer selection, every compression option and the automatic start/overwrite
behaviour are configured from it.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import math
import os
from typing import Any, Optional

from .model import Options
from .profiles import DEFAULT_PROFILE_ID, PROFILES, get_profile


# Ordered candidate names.  If none of these exists, a single ``*.json`` file
# in the software directory is used; multiple ambiguous JSON files are ignored
# so unrelated configuration files cannot trigger unintended compression.
CONFIG_FILENAMES = (
    "GerberSlim.json",
    "gerberslim.json",
    "config.json",
    "autoconfig.json",
    "自动配置.json",
    "配置文件.json",
    "配置.json",
)


class AutoConfigError(ValueError):
    """Raised when a startup JSON file is present but cannot be used safely."""


@dataclass
class AutoConfig:
    config_path: str
    base_dir: str
    input_path: str
    output_path: Optional[str] = None
    layers: Optional[list[int]] = None
    layer_outputs: dict[int, str] = field(default_factory=dict)
    output_dir: Optional[str] = None
    options: Options = field(default_factory=Options)
    overwrite: bool = True
    auto_start: bool = True
    multi_layer: bool = True

    def resolve(self, path: str) -> str:
        """Resolve a config-relative path (absolute paths are unchanged)."""
        path = os.path.expanduser(os.path.expandvars(str(path).strip()))
        if os.path.isabs(path):
            return os.path.normpath(path)
        return os.path.normpath(os.path.join(self.base_dir, path))


def software_config_dir() -> str:
    """Directory next to the packaged exe, or the source project directory."""
    import sys
    from pathlib import Path

    try:
        if getattr(sys, "frozen", False):
            return os.path.dirname(os.path.abspath(sys.executable))
        return str(Path(__file__).resolve().parent.parent)
    except Exception:
        return os.getcwd()


def find_startup_config(directory: Optional[str] = None) -> Optional[str]:
    """Locate the startup JSON config in *directory* (default software dir)."""
    root = os.path.abspath(directory or software_config_dir())
    if not os.path.isdir(root):
        return None
    for name in CONFIG_FILENAMES:
        candidate = os.path.join(root, name)
        if os.path.isfile(candidate):
            return candidate
    # Fallback: any single .json file placed beside the executable.
    try:
        jsons = [
            os.path.join(root, name)
            for name in sorted(os.listdir(root))
            if name.lower().endswith(".json")
            and os.path.isfile(os.path.join(root, name))
        ]
    except OSError:
        return None
    if len(jsons) == 1:
        return jsons[0]
    return None


_MISSING = object()


def _first(mapping: dict, names: tuple[str, ...], default: Any = _MISSING):
    for name in names:
        if name in mapping and mapping[name] is not None:
            return mapping[name]
    return default


def _as_bool(value: Any, name: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        token = value.strip().lower()
        if token in ("true", "1", "yes", "on", "y", "是", "开启", "启用", "开"):
            return True
        if token in ("false", "0", "no", "off", "n", "否", "关闭", "禁用", "关"):
            return False
    raise AutoConfigError(f"配置项 {name} 必须是布尔值: {value!r}")


def _as_float(value: Any, name: str) -> float:
    if isinstance(value, bool):
        raise AutoConfigError(f"配置项 {name} 必须是数值: {value!r}")
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise AutoConfigError(f"配置项 {name} 必须是数值: {value!r}") from exc
    if not math.isfinite(result):
        raise AutoConfigError(f"配置项 {name} 必须是有限数值")
    return result


def _as_int(value: Any, name: str) -> int:
    if isinstance(value, bool):
        raise AutoConfigError(f"配置项 {name} 必须是整数: {value!r}")
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip(), 10)
        except ValueError as exc:
            raise AutoConfigError(f"配置项 {name} 必须是整数: {value!r}") from exc
    raise AutoConfigError(f"配置项 {name} 必须是整数: {value!r}")


def _normalize_format(value: Any) -> str:
    text = str(value).strip()
    key = text.lower()
    if key in PROFILES:
        return key
    aliases = {
        "自定义rs-274x": "custom",
        "自定义rs-274x（默认）": "custom",
        "自定义": "custom",
        "custom_rs274x": "custom",
        "自定义rs274x": "custom",
        "x1": "x1",
        "x2": "x2",
        "x3": "x3",
    }
    if key in aliases:
        return aliases[key]
    for pid, prof in PROFILES.items():
        if text in (prof.label, prof.short_label) or key == prof.label.lower():
            return pid
    try:
        return get_profile(text).id
    except Exception as exc:
        raise AutoConfigError(f"未知的输出 Gerber 版本格式: {value!r}") from exc


def _parse_layers(value: Any):
    """Return (ordered layers or None, {layer: output_name}) from JSON value."""
    layers: list[int] = []
    outputs: dict[int, str] = {}

    def add_layer(layer_value, enabled=True, output=None):
        layer = _as_int(layer_value, "layers")
        if layer < 0:
            raise AutoConfigError(f"图层号不能为负数: {layer}")
        if enabled and layer not in layers:
            layers.append(layer)
        if output is not None:
            outputs[layer] = str(output)

    if value is None:
        return None, {}
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(item, dict):
                enabled = _as_bool(
                    _first(item, ("enabled", "select", "checked", "convert"), True),
                    "layers.enabled",
                )
                out = _first(
                    item,
                    ("output", "output_path", "filename", "name", "file"),
                    _MISSING,
                )
                add_layer(key, enabled, None if out is _MISSING else out)
            elif isinstance(item, bool):
                add_layer(key, item)
            elif isinstance(item, str):
                # {"1": "layer1.gbr"} or {"1": "true"}
                tok = item.strip().lower()
                if tok in ("true", "false", "yes", "no", "on", "off"):
                    add_layer(key, _as_bool(item, "layers"))
                else:
                    add_layer(key, True, item)
            elif item is None:
                add_layer(key, True)
            else:
                raise AutoConfigError(f"无法解析图层配置 {key!r}: {item!r}")
    elif isinstance(value, (list, tuple)):
        for item in value:
            if isinstance(item, dict):
                layer_val = _first(
                    item, ("layer", "id", "number", "layerno"), _MISSING
                )
                if layer_val is _MISSING:
                    raise AutoConfigError(
                        "图层列表对象缺少 layer 字段: " f"{item!r}"
                    )
                enabled = _as_bool(
                    _first(item, ("enabled", "select", "checked", "convert"), True),
                    "layers.enabled",
                )
                out = _first(
                    item,
                    ("output", "output_path", "filename", "name", "file"),
                    _MISSING,
                )
                add_layer(
                    layer_val, enabled, None if out is _MISSING else out
                )
            else:
                add_layer(item)
    elif isinstance(value, str):
        parts = [
            p.strip()
            for p in value.replace(";", ",").replace(" ", ",").split(",")
            if p.strip()
        ]
        if not parts:
            return [], {}
        for part in parts:
            if part.isdigit() or (part.startswith("-") and part[1:].isdigit()):
                add_layer(part)
            else:
                raise AutoConfigError(f"无法解析图层号: {part!r}")
    elif isinstance(value, int) and not isinstance(value, bool):
        add_layer(value)
    else:
        raise AutoConfigError(f"无法解析 layers 配置: {value!r}")
    return layers, outputs


def load_startup_config(path: str) -> AutoConfig:
    """Parse and validate a startup JSON file.

    Relative paths are resolved relative to the JSON file's directory.
    Raises :class:`AutoConfigError` for unreadable/invalid configurations so
    the GUI can keep its default state instead of partially applying them.
    """
    config_path = os.path.abspath(path)
    base_dir = os.path.dirname(config_path)
    try:
        with open(config_path, "r", encoding="utf-8-sig") as f:
            raw = json.load(f)
    except OSError as exc:
        raise AutoConfigError(f"无法读取配置文件 {config_path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise AutoConfigError(
            f"JSON 配置文件格式错误（第 {exc.lineno} 行第 {exc.colno} 列）: {exc.msg}"
        ) from exc
    if not isinstance(raw, dict):
        raise AutoConfigError("JSON 配置文件顶层必须是对象 { ... }")

    # Allow compression options either at the top level or grouped under
    # "options"; top-level values take precedence when both are present.
    source = dict(raw)
    nested = raw.get("options", raw.get("选项"))
    if isinstance(nested, dict):
        merged = dict(nested)
        for k, v in raw.items():
            if k not in ("options", "选项"):
                merged[k] = v
        source = merged
    elif nested is not None:
        raise AutoConfigError("配置项 options 必须是对象 { ... }")

    input_val = _first(
        source,
        ("input", "input_path", "input_file", "file", "drawing", "source", "输入", "输入文件", "图纸", "图纸路径"),
        _MISSING,
    )
    if input_val is _MISSING or not str(input_val).strip():
        raise AutoConfigError("配置缺少 input（输入图纸路径）")
    input_str = os.path.expanduser(os.path.expandvars(str(input_val).strip()))
    input_path = (
        os.path.normpath(input_str)
        if os.path.isabs(input_str)
        else os.path.normpath(os.path.join(base_dir, input_str))
    )
    if not os.path.isfile(input_path):
        raise AutoConfigError(f"输入图纸不存在或不是文件: {input_path}")

    output_val = _first(
        source, ("output", "output_path", "output_file", "输出", "输出文件", "输出路径"), _MISSING
    )
    output_path = None
    if output_val is not _MISSING and str(output_val).strip():
        out_str = os.path.expanduser(os.path.expandvars(str(output_val).strip()))
        output_path = (
            os.path.normpath(out_str)
            if os.path.isabs(out_str)
            else os.path.normpath(os.path.join(base_dir, out_str))
        )

    output_dir_val = _first(source, ("output_dir", "layer_output_dir", "输出目录"), _MISSING)
    output_dir = None
    if output_dir_val is not _MISSING and str(output_dir_val).strip():
        od = os.path.expanduser(os.path.expandvars(str(output_dir_val).strip()))
        output_dir = (
            os.path.normpath(od)
            if os.path.isabs(od)
            else os.path.normpath(os.path.join(base_dir, od))
        )

    layer_val = _first(
        source,
        ("layers", "gds_layers", "selected_layers", "layer_selection", "图层", "选择图层", "层"),
        _MISSING,
    )
    layers, layer_outputs = _parse_layers(
        None if layer_val is _MISSING else layer_val
    )
    top_outputs = _first(
        source,
        ("layer_outputs", "layer_output_names", "layer_names", "outputs", "图层输出", "层输出", "输出文件名"),
        _MISSING,
    )
    if top_outputs is not _MISSING:
        _, extra_outputs = _parse_layers(top_outputs)
        layer_outputs.update(extra_outputs)

    # Defaults come from Options().  Every option is accepted both at top
    # level and inside "options".
    opts_kwargs: dict[str, Any] = {}
    tolerance = _first(source, ("tolerance_um", "tolerance", "tol_um", "容差", "几何容差", "公差"), _MISSING)
    if tolerance is not _MISSING:
        opts_kwargs["tolerance_um"] = _as_float(tolerance, "tolerance_um")
    bool_fields = (
        "simplify_lines",
        "fit_arcs",
        "fit_circles",
        "flash_circles",
        "recover_capsules",
        "recover_merged_strokes",
        "keep_gds_library",
        "verbose",
        "fill_closed_paths",
    )
    for field_name in bool_fields:
        val = _first(source, (field_name,), _MISSING)
        if val is not _MISSING:
            opts_kwargs[field_name] = _as_bool(val, field_name)
    package_safe = _first(
        source,
        (
            "package_safe", "package_aware", "package_mode",
            "封装安全", "封装计数安全", "封装安全模式",
        ),
        _MISSING,
    )
    if package_safe is not _MISSING:
        opts_kwargs["package_safe"] = _as_bool(package_safe, "package_safe")
    package_group = _first(
        source,
        ("package_group", "package_macro_group", "封装分组", "整包宏分组"),
        _MISSING,
    )
    if package_group is not _MISSING:
        opts_kwargs["package_group"] = _as_bool(package_group, "package_group")
    macro_safe = _first(
        source,
        (
            "macro_safe", "no_polygon_macros", "no_shape_macros",
            "禁用逐图形宏", "逐图形宏安全", "宏安全",
        ),
        _MISSING,
    )
    if macro_safe is not _MISSING:
        opts_kwargs["macro_safe"] = _as_bool(macro_safe, "macro_safe")
    v23_exact = _first(
        source, ("v23_exact", "legacy_v23", "V23原始", "完全V23"), _MISSING
    )
    if v23_exact is not _MISSING and _as_bool(v23_exact, "v23_exact"):
        opts_kwargs["macro_safe"] = False
        opts_kwargs["package_safe"] = False
        opts_kwargs["package_group"] = False
    # Also accept the common UI/CLI names for negated options.
    no_lines = _first(source, ("no_lines",), _MISSING)
    if no_lines is not _MISSING:
        opts_kwargs["simplify_lines"] = not _as_bool(no_lines, "no_lines")
    no_arcs = _first(source, ("no_arcs",), _MISSING)
    if no_arcs is not _MISSING:
        opts_kwargs["fit_arcs"] = not _as_bool(no_arcs, "no_arcs")
    no_circles = _first(source, ("no_circles",), _MISSING)
    if no_circles is not _MISSING:
        opts_kwargs["fit_circles"] = not _as_bool(no_circles, "no_circles")
    no_flashes = _first(source, ("no_flashes",), _MISSING)
    if no_flashes is not _MISSING:
        opts_kwargs["flash_circles"] = not _as_bool(no_flashes, "no_flashes")
    no_strokes = _first(source, ("no_strokes",), _MISSING)
    if no_strokes is not _MISSING:
        opts_kwargs["recover_capsules"] = not _as_bool(no_strokes, "no_strokes")
    no_merged = _first(source, ("no_merged_strokes",), _MISSING)
    if no_merged is not _MISSING:
        opts_kwargs["recover_merged_strokes"] = not _as_bool(
            no_merged, "no_merged_strokes"
        )

    workers = _first(source, ("workers", "processes", "jobs", "并行进程", "进程数"), _MISSING)
    if workers is not _MISSING:
        opts_kwargs["workers"] = _as_int(workers, "workers")
    memory = _first(
        source, ("memory_limit_gb", "memory_gb", "memory", "内存", "内存预算"), _MISSING
    )
    if memory is not _MISSING:
        opts_kwargs["memory_limit_gb"] = _as_float(memory, "memory_limit_gb")
    chunk = _first(source, ("chunk_size_mb", "chunk_mb", "chunk", "分块", "分块大小"), _MISSING)
    if chunk is not _MISSING:
        val = _as_float(chunk, "chunk_size_mb")
        opts_kwargs["chunk_size_mb"] = int(val) if val == int(val) else val
    max_points = _first(source, ("max_contour_points",), _MISSING)
    if max_points is not _MISSING:
        opts_kwargs["max_contour_points"] = _as_int(
            max_points, "max_contour_points"
        )

    fmt_val = _first(
        source, ("output_format", "format", "gerber_version", "profile", "输出格式", "格式", "输出Gerber版本"), _MISSING
    )
    if fmt_val is not _MISSING:
        opts_kwargs["output_format"] = _normalize_format(fmt_val)

    # fast_mode / compat synonyms.
    fast_val = _first(source, ("fast_mode",), _MISSING)
    compat_val = _first(source, ("compat", "compatibility_mode"), _MISSING)
    if fast_val is not _MISSING:
        opts_kwargs["fast_mode"] = _as_bool(fast_val, "fast_mode")
    if compat_val is not _MISSING:
        opts_kwargs["fast_mode"] = not _as_bool(compat_val, "compat")
    if layers is not None:
        opts_kwargs["gds_layers"] = ",".join(str(x) for x in layers)
    elif source.get("gds_layers") is not None:
        opts_kwargs["gds_layers"] = str(source.get("gds_layers"))

    options = Options(**opts_kwargs)
    try:
        options.validate()
    except ValueError as exc:
        raise AutoConfigError(f"配置参数无效: {exc}") from exc

    overwrite_val = _first(source, ("overwrite", "force", "覆盖"), True)
    overwrite = _as_bool(overwrite_val, "overwrite")
    options.overwrite = overwrite
    auto_val = _first(
        source,
        (
            "auto_start", "auto_run", "autorun", "enabled",
            "auto_start_conversion", "start_immediately",
            "run_on_start", "启动后直接开始", "自动开始", "自动压缩",
            "自动运行", "直接开始输出", "启动后直接输出",
        ),
        True,
    )
    auto_start = _as_bool(auto_val, "auto_start")
    multi_val = _first(
        source,
        ("multi_layer", "multi_gerber", "multilayer", "多层Gerber", "多层gerber", "多层"),
        True,
    )
    multi_layer = _as_bool(multi_val, "multi_layer")

    return AutoConfig(
        config_path=config_path,
        base_dir=base_dir,
        input_path=input_path,
        output_path=output_path,
        layers=layers,
        layer_outputs=layer_outputs,
        output_dir=output_dir,
        options=options,
        overwrite=overwrite,
        auto_start=auto_start,
        multi_layer=multi_layer,
    )
