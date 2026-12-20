"""
FormAgent 核心台账与模板版本仓储模块。

模块定位：
    封装 9 张 SQLite 核心表的全部读写操作，包括：
    1. 模板注册与不可变版本（template_versions）生成；
    2. 两阶段防撕裂入库（pending_render -> 事务外渲染回读校验 -> committed）；
    3. 进程重启后的未完成记录恢复与半截临时文件清理（recover_incomplete_records）；
    4. 自定义字段规范化索引（record_field_values）分列落库；
    5. 托管来源（managed_sources）、导入批次（import_batches）、修订历史（record_revisions）
       与审计日志（audit_logs）的持久化。

核心边界：
    1. 所有正式写操作均通过 DatabaseManager.write_transaction() 序列化执行。
    2. 每次提交或修订成功后，主动调用 db.bump_cache_epoch() 刷新读缓存版本号。
    3. 缺单价、缺金额严格落库为 NULL 并置 missing_price=1，绝不补 0。

外部依赖：
    - hashlib / json / os / uuid / datetime / pathlib（Python 标准库）
    - formagent.db.connection.DatabaseManager
    - formagent.schemas（TemplateSpec、DraftPayload 等数据契约）
"""

# ==================== 【块 1】标准库与内部契约导入 ====================
from __future__ import annotations

import hashlib  # 计算 schema 兼容性指纹与明细行指纹
import json  # 序列化 header_json、spec_json、row_json 等结构化字段
import os  # 原子文件替换前后的存在性检查
import sqlite3  # SQLite 连接类型标注
import uuid  # 生成全局唯一 record_id / version_id / batch_id / revision_id
from datetime import datetime, timezone  # 生成统一 ISO-8601 UTC 时间戳
from pathlib import Path  # 路径校验与 .tmp 临时文件清理
from typing import Any, Callable  # 回调函数类型标注（用于启动恢复时的文件回读校验）

from formagent.db.connection import DatabaseManager  # 数据库事务与只读连接管理器
from formagent.schemas import DraftPayload, TemplateSpec  # 核心 Pydantic 契约


# ==================== 【块 2】通用工具函数（时间、指纹与字段解析） ====================
def utc_now_iso() -> str:
    """
    生成标准 ISO-8601 格式的当前 UTC 时间字符串（精确到秒）。

    参数：
        无。

    返回值：
        例如 '2026-12-16T08:30:00Z' 的时间字符串。
    """
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def compute_schema_compatibility_key(spec: TemplateSpec) -> str:
    """
    计算模板版本的统计口径兼容性指纹。

    功能：
        将表头与明细列的 field_key、field_type、unit、semantic_role 规范化哈希。
        若同一模板前后版本的该指纹一致，说明查询聚合口径兼容；否则需在查询结果中分列版本差异。

    参数：
        spec: 模板绑定规格对象。

    返回值：
        16 位十六进制兼容性摘要字符串。
    """
    # 抽取影响统计口径的关键元信息，忽略坐标、样式等纯版式属性
    canonical = {
        "ledger_mode": spec.ledger_mode,
        "header": [
            {
                "field_key": f.field_key,
                "field_type": f.field_type,
                "unit": f.unit or "",
                "semantic_role": f.semantic_role,
            }
            for f in sorted(spec.header_fields, key=lambda x: x.field_key)
        ],
        "columns": [
            {
                "field_key": c.field_key,
                "field_type": c.field_type,
                "unit": c.unit or "",
                "semantic_role": c.semantic_role,
            }
            for c in sorted(spec.detail_table.columns, key=lambda x: x.field_key)
        ],
    }
    # 序列化为确定性 JSON 并计算 SHA-256 前 16 位
    raw = json.dumps(canonical, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def compute_row_fingerprint(row_dict: dict[str, Any]) -> str:
    """
    计算单条明细行的规范化内容指纹（用于旧 Excel 重传比对与同值多行计数）。

    参数：
        row_dict: 规范化后的明细行字典。

    返回值：
        32 位十六进制指纹字符串。
    """
    # 剔除临时性行号或内部标识，仅对业务字段值做规范化排序哈希
    normalized = {
        str(k): ("" if v is None else str(v).strip())
        for k, v in sorted(row_dict.items(), key=lambda item: str(item[0]))
        if not str(k).startswith("_")
    }
    raw = json.dumps(normalized, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def _coerce_float(val: Any) -> float | None:
    """
    安全将输入值转为浮点数；空值或不可解析时返回 None（绝不返回 0）。

    参数：
        val: 任意原始字段值。

    返回值：
        转换后的浮点数，或 None。
    """
    # 空值或布尔值直接返回 None，绝不强转为 0 污染金额统计
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val)
    # 兼容千分位逗号格式（如 "3,850.00"）
    text = str(val).strip().replace(",", "")
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        # 无法解析为合法数字时返回 None，由上层按缺价或异常提示处理
        return None


def _extract_typed_values(val: Any, field_type: str) -> tuple[str | None, float | None, str | None]:
    """
    将任意字段值拆分为 (value_text, value_num, value_date) 三列索引值。

    参数：
        val: 原始字段值。
        field_type: 字段声明的数据类型（text / number / integer / date）。

    返回值：
        (文本值, 数值, 标准日期字符串) 三元组。
    """
    if val is None:
        return (None, None, None)
    text = str(val).strip()
    if not text:
        return (None, None, None)
    if field_type in ("number", "integer"):
        # 数值型同时保留规范数字与原文本
        num = _coerce_float(val)
        return (text, num, None)
    if field_type == "date":
        # 日期型保留文本并尝试提取 YYYY-MM-DD 标准日期
        date_val = text[:10] if len(text) >= 10 and text[4] == "-" and text[7] == "-" else None
        return (text, None, date_val)
    # 文本型仅填 value_text
    return (text, None, None)


# ==================== 【块 2.5】模板规格单值语义角色唯一性校验 ====================
# 表头与明细中各自禁止重复绑定的单值语义角色及其中文名
_UNIQUE_HEADER_ROLES = {
    "subject": "核心对象",
    "date": "业务日期",
    "business_key": "业务编码",
}
_UNIQUE_DETAIL_ROLES = {
    "material_or_item": "品名/科目",
    "quantity": "数量",
    "unit": "单位",
    "unit_price": "单价",
    "amount": "金额",
    "business_key": "业务编码",
}


def validate_template_spec(spec: TemplateSpec) -> None:
    """
    校验模板绑定规格的单值语义角色唯一性，防止歧义角色入库。

    参数：
        spec: 待保存的模板绑定规格。

    返回值：
        None（发现重复单值角色时直接抛出 ValueError）。
    """
    # 校验表头单值角色唯一性
    hdr_role_map: dict[str, list[str]] = {}
    for hf in spec.header_fields:
        if hf.semantic_role in _UNIQUE_HEADER_ROLES:
            hdr_role_map.setdefault(hf.semantic_role, []).append(hf.label)
    for role, labels in hdr_role_map.items():
        if len(labels) > 1:
            role_cn = _UNIQUE_HEADER_ROLES[role]
            raise ValueError(
                f"表头语义角色冲突：「{role_cn}」被多个字段重复绑定（{'、'.join(labels)}），请仅保留一个。"
            )

    # 校验明细列单值角色唯一性
    if spec.detail_table.enabled:
        det_role_map: dict[str, list[str]] = {}
        for col in spec.detail_table.columns:
            if col.semantic_role in _UNIQUE_DETAIL_ROLES:
                det_role_map.setdefault(col.semantic_role, []).append(col.label)
        for role, labels in det_role_map.items():
            if len(labels) > 1:
                role_cn = _UNIQUE_DETAIL_ROLES[role]
                raise ValueError(
                    f"明细语义角色冲突：「{role_cn}」被多个列重复绑定（{'、'.join(labels)}），请仅保留一个。"
                )


# ==================== 【块 3】FormRepository 核心仓储类 ====================
class FormRepository:
    """
    FormAgent 核心台账仓储。

    功能：
        统一管理模板、版本、主单据、明细、字段索引、旧表导入批次、
        托管来源、修订历史与审计日志的数据库操作。
    """

    def __init__(self, db: DatabaseManager) -> None:
        """
        绑定 DatabaseManager 实例。

        参数：
            db: 已初始化的 DatabaseManager 实例。

        返回值：
            None。
        """
        self.db = db

    # ---------- 3.1 审计日志辅助 ----------
    def _log_audit(
        self,
        conn: sqlite3.Connection,
        event_type: str,
        target_id: str,
        detail: dict[str, Any],
    ) -> None:
        """
        在当前写事务内写入一条审计日志记录。

        参数：
            conn: 当前活跃的写事务连接。
            event_type: 事件类型标识。
            target_id: 关联对象 ID（如 template_id、record_id、batch_id）。
            detail: 事件详情字典。

        返回值：
            None。
        """
        conn.execute(
            """
            INSERT INTO audit_logs (event_type, target_id, detail_json, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (event_type, target_id, json.dumps(detail, ensure_ascii=False), utc_now_iso()),
        )

    # ---------- 3.2 模板与不可变版本管理 ----------
    def save_template_version(
        self,
        name: str,
        aliases: list[str],
        description: str,
        orig_file_path: str,
        orig_file_sha256: str,
        spec: TemplateSpec,
        template_id: str | None = None,
    ) -> dict[str, Any]:
        """
        保存模板及其新的不可变版本快照。

        参数：
            name: 模板显示名称。
            aliases: 台账别称列表。
            description: 模板用途说明。
            orig_file_path: 只读封存的原模板文件路径。
            orig_file_sha256: 原模板文件 SHA-256 指纹。
            spec: 人工确认后的完整 TemplateSpec。
            template_id: 若为更新现有模板则传入原 template_id；新建时传 None。

        返回值：
            包含 template_id、version_id、version_no 与 schema_compatibility_key 的字典。
        """
        # 写库前先校验单值语义角色无冲突，避免歧义绑定落库
        validate_template_spec(spec)
        # 生成当前 UTC 时间戳用于版本创建时间记录
        now = utc_now_iso()
        # 计算本次模板绑定规格的统计口径兼容性指纹
        compat_key = compute_schema_compatibility_key(spec)
        # 序列化规格与别称列表为 JSON 字符串
        spec_json = spec.model_dump_json()
        aliases_json = json.dumps(aliases, ensure_ascii=False)

        # 统一去除模板名称首尾空白，供新建与升级重名校验及入库复用
        clean_name = (name or "").strip()

        with self.db.write_transaction() as conn:
            if template_id:
                # 校验待更新模板是否存在
                existing = conn.execute(
                    "SELECT template_id, name, file_type FROM templates WHERE template_id = ?",
                    (template_id,),
                ).fetchone()
                if not existing:
                    raise ValueError(f"未找到模板：{template_id}")
                # 严禁跨格式升级（如将 .docx 挂到 .xlsx 模板下），避免历史版本口径与渲染逻辑错配
                if str(existing["file_type"] or "").lower() != str(spec.file_type or "").lower():
                    raise ValueError(
                        f"不允许跨格式升级模板（原模板为 .{existing['file_type']}，当前文件为 .{spec.file_type}），请另存为新模板。"
                    )
                # 升级改名时同样阻止与其他启用模板发生重名撞车
                dup_other = conn.execute(
                    "SELECT template_id, name FROM templates WHERE is_active = 1 AND TRIM(name) = ? AND template_id != ?",
                    (clean_name, template_id),
                ).fetchone()
                if dup_other:
                    raise ValueError(
                        f"已存在其他同名模板「{dup_other['name']}」，无法升级改名为该名称，请更换名称或选择对应模板升级。"
                    )
                tid = template_id
                # 计算递增版本号（max(version_no) + 1），历史版本保持不可变
                row = conn.execute(
                    "SELECT COALESCE(MAX(version_no), 0) AS max_no FROM template_versions WHERE template_id = ?",
                    (tid,),
                ).fetchone()
                version_no = int(row["max_no"]) + 1
            else:
                # 防止静默重名：新建模板时检查是否已存在同名启用模板
                dup_name = conn.execute(
                    "SELECT template_id, name FROM templates WHERE is_active = 1 AND TRIM(name) = ?",
                    (clean_name,),
                ).fetchone()
                if dup_name:
                    raise ValueError(
                        f"已存在同名模板「{dup_name['name']}」，请修改名称另存为新模板，或在保存区选择将其升级为该模板的新版本。"
                    )
                # 新建模板主记录，初始版本号设为 1
                tid = f"tpl_{uuid.uuid4().hex[:12]}"
                version_no = 1
                conn.execute(
                    """
                    INSERT INTO templates (
                        template_id, name, aliases_json, file_type, ledger_mode,
                        description, current_version_id, is_active, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, NULL, 1, ?, ?)
                    """,
                    (tid, clean_name, aliases_json, spec.file_type, spec.ledger_mode, description, now, now),
                )

            # 插入不可变新版本快照
            vid = f"ver_{uuid.uuid4().hex[:12]}"
            conn.execute(
                """
                INSERT INTO template_versions (
                    version_id, template_id, version_no, orig_file_path,
                    orig_file_sha256, spec_json, schema_compatibility_key, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (vid, tid, version_no, orig_file_path, orig_file_sha256, spec_json, compat_key, now),
            )

            # 更新主表指针与元数据
            conn.execute(
                """
                UPDATE templates
                SET name = ?, aliases_json = ?, ledger_mode = ?, description = ?,
                    current_version_id = ?, updated_at = ?
                WHERE template_id = ?
                """,
                (clean_name, aliases_json, spec.ledger_mode, description, vid, now, tid),
            )

            # 记录审计日志
            self._log_audit(
                conn,
                "template_version_saved",
                tid,
                {"version_id": vid, "version_no": version_no, "compat_key": compat_key},
            )

        # 刷新读缓存版本号
        self.db.bump_cache_epoch()
        return {
            "template_id": tid,
            "version_id": vid,
            "version_no": version_no,
            "schema_compatibility_key": compat_key,
        }

    def list_templates(self, include_inactive: bool = False) -> list[dict[str, Any]]:
        """
        通过只读连接列出所有模板及其当前激活版本信息。

        参数：
            include_inactive: 是否包含已停用模板。

        返回值：
            模板字典列表。
        """
        with self.db.read_connection() as conn:
            sql = """
                SELECT t.*, v.version_no, v.orig_file_path, v.orig_file_sha256,
                       v.spec_json, v.schema_compatibility_key
                FROM templates t
                LEFT JOIN template_versions v ON t.current_version_id = v.version_id
            """
            if not include_inactive:
                sql += " WHERE t.is_active = 1"
            sql += " ORDER BY t.updated_at DESC"
            rows = conn.execute(sql).fetchall()

        results: list[dict[str, Any]] = []
        for r in rows:
            results.append(
                {
                    "template_id": r["template_id"],
                    "name": r["name"],
                    "aliases": json.loads(r["aliases_json"] or "[]"),
                    "file_type": r["file_type"],
                    "ledger_mode": r["ledger_mode"],
                    "description": r["description"],
                    "current_version_id": r["current_version_id"],
                    "version_no": r["version_no"],
                    "orig_file_path": r["orig_file_path"],
                    "orig_file_sha256": r["orig_file_sha256"],
                    "schema_compatibility_key": r["schema_compatibility_key"],
                    "spec": json.loads(r["spec_json"]) if r["spec_json"] else None,
                    "created_at": r["created_at"],
                    "updated_at": r["updated_at"],
                }
            )
        return results

    def get_template_version(
        self, template_id: str, version_id: str | None = None
    ) -> dict[str, Any] | None:
        """
        获取指定模板的特定版本（未传 version_id 时取当前版本）。

        参数：
            template_id: 模板 ID。
            version_id: 可选版本 ID。

        返回值：
            包含模板元数据与反序列化后 TemplateSpec 的字典，找不到返回 None。
        """
        with self.db.read_connection() as conn:
            if version_id:
                row = conn.execute(
                    """
                    SELECT t.name, t.aliases_json, t.file_type, t.ledger_mode, t.description,
                           v.version_id, v.template_id, v.version_no, v.orig_file_path,
                           v.orig_file_sha256, v.spec_json, v.schema_compatibility_key, v.created_at
                    FROM template_versions v
                    JOIN templates t ON t.template_id = v.template_id
                    WHERE v.template_id = ? AND v.version_id = ?
                    """,
                    (template_id, version_id),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT t.name, t.aliases_json, t.file_type, t.ledger_mode, t.description,
                           v.version_id, v.template_id, v.version_no, v.orig_file_path,
                           v.orig_file_sha256, v.spec_json, v.schema_compatibility_key, v.created_at
                    FROM templates t
                    JOIN template_versions v ON t.current_version_id = v.version_id
                    WHERE t.template_id = ?
                    """,
                    (template_id,),
                ).fetchone()

        if not row:
            return None
        return {
            "template_id": row["template_id"],
            "name": row["name"],
            "aliases": json.loads(row["aliases_json"] or "[]"),
            "file_type": row["file_type"],
            "ledger_mode": row["ledger_mode"],
            "description": row["description"],
            "version_id": row["version_id"],
            "version_no": row["version_no"],
            "orig_file_path": row["orig_file_path"],
            "orig_file_sha256": row["orig_file_sha256"],
            "schema_compatibility_key": row["schema_compatibility_key"],
            "spec": TemplateSpec.model_validate_json(row["spec_json"]),
            "created_at": row["created_at"],
        }

    def list_template_versions(self, template_id: str) -> list[dict[str, Any]]:
        """
        按版本号倒序返回指定模板的全部不可变历史版本元数据。

        参数：
            template_id: 模板 ID。

        返回值：
            版本信息字典列表（含 is_current、header_count、detail_count）。
        """
        with self.db.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT v.version_id, v.template_id, v.version_no, v.orig_file_path,
                       v.orig_file_sha256, v.schema_compatibility_key, v.spec_json,
                       v.created_at, t.current_version_id
                FROM template_versions v
                JOIN templates t ON t.template_id = v.template_id
                WHERE v.template_id = ?
                ORDER BY v.version_no DESC
                """,
                (template_id,),
            ).fetchall()

        out: list[dict[str, Any]] = []
        for r in rows:
            spec_obj = json.loads(r["spec_json"]) if r["spec_json"] else {}
            dt = spec_obj.get("detail_table") or {}
            out.append(
                {
                    "version_id": r["version_id"],
                    "version_no": int(r["version_no"]),
                    "orig_file_path": r["orig_file_path"],
                    "orig_file_sha256": r["orig_file_sha256"],
                    "schema_compatibility_key": r["schema_compatibility_key"],
                    "created_at": r["created_at"],
                    "is_current": r["version_id"] == r["current_version_id"],
                    "header_count": len(spec_obj.get("header_fields") or []),
                    "detail_count": len(dt.get("columns") or []) if dt.get("enabled") else 0,
                }
            )
        return out

    def find_duplicate_templates(
        self,
        name: str | None = None,
        orig_file_sha256: str | None = None,
    ) -> dict[str, list[dict[str, Any]]]:
        """
        按模板名称或原件 SHA-256 查找库中已存在的启用模板（用于防静默重名与重复内容提醒）。

        参数：
            name: 待校验模板名称（精确去空白匹配）。
            orig_file_sha256: 待校验原件 SHA-256 摘要。

        返回值：
            包含 by_name 与 by_sha256 两个列表的字典。
        """
        by_name: list[dict[str, Any]] = []
        by_sha256: list[dict[str, Any]] = []
        clean_name = (name or "").strip()
        clean_sha = (orig_file_sha256 or "").strip().lower()

        with self.db.read_connection() as conn:
            if clean_name:
                rows = conn.execute(
                    """
                    SELECT t.template_id, t.name, t.file_type, t.ledger_mode,
                           v.version_id, v.version_no
                    FROM templates t
                    LEFT JOIN template_versions v ON t.current_version_id = v.version_id
                    WHERE t.is_active = 1 AND TRIM(t.name) = ?
                    ORDER BY t.updated_at DESC
                    """,
                    (clean_name,),
                ).fetchall()
                by_name = [
                    {
                        "template_id": r["template_id"],
                        "name": r["name"],
                        "file_type": r["file_type"],
                        "ledger_mode": r["ledger_mode"],
                        "version_id": r["version_id"],
                        "version_no": int(r["version_no"] or 0),
                    }
                    for r in rows
                ]

            if clean_sha:
                rows = conn.execute(
                    """
                    SELECT t.template_id, t.name, t.file_type, t.ledger_mode,
                           v.version_id, v.version_no,
                           (v.version_id = t.current_version_id) AS is_current
                    FROM template_versions v
                    JOIN templates t ON t.template_id = v.template_id
                    WHERE t.is_active = 1 AND LOWER(v.orig_file_sha256) = ?
                    ORDER BY is_current DESC, v.version_no DESC
                    """,
                    (clean_sha,),
                ).fetchall()
                # 按 template_id 去重，优先保留最新版本信息供前端一键升级提示
                seen_tids: set[str] = set()
                for r in rows:
                    tid = r["template_id"]
                    if tid in seen_tids:
                        continue
                    seen_tids.add(tid)
                    by_sha256.append(
                        {
                            "template_id": tid,
                            "name": r["name"],
                            "file_type": r["file_type"],
                            "ledger_mode": r["ledger_mode"],
                            "version_id": r["version_id"],
                            "version_no": int(r["version_no"] or 0),
                            "is_current": bool(r["is_current"]),
                        }
                    )

        return {"by_name": by_name, "by_sha256": by_sha256}

    def get_template_sha_map(self) -> dict[str, list[dict[str, Any]]]:
        """
        构建启用模板全部历史与当前版本 orig_file_sha256 -> 模板简要信息映射（供收件目录标重）。
        """
        sha_map: dict[str, list[dict[str, Any]]] = {}
        with self.db.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT t.template_id, t.name, v.version_no, v.orig_file_sha256,
                       (v.version_id = t.current_version_id) AS is_current
                FROM template_versions v
                JOIN templates t ON t.template_id = v.template_id
                WHERE t.is_active = 1
                ORDER BY is_current DESC, v.version_no DESC
                """
            ).fetchall()
        for r in rows:
            sha = str(r["orig_file_sha256"] or "").lower()
            if not sha:
                continue
            bucket = sha_map.setdefault(sha, [])
            if any(item["template_id"] == r["template_id"] for item in bucket):
                continue
            bucket.append(
                {
                    "template_id": r["template_id"],
                    "name": r["name"],
                    "version_no": int(r["version_no"] or 0),
                    "is_current": bool(r["is_current"]),
                }
            )
        return sha_map

    # ---------- 3.3 明细与字段规范化写入辅助 ----------
    def _insert_items_and_field_values(
        self,
        conn: sqlite3.Connection,
        record_id: str,
        spec: TemplateSpec,
        header: dict[str, Any],
        items: list[dict[str, Any]],
        source_row_nos: list[int | None] | None = None,
    ) -> tuple[float | None, int]:
        """
        在当前写事务内写入明细行与表头/明细自定义字段规范化索引。

        参数：
            conn: 活跃写事务连接。
            record_id: 主单据 ID。
            spec: 模板绑定规格。
            header: 表头键值字典。
            items: 明细行列表。
            source_row_nos: 可选的原 Excel 行号列表（旧表导入时提供）。

        返回值：
            (计算后的参考总金额或 None, 缺价明细行数)。
        """
        # 1. 写入表头级自定义字段索引
        for hf in spec.header_fields:
            raw_val = header.get(hf.field_key)
            v_text, v_num, v_date = _extract_typed_values(raw_val, hf.field_type)
            if v_text is None and v_num is None and v_date is None:
                continue
            conn.execute(
                """
                INSERT INTO record_field_values (
                    record_id, item_id, scope, field_key, field_label,
                    field_type, unit, semantic_role, value_text, value_num, value_date
                ) VALUES (?, NULL, 'header', ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record_id,
                    hf.field_key,
                    hf.label,
                    hf.field_type,
                    hf.unit,
                    hf.semantic_role,
                    v_text,
                    v_num,
                    v_date,
                ),
            )

        # 2. 按语义角色索引列定义，方便快速识别数量/单位/单价/金额/材料/规格/业务键
        role_to_key: dict[str, str] = {}
        for col in spec.detail_table.columns:
            if col.semantic_role != "none" and col.semantic_role not in role_to_key:
                role_to_key[col.semantic_role] = col.field_key
        # 同步查找表头中配置的业务主键字段（如「单据编号」放在表头而非明细列时）
        hdr_biz_key = next((hf.field_key for hf in spec.header_fields if hf.semantic_role == "business_key"), "")

        total_amount = 0.0
        has_any_amount = False
        missing_price_count = 0

        # 3. 逐行写入明细并计算参考金额（缺价严格保持 NULL，绝不填 0）
        for idx, row_data in enumerate(items):
            qty = _coerce_float(row_data.get(role_to_key.get("quantity", "")))
            price = _coerce_float(row_data.get(role_to_key.get("unit_price", "")))
            explicit_amt = _coerce_float(row_data.get(role_to_key.get("amount", "")))

            # 若配置了数量与单价且二者均非空，优先按数量*单价计算金额；否则取显式金额列
            if qty is not None and price is not None:
                amt: float | None = round(qty * price, 4)
            else:
                amt = round(explicit_amt, 4) if explicit_amt is not None else None

            # 缺单价或缺金额时置 missing_price=1 且绝不将金额计入 total_amount
            has_price_config = ("unit_price" in role_to_key) or ("amount" in role_to_key)
            is_missing_price = 1 if (has_price_config and amt is None) else 0
            if is_missing_price:
                missing_price_count += 1
            elif amt is not None:
                total_amount += amt
                has_any_amount = True

            # 提取常用冗余展示字段，方便统一检索
            material_val = row_data.get(role_to_key.get("material_or_item", ""))
            spec_val = row_data.get(role_to_key.get("spec", ""))
            unit_col_key = role_to_key.get("unit", "")
            unit_val = row_data.get(unit_col_key) if unit_col_key else None
            if not unit_val:
                # 若明细无独立单位列，尝试取数量列配置的默认单位
                qty_col = next((c for c in spec.detail_table.columns if c.semantic_role == "quantity"), None)
                unit_val = qty_col.unit if qty_col else None
            # 提取业务主键时同时兜底明细行与表头，与旧表导入比对保持同源
            biz_col_key = role_to_key.get("business_key", "")
            biz_key_val = (
                row_data.get(biz_col_key)
                if (biz_col_key and row_data.get(biz_col_key) is not None)
                else (header.get(hdr_biz_key) if hdr_biz_key else None)
            )
            # 读取旧表原行号（若存在）
            src_row_no = source_row_nos[idx] if source_row_nos and idx < len(source_row_nos) else None

            # 统一使用「表头 + 明细」联合指纹，确保与旧 Excel 预览比对 100% 同源
            row_fp = compute_row_fingerprint({**header, **row_data})
            cursor = conn.execute(
                """
                INSERT INTO form_line_items (
                    record_id, row_index, source_row_no, business_key, row_fingerprint,
                    material_or_item, spec, unit, quantity, unit_price, amount,
                    missing_price, row_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record_id,
                    idx,
                    src_row_no,
                    str(biz_key_val).strip() if biz_key_val is not None else None,
                    row_fp,
                    str(material_val).strip() if material_val is not None else None,
                    str(spec_val).strip() if spec_val is not None else None,
                    str(unit_val).strip() if unit_val is not None else None,
                    qty,
                    price,
                    amt,
                    is_missing_price,
                    json.dumps(row_data, ensure_ascii=False),
                ),
            )
            item_id = int(cursor.lastrowid)

            # 写入明细行级自定义字段规范化索引
            for col in spec.detail_table.columns:
                raw_col_val = amt if (col.semantic_role == "amount" and amt is not None) else row_data.get(col.field_key)
                v_text, v_num, v_date = _extract_typed_values(raw_col_val, col.field_type)
                if v_text is None and v_num is None and v_date is None:
                    continue
                effective_unit = (str(unit_val).strip() if unit_val else None) or col.unit
                conn.execute(
                    """
                    INSERT INTO record_field_values (
                        record_id, item_id, scope, field_key, field_label,
                        field_type, unit, semantic_role, value_text, value_num, value_date
                    ) VALUES (?, ?, 'detail', ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        record_id,
                        item_id,
                        col.field_key,
                        col.label,
                        col.field_type,
                        effective_unit,
                        col.semantic_role,
                        v_text,
                        v_num,
                        v_date,
                    ),
                )

        # 全缺价或未配置金额列时返回 None，区分“无可用金额”与“真实合计为 0”
        computed_total = round(total_amount, 4) if has_any_amount else None
        return (computed_total, missing_price_count)

    # ---------- 3.4 两阶段防撕裂入库与幂等重放 ----------
    def prepare_pending_record(
        self,
        idempotency_key: str,
        draft: DraftPayload,
        spec: TemplateSpec,
        source_type: str = "agent_entry",
        extractor_mode: str = "offline",
    ) -> dict[str, Any]:
        """
        两阶段提交 Step 1：检查幂等键并写入 pending_render 占位单据。

        参数：
            idempotency_key: 客户端唯一提交标识。
            draft: 待提交草稿。
            spec: 模板版本规格。
            source_type: 数据来源类型。
            extractor_mode: 提取模式标记。

        返回值：
            包含 action（'replay' | 'proceed'）、record_id、seq_no、computed_total_amount 等字段的字典。
        """
        now = utc_now_iso()
        # 提取主单据日期与核心对象字段，方便列表快速展示
        record_date: str | None = None
        primary_subject: str | None = None
        for hf in spec.header_fields:
            val = draft.header.get(hf.field_key)
            if hf.semantic_role == "date" and val and not record_date:
                record_date = str(val).strip()[:10]
            if hf.semantic_role == "subject" and val and not primary_subject:
                primary_subject = str(val).strip()

        with self.db.write_transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM form_records WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()

            if existing:
                if existing["status"] == "committed":
                    # 已完成提交（含已软删除记录），直接幂等重放原结果，绝不新增第二笔记录或绕过软删除
                    return {
                        "action": "replay",
                        "record_id": existing["record_id"],
                        "seq_no": int(existing["seq_no"]),
                        "status": "committed",
                        "is_deleted": bool(existing["deleted_at"]),
                        "generated_file_path": existing["generated_file_path"],
                        "computed_total_amount": existing["computed_total_amount"],
                        "missing_price_count": int(existing["missing_price_count"]),
                    }
                # 之前为 pending_render 或 failed 时允许原幂等键重试：先清旧明细再重写占位单
                record_id = existing["record_id"]
                seq_no = int(existing["seq_no"])
                conn.execute("DELETE FROM form_line_items WHERE record_id = ?", (record_id,))
                conn.execute("DELETE FROM record_field_values WHERE record_id = ?", (record_id,))
                computed_total, missing_cnt = self._insert_items_and_field_values(
                    conn, record_id, spec, draft.header, draft.items
                )
                conn.execute(
                    """
                    UPDATE form_records
                    SET version_id = ?, status = 'pending_render', record_date = ?,
                        primary_subject = ?, header_json = ?, computed_total_amount = ?,
                        missing_price_count = ?, error_message = NULL,
                        extractor_mode = ?, updated_at = ?
                    WHERE record_id = ?
                    """,
                    (
                        draft.version_id,
                        record_date,
                        primary_subject,
                        json.dumps(draft.header, ensure_ascii=False),
                        computed_total,
                        missing_cnt,
                        extractor_mode,
                        now,
                        record_id,
                    ),
                )
                return {
                    "action": "proceed",
                    "record_id": record_id,
                    "seq_no": seq_no,
                    "computed_total_amount": computed_total,
                    "missing_price_count": missing_cnt,
                }

            # 全新提交：按当前模板维度分配独立递增流水号与唯一 record_id
            seq_row = conn.execute(
                "SELECT COALESCE(MAX(seq_no), 0) AS max_seq FROM form_records WHERE template_id = ?",
                (draft.template_id,),
            ).fetchone()
            seq_no = int(seq_row["max_seq"]) + 1
            record_id = f"rec_{uuid.uuid4().hex[:12]}"

            conn.execute(
                """
                INSERT INTO form_records (
                    record_id, seq_no, idempotency_key, template_id, version_id,
                    status, source_type, record_date, primary_subject, header_json,
                    computed_total_amount, missing_price_count, extractor_mode,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'pending_render', ?, ?, ?, ?, NULL, 0, ?, ?, ?)
                """,
                (
                    record_id,
                    seq_no,
                    idempotency_key,
                    draft.template_id,
                    draft.version_id,
                    source_type,
                    record_date,
                    primary_subject,
                    json.dumps(draft.header, ensure_ascii=False),
                    extractor_mode,
                    now,
                    now,
                ),
            )
            computed_total, missing_cnt = self._insert_items_and_field_values(
                conn, record_id, spec, draft.header, draft.items
            )
            conn.execute(
                """
                UPDATE form_records
                SET computed_total_amount = ?, missing_price_count = ?
                WHERE record_id = ?
                """,
                (computed_total, missing_cnt, record_id),
            )
            return {
                "action": "proceed",
                "record_id": record_id,
                "seq_no": seq_no,
                "computed_total_amount": computed_total,
                "missing_price_count": missing_cnt,
            }

    def finalize_committed_record(self, record_id: str, generated_file_path: str) -> None:
        """
        两阶段提交 Step 3：文件原子落盘并回读校验通过后，将状态推进为 committed。

        参数：
            record_id: 目标记录 ID。
            generated_file_path: 正式生成文件绝对路径。

        返回值：
            None。
        """
        now = utc_now_iso()
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                UPDATE form_records
                SET status = 'committed', generated_file_path = ?,
                    error_message = NULL, updated_at = ?
                WHERE record_id = ?
                """,
                (generated_file_path, now, record_id),
            )
            self._log_audit(
                conn,
                "record_committed",
                record_id,
                {"generated_file_path": generated_file_path},
            )
        # 递增全局缓存版本号，确保后续新发起的查询立即可见
        self.db.bump_cache_epoch()

    def mark_record_failed(self, record_id: str, error_message: str) -> None:
        """
        文件渲染或校验失败时将占位单据标记为 failed，保留草稿供重试。

        参数：
            record_id: 目标记录 ID。
            error_message: 明确失败原因。

        返回值：
            None。
        """
        now = utc_now_iso()
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                UPDATE form_records
                SET status = 'failed', error_message = ?, updated_at = ?
                WHERE record_id = ?
                """,
                (error_message[:1000], now, record_id),
            )
            self._log_audit(
                conn,
                "record_render_failed",
                record_id,
                {"error_message": error_message[:500]},
            )

    def recover_incomplete_records(
        self,
        generated_dir: Path,
        verify_file_fn: Callable[[Path], bool],
    ) -> dict[str, int]:
        """
        启动恢复钩子：扫描遗留 pending_render 记录与半截 .tmp 文件并安全收口。

        功能：
            1. 清理 exports/generated 目录下所有残留的 .tmp 临时文件；
            2. 扫描数据库中所有 status='pending_render' 的记录：
               - 若对应正式路径文件已存在且 verify_file_fn 回读完整，则自动补齐为 committed；
               - 否则将其安全标记为 failed（提示“进程意外中断，可点击原单安全重试”）。

        参数：
            generated_dir: 正式单笔导出文件目录。
            verify_file_fn: 文件完整性校验回调（传入 Path 返回 bool）。

        返回值：
            统计字典：{"cleaned_tmp": int, "recovered_committed": int, "marked_failed": int}。
        """
        cleaned_tmp = 0
        if generated_dir.exists():
            # 清理所有半截临时文件（同时兼容 *.tmp.* 与 *.tmp 两种命名）
            tmp_candidates = list(generated_dir.glob("*.tmp.*")) + list(generated_dir.glob("*.tmp"))
            for tmp_file in set(tmp_candidates):
                try:
                    tmp_file.unlink(missing_ok=True)
                    cleaned_tmp += 1
                except OSError:
                    pass

        recovered_committed = 0
        marked_failed = 0
        now = utc_now_iso()

        with self.db.write_transaction() as conn:
            pending_rows = conn.execute(
                "SELECT record_id, generated_file_path FROM form_records WHERE status = 'pending_render'"
            ).fetchall()

            for row in pending_rows:
                rec_id = row["record_id"]
                # 查找是否存在已落盘的目标文件（命名约定：{record_id}_*.*）
                candidate: Path | None = None
                if row["generated_file_path"] and Path(row["generated_file_path"]).exists():
                    candidate = Path(row["generated_file_path"])
                elif generated_dir.exists():
                    # 排除所有临时文件，只匹配已正式落盘的目标文件
                    matches = [
                        p
                        for p in generated_dir.glob(f"{rec_id}_*")
                        if ".tmp." not in p.name and not p.name.endswith(".tmp")
                    ]
                    if matches:
                        candidate = matches[0]

                if candidate and verify_file_fn(candidate):
                    # 目标文件已就位且校验完整，补齐 committed 状态并留审计
                    conn.execute(
                        """
                        UPDATE form_records
                        SET status = 'committed', generated_file_path = ?,
                            error_message = NULL, updated_at = ?
                        WHERE record_id = ?
                        """,
                        (str(candidate), now, rec_id),
                    )
                    conn.execute(
                        """
                        INSERT INTO record_revisions (
                            revision_id, record_id, action, before_json, after_json, reason, actor, created_at
                        ) VALUES (?, ?, 'recovery', ?, ?, ?, 'system_startup', ?)
                        """,
                        (
                            f"rev_{uuid.uuid4().hex[:12]}",
                            rec_id,
                            json.dumps({"status": "pending_render"}, ensure_ascii=False),
                            json.dumps({"status": "committed", "file": str(candidate)}, ensure_ascii=False),
                            "启动恢复：检测到文件已完整落盘，自动补齐已确认状态",
                            now,
                        ),
                    )
                    recovered_committed += 1
                else:
                    # 无可用完整文件，标记为 failed 供人工原单重试（不会产生重复单据）
                    conn.execute(
                        """
                        UPDATE form_records
                        SET status = 'failed', error_message = ?, updated_at = ?
                        WHERE record_id = ?
                        """,
                        ("进程中断前未完成出表，请安全重试", now, rec_id),
                    )
                    marked_failed += 1

            if cleaned_tmp or recovered_committed or marked_failed:
                self._log_audit(
                    conn,
                    "startup_recovery",
                    "system",
                    {
                        "cleaned_tmp": cleaned_tmp,
                        "recovered_committed": recovered_committed,
                        "marked_failed": marked_failed,
                    },
                )

        if recovered_committed > 0:
            self.db.bump_cache_epoch()

        return {
            "cleaned_tmp": cleaned_tmp,
            "recovered_committed": recovered_committed,
            "marked_failed": marked_failed,
        }

    # ---------- 3.5 单据详情与追溯查询 ----------
    def get_record_detail(self, record_id: str) -> dict[str, Any] | None:
        """
        通过只读连接获取单笔记录的完整主单、明细、修订历史与模板信息。

        参数：
            record_id: 单据记录 ID。

        返回值：
            完整记录详情字典，找不到返回 None。
        """
        # 走严格只读连接查询单据主表、明细行及全部修订审计记录
        with self.db.read_connection() as conn:
            rec = conn.execute(
                """
                SELECT r.*, t.name AS template_name, v.version_no, v.orig_file_path
                FROM form_records r
                JOIN templates t ON t.template_id = r.template_id
                JOIN template_versions v ON v.version_id = r.version_id
                WHERE r.record_id = ?
                """,
                (record_id,),
            ).fetchone()
            if not rec:
                return None

            # 按行序升序读取关联明细行
            items = conn.execute(
                "SELECT * FROM form_line_items WHERE record_id = ? ORDER BY row_index ASC",
                (record_id,),
            ).fetchall()
            # 按时间倒序读取该单据全部修订历史
            revisions = conn.execute(
                "SELECT * FROM record_revisions WHERE record_id = ? ORDER BY created_at DESC",
                (record_id,),
            ).fetchall()
            # 读取与该单据相关的关键审计日志（提交 / 软删除 / 恢复）
            audits = conn.execute(
                """
                SELECT log_id, event_type, detail_json, created_at
                FROM audit_logs
                WHERE target_id = ? AND event_type IN ('record_committed', 'record_deleted', 'record_restored')
                ORDER BY created_at DESC, log_id DESC
                """,
                (record_id,),
            ).fetchall()

        return {
            "record_id": rec["record_id"],
            "seq_no": rec["seq_no"],
            "idempotency_key": rec["idempotency_key"],
            "template_id": rec["template_id"],
            "template_name": rec["template_name"],
            "version_id": rec["version_id"],
            "version_no": rec["version_no"],
            "orig_file_path": rec["orig_file_path"],
            "status": rec["status"],
            "is_deleted": bool(rec["deleted_at"]),
            "deleted_at": rec["deleted_at"],
            "deleted_reason": rec["deleted_reason"],
            "source_type": rec["source_type"],
            "import_batch_id": rec["import_batch_id"],
            "source_sheet": rec["source_sheet"],
            "source_row_no": rec["source_row_no"],
            "record_date": rec["record_date"],
            "primary_subject": rec["primary_subject"],
            "header": json.loads(rec["header_json"] or "{}"),
            "computed_total_amount": rec["computed_total_amount"],
            "missing_price_count": rec["missing_price_count"],
            "generated_file_path": rec["generated_file_path"],
            "error_message": rec["error_message"],
            "extractor_mode": rec["extractor_mode"],
            "created_at": rec["created_at"],
            "updated_at": rec["updated_at"],
            "items": [
                {
                    "item_id": it["item_id"],
                    "row_index": it["row_index"],
                    "source_row_no": it["source_row_no"],
                    "business_key": it["business_key"],
                    "row_fingerprint": it["row_fingerprint"],
                    "material_or_item": it["material_or_item"],
                    "spec": it["spec"],
                    "unit": it["unit"],
                    "quantity": it["quantity"],
                    "unit_price": it["unit_price"],
                    "amount": it["amount"],
                    "missing_price": bool(it["missing_price"]),
                    "row_data": json.loads(it["row_json"] or "{}"),
                }
                for it in items
            ],
            "revisions": [
                {
                    "revision_id": rv["revision_id"],
                    "action": rv["action"],
                    "before": json.loads(rv["before_json"] or "{}"),
                    "after": json.loads(rv["after_json"] or "{}"),
                    "reason": rv["reason"],
                    "actor": rv["actor"],
                    "created_at": rv["created_at"],
                }
                for rv in revisions
            ],
            "audit_events": [
                {
                    "log_id": au["log_id"],
                    "event_type": au["event_type"],
                    "detail": json.loads(au["detail_json"] or "{}"),
                    "created_at": au["created_at"],
                }
                for au in audits
            ],
        }

    # ---------- 3.5b 单据整单可恢复删除、恢复与状态查询 ----------
    def soft_delete_record(
        self,
        record_id: str,
        *,
        reason: str = "",
        actor: str = "local_user",
    ) -> dict[str, Any]:
        """
        对单笔已确认台账单据执行整单可恢复删除（软删除）。

        安全边界：
            - 保留原生成文件、明细行、字段索引、流水号 seq_no、幂等键与全部审计记录；
            - 仅标记 deleted_at / deleted_reason 并递增 cache_epoch；
            - 对已删除单据重复调用安全幂等返回 already_deleted=True，不写重复审计。
        """
        clean_reason = (reason or "").strip()[:200]
        now = utc_now_iso()
        with self.db.write_transaction() as conn:
            rec = conn.execute(
                "SELECT * FROM form_records WHERE record_id = ?",
                (record_id,),
            ).fetchone()
            if not rec:
                raise LookupError(f"未找到单据记录：{record_id}")
            if rec["status"] != "committed":
                raise RuntimeError(f"单据当前状态为 {rec['status']}，仅已确认入账单据支持软删除。")
            if rec["deleted_at"]:
                # 重复删除安全幂等返回，避免重复刷新时间戳或堆积噪音审计
                return {
                    "status": "ok",
                    "already_deleted": True,
                    "record_id": rec["record_id"],
                    "seq_no": int(rec["seq_no"]),
                    "deleted_at": rec["deleted_at"],
                    "deleted_reason": rec["deleted_reason"] or "",
                    "message": f"单据 #{rec['seq_no']} 已处于已删除状态，未重复操作。",
                }

            item_cnt = int(
                conn.execute(
                    "SELECT COUNT(*) FROM form_line_items WHERE record_id = ?",
                    (record_id,),
                ).fetchone()[0]
            )
            conn.execute(
                """
                UPDATE form_records
                SET deleted_at = ?, deleted_reason = ?, updated_at = ?
                WHERE record_id = ?
                """,
                (now, clean_reason, now, record_id),
            )
            # 写入独立审计事件，记录删前关键信息与受影响明细行数
            self._log_audit(
                conn,
                "record_deleted",
                record_id,
                {
                    "seq_no": int(rec["seq_no"]),
                    "template_id": rec["template_id"],
                    "record_date": rec["record_date"],
                    "primary_subject": rec["primary_subject"],
                    "computed_total_amount": rec["computed_total_amount"],
                    "item_count": item_cnt,
                    "reason": clean_reason,
                    "actor": actor,
                    "deleted_at": now,
                },
            )
        # 刷新查询缓存版本号，确保后续查询/统计/导出立即排除该单据
        self.db.bump_cache_epoch()
        return {
            "status": "ok",
            "already_deleted": False,
            "record_id": record_id,
            "seq_no": int(rec["seq_no"]),
            "item_count": item_cnt,
            "deleted_at": now,
            "deleted_reason": clean_reason,
            "message": f"已将单据 #{rec['seq_no']}（含 {item_cnt} 行明细）移入已删除列表，原件与编号已保留，可随时恢复。",
        }

    def restore_record(
        self,
        record_id: str,
        *,
        reason: str = "",
        actor: str = "local_user",
    ) -> dict[str, Any]:
        """
        将已软删除的单据恢复为正常已确认状态（保留原编号与原件，精确计入一次）。

        对未删除单据重复调用安全幂等返回 already_active=True，不写重复审计。
        """
        clean_reason = (reason or "").strip()[:200]
        now = utc_now_iso()
        with self.db.write_transaction() as conn:
            rec = conn.execute(
                "SELECT * FROM form_records WHERE record_id = ?",
                (record_id,),
            ).fetchone()
            if not rec:
                raise LookupError(f"未找到单据记录：{record_id}")
            if rec["status"] != "committed":
                raise RuntimeError(f"单据当前状态为 {rec['status']}，不支持恢复。")
            if not rec["deleted_at"]:
                # 重复恢复安全幂等返回
                return {
                    "status": "ok",
                    "already_active": True,
                    "record_id": rec["record_id"],
                    "seq_no": int(rec["seq_no"]),
                    "message": f"单据 #{rec['seq_no']} 当前已处于正常已确认状态，无需重复恢复。",
                }

            prev_del_at = rec["deleted_at"]
            prev_del_reason = rec["deleted_reason"] or ""
            conn.execute(
                """
                UPDATE form_records
                SET deleted_at = NULL, deleted_reason = NULL, updated_at = ?
                WHERE record_id = ?
                """,
                (now, record_id),
            )
            self._log_audit(
                conn,
                "record_restored",
                record_id,
                {
                    "seq_no": int(rec["seq_no"]),
                    "template_id": rec["template_id"],
                    "previous_deleted_at": prev_del_at,
                    "previous_deleted_reason": prev_del_reason,
                    "reason": clean_reason or "从已删除列表恢复",
                    "actor": actor,
                    "restored_at": now,
                },
            )
        # 刷新查询缓存版本号，确保后续查询/统计/导出立即恢复计入该单据（精确一次）
        self.db.bump_cache_epoch()
        return {
            "status": "ok",
            "already_active": False,
            "record_id": record_id,
            "seq_no": int(rec["seq_no"]),
            "restored_at": now,
            "message": f"已恢复单据 #{rec['seq_no']}，已重新计入台账查询、统计与导出。",
        }

    def list_deleted_records(self, template_id: str | None = None) -> list[dict[str, Any]]:
        """
        只读列出已软删除（回收站）的台账单据清单，按删除时间倒序排列。
        """
        params: list[Any] = []
        tpl_filter = ""
        if template_id:
            tpl_filter = "AND r.template_id = ?"
            params.append(template_id)

        with self.db.read_connection() as conn:
            rows = conn.execute(
                f"""
                SELECT
                    r.record_id,
                    r.seq_no,
                    r.template_id,
                    t.name AS template_name,
                    v.version_no,
                    r.source_type,
                    r.record_date,
                    r.primary_subject,
                    r.computed_total_amount,
                    r.missing_price_count,
                    r.generated_file_path,
                    r.deleted_at,
                    r.deleted_reason,
                    r.created_at,
                    (SELECT COUNT(*) FROM form_line_items li WHERE li.record_id = r.record_id) AS item_count
                FROM form_records r
                JOIN templates t ON t.template_id = r.template_id
                JOIN template_versions v ON v.version_id = r.version_id
                WHERE r.status = 'committed' AND r.deleted_at IS NOT NULL {tpl_filter}
                ORDER BY r.deleted_at DESC, r.seq_no DESC
                """,
                params,
            ).fetchall()
        return [
            {
                "record_id": r["record_id"],
                "seq_no": int(r["seq_no"]),
                "template_id": r["template_id"],
                "template_name": r["template_name"],
                "version_no": int(r["version_no"]),
                "source_type": r["source_type"],
                "record_date": r["record_date"],
                "primary_subject": r["primary_subject"],
                "computed_total_amount": r["computed_total_amount"],
                "missing_price_count": int(r["missing_price_count"]),
                "item_count": int(r["item_count"]),
                "has_file": bool(r["generated_file_path"]),
                "deleted_at": r["deleted_at"],
                "deleted_reason": r["deleted_reason"] or "",
                "created_at": r["created_at"],
                "is_deleted": True,
            }
            for r in rows
        ]

    def get_record_statuses(self, record_ids: list[str]) -> dict[str, dict[str, Any]]:
        """
        批量只读查询一组单据的实时状态（供聊天历史卡片标注“已删除”，避免误导与旧卡绕过）。
        """
        clean_ids = list(dict.fromkeys(str(rid).strip() for rid in record_ids if rid and str(rid).strip()))
        if not clean_ids:
            return {}
        placeholders = ",".join("?" for _ in clean_ids)
        with self.db.read_connection() as conn:
            rows = conn.execute(
                f"""
                SELECT record_id, seq_no, status, deleted_at, deleted_reason
                FROM form_records
                WHERE record_id IN ({placeholders})
                """,
                clean_ids,
            ).fetchall()
        return {
            r["record_id"]: {
                "exists": True,
                "seq_no": int(r["seq_no"]),
                "status": r["status"],
                "is_deleted": bool(r["deleted_at"]),
                "deleted_at": r["deleted_at"],
                "deleted_reason": r["deleted_reason"] or "",
            }
            for r in rows
        }

    # ---------- 3.6 托管来源与导入批次查询 ----------
    def list_managed_sources(self, template_id: str | None = None) -> list[dict[str, Any]]:
        """
        列出所有已登记的托管来源工作表（精确到 source_key + sheet_name）。

        参数：
            template_id: 可选过滤的模板 ID。

        返回值：
            托管来源字典列表。
        """
        with self.db.read_connection() as conn:
            if template_id:
                rows = conn.execute(
                    """
                    SELECT ms.*, t.name AS template_name
                    FROM managed_sources ms
                    JOIN templates t ON t.template_id = ms.template_id
                    WHERE ms.template_id = ?
                    ORDER BY ms.registered_at DESC
                    """,
                    (template_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT ms.*, t.name AS template_name
                    FROM managed_sources ms
                    JOIN templates t ON t.template_id = ms.template_id
                    ORDER BY ms.registered_at DESC
                    """
                ).fetchall()
        return [dict(r) for r in rows]

    def list_import_batches(self, template_id: str | None = None) -> list[dict[str, Any]]:
        """
        列出历史旧 Excel 导入批次记录。

        参数：
            template_id: 可选过滤的模板 ID。

        返回值：
            导入批次列表。
        """
        with self.db.read_connection() as conn:
            if template_id:
                rows = conn.execute(
                    """
                    SELECT b.*, ms.source_key, ms.sheet_name
                    FROM import_batches b
                    JOIN managed_sources ms ON ms.source_id = b.source_id
                    WHERE b.template_id = ?
                    ORDER BY b.created_at DESC
                    """,
                    (template_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT b.*, ms.source_key, ms.sheet_name
                    FROM import_batches b
                    JOIN managed_sources ms ON ms.source_id = b.source_id
                    ORDER BY b.created_at DESC
                    """
                ).fetchall()
        return [
            {**dict(r), "summary": json.loads(r["summary_json"] or "{}")}
            for r in rows
        ]

    # ---------- 3.7 V2 对话会话与消息持久化（与权威台账表完全解耦） ----------
    def _deserialize_chat_session(self, row: Any) -> dict[str, Any]:
        """将 chat_sessions 数据库行反序列化为结构化字典。"""
        return {
            "session_id": row["session_id"],
            "title": row["title"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "active_draft": json.loads(row["active_draft_json"]) if row["active_draft_json"] else None,
            "active_idempotency_key": row["active_idempotency_key"],
            "active_draft_status": row["active_draft_status"],
            "pending_route": json.loads(row["pending_route_json"]) if row["pending_route_json"] else None,
            "last_query_spec": json.loads(row["last_query_spec_json"]) if row["last_query_spec_json"] else None,
            "pending_query_clarify": json.loads(row["pending_query_clarify_json"]) if row["pending_query_clarify_json"] else None,
            "last_template_id": row["last_template_id"],
        }

    def create_chat_session(self, title: str = "新对话") -> dict[str, Any]:
        """
        创建一个新的持久化对话会话。

        参数：
            title: 初始会话标题（默认“新对话”）。

        返回值：
            新创建的会话字典。
        """
        now = utc_now_iso()
        session_id = f"chat_{uuid.uuid4().hex[:12]}"
        clean_title = (title or "新对话").strip()[:80] or "新对话"
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO chat_sessions (
                    session_id, title, created_at, updated_at, active_draft_status
                ) VALUES (?, ?, ?, ?, 'none')
                """,
                (session_id, clean_title, now, now),
            )
            row = conn.execute(
                "SELECT * FROM chat_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        return self._deserialize_chat_session(row)

    def list_chat_sessions(self) -> list[dict[str, Any]]:
        """
        按更新时间倒序返回全部持久化对话会话摘要。

        参数：
            无。

        返回值：
            会话字典列表（含未确认草稿状态标记）。
        """
        with self.db.read_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM chat_sessions ORDER BY updated_at DESC, created_at DESC"
            ).fetchall()
        return [self._deserialize_chat_session(r) for r in rows]

    def get_chat_session(self, session_id: str) -> dict[str, Any] | None:
        """
        读取单个对话会话完整状态（草稿与查账上下文分字段返回）。

        参数：
            session_id: 会话 ID。

        返回值：
            会话字典或 None。
        """
        with self.db.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM chat_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        if not row:
            return None
        return self._deserialize_chat_session(row)

    def update_chat_session_state(
        self,
        session_id: str,
        *,
        title: str | None = None,
        active_draft: Any = ...,
        active_idempotency_key: Any = ...,
        active_draft_status: str | None = None,
        pending_route: Any = ...,
        last_query_spec: Any = ...,
        pending_query_clarify: Any = ...,
        last_template_id: Any = ...,
    ) -> dict[str, Any] | None:
        """
        精确按字段更新对话会话状态（使用 ... 哨兵区分“不修改”与“清空为 NULL”）。

        关键约束：
            草稿字段与查账字段相互独立，调用方只传查账字段时绝不会覆盖 active_draft。
        """
        updates: list[str] = ["updated_at = ?"]
        now = utc_now_iso()
        params: list[Any] = [now]

        if title is not None:
            updates.append("title = ?")
            params.append(title.strip()[:80] or "新对话")
        if active_draft is not ...:
            updates.append("active_draft_json = ?")
            params.append(json.dumps(active_draft, ensure_ascii=False) if active_draft is not None else None)
        if active_idempotency_key is not ...:
            updates.append("active_idempotency_key = ?")
            params.append(active_idempotency_key)
        if active_draft_status is not None:
            updates.append("active_draft_status = ?")
            params.append(active_draft_status)
        if pending_route is not ...:
            updates.append("pending_route_json = ?")
            params.append(json.dumps(pending_route, ensure_ascii=False) if pending_route is not None else None)
        if last_query_spec is not ...:
            updates.append("last_query_spec_json = ?")
            params.append(json.dumps(last_query_spec, ensure_ascii=False) if last_query_spec is not None else None)
        if pending_query_clarify is not ...:
            updates.append("pending_query_clarify_json = ?")
            params.append(json.dumps(pending_query_clarify, ensure_ascii=False) if pending_query_clarify is not None else None)
        if last_template_id is not ...:
            updates.append("last_template_id = ?")
            params.append(last_template_id)

        params.append(session_id)
        with self.db.write_transaction() as conn:
            cur = conn.execute(
                f"UPDATE chat_sessions SET {', '.join(updates)} WHERE session_id = ?",
                params,
            )
            if cur.rowcount == 0:
                return None
            row = conn.execute(
                "SELECT * FROM chat_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        return self._deserialize_chat_session(row)

    def append_chat_message(
        self,
        session_id: str,
        role: str,
        card_type: str = "text",
        text_content: str = "",
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """
        向指定会话追加一条持久化消息或结构化卡片，并刷新会话 updated_at。

        参数：
            session_id: 所属会话 ID。
            role: user / assistant / system。
            card_type: 卡片类型（text/template_clarify/draft/commit_receipt/query_result/query_clarify/error）。
            text_content: 文本内容。
            payload: 结构化卡片载荷字典。

        返回值：
            新增消息字典。
        """
        now = utc_now_iso()
        message_id = f"msg_{uuid.uuid4().hex[:12]}"
        payload_dict = payload or {}
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO chat_messages (
                    message_id, session_id, role, card_type, text_content, payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    message_id,
                    session_id,
                    role,
                    card_type,
                    text_content,
                    json.dumps(payload_dict, ensure_ascii=False),
                    now,
                ),
            )
            conn.execute(
                "UPDATE chat_sessions SET updated_at = ? WHERE session_id = ?",
                (now, session_id),
            )
        return {
            "message_id": message_id,
            "session_id": session_id,
            "role": role,
            "card_type": card_type,
            "text_content": text_content,
            "payload": payload_dict,
            "created_at": now,
        }

    def list_chat_messages(self, session_id: str) -> list[dict[str, Any]]:
        """
        按时间正序读取指定会话的全部持久化消息与卡片。

        参数：
            session_id: 会话 ID。

        返回值：
            消息字典列表。
        """
        with self.db.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT message_id, session_id, role, card_type, text_content, payload_json, created_at
                FROM chat_messages
                WHERE session_id = ?
                ORDER BY created_at ASC, rowid ASC
                """,
                (session_id,),
            ).fetchall()
        return [
            {
                "message_id": r["message_id"],
                "session_id": r["session_id"],
                "role": r["role"],
                "card_type": r["card_type"],
                "text_content": r["text_content"],
                "payload": json.loads(r["payload_json"] or "{}"),
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    def update_chat_message_payload(self, message_id: str, payload: dict[str, Any]) -> bool:
        """
        更新单条历史消息的结构化载荷（例如入账后将对应草稿卡片锁定为只读态）。

        参数：
            message_id: 消息 ID。
            payload: 新的载荷字典。

        返回值：
            是否成功更新到记录。
        """
        with self.db.write_transaction() as conn:
            cur = conn.execute(
                "UPDATE chat_messages SET payload_json = ? WHERE message_id = ?",
                (json.dumps(payload, ensure_ascii=False), message_id),
            )
            return cur.rowcount > 0

    def delete_chat_session(self, session_id: str) -> bool:
        """
        删除指定对话会话及其级联消息。

        安全铁律：
            仅操作 chat_sessions（ON DELETE CASCADE 清理 chat_messages），
            严禁触碰 form_records、form_line_items、record_field_values 或任何生成文件。
        """
        with self.db.write_transaction() as conn:
            cur = conn.execute(
                "DELETE FROM chat_sessions WHERE session_id = ?",
                (session_id,),
            )
            return cur.rowcount > 0
