"""
FormAgent 原格式保真回填渲染引擎。

模块定位：
    1. 将确认或试填的表单数据安全回填至原始 .xlsx / .docx 模板副本中；
    2. Excel：自动命中合并单元格左上角锚点、保护原公式列/公式格绝不覆盖、保留字体边框列宽；
    3. Word：支持跨 Run 拆分的 {{placeholder}} 替换（保留首 Run 样式）及表格按样例行深拷贝扩展；
    4. 单页凭证超行（len(items) > max_rows）时抛出 CapacityExceededError 阻止生成并保留草稿；
    5. 正式出表采用「同目录 .tmp 写入 -> 回读校验 -> os.replace 原子替换」，杜绝半截文件。

核心边界：
    - 绝不修改封存的原模板文件，每次均基于原件重新生成新副本。
    - 缺单价、缺金额写入空单元格（None / ""），绝不填 0。

外部依赖：
    - copy / os / re / uuid / pathlib（Python 标准库）
    - openpyxl / python-docx
    - formagent.schemas
"""

# ==================== 【块 1】标准库与第三方文档库导入 ====================
from __future__ import annotations

import copy  # 深拷贝 Word XML 样例行元素
import os  # 原子替换 os.replace
import re  # 匹配 Word {{placeholder}} 占位符
import uuid  # 生成试填临时文件唯一标识
from pathlib import Path  # 路径校验与安全拼接
from typing import Any  # 通用类型标注

import openpyxl  # .xlsx 读写与合并格/公式保护
from docx import Document  # .docx 段落与表格 XML 操作

from formagent.schemas import TemplateSpec  # 模板绑定规格

# 匹配 {{ field }} 占位符
_PH_PATTERN = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")


# ==================== 【块 2】容量超限异常与文件完整性校验 ====================
class CapacityExceededError(ValueError):
    """
    单页凭证模板明细行数超出容量上限时抛出的受控异常。

    用途：
        阻止截断或覆盖模板底部签字/合计区，由上层保留完整草稿并提示用户拆单或换用连续模板。
    """

    def __init__(self, actual_rows: int, max_rows: int) -> None:
        """
        初始化容量超限异常并记录实际行数与模板上限。

        参数：
            actual_rows: 当前草稿明细总行数。
            max_rows: 单页模板允许的最大明细行数。

        返回值：
            None。
        """
        # 保存实际行数与容量上限，供上层构造提示信息
        self.actual_rows = actual_rows
        self.max_rows = max_rows
        # 调用父类构造器生成中文错误提示
        super().__init__(
            f"当前明细共 {actual_rows} 行，已超出单页模板最大容量 {max_rows} 行；"
            "已保留完整草稿，请拆单提交或改用容量更大的/连续台账模板。"
        )


class MixedUnitFormulaError(ValueError):
    """
    混合计量单位录入且原模板数量列存在无条件汇总公式时抛出的受控异常。

    用途：
        在出表前拦截会把不同计量单位（如吨与方）错误相加的危险模板，
        保留草稿并提示用户按单位拆单或换用无数量总计/分单位汇总模板。
    """

    def __init__(self, formula_cells: list[dict[str, str]], units: list[str]) -> None:
        """
        初始化混合单位误加公式异常，记录冲突公式格坐标与混录单位列表。

        参数：
            formula_cells: 命中的无条件汇总公式单元格列表（每项含 coord 与 formula）。
            units: 本次明细中检出的去重非空计量单位列表。

        返回值：
            None。
        """
        self.formula_cells = formula_cells
        self.units = units
        # 拼接冲突单元格坐标与原公式，便于用户和开发者直观定位问题
        cell_desc = "、".join(f"{item['coord']}({item['formula']})" for item in formula_cells)
        units_desc = "、".join(units)
        super().__init__(
            f"检测到混合计量单位（{units_desc}），且原模板数量列存在无条件汇总公式 {cell_desc}，"
            "继续生成会导致不同单位被错误相加！已拦截出表并保留完整草稿，"
            "请按单位拆单提交，或改用不含数量总计/支持分单位汇总的模板。"
        )


def _strip_conditional_aggregates(formula_body: str) -> str:
    """
    从公式文本中剔除 SUMIF / SUMIFS 等条件聚合子表达式，避免误判合法的分单位统计公式。

    参数：
        formula_body: 去除前导等号后的公式字符串。

    返回值：
        剔除条件聚合函数调用后的剩余公式文本。
    """
    result = formula_body
    # 匹配 SUMIF( / SUMIFS( / AVERAGEIF( / AVERAGEIFS( / COUNTIF( / COUNTIFS(
    cond_re = re.compile(r"\b(?:SUMIFS|SUMIF|AVERAGEIFS|AVERAGEIF|COUNTIFS|COUNTIF)\s*\(", re.IGNORECASE)
    while True:
        match = cond_re.search(result)
        if not match:
            break
        # 从左括号开始做括号配对，整段剥离该条件聚合函数调用
        start = match.start()
        depth = 0
        end = match.end() - 1
        for pos in range(end, len(result)):
            if result[pos] == "(":
                depth += 1
            elif result[pos] == ")":
                depth -= 1
                if depth == 0:
                    end = pos
                    break
        result = result[:start] + " " + result[end + 1 :]
    return result


def _refs_overlap_qty_detail_rows(
    expr_text: str,
    qty_col_letter: str,
    start_row: int,
    max_rows: int | None,
) -> bool:
    """
    判断无条件求和参数片段是否引用了数量列明细行区间（至少 1 个区间或 >=2 个单格）。

    参数：
        expr_text: 求和函数的参数文本或公式主体。
        qty_col_letter: 数量列字母（如 E）。
        start_row: 明细起始行号（1 基）。
        max_rows: 单页最大明细行数（None 表示不限上界）。

    返回值：
        True 表示命中数量列明细区间无条件求和；False 表示未命中。
    """
    col = re.escape(qty_col_letter.upper())
    upper_row = (start_row + max_rows - 1) if max_rows is not None else 10**9

    # 1. 匹配列区间引用，如 E7:E14、$E$7:$E$14、E7:G14（含跨列涵盖数量列的情况）
    range_re = re.compile(r"\$?([A-Za-z]+)\$?(\d+)\s*:\s*\$?([A-Za-z]+)\$?(\d+)")
    qty_col_idx = openpyxl.utils.column_index_from_string(qty_col_letter.upper())
    for m in range_re.finditer(expr_text):
        c1 = openpyxl.utils.column_index_from_string(m.group(1).upper())
        r1 = int(m.group(2))
        c2 = openpyxl.utils.column_index_from_string(m.group(3).upper())
        r2 = int(m.group(4))
        lo_c, hi_c = min(c1, c2), max(c1, c2)
        lo_r, hi_r = min(r1, r2), max(r1, r2)
        # 若引用区域覆盖数量列且与明细行区间至少重叠 2 行，视为危险无条件求和
        overlap_start = max(lo_r, start_row)
        overlap_end = min(hi_r, upper_row)
        if lo_c <= qty_col_idx <= hi_c and overlap_end - overlap_start >= 1:
            return True

    # 2. 匹配多个数量列单元格直接引用（如 SUM(E7,E8) 或 =E7+E8）
    single_re = re.compile(rf"(?<![A-Za-z0-9_])\$?{col}\$?(\d+)(?![A-Za-z0-9_:])", re.IGNORECASE)
    hit_rows: set[int] = set()
    for m in single_re.finditer(expr_text):
        r_num = int(m.group(1))
        if start_row <= r_num <= upper_row:
            hit_rows.add(r_num)
    return len(hit_rows) >= 2


def detect_unconditional_qty_sum_formulas(
    ws: openpyxl.worksheet.worksheet.Worksheet,
    qty_col_letter: str,
    start_row: int,
    max_rows: int | None = None,
) -> list[dict[str, str]]:
    """
    扫描工作表中所有对数量列明细行执行无条件求和的危险公式格。

    覆盖模式：
        - SUM(...) / SUBTOTAL(9|109, ...)
        - 直接相加表达式（如 =E7+E8+E9）
        - 兼容绝对引用 $E$7:$E$14 与大小写，显式排除 SUMIF / SUMIFS 条件汇总。

    参数：
        ws: openpyxl 工作表对象。
        qty_col_letter: 数量列字母（如 E）。
        start_row: 明细起始行号。
        max_rows: 模板明细最大容量（None 表示不限上界）。

    返回值：
        命中风险的公式列表，每项为 {"coord": 坐标, "formula": 原公式}。
    """
    if not qty_col_letter:
        return []
    risky: list[dict[str, str]] = []
    # 匹配 SUM(...) 与 SUBTOTAL(9|109, ...) 函数调用
    sum_call_re = re.compile(r"\bSUM\s*\(([^()]*)\)", re.IGNORECASE)
    subtotal_re = re.compile(r"\bSUBTOTAL\s*\(\s*(?:9|109)\s*,([^()]*)\)", re.IGNORECASE)
    # 若明细区间内公式引用到自身，仍按坐标与原文逐格核查
    for row_cells in ws.iter_rows(min_row=1, max_row=ws.max_row or 1, min_col=1, max_col=ws.max_column or 1):
        for cell in row_cells:
            val = cell.value
            if not (isinstance(val, str) and val.startswith("=")):
                continue
            body = _strip_conditional_aggregates(val[1:])
            is_risky = False
            # 检查 SUM(...) 参数
            for m in sum_call_re.finditer(body):
                if _refs_overlap_qty_detail_rows(m.group(1), qty_col_letter, start_row, max_rows):
                    is_risky = True
                    break
            # 检查 SUBTOTAL(9|109, ...) 参数
            if not is_risky:
                for m in subtotal_re.finditer(body):
                    if _refs_overlap_qty_detail_rows(m.group(1), qty_col_letter, start_row, max_rows):
                        is_risky = True
                        break
            # 检查直接用 + 号拼接两个及以上数量列单元格（如 =E7+E8）
            if not is_risky and "+" in body:
                if _refs_overlap_qty_detail_rows(body, qty_col_letter, start_row, max_rows):
                    is_risky = True
            if is_risky:
                risky.append({"coord": cell.coordinate, "formula": val})
    return risky


def check_mixed_unit_formula_risk(
    orig_template_path: Path,
    spec: TemplateSpec,
    items: list[dict[str, Any]],
) -> None:
    """
    前置校验：若本次明细包含 >= 2 种不同计量单位且原模板数量列存在无条件汇总公式，立即拦截。

    参数：
        orig_template_path: 只读封存的原模板文件路径。
        spec: 模板绑定规格。
        items: 待写入明细行列表。

    返回值：
        None（存在风险时直接抛出 MixedUnitFormulaError）。
    """
    if spec.file_type != "xlsx" or not spec.detail_table.enabled or not items:
        return
    # 查找数量列与单位列配置（不同时具备则无法判定混单位）
    qty_col = next((c for c in spec.detail_table.columns if c.semantic_role == "quantity"), None)
    unit_col = next((c for c in spec.detail_table.columns if c.semantic_role == "unit"), None)
    if not qty_col or not unit_col:
        return

    # 仅收集存在有效数量值的行所对应的非空计量单位（去重保序）
    distinct_units: list[str] = []
    seen_units: set[str] = set()
    for row in items:
        raw_qty = row.get(qty_col.field_key)
        if raw_qty is None or str(raw_qty).strip() == "":
            continue
        raw_unit = row.get(unit_col.field_key)
        unit_txt = str(raw_unit).strip() if raw_unit is not None else ""
        if unit_txt and unit_txt not in seen_units:
            seen_units.add(unit_txt)
            distinct_units.append(unit_txt)

    # 只有出现 >= 2 种不同单位时才触发公式风险扫描
    if len(distinct_units) < 2:
        return

    wb = openpyxl.load_workbook(orig_template_path, data_only=False)
    try:
        target_sheet = spec.detail_table.sheet_name or wb.sheetnames[0]
        if target_sheet not in wb.sheetnames:
            return
        ws = wb[target_sheet]
        risky_cells = detect_unconditional_qty_sum_formulas(
            ws=ws,
            qty_col_letter=qty_col.column_ref,
            start_row=spec.detail_table.start_row,
            max_rows=spec.detail_table.max_rows,
        )
        if risky_cells:
            raise MixedUnitFormulaError(risky_cells, distinct_units)
    finally:
        wb.close()


def verify_generated_file(file_path: Path) -> bool:
    """
    回读校验生成后的 .xlsx 或 .docx 文件是否可读且未损坏。

    参数：
        file_path: 待校验的目标文件路径。

    返回值：
        True 表示文件完整可读；False 表示损坏或不存在。
    """
    if not file_path.exists() or file_path.stat().st_size == 0:
        return False
    ext = file_path.suffix.lower()
    try:
        if ext == ".xlsx":
            wb = openpyxl.load_workbook(file_path, data_only=False)
            ok = len(wb.sheetnames) > 0
            wb.close()
            return ok
        if ext == ".docx":
            doc = Document(str(file_path))
            return (len(doc.paragraphs) + len(doc.tables)) >= 0
    except Exception:
        return False
    return False


# ==================== 【块 3】Excel (.xlsx) 保真写入辅助 ====================
def _resolve_merged_anchor(ws: openpyxl.worksheet.worksheet.Worksheet, coord: str) -> str:
    """
    若目标单元格位于合并区域内，自动映射到该合并区域的左上角锚点坐标。

    参数：
        ws: openpyxl 工作表对象。
        coord: 原始目标坐标（如 C3）。

    返回值：
        合并区域左上角坐标（若未合并则原样返回）。
    """
    cell = ws[coord]
    for rng in ws.merged_cells.ranges:
        if rng.min_row <= cell.row <= rng.max_row and rng.min_col <= cell.column <= rng.max_col:
            return f"{openpyxl.utils.get_column_letter(rng.min_col)}{rng.min_row}"
    return coord


def _safe_write_excel_cell(
    ws: openpyxl.worksheet.worksheet.Worksheet,
    coord: str,
    value: Any,
    field_type: str = "text",
) -> None:
    """
    安全写入 Excel 单元格：自动解析合并锚点、保护原公式格、保留原样样式。

    参数：
        ws: openpyxl 工作表对象。
        coord: 目标单元格坐标。
        value: 待写入的值（None 表示留空）。
        field_type: 字段类型（text/number/integer/date）。

    返回值：
        None。
    """
    anchor = _resolve_merged_anchor(ws, coord)
    cell = ws[anchor]
    # 若原单元格本身包含 Excel 公式，严格跳过写入，绝不覆盖公式
    if isinstance(cell.value, str) and cell.value.startswith("="):
        return
    if value is None or (isinstance(value, str) and value.strip() == ""):
        cell.value = None
        return
    # 文本型保留字符串（如前导零编号 00123），防止被 Excel 自动转成数字丢前导零
    if field_type == "text":
        cell.value = str(value)
        cell.number_format = "@"
    elif field_type in ("number", "integer"):
        try:
            num = int(float(value)) if field_type == "integer" else float(value)
            cell.value = num
        except (ValueError, TypeError):
            cell.value = str(value)
    else:
        cell.value = str(value)


def _render_xlsx(
    orig_template_path: Path,
    tmp_output_path: Path,
    spec: TemplateSpec,
    header: dict[str, Any],
    items: list[dict[str, Any]],
) -> None:
    """
    将表头与明细回填到 .xlsx 模板副本并保存至临时文件。

    参数：
        orig_template_path: 只读封存的原模板路径。
        tmp_output_path: 临时输出路径（.tmp）。
        spec: 模板绑定规格。
        header: 表头数据字典。
        items: 明细行列表。

    返回值：
        None。
    """
    if spec.ledger_mode == "voucher" and spec.detail_table.max_rows is not None:
        if len(items) > spec.detail_table.max_rows:
            raise CapacityExceededError(len(items), spec.detail_table.max_rows)

    # 写入前再次执行通用混合单位误加公式检查，防止绕过路由直接调用渲染器出表
    check_mixed_unit_formula_risk(orig_template_path, spec, items)

    wb = openpyxl.load_workbook(orig_template_path, data_only=False)
    try:
        default_sheet = wb.sheetnames[0]
        # 1. 回填表头字段
        for hf in spec.header_fields:
            target_sname = hf.sheet_name or default_sheet
            if target_sname not in wb.sheetnames:
                continue
            ws = wb[target_sname]
            _safe_write_excel_cell(ws, hf.target_ref, header.get(hf.field_key), hf.field_type)

        # 2. 回填明细表行
        if spec.detail_table.enabled and spec.detail_table.columns:
            detail_sname = spec.detail_table.sheet_name or default_sheet
            if detail_sname in wb.sheetnames:
                ws_d = wb[detail_sname]
                start_row = spec.detail_table.start_row
                for idx, row_data in enumerate(items):
                    cur_row = start_row + idx
                    for col in spec.detail_table.columns:
                        # 明确标记为公式列的直接跳过，交由 Excel 打开时重算
                        if col.is_formula_col:
                            continue
                        coord = f"{col.column_ref}{cur_row}"
                        _safe_write_excel_cell(ws_d, coord, row_data.get(col.field_key), col.field_type)

        # 保存到临时路径
        wb.save(tmp_output_path)
    finally:
        wb.close()


# ==================== 【块 4】Word (.docx) 保真写入辅助 ====================
def _replace_placeholders_in_paragraph(paragraph: Any, mapping: dict[str, str]) -> None:
    """
    安全替换 Word 段落中的 {{placeholder}}，支持跨 Run 拆分且保留首 Run 格式样式。

    参数：
        paragraph: python-docx Paragraph 对象。
        mapping: 占位符键名到替换文本的映射字典。

    返回值：
        None。
    """
    full_text = paragraph.text or ""
    if "{{" not in full_text:
        return

    def _sub_fn(match: re.Match[str]) -> str:
        """
        正则替换回调：根据占位符键名从映射表中读取替换文本。

        参数：
            match: 正则匹配到的 {{key}} 对象。

        返回值：
            映射表中的对应文本，未命中则返回空字符串。
        """
        # 去除占位符两侧空白后查表
        key = match.group(1).strip()
        return mapping.get(key, "")

    new_text = _PH_PATTERN.sub(_sub_fn, full_text)
    if new_text == full_text:
        return

    # 保留第一个 Run 的字体/字号/加粗样式，清空后续 Run 避免残留碎片
    if paragraph.runs:
        paragraph.runs[0].text = new_text
        for extra_run in paragraph.runs[1:]:
            extra_run.text = ""
    else:
        paragraph.text = new_text


def _render_docx(
    orig_template_path: Path,
    tmp_output_path: Path,
    spec: TemplateSpec,
    header: dict[str, Any],
    items: list[dict[str, Any]],
) -> None:
    """
    将表头占位符与明细表格行回填到 .docx 模板副本并保存至临时文件。

    参数：
        orig_template_path: 只读封存的原模板路径。
        tmp_output_path: 临时输出路径（.tmp）。
        spec: 模板绑定规格。
        header: 表头数据字典。
        items: 明细行列表。

    返回值：
        None。
    """
    if spec.ledger_mode == "voucher" and spec.detail_table.max_rows is not None:
        if len(items) > spec.detail_table.max_rows:
            raise CapacityExceededError(len(items), spec.detail_table.max_rows)

    doc = Document(str(orig_template_path))
    # 构造占位符映射表（以 target_ref 与 field_key 双键兜底）
    ph_map: dict[str, str] = {}
    for hf in spec.header_fields:
        raw_val = header.get(hf.field_key)
        text_val = "" if raw_val is None else str(raw_val)
        ph_map[hf.target_ref] = text_val
        ph_map[hf.field_key] = text_val

    # 1. 替换正文段落中的占位符
    for p in doc.paragraphs:
        _replace_placeholders_in_paragraph(p, ph_map)

    # 2. 替换所有表格单元格段落中的占位符
    for tbl in doc.tables:
        for row in tbl.rows:
            for cell in row.cells:
                for p in cell.paragraphs:
                    _replace_placeholders_in_paragraph(p, ph_map)

    # 3. 扩展并回填明细表格行（按样例行深拷贝 XML 样式）
    if (
        spec.detail_table.enabled
        and spec.detail_table.word_table_index is not None
        and spec.detail_table.word_table_index < len(doc.tables)
        and spec.detail_table.columns
    ):
        tbl = doc.tables[spec.detail_table.word_table_index]
        sample_idx = spec.detail_table.word_sample_row_index
        if sample_idx is None or sample_idx >= len(tbl.rows):
            sample_idx = max(0, len(tbl.rows) - 1)

        sample_tr = tbl.rows[sample_idx]._tr
        if items:
            # 第一条直接复用样例行，后续条通过 addnext 紧接在上一行后插入，保留表尾原有合计/签字行
            target_rows: list[Any] = [tbl.rows[sample_idx]]
            prev_tr = sample_tr
            for _ in range(1, len(items)):
                # 深拷贝样例行 XML 保留边框、字号与对齐样式
                cloned_tr = copy.deepcopy(sample_tr)
                # 紧接在上一明细行之后插入，绝不误删表尾合计行
                prev_tr.addnext(cloned_tr)
                prev_tr = cloned_tr
                # 通过行索引重新定位刚插入的 python-docx Row 对象
                target_rows.append(tbl.rows[sample_idx + len(target_rows)])

            for r_obj, row_data in zip(target_rows, items):
                # 逐列写入明细单元格
                for col in spec.detail_table.columns:
                    try:
                        c_idx = int(col.column_ref)
                    except ValueError:
                        continue
                    if c_idx >= len(r_obj.cells):
                        continue
                    cell = r_obj.cells[c_idx]
                    val = row_data.get(col.field_key)
                    txt = "" if val is None else str(val)
                    # 保留首 Run 格式并清空其余 Run
                    if cell.paragraphs and cell.paragraphs[0].runs:
                        cell.paragraphs[0].runs[0].text = txt
                        for extra in cell.paragraphs[0].runs[1:]:
                            extra.text = ""
                    else:
                        cell.text = txt

    doc.save(str(tmp_output_path))


# ==================== 【块 5】试填与正式原子出表统一入口 ====================
def render_preview_copy(
    orig_template_path: Path,
    preview_dir: Path,
    spec: TemplateSpec,
    header: dict[str, Any],
    items: list[dict[str, Any]],
) -> Path:
    """
    生成模板试填预览副本（不写入正式台账，不污染正式导出目录）。

    参数：
        orig_template_path: 原模板封存路径。
        preview_dir: 试填临时目录。
        spec: 模板绑定规格。
        header: 样例表头。
        items: 样例明细。

    返回值：
        生成的试填预览文件绝对路径。
    """
    # 确保试填目录存在
    preview_dir.mkdir(parents=True, exist_ok=True)
    # 构造带真实扩展名的目标路径与随机短后缀 .tmp.<ext> 临时路径（避免并发冲突并保证回读识别后缀）
    ext = f".{spec.file_type}"
    target = preview_dir / f"preview_{uuid.uuid4().hex[:10]}{ext}"
    tmp_path = preview_dir / f"{target.stem}.{uuid.uuid4().hex[:8]}.tmp{ext}"

    try:
        if spec.file_type == "xlsx":
            _render_xlsx(orig_template_path, tmp_path, spec, header, items)
        else:
            _render_docx(orig_template_path, tmp_path, spec, header, items)
        if not verify_generated_file(tmp_path):
            raise RuntimeError("试填副本回读校验失败，请检查模板结构或绑定位置。")
        os.replace(tmp_path, target)
        return target.resolve()
    finally:
        # 清理失败遗留的临时文件
        tmp_path.unlink(missing_ok=True)


def render_formal_record(
    orig_template_path: Path,
    generated_dir: Path,
    record_id: str,
    spec: TemplateSpec,
    header: dict[str, Any],
    items: list[dict[str, Any]],
) -> Path:
    """
    正式出表引擎：先写入同目录 .tmp 文件并回读校验，通过后原子替换为正式路径。

    参数：
        orig_template_path: 原模板封存路径。
        generated_dir: 正式导出目录。
        record_id: 已登记 pending_render 的主单据 ID。
        spec: 模板绑定规格。
        header: 表头数据。
        items: 明细数据。

    返回值：
        正式生成文件绝对路径。
    """
    # 确保正式导出目录存在
    generated_dir.mkdir(parents=True, exist_ok=True)
    # 构造正式目标路径与带随机短后缀的临时路径（如 rec_xxx_filled.a1b2c3d4.tmp.xlsx），杜绝并发写同临时文件
    ext = f".{spec.file_type}"
    final_path = generated_dir / f"{record_id}_filled{ext}"
    tmp_path = generated_dir / f"{final_path.stem}.{uuid.uuid4().hex[:8]}.tmp{ext}"

    try:
        if spec.file_type == "xlsx":
            _render_xlsx(orig_template_path, tmp_path, spec, header, items)
        else:
            _render_docx(orig_template_path, tmp_path, spec, header, items)

        if not verify_generated_file(tmp_path):
            raise RuntimeError("生成文件回读校验失败，已自动清理半截临时文件。")

        # 同文件系统原子替换，防止外部读到半截文件
        os.replace(tmp_path, final_path)
        return final_path.resolve()
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
