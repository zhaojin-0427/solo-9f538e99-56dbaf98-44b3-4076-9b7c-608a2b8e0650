"""站点 CSV 解析与校验。

规则（来自任务说明）：
* 文件必须非空，至少一行工单；
* 每行两列：本站唯一工单号、停机分钟；
* 停机分钟必须是 0~65535 的整数；
* 工单号在本次整表内不得重复；
* 自动识别并跳过表头（第二列无法解析为整数的首个非空行）；
* 兼容 UTF-8(BOM) 与中文 Excel 常见的 GB18030/GBK 编码。

任何错误都会整体拒绝，不会改动当前版本。
"""
from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field

from .db import MAX_MINUTES, MIN_MINUTES

_INT_RE = re.compile(r"[+-]?\d+")
MAX_ERRORS = 50


@dataclass
class ParseResult:
    ok: bool
    rows: list[tuple[str, int]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    encoding: str = "utf-8-sig"


def decode_csv(data: bytes) -> tuple[str, str]:
    if not data:
        return "", "empty"
    for enc in ("utf-8-sig", "gb18030"):
        try:
            return data.decode(enc), enc
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace"), "utf-8-replace"


def parse_minutes(text: str) -> int | None:
    text = text.strip()
    if not _INT_RE.fullmatch(text):
        return None
    try:
        value = int(text)
    except ValueError:
        return None
    if value < MIN_MINUTES or value > MAX_MINUTES:
        return None
    return value


def parse_csv_bytes(data: bytes) -> ParseResult:
    if data is None or len(data) == 0:
        return ParseResult(ok=False, errors=["上传的文件为空，请选择包含工单数据的 CSV。"])

    text, encoding = decode_csv(data)
    if not text.strip():
        return ParseResult(ok=False, encoding=encoding,
                           errors=["CSV 内容为空（没有任何数据行）。"])

    reader = csv.reader(io.StringIO(text))
    errors: list[str] = []
    rows: list[tuple[str, int]] = []
    seen: set[str] = set()
    first_nonblank = True
    data_row_count = 0

    for raw in reader:
        line_no = reader.line_num
        # 完全空白的行（含只有逗号/空白的行）宽容跳过
        if not raw or all((cell is None or cell.strip() == "") for cell in raw):
            continue

        if len(raw) != 2:
            errors.append(
                f"第 {line_no} 行：应有 2 列（工单号,停机分钟），实际 {len(raw)} 列。"
            )
            first_nonblank = False
            continue

        wo = raw[0].strip()
        minutes_text = raw[1].strip()

        # 首个非空行若分钟列不是整数，视为表头跳过
        if first_nonblank and parse_minutes(minutes_text) is None:
            first_nonblank = False
            continue
        first_nonblank = False
        data_row_count += 1

        if not wo:
            errors.append(f"第 {line_no} 行：工单号不能为空。")
        if parse_minutes(minutes_text) is None:
            errors.append(
                f"第 {line_no} 行：停机分钟“{minutes_text}”不是 "
                f"{MIN_MINUTES}~{MAX_MINUTES} 范围内的整数。"
            )
            continue

        minutes = parse_minutes(minutes_text)
        if wo:
            if wo in seen:
                errors.append(f"第 {line_no} 行：工单号“{wo}”在本站重复，必须唯一。")
            else:
                seen.add(wo)
        rows.append((wo, minutes if minutes is not None else -1))  # type: ignore[arg-type]

    if data_row_count == 0 and not errors:
        errors.append("CSV 没有工单数据行（只有表头或空行），要求非空 CSV。")

    if errors:
        shown = errors[:MAX_ERRORS]
        if len(errors) > MAX_ERRORS:
            shown.append(f"……另有 {len(errors) - MAX_ERRORS} 个错误未展开。")
        return ParseResult(ok=False, errors=shown, encoding=encoding)

    # 防御：过滤掉校验失败占位（正常流程到这里不会有）
    clean = [(wo, m) for wo, m in rows if wo and MIN_MINUTES <= m <= MAX_MINUTES]
    if not clean:
        return ParseResult(ok=False, encoding=encoding,
                           errors=["CSV 没有可导入的有效工单。"])

    return ParseResult(ok=True, rows=clean, encoding=encoding)
