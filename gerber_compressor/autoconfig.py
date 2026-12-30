"""Startup JSON configuration for unattended GUI runs.

The GUI looks for a JSON file next to the executable (or next to ``main.py``
when running from source).  When no configuration file exists the application
starts in its normal default state; when a valid file is found the drawing,
layer selection, every compression option and the automatic start/overwrite
behaviour are configured from it.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import copy
import json
import math
import os
import re
from typing import Any, Optional

from .model import Options
from .platform_utils import env_flag, software_dir_str
from .profiles import DEFAULT_PROFILE_ID, PROFILES, get_profile


# Ordered candidate names.  If none of these exists, a single ``*.startup.json``
# or a single ``*.json`` file in the software directory is used; multiple
# ambiguous JSON files are ignored so unrelated configuration files cannot
# trigger unintended compression.
CONFIG_FILENAMES = (
    "GerberSlim.json",
    "gerberslim.json",
    "GerberSlim.startup.json",
    "gerberslim.startup.json",
    "startup_config.json",
    "config.json",
    "autoconfig.json",
    "自动配置.json",
    "配置文件.json",
    "配置.json",
)

_DRAWING_EXTS = {
    ".gds", ".gds2", ".gdsii", ".oas", ".oasis",
    ".gbr", ".ger", ".art", ".pho", ".gtl", ".gbl", ".gko", ".gts", ".gbs",
}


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
    # Headless / no-window protocol (V30+).  Both JSON keys map to the same
    # effective flag; the GUI is never imported when it is active.
    headless: bool = False
    no_window: bool = False
    log_file: Optional[str] = None
    status_file: Optional[str] = None
    result_file: Optional[str] = None
    cancel_file: Optional[str] = None
    quiet: bool = False
    auto_close_on_finish: bool = False
    auto_close_on_error: bool = False
    workbench_mode: bool = False
    job_dir: Optional[str] = None
    job_name: Optional[str] = None
    initial_tab: Optional[str] = None
    # Optional DieShiftWorkbench "Layer Definition" metadata.  Kept verbatim
    # for callers/forward compatibility and normalized into layer_metadata.
    layer_definition: Optional[dict] = None
    layer_roles_summary: dict = field(default_factory=dict)
    layer_metadata: dict[int, dict] = field(default_factory=dict)

    def resolve(self, path: str) -> str:
        """Resolve a config-relative path (absolute paths are unchanged)."""
        path = os.path.expanduser(os.path.expandvars(str(path).strip()))
        if os.path.isabs(path):
            return os.path.normpath(path)
        return os.path.normpath(os.path.join(self.base_dir, path))

    # ------------------------------------------------------------------
    # Layer definition metadata helpers
    # ------------------------------------------------------------------
    def layer_info(self, layer) -> dict:
        number = _parse_layer_number(layer)
        if number is None:
            return {}
        info = self.layer_metadata.get(number)
        return copy.deepcopy(info) if info else {}

    def layer_display_name(self, layer) -> str:
        info = self.layer_info(layer)
        return str(info.get("name") or "").strip()

    def layer_compensation_um(self, layer) -> float:
        info = self.layer_info(layer)
        try:
            value = float(info.get("compensation_um") or 0.0)
        except (TypeError, ValueError):
            return 0.0
        return value if math.isfinite(value) else 0.0

    def layer_roles(self, layer) -> list[str]:
        info = self.layer_info(layer)
        roles = list(info.get("roles") or [])
        if not roles:
            fn = str(info.get("function") or "").strip()
            rec = str(info.get("reconstruct") or "").strip()
            if rec and rec not in ("不参与",):
                roles.append(rec)
            elif fn and fn not in ("不参与",):
                roles.append(fn)
        return roles

    def layer_tooltip(self, layer) -> str:
        info = self.layer_info(layer)
        if not info:
            return ""
        parts: list[str] = []
        if info.get("name"):
            parts.append(str(info['name']))
        fn = str(info.get("function") or "").strip()
        if fn and fn != "不参与":
            parts.append(f"功能：{fn}")
        rec = str(info.get("reconstruct") or "").strip()
        if rec and rec != "不参与":
            parts.append(f"重构：{rec}")
        comp = self.layer_compensation_um(layer)
        if abs(comp) > 1e-9:
            parts.append(f"补偿：{comp:+g} µm")
        if info.get("visible") is False:
            parts.append("可见：否")
        return "图层定义：" + " · ".join(parts) if parts else ""

    def default_layer_names(self, layers) -> dict[int, str]:
        """Return valid, case-insensitively unique metadata layer names."""
        from .layer_spec import LayerSpecError, normalize_layer_name

        out: dict[int, str] = {}
        used: set[str] = set()
        for raw_layer in layers or ():
            layer = _parse_layer_number(raw_layer)
            if layer is None:
                continue
            raw_name = self.layer_display_name(layer)
            if not raw_name:
                continue
            try:
                name = normalize_layer_name(raw_name)
            except LayerSpecError:
                continue
            key = name.casefold()
            if key in used:
                continue
            used.add(key)
            out[layer] = name
        return out

    def metadata_summary_text(self) -> str:
        """Human-readable layer definition/roles/compensation summary."""
        parts: list[str] = []
        names: list[str] = []
        for layer in sorted(self.layer_metadata):
            info = self.layer_metadata[layer]
            if info.get("name"):
                label = info.get("layer_key") or str(layer)
                names.append(f"{label}:{info['name']}")
        if names:
            parts.append("层名=" + ", ".join(names))
        labels = (
            ("fixed_rdl_layers", "固定RDL"),
            ("moving_rdl_layers", "运动RDL"),
            ("via_layers", "过孔"),
            ("rdl_layers", "线路"),
        )
        for key, label in labels:
            value = self.layer_roles_summary.get(key)
            if value:
                if isinstance(value, dict):
                    text = ",".join(str(k) for k in value.keys())
                elif isinstance(value, (list, tuple, set)):
                    text = ",".join(str(x) for x in value)
                else:
                    text = str(value)
                if text:
                    parts.append(f"{label}={text}")
        comps = self.layer_roles_summary.get("layer_compensation")
        if isinstance(comps, dict) and comps:
            ctext = ", ".join(
                f"{k}:{float(v):+g}µm"
                for k, v in comps.items()
                if not isinstance(v, bool)
                and isinstance(v, (int, float))
                and math.isfinite(float(v))
                and abs(float(v)) > 1e-9
            )
            if ctext:
                parts.append("补偿=" + ctext)
        if not parts and self.layer_metadata:
            for layer in sorted(self.layer_metadata):
                tip = self.layer_tooltip(layer)
                if tip:
                    parts.append(tip.replace("图层定义：", "", 1))
        return "图层定义：" + " | ".join(parts) if parts else ""


def software_config_dir() -> str:
    """Directory next to the packaged exe, or the source project directory."""
    return software_dir_str()


def _env_path_value(name: str) -> Optional[str]:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    expanded = os.path.expanduser(os.path.expandvars(raw))
    return os.path.normpath(os.path.abspath(expanded))


def _discover_single_drawing(path: str) -> Optional[str]:
    """Return *path* if it is a drawing file, or the sole drawing inside a dir."""
    if os.path.isfile(path):
        return os.path.normpath(os.path.abspath(path))
    if not os.path.isdir(path):
        return None
    try:
        matches = [
            os.path.normpath(os.path.join(path, name))
            for name in sorted(os.listdir(path))
            if os.path.splitext(name)[1].lower() in _DRAWING_EXTS
            and os.path.isfile(os.path.join(path, name))
        ]
    except OSError:
        return None
    if len(matches) == 1:
        return matches[0]
    return None


def find_startup_config(directory: Optional[str] = None) -> Optional[str]:
    """Locate the startup JSON config in *directory* (default software dir)."""
    root = os.path.abspath(directory or software_config_dir())
    if not os.path.isdir(root):
        return None
    for name in CONFIG_FILENAMES:
        candidate = os.path.join(root, name)
        if os.path.isfile(candidate):
            return candidate
    try:
        entries = sorted(os.listdir(root))
    except OSError:
        return None
    # Prefer a single *.startup.json before generic *.json fallback.
    startups = [
        os.path.join(root, name)
        for name in entries
        if name.lower().endswith(".startup.json")
        and os.path.isfile(os.path.join(root, name))
    ]
    if len(startups) == 1:
        return startups[0]
    # Fallback: any single .json file placed beside the executable.
    jsons = [
        os.path.join(root, name)
        for name in entries
        if name.lower().endswith(".json")
        and os.path.isfile(os.path.join(root, name))
    ]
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
    if key in (
        "custom",
        "custom_rs274x",
        "自定义",
        "自定义rs-274x",
        "自定义rs-274x（默认）",
        "自定义rs274x",
    ):
        raise AutoConfigError(
            "已取消自定义RS-274X模式，仅支持标准 Gerber 格式（x1 / x2 / x3）"
        )
    aliases = {
        "x1": "x1",
        "gerber x1": "x1",
        "gerber_x1": "x1",
        "x2": "x2",
        "gerber x2": "x2",
        "gerber_x2": "x2",
        "x3": "x3",
        "gerber x3": "x3",
        "gerber_x3": "x3",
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


def _parse_layer_number(value) -> Optional[int]:
    """Best-effort conversion of layer keys like ``"10/0"`` or 10 to int."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        if math.isfinite(value) and value.is_integer() and value >= 0:
            return int(value)
        return None
    if isinstance(value, dict):
        for key in ("layer", "id", "number", "layerno", "layer_key"):
            if key in value:
                parsed = _parse_layer_number(value[key])
                if parsed is not None:
                    return parsed
        return None
    if isinstance(value, (list, tuple)):
        for item in value:
            parsed = _parse_layer_number(item)
            if parsed is not None:
                return parsed
        return None
    text = str(value).strip()
    if not text:
        return None
    m = re.match(r"^(\d+)", text)
    if m:
        return int(m.group(1))
    return None


def _parse_layer_numbers(value) -> list[int]:
    """Parse a role layer list into ordered unique integer layer numbers."""
    out: list[int] = []
    if value is None:
        return out
    if isinstance(value, dict):
        if any(k in value for k in ("layer", "id", "number", "layerno", "layer_key")):
            values = [value]
        else:
            values = list(value.keys())
    elif isinstance(value, (list, tuple, set)):
        values = list(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return out
        if text[0] in "[{":
            try:
                loaded = json.loads(text)
                return _parse_layer_numbers(loaded)
            except Exception:
                pass
        values = [p for p in re.split(r"[,，;\s]+", text) if p]
    else:
        values = [value]
    for item in values:
        layer = _parse_layer_number(item)
        if layer is not None and layer not in out:
            out.append(layer)
    return out


def _parse_compensation_map(value) -> dict[int, float]:
    out: dict[int, float] = {}
    if isinstance(value, dict):
        items = value.items()
    elif isinstance(value, (list, tuple)):
        converted = []
        for item in value:
            if isinstance(item, dict):
                layer_val = _first(
                    item, ("layer", "layer_key", "id", "number"), _MISSING
                )
                comp_val = _first(
                    item,
                    ("compensation_um", "compensation", "value", "um", "offset"),
                    _MISSING,
                )
                if layer_val is not _MISSING and comp_val is not _MISSING:
                    converted.append((layer_val, comp_val))
        items = converted
    else:
        return out
    for key, raw_val in items:
        if isinstance(raw_val, bool):
            continue
        try:
            comp = float(raw_val)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(comp):
            continue
        layer = _parse_layer_number(key)
        if layer is None:
            continue
        out[layer] = comp
    return out


def _build_layer_metadata(
    layer_definition: Optional[dict],
    layer_roles_summary: Optional[dict],
    source: Optional[dict] = None,
) -> tuple[dict[int, dict], dict]:
    """Merge layer_definition rows and layer_roles_summary into a lookup."""
    meta: dict[int, dict] = {}

    def blank(layer: int) -> dict:
        return {
            "layer": layer,
            "layer_key": str(layer),
            "datatype": 0,
            "name": "",
            "function": "",
            "reconstruct": "",
            "compensation_um": 0.0,
            "visible": True,
            "roles": [],
        }

    def ensure(layer: int) -> dict:
        info = meta.get(layer)
        if info is None:
            info = blank(layer)
            meta[layer] = info
        return info

    if isinstance(layer_definition, dict):
        rows = layer_definition.get("layers")
        if isinstance(rows, list):
            for idx, item in enumerate(rows):
                if not isinstance(item, dict):
                    continue
                layer = _parse_layer_number(
                    _first(
                        item,
                        ("layer", "layer_key", "id", "number", "layerno", "index"),
                        _MISSING,
                    )
                )
                if layer is None:
                    layer = idx + 1
                info = ensure(layer)
                if item.get("layer_key"):
                    info["layer_key"] = str(item["layer_key"]).strip()
                else:
                    dt = _first(item, ("datatype",), 0)
                    try:
                        dt_int = int(dt)
                    except (TypeError, ValueError):
                        dt_int = 0
                    info["layer_key"] = f"{layer}/{dt_int}"
                dt = _first(item, ("datatype",), _MISSING)
                if dt is not _MISSING:
                    try:
                        info["datatype"] = int(dt)
                    except (TypeError, ValueError):
                        pass
                name = _first(item, ("name", "layer_name", "label", "title"), "")
                if str(name or "").strip():
                    info["name"] = str(name).strip()
                for field in ("function", "reconstruct"):
                    val = _first(item, (field,), "")
                    if str(val or "").strip():
                        info[field] = str(val).strip()
                if "visible" in item:
                    try:
                        info["visible"] = _as_bool(item["visible"], "visible")
                    except AutoConfigError:
                        pass
                comp = item.get("compensation_um")
                if comp is not None and not isinstance(comp, bool):
                    try:
                        cval = float(comp)
                        if math.isfinite(cval):
                            info["compensation_um"] = cval
                    except (TypeError, ValueError):
                        pass
        # Some producers put role keys directly inside layer_definition.
        for key in (
            "fixed_rdl_layers",
            "moving_rdl_layers",
            "via_layers",
            "rdl_layers",
            "layer_compensation",
        ):
            if key not in (layer_roles_summary or {}) and key in layer_definition:
                layer_roles_summary = dict(layer_roles_summary or {})
                layer_roles_summary[key] = layer_definition[key]

    summary = dict(layer_roles_summary or {})
    if isinstance(source, dict):
        for key in (
            "fixed_rdl_layers",
            "moving_rdl_layers",
            "via_layers",
            "rdl_layers",
            "layer_compensation",
        ):
            if key not in summary and key in source and source[key] is not None:
                summary[key] = source[key]
    # Keep the standard five keys available through AutoConfig even when a
    # producer only supplied layer_definition rows.
    normalized_summary = dict(summary)
    for key in ("fixed_rdl_layers", "moving_rdl_layers", "via_layers", "rdl_layers"):
        normalized_summary.setdefault(key, [])
    normalized_summary.setdefault("layer_compensation", {})

    role_specs = (
        ("fixed_rdl_layers", "固定RDL", "重建", "固定RDL"),
        ("moving_rdl_layers", "运动RDL", "重建", "运动RDL"),
        ("via_layers", "过孔", "功能", "过孔"),
        ("rdl_layers", "线路", "功能", "线路"),
    )
    for key, label, target_field, target_value in role_specs:
        for layer in _parse_layer_numbers(summary.get(key)):
            info = ensure(layer)
            if label not in info["roles"]:
                info["roles"].append(label)
            field = "reconstruct" if target_field == "重建" else "function"
            if not info.get(field) or info.get(field) == "不参与":
                info[field] = target_value
    for layer, comp in _parse_compensation_map(summary.get("layer_compensation")).items():
        info = ensure(layer)
        info["compensation_um"] = comp
    # Derive role labels from explicit function/reconstruct rows too.
    for info in meta.values():
        rec = str(info.get("reconstruct") or "").strip()
        fn = str(info.get("function") or "").strip()
        if rec and rec != "不参与" and rec not in info["roles"]:
            info["roles"].append(rec)
        if fn and fn != "不参与" and fn not in info["roles"]:
            info["roles"].append(fn)
    return meta, normalized_summary


def _optional_path(value: Any, base_dir: str) -> Optional[str]:
    if value is None or value is _MISSING:
        return None
    if isinstance(value, (dict, list, tuple)):
        return None
    text = str(value).strip()
    if not text:
        return None
    expanded = os.path.expanduser(os.path.expandvars(text))
    if os.path.isabs(expanded):
        return os.path.normpath(expanded)
    return os.path.normpath(os.path.join(base_dir, expanded))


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

    wf_input_dir = _env_path_value("PLP_WF_INPUT_DIR")
    wf_output_dir = _env_path_value("PLP_WF_OUTPUT_DIR")
    wf_job_dir = _env_path_value("PLP_WF_JOB_DIR")
    wf_job_name = os.environ.get("PLP_WF_JOB_NAME", "").strip() or None
    workbench_mode = env_flag("DIE_SHIFT_WORKBENCH", False)

    input_val = _first(
        source,
        ("input", "input_path", "input_file", "file", "drawing", "source", "输入", "输入文件", "图纸", "图纸路径"),
        _MISSING,
    )
    input_path: Optional[str] = None
    if input_val is not _MISSING and str(input_val).strip():
        input_str = os.path.expanduser(os.path.expandvars(str(input_val).strip()))
        if os.path.isabs(input_str):
            input_path = os.path.normpath(input_str)
        else:
            candidate = os.path.normpath(os.path.join(base_dir, input_str))
            if os.path.isfile(candidate):
                input_path = candidate
            elif wf_input_dir and os.path.isfile(os.path.join(wf_input_dir, input_str)):
                input_path = os.path.normpath(os.path.join(wf_input_dir, input_str))
            elif wf_job_dir and os.path.isfile(os.path.join(wf_job_dir, input_str)):
                input_path = os.path.normpath(os.path.join(wf_job_dir, input_str))
            else:
                input_path = candidate
    elif wf_input_dir:
        input_path = _discover_single_drawing(wf_input_dir)
    if not input_path:
        raise AutoConfigError("配置缺少 input（输入图纸路径）")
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
    elif output_path is None and wf_output_dir:
        output_dir = wf_output_dir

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
    no_compress_val = _first(
        source,
        (
            "no_compress", "uncompressed", "skip_compression", "convert_only",
            "不压缩", "不压缩模式", "仅转换不压缩",
        ),
        _MISSING,
    )
    if no_compress_val is not _MISSING:
        opts_kwargs["no_compress"] = _as_bool(no_compress_val, "no_compress")
    else:
        compress_val = _first(
            source, ("compress", "enable_compression", "压缩"), _MISSING
        )
        if compress_val is not _MISSING:
            opts_kwargs["no_compress"] = not _as_bool(compress_val, "compress")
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
    mem_caps_gb: list[float] = []
    memory = _first(
        source, ("memory_limit_gb", "memory_gb", "memory", "内存", "内存预算"), _MISSING
    )
    if memory is not _MISSING:
        mem_gb = _as_float(memory, "memory_limit_gb")
        if mem_gb < 0:
            raise AutoConfigError(f"配置项 memory_limit_gb 不能为负数: {mem_gb!r}")
        if mem_gb > 0:
            mem_caps_gb.append(mem_gb)
    memory_mb = _first(
        source, ("memory_mb", "memory_limit_mb", "max_memory_mb", "内存MB"), _MISSING
    )
    if memory_mb is not _MISSING:
        mem_mb_val = _as_float(memory_mb, "memory_mb")
        if mem_mb_val < 0:
            raise AutoConfigError(f"配置项 memory_mb 不能为负数: {mem_mb_val!r}")
        if mem_mb_val > 0:
            mem_caps_gb.append(mem_mb_val / 1024.0)
    if mem_caps_gb:
        opts_kwargs["memory_limit_gb"] = min(mem_caps_gb)

    # Enforce DieShiftWorkbench environment hard upper bounds when present.
    from .hardware import env_memory_limit_gb, env_worker_limit
    env_w_cap = env_worker_limit()
    if env_w_cap is not None and opts_kwargs.get("workers", 0) > 0:
        opts_kwargs["workers"] = min(opts_kwargs["workers"], env_w_cap)
    env_m_cap = env_memory_limit_gb()
    if env_m_cap is not None and opts_kwargs.get("memory_limit_gb", 0.0) > 0.0:
        opts_kwargs["memory_limit_gb"] = min(opts_kwargs["memory_limit_gb"], env_m_cap)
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
        if len(layers) == 1:
            opts_kwargs["gds_layers"] = str(layers[0])
    elif source.get("gds_layers") is not None:
        raw_gl = str(source.get("gds_layers")).strip()
        if raw_gl:
            parsed_gl, _ = _parse_layers(raw_gl)
            if parsed_gl is not None:
                layers = parsed_gl
                if len(parsed_gl) == 1:
                    opts_kwargs["gds_layers"] = str(parsed_gl[0])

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
        _MISSING,
    )
    if multi_val is not _MISSING and _as_bool(multi_val, "multi_layer"):
        raise AutoConfigError("已删除多层Gerber功能，一张图纸只能有一层图形")

    # Headless / no-window flags.  "no_window" is an accepted alias and the
    # effective flag is exposed through both attributes for compatibility.
    headless = False
    for key in ("headless", "no_window", "no_gui"):
        val = _first(source, (key,), _MISSING)
        if val is not _MISSING:
            if _as_bool(val, key):
                headless = True
    no_window = headless

    log_file = _optional_path(
        _first(source, ("log_file", "log_path", "log"), _MISSING), base_dir
    )
    status_file = (
        _optional_path(
            _first(source, ("status_file", "status_path", "status_json"), _MISSING),
            base_dir,
        )
        or _env_path_value("PLP_WF_STATUS_FILE")
        or _env_path_value("GERBERSLIM_STATUS_FILE")
    )
    result_file = (
        _optional_path(
            _first(
                source,
                ("result_file", "result_path", "result_json", "result"),
                _MISSING,
            ),
            base_dir,
        )
        or _env_path_value("PLP_WF_RESULT_FILE")
        or _env_path_value("GERBERSLIM_RESULT_FILE")
    )
    cancel_file = (
        _optional_path(
            _first(
                source,
                ("cancel_file", "cancel_path", "stop_file", "abort_file", "取消文件"),
                _MISSING,
            ),
            base_dir,
        )
        or _env_path_value("PLP_WF_CANCEL_FILE")
        or _env_path_value("GERBERSLIM_CANCEL_FILE")
    )
    quiet_val = _first(source, ("quiet", "silent"), _MISSING)
    quiet = _as_bool(quiet_val, "quiet") if quiet_val is not _MISSING else False

    close_fin_val = _first(
        source,
        (
            "auto_close_on_finish", "auto_close", "close_on_finish",
            "exit_on_finish", "完成后自动关闭", "完成后自动退出",
        ),
        _MISSING,
    )
    auto_close_on_finish = (
        _as_bool(close_fin_val, "auto_close_on_finish")
        if close_fin_val is not _MISSING
        else env_flag("PLP_WF_AUTO_CLOSE_ON_FINISH", False)
    )
    close_err_val = _first(
        source,
        (
            "auto_close_on_error", "close_on_error", "exit_on_error",
            "出错后自动关闭", "失败后自动退出",
        ),
        _MISSING,
    )
    auto_close_on_error = (
        _as_bool(close_err_val, "auto_close_on_error")
        if close_err_val is not _MISSING
        else env_flag("PLP_WF_AUTO_CLOSE_ON_ERROR", False)
    )
    tab_val = _first(source, ("initial_tab", "tab"), _MISSING)
    initial_tab = (
        str(tab_val).strip()
        if (tab_val is not _MISSING and str(tab_val).strip())
        else (os.environ.get("PLP_WF_INITIAL_TAB", "").strip() or None)
    )

    ld_raw = _first(
        source, ("layer_definition", "layer_definition_metadata", "图层定义"), _MISSING
    )
    layer_definition: Optional[dict] = None
    if isinstance(ld_raw, dict):
        layer_definition = copy.deepcopy(ld_raw)
    elif isinstance(ld_raw, str) and ld_raw.strip():
        cand = _optional_path(ld_raw, base_dir)
        if cand and os.path.isfile(cand):
            try:
                with open(cand, "r", encoding="utf-8-sig") as f:
                    loaded_ld = json.load(f)
                if isinstance(loaded_ld, dict):
                    layer_definition = loaded_ld
            except Exception:
                layer_definition = None
    summary_raw = _first(
        source,
        (
            "layer_roles_summary",
            "layer_role_summary",
            "layer_roles",
            "图层角色摘要",
        ),
        _MISSING,
    )
    raw_summary = copy.deepcopy(summary_raw) if isinstance(summary_raw, dict) else {}
    layer_metadata, layer_roles_summary = _build_layer_metadata(
        layer_definition, raw_summary, source
    )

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
        headless=headless,
        no_window=no_window,
        log_file=log_file,
        status_file=status_file,
        result_file=result_file,
        cancel_file=cancel_file,
        quiet=quiet,
        auto_close_on_finish=auto_close_on_finish,
        auto_close_on_error=auto_close_on_error,
        workbench_mode=workbench_mode,
        job_dir=wf_job_dir,
        job_name=wf_job_name,
        initial_tab=initial_tab,
        layer_definition=layer_definition,
        layer_roles_summary=layer_roles_summary,
        layer_metadata=layer_metadata,
    )
