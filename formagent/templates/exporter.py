"""
FormAgent 连续台账与筛选结果双 Sheet Excel 导出模块。

模块定位：
    实现 V2 方案规定的除原件下载外的另外两种核心导出能力：
    1. 标准连续台账全量新副本（export_continuous_ledger_xlsx）：
       针对指定模板下全部 committed 记录（含旧表历史 100 条与系统续记第 101+ 条），
       生成不受单页行数限制的规范 Excel 新副本，保留来源追溯列与编码前导零。
    2. 筛选结果双 Sheet 报表（export_filtered_report_xlsx）：
       与网页筛选和 QuerySpec 共用同一结果集。
       - Sheet 1「单据汇总」：按 record_id 去重，明确分列「整单参考金额」与「本次筛选小计」；
       - Sheet 2「匹配明细」：仅含命中筛选条件的明细行，按单位分组展示数量汇总，
         绝不把吨与方相加；缺单价/缺金额单元格严格留空并在底部标注未计入行数。

核心边界：
    - 绝不修改任何封存的旧 Excel 原件。
    - 写入临时 .tmp 后原子 os.replace 落盘。

外部依赖：
    - os / uuid / pathlib（Python 标准库）
    - openpyxl
    - formagent.schemas
"""

# ==================== 【块 1】标准库与 openpyxl 导入 ====================
from __future__ import annotations

import os  # 原子替换导出文件
import uuid  # 生成唯一导出文件名
from pathlib import Path  # 跨平台路径管理
from typing import Any  # 通用结果集类型标注

import openpyxl  # 生成规范 .xlsx 报表
from openpyxl.styles import Alignment, Font, PatternFill  # 表头与汇总行样式
from openpyxl.utils import get_column_letter  # 列号转列字母（用于生成标准 SUM 公式）

from formagent.schemas import TemplateSpec  # 模板字段定义


# ==================== 【块 2】Excel 单元格安全赋值与列宽自适应 ====================
def _set_cell_preserve_text(cell: Any, value: Any, field_type: str = "text") -> None:
    """
    按字段类型安全写入导出单元格：编码前导零强制文本，缺价保持空值（绝不填 0）。

    参数：
        cell: openpyxl 单元格对象。
        value: 待写入的值。
        field_type: 字段类型（text / number / integer / date）。

    返回值：
        None。
    """
    # 空字符串或 None 直接留空，严禁填 0
    if value is None or (isinstance(value, str) and value.strip() == ""):
        # 设置 cell.value 的值
        cell.value = None
        # 结束当前函数并返回 None
        return
    # 数值或整数列按数值类型写入，确保 Excel SUM 公式可正常求值
    if field_type in ("number", "integer"):
        # 捕获并处理执行过程中的异常
        try:
            cell.value = int(float(value)) if field_type == "integer" else float(value)
            # 结束当前函数并返回 None
            return
        except (ValueError, TypeError):
            # 占位跳过，无额外操作
            pass
    # 文本与日期统一按字符串写入，防止 00123 丢失前导零
    cell.value = str(value)
    if field_type == "text":
        # 显式设为文本格式 @
        cell.number_format = "@"


def _style_header_row(ws: Any, col_count: int) -> None:
    """
    为工作表首行表头应用统一的加粗与浅蓝底色样式。

    参数：
        ws: openpyxl 工作表。
        col_count: 表头总列数。

    返回值：
        None。
    """
    fill = PatternFill(start_color="E8F0FE", end_color="E8F0FE", fill_type="solid")
    # 调用 Font() 并赋值给 font
    font = Font(bold=True)
    # 遍历 range() 中的每一项
    for c_idx in range(1, col_count + 1):
        # 调用 ws.cell() 并赋值给 cell
        cell = ws.cell(row=1, column=c_idx)
        # 设置 cell.fill 的值
        cell.fill = fill
        # 设置 cell.font 的值
        cell.font = font
        cell.alignment = Alignment(horizontal="center", vertical="center")


def _auto_fit_columns(ws: Any) -> None:
    """
    根据单元格内容长度适当调整列宽，提升可读性。

    参数：
        ws: openpyxl 工作表。

    返回值：
        None。
    """
    # 遍历 ws.columns 中的每一项
    for col_cells in ws.columns:
        # 设置 max_len 的值
        max_len = 10
        # 调用 get_column_letter() 并赋值给 col_letter
        col_letter = get_column_letter(col_cells[0].column)
        # 遍历 col_cells 中的每一项
        for cell in col_cells:
            txt = str(cell.value or "")
            # 中文字符近似按 2 个宽度计算
            approx_len = sum(2 if ord(ch) > 127 else 1 for ch in txt)
            # 判断条件 Compare 是否成立
            if approx_len > max_len:
                # 调用 min() 并赋值给 max_len
                max_len = min(approx_len, 42)
        # 设置 ws.column_dimensions[...].width 的值
        ws.column_dimensions[col_letter].width = max_len + 3


# ==================== 【块 3】导出 2：标准连续台账全量新副本 (.xlsx) ====================
def export_continuous_ledger_xlsx(
    exports_dir: Path,
    template_name: str,
    spec: TemplateSpec,
    full_records: list[dict[str, Any]],
) -> Path:
    """
    生成托管台账全量 committed 记录的标准连续台账新副本（.xlsx）。

    参数：
        exports_dir: 连续台账导出目录。
        template_name: 台账模板名称。
        spec: 模板绑定规格。
        full_records: 全部已确认单据列表（每项含主单字段与 items 明细列表）。

    返回值：
        生成的连续台账 .xlsx 文件绝对路径。
    """
    # 确保导出目录存在
    exports_dir.mkdir(parents=True, exist_ok=True)
    # 临时文件将 .tmp 置于真实扩展名之前，确保 openpyxl 正常写入与识别
    target = exports_dir / f"continuous_ledger_{uuid.uuid4().hex[:10]}.xlsx"
    tmp_path = exports_dir / f"{target.stem}.tmp.xlsx"

    # 创建新工作簿并命名主工作表为「连续台账」
    wb = openpyxl.Workbook()
    # 设置 ws 的值
    ws = wb.active
    ws.title = "连续台账"

    # 组装表头：系统追溯列 + 表头业务字段 + 明细业务列
    trace_headers = ["流水号", "单据ID", "数据来源", "业务日期", "原工作表", "原行号"]
    # 设置 header_fields 的值
    header_fields = spec.header_fields
    # 设置 detail_cols 的值
    detail_cols = spec.detail_table.columns if spec.detail_table.enabled else []

    # 写入首行表头并套用统一表头样式
    all_titles = (
        trace_headers
        + [hf.label for hf in header_fields]
        + [col.label for col in detail_cols]
    )
    # 向列表追加元素（ws.append）
    ws.append(all_titles)
    # 调用 _style_header_row
    _style_header_row(ws, len(all_titles))

    # 游标从第 2 行开始逐条写入已确认记录
    row_cursor = 2
    # 初始化带类型标注的变量 unit_totals
    unit_totals: dict[str, float] = {}
    # 设置 missing_price_rows 的值
    missing_price_rows = 0

    # 遍历 full_records 中的每一项
    for rec in full_records:
        hdr = rec.get("header") or {}
        items = rec.get("items") or []
        # 将内部 source_type 映射为直观中文来源标识
        src_type_label = {
            "agent_entry": "系统新增",
            "legacy_import": "历史导入",
            "manual_revision": "人工修订",
        }.get(rec.get("source_type", ""), rec.get("source_type", ""))

        # 若无明细行（纯表头单据），仍输出一行主单记录
        rows_to_emit = items if items else [{}]
        # 遍历 rows_to_emit 中的每一项
        for it in rows_to_emit:
            row_data = it.get("row_data") or {}
            # 设置 col_pos 的值
            col_pos = 1
            # 写入 6 个系统追溯列
            trace_vals = [
                (rec.get("seq_no"), "integer"),
                (rec.get("record_id"), "text"),
                (src_type_label, "text"),
                (rec.get("record_date"), "date"),
                (rec.get("source_sheet"), "text"),
                (it.get("source_row_no") or rec.get("source_row_no"), "integer"),
            ]
            # 遍历 trace_vals 中的每一项
            for val, ftype in trace_vals:
                # 调用 _set_cell_preserve_text
                _set_cell_preserve_text(ws.cell(row=row_cursor, column=col_pos), val, ftype)
                # 累加更新 col_pos
                col_pos += 1

            # 写入模板全部自定义表头字段
            for hf in header_fields:
                # 调用 _set_cell_preserve_text
                _set_cell_preserve_text(ws.cell(row=row_cursor, column=col_pos), hdr.get(hf.field_key), hf.field_type)
                # 累加更新 col_pos
                col_pos += 1

            # 写入模板全部明细业务列（金额优先取后端核验计算值）
            for col in detail_cols:
                cell_val = it.get("amount") if (col.semantic_role == "amount" and it.get("amount") is not None) else row_data.get(col.field_key)
                # 调用 _set_cell_preserve_text
                _set_cell_preserve_text(ws.cell(row=row_cursor, column=col_pos), cell_val, col.field_type)
                # 累加更新 col_pos
                col_pos += 1

            # 统计分单位数量与缺价行数（严禁跨单位合并）
            if it.get("missing_price"):
                # 累加更新 missing_price_rows
                missing_price_rows += 1
            qty = it.get("quantity")
            unit_name = it.get("unit") or "未标单位"
            # 判断条件 Compare 是否成立
            if qty is not None:
                # 调用 round() 并赋值给 unit_totals[...]
                unit_totals[unit_name] = round(unit_totals.get(unit_name, 0.0) + float(qty), 4)

            # 累加更新 row_cursor
            row_cursor += 1

    # 若存在金额列，在末尾添加标准 Excel SUM 公式与分单位汇总说明
    last_data_row = row_cursor - 1
    # 判断条件 Compare 是否成立
    if last_data_row >= 2:
        # 设置 summary_row 的值
        summary_row = last_data_row + 2
        ws.cell(row=summary_row, column=1, value=f"【{template_name}】汇总说明").font = Font(bold=True)
        # 查找金额列位置并写入标准 SUM 公式
        base_offset = len(trace_headers) + len(header_fields)
        # 遍历 enumerate() 中的每一项
        for idx, col in enumerate(detail_cols):
            if col.semantic_role == "amount":
                # 调用 get_column_letter() 并赋值给 col_letter
                col_letter = get_column_letter(base_offset + idx + 1)
                ws.cell(row=summary_row, column=base_offset + idx + 1, value=f"=SUM({col_letter}2:{col_letter}{last_data_row})")
        unit_summary_text = "；".join(f"{u}: {v:g}" for u, v in unit_totals.items()) or "无数量字段"
        # 调用 ws.cell
        ws.cell(
            row=summary_row + 1,
            column=1,
            value=f"分单位数量汇总（绝不跨单位相加）：{unit_summary_text} ｜ 缺单价/金额行数：{missing_price_rows}",
        )

    # 调用 _auto_fit_columns
    _auto_fit_columns(ws)
    # 捕获并处理执行过程中的异常
    try:
        # 调用 wb.save
        wb.save(tmp_path)
        # 调用 os.replace
        os.replace(tmp_path, target)
        # 返回 target.resolve() 处理结果
        return target.resolve()
    finally:
        # 关闭资源连接（wb.close）
        wb.close()
        # 调用 tmp_path.unlink
        tmp_path.unlink(missing_ok=True)


# ==================== 【块 4】导出 3：筛选结果双 Sheet 报表 (.xlsx) ====================
def export_filtered_report_xlsx(
    exports_dir: Path,
    template_name: str,
    spec: TemplateSpec,
    query_result: dict[str, Any],
) -> Path:
    """
    导出与网页筛选和 QuerySpec 100% 一致的双 Sheet 报表（.xlsx）。

    Sheet 1「单据汇总」：
        按 record_id 去重，明确分列「整单参考金额」与「本次筛选匹配小计」，防止翻倍混淆。
    Sheet 2「匹配明细」：
        仅包含命中本次筛选条件的明细行，绝不混入同单未命中行；底部按单位分别汇总，
        禁止吨与方相加，缺单价留空并标注未计入行数。

    参数：
        exports_dir: 筛选报表导出目录。
        template_name: 台账模板名称。
        spec: 模板绑定规格。
        query_result: QueryEngine.execute() 返回的结构化结果字典。

    返回值：
        生成的双 Sheet .xlsx 文件绝对路径。
    """
    # 确保筛选报表导出目录存在
    exports_dir.mkdir(parents=True, exist_ok=True)
    # 临时文件将 .tmp 置于真实扩展名之前
    target = exports_dir / f"filtered_report_{uuid.uuid4().hex[:10]}.xlsx"
    tmp_path = exports_dir / f"{target.stem}.tmp.xlsx"

    # 调用 openpyxl.Workbook() 并赋值给 wb
    wb = openpyxl.Workbook()

    # ---------- Sheet 1：单据汇总（按 record_id 去重） ----------
    ws_rec = wb.active
    ws_rec.title = "单据汇总"
    # 设置 header_fields 的值
    header_fields = spec.header_fields
    # 设置 rec_titles 的值
    rec_titles = (
        ["流水号", "单据ID", "业务日期", "数据来源", "整单参考金额(元)", "本次筛选匹配小计(元)", "整单缺价行数"]
        + [hf.label for hf in header_fields]
    )
    # 向列表追加元素（ws_rec.append）
    ws_rec.append(rec_titles)
    # 调用 _style_header_row
    _style_header_row(ws_rec, len(rec_titles))

    matched_records = query_result.get("matched_records") or []
    # 遍历 enumerate() 中的每一项
    for r_idx, rec in enumerate(matched_records, start=2):
        hdr = rec.get("header") or {}
        # 设置 base_vals 的值
        base_vals = [
            (rec.get("seq_no"), "integer"),
            (rec.get("record_id"), "text"),
            (rec.get("record_date"), "date"),
            (rec.get("source_type"), "text"),
            (rec.get("computed_total_amount"), "number"),
            (rec.get("matched_subtotal_amount"), "number"),
            (rec.get("missing_price_count"), "integer"),
        ]
        # 遍历 enumerate() 中的每一项
        for c_i, (val, ftype) in enumerate(base_vals, start=1):
            # 调用 _set_cell_preserve_text
            _set_cell_preserve_text(ws_rec.cell(row=r_idx, column=c_i), val, ftype)
        # 遍历 enumerate() 中的每一项
        for h_i, hf in enumerate(header_fields, start=len(base_vals) + 1):
            # 调用 _set_cell_preserve_text
            _set_cell_preserve_text(ws_rec.cell(row=r_idx, column=h_i), hdr.get(hf.field_key), hf.field_type)
    # 调用 _auto_fit_columns
    _auto_fit_columns(ws_rec)

    # ---------- Sheet 2：匹配明细（仅含命中条件的行） ----------
    ws_det = wb.create_sheet(title="匹配明细")
    # 设置 detail_cols 的值
    detail_cols = spec.detail_table.columns if spec.detail_table.enabled else []
    # 设置 det_titles 的值
    det_titles = (
        ["单据ID", "业务日期", "核心对象", "原行号"]
        + [col.label for col in detail_cols]
        + ["金额(元)", "缺价标记"]
    )
    # 向列表追加元素（ws_det.append）
    ws_det.append(det_titles)
    # 调用 _style_header_row
    _style_header_row(ws_det, len(det_titles))

    matched_items = query_result.get("matched_items") or []
    # 设置 cur_row 的值
    cur_row = 2
    # 遍历 matched_items 中的每一项
    for it in matched_items:
        row_data = it.get("row_data") or {}
        # 设置 prefix 的值
        prefix = [
            (it.get("record_id"), "text"),
            (it.get("record_date"), "date"),
            (it.get("primary_subject"), "text"),
            (it.get("source_row_no"), "integer"),
        ]
        # 遍历 enumerate() 中的每一项
        for c_i, (val, ftype) in enumerate(prefix, start=1):
            # 调用 _set_cell_preserve_text
            _set_cell_preserve_text(ws_det.cell(row=cur_row, column=c_i), val, ftype)
        # 遍历 enumerate() 中的每一项
        for d_i, col in enumerate(detail_cols, start=len(prefix) + 1):
            val = it.get("amount") if (col.semantic_role == "amount" and it.get("amount") is not None) else row_data.get(col.field_key)
            # 调用 _set_cell_preserve_text
            _set_cell_preserve_text(ws_det.cell(row=cur_row, column=d_i), val, col.field_type)
        # 设置 amt_col_idx 的值
        amt_col_idx = len(prefix) + len(detail_cols) + 1
        _set_cell_preserve_text(ws_det.cell(row=cur_row, column=amt_col_idx), it.get("amount"), "number")
        # 调用 _set_cell_preserve_text
        _set_cell_preserve_text(
            ws_det.cell(row=cur_row, column=amt_col_idx + 1),
            "缺单价/金额未计入" if it.get("missing_price") else "",
            "text",
        )
        # 累加更新 cur_row
        cur_row += 1

    # 底部追加严禁跨单位合并的汇总说明（存在不兼容版本时分列版本口径，绝不输出 None）
    summary = query_result.get("summary") or {}
    # 设置 foot_row 的值
    foot_row = cur_row + 1
    if query_result.get("has_incompatible_versions"):
        notice = query_result.get("version_incompatibility_notice") or "命中记录包含不兼容的多个模板版本，已按版本分别统计。"
        # 调用 Font() 并赋值给 ws_det.cell().font
        ws_det.cell(
            row=foot_row,
            column=1,
            value=f"【{template_name}】命中单据数(去重): {summary.get('distinct_record_count', 0)} ｜ 命中明细行: {summary.get('matched_item_count', 0)} ｜ 缺价未计入行数: {summary.get('missing_price_rows', 0)} ｜ {notice}",
        ).font = Font(bold=True)
        for offset, vb in enumerate(query_result.get("version_breakdown") or [], start=1):
            vb_units = "；".join(
                f"{u.get('unit') or '未标单位'}: {u.get('total_quantity'):g}"
                for u in (vb.get("unit_aggregates") or [])
                if u.get("total_quantity") is not None
            ) or "无数量统计"
            vb_amt = vb.get("matched_total_amount")
            vb_amt_txt = f"{vb_amt:g} 元" if vb_amt is not None else "无/缺价"
            # 调用 ws_det.cell
            ws_det.cell(
                row=foot_row + offset,
                column=1,
                value=f"版本 v{vb.get('version_no')}：单据 {vb.get('distinct_record_count', 0)} 张 ｜ 明细 {vb.get('matched_item_count', 0)} 行 ｜ 匹配小计: {vb_amt_txt} ｜ 分单位数量：{vb_units}",
            )
    else:
        unit_aggs = summary.get("unit_aggregates") or []
        unit_txt = "；".join(
            f"{u.get('unit') or '未标单位'}: {u.get('total_quantity'):g}"
            for u in unit_aggs
            if u.get("total_quantity") is not None
        ) or "无数量统计"
        matched_amt = summary.get("matched_total_amount")
        matched_amt_txt = f"{matched_amt:g}" if matched_amt is not None else "无/缺价"
        # 调用 Font() 并赋值给 ws_det.cell().font
        ws_det.cell(
            row=foot_row,
            column=1,
            value=f"【{template_name}】命中单据数(去重): {summary.get('distinct_record_count', 0)} ｜ 命中明细行: {summary.get('matched_item_count', 0)} ｜ 匹配小计(元): {matched_amt_txt} ｜ 缺价未计入行数: {summary.get('missing_price_rows', 0)}",
        ).font = Font(bold=True)
        ws_det.cell(row=foot_row + 1, column=1, value=f"分单位数量统计（不同单位绝不相加）：{unit_txt}")
    # 调用 _auto_fit_columns
    _auto_fit_columns(ws_det)

    # 捕获并处理执行过程中的异常
    try:
        # 调用 wb.save
        wb.save(tmp_path)
        # 调用 os.replace
        os.replace(tmp_path, target)
        # 返回 target.resolve() 处理结果
        return target.resolve()
    finally:
        # 关闭资源连接（wb.close）
        wb.close()
        # 调用 tmp_path.unlink
        tmp_path.unlink(missing_ok=True)
