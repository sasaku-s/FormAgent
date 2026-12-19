"""
FormAgent 虚构验收样表生成脚本（仅交付源码，按 V2 方案虚构场景生成）。

模块定位：
    使用纯 Python（openpyxl + python-docx）在指定输出目录生成 4 份脱敏虚构样表，
    用于后续人工体验与验收测试，不依赖桌面 Office：
    1. material_entry_v1.xlsx：材料进场单（合并标题与表头、8 行明细容量、行内公式、底部 SUM）；
    2. material_entry_v1.docx：材料进场单 Word 版（含 {{project_name}} 等占位符与明细表）；
    3. expense_reimbursement_v1.xlsx：费用报销申请单（完全非材料类通用性验证样表）；
    4. legacy_material_ledger_100.xlsx：含「进场记录」（100 条历史数据 + 前导零编码 + 缺价行
       + 合法同值两行 + 末尾合计行）与「库存」（独立工作表防误屏蔽测试）。

核心边界：
    - 所有项目名、供应商、材料价格均为虚构数据。
    - 本脚本仅在需要生成验收样表时显式执行。

外部依赖：
    - argparse / pathlib（Python 标准库）
    - openpyxl / python-docx
"""

# ==================== 【块 1】标准库与文档库导入 ====================
from __future__ import annotations

import argparse  # 解析命令行输出目录参数
from pathlib import Path  # 跨平台路径构造

import openpyxl  # 生成 .xlsx 样表
from openpyxl.styles import Alignment, Border, Font, Side  # 边框与字体样式
from docx import Document  # 生成 .docx 样表


# ==================== 【块 2】Excel 凭证单页打印统一配置 ====================
def _configure_single_page_a4(ws: openpyxl.worksheet.worksheet.Worksheet) -> None:
    """
    统一将工作表配置为 A4 纵向单页自适应打印，防止 WPS/Excel 导出 PDF 时末列折页。

    参数：
        ws: openpyxl 工作表对象。

    返回值：
        None。
    """
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.page_setup.orientation = ws.ORIENTATION_PORTRAIT
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 1


def build_material_entry_xlsx(out_dir: Path) -> Path:
    """
    生成含合并表头、8 行明细容量与行内/底部公式的虚构材料进场单模板。

    参数：
        out_dir: 样表输出目录。

    返回值：
        生成的 material_entry_v1.xlsx 路径。
    """
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "进场单"

    thin = Side(style="thin", color="333333")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    # 合并第 1 行作为单据主标题
    ws.merge_cells("A1:G1")
    ws["A1"] = "施工材料进场验收单（虚构样表）"
    ws["A1"].font = Font(size=14, bold=True)
    ws["A1"].alignment = Alignment(horizontal="center", vertical="center")

    # 第 2-4 行放置合并表头填报区
    ws["A2"] = "项目名称："
    ws.merge_cells("B2:D2")
    ws["E2"] = "进场日期："
    ws.merge_cells("F2:G2")
    ws["A3"] = "供应商："
    ws.merge_cells("B3:D3")
    ws["E3"] = "验收人："
    ws.merge_cells("F3:G3")

    # 第 6 行为明细列标题
    headers = ["序号", "材料名称", "规格型号", "单位", "数量", "单价(元)", "金额(元)"]
    for c_idx, title in enumerate(headers, start=1):
        cell = ws.cell(row=6, column=c_idx, value=title)
        cell.font = Font(bold=True)
        cell.border = border
        cell.alignment = Alignment(horizontal="center")

    # 第 7-14 行预留 8 行明细区，G 列保留行内公式，绝不被回填覆盖
    for offset in range(8):
        r = 7 + offset
        ws.cell(row=r, column=1, value=offset + 1).border = border
        for c in range(2, 7):
            ws.cell(row=r, column=c, value=None).border = border
        f_cell = ws.cell(row=r, column=7, value=f'=IF(AND(E{r}<>"",F{r}<>""),E{r}*F{r},"")')
        f_cell.border = border

    # 第 15 行为底部合计公式区（故意保留 E15=SUM(E7:E14) 作为同单位合法/混合单位拦截反例）
    ws.cell(row=15, column=1, value="合计").font = Font(bold=True)
    ws.cell(row=15, column=5, value="=SUM(E7:E14)").font = Font(bold=True)
    ws.cell(row=15, column=7, value="=SUM(G7:G14)").font = Font(bold=True)

    # 设置平衡列宽（A=12 确保「项目名称：」冒号完整不贴字），并启用 A4 单页自适应打印
    for col_letter, width in {"A": 12, "B": 15, "C": 11, "D": 8, "E": 14, "F": 11, "G": 13}.items():
        ws.column_dimensions[col_letter].width = width
    _configure_single_page_a4(ws)

    target = out_dir / "material_entry_v1.xlsx"
    wb.save(target)
    wb.close()
    return target


# ==================== 【块 2.5】样表 1B：混合单位安全版材料进场单 (.xlsx) ====================
def build_material_entry_mixed_safe_xlsx(out_dir: Path) -> Path:
    """
    生成虚构的「混合单位安全版」材料进场单：
    保留全部合并区、8 行容量与 G 列金额公式，但 E15 不写数量无条件 SUM（改为「分单位见明细」），
    供 A6 安全混合单位对照与第二阶段 B1–B8 全流程验收使用。

    参数：
        out_dir: 样表输出目录。

    返回值：
        生成的 material_entry_mixed_safe_v1.xlsx 路径。
    """
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "进场单"

    thin = Side(style="thin", color="333333")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    # 合并主标题与表头填报区
    ws.merge_cells("A1:G1")
    ws["A1"] = "施工材料进场验收单（虚构样表·混合单位安全版）"
    ws["A1"].font = Font(size=14, bold=True)
    ws["A1"].alignment = Alignment(horizontal="center", vertical="center")

    ws["A2"] = "项目名称："
    ws.merge_cells("B2:D2")
    ws["E2"] = "进场日期："
    ws.merge_cells("F2:G2")
    ws["A3"] = "供应商："
    ws.merge_cells("B3:D3")
    ws["E3"] = "验收人："
    ws.merge_cells("F3:G3")

    headers = ["序号", "材料名称", "规格型号", "单位", "数量", "单价(元)", "金额(元)"]
    for c_idx, title in enumerate(headers, start=1):
        cell = ws.cell(row=6, column=c_idx, value=title)
        cell.font = Font(bold=True)
        cell.border = border
        cell.alignment = Alignment(horizontal="center")

    # 预留 8 行明细区，保留 G 列行内金额公式
    for offset in range(8):
        r = 7 + offset
        ws.cell(row=r, column=1, value=offset + 1).border = border
        for c in range(2, 7):
            ws.cell(row=r, column=c, value=None).border = border
        f_cell = ws.cell(row=r, column=7, value=f'=IF(AND(E{r}<>"",F{r}<>""),E{r}*F{r},"")')
        f_cell.border = border

    # 底部合计行：金额列合法求和，数量列写明「分单位见明细」，杜绝吨与方混加
    ws.cell(row=15, column=1, value="合计").font = Font(bold=True)
    ws.cell(row=15, column=5, value="分单位见明细").font = Font(bold=True)
    ws.cell(row=15, column=5).alignment = Alignment(horizontal="center")
    ws.cell(row=15, column=7, value="=SUM(G7:G14)").font = Font(bold=True)

    # 设置平衡列宽（A=12 确保「项目名称：」冒号完整，E=14 容纳「分单位见明细」），并启用 A4 单页自适应打印
    for col_letter, width in {"A": 12, "B": 15, "C": 11, "D": 8, "E": 14, "F": 11, "G": 13}.items():
        ws.column_dimensions[col_letter].width = width
    _configure_single_page_a4(ws)

    target = out_dir / "material_entry_mixed_safe_v1.xlsx"
    wb.save(target)
    wb.close()
    return target


# ==================== 【块 3】样表 2：施工材料进场单 (.docx) ====================
def build_material_entry_docx(out_dir: Path) -> Path:
    """
    生成含 {{placeholder}} 占位符与明细表格样例行的 Word 进场单模板。

    参数：
        out_dir: 样表输出目录。

    返回值：
        生成的 material_entry_v1.docx 路径。
    """
    doc = Document()
    doc.add_heading("施工材料进场验收单（Word 样表）", level=1)
    doc.add_paragraph("项目名称：{{project_name}}    进场日期：{{entry_date}}")
    doc.add_paragraph("供应商：{{supplier}}    验收人：{{inspector}}")

    tbl = doc.add_table(rows=2, cols=6)
    tbl.style = "Table Grid"
    titles = ["材料名称", "规格", "单位", "数量", "单价", "金额"]
    for idx, t in enumerate(titles):
        tbl.rows[0].cells[idx].text = t
    # 第 2 行作为样例行保留空值，供渲染器深拷贝扩展
    for idx in range(6):
        tbl.rows[1].cells[idx].text = ""

    target = out_dir / "material_entry_v1.docx"
    doc.save(str(target))
    return target


# ==================== 【块 3.5】样表 2B：含表尾合计/签字行的 Word 材料单 (.docx) ====================
def build_material_entry_with_footer_docx(out_dir: Path) -> Path:
    """
    生成含表尾合计与签字确认行的虚构 Word 材料进场单模板，
    用于完整验证 _render_docx 使用 addnext 扩行时不会误删表尾行。

    参数：
        out_dir: 样表输出目录。

    返回值：
        生成的 material_entry_with_footer_v1.docx 路径。
    """
    doc = Document()
    doc.add_heading("施工材料进场验收单（虚构样表·含表尾）", level=1)
    doc.add_paragraph("项目名称：{{project_name}}    进场日期：{{entry_date}}")
    doc.add_paragraph("供应商：{{supplier}}    验收人：{{inspector}}")

    # 3 行表格：Row 0 表头、Row 1 空样例行、Row 2 表尾合计与签字行
    tbl = doc.add_table(rows=3, cols=6)
    tbl.style = "Table Grid"
    titles = ["材料名称", "规格", "单位", "数量", "单价", "金额"]
    for idx, t in enumerate(titles):
        tbl.rows[0].cells[idx].text = t
    for idx in range(6):
        tbl.rows[1].cells[idx].text = ""
    # 表尾行：合并前 3 列写「合计（金额见明细）」，后 3 列写「签字确认：」
    tbl.rows[2].cells[0].merge(tbl.rows[2].cells[2]).text = "合计（金额见明细）"
    tbl.rows[2].cells[3].merge(tbl.rows[2].cells[5]).text = "签字确认："

    target = out_dir / "material_entry_with_footer_v1.docx"
    doc.save(str(target))
    return target


# ==================== 【块 4】样表 3：费用报销申请单 (.xlsx) ====================
def build_expense_reimbursement_xlsx(out_dir: Path) -> Path:
    """
    生成完全非材料类的费用报销申请单模板，验证系统通用性。

    参数：
        out_dir: 样表输出目录。

    返回值：
        生成的 expense_reimbursement_v1.xlsx 路径。
    """
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "报销单"

    ws.merge_cells("A1:E1")
    ws["A1"] = "费用报销申请单（通用性验收样表）"
    ws["A1"].font = Font(size=14, bold=True)

    ws["A2"] = "报销部门："
    ws["C2"] = "申请人："
    ws["A3"] = "申请日期："
    ws["C3"] = "报销事由："

    headers = ["序号", "费用类别", "摘要说明", "票据张数", "报销金额(元)"]
    for c_idx, title in enumerate(headers, start=1):
        ws.cell(row=6, column=c_idx, value=title).font = Font(bold=True)

    for offset in range(6):
        r = 7 + offset
        ws.cell(row=r, column=1, value=offset + 1)

    ws.cell(row=13, column=1, value="合计").font = Font(bold=True)
    ws.cell(row=13, column=5, value="=SUM(E7:E12)").font = Font(bold=True)

    # 设置平衡列宽并启用 A4 单页自适应打印，防止末列金额折页或文字截断
    for col_letter, width in {"A": 12, "B": 15, "C": 20, "D": 12, "E": 15}.items():
        ws.column_dimensions[col_letter].width = width
    _configure_single_page_a4(ws)

    target = out_dir / "expense_reimbursement_v1.xlsx"
    wb.save(target)
    wb.close()
    return target


# ==================== 【块 5】样表 4：100 条历史旧 Excel 台账 (.xlsx) ====================
def build_legacy_ledger_100_xlsx(out_dir: Path) -> Path:
    """
    生成用于验证 100 -> 101 -> 106 续记、前导零、同值多行、缺价与多工作表隔离的旧台账。

    参数：
        out_dir: 样表输出目录。

    返回值：
        生成的 legacy_material_ledger_100.xlsx 路径。
    """
    wb = openpyxl.Workbook()
    ws_rec = wb.active
    ws_rec.title = "进场记录"

    cols = ["单据编号", "进场日期", "项目名称", "供应商", "材料名称", "单位", "数量", "单价", "金额"]
    ws_rec.append(cols)

    for i in range(1, 101):
        # 前导零文本编号，验证导入与导出不丢前导零
        doc_no = f"00{i:03d}"
        day = ((i - 1) % 28) + 1
        rec_date = f"2026-11-{day:02d}"
        # 故意构造第 50、51 行为完全同值的合法两行记录
        if i in (50, 51):
            ws_rec.append([doc_no if i == 50 else "00050", "2026-11-15", "阳光花园一期", "华东建材", "标准砖", "块", 1000, 0.5, 500.0])
            continue
        # 第 100 条故意留空单价与金额，验证缺价存 NULL 不计 0
        if i == 100:
            ws_rec.append([doc_no, rec_date, "阳光花园一期", "北方水泥", "袋装水泥", "吨", 15, None, None])
            continue
        ws_rec.append([doc_no, rec_date, "阳光花园一期", "华东建材", "螺纹钢", "吨", 10.0, 3800.0, 38000.0])

    # 末尾添加疑似合计行，验证导入预览自动识别排除
    ws_rec.append(["合计", "", "", "", "", "", "", "", "=SUM(I2:I101)"])

    # 添加第二个未托管工作表「库存」，验证托管防双算精确到工作表粒度
    ws_inv = wb.create_sheet(title="库存")
    ws_inv.append(["物料编码", "材料名称", "当前库存", "单位"])
    ws_inv.append(["00901", "螺纹钢", 120.5, "吨"])
    ws_inv.append(["00902", "C30混凝土", 80.0, "方"])

    target = out_dir / "legacy_material_ledger_100.xlsx"
    wb.save(target)
    wb.close()
    return target


# ==================== 【块 6】命令行入口 ====================
def main() -> None:
    """
    命令行主入口：按 --out-dir 参数生成 4 份虚构验收样表。

    参数：
        无（通过 argparse 读取命令行参数）。

    返回值：
        None。
    """
    parser = argparse.ArgumentParser(description="生成 FormAgent V2 虚构验收样表")
    parser.add_argument("--out-dir", type=Path, default=Path("./sample_templates"), help="样表输出目录")
    args = parser.parse_args()

    out_dir = args.out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    files = [
        build_material_entry_xlsx(out_dir),
        build_material_entry_mixed_safe_xlsx(out_dir),
        build_material_entry_docx(out_dir),
        build_material_entry_with_footer_docx(out_dir),
        build_expense_reimbursement_xlsx(out_dir),
        build_legacy_ledger_100_xlsx(out_dir),
    ]
    for f in files:
        print(f"已生成样表：{f}")


if __name__ == "__main__":
    main()
