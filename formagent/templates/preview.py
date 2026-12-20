"""
FormAgent 模板真实版式预览与可辨识缩略图生成模块。

模块定位：
    1. Excel (.xlsx)：只读读取工作表前 40 行 × 20 列，真实保留合并单元格 rowspan / colspan、
       边框、粗体、底色、对齐方式与公式标识，并在传入 TemplateSpec 时把表头绑定格与
       明细列标签标注到元数据上；同时产出 12 行 × 8 列轻量缩略图结构；
    2. Word (.docx)：严格按 doc.element.body 真实 XML 子节点顺序遍历 <w:p> 与 <w:tbl>，
       保留标题、正文、{{占位符}} 胶囊及表格交错顺序（正确解析横向合并 colspan）；
       同时产出标题 + 占位符摘要 + 表格骨架轻量缩略图结构；
    3. 进程内缓存：按 (file_path, sha256, spec_compat_key) 轻量缓存，避免打开模板库反复解析磁盘；
    4. 容错降级：当历史或迁移旧模板原件缺失或损坏时，不抛 500，而是回退为基于 spec 的结构兜底预览。

核心边界：
    - 全程只读打开原件，绝不保存或修改模板文件。
    - 单元格与段落文本统一输出纯文本，由前端通过 escapeHtml 安全渲染。
"""

# ==================== 【块 1】标准库与文档库导入 ====================
from __future__ import annotations

import hashlib  # 计算轻量规格签名作为缓存键组成部分
import json  # 序列化规格签名
import re  # 提取 Word 占位符与解析 Excel 列字母
import threading  # 保护进程内预览缓存并发安全
from pathlib import Path  # 路径存在性判定
from typing import Any  # 通用类型标注

import openpyxl  # 只读解析 .xlsx 合并区域与单元格样式
from openpyxl.utils import column_index_from_string, get_column_letter  # 列字母与序号互转
from docx import Document  # 读取 .docx XML 正文顺序
from docx.table import Table  # 包装 <w:tbl> 节点
from docx.text.paragraph import Paragraph  # 包装 <w:p> 节点

from formagent.schemas import TemplateSpec  # 模板绑定规格契约

# 完整预览 Excel 网格窗口上限（行 × 列）
_PREVIEW_MAX_ROWS = 40
_PREVIEW_MAX_COLS = 20
# 缩略图 Excel 迷你网格窗口上限（行 × 列）
_THUMB_MAX_ROWS = 12
_THUMB_MAX_COLS = 8
# 完整预览 Word 表格单表最多展示行数
_WORD_TABLE_MAX_ROWS = 15
# Word 占位符匹配正则
_PLACEHOLDER_RE = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")
# Excel 单元格坐标拆解正则（如 B2 -> ("B", 2)）
_CELL_COORD_RE = re.compile(r"^\$?([A-Za-z]+)\$?(\d+)$")
# 进程内预览缓存最大条目数，防止长期运行内存无限增长
_CACHE_MAX_ITEMS = 128

_cache_lock = threading.Lock()
_preview_cache: dict[tuple[str, str, str], dict[str, Any]] = {}


# ==================== 【块 2】规格签名与样式提取辅助 ====================
def _spec_cache_sig(spec: TemplateSpec | None) -> str:
    """计算影响标注结果与缩略图的轻量规格签名（用于缓存键隔离）。"""
    if spec is None:
        return "no_spec"
    raw = json.dumps(
        {
            "ft": spec.file_type,
            "lm": spec.ledger_mode,
            "sn": spec.detail_table.sheet_name,
            "h": [(f.label, f.sheet_name, f.target_ref, f.semantic_role) for f in spec.header_fields],
            "dt": {
                "en": spec.detail_table.enabled,
                "sr": spec.detail_table.start_row,
                "wi": spec.detail_table.word_table_index,
                "wsr": spec.detail_table.word_sample_row_index,
                "c": [(c.label, c.column_ref, c.semantic_role) for c in spec.detail_table.columns],
            },
        },
        ensure_ascii=False,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _cell_has_border(cell: Any) -> bool:
    """判断 Excel 单元格任意一边是否设置了可见边框。"""
    b = getattr(cell, "border", None)
    if not b:
        return False
    return any(
        getattr(getattr(b, side, None), "style", None) is not None
        for side in ("left", "right", "top", "bottom")
    )


def _cell_has_fill(cell: Any) -> bool:
    """判断 Excel 单元格是否配置了非纯白/非透明背景填充。"""
    fill = getattr(cell, "fill", None)
    if not fill:
        return False
    ftype = getattr(fill, "fill_type", None)
    if not ftype or ftype == "none":
        return False
    fg = getattr(getattr(fill, "fgColor", None), "rgb", None)
    if isinstance(fg, str) and fg.upper() in ("00000000", "FFFFFFFF", "FFFFFF"):
        return False
    return True


def _cell_align_h(cell: Any) -> str:
    """读取 Excel 单元格水平对齐方式（left / center / right / ''）。"""
    al = getattr(cell, "alignment", None)
    h = str(getattr(al, "horizontal", "") or "").lower()
    if h in ("left", "center", "right"):
        return h
    return ""


def _format_cell_display(val: Any) -> str:
    """将 Excel 单元格值安全转为预览字符串，保留公式文本。"""
    if val is None:
        return ""
    if isinstance(val, float) and val.is_integer():
        return str(int(val))
    return str(val)


def _build_binding_maps(spec: TemplateSpec | None, sheet_name: str, is_first_sheet: bool) -> tuple[dict[tuple[int, int], str], dict[int, str], int | None]:
    """
    从 TemplateSpec 提取某工作表的表头绑定格坐标、明细列索引与明细起始行。

    返回值：
        (header_coord_map, detail_col_map, detail_start_row)。
    """
    header_map: dict[tuple[int, int], str] = {}
    detail_col_map: dict[int, str] = {}
    detail_start_row: int | None = None
    if spec is None:
        return header_map, detail_col_map, detail_start_row

    # 表头字段按各自 hf.sheet_name（未指定时回落到 detail_table.sheet_name 或首个工作表）叠加绑定标签
    default_sheet = (spec.detail_table.sheet_name or "").strip()
    for hf in spec.header_fields:
        hf_sheet = (hf.sheet_name or default_sheet).strip()
        hf_applies = (hf_sheet == sheet_name) if hf_sheet else is_first_sheet
        if not hf_applies:
            continue
        m = _CELL_COORD_RE.match(str(hf.target_ref or "").strip())
        if not m:
            continue
        col_i = column_index_from_string(m.group(1).upper())
        row_i = int(m.group(2))
        header_map[(row_i, col_i)] = f"header:{hf.label}"

    # 明细列仅在 detail_table.sheet_name 匹配（或未指定时落在首个工作表）上叠加标签
    dt_applies = (default_sheet == sheet_name) if default_sheet else is_first_sheet
    if spec.detail_table.enabled and dt_applies:
        detail_start_row = spec.detail_table.start_row
        for col in spec.detail_table.columns:
            ref = str(col.column_ref or "").strip().upper()
            if ref.isalpha():
                try:
                    detail_col_map[column_index_from_string(ref)] = f"detail:{col.label}"
                except ValueError:
                    continue
    return header_map, detail_col_map, detail_start_row


# ==================== 【块 3】Excel 真实合并布局预览与缩略图 ====================
def _build_sheet_grid(
    ws: Any,
    max_r: int,
    max_c: int,
    header_map: dict[tuple[int, int], str] | None = None,
    detail_col_map: dict[int, str] | None = None,
    detail_start_row: int | None = None,
    truncate_len: int | None = None,
) -> dict[str, Any]:
    """
    将单个工作表按真实合并关系转换为前端可直接渲染 <table> 的矩阵结构。

    合并格规则：
        左上角锚点格输出真实 rowspan / colspan；
        被合并覆盖格输出 hidden_by_merge=True，前端跳过渲染 <td> 以避免错位。
    """
    h_map = header_map or {}
    d_map = detail_col_map or {}

    actual_rows = min(max(ws.max_row or 1, 1), max_r)
    actual_cols = min(max(ws.max_column or 1, 1), max_c)

    # 先遍历 merged_cells.ranges 构建锚点跨度与被覆盖坐标集合
    merge_anchors: dict[tuple[int, int], tuple[int, int]] = {}
    merge_covered: set[tuple[int, int]] = set()
    for rng in ws.merged_cells.ranges:
        if rng.min_row > actual_rows or rng.min_col > actual_cols:
            continue
        end_r = min(rng.max_row, actual_rows)
        end_c = min(rng.max_col, actual_cols)
        rs = max(1, end_r - rng.min_row + 1)
        cs = max(1, end_c - rng.min_col + 1)
        merge_anchors[(rng.min_row, rng.min_col)] = (rs, cs)
        for rr in range(rng.min_row, end_r + 1):
            for cc in range(rng.min_col, end_c + 1):
                if (rr, cc) != (rng.min_row, rng.min_col):
                    merge_covered.add((rr, cc))

    # 读取列宽比例提示，帮助前端更贴近原表视觉宽度
    col_widths: list[float] = []
    for c_i in range(1, actual_cols + 1):
        letter = get_column_letter(c_i)
        dim = ws.column_dimensions.get(letter)
        w = getattr(dim, "width", None)
        col_widths.append(round(float(w), 1) if isinstance(w, (int, float)) and w > 0 else 11.0)

    # 若规格标明了明细起始行，则优先把明细列标签贴在其上一行（即列标题行）
    header_label_row = (detail_start_row - 1) if (detail_start_row and detail_start_row > 1) else None

    rows: list[list[dict[str, Any]]] = []
    for r_i in range(1, actual_rows + 1):
        row_cells: list[dict[str, Any]] = []
        for c_i in range(1, actual_cols + 1):
            if (r_i, c_i) in merge_covered:
                row_cells.append(
                    {
                        "coord": f"{get_column_letter(c_i)}{r_i}",
                        "hidden_by_merge": True,
                    }
                )
                continue

            cell = ws.cell(row=r_i, column=c_i)
            raw_val = _format_cell_display(cell.value)
            is_formula = isinstance(cell.value, str) and cell.value.startswith("=")
            if truncate_len is not None and len(raw_val) > truncate_len:
                display_val = raw_val[:truncate_len] + "…"
            else:
                display_val = raw_val

            rs, cs = merge_anchors.get((r_i, c_i), (1, 1))
            binding_tag: str | None = h_map.get((r_i, c_i))
            if binding_tag is None and c_i in d_map and r_i == header_label_row:
                binding_tag = d_map[c_i]

            is_bold = bool(getattr(getattr(cell, "font", None), "bold", False))
            row_cells.append(
                {
                    "coord": f"{get_column_letter(c_i)}{r_i}",
                    "value": display_val,
                    "is_formula": is_formula,
                    "is_bold": is_bold,
                    "has_border": _cell_has_border(cell),
                    "has_fill": _cell_has_fill(cell),
                    "align_h": _cell_align_h(cell),
                    "rowspan": rs,
                    "colspan": cs,
                    "hidden_by_merge": False,
                    "binding_tag": binding_tag,
                }
            )
        rows.append(row_cells)

    return {
        "name": ws.title,
        "total_rows": int(ws.max_row or 0),
        "total_cols": int(ws.max_column or 0),
        "preview_rows": actual_rows,
        "preview_cols": actual_cols,
        "col_letters": [get_column_letter(i) for i in range(1, actual_cols + 1)],
        "col_widths": col_widths,
        "merged_count": len(ws.merged_cells.ranges),
        "rows": rows,
    }


def build_xlsx_layout_preview(file_path: Path, spec: TemplateSpec | None = None) -> dict[str, Any]:
    """
    只读解析 Excel 模板，返回多工作表真实合并布局预览与轻量缩略图结构。

    参数：
        file_path: .xlsx 原件路径（仅只读打开，绝不写盘）。
        spec: 可选模板绑定规格，用于在单元格上叠加表头/明细绑定标记。

    返回值：
        含 file_type="xlsx"、sheets、thumbnail 的字典。
    """
    wb = openpyxl.load_workbook(file_path, data_only=False)
    try:
        sheets: list[dict[str, Any]] = []
        thumb_ws = None
        preferred_sheet = (spec.detail_table.sheet_name or "").strip() if spec else ""
        for idx, ws in enumerate(wb.worksheets):
            is_first = idx == 0
            if (preferred_sheet and ws.title == preferred_sheet) or (not preferred_sheet and is_first):
                thumb_ws = ws
            h_map, d_map, d_start = _build_binding_maps(spec, ws.title, is_first)
            sheets.append(
                _build_sheet_grid(
                    ws,
                    max_r=_PREVIEW_MAX_ROWS,
                    max_c=_PREVIEW_MAX_COLS,
                    header_map=h_map,
                    detail_col_map=d_map,
                    detail_start_row=d_start,
                    truncate_len=None,
                )
            )
        if thumb_ws is None and wb.worksheets:
            thumb_ws = wb.worksheets[0]

        thumb_grid = (
            _build_sheet_grid(
                thumb_ws,
                max_r=_THUMB_MAX_ROWS,
                max_c=_THUMB_MAX_COLS,
                truncate_len=14,
            )
            if thumb_ws is not None
            else None
        )
        return {
            "file_type": "xlsx",
            "sheets": sheets,
            "sheet_count": len(sheets),
            "thumbnail": {
                "file_type": "xlsx",
                "sheet_name": thumb_grid["name"] if thumb_grid else "",
                "total_rows": thumb_grid["total_rows"] if thumb_grid else 0,
                "total_cols": thumb_grid["total_cols"] if thumb_grid else 0,
                "rows": thumb_grid["rows"] if thumb_grid else [],
                "col_widths": thumb_grid["col_widths"] if thumb_grid else [],
            },
        }
    finally:
        # 确保读取完毕立即释放文件句柄，防止 Windows 下出现文件占用锁
        wb.close()


# ==================== 【块 4】Word 真实段落与表格顺序预览与缩略图 ====================
def _extract_unique_row_cells(row: Any, is_header_row: bool, is_sample_row: bool) -> list[dict[str, Any]]:
    """
    按底层 XML _tc 节点去重读取 Word 表格单行单元格，准确计算横向 colspan。
    """
    cells_out: list[dict[str, Any]] = []
    seen_tc_ids: dict[int, int] = {}
    for cell in row.cells:
        tc_id = id(cell._tc)
        if tc_id in seen_tc_ids:
            # 同一横向合并区域共享底层 _tc 对象，累加前一逻辑单元格的 colspan
            prev_idx = seen_tc_ids[tc_id]
            cells_out[prev_idx]["colspan"] += 1
            continue
        text = (cell.text or "").strip()
        seen_tc_ids[tc_id] = len(cells_out)
        cells_out.append(
            {
                "text": text,
                "colspan": 1,
                "placeholders": _PLACEHOLDER_RE.findall(text),
                "is_header_row": is_header_row,
                "is_sample_row": is_sample_row,
            }
        )
    return cells_out


def build_docx_layout_preview(file_path: Path, spec: TemplateSpec | None = None) -> dict[str, Any]:
    """
    只读解析 Word (.docx) 模板，按 XML 正文真实顺序返回段落与表格交错预览及缩略图骨架。

    参数：
        file_path: .docx 原件路径。
        spec: 可选模板绑定规格，用于高亮明细表与样例行。

    返回值：
        含 file_type="docx"、blocks、placeholders_count、table_count、thumbnail 的字典。
    """
    doc = Document(str(file_path))
    blocks: list[dict[str, Any]] = []
    all_placeholders: list[str] = []
    table_index = 0
    spec_tbl_idx = spec.detail_table.word_table_index if (spec and spec.detail_table.enabled) else None
    spec_sample_row = spec.detail_table.word_sample_row_index if (spec and spec.detail_table.enabled) else None

    thumb_title = ""
    thumb_lines: list[dict[str, Any]] = []
    thumb_table: dict[str, Any] | None = None

    # 严格按 body XML 子节点物理顺序遍历，保持段落与表格真实交错位置
    for child in doc.element.body.iterchildren():
        tag = str(child.tag)
        if tag.endswith("}p"):
            para = Paragraph(child, doc)
            text = (para.text or "").strip()
            if not text:
                continue
            style_name = str(getattr(para.style, "name", "") or "")
            is_heading = style_name.lower().startswith("heading") or style_name.lower() == "title"
            align_val = para.alignment
            align_str = "left"
            if align_val is not None:
                align_name = str(align_val).lower()
                if "center" in align_name:
                    align_str = "center"
                elif "right" in align_name:
                    align_str = "right"
            phs = _PLACEHOLDER_RE.findall(text)
            for p_name in phs:
                if p_name not in all_placeholders:
                    all_placeholders.append(p_name)

            blocks.append(
                {
                    "kind": "paragraph",
                    "text": text,
                    "is_heading": is_heading,
                    "align": align_str,
                    "placeholders": phs,
                }
            )
            if not thumb_title and (is_heading or len(text) <= 36):
                thumb_title = text[:28]
            elif len(thumb_lines) < 4:
                thumb_lines.append({"text": text[:44], "placeholders": phs[:3]})

        elif tag.endswith("}tbl"):
            tbl = Table(child, doc)
            total_rows = len(tbl.rows)
            total_cols = len(tbl.columns)
            preview_rows: list[list[dict[str, Any]]] = []
            for r_i, row in enumerate(tbl.rows[:_WORD_TABLE_MAX_ROWS]):
                is_hdr = r_i == 0
                is_sample = (spec_tbl_idx == table_index and spec_sample_row == r_i)
                row_cells = _extract_unique_row_cells(row, is_hdr, is_sample)
                for rc in row_cells:
                    for p_name in rc["placeholders"]:
                        if p_name not in all_placeholders:
                            all_placeholders.append(p_name)
                preview_rows.append(row_cells)

            blocks.append(
                {
                    "kind": "table",
                    "table_index": table_index,
                    "row_count": total_rows,
                    "col_count": total_cols,
                    "is_bound_detail_table": (spec_tbl_idx == table_index),
                    "rows": preview_rows,
                }
            )
            if thumb_table is None and preview_rows:
                # 缩略图保留首行表头与后两行骨架（含表尾文字标识）
                hdr_texts = [c["text"][:8] or "列" for c in preview_rows[0][:6]]
                has_footer = total_rows >= 3 and any(
                    any(kw in c["text"] for kw in ("合计", "总计", "签字", "审批"))
                    for c in preview_rows[-1]
                )
                thumb_table = {
                    "headers": hdr_texts,
                    "row_count": total_rows,
                    "col_count": total_cols,
                    "has_footer": has_footer,
                }
            table_index += 1

    return {
        "file_type": "docx",
        "blocks": blocks,
        "placeholders_count": len(all_placeholders),
        "table_count": table_index,
        "thumbnail": {
            "file_type": "docx",
            "title": thumb_title or "Word 模板文档",
            "lines": thumb_lines,
            "placeholders_count": len(all_placeholders),
            "table": thumb_table,
        },
    }


# ==================== 【块 5】缺失/损坏旧模板兜底预览与缓存入口 ====================
def build_spec_fallback_preview(
    spec: TemplateSpec | None,
    file_type: str,
    warning: str,
) -> dict[str, Any]:
    """
    当历史或迁移模板的原件文件缺失或损坏时，基于 spec 构造结构兜底预览与缩略图，
    保证模板库列表与预览弹窗零 500 崩溃。
    """
    headers = [f.label for f in (spec.header_fields if spec else [])]
    cols = [c.label for c in (spec.detail_table.columns if (spec and spec.detail_table.enabled) else [])]
    if file_type == "docx":
        blocks: list[dict[str, Any]] = [
            {
                "kind": "paragraph",
                "text": "（原件文件当前不可读，以下为已保存字段结构视图）",
                "is_heading": False,
                "align": "left",
                "placeholders": [],
            }
        ]
        if headers:
            blocks.append(
                {
                    "kind": "paragraph",
                    "text": "表头字段：" + "  ".join(f"{{{{{h}}}}}" for h in headers),
                    "is_heading": False,
                    "align": "left",
                    "placeholders": headers,
                }
            )
        if cols:
            blocks.append(
                {
                    "kind": "table",
                    "table_index": 0,
                    "row_count": 1,
                    "col_count": len(cols),
                    "is_bound_detail_table": True,
                    "rows": [[{"text": c, "colspan": 1, "placeholders": [], "is_header_row": True, "is_sample_row": False} for c in cols]],
                }
            )
        return {
            "file_type": "docx",
            "fallback": True,
            "warning": warning,
            "blocks": blocks,
            "placeholders_count": len(headers),
            "table_count": 1 if cols else 0,
            "thumbnail": {
                "file_type": "docx",
                "fallback": True,
                "title": "原件不可读（结构视图）",
                "lines": [{"text": "、".join(headers[:4]) or "暂无表头字段", "placeholders": headers[:3]}],
                "placeholders_count": len(headers),
                "table": {"headers": cols[:6], "row_count": 1, "col_count": len(cols), "has_footer": False} if cols else None,
            },
        }

    # Excel 兜底预览：按表头 + 明细列生成简洁两段网格
    rows: list[list[dict[str, Any]]] = []
    max_c = max(len(cols), len(headers), 4)
    max_c = min(max_c, 8)
    title_row = [
        {
            "coord": "A1",
            "value": "原件不可读 · 已保存字段结构视图",
            "is_formula": False,
            "is_bold": True,
            "has_border": True,
            "has_fill": True,
            "align_h": "center",
            "rowspan": 1,
            "colspan": max_c,
            "hidden_by_merge": False,
            "binding_tag": None,
        }
    ] + [{"coord": f"{get_column_letter(i)}1", "hidden_by_merge": True} for i in range(2, max_c + 1)]
    rows.append(title_row)
    if headers:
        h_row: list[dict[str, Any]] = []
        for i in range(max_c):
            val = headers[i] if i < len(headers) else ""
            h_row.append(
                {
                    "coord": f"{get_column_letter(i + 1)}2",
                    "value": val,
                    "is_formula": False,
                    "is_bold": False,
                    "has_border": True,
                    "has_fill": False,
                    "align_h": "left",
                    "rowspan": 1,
                    "colspan": 1,
                    "hidden_by_merge": False,
                    "binding_tag": f"header:{val}" if val else None,
                }
            )
        rows.append(h_row)
    if cols:
        c_row: list[dict[str, Any]] = []
        for i in range(max_c):
            val = cols[i] if i < len(cols) else ""
            c_row.append(
                {
                    "coord": f"{get_column_letter(i + 1)}3",
                    "value": val,
                    "is_formula": False,
                    "is_bold": True,
                    "has_border": True,
                    "has_fill": True,
                    "align_h": "center",
                    "rowspan": 1,
                    "colspan": 1,
                    "hidden_by_merge": False,
                    "binding_tag": f"detail:{val}" if val else None,
                }
            )
        rows.append(c_row)

    return {
        "file_type": "xlsx",
        "fallback": True,
        "warning": warning,
        "sheet_count": 1,
        "sheets": [
            {
                "name": "结构视图",
                "total_rows": len(rows),
                "total_cols": max_c,
                "preview_rows": len(rows),
                "preview_cols": max_c,
                "col_letters": [get_column_letter(i) for i in range(1, max_c + 1)],
                "col_widths": [12.0] * max_c,
                "merged_count": 1,
                "rows": rows,
            }
        ],
        "thumbnail": {
            "file_type": "xlsx",
            "fallback": True,
            "sheet_name": "结构视图",
            "total_rows": len(rows),
            "total_cols": max_c,
            "rows": rows,
            "col_widths": [12.0] * max_c,
        },
    }


def get_cached_template_preview(
    file_path: str | Path | None,
    file_type: str,
    sha256: str | None,
    spec: TemplateSpec | None,
) -> tuple[dict[str, Any], bool, str | None]:
    """
    带进程内缓存地获取模板版式预览与缩略图（缺失原件或解析失败自动安全降级）。

    返回值：
        (layout_preview, file_readable, warning_message) 三元组。
    """
    ft = (file_type or "xlsx").lower()
    if not file_path:
        warn = "该模板尚未关联原件文件，当前仅展示已保存字段结构。"
        return build_spec_fallback_preview(spec, ft, warn), False, warn

    fp = Path(file_path)
    if not fp.exists() or not fp.is_file():
        warn = "原模板文件不存在或已移动，当前回退为已保存字段结构预览。"
        return build_spec_fallback_preview(spec, ft, warn), False, warn

    cache_key = (str(fp.resolve()), str(sha256 or ""), _spec_cache_sig(spec))
    with _cache_lock:
        cached = _preview_cache.get(cache_key)
        if cached is not None:
            return cached, True, None

    try:
        preview = build_xlsx_layout_preview(fp, spec) if ft == "xlsx" else build_docx_layout_preview(fp, spec)
    except Exception as exc:
        warn = f"原模板文件读取失败（{type(exc).__name__}），当前回退为已保存字段结构预览。"
        return build_spec_fallback_preview(spec, ft, warn), False, warn

    with _cache_lock:
        if len(_preview_cache) >= _CACHE_MAX_ITEMS:
            # 缓存满时淘汰最早插入的一条，保持有界内存占用
            oldest_key = next(iter(_preview_cache))
            _preview_cache.pop(oldest_key, None)
        _preview_cache[cache_key] = preview

    return preview, True, None
