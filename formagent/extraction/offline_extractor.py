"""
FormAgent 离线确定性规则提取器与手改锁合并引擎。

模块定位：
    1. 在零外部网络、零模型密钥的默认模式下，基于模板字段的中文 label/aliases/field_type/
       semantic_role 动态解析用户自然语言录入；
    2. 按项目配置时区（默认 Asia/Shanghai）将「今天」「昨天」「前天」换算为标准 YYYY-MM-DD
       并附带换算说明，对缺年份（如「12月16日」）和模糊词（「前两天」「上周」）生成追问；
    3. 支持材料进场单、费用报销单（含纯金额与「N张M元」组合句）及用户自定义模板，
       同时严守负例底线（裸人名不瞎绑、缺年份不臆造）；
    4. 检测用户输入中模板无对应字段承接的额外信息，输出 unmapped_hints；
    5. 实现「手改优先（manually_edited 锁）」合并引擎并实时试算参考总金额（缺价绝不计 0）。

核心边界：
    - 离线模式下绝不发起任何网络请求。
    - 缺单价、缺金额严格保持 None 并计入 missing_price_count。

外部依赖：
    - re / datetime / zoneinfo（Python 标准库）
    - formagent.config.DEFAULT_TIMEZONE
    - formagent.schemas
"""

# ==================== 【块 1】标准库与内部契约导入 ====================
from __future__ import annotations

import re  # 正则提取日期、键值片段、数字单位与金额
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
# 物理计量单位词表（刻意排除「元」，避免「2张680元」金额被误吞或丢失）
_UNIT_PATTERN = r"(吨|t|T|方|立方米|m3|m³|千克|公斤|kg|克|g|米|m|厘米|根|件|套|台|张|箱|袋|桶|瓶|支|卷|块|平米|㎡|次|项)"
# 部门名词后缀（仅在报销/部门语境下辅助无冒号提取）
_DEPT_SUFFIX = r"(?:部|办|科|组|处|中心|队|室|院|厂)"
# 常见职务称谓（仅在费用报销/出差语境下识别申请人，避免材料单裸人名误绑）
_TITLE_PERSON_RE = re.compile(r"([\u4e00-\u9fa5]{1,3}(?:总|经理|主任|部长|总监|工|老师))")
# 模板常见未映射扩展字段线索（用于向用户友好提示）
_EXTRA_INFO_KEYS = ("备注", "说明", "电话", "手机", "车牌", "发票号", "收款账号", "账号", "卡号", "开户行")


# ==================== 【块 2】通用数值、文本清洗与日期解析辅助 ====================
def _to_float_or_none(val: Any) -> float | None:
    """
    安全将值转为 float，空值、布尔或非数字返回 None（绝不返回 0）。

    参数：
        val: 待转换值。

    返回值：
        浮点数或 None。
    """
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val)
    txt = str(val).strip().replace(",", "").replace("元", "")
    if not txt:
        return None
    try:
        return float(txt)
    except ValueError:
        return None


def _strip_date_prefixes(text: str) -> str:
    """剔除文本中的完整/缺年/相对日期表达，防止日期混入项目名、部门或品名。"""
    cleaned = re.sub(r"\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*[日号][\s，,、。；;]*", " ", text)
    cleaned = re.sub(r"\d{4}[-/]\d{1,2}[-/]\d{1,2}[\s，,、。；;]*", " ", cleaned)
    cleaned = re.sub(r"\d{1,2}\s*月\s*\d{1,2}\s*[日号][\s，,、。；;]*", " ", cleaned)
    cleaned = re.sub(r"(?:今天|今日|昨天|昨日|前天)[\s，,、。；;]*", " ", cleaned)
    return cleaned.strip()


def _is_expense_context(user_text: str, spec: TemplateSpec) -> bool:
    """判断当前是否属于费用报销/出差类模板或语境（用于安全启用职务称谓与纯金额规则）。"""
    all_labels = " ".join([hf.label for hf in spec.header_fields] + [c.label for c in spec.detail_table.columns])
    tpl_hit = any(k in all_labels for k in ("报销", "费用", "申请", "票据", "事由"))
    txt_hit = any(k in user_text for k in ("报销", "出差", "差旅", "住宿", "办公费", "费用", "高铁", "餐费", "打车"))
    return tpl_hit or txt_hit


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
        existing_date_val: 草稿中已有的日期值（例如前轮遗留的 'MISSING_YEAR:MM-DD'）。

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

    # 5. 匹配仅补充年份的场景（例如前轮有 MISSING_YEAR:MM-DD，本轮用户补充“2026年”）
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

    # 6. 匹配缺年份的月日表达（如“12月16日”）-> 暂存标记并追问年份（严防 B1 回归）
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


# ==================== 【块 3】表头、明细与未映射字段动态解析 ====================
def _extract_unmapped_hints(user_text: str, spec: TemplateSpec) -> list[str]:
    """检测用户输入中显式携带但当前模板无对应字段承接的信息，提示用户避免悄悄丢失。"""
    hints: list[str] = []
    known_text = " ".join(
        [hf.label for hf in spec.header_fields]
        + [a for hf in spec.header_fields for a in hf.aliases]
        + [c.label for c in spec.detail_table.columns]
        + [a for c in spec.detail_table.columns for a in c.aliases]
    )
    for key in _EXTRA_INFO_KEYS:
        m = re.search(rf"{key}\s*[:：]\s*([^，,。；;\n]+)", user_text)
        if not m:
            continue
        # 若模板已有语义相近的字段，不重复提示未映射
        if key in known_text or (key == "说明" and "摘要" in known_text):
            continue
        hints.append(f"输入中的「{key}：{m.group(1).strip()}」在当前模板中没有对应字段，未自动填入。")
    return hints


def _extract_header_candidates(
    user_text: str,
    spec: TemplateSpec,
    tz_name: str,
    current_header: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, str], list[FollowUpQuestion]]:
    """
    基于模板 header_fields 的中文标签与别名动态提取表头字段候选值。

    设计说明：
        - 材料进场单中无角色引导的裸人名（如纯「张三」）严格不绑至验收人，防止 B2 回归。
        - 费用报销语境下支持无冒号自然句式（如「工程部李四申请工地差旅报销」「韩总出差费5000」）。
    """
    extracted: dict[str, Any] = {}
    derived_hints: dict[str, str] = {}
    questions: list[FollowUpQuestion] = []
    is_expense = _is_expense_context(user_text, spec)
    text_no_date = _strip_date_prefixes(user_text)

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

    # 预解析报销自然句式：「(部门)(申请人)申请(事由)」
    m_apply = re.search(
        rf"([\u4e00-\u9fa5A-Za-z0-9]{{1,8}}{_DEPT_SUFFIX})([\u4e00-\u9fa5]{{2,4}}?)申请([^\s，,。；;]+)",
        text_no_date,
    )
    # 预解析无部门版：「(申请人)申请(事由)」
    m_apply_no_dept = None
    if not m_apply:
        m_apply_no_dept = re.search(r"([\u4e00-\u9fa5]{2,4}?)申请([^\s，,。；;]+)", text_no_date)

    for hf in spec.header_fields:
        # 1. 日期语义字段优先填入解析出的日期
        if hf.semantic_role == "date" and parsed_date:
            extracted[hf.field_key] = parsed_date
            if date_hint:
                derived_hints[hf.field_key] = date_hint
            continue

        # 2. 按标签及别名匹配显式「标签：值」或「标签为值」（以及“验收人张三”）
        names = [hf.label] + list(hf.aliases)
        matched_val = None
        for nm in names:
            esc = re.escape(nm)
            pat = rf"(?:{esc})\s*(?:[:：为是])\s*([^\s，,。；;\n]+)"
            m = re.search(pat, user_text)
            if m:
                candidate = m.group(1).strip("，,。；;")
                if candidate:
                    matched_val = candidate
                    break
            # 紧跟姓名或短值的无冒号结构（限制不吞入逗号或动作词）
            pat_tight = rf"(?:{esc})\s*([\u4e00-\u9fa5A-Za-z0-9_-]{{2,14}})"
            m_tight = re.search(pat_tight, user_text)
            if m_tight:
                candidate = m_tight.group(1).strip("，,。；;")
                if candidate and not re.match(r"^[：:为是]", candidate):
                    matched_val = candidate
                    break

        # 3. 报销单常用自然句式兜底（无冒号也能准确抽取部门/申请人/事由）
        label_joined = "".join(names)
        if matched_val is None and is_expense:
            if any(k in label_joined for k in ("部门", "科室")):
                if m_apply:
                    matched_val = m_apply.group(1).strip()
                else:
                    m_dept = re.search(rf"([\u4e00-\u9fa5A-Za-z0-9]{{1,8}}{_DEPT_SUFFIX})(?:报销|出差|申请|$|[，,。；;\s])", text_no_date)
                    if m_dept:
                        matched_val = m_dept.group(1).strip()
                    elif re.fullmatch(rf"[\u4e00-\u9fa5A-Za-z0-9]{{2,8}}{_DEPT_SUFFIX}", text_no_date.strip()):
                        matched_val = text_no_date.strip()
            elif any(k in label_joined for k in ("申请人", "报销人", "经办人")):
                if m_apply:
                    matched_val = m_apply.group(2).strip()
                elif m_apply_no_dept:
                    cand = m_apply_no_dept.group(1).strip()
                    if not re.search(rf"{_DEPT_SUFFIX}$", cand):
                        matched_val = cand
                else:
                    # 仅在费用报销/出差语境下提取带职务称谓的人名（如 韩总 / 王总 / 李经理）
                    m_title = _TITLE_PERSON_RE.search(text_no_date)
                    if m_title:
                        matched_val = m_title.group(1).strip()
            elif any(k in label_joined for k in ("事由", "报销事由", "用途")):
                if m_apply:
                    matched_val = m_apply.group(3).strip()
                elif m_apply_no_dept:
                    matched_val = m_apply_no_dept.group(2).strip()
                else:
                    m_reason = re.search(r"事由\s*[:：为是]?\s*([^，,。；;\n]+)", user_text)
                    if m_reason:
                        matched_val = m_reason.group(1).strip()

        # 4. 材料进场/通用无标签句式兜底（保持原有已验证能力与 B2 负例隔离）
        if matched_val is None and any(k in label_joined for k in ("供货", "供应商")):
            m_sup = re.search(r"([^\s，,。；;]{2,16}?)(?:供货|供应)", user_text)
            if m_sup:
                matched_val = m_sup.group(1).strip()
        if matched_val is None and any(k in label_joined for k in ("项目", "工程")) and not is_expense:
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


def _split_detail_clauses(user_text: str) -> list[str]:
    """
    智能切分明细子句：
        - 保留「螺纹钢 12.5 吨，每吨 3850 元」或「差旅费 2 张，金额 680 元」为同一明细行；
        - 独立切开「高铁往返 2 张 680 元，现场住宿 1 张 320 元」及「差旅5000元、办公用品200元」。
    """
    raw_clauses = [c.strip() for c in re.split(r"[。；;\n]+", user_text) if c.strip()]
    expanded: list[str] = []
    for cl in raw_clauses:
        # 先按逗号切分
        comma_parts = [p.strip() for p in re.split(r"[，,]+", cl) if p.strip()]
        # 对含顿号的多项枚举进一步切开（仅当顿号两侧都有数字时切分，防误拆名词）
        fine_parts: list[str] = []
        for cp in comma_parts:
            sub = [s.strip() for s in cp.split("、") if s.strip()]
            if len(sub) > 1 and all(re.search(r"\d", s) for s in sub):
                fine_parts.extend(sub)
            else:
                fine_parts.append(cp)

        buf = ""
        for p in fine_parts:
            is_price_followup = bool(re.match(r"^(?:每[^\d\s]{1,3}|单价|金额|总价|合价|费用|共|合计)", p))
            if buf and is_price_followup:
                buf = f"{buf}，{p}"
                expanded.append(buf)
                buf = ""
            elif buf:
                expanded.append(buf)
                buf = p
            else:
                buf = p
        if buf:
            expanded.append(buf)
    return expanded


def _clean_item_name(raw_prefix: str, spec: TemplateSpec) -> str:
    """从明细前缀中剥离表头标签、日期、部门与申请/报销动作词，还原干净品名或费用类别。"""
    cleaned = _strip_date_prefixes(raw_prefix)
    # 若该段开头带有「标签：值」，剥离常见引导动作词及之前内容
    cleaned = re.sub(r"^.*?(?:供货|采购|进了|领用|报销|包括|含)\s*", "", cleaned)
    # 剥离「工程部李四申请xxx」这类表头引导片段
    cleaned = re.sub(
        rf"^[\u4e00-\u9fa5A-Za-z0-9]{{0,8}}{_DEPT_SUFFIX}?[\u4e00-\u9fa5]{{1,4}}?申请[^\s，,。；;]*",
        "",
        cleaned,
    )
    # 剥离费用报销句首常见职务称谓（如「韩总出差费」->「出差费」）
    cleaned = re.sub(r"^[\u4e00-\u9fa5]{1,3}(?:总|经理|主任|部长|总监|工|老师)\s*", "", cleaned)
    # 剔除可能残留的表头字段标签前缀（如「事由：」「部门：」）
    for hf in spec.header_fields:
        for nm in [hf.label] + list(hf.aliases):
            cleaned = re.sub(rf"^{re.escape(nm)}\s*[:：为是]?\s*", "", cleaned)
    cleaned = re.sub(r"\s*(?:金额|总价|合价|费用|单价|共|合计)\s*[:：]?\s*$", "", cleaned)
    return cleaned.strip(" ：:，,、。")


def _extract_detail_candidates(user_text: str, spec: TemplateSpec) -> list[dict[str, Any]]:
    """
    基于模板 detail_table.columns 动态从文本中切分并提取多行明细记录。

    关键兼容：
        1. 「高铁往返 2 张 680 元」同时准确提取 item_name、quantity=2、unit='张'、amount=680；
        2. 「韩总出差费 5000」纯金额报销分句准确提取 item_name='出差费'、amount=5000（不编造张数）；
        3. 「螺纹钢 12.5 吨，每吨 3850 元」保持原有数量+单价提取与金额试算。
    """
    if not spec.detail_table.enabled or not spec.detail_table.columns:
        return []

    role_col: dict[str, str] = {}
    for col in spec.detail_table.columns:
        if col.semantic_role != "none" and col.semantic_role not in role_col:
            role_col[col.semantic_role] = col.field_key

    is_expense = _is_expense_context(user_text, spec)
    clauses = _split_detail_clauses(user_text)
    items: list[dict[str, Any]] = []

    for seg in clauses:
        # 跳过纯表头标签句（如「报销部门：工程部」「申请人：李四」「报销事由：出差」）
        if re.match(r"^(?:报销部门|部门|申请人|报销人|项目名称|供应商|验收人|事由|报销事由|申请日期|进场日期|日期)\s*[:：]", seg):
            continue
        # 跳过纯日期补充句（如「2026年」「2026年12月19日」）
        seg_no_date = _strip_date_prefixes(seg)
        if not seg_no_date or re.fullmatch(r"\d{4}\s*年", seg_no_date.strip()):
            continue

        m_qty_unit = re.search(rf"(\d+(?:\.\d+)?)\s*{_UNIT_PATTERN}", seg)
        m_price = re.search(r"(?:每[^\d\s]{1,3}|单价\s*[:：]?)\s*(\d+(?:\.\d+)?)\s*元?", seg)
        m_explicit_amt = re.search(r"(?:金额|合计|共|总价|合价)\s*[:：]?\s*(\d+(?:\.\d+)?)\s*元?", seg)

        # 查找独立金额（形如「680 元」，排除「每吨 3850 元」单价和「2 张」数量）
        m_standalone_yuan = None
        if not m_price and not m_explicit_amt:
            # 若已有数量单位，仅在数量单位之后的尾部文本中查找「数字 + 元」
            search_start = m_qty_unit.end() if m_qty_unit else 0
            m_tail = re.search(r"(\d+(?:\.\d+)?)\s*元", seg[search_start:])
            if m_tail:
                m_standalone_yuan = (search_start + m_tail.start(), m_tail.group(1))

        # 费用报销语境下支持无单位纯金额（如「韩总出差费 5000」「办公费 200」）
        m_bare_expense_num = None
        if is_expense and not (m_qty_unit or m_price or m_explicit_amt or m_standalone_yuan):
            m_bare = re.search(r"([\u4e00-\u9fa5A-Za-z]+(?:费|款|住宿|餐|票|车|油|补贴|补助|用品|差旅))\s*(\d+(?:\.\d+)?)\s*$", seg_no_date)
            if m_bare:
                m_bare_expense_num = (m_bare.group(1), m_bare.group(2))

        if not (m_qty_unit or m_price or m_explicit_amt or m_standalone_yuan or m_bare_expense_num):
            continue

        row_dict: dict[str, Any] = {}
        # 1. 提取数量与物理单位（不含元）
        if m_qty_unit:
            q_num = _to_float_or_none(m_qty_unit.group(1))
            u_str = m_qty_unit.group(2)
            if "quantity" in role_col and q_num is not None:
                row_dict[role_col["quantity"]] = int(q_num) if q_num.is_integer() and any(c.field_key == role_col["quantity"] and c.field_type == "integer" for c in spec.detail_table.columns) else q_num
            if "unit" in role_col and u_str:
                row_dict[role_col["unit"]] = u_str

        # 2. 提取单价
        if m_price and "unit_price" in role_col:
            p_num = _to_float_or_none(m_price.group(1))
            if p_num is not None:
                row_dict[role_col["unit_price"]] = p_num

        # 3. 提取金额（显式金额 > 尾部独立「元」 > 报销纯金额）
        if "amount" in role_col:
            if m_explicit_amt:
                a_num = _to_float_or_none(m_explicit_amt.group(1))
                if a_num is not None:
                    row_dict[role_col["amount"]] = a_num
            elif m_standalone_yuan:
                a_num = _to_float_or_none(m_standalone_yuan[1])
                if a_num is not None:
                    row_dict[role_col["amount"]] = a_num
            elif m_bare_expense_num:
                a_num = _to_float_or_none(m_bare_expense_num[1])
                if a_num is not None:
                    row_dict[role_col["amount"]] = a_num

        # 4. 提取品名或费用类别
        if "material_or_item" in role_col:
            if m_bare_expense_num:
                raw_prefix = m_bare_expense_num[0]
            elif m_qty_unit:
                raw_prefix = seg[: m_qty_unit.start()]
            elif m_explicit_amt:
                raw_prefix = seg[: m_explicit_amt.start()]
            elif m_standalone_yuan:
                raw_prefix = seg[: m_standalone_yuan[0]]
            else:
                raw_prefix = seg
            cleaned_name = _clean_item_name(raw_prefix, spec)
            if cleaned_name:
                row_dict[role_col["material_or_item"]] = cleaned_name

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
    locked_cells = set(draft.manually_edited_item_cells)
    amt_key = role_col.get("amount", "")

    for idx, row in enumerate(draft.items):
        qty = _to_float_or_none(row.get(role_col.get("quantity", "")))
        price = _to_float_or_none(row.get(role_col.get("unit_price", "")))
        explicit_amt = _to_float_or_none(row.get(amt_key))
        amt_locked = bool(amt_key and f"{idx}.{amt_key}" in locked_cells)

        if amt_locked:
            # 严格遵守手改优先原则：不覆盖人工锁定金额，直接以锁定值参与试算
            amt: float | None = round(explicit_amt, 4) if explicit_amt is not None else None
        elif qty is not None and price is not None:
            amt = round(qty * price, 4)
            if amt_key:
                row[amt_key] = amt
        else:
            amt = round(explicit_amt, 4) if explicit_amt is not None else None

        if has_price_cfg and amt is None:
            missing_cnt += 1
        elif amt is not None:
            total += amt
            has_amount = True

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

    # 1. 合并表头字段，保护已手改字段不被静默覆盖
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

    # 2. 合并明细行（仅当本轮提取到有效明细时更新/追加，同样严格遵守手改锁）
    col_label_map = {c.field_key: c.label for c in spec.detail_table.columns}
    for idx, new_row in enumerate(new_items):
        if idx < len(draft.items):
            target_row = draft.items[idx]
            for fkey, fval in new_row.items():
                if fval is None or fval == "":
                    continue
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
    # 检查模板必填明细列（如报销单「票据张数」），提前在追问区提醒，避免提交时突然 422
    req_detail_cols = [c for c in spec.detail_table.columns if c.required and not c.is_formula_col]
    for idx, row in enumerate(draft.items):
        for rc in req_detail_cols:
            rv = row.get(rc.field_key)
            if rv is None or str(rv).strip() == "":
                questions.append(
                    FollowUpQuestion(
                        field_key=f"{idx}.{rc.field_key}",
                        question=f"请补充第 {idx + 1} 行必填列「{rc.label}」。",
                        reason="missing_required",
                    )
                )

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
    执行离线确定性规则提取、手改锁合并、未映射字段提示与金额试算。
    """
    tz = timezone_name or DEFAULT_TIMEZONE
    cur_header = current_draft.header if current_draft else {}

    new_header, derived_hints, date_qs = _extract_header_candidates(user_text, spec, tz, cur_header)
    new_items = _extract_detail_candidates(user_text, spec)
    unmapped_hints = _extract_unmapped_hints(user_text, spec)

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
        unmapped_hints=unmapped_hints,
    )
