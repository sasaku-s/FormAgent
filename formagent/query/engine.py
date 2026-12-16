"""
FormAgent 统一受限 QuerySpec 编译与严格计量聚合引擎。

模块定位：
    1. 网页筛选、筛选双 Sheet 导出与 TestAgent 受控查询 100% 共用本引擎；
    2. 仅接收结构化 QuerySpec，按模板白名单字段与操作符编译参数化 SQL，
       通过 sql_guard 二次静态审计后，走 DatabaseManager.read_connection() 只读执行；
    3. 严格执行统计与口径规则：
       - 仅查询 status = 'committed' 的正式记录；
       - 单据计数按 record_id 去重，避免因多行明细导致主单金额翻倍；
       - 明确区分「所属整单参考金额（去重）」与「本次筛选匹配明细小计」；
       - 数量汇总严格按 (semantic_field, unit) 分组，绝不把吨与方相加；
       - 缺单价/缺金额保持 None 不计零，单独返回 missing_price_rows；
       - 查无记录（matched_item_count=0）与合计为 0 明确区分返回字段；
       - 同一模板存在不兼容版本（schema_compatibility_key 不同）时，分列版本命中数
         与口径差异提示，绝不强行合并。

核心边界：
    - 严禁接受外部自由 SQL。
    - 每次查询校验 cache_epoch，确保读取确认后的最新 committed 快照。

外部依赖：
    - json（Python 标准库）
    - formagent.db.repository.FormRepository
    - formagent.query.sql_guard.assert_readonly_sql
    - formagent.schemas.QuerySpec
"""

# ==================== 【块 1】标准库与内部模块导入 ====================
from __future__ import annotations

import json  # 反序列化主单 header_json 与明细 row_json
from typing import Any  # 通用结果字典类型标注

from formagent.db.repository import FormRepository  # 仓储与数据库连接管理器
from formagent.query.sql_guard import assert_readonly_sql  # SQL 只读 AST 纵深闸门
from formagent.schemas import QuerySpec, TemplateSpec  # 受限查询契约与模板规格


# ==================== 【块 2】QueryEngine 核心查询与聚合类 ====================
class QueryEngine:
    """
    统一受限台账查询与聚合引擎。

    功能：
        编译 QuerySpec 为参数化 SQL -> 只读 AST 审计 -> 只读连接执行 -> 严格分单位/去重聚合。
    """

    def __init__(self, repo: FormRepository) -> None:
        """
        绑定 FormRepository 实例。

        参数：
            repo: 核心仓储实例。

        返回值：
            None。
        """
        # 设置 self.repo 的值
        self.repo = repo

    def _build_field_whitelist(self, spec: TemplateSpec) -> dict[str, tuple[str, str]]:
        """
        从模板规格构建允许筛选的字段白名单：{field_key: (scope, field_type)}。

        参数：
            spec: 模板绑定规格。

        返回值：
            合法字段白名单字典。
        """
        # 初始化带类型标注的变量 wl
        wl: dict[str, tuple[str, str]] = {}
        # 遍历 spec.header_fields 中的每一项
        for hf in spec.header_fields:
            wl[hf.field_key] = ("header", hf.field_type)
        # 遍历 spec.detail_table.columns 中的每一项
        for col in spec.detail_table.columns:
            wl[col.field_key] = ("detail", col.field_type)
        # 返回 wl 处理结果
        return wl

    def _coerce_filter_value(self, raw_val: Any, ftype: str, field_key: str) -> Any:
        """
        按字段类型显式转换筛选参数，避免 SQLite REAL 列与 TEXT 参数类型亲和错位。

        参数：
            raw_val: 调用方传入的筛选值。
            ftype: 模板字段类型（text / number / integer / date）。
            field_key: 字段键名（用于错误提示）。

        返回值：
            转换后的标量参数。
        """
        # 数值型必须显式转为 float 或 int，拒绝隐式字符串比较
        if ftype in ("number", "integer"):
            # 判断条件 BoolOp 是否成立
            if raw_val is None or isinstance(raw_val, bool):
                raise ValueError(f"数值字段「{field_key}」的筛选值不能为空或布尔值。")
            # 捕获并处理执行过程中的异常
            try:
                num = float(str(raw_val).replace(",", "").strip())
            except ValueError as exc:
                raise ValueError(f"数值字段「{field_key}」的筛选值「{raw_val}」不是合法数字。") from exc
            return int(num) if ftype == "integer" else num
        # 日期与文本统一按去空白字符串处理
        return "" if raw_val is None else str(raw_val).strip()

    def execute(self, spec_req: QuerySpec, paginate: bool = True) -> dict[str, Any]:
        """
        执行统一受限查询并返回单据视图、明细视图、分单位汇总与版本差异报告。

        参数：
            spec_req: 经过 Pydantic 校验的 QuerySpec 请求。
            paginate: 是否按 page/page_size 分页（导出场景传 False 以避免截断）。

        返回值：
            结构化查询响应字典。
        """
        # 查询模板及对应版本规格（不传 version_id 时取当前启用版本）
        tpl_info = self.repo.get_template_version(spec_req.template_id, spec_req.version_id)
        # 判断条件 UnaryOp 是否成立
        if not tpl_info:
            raise ValueError(f"未找到模板或指定版本：{spec_req.template_id}")
        tpl_spec: TemplateSpec = tpl_info["spec"]
        # 构建字段白名单，防止未声明字段注入查询
        whitelist = self._build_field_whitelist(tpl_spec)
        # 记录本次查询时的缓存版本号，保证读取到最新已确认数据
        observed_epoch = self.repo.db.cache_epoch

        # 1. 构建参数化 WHERE 子句（强制只查 status = 'committed' 正式记录）
        where_clauses: list[str] = ["r.template_id = ?", "r.status = 'committed'"]
        # 初始化带类型标注的变量 params
        params: list[Any] = [spec_req.template_id]

        # 按需追加指定版本、业务日期区间、来源类型与关键词模糊匹配条件
        if spec_req.version_id:
            where_clauses.append("r.version_id = ?")
            # 向列表追加元素（params.append）
            params.append(spec_req.version_id)
        # 判断条件 spec_req.date_from 是否成立
        if spec_req.date_from:
            where_clauses.append("r.record_date >= ?")
            # 向列表追加元素（params.append）
            params.append(spec_req.date_from)
        # 判断条件 spec_req.date_to 是否成立
        if spec_req.date_to:
            where_clauses.append("r.record_date <= ?")
            # 向列表追加元素（params.append）
            params.append(spec_req.date_to)
        # 判断条件 spec_req.source_types 是否成立
        if spec_req.source_types:
            placeholders = ",".join("?" for _ in spec_req.source_types)
            where_clauses.append(f"r.source_type IN ({placeholders})")
            # 调用 params.extend
            params.extend(spec_req.source_types)
        # 判断条件 BoolOp 是否成立
        if spec_req.keyword and spec_req.keyword.strip():
            kw = f"%{spec_req.keyword.strip()}%"
            # 向列表追加元素（where_clauses.append）
            where_clauses.append(
                "(COALESCE(r.primary_subject, '') LIKE ? OR COALESCE(r.header_json, '') LIKE ? "
                "OR COALESCE(li.material_or_item, '') LIKE ? OR COALESCE(li.row_json, '') LIKE ?)"
            )
            # 调用 params.extend
            params.extend([kw, kw, kw, kw])

        # 2. 按字段白名单编译受限 field_filters（存在子查询关联 record_field_values）
        for flt in spec_req.field_filters:
            # 判断条件 Compare 是否成立
            if flt.field_key not in whitelist:
                raise ValueError(f"字段「{flt.field_key}」不在模板允许的筛选白名单中。")
            # 设置 Tuple 的值
            scope, ftype = whitelist[flt.field_key]
            # 选择与字段类型匹配的规范化索引列
            val_col = "fv.value_num" if ftype in ("number", "integer") else ("fv.value_date" if ftype == "date" else "fv.value_text")
            scope_cond = "fv.record_id = r.record_id" if scope == "header" else "fv.item_id = li.item_id"

            if flt.op == "eq":
                # 按字段类型转换参数，确保数值比较准确
                coerced = self._coerce_filter_value(flt.value, ftype, flt.field_key)
                # 向列表追加元素（where_clauses.append）
                where_clauses.append(
                    f"EXISTS (SELECT 1 FROM record_field_values fv WHERE {scope_cond} AND fv.field_key = ? AND {val_col} = ?)"
                )
                # 调用 params.extend
                params.extend([flt.field_key, coerced])
            elif flt.op == "contains":
                # contains 始终对文本索引做模糊匹配
                kw_val = "" if flt.value is None else str(flt.value).strip()
                # 向列表追加元素（where_clauses.append）
                where_clauses.append(
                    f"EXISTS (SELECT 1 FROM record_field_values fv WHERE {scope_cond} AND fv.field_key = ? AND COALESCE(fv.value_text, '') LIKE ?)"
                )
                params.extend([flt.field_key, f"%{kw_val}%"])
            elif flt.op == "gte":
                # 调用 self._coerce_filter_value() 并赋值给 coerced
                coerced = self._coerce_filter_value(flt.value, ftype, flt.field_key)
                # 向列表追加元素（where_clauses.append）
                where_clauses.append(
                    f"EXISTS (SELECT 1 FROM record_field_values fv WHERE {scope_cond} AND fv.field_key = ? AND {val_col} >= ?)"
                )
                # 调用 params.extend
                params.extend([flt.field_key, coerced])
            elif flt.op == "lte":
                # 调用 self._coerce_filter_value() 并赋值给 coerced
                coerced = self._coerce_filter_value(flt.value, ftype, flt.field_key)
                # 向列表追加元素（where_clauses.append）
                where_clauses.append(
                    f"EXISTS (SELECT 1 FROM record_field_values fv WHERE {scope_cond} AND fv.field_key = ? AND {val_col} <= ?)"
                )
                # 调用 params.extend
                params.extend([flt.field_key, coerced])
            elif flt.op == "in":
                # 设置 raw_vals 的值
                raw_vals = flt.value if isinstance(flt.value, list) else [flt.value]
                # 判断条件 UnaryOp 是否成立
                if not raw_vals:
                    # 跳过本次循环，继续处理下一项
                    continue
                # 对 IN 列表逐元素执行类型转换
                coerced_vals = [self._coerce_filter_value(v, ftype, flt.field_key) for v in raw_vals]
                ph = ",".join("?" for _ in coerced_vals)
                # 向列表追加元素（where_clauses.append）
                where_clauses.append(
                    f"EXISTS (SELECT 1 FROM record_field_values fv WHERE {scope_cond} AND fv.field_key = ? AND {val_col} IN ({ph}))"
                )
                # 向列表追加元素（params.append）
                params.append(flt.field_key)
                # 调用 params.extend
                params.extend(coerced_vals)

        where_sql = " AND ".join(where_clauses)
        compiled_sql = f"""
            SELECT
                r.record_id,
                r.seq_no,
                r.version_id,
                tv.version_no,
                tv.schema_compatibility_key,
                r.source_type,
                r.source_sheet,
                r.source_row_no AS record_source_row_no,
                r.record_date,
                r.primary_subject,
                r.header_json,
                r.computed_total_amount,
                r.missing_price_count,
                r.generated_file_path,
                r.created_at,
                li.item_id,
                li.row_index,
                li.source_row_no AS item_source_row_no,
                li.material_or_item,
                li.spec,
                li.unit,
                li.quantity,
                li.unit_price,
                li.amount,
                li.missing_price,
                li.row_json
            FROM form_records r
            JOIN template_versions tv ON tv.version_id = r.version_id
            LEFT JOIN form_line_items li ON li.record_id = r.record_id
            WHERE {where_sql}
            ORDER BY r.record_date DESC, r.seq_no DESC, li.row_index ASC
        """

        # 二次静态纵深审计（即使参数化编译后也必须过 AST 闸门）
        assert_readonly_sql(compiled_sql)

        # 通过严格只读连接（mode=ro + query_only=ON）执行查询
        with self.repo.db.read_connection() as conn:
            # 调用 conn.execute().fetchall() 并赋值给 rows
            rows = conn.execute(compiled_sql, params).fetchall()

        # 3. 检查命中记录中是否存在不兼容的模板版本口径，并分版本独立累计金额与分单位数量
        compat_versions: dict[str, dict[str, Any]] = {}
        # 遍历 rows 中的每一项
        for row in rows:
            ckey = row["schema_compatibility_key"]
            # 判断条件 Compare 是否成立
            if ckey not in compat_versions:
                # 设置 compat_versions[...] 的值
                compat_versions[ckey] = {
                    "schema_compatibility_key": ckey,
                    "version_id": row["version_id"],
                    "version_no": row["version_no"],
                    "record_ids": set(),
                    "matched_item_count": 0,
                    "matched_total_amount": 0.0,
                    "has_amount": False,
                    "unit_qty_map": {},
                }
            # 设置 bucket 的值
            bucket = compat_versions[ckey]
            bucket["record_ids"].add(row["record_id"])
            if row["item_id"] is not None:
                bucket["matched_item_count"] += 1
                if row["amount"] is not None:
                    bucket["matched_total_amount"] = round(bucket["matched_total_amount"] + float(row["amount"]), 4)
                    bucket["has_amount"] = True
                if row["quantity"] is not None:
                    u_key = row["unit"] or "未标单位"
                    bucket["unit_qty_map"][u_key] = round(bucket["unit_qty_map"].get(u_key, 0.0) + float(row["quantity"]), 4)

        # 设置 has_incompatible_versions 的值
        has_incompatible_versions = len(compat_versions) > 1
        # 设置 version_incompatibility_notice 的值
        version_incompatibility_notice = (
            "命中记录包含字段/单位口径不兼容的多个模板版本，已按版本分别统计，未强行跨版本合并金额与数量。"
            if has_incompatible_versions
            else None
        )
        # 设置 version_breakdown 的值
        version_breakdown = [
            {
                "schema_compatibility_key": v["schema_compatibility_key"],
                "version_id": v["version_id"],
                "version_no": v["version_no"],
                "distinct_record_count": len(v["record_ids"]),
                "matched_item_count": v["matched_item_count"],
                "matched_total_amount": v["matched_total_amount"] if v["has_amount"] else None,
                "unit_aggregates": [
                    {"unit": u, "total_quantity": q}
                    for u, q in v["unit_qty_map"].items()
                ],
            }
            for v in compat_versions.values()
        ]

        # 4. 严格去重组装单据视图与明细视图，并按单位分别汇总
        record_map: dict[str, dict[str, Any]] = {}
        # 初始化带类型标注的变量 matched_items
        matched_items: list[dict[str, Any]] = []
        # 初始化带类型标注的变量 unit_qty_map
        unit_qty_map: dict[str, float] = {}
        # 设置 matched_total_amt 的值
        matched_total_amt = 0.0
        # 设置 has_any_matched_amt 的值
        has_any_matched_amt = False
        # 设置 missing_price_rows 的值
        missing_price_rows = 0

        # 遍历 rows 中的每一项
        for row in rows:
            rid = row["record_id"]
            # 判断条件 Compare 是否成立
            if rid not in record_map:
                # 设置 record_map[...] 的值
                record_map[rid] = {
                    "record_id": rid,
                    "seq_no": row["seq_no"],
                    "version_id": row["version_id"],
                    "version_no": row["version_no"],
                    "source_type": row["source_type"],
                    "source_sheet": row["source_sheet"],
                    "record_date": row["record_date"],
                    "primary_subject": row["primary_subject"],
                    "header": json.loads(row["header_json"] or "{}"),
                    # 整单参考金额（去重）
                    "computed_total_amount": row["computed_total_amount"],
                    # 本次筛选命中的明细小计（防止把整单金额当筛选金额）
                    "matched_subtotal_amount": None,
                    "missing_price_count": row["missing_price_count"],
                    "generated_file_path": row["generated_file_path"],
                    "created_at": row["created_at"],
                }

            if row["item_id"] is not None:
                amt = row["amount"]
                # 判断条件 Compare 是否成立
                if amt is not None:
                    # 累加更新 matched_total_amt
                    matched_total_amt += float(amt)
                    # 设置 has_any_matched_amt 的值
                    has_any_matched_amt = True
                    prev_sub = record_map[rid]["matched_subtotal_amount"] or 0.0
                    record_map[rid]["matched_subtotal_amount"] = round(prev_sub + float(amt), 4)
                if row["missing_price"]:
                    # 累加更新 missing_price_rows
                    missing_price_rows += 1
                if row["quantity"] is not None:
                    u_key = row["unit"] or "未标单位"
                    unit_qty_map[u_key] = round(unit_qty_map.get(u_key, 0.0) + float(row["quantity"]), 4)

                # 向列表追加元素（matched_items.append）
                matched_items.append(
                    {
                        "item_id": row["item_id"],
                        "record_id": rid,
                        "seq_no": row["seq_no"],
                        "record_date": row["record_date"],
                        "primary_subject": row["primary_subject"],
                        "source_type": row["source_type"],
                        "source_row_no": row["item_source_row_no"] or row["record_source_row_no"],
                        "material_or_item": row["material_or_item"],
                        "spec": row["spec"],
                        "unit": row["unit"],
                        "quantity": row["quantity"],
                        "unit_price": row["unit_price"],
                        "amount": amt,
                        "missing_price": bool(row["missing_price"]),
                        "row_data": json.loads(row["row_json"] or "{}"),
                    }
                )

        # 调用 list() 并赋值给 matched_records
        matched_records = list(record_map.values())
        # 5. 可选分组统计（例如费用报销单按部门/费用类别分组）
        grouped_summary: list[dict[str, Any]] = []
        # 判断条件 spec_req.group_by_field 是否成立
        if spec_req.group_by_field:
            # 判断条件 Compare 是否成立
            if spec_req.group_by_field not in whitelist:
                raise ValueError(f"分组字段「{spec_req.group_by_field}」不在白名单中。")
            # 设置 Tuple 的值
            grp_scope, _ = whitelist[spec_req.group_by_field]
            # 初始化带类型标注的变量 buckets
            buckets: dict[str, dict[str, Any]] = {}
            if grp_scope == "header":
                # 遍历 matched_records 中的每一项
                for rec in matched_records:
                    g_val = str(rec["header"].get(spec_req.group_by_field) or "未填写")
                    b = buckets.setdefault(g_val, {"group_value": g_val, "record_count": 0, "matched_amount": 0.0, "has_amount": False})
                    b["record_count"] += 1
                    if rec["matched_subtotal_amount"] is not None:
                        b["matched_amount"] = round(b["matched_amount"] + float(rec["matched_subtotal_amount"]), 4)
                        b["has_amount"] = True
            else:
                # 遍历 matched_items 中的每一项
                for it in matched_items:
                    g_val = str(it["row_data"].get(spec_req.group_by_field) or "未填写")
                    b = buckets.setdefault(g_val, {"group_value": g_val, "item_count": 0, "matched_amount": 0.0, "has_amount": False})
                    b["item_count"] += 1
                    if it["amount"] is not None:
                        b["matched_amount"] = round(b["matched_amount"] + float(it["amount"]), 4)
                        b["has_amount"] = True
            # 设置 grouped_summary 的值
            grouped_summary = [
                {k: v for k, v in b.items() if k != "has_amount"} | {"matched_amount": b["matched_amount"] if b["has_amount"] else None}
                for b in buckets.values()
            ]

        # 6. 分页切片（导出模式 paginate=False 时返回完整命中集，避免超过 500 条被静默截断）
        if paginate:
            # 设置 start 的值
            start = (spec_req.page - 1) * spec_req.page_size
            # 设置 end 的值
            end = start + spec_req.page_size
            paged_records = matched_records[start:end] if spec_req.view_mode == "records" else matched_records
            paged_items = matched_items[start:end] if spec_req.view_mode == "line_items" else matched_items
        else:
            # 设置 paged_records 的值
            paged_records = matched_records
            # 设置 paged_items 的值
            paged_items = matched_items

        # 汇总去重整单参考金额（存在不兼容版本时严禁强行跨版本合并金额与数量）
        distinct_whole_sum = 0.0
        # 设置 has_whole 的值
        has_whole = False
        # 遍历 matched_records 中的每一项
        for rec in matched_records:
            if rec["computed_total_amount"] is not None:
                distinct_whole_sum += float(rec["computed_total_amount"])
                # 设置 has_whole 的值
                has_whole = True

        # 设置 top_whole_amount 的值
        top_whole_amount = None if has_incompatible_versions else (round(distinct_whole_sum, 4) if has_whole else None)
        # 设置 top_matched_amount 的值
        top_matched_amount = None if has_incompatible_versions else (round(matched_total_amt, 4) if has_any_matched_amt else None)
        # 设置 top_unit_aggs 的值
        top_unit_aggs = [] if has_incompatible_versions else [
            {"unit": u, "total_quantity": q}
            for u, q in unit_qty_map.items()
        ]

        # 返回 Dict 处理结果
        return {
            "cache_epoch": observed_epoch,
            "template_id": spec_req.template_id,
            "template_name": tpl_info["name"],
            "view_mode": spec_req.view_mode,
            "has_records": len(matched_records) > 0,
            "has_incompatible_versions": has_incompatible_versions,
            "version_incompatibility_notice": version_incompatibility_notice,
            "version_breakdown": version_breakdown,
            "summary": {
                "distinct_record_count": len(matched_records),
                "matched_item_count": len(matched_items),
                "distinct_whole_records_amount": top_whole_amount,
                "matched_total_amount": top_matched_amount,
                "missing_price_rows": missing_price_rows,
                "unit_aggregates": top_unit_aggs,
                "grouped_summary": grouped_summary,
            },
            "matched_records": paged_records,
            "matched_items": paged_items,
            "page": spec_req.page,
            "page_size": spec_req.page_size,
        }
