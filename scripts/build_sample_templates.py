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


# ==================== 【块 2】样表 1：施工材料进场单 (.xlsx) ====================
def build_material_entry_xlsx(out_dir: Path) -> Path:
    """
    生成含合并表头、8 行明细容量与行内/底部公式的虚构材料进场单模板。

    参数：
        out_dir: 样表输出目录。

    返回值：
        生成的 material_entry_v1.xlsx 路径。
    """
    # 调用 openpyxl.Workbook() 并赋值给 wb
    wb = openpyxl.Workbook()
    # 设置 ws 的值
    ws = wb.active
    ws.title = "进场单"

    thin = Side(style="thin", color="333333")
    # 调用 Border() 并赋值给 border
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
    # 遍历 enumerate() 中的每一项
    for c_idx, title in enumerate(headers, start=1):
        # 调用 ws.cell() 并赋值给 cell
        cell = ws.cell(row=6, column=c_idx, value=title)
        # 调用 Font() 并赋值给 cell.font
        cell.font = Font(bold=True)
        # 设置 cell.border 的值
        cell.border = border
        cell.alignment = Alignment(horizontal="center")

    # 第 7-14 行预留 8 行明细区，G 列保留行内公式，绝不被回填覆盖
    for offset in range(8):
        # 设置 r 的值
        r = 7 + offset
        # 设置 ws.cell().border 的值
        ws.cell(row=r, column=1, value=offset + 1).border = border
        # 遍历 range() 中的每一项
        for c in range(2, 7):
            # 设置 ws.cell().border 的值
            ws.cell(row=r, column=c, value=None).border = border
        f_cell = ws.cell(row=r, column=7, value=f'=IF(AND(E{r}<>"",F{r}<>""),E{r}*F{r},"")')
        # 设置 f_cell.border 的值
        f_cell.border = border

    # 第 15 行为底部合计公式区
    ws.cell(row=15, column=1, value="合计").font = Font(bold=True)
    ws.cell(row=15, column=5, value="=SUM(E7:E14)").font = Font(bold=True)
    ws.cell(row=15, column=7, value="=SUM(G7:G14)").font = Font(bold=True)

    target = out_dir / "material_entry_v1.xlsx"
    # 调用 wb.save
    wb.save(target)
    # 关闭资源连接（wb.close）
    wb.close()
    # 返回 target 处理结果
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
    # 调用 Document() 并赋值给 doc
    doc = Document()
    doc.add_heading("施工材料进场验收单（Word 样表）", level=1)
    doc.add_paragraph("项目名称：{{project_name}}    进场日期：{{entry_date}}")
    doc.add_paragraph("供应商：{{supplier}}    验收人：{{inspector}}")

    # 调用 doc.add_table() 并赋值给 tbl
    tbl = doc.add_table(rows=2, cols=6)
    tbl.style = "Table Grid"
    titles = ["材料名称", "规格", "单位", "数量", "单价", "金额"]
    # 遍历 enumerate() 中的每一项
    for idx, t in enumerate(titles):
        # 设置 tbl.rows[...].cells[...].text 的值
        tbl.rows[0].cells[idx].text = t
    # 第 2 行作为样例行保留空值，供渲染器深拷贝扩展
    for idx in range(6):
        tbl.rows[1].cells[idx].text = ""

    target = out_dir / "material_entry_v1.docx"
    # 调用 doc.save
    doc.save(str(target))
    # 返回 target 处理结果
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
    # 调用 openpyxl.Workbook() 并赋值给 wb
    wb = openpyxl.Workbook()
    # 设置 ws 的值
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
    # 遍历 enumerate() 中的每一项
    for c_idx, title in enumerate(headers, start=1):
        # 调用 Font() 并赋值给 ws.cell().font
        ws.cell(row=6, column=c_idx, value=title).font = Font(bold=True)

    # 遍历 range() 中的每一项
    for offset in range(6):
        # 设置 r 的值
        r = 7 + offset
        # 调用 ws.cell
        ws.cell(row=r, column=1, value=offset + 1)

    ws.cell(row=13, column=1, value="合计").font = Font(bold=True)
    ws.cell(row=13, column=5, value="=SUM(E7:E12)").font = Font(bold=True)

    target = out_dir / "expense_reimbursement_v1.xlsx"
    # 调用 wb.save
    wb.save(target)
    # 关闭资源连接（wb.close）
    wb.close()
    # 返回 target 处理结果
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
    # 调用 openpyxl.Workbook() 并赋值给 wb
    wb = openpyxl.Workbook()
    # 设置 ws_rec 的值
    ws_rec = wb.active
    ws_rec.title = "进场记录"

    cols = ["单据编号", "进场日期", "项目名称", "供应商", "材料名称", "单位", "数量", "单价", "金额"]
    # 向列表追加元素（ws_rec.append）
    ws_rec.append(cols)

    # 遍历 range() 中的每一项
    for i in range(1, 101):
        # 前导零文本编号，验证导入与导出不丢前导零
        doc_no = f"00{i:03d}"
        # 设置 day 的值
        day = ((i - 1) % 28) + 1
        rec_date = f"2026-11-{day:02d}"
        # 故意构造第 50、51 行为完全同值的合法两行记录
        if i in (50, 51):
            ws_rec.append([doc_no if i == 50 else "00050", "2026-11-15", "阳光花园一期", "华东建材", "标准砖", "块", 1000, 0.5, 500.0])
            # 跳过本次循环，继续处理下一项
            continue
        # 第 100 条故意留空单价与金额，验证缺价存 NULL 不计 0
        if i == 100:
            ws_rec.append([doc_no, rec_date, "阳光花园一期", "北方水泥", "袋装水泥", "吨", 15, None, None])
            # 跳过本次循环，继续处理下一项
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
    # 调用 wb.save
    wb.save(target)
    # 关闭资源连接（wb.close）
    wb.close()
    # 返回 target 处理结果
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
    # 调用 parser.parse_args() 并赋值给 args
    args = parser.parse_args()

    # 调用 args.out_dir.resolve() 并赋值给 out_dir
    out_dir = args.out_dir.resolve()
    # 确保目标目录存在
    out_dir.mkdir(parents=True, exist_ok=True)
    # 设置 files 的值
    files = [
        build_material_entry_xlsx(out_dir),
        build_material_entry_docx(out_dir),
        build_expense_reimbursement_xlsx(out_dir),
        build_legacy_ledger_100_xlsx(out_dir),
    ]
    # 遍历 files 中的每一项
    for f in files:
        print(f"已生成样表：{f}")


if __name__ == "__main__":
    main()
