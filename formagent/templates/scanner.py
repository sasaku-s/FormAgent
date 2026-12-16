"""
FormAgent 模板只读封存与结构扫描模块。

模块定位：
    1. 校验上传模板后缀白名单（仅允许 .xlsx / .docx，拒绝 .xls / .doc / .xlsm）；
    2. 对原模板文件计算 SHA-256 指纹并以只读权限封存到 templates/ 目录，防止路径穿越与误改；
    3. 扫描 Excel 工作表网格（前 40 行×20 列）、合并单元格区域、公式格与不支持结构预警；
    4. 扫描 Word 段落与表格中的 {{placeholder}} 占位符与常规表格结构；
    5. 自动推测一份仅作参考的中文候选绑定草稿（suggested_spec），交网页步骤 2 人工核对。

核心边界：
    - 绝不执行宏或外部链接，绝不修改原模板文件。
    - 仅依赖 openpyxl 与 python-docx，无需桌面 Office。

外部依赖：
    - hashlib / os / re / shutil / stat / uuid / pathlib（Python 标准库）
    - openpyxl / python-docx
    - formagent.schemas
"""

# ==================== 【块 1】标准库与第三方文档库导入 ====================
from __future__ import annotations

import hashlib  # 计算原件 SHA-256 指纹
import os  # 修改文件只读权限
import re  # 识别 {{placeholder}} 占位符与中文标签清洗
import shutil  # 复制原件至封存目录
import stat  # 跨平台只读权限位掩码
import uuid  # 生成唯一封存文件前缀
from pathlib import Path  # 安全路径处理与后缀提取
from typing import Any  # 通用字典类型标注

import openpyxl  # 读取 .xlsx 工作簿结构（非只读模式下可读取合并区，仅读取不保存）
from docx import Document  # 读取 .docx 段落与表格结构

from formagent.schemas import (  # 模板扫描结果与候选规格契约
    DetailColumnSpec,
    DetailTableSpec,
    HeaderFieldSpec,
    TemplateScanResult,
    TemplateSpec,
)

# 仅允许的安全模板扩展名白名单
ALLOWED_TEMPLATE_EXTENSIONS = {".xlsx", ".docx"}
# 明确拒绝并给出友好提示的不支持扩展名
UNSUPPORTED_LEGACY_EXTENSIONS = {".xls", ".doc", ".xlsm", ".xlsb", ".docm"}
# Word 占位符匹配正则，支持 {{ field_name }}
_PLACEHOLDER_RE = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")


# ==================== 【块 2】安全文件名、指纹与只读封存 ====================
def sanitize_filename(raw_name: str) -> str:
    """
    清洗上传文件名，消除路径穿越字符与非法系统字符。

    参数：
        raw_name: 客户端提供的原始文件名。

    返回值：
        仅保留安全基名字符的文件名。
    """
    # 仅取路径最后一段，彻底剥离 ../ 或盘符前缀
    base = Path(raw_name or "template").name
    # 将非安全字符替换为下划线
    safe = re.sub(r"[^A-Za-z0-9\u4e00-\u9fff._-]", "_", base).strip("._")
    return safe or "template"


def compute_sha256_and_md5(file_path: Path) -> tuple[str, str]:
    """
    流式计算文件的 SHA-256 与 MD5 摘要。

    参数：
        file_path: 目标文件路径。

    返回值：
        (sha256_hex, md5_hex) 二元组。
    """
    h_sha256 = hashlib.sha256()
    h_md5 = hashlib.md5()
    with file_path.open("rb") as f:
        # 分块读取避免大文件一次性撑爆内存
        for chunk in iter(lambda: f.read(65536), b""):
            # 调用 h_sha256.update
            h_sha256.update(chunk)
            # 调用 h_md5.update
            h_md5.update(chunk)
    return h_sha256.hexdigest(), h_md5.hexdigest()


def archive_readonly_file(src_path: Path, dest_dir: Path, orig_filename: str) -> tuple[Path, str, str]:
    """
    将上传原件复制到指定封存目录，计算双指纹并设置为只读权限。

    参数：
        src_path: 临时上传文件路径。
        dest_dir: 封存目标目录（templates/ 或 imports/）。
        orig_filename: 原始文件名。

    返回值：
        (封存后路径, sha256, md5)。
    """
    dest_dir.mkdir(parents=True, exist_ok=True)
    safe_name = sanitize_filename(orig_filename)
    target = dest_dir / f"{uuid.uuid4().hex[:10]}_{safe_name}"
    # 调用 shutil.copy2
    shutil.copy2(src_path, target)
    sha256_hex, md5_hex = compute_sha256_and_md5(target)
    try:
        # 设为只读权限（S_IREAD），防止后续任何代码误写原件
        os.chmod(target, stat.S_IREAD | stat.S_IRGRP | stat.S_IROTH)
    except OSError:
        # 部分文件系统不支持 chmod 时不阻断流程
        pass
    return target.resolve(), sha256_hex, md5_hex


# ==================== 【块 3】Excel (.xlsx) 结构扫描与候选推断 ====================
def _infer_semantic_from_label(label: str) -> tuple[str, str]:
    """
    根据中文列标题或字段标签初步推测 (field_type, semantic_role)。

    参数：
        label: 中文字段名或列标题。

    返回值：
        (数据类型, 语义角色) 二元组。
    """
    text = label.strip()
    if any(k in text for k in ("日期", "时间", "进场日")):
        return ("date", "date")
    if any(k in text for k in ("数量", "重量", "方量", "张数", "件数")):
        return ("number", "quantity")
    if any(k in text for k in ("单价",)):
        return ("number", "unit_price")
    if any(k in text for k in ("金额", "合价", "总价", "费用")):
        return ("number", "amount")
    if any(k in text for k in ("单位",)):
        return ("text", "unit")
    if any(k in text for k in ("材料", "名称", "品名", "费用类别", "项目名称", "科目")):
        return ("text", "material_or_item")
    if any(k in text for k in ("规格", "型号")):
        return ("text", "spec")
    if any(k in text for k in ("编码", "单号", "编号")):
        return ("text", "business_key")
    if any(k in text for k in ("项目", "工程", "部门", "申请人", "供应商")):
        return ("text", "subject")
    return ("text", "none")


def _scan_xlsx(file_path: Path, orig_sha256: str) -> TemplateScanResult:
    """
    只读扫描 .xlsx 模板文件，提取预览网格、合并区、公式格、预警与候选绑定草稿。

    参数：
        file_path: 封存后的 .xlsx 文件路径。
        orig_sha256: 原件 SHA-256。

    返回值：
        TemplateScanResult 结构化扫描结果。
    """
    wb = openpyxl.load_workbook(file_path, data_only=False)
    warnings: list[str] = []
    sheet_names = list(wb.sheetnames)
    excel_grids: dict[str, list[list[dict[str, Any]]]] = {}
    merged_ranges: dict[str, list[str]] = {}
    formula_cells: dict[str, list[str]] = {}

    if len(sheet_names) > 1:
        warnings.append(f"检测到 {len(sheet_names)} 个工作表，跨表联动公式暂不承诺支持，请核对目标工作表。")

    # 检查是否存在宏或外部链接等高风险特征
    if getattr(wb, "vba_archive", None) is not None:
        warnings.append("检测到 VBA 宏对象，首版不支持执行宏，写回时不会触发宏。")

    suggested_headers: list[HeaderFieldSpec] = []
    suggested_columns: list[DetailColumnSpec] = []
    primary_sheet = sheet_names[0] if sheet_names else "Sheet1"
    suggested_start_row = 7

    try:
        for sname in sheet_names:
            ws = wb[sname]
            # 收集该工作表的合并区域字符串
            m_list = [str(rng) for rng in ws.merged_cells.ranges]
            merged_ranges[sname] = m_list
            # 建立合并格坐标快速集合，方便前端高亮提示
            merged_coord_map: dict[str, str] = {}
            for rng in ws.merged_cells.ranges:
                anchor = f"{openpyxl.utils.get_column_letter(rng.min_col)}{rng.min_row}"
                for row_cells in ws.iter_rows(
                    min_row=rng.min_row, max_row=rng.max_row, min_col=rng.min_col, max_col=rng.max_col
                ):
                    for c in row_cells:
                        merged_coord_map[c.coordinate] = anchor

            max_r = min(max(ws.max_row or 1, 1), 40)
            max_c = min(max(ws.max_column or 1, 1), 20)
            grid_rows: list[list[dict[str, Any]]] = []
            f_cells: list[str] = []

            for r_idx in range(1, max_r + 1):
                row_items: list[dict[str, Any]] = []
                for c_idx in range(1, max_c + 1):
                    cell = ws.cell(row=r_idx, column=c_idx)
                    val = cell.value
                    is_formula = isinstance(val, str) and val.startswith("=")
                    if is_formula:
                        f_cells.append(cell.coordinate)
                        if "!" in val:
                            warnings.append(f"工作表 {sname} {cell.coordinate} 含跨表引用公式，暂不承诺支持。")
                    row_items.append(
                        {
                            "row": r_idx,
                            "col": c_idx,
                            "coord": cell.coordinate,
                            "value": "" if val is None else str(val),
                            "is_formula": is_formula,
                            "merged_anchor": merged_coord_map.get(cell.coordinate),
                        }
                    )
                grid_rows.append(row_items)

            excel_grids[sname] = grid_rows
            formula_cells[sname] = f_cells

        # 对首个工作表进行轻量候选字段推测（仅作界面初始建议，不代替人工确认）
        if sheet_names:
            ws0 = wb[primary_sheet]
            # 寻找前 12 行内包含“序号/材料/名称/日期/类别”等表头关键词的行作为明细标题行
            header_row_idx: int | None = None
            for r_idx in range(1, min(ws0.max_row or 1, 15) + 1):
                row_texts = [
                    str(ws0.cell(row=r_idx, column=c).value or "").strip()
                    for c in range(1, min(ws0.max_column or 1, 15) + 1)
                ]
                if sum(1 for t in row_texts if any(k in t for k in ("名称", "材料", "数量", "单价", "金额", "类别"))) >= 2:
                    header_row_idx = r_idx
                    break

            if header_row_idx:
                suggested_start_row = header_row_idx + 1
                # 提取明细列候选
                for c_idx in range(1, min(ws0.max_column or 1, 15) + 1):
                    title = str(ws0.cell(row=header_row_idx, column=c_idx).value or "").strip()
                    if not title or title in ("序号",):
                        continue
                    col_letter = openpyxl.utils.get_column_letter(c_idx)
                    ftype, srole = _infer_semantic_from_label(title)
                    sample_val = ws0.cell(row=suggested_start_row, column=c_idx).value
                    is_formula_col = isinstance(sample_val, str) and sample_val.startswith("=")
                    suggested_columns.append(
                        DetailColumnSpec(
                            field_key=f"col_{col_letter.lower()}",
                            label=title,
                            aliases=[title],
                            field_type=ftype,  # type: ignore[arg-type]
                            required=(srole in ("material_or_item", "quantity")),
                            semantic_role=srole,  # type: ignore[arg-type]
                            column_ref=col_letter,
                            is_formula_col=is_formula_col,
                        )
                    )
                # 扫描明细标题行之上的标签（如“项目名称：”）推测表头候选
                for r_idx in range(1, header_row_idx):
                    for c_idx in range(1, min(ws0.max_column or 1, 12)):
                        raw_txt = str(ws0.cell(row=r_idx, column=c_idx).value or "").strip()
                        if raw_txt.endswith(("：", ":")):
                            clean_lbl = raw_txt.rstrip("：:").strip()
                            target_coord = f"{openpyxl.utils.get_column_letter(c_idx + 1)}{r_idx}"
                            ftype, srole = _infer_semantic_from_label(clean_lbl)
                            suggested_headers.append(
                                HeaderFieldSpec(
                                    field_key=f"hdr_{target_coord.lower()}",
                                    label=clean_lbl,
                                    aliases=[clean_lbl],
                                    field_type=ftype,  # type: ignore[arg-type]
                                    required=False,
                                    semantic_role=srole,  # type: ignore[arg-type]
                                    sheet_name=primary_sheet,
                                    target_ref=target_coord,
                                )
                            )
    finally:
        wb.close()

    return TemplateScanResult(
        file_type="xlsx",
        orig_file_sha256=orig_sha256,
        archived_path=str(file_path),
        sheet_names=sheet_names,
        excel_grids=excel_grids,
        merged_ranges=merged_ranges,
        formula_cells=formula_cells,
        warnings=warnings,
        suggested_spec=TemplateSpec(
            file_type="xlsx",
            ledger_mode="voucher",
            header_fields=suggested_headers,
            detail_table=DetailTableSpec(
                enabled=bool(suggested_columns),
                sheet_name=primary_sheet,
                start_row=suggested_start_row,
                max_rows=8,
                columns=suggested_columns,
            ),
        ),
    )


# ==================== 【块 4】Word (.docx) 结构扫描与候选推断 ====================
def _scan_docx(file_path: Path, orig_sha256: str) -> TemplateScanResult:
    """
    只读扫描 .docx 模板文件，提取段落/表格中的 {{placeholder}} 占位符与表格结构。

    参数：
        file_path: 封存后的 .docx 文件路径。
        orig_sha256: 原件 SHA-256。

    返回值：
        TemplateScanResult 结构化扫描结果。
    """
    doc = Document(str(file_path))
    warnings: list[str] = []
    placeholders: list[str] = []
    seen_ph: set[str] = set()

    # 扫描正文段落中的占位符
    for p in doc.paragraphs:
        for match in _PLACEHOLDER_RE.findall(p.text or ""):
            key = match.strip()
            if key and key not in seen_ph:
                # 调用 seen_ph.add
                seen_ph.add(key)
                placeholders.append(key)

    # 扫描所有常规表格的占位符与前 10 行预览
    word_tables: list[dict[str, Any]] = []
    for t_idx, tbl in enumerate(doc.tables):
        preview_rows: list[list[str]] = []
        for r_idx, row in enumerate(tbl.rows):
            row_vals = [cell.text.strip() for cell in row.cells]
            for cell_txt in row_vals:
                for match in _PLACEHOLDER_RE.findall(cell_txt):
                    key = match.strip()
                    if key and key not in seen_ph:
                        # 调用 seen_ph.add
                        seen_ph.add(key)
                        placeholders.append(key)
            if r_idx < 10:
                preview_rows.append(row_vals)
        word_tables.append(
            {
                "table_index": t_idx,
                "row_count": len(tbl.rows),
                "col_count": len(tbl.columns) if tbl.rows else 0,
                "preview_rows": preview_rows,
            }
        )

    # 检查是否存在文本框等复杂 XML 对象并提前预警
    body_xml = doc.element.body.xml
    if "w:txbxContent" in body_xml or "v:shape" in body_xml:
        warnings.append("检测到文本框或浮动图形对象，首版仅支持正文段落与常规表格中的占位符。")

    # 根据占位符与表格生成候选规格（对纯中文占位符生成唯一去重 field_key）
    suggested_headers: list[HeaderFieldSpec] = []
    used_header_keys: set[str] = set()
    for idx, ph in enumerate(placeholders, start=1):
        # 推断该占位符的数据类型与语义角色
        ftype, srole = _infer_semantic_from_label(ph)
        # 仅保留字母数字下划线作为候选键；纯中文清洗后为空或重复时回退为 ph_{idx}
        raw_key = re.sub(r"[^A-Za-z0-9_]", "_", ph).strip("_").lower()
        if not raw_key or not re.search(r"[a-z0-9]", raw_key) or raw_key in used_header_keys:
            cand_key = f"ph_{idx}"
            while cand_key in used_header_keys:
                cand_key = f"{cand_key}_dup"
        else:
            cand_key = raw_key
        # 调用 used_header_keys.add
        used_header_keys.add(cand_key)
        suggested_headers.append(
            HeaderFieldSpec(
                field_key=cand_key,
                label=ph,
                aliases=[ph],
                field_type=ftype,  # type: ignore[arg-type]
                required=False,
                semantic_role=srole,  # type: ignore[arg-type]
                target_ref=ph,
            )
        )

    suggested_cols: list[DetailColumnSpec] = []
    if word_tables and word_tables[0]["preview_rows"]:
        first_row = word_tables[0]["preview_rows"][0]
        for c_idx, title in enumerate(first_row):
            if not title or title in ("序号",):
                continue
            ftype, srole = _infer_semantic_from_label(title)
            suggested_cols.append(
                DetailColumnSpec(
                    field_key=f"wcol_{c_idx}",
                    label=title,
                    aliases=[title],
                    field_type=ftype,  # type: ignore[arg-type]
                    required=False,
                    semantic_role=srole,  # type: ignore[arg-type]
                    column_ref=str(c_idx),
                    is_formula_col=False,
                )
            )

    return TemplateScanResult(
        file_type="docx",
        orig_file_sha256=orig_sha256,
        archived_path=str(file_path),
        word_placeholders=placeholders,
        word_tables=word_tables,
        warnings=warnings,
        suggested_spec=TemplateSpec(
            file_type="docx",
            ledger_mode="voucher",
            header_fields=suggested_headers,
            detail_table=DetailTableSpec(
                enabled=bool(suggested_cols),
                start_row=2,
                max_rows=None,
                word_table_index=0 if word_tables else None,
                word_sample_row_index=1 if (word_tables and word_tables[0]["row_count"] > 1) else None,
                columns=suggested_cols,
            ),
        ),
    )


# ==================== 【块 5】统一模板扫描入口 ====================
def scan_template_file(
    temp_upload_path: Path,
    orig_filename: str,
    templates_dir: Path,
) -> TemplateScanResult:
    """
    校验上传模板格式白名单、只读封存原件并执行结构扫描。

    参数：
        temp_upload_path: 临时上传文件路径。
        orig_filename: 原始文件名。
        templates_dir: 原模板只读封存目录。

    返回值：
        TemplateScanResult 扫描结果。

    关键约束：
        遇到 .xls/.doc/.xlsm 等不支持格式时立即抛出 ValueError 并给出清晰提示。
    """
    ext = Path(orig_filename).suffix.lower()
    if ext in UNSUPPORTED_LEGACY_EXTENSIONS:
        raise ValueError(f"暂不支持旧版或带宏格式 {ext}，请先另存为标准 .xlsx 或 .docx 后再上传。")
    if ext not in ALLOWED_TEMPLATE_EXTENSIONS:
        raise ValueError(f"不支持的文件格式 {ext or '(无后缀)'}，首版仅支持 .xlsx 与 .docx。")

    # 只读封存原模板文件
    archived_path, orig_sha256, _ = archive_readonly_file(temp_upload_path, templates_dir, orig_filename)

    if ext == ".xlsx":
        return _scan_xlsx(archived_path, orig_sha256)
    return _scan_docx(archived_path, orig_sha256)
