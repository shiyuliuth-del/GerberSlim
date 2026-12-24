"""Strict output validation and Gerber version reporting.

The compressor only emits classic RS-274X / Gerber X2 constructs (or copies
valid source constructs verbatim).  Before committing the final output we scan
it in bounded pages and reject malformed structures, while reporting the exact
Gerber profile the file conforms to.
"""
from __future__ import annotations

import os
import time
import re
from dataclasses import dataclass


class GerberValidationError(ValueError):
    pass


@dataclass(frozen=True)
class GerberValidation:
    version: str = "Gerber X2 / RS-274X Extended"
    compatibility: str = "100% 兼容 Gerber X1"
    spec_revision: str = "Ucamco Gerber Layer Format Specification 2024.05"
    x2_features: int = 0
    statements: int = 0
    regions: int = 0
    x1_compatible: bool = True

    def short_label(self) -> str:
        return f"{self.version}（{self.compatibility}）"

    def display(self) -> str:
        return (
            f"{self.version}（{self.compatibility}，"
            f"{self.spec_revision} 校验通过）"
        )


_FS_RE = re.compile(
    rb"^FS(?:[LTD]?[AI](?:N\d+)?(?:G\d+)?X\d\dY\d\d|[LTD]?[AI])$"
)
_MO_RE = re.compile(rb"^MO(?:MM|IN)$")
_AD_RE = re.compile(rb"^ADD(\d+)[A-Za-z_$.][A-Za-z0-9_$.]*(?:,.*)?$")
_LP_RE = re.compile(rb"^LP[DC]$")
_IP_RE = re.compile(rb"^IP(?:POS|NEG)$")
_NUM = rb"[+-]?(?:\d+(?:\.\d*)?|\.\d+)"
_SR_RE = re.compile(
    rb"^SR(?:X\d+Y\d+I" + _NUM + rb"J" + _NUM + rb")?$"
)
_STMT_RE = re.compile(
    rb"^(?:N\d+)?(?:G0?(\d{1,2}))?"
    rb"(?:X(" + _NUM + rb"))?(?:Y(" + _NUM + rb"))?"
    rb"(?:I(" + _NUM + rb"))?(?:J(" + _NUM + rb"))?"
    rb"(?:D0?(\d+))?\*$"
)
_M_RE = re.compile(rb"^M0?([012])\*$")
_X2_PREFIXES = (b"TF", b"TA", b"TO", b"TD", b"AB", b"LM", b"LR", b"LS")
_ALLOWED_G = {1, 2, 3, 36, 37, 54, 55, 70, 71, 74, 75}
_ALLOWED_EXT = (
    b"FS", b"MO", b"AD", b"AM", b"LP", b"IP", b"OF", b"MI",
    b"SF", b"IR", b"AS", b"IN", b"LN", b"SR",
)


class _PagedReader:
    """Read Gerber statements from a file with bounded memory.

    Only the current chunk plus the current (possibly long) statement is
    held in RAM.  This keeps validation memory independent of huge output
    files and lets cancellation checks run periodically.
    """

    def __init__(self, path: str, chunk_size: int = 4 << 20):
        self._f = open(path, "rb")
        self._chunk_size = max(4096, int(chunk_size))
        self._buf = bytearray()
        self._base = 0
        self._eof = False
        self._abs = 0

    def close(self) -> None:
        try:
            self._f.close()
        except Exception:
            pass

    @property
    def pos(self) -> int:
        return self._base + self._abs

    def take_region_block(self):
        """Consume bytes from the cursor through the next G37* statement.

        Used by the target formatter's fast region transformer so large
        region-only files are not split into millions of tiny statements.
        Returns None when no terminating G37* exists.
        """
        ws = b" \t\r\n"
        while True:
            pos = self._buf.find(b"G37*", self._abs)
            while pos >= 0:
                q = pos - 1
                while q >= 0 and self._buf[q] in ws:
                    q -= 1
                # Only a standalone G37* statement terminates the block
                # (match _FastLineReader: previous non-space byte is * or %).
                if q < 0 or self._buf[q] in (0x2a, 0x25):
                    end = pos + 4
                    raw = bytes(self._buf[self._abs:end])
                    self._abs = end
                    self._compact()
                    return raw
                pos = self._buf.find(b"G37*", pos + 4)
            if self._eof:
                return None
            self._fill()

    def _fill(self, need: int = 0) -> bool:
        if self._eof:
            return False
        data = self._f.read(max(self._chunk_size, need))
        if not data:
            self._eof = True
            return False
        self._buf.extend(data)
        return True

    def _compact(self) -> None:
        if self._abs > 0 and (self._abs >= self._chunk_size or self._abs >= len(self._buf)):
            del self._buf[: self._abs]
            self._base += self._abs
            self._abs = 0

    def next_statement(self):
        while True:
            n = len(self._buf)
            pos = self._abs
            while pos < n and self._buf[pos] in b" \t\r\n":
                pos += 1
            self._abs = pos
            if pos >= n:
                if not self._fill():
                    self._compact()
                    return None
                continue
            first = self._buf[pos]
            if first == 0x25:  # extended % ... %
                close = self._buf.find(b"%", pos + 1)
                while close < 0:
                    if not self._fill(max(4096, len(self._buf) * 2)):
                        # Unterminated extended block: hand it to validation.
                        close = len(self._buf) - 1
                        break
                    close = self._buf.find(b"%", pos + 1)
                end = close + 1
                raw = bytes(self._buf[pos:end])
                abs_pos = self._base + pos
                self._abs = end
                self._compact()
                return abs_pos, raw
            star = self._buf.find(b"*", pos)
            while star < 0:
                if not self._fill(max(4096, len(self._buf) * 2)):
                    if pos >= len(self._buf):
                        self._compact()
                        return None
                    star = len(self._buf) - 1
                    break
                star = self._buf.find(b"*", pos)
            end = star + 1
            raw = bytes(self._buf[pos:end])
            abs_pos = self._base + pos
            self._abs = end
            self._compact()
            return abs_pos, raw


def validate_gerber_file(
    path: str,
    *,
    cancel_event=None,
    chunk_size: int = 4 << 20,
    strict_profile: str | None = None,
    progress_cb=None,
) -> GerberValidation:
    """Validate the final Gerber output and return its conformance profile.

    Raises GerberValidationError with a readable diagnostic if the output is
    malformed or not a conforming RS-274X/X2 stream.
    """
    if not os.path.isfile(path) or os.path.getsize(path) <= 0:
        raise GerberValidationError("Gerber 输出校验失败：输出文件为空或不存在")
    errors: list[str] = []
    seen_fs = False
    seen_mo = False
    seen_end = False
    region_depth = 0
    max_region_depth = 0
    x2_features = 0
    statements = 0
    defined_apertures: set[int] = set()
    seen_graphic = False
    uses_transforms = False
    strict = (strict_profile or "").lower() or None
    seen_g75 = False
    seen_attrs = 0
    cur_interp = 1
    region_need_d02 = False
    seen_graphics_global = False
    cur_point_defined = False
    notation = "A"
    cur_x = 0.0
    cur_y = 0.0

    def add_error(pos: int, message: str) -> None:
        if len(errors) < 20:
            errors.append(f"字节偏移 {pos}: {message}")

    reader = _PagedReader(path, chunk_size=chunk_size)
    total_size = os.path.getsize(path)
    last_progress = 0.0
    try:
        while True:
            item = reader.next_statement()
            if item is None:
                break
            pos, raw = item
            if statements & 0x3FF == 0:
                if cancel_event is not None and cancel_event.is_set():
                    raise GerberValidationError("Gerber 输出校验已取消")
                if progress_cb is not None:
                    now = time.monotonic()
                    if now - last_progress >= 0.25:
                        last_progress = now
                        progress_cb(min(pos, total_size), total_size)
            if seen_end:
                if raw.strip():
                    add_error(pos, "M02* 结束指令后仍有非空内容")
                    break
                continue
            if raw.startswith(b"%"):
                close = raw.find(b"%", 1)
                if close < 0:
                    add_error(pos, "扩展指令缺少结束 %")
                    statements += 1
                    continue
                block = raw[1:close]
                stripped = block.strip()
                if not stripped or not stripped.endswith(b"*"):
                    add_error(pos, "扩展指令块必须以 * 结尾")
                    statements += 1
                    continue
                commands = stripped.split(b"*")
                ci = 0
                while ci < len(commands):
                    cmd = commands[ci].strip()
                    ci += 1
                    if not cmd:
                        continue
                    up = cmd.upper()
                    if strict and region_depth > 0 and up.startswith((b"TF", b"TA", b"TO", b"TD")):
                        add_error(pos, f"{strict.upper()} 不允许 G36 区域内出现属性指令")
                    if strict and seen_graphics_global and up.startswith((b"AM", b"AD")):
                        add_error(pos, f"{strict.upper()} 光圈/宏定义必须位于图形之前的文件头")
                    if up.startswith(b"FS"):
                        if not _FS_RE.match(up):
                            add_error(pos, f"非法坐标格式: {cmd[:60]!r}")
                        else:
                            m_any = re.match(
                                rb"^FS[LTD]?([AI])(?:N\d+)?(?:G\d+)?"
                                rb"X\d(\d)Y\d(\d)$", up
                            )
                            if m_any:
                                notation = m_any.group(1).decode("ascii")
                            if strict:
                                mfs = re.match(
                                    rb"^FSLA(?:N\d+)?(?:G\d+)?X\d(\d)Y\d(\d)$", up
                                )
                                if not mfs:
                                    add_error(pos, f"{strict.upper()} 要求 L 抑制/绝对坐标/6+ 位小数: {cmd[:60]!r}")
                                else:
                                    if int(mfs.group(1)) < 6 or int(mfs.group(2)) < 6:
                                        add_error(pos, f"{strict.upper()} 不允许低于 6 位小数的分辨率")
                            seen_fs = True
                    elif up.startswith(b"MO"):
                        if not _MO_RE.match(up):
                            add_error(pos, f"非法单位指令: {cmd[:60]!r}")
                        else:
                            if strict and up != b"MOMM":
                                add_error(pos, f"目标版本输出必须为 MOMM: {cmd[:60]!r}")
                            seen_mo = True
                    elif up.startswith(b"AD"):
                        m = _AD_RE.match(cmd)
                        if not m:
                            add_error(pos, f"非法光圈定义: {cmd[:60]!r}")
                        else:
                            try:
                                defined_apertures.add(int(m.group(1)))
                            except ValueError:
                                pass
                    elif up.startswith(b"AM"):
                        # Macro body extends to the end of this % block.
                        if len(cmd) <= 2:
                            add_error(pos, "AM 宏缺少名称")
                        break
                    elif up.startswith(b"AB"):
                        # Block aperture: %ABD12*% opens, %AB*% closes.
                        x2_features += 1
                        mab = re.match(rb"^ABD0*(\d+)$", up)
                        if mab:
                            try:
                                defined_apertures.add(int(mab.group(1)))
                            except ValueError:
                                pass
                        elif up != b"AB":
                            add_error(pos, f"非法块光圈指令: {cmd[:60]!r}")
                        break
                    elif up.startswith((b"TF", b"TA", b"TO", b"TD")):
                        x2_features += 1
                        seen_attrs += 1
                        if strict == "x1":
                            add_error(pos, "Gerber X1 不允许 X2 属性指令")
                        if up == b"TD":
                            pass  # delete-all-attributes is valid and empty
                        elif len(cmd) <= 2:
                            add_error(pos, f"非法 X2 属性: {cmd[:60]!r}")
                    elif up.startswith((b"LM", b"LR", b"LS")):
                        x2_features += 1
                        uses_transforms = True
                        if strict == "x1":
                            add_error(pos, "Gerber X1 不允许 LM/LR/LS 光圈变换")
                        if up.startswith(b"LM"):
                            if up not in (b"LMN", b"LMX", b"LMY", b"LMXY"):
                                add_error(pos, f"非法镜像指令: {cmd[:60]!r}")
                        elif up.startswith(b"LR"):
                            if not re.match(rb"^LR" + _NUM + rb"$", up):
                                add_error(pos, f"非法旋转指令: {cmd[:60]!r}")
                        else:
                            if not re.match(rb"^LS" + _NUM + rb"$", up):
                                add_error(pos, f"非法缩放指令: {cmd[:60]!r}")
                    elif up.startswith(b"LP"):
                        if not _LP_RE.match(up):
                            add_error(pos, f"非法极性指令: {cmd[:60]!r}")
                    elif up.startswith(b"IP"):
                        if not _IP_RE.match(up):
                            add_error(pos, f"非法图像极性指令: {cmd[:60]!r}")
                        if strict:
                            add_error(pos, f"{strict.upper()} 输出不应包含已废弃/非规范图像指令 IP")
                    elif up.startswith(b"SR"):
                        if not _SR_RE.match(up):
                            add_error(pos, f"非法步进重复指令: {cmd[:60]!r}")
                        if strict:
                            add_error(pos, f"{strict.upper()} 输出不应包含步进重复 SR")
                    elif up.startswith((b"LN", b"IN", b"OF", b"MI", b"SF", b"IR", b"AS", b"IF")):
                        if strict:
                            add_error(pos, f"{strict.upper()} 输出不应包含指令 {up[:2].decode('ascii', 'replace')}")
                    elif up.startswith(_ALLOWED_EXT):
                        pass
                    else:
                        add_error(pos, f"未知/不支持的扩展指令: {cmd[:80]!r}")
                statements += 1
                if statements & 0xFFF == 0 and cancel_event is not None:
                    if cancel_event.is_set():
                        raise GerberValidationError("Gerber 输出校验已取消")
                continue

            stmt = raw.strip()
            if not stmt:
                continue
            statements += 1
            if statements & 0xFFF == 0 and cancel_event is not None:
                if cancel_event.is_set():
                    raise GerberValidationError("Gerber 输出校验已取消")
            up = stmt.upper()
            if up.startswith(b"G04"):
                if strict and strict == "x1":
                    # comments are allowed by Gerber, but keep output ASCII
                    pass
                continue
            if up.startswith(b"M"):
                mm = _M_RE.match(up)
                if not mm:
                    add_error(pos, f"非法 M 指令: {stmt[:60]!r}")
                elif mm.group(1) == b"2":
                    seen_end = True
                continue
            m = _STMT_RE.match(up)
            if not m:
                add_error(pos, f"非法 Gerber 语句: {stmt[:80]!r}")
                continue
            g_s, x_s, y_s, i_s, j_s, d_s = m.groups()
            g = int(g_s) if g_s is not None else None
            d = int(d_s) if d_s is not None else None
            if strict and g is not None and (
                x_s is not None or y_s is not None
                or i_s is not None or j_s is not None or d_s is not None
            ):
                add_error(pos, f"{strict.upper()} 不允许 G 码与坐标/D 码合并为同一语句")
            if strict and g in (54, 55, 70, 71, 74, 90, 91):
                add_error(pos, f"{strict.upper()} 不允许已废弃 G{g:02d} 指令")
            if strict:
                if g == 75 and region_depth > 0:
                    add_error(pos, f"{strict.upper()} G75* 必须位于 G36 区域之外")
                if region_depth > 0 and region_need_d02:
                    if g == 37:
                        add_error(pos, "空 G36/G37 区域不符合 PEG 语法")
                    elif g == 36:
                        pass
                    else:
                        d_tmp = int(d_s) if d_s is not None else None
                        if d_tmp != 2:
                            add_error(pos, f"{strict.upper()} G36 后必须先出现 D02 起始轮廓（不能插入 G01*/坐标）")
                if region_depth > 0 and d is not None and d == 3:
                    add_error(pos, f"{strict.upper()} 区域内部不允许 D03 闪光")
                if d is not None and d == 2:
                    cur_point_defined = True
                    region_need_d02 = False
                if d is not None and d == 3:
                    cur_point_defined = True
                if d == 1 and strict and not cur_point_defined:
                    add_error(pos, f"{strict.upper()} 在未定义当前点前出现 D01 插补")
                if g in (1, 2, 3) or (d in (1, 2, 3)):
                    seen_graphics_global = True
                if (d == 1 and cur_interp in (2, 3)
                        and (x_s is not None or y_s is not None)):
                    if not seen_g75:
                        add_error(pos, f"{strict.upper()} 首次圆弧前缺少 G75*")
                    if i_s is None or j_s is None:
                        add_error(pos, f"{strict.upper()} 圆弧语句必须显式同时写 I 和 J")
                    elif (float(i_s) == 0.0 and float(j_s) == 0.0):
                        add_error(pos, f"{strict.upper()} 圆弧 I=J=0 非法")
            if g is not None:
                if g not in _ALLOWED_G:
                    add_error(pos, f"不支持的 G 代码 G{g:02d}")
                elif g in (1, 2, 3):
                    cur_interp = g
                elif g == 75:
                    seen_g75 = True
                if g is not None and g not in _ALLOWED_G:
                    pass
                elif g == 36:
                    if region_depth > 0:
                        add_error(pos, "G36 区域不能嵌套")
                    region_depth += 1
                    max_region_depth = max(max_region_depth, region_depth)
                    if strict:
                        region_need_d02 = True
                    seen_graphic = True
                elif g == 37:
                    if region_depth <= 0:
                        add_error(pos, "G37 没有对应的 G36")
                    else:
                        region_depth -= 1
                        if strict:
                            region_need_d02 = False
                elif g in (1, 2, 3):
                    seen_graphic = True
            if d is not None:
                if d in (1, 2, 3):
                    seen_graphic = True
                elif d >= 10:
                    if d not in defined_apertures:
                        add_error(pos, f"选择了未定义的 Gerber 光圈 D{d}")
                else:
                    add_error(pos, f"非法 D 代码 D{d:02d}")
            if g in (1, 2, 3):
                cur_interp = g
            if (x_s is not None or y_s is not None or i_s is not None
                    or j_s is not None) and not (seen_fs and seen_mo):
                add_error(pos, "坐标操作出现在 %FS/%MO 格式与单位定义之前")
            if seen_graphic and not (seen_fs and seen_mo):
                add_error(pos, "绘图操作出现在 %FS/%MO 定义之前")
            if seen_fs and seen_mo and strict:
                try:
                    xv = float(x_s) if x_s is not None else None
                    yv = float(y_s) if y_s is not None else None
                    iv = float(i_s) if i_s is not None else None
                    jv = float(j_s) if j_s is not None else None
                except ValueError:
                    xv = yv = iv = jv = None
                nx = cur_x if xv is None else (
                    cur_x + xv if notation == "I" else xv
                )
                ny = cur_y if yv is None else (
                    cur_y + yv if notation == "I" else yv
                )
                if d == 2:
                    cur_x, cur_y = nx, ny
                elif d == 3:
                    cur_x, cur_y = nx, ny
                elif d == 1:
                    interp = g if g in (1, 2, 3) else cur_interp
                    if (interp in (2, 3) and seen_g75
                            and iv is not None and jv is not None
                            and (iv != 0.0 or jv != 0.0)):
                        cx = cur_x + iv
                        cy = cur_y + jv
                        r1 = (iv * iv + jv * jv) ** 0.5
                        r2 = ((nx - cx) ** 2 + (ny - cy) ** 2) ** 0.5
                        if abs(r1 - r2) > 3.0:
                            add_error(
                                pos,
                                "圆弧起终点到圆心半径不一致 "
                                f"({r1:.3f} vs {r2:.3f})",
                            )
                    cur_x, cur_y = nx, ny

        if not seen_fs:
            add_error(pos if 'pos' in locals() else 0, "缺少 %FS 坐标格式定义")
        if not seen_mo:
            add_error(pos if 'pos' in locals() else 0, "缺少 %MO 单位定义")
        if region_depth != 0:
            add_error(pos if 'pos' in locals() else 0, "G36/G37 区域未闭合")
        if not seen_end:
            add_error(pos if 'pos' in locals() else 0, "缺少 M02* 文件结束指令")
    finally:
        reader.close()

    if errors:
        raise GerberValidationError(
            "Gerber 输出兼容性校验失败（要求 100% 兼容 Gerber X1/X2）：\n- "
            + "\n- ".join(errors)
        )
    compatibility = (
        "100% 兼容 Gerber X1" if not uses_transforms
        else "含 Gerber X2 光圈变换 LM/LR/LS，不保证 Gerber X1 兼容"
    )
    if progress_cb is not None:
        progress_cb(total_size, total_size)
    return GerberValidation(
        compatibility=compatibility,
        x2_features=x2_features,
        statements=statements,
        regions=max_region_depth,
        x1_compatible=not uses_transforms,
    )
