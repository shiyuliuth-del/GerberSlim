"""Output Gerber format profiles.

Only standard Gerber formats (X1, X2, X3) are supported; Gerber X1 is the
default.  Each profile describes the exact syntax/encoding family emitted by
the target formatter.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class OutputProfile:
    id: str
    label: str
    short_label: str
    encoding: str
    newline: str
    coord_decimals: int
    allow_attributes: bool
    allow_transforms: bool
    allow_comments: bool
    allow_clear_polarity: bool
    combined_region_g: bool
    g54_prefix: bool
    explicit_xy: bool
    disabled_options: tuple[str, ...]
    version_display: str
    description: str

    def display(self) -> str:
        return self.version_display


X1 = OutputProfile(
    id="x1",
    label="Gerber X1（默认，RS-274X Extended，无属性）",
    short_label="Gerber X1",
    encoding="ascii",
    newline="\n",
    coord_decimals=6,
    allow_attributes=False,
    allow_transforms=False,
    allow_comments=False,
    allow_clear_polarity=True,
    combined_region_g=False,
    g54_prefix=False,
    explicit_xy=True,
    disabled_options=(),
    version_display=(
        "Gerber X1 / RS-274X Extended（100% 兼容 Gerber X1，"
        "无 X2 属性/无光圈变换，Ucamco 语法校验通过）"
    ),
    description=(
        "Gerber X1：无 X2 属性、无 LM/LR/LS、无废弃命令；"
        "固定公制 FSLAX46Y46，独立 G 代码块"
    ),
)

X2 = OutputProfile(
    id="x2",
    label="Gerber X2（2024.05，含属性）",
    short_label="Gerber X2",
    encoding="utf-8",
    newline="\n",
    coord_decimals=6,
    allow_attributes=True,
    allow_transforms=True,
    allow_comments=True,
    allow_clear_polarity=True,
    combined_region_g=False,
    g54_prefix=False,
    explicit_xy=True,
    disabled_options=(),
    version_display=(
        "Gerber X2 / RS-274X Extended（100% 兼容 Gerber X1/X2，"
        "Ucamco Gerber Layer Format Specification 2024.05 校验通过）"
    ),
    description=(
        "Gerber X2：允许 TF/TA/TO/TD 属性与 LM/LR/LS 变换，"
        "不使用 G54/G70/G71/G74 等废弃命令"
    ),
)

X3 = OutputProfile(
    id="x3",
    label="Gerber X3（2024.05，含元件属性）",
    short_label="Gerber X3",
    encoding="utf-8",
    newline="\n",
    coord_decimals=6,
    allow_attributes=True,
    allow_transforms=True,
    allow_comments=True,
    allow_clear_polarity=True,
    combined_region_g=False,
    g54_prefix=False,
    explicit_xy=True,
    disabled_options=(),
    version_display=(
        "Gerber X3 / RS-274X Extended（含 X3 元件属性扩展，"
        "向下兼容 X2/X1，Ucamco Gerber Layer Format Specification 2024.05 校验通过）"
    ),
    description=(
        "Gerber X3：2024.05 规范，允许 X2 属性与 X3 元件/装配属性，"
        "不生成废弃语法"
    ),
)

PROFILES: dict[str, OutputProfile] = {
    X1.id: X1,
    X2.id: X2,
    X3.id: X3,
}
PROFILE_ORDER = (X1.id, X2.id, X3.id)
DEFAULT_PROFILE_ID = X1.id

_REMOVED_CUSTOM_KEYS = {
    "custom",
    "custom_rs274x",
    "自定义",
    "自定义rs-274x",
    "自定义rs-274x（默认）",
    "自定义rs274x",
}


def get_profile(profile_id: str | None) -> OutputProfile:
    key = (profile_id or DEFAULT_PROFILE_ID).strip().lower()
    if key in PROFILES:
        return PROFILES[key]
    if key in _REMOVED_CUSTOM_KEYS:
        raise ValueError(
            "已取消自定义RS-274X模式，仅支持标准 Gerber 格式（x1 / x2 / x3）"
        )
    raise ValueError(
        f"未知的输出 Gerber 版本格式: {profile_id!r}（仅支持标准 Gerber：x1 / x2 / x3）"
    )
