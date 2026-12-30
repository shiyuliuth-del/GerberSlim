"""Shared validation for GDS/OAS per-layer target Gerber filenames.

Every exported layer becomes its own single-layer standard Gerber file whose
filename strictly matches the target filename specified in the layer table or
configuration, without stripping or appending suffixes.
"""
from __future__ import annotations

import os


class LayerSpecError(ValueError):
    """Raised when a layer specification or target filename is invalid."""


_WIN_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
_WIN_BAD_CHARS = set('<>:"|?*')
_EXTRA_BAD_CHARS = set("/\\")


def validate_output_filename(name) -> str:
    """Validate and return a standalone target filename verbatim.

    Outer whitespace is trimmed, but extensions/suffixes are never stripped
    or appended.  Invalid filenames or paths containing directories raise
    :class:`LayerSpecError`.
    """
    if name is None:
        raise LayerSpecError("目标 Gerber 文件名不能为空")
    text = str(name).strip()
    if not text:
        raise LayerSpecError("目标 Gerber 文件名不能为空")
    if text in (".", "..") or text.endswith((" ", ".")):
        raise LayerSpecError("目标 Gerber 文件名不能以空格或句点结尾")
    if any(
        ord(ch) < 32 or ord(ch) == 127
        or ch in _WIN_BAD_CHARS or ch in _EXTRA_BAD_CHARS
        for ch in text
    ):
        raise LayerSpecError(
            "目标 Gerber 文件名包含不允许的字符（<>:\"|?*/\\ 或控制字符）"
        )
    stem = os.path.splitext(text)[0].strip().upper()
    if stem in _WIN_RESERVED_NAMES or text.strip().upper() in _WIN_RESERVED_NAMES:
        raise LayerSpecError(
            "目标 Gerber 文件名是 Windows 保留设备名"
            "（CON/PRN/AUX/NUL/COM1..9/LPT1..9）"
        )
    return text


def normalize_layer_name(name) -> str:
    """Alias for :func:`validate_output_filename` (preserves exact filename)."""
    return validate_output_filename(name)


def normalize_layer_specs(specs) -> tuple[tuple[int, str], ...]:
    """Validate ordered ``(layer_number, filename)`` pairs."""
    if specs is None:
        raise LayerSpecError("未选择任何 GDS/OAS 图层")
    try:
        items = list(specs)
    except TypeError as exc:
        raise LayerSpecError("图层配置格式无效") from exc
    if not items:
        raise LayerSpecError("未选择任何 GDS/OAS 图层")
    normalized: list[tuple[int, str]] = []
    seen_layers: dict[int, str] = {}
    seen_names: dict[str, int] = {}
    for item in items:
        if not isinstance(item, (tuple, list)) or len(item) != 2:
            raise LayerSpecError(f"非法图层配置: {item!r}")
        raw_layer, raw_name = item
        if isinstance(raw_layer, bool):
            raise LayerSpecError(f"非法图层号: {raw_layer!r}")
        try:
            layer = int(raw_layer)
        except (TypeError, ValueError) as exc:
            raise LayerSpecError(f"非法图层号: {raw_layer!r}") from exc
        if layer < 0:
            raise LayerSpecError(f"图层号不能为负数: {layer}")
        name = validate_output_filename(raw_name)
        if layer in seen_layers:
            raise LayerSpecError(f"图层列表中包含重复层号：{layer}")
        seen_layers[layer] = name
        key = name.casefold()
        if key in seen_names:
            raise LayerSpecError(
                f"目标 Gerber 文件名重复：{name!r}"
                f"（层 {seen_names[key]} 与层 {layer}）"
            )
        seen_names[key] = layer
        normalized.append((layer, name))
    return tuple(normalized)
