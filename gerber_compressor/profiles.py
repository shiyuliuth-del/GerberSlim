"""Output Gerber format profiles.

Each profile describes the exact syntax/encoding family emitted by the target
formatter.  The default profile is the customer-specific RS-274X variant
documented in ``自定义RS-274X_Gerber格式规范.md``.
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


CUSTOM = OutputProfile(
    id="custom",
    label="自定义RS-274X（默认）",
    short_label="自定义RS-274X",
    encoding="gbk",
    newline="\r\n",
    coord_decimals=5,
    allow_attributes=False,
    allow_transforms=False,
    allow_comments=False,
    allow_clear_polarity=False,
    combined_region_g=True,
    g54_prefix=True,
    explicit_xy=True,
    # Standard aperture flashes are recognized during compression; the target
    # formatter emits C flashes natively and lowers R/P/O definitions once to
    # Primitive-4 %AM macros (or true-arc G36 regions when tolerance is zero).
    # Single-stroke capsule recovery is enabled: the target formatter expands
    # each D01 capsule into a compact 4-segment G36 region.  Merged-stroke
    # recovery stays disabled because multi-segment D01 paths would be
    # re-expanded into many overlapping G36 regions.
    disabled_options=("recover_merged_strokes",),
    version_display=(
        "自定义RS-274X（GBK/CRLF，FSLAX55Y55 MOMM，"
        "8 项硬约束与样板语句规范校验通过）"
    ),
    description=(
        "自定义 RS-274X：GBK/CRLF、合并头、FSLAX55Y55 公制、"
        "区域合并 G 码块、G54D 前缀、无 G04/X2 属性、零尺寸占位光圈"
    ),
)

X1 = OutputProfile(
    id="x1",
    label="Gerber X1（RS-274X Extended，无属性）",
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
    CUSTOM.id: CUSTOM,
    X1.id: X1,
    X2.id: X2,
    X3.id: X3,
}
PROFILE_ORDER = (CUSTOM.id, X1.id, X2.id, X3.id)
DEFAULT_PROFILE_ID = CUSTOM.id


def get_profile(profile_id: str | None) -> OutputProfile:
    key = (profile_id or DEFAULT_PROFILE_ID).strip().lower()
    if key in PROFILES:
        return PROFILES[key]
    if key in ("custom_rs274x", "自定义rs-274x", "自定义rs274x"):
        return CUSTOM
    raise ValueError(f"未知的输出 Gerber 版本格式: {profile_id!r}")
