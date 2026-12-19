"""
FormAgent 旧 Excel 续记与重传冲突比对引擎。

模块定位：
    1. upload_and_preview()：
       - 只读封存旧 Excel 原件（计算 SHA-256 与 MD5，拷贝至 imports/ 并置只读）；
       - 扫描全部工作表，按选定工作表识别标题行、数据行、疑似末尾合计行（合计/总计/小计/total）、
         前导零文本编码（^0\\d+$）、缺价行与异常行；
       - 若与历史同一 (template_id, source_key, sheet_name) 重传：
         * 相同 file_sha256 直接标识重复批次；
         * 文件变化时，比对业务键、规范化字段值与多重集出现频次（Multiset Count）：
           - 匹配已有且未超出频次 -> 标记跳过（保留同值合法多行，重排不覆盖）；
           - 确定新增行（含新增的合法同值第 N 行） -> 标记 new_row；
           - 同业务键改值或归属不明 -> 标记 conflict_row / uncertain_row 交人工逐条裁决。
    2. commit_legacy_import()：
       - 登记 managed_sources（精确到 source_key + sheet_name）；
       - 写入 import_batches、committed 记录、明细、字段索引及修订历史（record_revisions）。

核心边界：
    - 绝不修改封存的旧 Excel 原件。
    - 来源不明时阻断自动叠加；缺单价/缺金额严格存 NULL 且 missing_price=1。

外部依赖：
    - collections / json / re / uuid / pathlib（Python 标准库）
    - openpyxl
    - formagent.db.repository
    - formagent.templates.scanner
"""

# ==================== 【块 1】标准库与内部模块导入 ====================
from __future__ import annotations

import json  # 序列化导入摘要与修订前后快照
import re  # 识别合计行关键词与前导零编码
import uuid  # 生成批次/来源/记录/修订唯一 ID
from collections import Counter  # 多重集频次比对（保护合法同值多行）
from pathlib import Path  # 路径处理
from typing import Any  # 通用字典类型标注

import openpyxl  # 只读解析旧 Excel 工作表

from formagent.db.repository import (  # 仓储与指纹/数值工具函数
    FormRepository,
    compute_row_fingerprint,
    utc_now_iso,
)
from formagent.schemas import LegacyCommitRequest, TemplateSpec  # 提交契约与模板规格
from formagent.templates.scanner import archive_readonly_file  # 只读封存原件

# 疑似末尾合计行关键词正则
_SUMMARY_ROW_RE = re.compile(r"^(合计|总计|小计|总合计|total|sum)\b", re.IGNORECASE)
# 前导零文本编码正则（如 00123）
_LEADING_ZERO_RE = re.compile(r"^0\d+$")


# ==================== 【块 2】单元格规范化与表头匹配辅助 ====================
def _normalize_excel_cell_value(cell: Any, field_type: str = "text") -> Any:
    """
    安全读取旧 Excel 单元格值，保护前导零编码不被转为数字。

    参数：
        cell: openpyxl 单元格对象。
        field_type: 目标字段类型。

    返回值：
        规范化后的值或 None。
    """
    val = cell.value
    if val is None:
        return None
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        if _LEADING_ZERO_RE.match(s) or field_type == "text":
            return s
    # 若数值列在文本格式下本身带前导零字符串，已在上面保住；普通数字按字段类型转换
    if field_type == "text":
        if isinstance(val, float) and val.is_integer():
            return str(int(val))
        return str(val).strip()
    if field_type == "date":
        return str(val).strip()[:10]
    if field_type in ("number", "integer"):
        try:
            num = float(str(val).replace(",", "").strip())
            return int(num) if field_type == "integer" else num
        except (ValueError, TypeError):
            return None
    return val


def _map_sheet_columns(header_cells: list[str], spec: TemplateSpec) -> dict[int, tuple[str, str, str]]:
    """
    将旧 Excel 标题行与模板字段（表头/明细列）按中文名或别名对齐。

    参数：
        header_cells: 旧表标题行文本列表。
        spec: 模板绑定规格。

    返回值：
        列下标（0 基）到 (field_key, field_type, scope) 的映射字典。
    """
    mapping: dict[int, tuple[str, str, str]] = {}
    # 汇总表头与明细列的候选匹配名
    candidates: list[tuple[str, list[str], str, str]] = []
    for hf in spec.header_fields:
        candidates.append((hf.field_key, [hf.label] + list(hf.aliases), hf.field_type, "header"))
    for col in spec.detail_table.columns:
        candidates.append((col.field_key, [col.label] + list(col.aliases), col.field_type, "detail"))

    for c_idx, raw_title in enumerate(header_cells):
        title = raw_title.strip()
        if not title:
            continue
        for fkey, names, ftype, scope in candidates:
            if any(title == nm.strip() or nm.strip() in title for nm in names if nm.strip()):
                mapping[c_idx] = (fkey, ftype, scope)
                break
    return mapping


# ==================== 【块 3】LegacyImporter 旧表续记核心类 ====================
class LegacyImporter:
    """
    旧 Excel 台账续记引擎。

    功能：
        提供预览核对（含重复/变更/冲突比对）与正式续记入库（含修订审计留痕）。
    """

    def __init__(self, repo: FormRepository, imports_dir: Path) -> None:
        """
        初始化旧表续记引擎。

        参数：
            repo: 核心仓储实例。
            imports_dir: 旧 Excel 原件只读封存目录。

        返回值：
            None。
        """
        self.repo = repo
        self.imports_dir = Path(imports_dir).resolve()

    def upload_and_preview(
        self,
        temp_file_path: Path,
        orig_filename: str,
        template_id: str,
        source_key: str,
        sheet_name: str | None = None,
    ) -> dict[str, Any]:
        """
        封存旧 Excel 原件、解析选定工作表并与系统已有记录做多重集冲突比对。

        参数：
            temp_file_path: 临时上传路径。
            orig_filename: 原始文件名。
            template_id: 目标台账模板 ID。
            source_key: 来源逻辑键（例如台账来源标识）。
            sheet_name: 要解析的工作表名称（为空时默认首个工作表）。

        返回值：
            结构化预览与冲突比对报告字典。
        """
        tpl_info = self.repo.get_template_version(template_id)
        if not tpl_info:
            raise ValueError(f"未找到模板：{template_id}")
        spec: TemplateSpec = tpl_info["spec"]

        ext = Path(orig_filename).suffix.lower()
        if ext != ".xlsx":
            raise ValueError(f"旧表续记仅支持标准 .xlsx 文件，当前为 {ext or '未知格式'}。")

        # 1. 只读封存原件并计算 SHA-256 / MD5
        archived_path, file_sha256, file_md5 = archive_readonly_file(temp_file_path, self.imports_dir, orig_filename)

        wb = openpyxl.load_workbook(archived_path, data_only=True)
        try:
            sheet_names = list(wb.sheetnames)
            if not sheet_names:
                raise ValueError("上传的 Excel 不包含任何工作表。")
            target_sheet = sheet_name if (sheet_name and sheet_name in sheet_names) else sheet_names[0]
            ws = wb[target_sheet]

            # 2. 扫描前 10 行寻找最匹配的标题行
            best_header_row = 1
            best_col_map: dict[int, tuple[str, str, str]] = {}
            for r_idx in range(1, min(ws.max_row or 1, 10) + 1):
                titles = [str(ws.cell(row=r_idx, column=c).value or "").strip() for c in range(1, (ws.max_column or 1) + 1)]
                cmap = _map_sheet_columns(titles, spec)
                if len(cmap) > len(best_col_map):
                    best_col_map = cmap
                    best_header_row = r_idx

            if not best_col_map:
                raise ValueError(f"在工作表「{target_sheet}」前 10 行未匹配到与模板字段对应的列标题。")

            # 3. 逐行解析数据行，区分有效行、疑似合计行、缺价行与异常行
            parsed_rows: list[dict[str, Any]] = []
            summary_rows_skipped: list[dict[str, Any]] = []
            anomaly_rows: list[dict[str, Any]] = []

            # 按语义角色索引明细列与表头业务键，确保单据编号在表头或明细时都能正确提取
            role_map = {c.semantic_role: c.field_key for c in spec.detail_table.columns if c.semantic_role != "none"}
            hdr_biz_key = next((hf.field_key for hf in spec.header_fields if hf.semantic_role == "business_key"), "")
            for r_idx in range(best_header_row + 1, (ws.max_row or best_header_row) + 1):
                raw_row_cells = [ws.cell(row=r_idx, column=c) for c in range(1, (ws.max_column or 1) + 1)]
                non_empty_texts = [str(c.value).strip() for c in raw_row_cells if c.value is not None and str(c.value).strip()]
                # 跳过纯空白行，避免把表格末尾空行误判为异常记录
                if not non_empty_texts:
                    continue

                # 跳过疑似末尾合计/小计行（如“合计”“Total”），防止导入后金额汇总翻倍
                first_txt = non_empty_texts[0]
                if _SUMMARY_ROW_RE.match(first_txt):
                    summary_rows_skipped.append({"source_row_no": r_idx, "first_cell": first_txt, "reason": "疑似合计行，已自动排除不入库"})
                    continue

                header_part: dict[str, Any] = {}
                detail_part: dict[str, Any] = {}
                for c_idx, (fkey, ftype, scope) in best_col_map.items():
                    if c_idx >= len(raw_row_cells):
                        continue
                    val = _normalize_excel_cell_value(raw_row_cells[c_idx], ftype)
                    if val is not None:
                        if scope == "header":
                            header_part[fkey] = val
                        else:
                            detail_part[fkey] = val

                if not detail_part and not header_part:
                    anomaly_rows.append({"source_row_no": r_idx, "reason": "未提取到有效字段"})
                    continue

                # 计算行内容指纹（包含表头归属字段+明细字段）与缺价标志
                combined_for_fp = {**header_part, **detail_part}
                fp = compute_row_fingerprint(combined_for_fp)
                # 优先取明细列 business_key，为空时再按表头 business_key 字段兜底
                det_bkey = detail_part.get(role_map.get("business_key", "")) if role_map.get("business_key") else None
                biz_key = det_bkey if det_bkey is not None else (header_part.get(hdr_biz_key) if hdr_biz_key else None)
                # 标记缺单价且缺显式金额的行，预览阶段高亮提示、入库时保持 NULL 不计 0
                missing_price = False
                if ("unit_price" in role_map or "amount" in role_map):
                    if detail_part.get(role_map.get("unit_price", "")) is None and detail_part.get(role_map.get("amount", "")) is None:
                        missing_price = True

                parsed_rows.append(
                    {
                        "preview_row_id": f"prow_{r_idx}",
                        "source_row_no": r_idx,
                        "business_key": str(biz_key).strip() if biz_key is not None else None,
                        "row_fingerprint": fp,
                        "header": header_part,
                        "detail": detail_part,
                        "missing_price": missing_price,
                    }
                )
        finally:
            wb.close()

        # 4. 查询数据库既有批次与已存行指纹多重集，执行重传增量与冲突比对
        with self.repo.db.read_connection() as conn:
            src_row = conn.execute(
                "SELECT source_id FROM managed_sources WHERE source_key = ? AND sheet_name = ?",
                (source_key, target_sheet),
            ).fetchone()

            existing_batch = None
            if src_row:
                existing_batch = conn.execute(
                    """
                    SELECT batch_id, created_at, imported_rows
                    FROM import_batches
                    WHERE template_id = ? AND source_id = ? AND file_sha256 = ?
                    """,
                    (template_id, src_row["source_id"], file_sha256),
                ).fetchone()

            # 严格按当前工作表 (template_id + source_sheet) 过滤既有 committed 行，绝不串表
            existing_items = conn.execute(
                """
                SELECT li.row_fingerprint, li.business_key, li.record_id, li.row_json, r.header_json
                FROM form_line_items li
                JOIN form_records r ON r.record_id = li.record_id
                WHERE r.template_id = ? AND r.status = 'committed'
                  AND r.deleted_at IS NULL
                  AND r.source_sheet = ?
                """,
                (template_id, target_sheet),
            ).fetchall()

        if existing_batch:
            return {
                "is_exact_duplicate_batch": True,
                "existing_batch_id": existing_batch["batch_id"],
                "message": f"检测到同一台账来源工作表「{target_sheet}」的完全相同文件（SHA-256 一致），已直接返回原批次，不会重复入库。",
                "archive_path": str(archived_path),
                "orig_filename": orig_filename,
                "file_sha256": file_sha256,
                "file_md5": file_md5,
                "sheet_names": sheet_names,
                "selected_sheet": target_sheet,
                "rows": [],
                "summary_rows_skipped": summary_rows_skipped,
                "anomaly_rows": anomaly_rows,
            }

        # 构建已有记录指纹计数池（Multiset）与业务键索引
        fp_pool: Counter[str] = Counter()
        biz_key_map: dict[str, list[dict[str, Any]]] = {}
        for it in existing_items:
            fp_pool[it["row_fingerprint"]] += 1
            if it["business_key"]:
                biz_key_map.setdefault(str(it["business_key"]).strip(), []).append(
                    {
                        "record_id": it["record_id"],
                        "row_fingerprint": it["row_fingerprint"],
                        "row_json": json.loads(it["row_json"] or "{}"),
                        "header_json": json.loads(it["header_json"] or "{}"),
                    }
                )

        # 逐行比对分类：existing_match（跳过） / new_row（可确认新增） / conflict_row（业务键同但值变）
        classified_rows: list[dict[str, Any]] = []
        matched_count = 0
        new_count = 0
        conflict_count = 0

        for pr in parsed_rows:
            fp = pr["row_fingerprint"]
            bkey = pr["business_key"]
            if fp_pool[fp] > 0:
                # 消耗一次既有指纹配额（既防止重排误判，又允许同值第 N+1 行被识别为新行）
                fp_pool[fp] -= 1
                pr["diff_status"] = "existing_match"
                pr["diff_note"] = "与系统已有记录完全一致，自动跳过"
                matched_count += 1
            elif bkey and bkey in biz_key_map:
                # 同业务键但内容指纹不同 -> 冲突，必须交人工裁决（绝不自动覆写）
                target_rec = biz_key_map[bkey][0]
                pr["diff_status"] = "conflict_row"
                pr["conflict_target_record_id"] = target_rec["record_id"]
                pr["conflict_existing_snapshot"] = {
                    "header": target_rec["header_json"],
                    "detail": target_rec["row_json"],
                }
                pr["diff_note"] = f"业务键「{bkey}」已存在但字段值发生变化，请选择保留原值、修订覆写或作为新行导入"
                conflict_count += 1
            else:
                pr["diff_status"] = "new_row"
                pr["diff_note"] = "确认新增行"
                new_count += 1
            classified_rows.append(pr)

        return {
            "is_exact_duplicate_batch": False,
            "archive_path": str(archived_path),
            "orig_filename": orig_filename,
            "file_sha256": file_sha256,
            "file_md5": file_md5,
            "sheet_names": sheet_names,
            "selected_sheet": target_sheet,
            "total_parsed": len(parsed_rows),
            "matched_count": matched_count,
            "new_count": new_count,
            "conflict_count": conflict_count,
            "rows": classified_rows,
            "summary_rows_skipped": summary_rows_skipped,
            "anomaly_rows": anomaly_rows,
            "notice": "已保护前导零编码并自动排除疑似合计行；请核对新增行与冲突行后再确认入库。",
        }

    def commit_legacy_import(self, req: LegacyCommitRequest) -> dict[str, Any]:
        """
        确认旧 Excel 预览结果并正式写入 SQLite（登记托管来源、批次、新增行与冲突修订）。

        参数：
            req: LegacyCommitRequest 确认入库请求。

        返回值：
            包含 batch_id、imported_rows、overwritten_rows、skipped_rows 的汇总字典。
        """
        tpl_info = self.repo.get_template_version(req.template_id)
        if not tpl_info:
            raise ValueError(f"未找到模板：{req.template_id}")
        spec: TemplateSpec = tpl_info["spec"]
        version_id = tpl_info["version_id"]

        # 重新从只读封存原件按选定工作表解析，并显式校验路径位于 imports_dir 内防穿越
        archived_path = Path(req.archive_path).resolve()
        try:
            archived_path.relative_to(self.imports_dir)
        except ValueError as exc:
            raise ValueError("非法的原件归档路径，禁止越权访问。") from exc
        if not archived_path.exists():
            raise ValueError("封存的原文件不存在，请重新上传预览。")

        wb = openpyxl.load_workbook(archived_path, data_only=True)
        try:
            if req.sheet_name not in wb.sheetnames:
                raise ValueError(f"工作表「{req.sheet_name}」不存在。")
            ws = wb[req.sheet_name]
            best_header_row = 1
            best_col_map: dict[int, tuple[str, str, str]] = {}
            for r_idx in range(1, min(ws.max_row or 1, 10) + 1):
                titles = [str(ws.cell(row=r_idx, column=c).value or "").strip() for c in range(1, (ws.max_column or 1) + 1)]
                cmap = _map_sheet_columns(titles, spec)
                if len(cmap) > len(best_col_map):
                    best_col_map = cmap
                    best_header_row = r_idx

            row_lookup: dict[str, dict[str, Any]] = {}
            for r_idx in range(best_header_row + 1, (ws.max_row or best_header_row) + 1):
                raw_cells = [ws.cell(row=r_idx, column=c) for c in range(1, (ws.max_column or 1) + 1)]
                non_empty = [str(c.value).strip() for c in raw_cells if c.value is not None and str(c.value).strip()]
                if not non_empty or _SUMMARY_ROW_RE.match(non_empty[0]):
                    continue
                hdr: dict[str, Any] = {}
                det: dict[str, Any] = {}
                for c_idx, (fkey, ftype, scope) in best_col_map.items():
                    if c_idx < len(raw_cells):
                        val = _normalize_excel_cell_value(raw_cells[c_idx], ftype)
                        if val is not None:
                            if scope == "header":
                                hdr[fkey] = val
                            else:
                                det[fkey] = val
                if hdr or det:
                    row_lookup[f"prow_{r_idx}"] = {"source_row_no": r_idx, "header": hdr, "detail": det}
        finally:
            wb.close()

        now = utc_now_iso()
        selected_new_set = set(req.selected_new_row_ids)
        decision_map = {d.preview_row_id: d for d in req.conflict_decisions}

        with self.repo.db.write_transaction() as conn:
            # 1. 登记或校验托管来源（精确到 source_key + sheet_name）
            src_row = conn.execute(
                "SELECT * FROM managed_sources WHERE source_key = ? AND sheet_name = ?",
                (req.source_key, req.sheet_name),
            ).fetchone()
            if src_row:
                if src_row["template_id"] != req.template_id:
                    raise ValueError("该来源工作表已托管给其他台账模板，禁止重复混入。")
                source_id = src_row["source_id"]
                conn.execute(
                    "UPDATE managed_sources SET file_sha256 = ?, file_md5 = ?, orig_filename = ? WHERE source_id = ?",
                    (req.file_sha256, req.file_md5, req.orig_filename, source_id),
                )
            else:
                source_id = f"src_{uuid.uuid4().hex[:12]}"
                conn.execute(
                    """
                    INSERT INTO managed_sources (
                        source_id, template_id, source_key, sheet_name, orig_filename,
                        file_sha256, file_md5, status, registered_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?)
                    """,
                    (
                        source_id,
                        req.template_id,
                        req.source_key,
                        req.sheet_name,
                        req.orig_filename,
                        req.file_sha256,
                        req.file_md5,
                        now,
                    ),
                )

            # 2. 若完全相同的 file_sha256 已导入过，直接幂等返回原批次
            dup_batch = conn.execute(
                """
                SELECT * FROM import_batches
                WHERE template_id = ? AND source_id = ? AND file_sha256 = ?
                """,
                (req.template_id, source_id, req.file_sha256),
            ).fetchone()
            if dup_batch:
                return {
                    "batch_id": dup_batch["batch_id"],
                    "replayed": True,
                    "imported_rows": int(dup_batch["imported_rows"]),
                    "overwritten_rows": 0,
                    "skipped_rows": int(dup_batch["skipped_rows"]),
                    "message": "同一文件指纹已存在导入批次，未重复写入记录。",
                }

            batch_id = f"bat_{uuid.uuid4().hex[:12]}"
            conn.execute(
                """
                INSERT INTO import_batches (
                    batch_id, template_id, version_id, source_id, orig_archive_path,
                    file_sha256, file_md5, total_rows, imported_rows, skipped_rows,
                    conflict_rows, summary_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, '{}', ?)
                """,
                (
                    batch_id,
                    req.template_id,
                    version_id,
                    source_id,
                    str(archived_path),
                    req.file_sha256,
                    req.file_md5,
                    len(row_lookup),
                    now,
                ),
            )

            # 按当前模板维度查询最大流水号，避免跨模板串号
            seq_row = conn.execute(
                "SELECT COALESCE(MAX(seq_no), 0) AS max_seq FROM form_records WHERE template_id = ?",
                (req.template_id,),
            ).fetchone()
            next_seq = int(seq_row["max_seq"]) + 1

            imported_cnt = 0
            overwritten_cnt = 0
            skipped_cnt = 0

            # 3. 写入人工确认的新增行（以及选择 insert_new 的冲突行）
            insert_ids = list(selected_new_set)
            for pid, dec in decision_map.items():
                if dec.decision == "insert_new" and pid not in selected_new_set:
                    insert_ids.append(pid)

            for pid in insert_ids:
                row_obj = row_lookup.get(pid)
                if not row_obj:
                    continue
                rec_id = f"rec_{uuid.uuid4().hex[:12]}"
                idem_key = f"legacy:{batch_id}:{row_obj['source_row_no']}"
                hdr = row_obj["header"]
                det = row_obj["detail"]

                rec_date = None
                subj = None
                for hf in spec.header_fields:
                    if hf.semantic_role == "date" and hdr.get(hf.field_key):
                        rec_date = str(hdr[hf.field_key])[:10]
                    if hf.semantic_role == "subject" and hdr.get(hf.field_key):
                        subj = str(hdr[hf.field_key])

                conn.execute(
                    """
                    INSERT INTO form_records (
                        record_id, seq_no, idempotency_key, template_id, version_id,
                        status, source_type, import_batch_id, source_sheet, source_row_no,
                        record_date, primary_subject, header_json, computed_total_amount,
                        missing_price_count, generated_file_path, extractor_mode,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 'committed', 'legacy_import', ?, ?, ?, ?, ?, ?, NULL, 0, ?, 'legacy_import', ?, ?)
                    """,
                    (
                        rec_id,
                        next_seq,
                        idem_key,
                        req.template_id,
                        version_id,
                        batch_id,
                        req.sheet_name,
                        row_obj["source_row_no"],
                        rec_date,
                        subj,
                        json.dumps(hdr, ensure_ascii=False),
                        str(archived_path),
                        now,
                        now,
                    ),
                )
                comp_total, miss_cnt = self.repo._insert_items_and_field_values(
                    conn,
                    rec_id,
                    spec,
                    hdr,
                    [det] if det else [],
                    source_row_nos=[row_obj["source_row_no"]],
                )
                conn.execute(
                    "UPDATE form_records SET computed_total_amount = ?, missing_price_count = ? WHERE record_id = ?",
                    (comp_total, miss_cnt, rec_id),
                )
                next_seq += 1
                imported_cnt += 1

            # 4. 处理人工裁决为「修订覆写（overwrite）」的冲突行：不增行，保留前后值/时间/原因
            for pid, dec in decision_map.items():
                if dec.decision != "overwrite" or not dec.target_record_id:
                    if dec.decision in ("keep_existing", "skip"):
                        skipped_cnt += 1
                    continue
                row_obj = row_lookup.get(pid)
                if not row_obj:
                    continue
                target_rec = conn.execute(
                    "SELECT * FROM form_records WHERE record_id = ?",
                    (dec.target_record_id,),
                ).fetchone()
                if not target_rec:
                    continue
                if target_rec["deleted_at"]:
                    # 已软删除单据禁止被旧表冲突修订静默覆写，须先在回收站恢复
                    raise ValueError(f"目标单据 {dec.target_record_id} 已删除，请先恢复后再执行冲突修订。")
                old_items = conn.execute(
                    "SELECT row_json FROM form_line_items WHERE record_id = ?",
                    (dec.target_record_id,),
                ).fetchall()
                before_snapshot = {
                    "header": json.loads(target_rec["header_json"] or "{}"),
                    "items": [json.loads(x["row_json"] or "{}") for x in old_items],
                }
                after_snapshot = {"header": row_obj["header"], "items": [row_obj["detail"]]}

                # 清理旧明细与字段索引并重新写入新值
                conn.execute("DELETE FROM form_line_items WHERE record_id = ?", (dec.target_record_id,))
                conn.execute("DELETE FROM record_field_values WHERE record_id = ?", (dec.target_record_id,))
                comp_total, miss_cnt = self.repo._insert_items_and_field_values(
                    conn,
                    dec.target_record_id,
                    spec,
                    row_obj["header"],
                    [row_obj["detail"]],
                    source_row_nos=[row_obj["source_row_no"]],
                )
                # 同步从新表头提取 record_date 与 primary_subject，确保筛选与列表不读到旧值
                new_rec_date = target_rec["record_date"]
                new_subj = target_rec["primary_subject"]
                for hf in spec.header_fields:
                    if hf.semantic_role == "date" and row_obj["header"].get(hf.field_key) is not None:
                        new_rec_date = str(row_obj["header"][hf.field_key]).strip()[:10]
                    if hf.semantic_role == "subject" and row_obj["header"].get(hf.field_key) is not None:
                        new_subj = str(row_obj["header"][hf.field_key]).strip()
                conn.execute(
                    """
                    UPDATE form_records
                    SET source_type = 'manual_revision', record_date = ?, primary_subject = ?,
                        header_json = ?, computed_total_amount = ?, missing_price_count = ?, updated_at = ?
                    WHERE record_id = ?
                    """,
                    (
                        new_rec_date,
                        new_subj,
                        json.dumps(row_obj["header"], ensure_ascii=False),
                        comp_total,
                        miss_cnt,
                        now,
                        dec.target_record_id,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO record_revisions (
                        revision_id, record_id, action, before_json, after_json, reason, actor, created_at
                    ) VALUES (?, ?, 'conflict_overwrite', ?, ?, ?, 'local_user', ?)
                    """,
                    (
                        f"rev_{uuid.uuid4().hex[:12]}",
                        dec.target_record_id,
                        json.dumps(before_snapshot, ensure_ascii=False),
                        json.dumps(after_snapshot, ensure_ascii=False),
                        dec.reason or "旧表重传人工裁决修订覆写",
                        now,
                    ),
                )
                overwritten_cnt += 1

            # 5. 回填批次统计与审计日志
            conn.execute(
                """
                UPDATE import_batches
                SET imported_rows = ?, skipped_rows = ?, conflict_rows = ?, summary_json = ?
                WHERE batch_id = ?
                """,
                (
                    imported_cnt,
                    skipped_cnt,
                    len(decision_map),
                    json.dumps(
                        {
                            "imported_rows": imported_cnt,
                            "overwritten_rows": overwritten_cnt,
                            "skipped_rows": skipped_cnt,
                        },
                        ensure_ascii=False,
                    ),
                    batch_id,
                ),
            )
            self.repo._log_audit(
                conn,
                "legacy_import_committed",
                batch_id,
                {
                    "template_id": req.template_id,
                    "source_key": req.source_key,
                    "sheet_name": req.sheet_name,
                    "imported_rows": imported_cnt,
                    "overwritten_rows": overwritten_cnt,
                },
            )

        self.repo.db.bump_cache_epoch()
        return {
            "batch_id": batch_id,
            "replayed": False,
            "imported_rows": imported_cnt,
            "overwritten_rows": overwritten_cnt,
            "skipped_rows": skipped_cnt,
            "message": f"续记完成：新增 {imported_cnt} 条，修订覆写 {overwritten_cnt} 条，跳过 {skipped_cnt} 条。",
        }
