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
        # 设置 self.max_rows 的值
        self.max_rows = max_rows
        # 调用父类构造器生成中文错误提示
        super().__init__(
            f"当前明细共 {actual_rows} 行，已超出单页模板最大容量 {max_rows} 行；"
            "已保留完整草稿，请拆单提交或改用容量更大的/连续台账模板。"
        )


def verify_generated_file(file_path: Path) -> bool:
    """
    回读校验生成后的 .xlsx 或 .docx 文件是否可读且未损坏。

    参数：
        file_path: 待校验的目标文件路径。

    返回值：
        True 表示文件完整可读；False 表示损坏或不存在。
    """
    # 判断条件 BoolOp 是否成立
    if not file_path.exists() or file_path.stat().st_size == 0:
        # 返回 Constant 处理结果
        return False
    # 调用 file_path.suffix.lower() 并赋值给 ext
    ext = file_path.suffix.lower()
    # 捕获并处理执行过程中的异常
    try:
        if ext == ".xlsx":
            # 调用 openpyxl.load_workbook() 并赋值给 wb
            wb = openpyxl.load_workbook(file_path, data_only=False)
            # 设置 ok 的值
            ok = len(wb.sheetnames) > 0
            # 关闭资源连接（wb.close）
            wb.close()
            # 返回 ok 处理结果
            return ok
        if ext == ".docx":
            # 调用 Document() 并赋值给 doc
            doc = Document(str(file_path))
            # 返回 Compare 处理结果
            return (len(doc.paragraphs) + len(doc.tables)) >= 0
    except Exception:
        # 返回 Constant 处理结果
        return False
    # 返回 Constant 处理结果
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
    # 设置 cell 的值
    cell = ws[coord]
    # 遍历 ws.merged_cells.ranges 中的每一项
    for rng in ws.merged_cells.ranges:
        # 判断条件 BoolOp 是否成立
        if rng.min_row <= cell.row <= rng.max_row and rng.min_col <= cell.column <= rng.max_col:
            # 返回 JoinedStr 处理结果
            return f"{openpyxl.utils.get_column_letter(rng.min_col)}{rng.min_row}"
    # 返回 coord 处理结果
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
    # 调用 _resolve_merged_anchor() 并赋值给 anchor
    anchor = _resolve_merged_anchor(ws, coord)
    # 设置 cell 的值
    cell = ws[anchor]
    # 若原单元格本身包含 Excel 公式，严格跳过写入，绝不覆盖公式
    if isinstance(cell.value, str) and cell.value.startswith("="):
        # 结束当前函数并返回 None
        return
    if value is None or (isinstance(value, str) and value.strip() == ""):
        # 设置 cell.value 的值
        cell.value = None
        # 结束当前函数并返回 None
        return
    # 文本型保留字符串（如前导零编号 00123），防止被 Excel 自动转成数字丢前导零
    if field_type == "text":
        # 调用 str() 并赋值给 cell.value
        cell.value = str(value)
        cell.number_format = "@"
    elif field_type in ("number", "integer"):
        # 捕获并处理执行过程中的异常
        try:
            num = int(float(value)) if field_type == "integer" else float(value)
            # 设置 cell.value 的值
            cell.value = num
        except (ValueError, TypeError):
            # 调用 str() 并赋值给 cell.value
            cell.value = str(value)
    else:
        # 调用 str() 并赋值给 cell.value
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
        # 判断条件 Compare 是否成立
        if len(items) > spec.detail_table.max_rows:
            # 抛出异常 CapacityExceededError()
            raise CapacityExceededError(len(items), spec.detail_table.max_rows)

    # 调用 openpyxl.load_workbook() 并赋值给 wb
    wb = openpyxl.load_workbook(orig_template_path, data_only=False)
    # 捕获并处理执行过程中的异常
    try:
        # 设置 default_sheet 的值
        default_sheet = wb.sheetnames[0]
        # 1. 回填表头字段
        for hf in spec.header_fields:
            # 设置 target_sname 的值
            target_sname = hf.sheet_name or default_sheet
            # 判断条件 Compare 是否成立
            if target_sname not in wb.sheetnames:
                # 跳过本次循环，继续处理下一项
                continue
            # 设置 ws 的值
            ws = wb[target_sname]
            # 调用 _safe_write_excel_cell
            _safe_write_excel_cell(ws, hf.target_ref, header.get(hf.field_key), hf.field_type)

        # 2. 回填明细表行
        if spec.detail_table.enabled and spec.detail_table.columns:
            # 设置 detail_sname 的值
            detail_sname = spec.detail_table.sheet_name or default_sheet
            # 判断条件 Compare 是否成立
            if detail_sname in wb.sheetnames:
                # 设置 ws_d 的值
                ws_d = wb[detail_sname]
                # 设置 start_row 的值
                start_row = spec.detail_table.start_row
                # 遍历 enumerate() 中的每一项
                for idx, row_data in enumerate(items):
                    # 设置 cur_row 的值
                    cur_row = start_row + idx
                    # 遍历 spec.detail_table.columns 中的每一项
                    for col in spec.detail_table.columns:
                        # 明确标记为公式列的直接跳过，交由 Excel 打开时重算
                        if col.is_formula_col:
                            # 跳过本次循环，继续处理下一项
                            continue
                        # 设置 coord 的值
                        coord = f"{col.column_ref}{cur_row}"
                        # 调用 _safe_write_excel_cell
                        _safe_write_excel_cell(ws_d, coord, row_data.get(col.field_key), col.field_type)

        # 保存到临时路径
        wb.save(tmp_output_path)
    finally:
        # 关闭资源连接（wb.close）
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
        # 结束当前函数并返回 None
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

    # 调用 _PH_PATTERN.sub() 并赋值给 new_text
    new_text = _PH_PATTERN.sub(_sub_fn, full_text)
    # 判断条件 Compare 是否成立
    if new_text == full_text:
        # 结束当前函数并返回 None
        return

    # 保留第一个 Run 的字体/字号/加粗样式，清空后续 Run 避免残留碎片
    if paragraph.runs:
        # 设置 paragraph.runs[...].text 的值
        paragraph.runs[0].text = new_text
        # 遍历 paragraph.runs[...] 中的每一项
        for extra_run in paragraph.runs[1:]:
            extra_run.text = ""
    else:
        # 设置 paragraph.text 的值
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
        # 判断条件 Compare 是否成立
        if len(items) > spec.detail_table.max_rows:
            # 抛出异常 CapacityExceededError()
            raise CapacityExceededError(len(items), spec.detail_table.max_rows)

    # 调用 Document() 并赋值给 doc
    doc = Document(str(orig_template_path))
    # 构造占位符映射表（以 target_ref 与 field_key 双键兜底）
    ph_map: dict[str, str] = {}
    # 遍历 spec.header_fields 中的每一项
    for hf in spec.header_fields:
        # 调用 header.get() 并赋值给 raw_val
        raw_val = header.get(hf.field_key)
        text_val = "" if raw_val is None else str(raw_val)
        # 设置 ph_map[...] 的值
        ph_map[hf.target_ref] = text_val
        # 设置 ph_map[...] 的值
        ph_map[hf.field_key] = text_val

    # 1. 替换正文段落中的占位符
    for p in doc.paragraphs:
        # 调用 _replace_placeholders_in_paragraph
        _replace_placeholders_in_paragraph(p, ph_map)

    # 2. 替换所有表格单元格段落中的占位符
    for tbl in doc.tables:
        # 遍历 tbl.rows 中的每一项
        for row in tbl.rows:
            # 遍历 row.cells 中的每一项
            for cell in row.cells:
                # 遍历 cell.paragraphs 中的每一项
                for p in cell.paragraphs:
                    # 调用 _replace_placeholders_in_paragraph
                    _replace_placeholders_in_paragraph(p, ph_map)

    # 3. 扩展并回填明细表格行（按样例行深拷贝 XML 样式）
    if (
        spec.detail_table.enabled
        and spec.detail_table.word_table_index is not None
        and spec.detail_table.word_table_index < len(doc.tables)
        and spec.detail_table.columns
    ):
        # 设置 tbl 的值
        tbl = doc.tables[spec.detail_table.word_table_index]
        # 设置 sample_idx 的值
        sample_idx = spec.detail_table.word_sample_row_index
        # 判断条件 BoolOp 是否成立
        if sample_idx is None or sample_idx >= len(tbl.rows):
            # 调用 max() 并赋值给 sample_idx
            sample_idx = max(0, len(tbl.rows) - 1)

        # 设置 sample_tr 的值
        sample_tr = tbl.rows[sample_idx]._tr
        # 判断条件 items 是否成立
        if items:
            # 第一条直接复用样例行，后续条通过 addnext 紧接在上一行后插入，保留表尾原有合计/签字行
            target_rows: list[Any] = [tbl.rows[sample_idx]]
            # 设置 prev_tr 的值
            prev_tr = sample_tr
            # 遍历 range() 中的每一项
            for _ in range(1, len(items)):
                # 深拷贝样例行 XML 保留边框、字号与对齐样式
                cloned_tr = copy.deepcopy(sample_tr)
                # 紧接在上一明细行之后插入，绝不误删表尾合计行
                prev_tr.addnext(cloned_tr)
                # 设置 prev_tr 的值
                prev_tr = cloned_tr
                # 通过行索引重新定位刚插入的 python-docx Row 对象
                target_rows.append(tbl.rows[sample_idx + len(target_rows)])

            # 遍历 zip() 中的每一项
            for r_obj, row_data in zip(target_rows, items):
                # 逐列写入明细单元格
                for col in spec.detail_table.columns:
                    # 捕获并处理执行过程中的异常
                    try:
                        # 调用 int() 并赋值给 c_idx
                        c_idx = int(col.column_ref)
                    except ValueError:
                        # 跳过本次循环，继续处理下一项
                        continue
                    # 判断条件 Compare 是否成立
                    if c_idx >= len(r_obj.cells):
                        # 跳过本次循环，继续处理下一项
                        continue
                    # 设置 cell 的值
                    cell = r_obj.cells[c_idx]
                    # 调用 row_data.get() 并赋值给 val
                    val = row_data.get(col.field_key)
                    txt = "" if val is None else str(val)
                    # 保留首 Run 格式并清空其余 Run
                    if cell.paragraphs and cell.paragraphs[0].runs:
                        # 设置 cell.paragraphs[...].runs[...].text 的值
                        cell.paragraphs[0].runs[0].text = txt
                        # 遍历 cell.paragraphs[...].runs[...] 中的每一项
                        for extra in cell.paragraphs[0].runs[1:]:
                            extra.text = ""
                    else:
                        # 设置 cell.text 的值
                        cell.text = txt

    # 调用 doc.save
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
    # 构造带真实扩展名的目标路径与 .tmp.<ext> 临时路径（保证 openpyxl/docx 回读识别后缀）
    ext = f".{spec.file_type}"
    target = preview_dir / f"preview_{uuid.uuid4().hex[:10]}{ext}"
    tmp_path = preview_dir / f"{target.stem}.tmp{ext}"

    # 捕获并处理执行过程中的异常
    try:
        if spec.file_type == "xlsx":
            # 调用 _render_xlsx
            _render_xlsx(orig_template_path, tmp_path, spec, header, items)
        else:
            # 调用 _render_docx
            _render_docx(orig_template_path, tmp_path, spec, header, items)
        # 判断条件 UnaryOp 是否成立
        if not verify_generated_file(tmp_path):
            raise RuntimeError("试填副本回读校验失败，请检查模板结构或绑定位置。")
        # 调用 os.replace
        os.replace(tmp_path, target)
        # 返回 target.resolve() 处理结果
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
    # 构造正式目标路径与带真实扩展名的临时路径（如 rec_xxx_filled.tmp.xlsx）
    ext = f".{spec.file_type}"
    final_path = generated_dir / f"{record_id}_filled{ext}"
    tmp_path = generated_dir / f"{final_path.stem}.tmp{ext}"

    # 捕获并处理执行过程中的异常
    try:
        if spec.file_type == "xlsx":
            # 调用 _render_xlsx
            _render_xlsx(orig_template_path, tmp_path, spec, header, items)
        else:
            # 调用 _render_docx
            _render_docx(orig_template_path, tmp_path, spec, header, items)

        # 判断条件 UnaryOp 是否成立
        if not verify_generated_file(tmp_path):
            raise RuntimeError("生成文件回读校验失败，已自动清理半截临时文件。")

        # 同文件系统原子替换，防止外部读到半截文件
        os.replace(tmp_path, final_path)
        # 返回 final_path.resolve() 处理结果
        return final_path.resolve()
    except Exception:
        # 调用 tmp_path.unlink
        tmp_path.unlink(missing_ok=True)
        # 重新抛出当前捕获的异常
        raise
