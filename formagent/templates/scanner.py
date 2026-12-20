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
from formagent.templates.renderer import detect_unconditional_qty_sum_formulas  # 复用混合单位公式风险检测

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
            h_sha256.update(chunk)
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
# 表尾行关键词（用于动态探测明细容量时及时停止，及 Word 跳过表尾选样例行）
_FOOTER_KEYWORDS = ("合计", "总计", "小计", "汇总", "签字", "审批", "验收意见", "制单", "审核", "批准")
# 常见英文/双语 Word 占位符词表（键为规范化小写标识，值为 (建议中文名, 数据类型, 语义角色)）
_BILINGUAL_PLACEHOLDER_MAP: dict[str, tuple[str, str, str]] = {
    "project_name": ("项目名称", "text", "subject"),
    "project": ("项目名称", "text", "subject"),
    "entry_date": ("进场日期", "date", "date"),
    "apply_date": ("申请日期", "date", "date"),
    "record_date": ("业务日期", "date", "date"),
    "date": ("日期", "date", "date"),
    "supplier": ("供应商", "text", "none"),
    "vendor": ("供应商", "text", "none"),
    "inspector": ("验收人", "text", "none"),
    "department": ("部门", "text", "subject"),
    "dept": ("部门", "text", "subject"),
    "applicant": ("申请人", "text", "none"),
    "reason": ("事由", "text", "none"),
    "remark": ("备注", "text", "none"),
    "remarks": ("备注", "text", "none"),
    "total_amount": ("总金额", "number", "none"),
    "doc_no": ("单据编号", "text", "business_key"),
    "order_no": ("单据编号", "text", "business_key"),
    "code": ("编号", "text", "business_key"),
}


def _suggest_placeholder_meta(ph: str) -> tuple[str, str, str]:
    """
    为 Word 占位符（中英文均可）推断建议中文名、数据类型与语义角色。

    参数：
        ph: 原始占位符名称（如 project_name、进场日期）。

    返回值：
        (建议中文名, field_type, semantic_role) 三元组。
    """
    clean = ph.strip()
    norm = clean.lower().replace("-", "_").replace(" ", "_")
    # 1. 优先命中通用双语词表
    if norm in _BILINGUAL_PLACEHOLDER_MAP:
        return _BILINGUAL_PLACEHOLDER_MAP[norm]
    # 2. 若包含常见英文词根，回退到上下文推断
    ftype, srole = _infer_semantic_from_label(clean, scope="header")
    return (clean, ftype, srole)


def _infer_semantic_from_label(label: str, scope: str = "detail") -> tuple[str, str]:
    """
    按表头（header）或明细（detail）上下文分离推断字段类型与语义角色。

    参数：
        label: 中英文标签或列标题。
        scope: 字段位置上下文（'header' 或 'detail'）。

    返回值：
        (数据类型, 语义角色) 二元组。
    """
    text = label.strip()
    low = text.lower()

    # 通用高优先级：日期/时间、业务编码
    if any(k in text for k in ("日期", "时间", "进场日")) or any(k in low for k in ("date", "day", "time")):
        return ("date", "date")
    if any(k in text for k in ("编码", "单号", "编号")) or any(k in low for k in ("code", "order_no", "doc_no")):
        return ("text", "business_key")

    if scope == "header":
        # 表头主体优先识别项目/工程/部门
        if any(k in text for k in ("项目名称", "项目", "工程名称", "工程", "报销部门", "部门")) or any(
            k in low for k in ("project", "department", "dept")
        ):
            return ("text", "subject")
        # 供应商、申请人、验收人、事由、备注等默认保持 none（无主体时再按后置规则提升）
        if any(k in text for k in ("供应商", "供货", "申请人", "验收人", "审批人", "经办人", "事由", "备注")) or any(
            k in low for k in ("supplier", "vendor", "applicant", "inspector", "reason", "remark")
        ):
            return ("text", "none")
        return ("text", "none")

    # 明细列上下文：类别/品名/科目优先于「费用」，防止「费用类别」被误推为金额列
    has_numeric_suffix = any(k in text for k in ("金额", "单价", "数量", "规格", "合价", "总价"))
    if (
        any(k in text for k in ("类别", "分类", "类型", "科目", "材料", "品名", "名称"))
        or any(k in low for k in ("item", "category", "material", "name"))
    ) and not has_numeric_suffix:
        return ("text", "material_or_item")
    if any(k in text for k in ("摘要", "说明", "备注")) or any(k in low for k in ("desc", "remark")):
        return ("text", "none")
    if any(k in text for k in ("规格", "型号", "材质")) or any(k in low for k in ("spec", "model")):
        return ("text", "spec")
    if any(k in text for k in ("单位", "计量单位")) or ("unit" in low and "price" not in low):
        return ("text", "unit")
    if any(k in text for k in ("张数", "件数", "次数")) or ("count" in low):
        return ("integer", "quantity")
    if any(k in text for k in ("数量", "重量", "方量")) or any(k in low for k in ("qty", "quantity")):
        return ("number", "quantity")
    if any(k in text for k in ("单价", "价格")) or ("price" in low):
        return ("number", "unit_price")
    if any(k in text for k in ("金额", "合价", "总价", "报销额", "费用")) or any(k in low for k in ("amount", "total")):
        return ("number", "amount")
    return ("text", "none")


def _normalize_header_roles(headers: list[HeaderFieldSpec]) -> None:
    """
    对自动推断的表头字段执行单值角色去重与 subject 唯一性规范化。

    规则：
        - 同一单值角色（subject / date / business_key）仅保留优先级最高的一个；
        - 若未检出 subject，则将第一个含供应商/申请人/客户等词的表头提升为唯一 subject。
    """
    # 1. 确保 subject 唯一：项目/部门优先
    def _subject_priority(hf: HeaderFieldSpec) -> int:
        """
        计算表头字段作为唯一核心对象（subject）的优先级（数值越小优先级越高）。

        参数：
            hf: 待排序的表头字段规格。

        返回值：
            0 表示项目/工程/部门高优先级；1 表示其余候选。
        """
        lbl = f"{hf.label} {hf.target_ref}".lower()
        if any(k in lbl for k in ("项目", "工程", "部门", "project", "department", "dept")):
            return 0
        return 1

    subjects = [hf for hf in headers if hf.semantic_role == "subject"]
    if len(subjects) > 1:
        subjects_sorted = sorted(subjects, key=_subject_priority)
        for extra in subjects_sorted[1:]:
            extra.semantic_role = "none"
    elif not subjects:
        for hf in headers:
            lbl = f"{hf.label} {hf.target_ref}".lower()
            if any(k in lbl for k in ("供应商", "供货", "申请人", "客户", "单位", "经办人", "supplier", "applicant")):
                hf.semantic_role = "subject"
                break

    # 2. 其余表头单值角色去重（date / business_key）
    for role in ("date", "business_key"):
        seen = False
        for hf in headers:
            if hf.semantic_role == role:
                if seen:
                    hf.semantic_role = "none"
                else:
                    seen = True


def _normalize_detail_roles(columns: list[DetailColumnSpec]) -> None:
    """
    对自动推断的明细列执行单值角色去重，避免重复绑定导致保存校验失败。
    """
    unique_roles = ("material_or_item", "quantity", "unit", "unit_price", "amount", "business_key")
    for role in unique_roles:
        seen = False
        for col in columns:
            if col.semantic_role == role:
                if seen:
                    col.semantic_role = "none"
                else:
                    seen = True


def _row_has_border(ws: openpyxl.worksheet.worksheet.Worksheet, row_idx: int, max_col: int) -> bool:
    """
    判断指定 Excel 行内是否存在可见边框样式，用于识别预留空白明细行。
    """
    for c_idx in range(1, min(max_col, 15) + 1):
        b = ws.cell(row=row_idx, column=c_idx).border
        if b and any(getattr(side, "style", None) for side in (b.left, b.right, b.top, b.bottom)):
            return True
    return False


def _detect_excel_detail_max_rows(
    ws: openpyxl.worksheet.worksheet.Worksheet,
    header_row_idx: int,
    start_row: int,
) -> int | None:
    """
    从明细起始行向下动态探测单页模板真实预留容量，遇到表尾或汇总公式行立即停止。

    参数：
        ws: openpyxl 工作表对象。
        header_row_idx: 明细标题行号。
        start_row: 明细数据起始行号。

    返回值：
        检出的明确预留行数（>0），若下方无明显边界则返回 None。
    """
    limit_row = min(max(ws.max_row or start_row, start_row), start_row + 200)
    max_col = max(ws.max_column or 1, 1)
    reserved_count = 0
    saw_boundary = False
    prev_seq: int | None = None

    for r_idx in range(start_row, limit_row + 1):
        row_vals = [ws.cell(row=r_idx, column=c).value for c in range(1, min(max_col, 20) + 1)]
        row_texts = [str(v).strip() for v in row_vals if v is not None and str(v).strip()]

        # 遇到表尾标识关键词行，立即停止且不计入容量
        if any(any(kw in txt for kw in _FOOTER_KEYWORDS) for txt in row_texts):
            saw_boundary = True
            break

        # 遇到纵向汇总公式行（SUM / SUBTOTAL / AVERAGE），立即停止且不计入容量
        if any(
            isinstance(v, str) and re.search(r"^=\s*(?:SUM|SUBTOTAL|AVERAGE)\s*\(", v, re.IGNORECASE)
            for v in row_vals
        ):
            saw_boundary = True
            break

        # 判断是否为有效预留明细行：连续整数序号、可见边框、或包含行内公式
        first_val = row_vals[0] if row_vals else None
        is_seq = False
        if isinstance(first_val, (int, float)) and float(first_val).is_integer():
            seq_int = int(first_val)
            if (prev_seq is None and seq_int == 1) or (prev_seq is not None and seq_int == prev_seq + 1):
                is_seq = True
                prev_seq = seq_int
        has_inline_formula = any(isinstance(v, str) and v.startswith("=") for v in row_vals)
        has_border = _row_has_border(ws, r_idx, max_col)

        if is_seq or has_inline_formula or has_border:
            reserved_count += 1
        elif r_idx > header_row_idx + 1 and reserved_count > 0:
            # 遇到空无样式分隔行时停止，防止误吞下方签名栏
            break

    if reserved_count > 0 and (saw_boundary or prev_seq is not None):
        return reserved_count
    return None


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
    suggested_max_rows: int | None = None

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
                # 动态探测真实预留明细行数（不再硬编码 8）
                suggested_max_rows = _detect_excel_detail_max_rows(ws0, header_row_idx, suggested_start_row)
                # 提取明细列候选（显式传入 scope="detail"）
                for c_idx in range(1, min(ws0.max_column or 1, 15) + 1):
                    title = str(ws0.cell(row=header_row_idx, column=c_idx).value or "").strip()
                    if not title or title in ("序号",):
                        continue
                    col_letter = openpyxl.utils.get_column_letter(c_idx)
                    ftype, srole = _infer_semantic_from_label(title, scope="detail")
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
                # 扫描明细标题行之上的标签（如“项目名称：”）推测表头候选（显式传入 scope="header"）
                for r_idx in range(1, header_row_idx):
                    for c_idx in range(1, min(ws0.max_column or 1, 12)):
                        raw_txt = str(ws0.cell(row=r_idx, column=c_idx).value or "").strip()
                        if raw_txt.endswith(("：", ":")):
                            clean_lbl = raw_txt.rstrip("：:").strip()
                            target_coord = f"{openpyxl.utils.get_column_letter(c_idx + 1)}{r_idx}"
                            ftype, srole = _infer_semantic_from_label(clean_lbl, scope="header")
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
                # 后置唯一性规范化，确保表头 subject 最多 1 个且明细无重复单值角色
                _normalize_header_roles(suggested_headers)
                _normalize_detail_roles(suggested_columns)

                # 若候选数量列存在无条件汇总公式，提前向用户预警混单位风险
                qty_col = next((c for c in suggested_columns if c.semantic_role == "quantity"), None)
                if qty_col:
                    risky_formulas = detect_unconditional_qty_sum_formulas(
                        ws0, qty_col.column_ref, suggested_start_row, suggested_max_rows
                    )
                    if risky_formulas:
                        detail_desc = "、".join(f"{r['coord']}({r['formula']})" for r in risky_formulas)
                        warnings.append(
                            f"数量列 {qty_col.column_ref} 存在无条件汇总公式 {detail_desc}；"
                            "该模板仅适合同单位录入，混合计量单位提交将被系统拦截防误加。"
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
                max_rows=suggested_max_rows,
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

    # 根据占位符与表格生成候选规格（通用双语映射 + 唯一去重 field_key）
    suggested_headers: list[HeaderFieldSpec] = []
    used_header_keys: set[str] = set()
    for idx, ph in enumerate(placeholders, start=1):
        # 推断该占位符的建议中文名、数据类型与语义角色
        suggested_label, ftype, srole = _suggest_placeholder_meta(ph)
        # 仅保留字母数字下划线作为候选键；纯中文清洗后为空或重复时回退为 ph_{idx}
        raw_key = re.sub(r"[^A-Za-z0-9_]", "_", ph).strip("_").lower()
        if not raw_key or not re.search(r"[a-z0-9]", raw_key) or raw_key in used_header_keys:
            cand_key = f"ph_{idx}"
            while cand_key in used_header_keys:
                cand_key = f"{cand_key}_dup"
        else:
            cand_key = raw_key
        used_header_keys.add(cand_key)
        # 别名去重保留中文建议名与原始占位符名
        alias_list = [suggested_label] if suggested_label == ph else [suggested_label, ph]
        suggested_headers.append(
            HeaderFieldSpec(
                field_key=cand_key,
                label=suggested_label,
                aliases=alias_list,
                field_type=ftype,  # type: ignore[arg-type]
                required=False,
                semantic_role=srole,  # type: ignore[arg-type]
                target_ref=ph,
            )
        )
    # 规范化表头单值角色（确保最多一个 subject）
    _normalize_header_roles(suggested_headers)

    suggested_cols: list[DetailColumnSpec] = []
    sample_row_idx: int | None = None
    if word_tables and word_tables[0]["preview_rows"]:
        first_row = word_tables[0]["preview_rows"][0]
        for c_idx, title in enumerate(first_row):
            if not title or title in ("序号",):
                continue
            ftype, srole = _infer_semantic_from_label(title, scope="detail")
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
        _normalize_detail_roles(suggested_cols)
        # 跳过明显为表尾合计/签字/备注的行，定位首个数据样例行
        for r_i in range(1, len(word_tables[0]["preview_rows"])):
            row_joined = " ".join(word_tables[0]["preview_rows"][r_i])
            if any(kw in row_joined for kw in _FOOTER_KEYWORDS):
                continue
            sample_row_idx = r_i
            break
        if sample_row_idx is None and word_tables[0]["row_count"] > 1:
            sample_row_idx = 1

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
                word_sample_row_index=sample_row_idx,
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

    try:
        if ext == ".xlsx":
            return _scan_xlsx(archived_path, orig_sha256)
        return _scan_docx(archived_path, orig_sha256)
    except Exception:
        # 扫描失败（如文件损坏或非合法 OOXML 包）时解除只读位并立即清理孤儿封存副本，绝不留垃圾文件
        try:
            os.chmod(archived_path, stat.S_IWRITE | stat.S_IREAD)
        except OSError:
            pass
        try:
            archived_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
