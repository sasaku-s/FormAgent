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
    # 调用 hashlib.sha256() 并赋值给 h_sha256
    h_sha256 = hashlib.sha256()
    # 调用 hashlib.md5() 并赋值给 h_md5
    h_md5 = hashlib.md5()
    with file_path.open("rb") as f:
        # 分块读取避免大文件一次性撑爆内存
        for chunk in iter(lambda: f.read(65536), b""):
            # 调用 h_sha256.update
            h_sha256.update(chunk)
            # 调用 h_md5.update
            h_md5.update(chunk)
    # 返回 Tuple 处理结果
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
    # 确保目标目录存在
    dest_dir.mkdir(parents=True, exist_ok=True)
    # 调用 sanitize_filename() 并赋值给 safe_name
    safe_name = sanitize_filename(orig_filename)
    target = dest_dir / f"{uuid.uuid4().hex[:10]}_{safe_name}"
    # 调用 shutil.copy2
    shutil.copy2(src_path, target)
    # 调用 compute_sha256_and_md5() 并赋值给 Tuple
    sha256_hex, md5_hex = compute_sha256_and_md5(target)
    # 捕获并处理执行过程中的异常
    try:
        # 设为只读权限（S_IREAD），防止后续任何代码误写原件
        os.chmod(target, stat.S_IREAD | stat.S_IRGRP | stat.S_IROTH)
    except OSError:
        # 部分文件系统不支持 chmod 时不阻断流程
        pass
    # 返回 Tuple 处理结果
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
    # 调用 label.strip() 并赋值给 text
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
    # 调用 openpyxl.load_workbook() 并赋值给 wb
    wb = openpyxl.load_workbook(file_path, data_only=False)
    # 初始化带类型标注的变量 warnings
    warnings: list[str] = []
    # 调用 list() 并赋值给 sheet_names
    sheet_names = list(wb.sheetnames)
    # 初始化带类型标注的变量 excel_grids
    excel_grids: dict[str, list[list[dict[str, Any]]]] = {}
    # 初始化带类型标注的变量 merged_ranges
    merged_ranges: dict[str, list[str]] = {}
    # 初始化带类型标注的变量 formula_cells
    formula_cells: dict[str, list[str]] = {}

    # 判断条件 Compare 是否成立
    if len(sheet_names) > 1:
        warnings.append(f"检测到 {len(sheet_names)} 个工作表，跨表联动公式暂不承诺支持，请核对目标工作表。")

    # 检查是否存在宏或外部链接等高风险特征
    if getattr(wb, "vba_archive", None) is not None:
        warnings.append("检测到 VBA 宏对象，首版不支持执行宏，写回时不会触发宏。")

    # 初始化带类型标注的变量 suggested_headers
    suggested_headers: list[HeaderFieldSpec] = []
    # 初始化带类型标注的变量 suggested_columns
    suggested_columns: list[DetailColumnSpec] = []
    primary_sheet = sheet_names[0] if sheet_names else "Sheet1"
    # 设置 suggested_start_row 的值
    suggested_start_row = 7

    # 捕获并处理执行过程中的异常
    try:
        # 遍历 sheet_names 中的每一项
        for sname in sheet_names:
            # 设置 ws 的值
            ws = wb[sname]
            # 收集该工作表的合并区域字符串
            m_list = [str(rng) for rng in ws.merged_cells.ranges]
            # 设置 merged_ranges[...] 的值
            merged_ranges[sname] = m_list
            # 建立合并格坐标快速集合，方便前端高亮提示
            merged_coord_map: dict[str, str] = {}
            # 遍历 ws.merged_cells.ranges 中的每一项
            for rng in ws.merged_cells.ranges:
                # 设置 anchor 的值
                anchor = f"{openpyxl.utils.get_column_letter(rng.min_col)}{rng.min_row}"
                # 遍历 ws.iter_rows() 中的每一项
                for row_cells in ws.iter_rows(
                    min_row=rng.min_row, max_row=rng.max_row, min_col=rng.min_col, max_col=rng.max_col
                ):
                    # 遍历 row_cells 中的每一项
                    for c in row_cells:
                        # 设置 merged_coord_map[...] 的值
                        merged_coord_map[c.coordinate] = anchor

            # 调用 min() 并赋值给 max_r
            max_r = min(max(ws.max_row or 1, 1), 40)
            # 调用 min() 并赋值给 max_c
            max_c = min(max(ws.max_column or 1, 1), 20)
            # 初始化带类型标注的变量 grid_rows
            grid_rows: list[list[dict[str, Any]]] = []
            # 初始化带类型标注的变量 f_cells
            f_cells: list[str] = []

            # 遍历 range() 中的每一项
            for r_idx in range(1, max_r + 1):
                # 初始化带类型标注的变量 row_items
                row_items: list[dict[str, Any]] = []
                # 遍历 range() 中的每一项
                for c_idx in range(1, max_c + 1):
                    # 调用 ws.cell() 并赋值给 cell
                    cell = ws.cell(row=r_idx, column=c_idx)
                    # 设置 val 的值
                    val = cell.value
                    is_formula = isinstance(val, str) and val.startswith("=")
                    # 判断条件 is_formula 是否成立
                    if is_formula:
                        # 向列表追加元素（f_cells.append）
                        f_cells.append(cell.coordinate)
                        if "!" in val:
                            warnings.append(f"工作表 {sname} {cell.coordinate} 含跨表引用公式，暂不承诺支持。")
                    # 向列表追加元素（row_items.append）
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
                # 向列表追加元素（grid_rows.append）
                grid_rows.append(row_items)

            # 设置 excel_grids[...] 的值
            excel_grids[sname] = grid_rows
            # 设置 formula_cells[...] 的值
            formula_cells[sname] = f_cells

        # 对首个工作表进行轻量候选字段推测（仅作界面初始建议，不代替人工确认）
        if sheet_names:
            # 设置 ws0 的值
            ws0 = wb[primary_sheet]
            # 寻找前 12 行内包含“序号/材料/名称/日期/类别”等表头关键词的行作为明细标题行
            header_row_idx: int | None = None
            # 遍历 range() 中的每一项
            for r_idx in range(1, min(ws0.max_row or 1, 15) + 1):
                # 设置 row_texts 的值
                row_texts = [
                    str(ws0.cell(row=r_idx, column=c).value or "").strip()
                    for c in range(1, min(ws0.max_column or 1, 15) + 1)
                ]
                if sum(1 for t in row_texts if any(k in t for k in ("名称", "材料", "数量", "单价", "金额", "类别"))) >= 2:
                    # 设置 header_row_idx 的值
                    header_row_idx = r_idx
                    # 满足条件，提前退出当前循环
                    break

            # 判断条件 header_row_idx 是否成立
            if header_row_idx:
                # 设置 suggested_start_row 的值
                suggested_start_row = header_row_idx + 1
                # 提取明细列候选
                for c_idx in range(1, min(ws0.max_column or 1, 15) + 1):
                    title = str(ws0.cell(row=header_row_idx, column=c_idx).value or "").strip()
                    if not title or title in ("序号",):
                        # 跳过本次循环，继续处理下一项
                        continue
                    # 调用 openpyxl.utils.get_column_letter() 并赋值给 col_letter
                    col_letter = openpyxl.utils.get_column_letter(c_idx)
                    # 调用 _infer_semantic_from_label() 并赋值给 Tuple
                    ftype, srole = _infer_semantic_from_label(title)
                    # 设置 sample_val 的值
                    sample_val = ws0.cell(row=suggested_start_row, column=c_idx).value
                    is_formula_col = isinstance(sample_val, str) and sample_val.startswith("=")
                    # 向列表追加元素（suggested_columns.append）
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
                    # 遍历 range() 中的每一项
                    for c_idx in range(1, min(ws0.max_column or 1, 12)):
                        raw_txt = str(ws0.cell(row=r_idx, column=c_idx).value or "").strip()
                        if raw_txt.endswith(("：", ":")):
                            clean_lbl = raw_txt.rstrip("：:").strip()
                            # 设置 target_coord 的值
                            target_coord = f"{openpyxl.utils.get_column_letter(c_idx + 1)}{r_idx}"
                            # 调用 _infer_semantic_from_label() 并赋值给 Tuple
                            ftype, srole = _infer_semantic_from_label(clean_lbl)
                            # 向列表追加元素（suggested_headers.append）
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
        # 关闭资源连接（wb.close）
        wb.close()

    # 返回 TemplateScanResult() 处理结果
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
    # 调用 Document() 并赋值给 doc
    doc = Document(str(file_path))
    # 初始化带类型标注的变量 warnings
    warnings: list[str] = []
    # 初始化带类型标注的变量 placeholders
    placeholders: list[str] = []
    # 初始化带类型标注的变量 seen_ph
    seen_ph: set[str] = set()

    # 扫描正文段落中的占位符
    for p in doc.paragraphs:
        for match in _PLACEHOLDER_RE.findall(p.text or ""):
            # 调用 match.strip() 并赋值给 key
            key = match.strip()
            # 判断条件 BoolOp 是否成立
            if key and key not in seen_ph:
                # 调用 seen_ph.add
                seen_ph.add(key)
                # 向列表追加元素（placeholders.append）
                placeholders.append(key)

    # 扫描所有常规表格的占位符与前 10 行预览
    word_tables: list[dict[str, Any]] = []
    # 遍历 enumerate() 中的每一项
    for t_idx, tbl in enumerate(doc.tables):
        # 初始化带类型标注的变量 preview_rows
        preview_rows: list[list[str]] = []
        # 遍历 enumerate() 中的每一项
        for r_idx, row in enumerate(tbl.rows):
            # 设置 row_vals 的值
            row_vals = [cell.text.strip() for cell in row.cells]
            # 遍历 row_vals 中的每一项
            for cell_txt in row_vals:
                # 遍历 _PLACEHOLDER_RE.findall() 中的每一项
                for match in _PLACEHOLDER_RE.findall(cell_txt):
                    # 调用 match.strip() 并赋值给 key
                    key = match.strip()
                    # 判断条件 BoolOp 是否成立
                    if key and key not in seen_ph:
                        # 调用 seen_ph.add
                        seen_ph.add(key)
                        # 向列表追加元素（placeholders.append）
                        placeholders.append(key)
            # 判断条件 Compare 是否成立
            if r_idx < 10:
                # 向列表追加元素（preview_rows.append）
                preview_rows.append(row_vals)
        # 向列表追加元素（word_tables.append）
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
    # 初始化带类型标注的变量 used_header_keys
    used_header_keys: set[str] = set()
    # 遍历 enumerate() 中的每一项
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
            # 设置 cand_key 的值
            cand_key = raw_key
        # 调用 used_header_keys.add
        used_header_keys.add(cand_key)
        # 向列表追加元素（suggested_headers.append）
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

    # 初始化带类型标注的变量 suggested_cols
    suggested_cols: list[DetailColumnSpec] = []
    if word_tables and word_tables[0]["preview_rows"]:
        first_row = word_tables[0]["preview_rows"][0]
        # 遍历 enumerate() 中的每一项
        for c_idx, title in enumerate(first_row):
            if not title or title in ("序号",):
                # 跳过本次循环，继续处理下一项
                continue
            # 调用 _infer_semantic_from_label() 并赋值给 Tuple
            ftype, srole = _infer_semantic_from_label(title)
            # 向列表追加元素（suggested_cols.append）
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

    # 返回 TemplateScanResult() 处理结果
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
    # 调用 Path().suffix.lower() 并赋值给 ext
    ext = Path(orig_filename).suffix.lower()
    # 判断条件 Compare 是否成立
    if ext in UNSUPPORTED_LEGACY_EXTENSIONS:
        raise ValueError(f"暂不支持旧版或带宏格式 {ext}，请先另存为标准 .xlsx 或 .docx 后再上传。")
    # 判断条件 Compare 是否成立
    if ext not in ALLOWED_TEMPLATE_EXTENSIONS:
        raise ValueError(f"不支持的文件格式 {ext or '(无后缀)'}，首版仅支持 .xlsx 与 .docx。")

    # 只读封存原模板文件
    archived_path, orig_sha256, _ = archive_readonly_file(temp_upload_path, templates_dir, orig_filename)

    if ext == ".xlsx":
        # 返回 _scan_xlsx() 处理结果
        return _scan_xlsx(archived_path, orig_sha256)
    # 返回 _scan_docx() 处理结果
    return _scan_docx(archived_path, orig_sha256)
