"""Shared validation and normalization for GDS/OAS layer target names.

The layer table target name is used both as a standalone output filename and
as the ``%LN<name>*%`` sublayer name in a combined multi-layer Gerber.  All
entry points (GUI, startup JSON configuration, engine and converter) use the
same rules so a requested name can never be silently rewritten.
"""
from __future__ import annotations

import os


class LayerSpecError(ValueError):
    """Raised when a layer specification or target name is invalid."""


_WIN_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
_WIN_BAD_CHARS = set('<>:"|?*%')
_EXTRA_BAD_CHARS = set("/\\")


def normalize_layer_name(name) -> str:
    """Return a validated GBK-safe Gerber layer name without ``.gbr``.

    One trailing ``.gbr`` suffix (case-insensitive) is removed; the caller is
    responsible for appending the output file suffix.  Invalid names raise
    :class:`LayerSpecError` instead of being silently altered.
    """
    if name is None:
        raise LayerSpecError("目标 Gerber 名称不能为空")
    text = str(name).strip()
    if text.lower().endswith(".gbr"):
        text = text[:-4].strip()
    if not text:
        raise LayerSpecError("目标 Gerber 名称不能为空")
    if text in (".", "..") or text.endswith((" ", ".")):
        raise LayerSpecError("目标 Gerber 名称不能以空格或句点结尾")
    if any(
        ord(ch) < 32 or ord(ch) == 127
        or ch in _WIN_BAD_CHARS or ch in _EXTRA_BAD_CHARS
        for ch in text
    ):
        raise LayerSpecError(
            "目标 Gerber 名称包含 Windows/RS-274X 不允许的字符"
            "（<>:\"|?*%/\\ 或控制字符）"
        )
    try:
        text.encode("gbk")
    except UnicodeEncodeError as exc:
        raise LayerSpecError(
            "目标 Gerber 名称包含 GBK 无法编码的字符"
        ) from exc
    stem = os.path.splitext(text)[0].strip().upper()
    if stem in _WIN_RESERVED_NAMES or text.strip().upper() in _WIN_RESERVED_NAMES:
        raise LayerSpecError(
            "目标 Gerber 名称是 Windows 保留设备名"
            "（CON/PRN/AUX/NUL/COM1..9/LPT1..9）"
        )
    return text


def normalize_layer_specs(specs) -> tuple[tuple[int, str], ...]:
    """Validate and normalize ordered ``(layer_number, name)`` pairs."""
    if specs is None:
        raise LayerSpecError("未选择任何 GDS/OAS 图层")
    try:
        items = list(specs)
    except TypeError as exc:
        raise LayerSpecError("多层 Gerber 图层配置格式无效") from exc
    if not items:
        raise LayerSpecError("未选择任何 GDS/OAS 图层")
    normalized: list[tuple[int, str]] = []
    seen_layers: dict[int, str] = {}
    seen_names: dict[str, int] = {}
    for item in items:
        if not isinstance(item, (tuple, list)) or len(item) != 2:
            raise LayerSpecError(f"非法多层图层配置: {item!r}")
        raw_layer, raw_name = item
        if isinstance(raw_layer, bool):
            raise LayerSpecError(f"非法图层号: {raw_layer!r}")
        try:
            layer = int(raw_layer)
        except (TypeError, ValueError) as exc:
            raise LayerSpecError(f"非法图层号: {raw_layer!r}") from exc
        if layer < 0:
            raise LayerSpecError(f"图层号不能为负数: {layer}")
        name = normalize_layer_name(raw_name)
        if layer in seen_layers:
            raise LayerSpecError(
                f"图层列表中包含重复层号：{layer}"
            )
        seen_layers[layer] = name
        key = name.casefold()
        if key in seen_names:
            raise LayerSpecError(
                f"图层名重复：{name!r}"
                f"（层 {seen_names[key]} 与层 {layer}）"
            )
        seen_names[key] = layer
        normalized.append((layer, name))
    return tuple(normalized)
