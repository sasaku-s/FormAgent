"""
FormAgent 离线确定性规则提取器与手改锁合并引擎。

模块定位：
    1. 在零外部网络、零模型密钥的默认模式下，基于模板字段的中文 label/aliases/field_type/
       semantic_role 动态解析用户自然语言录入；
    2. 按项目配置时区（默认 Asia/Shanghai）将「今天」「昨天」「前天」换算为标准 YYYY-MM-DD
       并附带换算说明，对缺年份（如「12月16日」）和模糊词（「前两天」「上周」）生成追问；
    3. 识别必填缺失、单位不明与数值冲突，生成清晰追问列表；
    4. 实现「手改优先（manually_edited 锁）」合并引擎：已人工修改的字段绝不静默覆盖，
       若后续提取值与之冲突则写入 conflicts 交用户决定；
    5. 实时计算已确认规则下的参考总金额，缺单价/缺金额保持 None 并统计 missing_price_count。

核心边界：
    - 不硬编码任何特定行业表单字段，通用支持材料进场单、费用报销单及用户自建模板。
    - 离线模式下绝不发起任何网络请求。

外部依赖：
    - re / datetime / zoneinfo（Python 标准库）
    - formagent.config.DEFAULT_TIMEZONE
    - formagent.schemas
"""

# ==================== 【块 1】标准库与内部契约导入 ====================
from __future__ import annotations

import re  # 正则提取日期、键值片段与数字单位
from datetime import datetime, timedelta  # 相对日期换算
from typing import Any  # 通用类型标注
from zoneinfo import ZoneInfo  # 项目时区解释

from formagent.config import DEFAULT_TIMEZONE  # 默认项目时区
from formagent.schemas import (  # 草稿、追问、冲突与响应契约
    DraftPayload,
    ExtractResponse,
    FieldConflict,
    FollowUpQuestion,
    TemplateSpec,
)

# 模糊日期表达词表（触发追问，不强行猜测具体某天）
_AMBIGUOUS_DATE_WORDS = ("前两天", "这几天", "前几天", "上周", "上个月", "最近", "近期", "前阵子")
# 常见计量单位词表（用于从数量表达式中拆分数字与单位）
_UNIT_PATTERN = r"(吨|t|T|方|立方米|m3|m³|千克|公斤|kg|克|g|米|m|厘米|根|件|套|台|张|箱|袋|桶|瓶|支|卷|块|平米|㎡|次|项|元)"


# ==================== 【块 2】通用数值与日期解析辅助 ====================
def _to_float_or_none(val: Any) -> float | None:
    """
    安全将值转为 float，空值或非数字返回 None（绝不返回 0）。

    参数：
        val: 待转换值。

    返回值：
        浮点数或 None。
    """
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val)
    txt = str(val).strip().replace(",", "")
    if not txt:
        return None
    try:
        return float(txt)
    except ValueError:
        return None


def _parse_date_expressions(
    user_text: str,
    tz_name: str,
    existing_date_val: str | None = None,
) -> tuple[str | None, str | None, list[FollowUpQuestion]]:
    """
    从自然语言中解析标准日期、相对日期或识别缺年份/模糊日期追问。

    参数：
        user_text: 用户输入文本。
        tz_name: 项目时区名称（如 Asia/Shanghai）。
        existing_date_val: 草稿中已有的日期值（例如前轮遗留的 'MM-DD' 片段）。

    返回值：
        (解析出的 YYYY-MM-DD 或 None, derived_hint 或 None, 追问列表)。
    """
    questions: list[FollowUpQuestion] = []
    now_local = datetime.now(ZoneInfo(tz_name)).date()

    # 1. 检测模糊日期词
    for w in _AMBIGUOUS_DATE_WORDS:
        if w in user_text:
            questions.append(
                FollowUpQuestion(
                    field_key="__date__",
                    question=f"检测到模糊日期表达「{w}」，请补充具体年月日（格式 YYYY-MM-DD）。",
                    reason="ambiguous_date",
                )
            )
            return (None, None, questions)

    # 2. 匹配完整 ISO 日期 YYYY-MM-DD 或 YYYY/M/D
    m_iso = re.search(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})", user_text)
    if m_iso:
        y, mo, d = int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3))
        try:
            dt = datetime(y, mo, d).date()
            return (dt.strftime("%Y-%m-%d"), None, questions)
        except ValueError:
            pass

    # 3. 匹配中文完整年月日：2026年12月16日
    m_cn_full = re.search(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]", user_text)
    if m_cn_full:
        y, mo, d = int(m_cn_full.group(1)), int(m_cn_full.group(2)), int(m_cn_full.group(3))
        try:
            dt = datetime(y, mo, d).date()
            return (dt.strftime("%Y-%m-%d"), None, questions)
        except ValueError:
            pass

    # 4. 匹配明确相对日期：「今天」「昨天」「前天」
    for word, delta_days in (("今天", 0), ("今日", 0), ("昨天", -1), ("昨日", -1), ("前天", -2)):
        if word in user_text:
            target_dt = now_local + timedelta(days=delta_days)
            hint = f"由「{word}」按 {tz_name} 时区换算为 {target_dt.strftime('%Y-%m-%d')}，请核对"
            return (target_dt.strftime("%Y-%m-%d"), hint, questions)

    # 5. 匹配仅补充年份的场景（例如前轮有 MM-DD，本轮用户补充“2026年”）
    m_year_only = re.search(r"(\d{4})\s*年", user_text)
    if m_year_only and existing_date_val and existing_date_val.startswith("MISSING_YEAR:"):
        _, mm_dd = existing_date_val.split(":", 1)
        y = int(m_year_only.group(1))
        mo, d = [int(x) for x in mm_dd.split("-")]
        try:
            dt = datetime(y, mo, d).date()
            return (dt.strftime("%Y-%m-%d"), f"由补充年份 {y} 与月日 {mm_dd} 合成", questions)
        except ValueError:
            pass

    # 6. 匹配缺年份的月日表达（如“12月16日”）-> 暂存标记并追问年份
    m_md = re.search(r"(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]", user_text)
    if m_md:
        mo, d = int(m_md.group(1)), int(m_md.group(2))
        questions.append(
            FollowUpQuestion(
                field_key="__date__",
                question=f"您提到了 {mo} 月 {d} 日，但模板需要完整日期，请补充年份（如 2026 年）。",
                reason="missing_year",
            )
        )
        return (f"MISSING_YEAR:{mo:02d}-{d:02d}", None, questions)

    return (None, None, questions)


# ==================== 【块 3】表头与明细动态规则解析 ====================
def _extract_header_candidates(
    user_text: str,
    spec: TemplateSpec,
    tz_name: str,
    current_header: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, str], list[FollowUpQuestion]]:
    """
    基于模板 header_fields 的中文标签与别名动态提取表头字段候选值。

    参数：
        user_text: 用户自然语言输入。
        spec: 模板绑定规格。
        tz_name: 项目时区。
        current_header: 当前草稿表头。

    返回值：
        (新提取的表头字段字典, 日期换算提示字典, 追问列表)。
    """
    extracted: dict[str, Any] = {}
    derived_hints: dict[str, str] = {}
    questions: list[FollowUpQuestion] = []

    # 先查找是否有日期语义字段已有缺年占位
    existing_missing_year = None
    for hf in spec.header_fields:
        if hf.semantic_role == "date":
            v = current_header.get(hf.field_key)
            if isinstance(v, str) and v.startswith("MISSING_YEAR:"):
                existing_missing_year = v
                break

    parsed_date, date_hint, date_qs = _parse_date_expressions(user_text, tz_name, existing_missing_year)
    questions.extend(date_qs)

    for hf in spec.header_fields:
        # 1. 日期语义字段优先填入解析出的日期
        if hf.semantic_role == "date" and parsed_date:
            extracted[hf.field_key] = parsed_date
            if date_hint:
                derived_hints[hf.field_key] = date_hint
            continue

        # 2. 按标签及别名匹配显式「标签：值」或「标签为值」结构
        names = [hf.label] + list(hf.aliases)
        matched_val = None
        for nm in names:
            esc = re.escape(nm)
            # 匹配如 "验收人：张三"、"验收人张三"、"供应商 华东建材"
            pat = rf"(?:{esc})\s*(?:[:：为是])?\s*([^\s，,。；;\n]+)"
            m = re.search(pat, user_text)
            if m:
                candidate = m.group(1).strip("，,。；;")
                if candidate:
                    matched_val = candidate
                    break

        # 3. 针对常见无标签自然句式兜底（如“华东建材供货”、“阳光花园二期进了...”）
        if matched_val is None and any(k in "".join(names) for k in ("供货", "供应商")):
            m_sup = re.search(r"([^\s，,。；;]{2,16}?)(?:供货|供应)", user_text)
            if m_sup:
                matched_val = m_sup.group(1).strip()
        if matched_val is None and any(k in "".join(names) for k in ("项目", "工程")):
            # 先按顺序剔除常见完整/缺年/相对日期前缀，避免把「2026年12月16日」误吞入项目名称
            text_no_date = re.sub(
                r"\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*[日号][\s，,、。；;]*",
                " ",
                user_text,
            )
            text_no_date = re.sub(r"\d{4}[-/]\d{1,2}[-/]\d{1,2}[\s，,、。；;]*", " ", text_no_date)
            text_no_date = re.sub(r"\d{1,2}\s*月\s*\d{1,2}\s*[日号][\s，,、。；;]*", " ", text_no_date)
            text_no_date = re.sub(r"(?:今天|今日|昨天|昨日|前天)[\s，,、。；;]*", " ", text_no_date)
            m_proj = re.search(r"([^\s，,。；;]{2,18}?)(?:进了|采购|进场|发生)", text_no_date)
            if m_proj and m_proj.group(1).strip():
                matched_val = m_proj.group(1).strip()

        if matched_val is not None:
            if hf.field_type in ("number", "integer"):
                num = _to_float_or_none(matched_val)
                if num is not None:
                    extracted[hf.field_key] = int(num) if hf.field_type == "integer" else num
            else:
                extracted[hf.field_key] = matched_val

    return (extracted, derived_hints, questions)


def _extract_detail_candidates(user_text: str, spec: TemplateSpec) -> list[dict[str, Any]]:
    """
    基于模板 detail_table.columns 动态从文本中切分并提取多行明细记录。

    参数：
        user_text: 用户自然语言输入。
        spec: 模板绑定规格。

    返回值：
        提取出的明细行字典列表。
    """
    if not spec.detail_table.enabled or not spec.detail_table.columns:
        return []

    role_col: dict[str, str] = {}
    for col in spec.detail_table.columns:
        if col.semantic_role != "none" and col.semantic_role not in role_col:
            role_col[col.semantic_role] = col.field_key

    # 按中文句号、分号、换行拆分为候选片段
    clauses = [c.strip() for c in re.split(r"[。；;\n]+", user_text) if c.strip()]
    # 若仅有一句长句且包含多个“每X Y元”或“单价”模式，按逗号进一步拆分并分组
    expanded_clauses: list[str] = []
    for cl in clauses:
        parts = [p.strip() for p in re.split(r"[，,]+", cl) if p.strip()]
        buf = ""
        for p in parts:
            # 遇到价格描述（每吨/每方/单价/元）优先并入当前物料子句，再切下一行
            if buf and re.search(r"(每" + _UNIT_PATTERN + r"|单价|元)", p):
                buf = f"{buf}，{p}"
                expanded_clauses.append(buf)
                buf = ""
            elif buf:
                expanded_clauses.append(buf)
                buf = p
            else:
                buf = p
        if buf:
            expanded_clauses.append(buf)

    items: list[dict[str, Any]] = []
    for seg in expanded_clauses:
        # 必须包含数字（数量、单价或金额之一）才视为有效明细片段
        m_qty_unit = re.search(rf"(\d+(?:\.\d+)?)\s*{_UNIT_PATTERN}", seg)
        m_price = re.search(r"(?:每[^\d\s]{1,3}|单价\s*[:：]?)\s*(\d+(?:\.\d+)?)\s*元?", seg)
        m_explicit_amt = re.search(r"(?:金额|合计|共|总价|费用)\s*[:：]?\s*(\d+(?:\.\d+)?)\s*元?", seg)
        if not (m_qty_unit or m_price or m_explicit_amt):
            continue

        row_dict: dict[str, Any] = {}
        # 提取数量与单位
        if m_qty_unit:
            q_num = _to_float_or_none(m_qty_unit.group(1))
            u_str = m_qty_unit.group(2)
            # 若匹配到“元”且同时有“每X Y元”，把“X元”留作金额而非数量
            if u_str == "元" and not m_explicit_amt:
                if "amount" in role_col and q_num is not None:
                    row_dict[role_col["amount"]] = q_num
            else:
                if "quantity" in role_col and q_num is not None:
                    row_dict[role_col["quantity"]] = q_num
                if "unit" in role_col and u_str:
                    row_dict[role_col["unit"]] = u_str

        # 提取单价
        if m_price and "unit_price" in role_col:
            p_num = _to_float_or_none(m_price.group(1))
            if p_num is not None:
                row_dict[role_col["unit_price"]] = p_num

        # 提取显式金额
        if m_explicit_amt and "amount" in role_col:
            a_num = _to_float_or_none(m_explicit_amt.group(1))
            if a_num is not None:
                row_dict[role_col["amount"]] = a_num

        # 提取名称/科目（取数量数字之前的有效名词片段）
        if "material_or_item" in role_col:
            prefix = seg[: m_qty_unit.start()] if m_qty_unit else seg
            # 去掉常见引导词，保留最后一段核心名词
            cleaned = re.sub(r"^.*?(?:供货|采购|进了|领用|报销|包括|含)\s*", "", prefix).strip(" ：:，,")
            if cleaned:
                row_dict[role_col["material_or_item"]] = cleaned

        if row_dict:
            items.append(row_dict)

    return items


# ==================== 【块 4】手改锁保护合并与总额试算 ====================
def compute_draft_totals(draft: DraftPayload, spec: TemplateSpec) -> tuple[float | None, int]:
    """
    依据模板已确认的语义角色试算草稿总金额与缺价行数（缺价绝不计 0）。

    参数：
        draft: 当前草稿对象。
        spec: 模板绑定规格。

    返回值：
        (参考总金额或 None, 缺单价/缺金额行数)。
    """
    role_col: dict[str, str] = {}
    for col in spec.detail_table.columns:
        if col.semantic_role != "none" and col.semantic_role not in role_col:
            role_col[col.semantic_role] = col.field_key

    total = 0.0
    has_amount = False
    missing_cnt = 0
    has_price_cfg = ("unit_price" in role_col) or ("amount" in role_col)
    # 读取已被人工手动修改并锁定的明细单元格集合
    locked_cells = set(draft.manually_edited_item_cells)
    amt_key = role_col.get("amount", "")

    for idx, row in enumerate(draft.items):
        qty = _to_float_or_none(row.get(role_col.get("quantity", "")))
        price = _to_float_or_none(row.get(role_col.get("unit_price", "")))
        explicit_amt = _to_float_or_none(row.get(amt_key))
        # 判断当前行的金额格是否被人工手改锁定
        amt_locked = bool(amt_key and f"{idx}.{amt_key}" in locked_cells)

        if amt_locked:
            # 严格遵守手改优先原则：不覆盖人工锁定金额，直接以锁定值参与试算
            amt: float | None = round(explicit_amt, 4) if explicit_amt is not None else None
        elif qty is not None and price is not None:
            amt = round(qty * price, 4)
            # 仅在金额格未被人工锁定时同步刷新试算金额
            if amt_key:
                row[amt_key] = amt
        else:
            amt = round(explicit_amt, 4) if explicit_amt is not None else None

        # 缺单价/缺金额时不计入 total 且计数 missing_cnt，避免把缺失当成 0 元
        if has_price_cfg and amt is None:
            missing_cnt += 1
        elif amt is not None:
            total += amt
            has_amount = True

    # 全缺价或未配置金额列时返回 None，区分“无可用金额”与“真实合计为 0”
    return (round(total, 4) if has_amount else None, missing_cnt)


def merge_draft_with_manual_lock(
    current_draft: DraftPayload | None,
    template_id: str,
    version_id: str,
    spec: TemplateSpec,
    new_header: dict[str, Any],
    new_items: list[dict[str, Any]],
    new_derived_hints: dict[str, str],
) -> tuple[DraftPayload, list[FieldConflict], list[FollowUpQuestion]]:
    """
    将新提取结果合并进现有草稿，严格执行「手改优先（manually_edited 锁）」。

    参数：
        current_draft: 原草稿对象（首轮为 None）。
        template_id: 模板 ID。
        version_id: 模板版本 ID。
        spec: 模板规格。
        new_header: 本轮新提取的表头字段。
        new_items: 本轮新提取的明细行列表。
        new_derived_hints: 本轮日期换算提示。

    返回值：
        (合并后的 DraftPayload, 冲突列表, 必填/缺项追问列表)。
    """
    draft = (
        current_draft.model_copy(deep=True)
        if current_draft is not None
        else DraftPayload(template_id=template_id, version_id=version_id)
    )
    conflicts: list[FieldConflict] = []
    questions: list[FollowUpQuestion] = []
    locked_headers = set(draft.manually_edited_header_keys)
    locked_cells = set(draft.manually_edited_item_cells)
    header_label_map = {hf.field_key: hf.label for hf in spec.header_fields}

    # 1. 合并表头字段，保护已手改字段不被覆盖
    for key, val in new_header.items():
        if val is None or val == "":
            continue
        if key in locked_headers:
            old_val = draft.header.get(key)
            if str(old_val or "").strip() != str(val).strip():
                lbl = header_label_map.get(key, key)
                conflicts.append(
                    FieldConflict(
                        scope="header",
                        row_index=None,
                        field_key=key,
                        label=lbl,
                        manual_value=old_val,
                        extracted_value=val,
                        message=f"表头「{lbl}」已被您手动修改为「{old_val}」，新识别到「{val}」，已保留您的修改，请确认是否替换。",
                    )
                )
            continue
        draft.header[key] = val

    for k, h in new_derived_hints.items():
        if k not in locked_headers:
            draft.derived_hints[k] = h

    # 2. 合并明细行（若本轮提取出新明细则按行索引对齐更新或追加，同样遵守手改锁）
    col_label_map = {c.field_key: c.label for c in spec.detail_table.columns}
    for idx, new_row in enumerate(new_items):
        if idx < len(draft.items):
            target_row = draft.items[idx]
            for fkey, fval in new_row.items():
                cell_id = f"{idx}.{fkey}"
                if cell_id in locked_cells:
                    old_v = target_row.get(fkey)
                    if str(old_v or "").strip() != str(fval).strip():
                        lbl = col_label_map.get(fkey, fkey)
                        conflicts.append(
                            FieldConflict(
                                scope="detail",
                                row_index=idx,
                                field_key=fkey,
                                label=lbl,
                                manual_value=old_v,
                                extracted_value=fval,
                                message=f"第 {idx + 1} 行「{lbl}」已手动修改为「{old_v}」，新识别到「{fval}」，已保留您的修改。",
                            )
                        )
                    continue
                target_row[fkey] = fval
        else:
            draft.items.append(new_row)

    # 3. 检查模板必填表头与单位缺失情况，生成明确追问
    for hf in spec.header_fields:
        val = draft.header.get(hf.field_key)
        if hf.required and (val is None or str(val).strip() == "" or str(val).startswith("MISSING_YEAR:")):
            questions.append(
                FollowUpQuestion(
                    field_key=hf.field_key,
                    question=f"请补充必填表头「{hf.label}」。",
                    reason="missing_required",
                )
            )

    role_col = {c.semantic_role: c for c in spec.detail_table.columns if c.semantic_role != "none"}
    if "quantity" in role_col and "unit" in role_col:
        qty_key = role_col["quantity"].field_key
        unit_key = role_col["unit"].field_key
        for idx, row in enumerate(draft.items):
            if row.get(qty_key) is not None and not row.get(unit_key) and not role_col["quantity"].unit:
                questions.append(
                    FollowUpQuestion(
                        field_key=f"{idx}.{unit_key}",
                        question=f"第 {idx + 1} 行数量已填写，但计量单位不明，请补充单位（如 吨/方/件）。",
                        reason="unit_unclear",
                    )
                )

    return (draft, conflicts, questions)


# ==================== 【块 5】离线提取器对外统一入口 ====================
def extract_offline(
    template_id: str,
    version_id: str,
    spec: TemplateSpec,
    user_text: str,
    current_draft: DraftPayload | None = None,
    timezone_name: str | None = None,
    extra_notices: list[str] | None = None,
) -> ExtractResponse:
    """
    执行离线确定性规则提取、手改锁合并与金额试算。

    参数：
        template_id: 模板 ID。
        version_id: 模板版本 ID。
        spec: 模板绑定规格。
        user_text: 用户自然语言录入内容。
        current_draft: 上一轮草稿（多轮补全时传入）。
        timezone_name: 可选项目时区覆盖。
        extra_notices: 上层附加提示列表。

    返回值：
        ExtractResponse 结构化提取结果。
    """
    tz = timezone_name or DEFAULT_TIMEZONE
    cur_header = current_draft.header if current_draft else {}

    new_header, derived_hints, date_qs = _extract_header_candidates(user_text, spec, tz, cur_header)
    new_items = _extract_detail_candidates(user_text, spec)

    merged_draft, conflicts, req_qs = merge_draft_with_manual_lock(
        current_draft=current_draft,
        template_id=template_id,
        version_id=version_id,
        spec=spec,
        new_header=new_header,
        new_items=new_items,
        new_derived_hints=derived_hints,
    )
    computed_total, missing_price_cnt = compute_draft_totals(merged_draft, spec)

    all_questions = date_qs + req_qs
    notices = list(extra_notices or [])
    if missing_price_cnt > 0:
        notices.append(f"当前有 {missing_price_cnt} 行明细缺少单价或金额，合计金额暂未计入这些行。")

    return ExtractResponse(
        extractor_mode="offline",
        draft=merged_draft,
        follow_up_questions=all_questions,
        conflicts=conflicts,
        computed_total_amount=computed_total,
        missing_price_count=missing_price_cnt,
        notices=notices,
    )
