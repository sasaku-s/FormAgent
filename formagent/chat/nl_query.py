"""
FormAgent V2 受限自然语言查账规划与本地确定性渲染模块。

模块定位：
    1. 输入：用户输入、上一次查账条件（last_query_spec）、当前是否存在未确认草稿；
    2. 安全护栏：拦截 SQL 注入、系统表探测、密钥/环境变量索取与提示注入（零 SQL 执行、零外发）；
    3. 精准定位：
       - 人员筛选严格作用于表头人员/主体字段（scope='header'），严禁通过备注误匹配；
       - 费用类别筛选严格作用于明细类别字段（scope='detail'，经 item_id 绑定到具体行），
         严禁通过整单事由把混合单的其他明细行（如办公费 200）混入差旅费统计；
    4. 本地歧义澄清：类别不明、同姓/别名命中多人（如「韩总」与「韩明」）、跨多模板时返回 query_clarify；
    5. 本地确定性渲染：严禁把任何历史查询结果或明细发给 LLM；严格区分「无记录 / 真实 0 元 / 缺价不计 0」。

外部依赖：
    - calendar / re / json / datetime / zoneinfo（Python 标准库）
    - formagent.chat.router（安全探测与动态选表）
    - formagent.query.engine.QueryEngine
    - formagent.schemas
"""

# ==================== 【块 1】标准库与内部导入 ====================
from __future__ import annotations

import calendar  # 计算某月最后一天
import json  # 解析可选 LLM 规划 JSON
import re  # 日期范围、人员称谓与类别匹配
from datetime import datetime, timedelta  # 相对月份/日期计算
from typing import Any  # 类型标注
from zoneinfo import ZoneInfo  # 项目时区

from formagent.chat.router import is_security_probe, route_template  # 安全拦截与动态路由
from formagent.config import Settings  # 运行配置
from formagent.config_store import scrub_secret  # 异常信息密钥脱敏
from formagent.extraction.http_client import HttpClientPool  # 连接池
from formagent.query.engine import QueryEngine  # 权威只读查账引擎
from formagent.schemas import FieldFilter, QuerySpec, TemplateSpec  # 查询契约

# 常见费用类别同义词组（仅作用于 detail 类别列 contains_any，绝不作用于整单事由）
_CATEGORY_SYNONYMS: list[tuple[tuple[str, ...], list[str]]] = [
    (("出差费", "差旅费", "差旅", "出差"), ["出差", "差旅"]),
    (("办公费", "办公用品", "办公"), ["办公"]),
    (("住宿费", "住宿", "酒店", "宾馆"), ["住宿", "酒店"]),
    (("交通费", "高铁", "火车", "机票", "打车", "车费"), ["交通", "高铁", "火车", "机票", "打车"]),
    (("餐费", "餐饮", "招待费", "饭钱"), ["餐", "招待", "饭"]),
    (("油费", "加油", "燃油"), ["油费", "加油", "燃油"]),
]
# 常见材料关键词（用于材料单查账明细定向）
_MATERIAL_HINTS = ("螺纹钢", "混凝土", "水泥", "河砂", "钢筋", "砂浆", "钢材", "模板", "钢管", "砖", "电线")
# 人员表头字段标签特征
_PERSON_LABEL_KEYS = ("申请人", "报销人", "验收人", "领料人", "经办人", "负责人", "姓名", "人员")
# 明细类别/品名字段标签特征
_CATEGORY_LABEL_KEYS = ("费用类别", "类别", "科目", "费用项", "品名", "材料名称", "材料", "名称", "项目")


# ==================== 【块 2】模板字段定位与条件提取辅助 ====================
def _find_person_field(spec: TemplateSpec) -> tuple[str, str] | None:
    """查找模板中用于人员精准筛选的表头字段（优先申请人/报销人/验收人，其次 subject）。"""
    for hf in spec.header_fields:
        if any(k in hf.label for k in _PERSON_LABEL_KEYS):
            return (hf.field_key, hf.label)
    for hf in spec.header_fields:
        if hf.semantic_role == "subject":
            return (hf.field_key, hf.label)
    return None


def _find_category_field(spec: TemplateSpec) -> tuple[str, str] | None:
    """查找模板中用于费用类别/品名精准筛选的明细字段（scope='detail'）。"""
    for col in spec.detail_table.columns:
        if col.semantic_role == "material_or_item":
            return (col.field_key, col.label)
    for col in spec.detail_table.columns:
        if any(k in col.label for k in _CATEGORY_LABEL_KEYS):
            return (col.field_key, col.label)
    return None


def _parse_date_range(text: str, tz_name: str) -> tuple[str | None, str | None, str | None]:
    """
    从查账句中解析明确日期范围，返回 (date_from, date_to, 中文范围标签)。
    """
    now_local = datetime.now(ZoneInfo(tz_name)).date()

    # 1. 显式日期区间：2026-12-01到2026-12-31 或 12月15日到12月19日
    m_full_range = re.search(
        r"(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})日?\s*(?:到|至|~|-)\s*(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})日?",
        text,
    )
    if m_full_range:
        y1, m1, d1, y2, m2, d2 = (int(x) for x in m_full_range.groups())
        df, dt = f"{y1:04d}-{m1:02d}-{d1:02d}", f"{y2:04d}-{m2:02d}-{d2:02d}"
        return (df, dt, f"{df} 至 {dt}")

    m_md_range = re.search(r"(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]?\s*(?:到|至|~|-)\s*(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]?", text)
    if m_md_range:
        m1, d1, m2, d2 = (int(x) for x in m_md_range.groups())
        y = now_local.year
        df, dt = f"{y:04d}-{m1:02d}-{d1:02d}", f"{y:04d}-{m2:02d}-{d2:02d}"
        return (df, dt, f"{df} 至 {dt}")

    # 2. 完整单日
    m_day = re.search(r"(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})[日号]?", text)
    if m_day:
        y, mo, d = (int(x) for x in m_day.groups())
        iso = f"{y:04d}-{mo:02d}-{d:02d}"
        return (iso, iso, iso)

    # 3. 指定年月：2026年12月 / 2026-12
    m_ym = re.search(r"(\d{4})\s*[-/年]\s*(\d{1,2})\s*月?", text)
    if m_ym and not re.search(r"(\d{4})\s*[-/年]\s*(\d{1,2})\s*[-/月]\s*\d{1,2}", text):
        y, mo = int(m_ym.group(1)), int(m_ym.group(2))
        if 1 <= mo <= 12:
            last_d = calendar.monthrange(y, mo)[1]
            return (f"{y:04d}-{mo:02d}-01", f"{y:04d}-{mo:02d}-{last_d:02d}", f"{y} 年 {mo} 月")

    # 4. 相对月份：「本月」「这个月」「上个月」「去年」
    if "本月" in text or "这个月" in text:
        last_d = calendar.monthrange(now_local.year, now_local.month)[1]
        return (
            f"{now_local.year:04d}-{now_local.month:02d}-01",
            f"{now_local.year:04d}-{now_local.month:02d}-{last_d:02d}",
            f"{now_local.year} 年 {now_local.month} 月（本月）",
        )
    if "上个月" in text or "上月" in text:
        first_this = now_local.replace(day=1)
        prev_end = first_this - timedelta(days=1)
        return (
            f"{prev_end.year:04d}-{prev_end.month:02d}-01",
            prev_end.strftime("%Y-%m-%d"),
            f"{prev_end.year} 年 {prev_end.month} 月（上月）",
        )
    if "去年" in text:
        py = now_local.year - 1
        return (f"{py:04d}-01-01", f"{py:04d}-12-31", f"{py} 年")

    # 5. 相对单日：「今天」「昨天」「前天」
    for word, delta in (("今天", 0), ("今日", 0), ("昨天", -1), ("昨日", -1), ("前天", -2)):
        if word in text:
            dt = (now_local + timedelta(days=delta)).strftime("%Y-%m-%d")
            return (dt, dt, f"{dt}（{word}）")

    return (None, None, None)


def _extract_category_terms(text: str) -> tuple[str | None, list[str]]:
    """从查账句中识别明确费用类别/材料词及其同义词列表。"""
    for triggers, terms in _CATEGORY_SYNONYMS:
        for tg in triggers:
            if tg in text:
                return (tg, terms)
    for mat in _MATERIAL_HINTS:
        if mat in text:
            return (mat, [mat])
    return (None, [])


def _extract_person_hint(text: str) -> tuple[str | None, bool]:
    """
    提取人员查询词及是否为「同姓/模糊别名」（如「老韩」「姓韩的」）。

    返回值：
        (人员核心词或 None, 是否模糊别名/同姓)
    """
    # 同姓或亲昵前缀：「姓韩的」「老韩」「小张」
    m_sur = re.search(r"姓([\u4e00-\u9fa5])的?", text)
    if m_sur:
        return (m_sur.group(1), True)
    m_alias = re.search(r"(?:老|小|阿)([\u4e00-\u9fa5])(?:出差|差旅|报销|费用|办公|住宿|这笔|一共|多少|的|$)", text)
    if m_alias:
        return (m_alias.group(1), True)
    # 明确称谓：「韩总」「王总」「李经理」「张三」
    m_title = re.search(r"([\u4e00-\u9fa5]{1,3}(?:总|经理|主任|部长|总监|工|老师))", text)
    if m_title:
        return (m_title.group(1), False)
    m_tag = re.search(r"(?:申请人|报销人|验收人|经办人)\s*[:：是]?\s*([\u4e00-\u9fa5]{2,4})", text)
    if m_tag:
        return (m_tag.group(1), False)
    m_check = re.search(r"(?:查一下|查下|查询)\s*([\u4e00-\u9fa5]{2,4}?)(?:的|出差|差旅|报销|费用|多少|$)", text)
    if m_check:
        cand = m_check.group(1)
        if cand not in ("本月", "上月", "这个", "全部", "所有", "台账", "材料", "费用", "报销", "出差"):
            return (cand, False)
    # 兜底匹配无称谓短姓名 + 费用动词（如「赵零出差费多少」「孙缺差旅费多少」）
    m_plain = re.search(r"^([\u4e00-\u9fa5]{2,3})(?:的)?(?:出差|差旅|报销|办公|住宿)", text)
    if m_plain:
        cand = m_plain.group(1)
        if cand not in ("本月", "上月", "这个", "全部", "所有", "最近", "今天", "昨天", "去年", "今年", "工地", "项目", "公司"):
            return (cand, False)
    return (None, False)


def _format_money(val: float) -> str:
    """格式化人民币金额（整数去 .0，加千分位便于快速核对）。"""
    if float(val).is_integer():
        return f"{int(round(val)):,} 元"
    return f"{val:,.2f} 元"


def _try_llm_query_plan(
    text: str,
    ledgers: list[dict[str, Any]],
    last_query_spec: dict[str, Any] | None,
    settings: Settings,
    http_pool: HttpClientPool,
) -> dict[str, Any] | None:
    """
    可选 LLM 脱敏查账规划（仅传模板元信息、当前日期、上次查询条件与本次问句，
    严禁传入任何历史记录、金额或明细）。失败返回 None 由本地规则接管。
    """
    if not settings.llm_enabled or not (settings.llm_base_url and settings.llm_api_key and settings.llm_model):
        return None

    now_date = datetime.now(ZoneInfo(settings.timezone)).strftime("%Y-%m-%d")
    sanitized_ledgers = [
        {
            "template_id": l["template_id"],
            "name": l["name"],
            "header_fields": [{"field_key": h["field_key"], "label": h["label"]} for h in l.get("header_fields", [])],
            "detail_columns": [{"field_key": c["field_key"], "label": c["label"]} for c in l.get("detail_columns", [])],
        }
        for l in ledgers
    ]
    sys_prompt = (
        f"你是受限台账查账规划器。当前日期 {now_date}（{settings.timezone}）。"
        "严禁生成 SQL。请仅输出 JSON 对象："
        "{\"template_id\":string|null,\"person\":string|null,\"person_is_alias\":boolean,"
        "\"category_label\":string|null,\"category_terms\":string[],"
        "\"date_from\":string|null,\"date_to\":string|null}。"
        f"可用模板元信息：{json.dumps(sanitized_ledgers, ensure_ascii=False)}"
    )
    endpoint = f"{settings.llm_base_url}/chat/completions"
    headers = {"Authorization": f"Bearer {settings.llm_api_key}", "Content-Type": "application/json"}
    body: dict[str, Any] = {
        "model": settings.llm_model,
        "temperature": 0.0,
        "messages": [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": json.dumps({"last_query_spec": last_query_spec, "question": text}, ensure_ascii=False)},
        ],
    }
    try:
        client = http_pool.get_client()
        resp = client.post(endpoint, headers=headers, json={**body, "response_format": {"type": "json_object"}})
        # 严禁跟随 3xx 重定向，防止把 Bearer 密钥泄露至第三方目标
        if 300 <= resp.status_code < 400:
            return None
        if resp.status_code in (400, 422):
            resp = client.post(endpoint, headers=headers, json=body)
            if 300 <= resp.status_code < 400:
                return None
        resp.raise_for_status()
        content = resp.json()["choices"][0]["message"]["content"].strip()
        m = re.match(r"^```(?:json)?\s*(.*?)\s*```$", content, flags=re.DOTALL | re.IGNORECASE)
        if m:
            content = m.group(1).strip()
        parsed = json.loads(content)
        if isinstance(parsed, dict):
            return parsed
    except Exception as exc:
        # 异常脱敏后静默回退本地规则查账规划，绝不外泄密钥
        _ = scrub_secret(str(exc), settings.llm_api_key)
        return None
    return None


# ==================== 【块 3】受限自然语言查账对外入口 ====================
def execute_nl_query(
    text: str,
    *,
    query_engine: QueryEngine,
    ledgers: list[dict[str, Any]],
    settings: Settings,
    http_pool: HttpClientPool | None = None,
    last_query_spec: dict[str, Any] | None = None,
    clarify_action: str | None = None,
    clarify_payload: dict[str, Any] | None = None,
    has_uncommitted_draft: bool = False,
    active_draft_label: str | None = None,
    mode: str = "offline",
) -> dict[str, Any]:
    """
    执行受限自然语言查账并由本地确定性代码生成卡片与回答（零历史数据外发）。

    返回值字典：
        card_type: "query_result" | "query_clarify" | "error"
        text_content: 清晰中文结论
        payload: 前端渲染卡片所需的完整结构化数据
        last_query_spec: 更新后的查账上下文（供下轮日期追问复用）
        pending_query_clarify: 歧义澄清上下文（无歧义时为 None）
    """
    clean = (text or "").strip()
    c_payload = clarify_payload or {}

    # 1. 安全拦截：严禁自由 SQL、读环境变量或提示注入
    if is_security_probe(clean):
        return {
            "card_type": "error",
            "text_content": "出于安全保护，对话查账仅支持通过受限筛选条件查询已确认台账，不支持执行任意 SQL、读取密钥或系统内部信息。",
            "payload": {"code": "security_blocked", "blocked_input_preview": clean[:80]},
            "last_query_spec": last_query_spec,
            "pending_query_clarify": None,
        }

    if not ledgers:
        return {
            "card_type": "query_result",
            "text_content": "当前还没有任何已配置的台账模板，请先前往「模板中心」上传模板并录入单据。",
            "payload": {"empty_ledger": True, "has_records": False},
            "last_query_spec": None,
            "pending_query_clarify": None,
        }

    ledger_map = {l["template_id"]: l for l in ledgers}

    # 2. 解析规划参数（优先消费澄清按钮回调，否则结合 last_query_spec 增量规划）
    target_tid: str | None = c_payload.get("template_id")
    person_val: str | None = c_payload.get("person")
    person_is_alias = bool(c_payload.get("person_is_alias", False))
    cat_label: str | None = c_payload.get("category_label")
    cat_terms: list[str] = list(c_payload.get("category_terms") or [])
    date_from: str | None = c_payload.get("date_from")
    date_to: str | None = c_payload.get("date_to")
    date_label: str | None = c_payload.get("date_label")
    all_categories_ok = bool(c_payload.get("all_categories", False))

    if not clarify_action:
        # 仅在 LLM 模式启用且配置完整时调用脱敏规划器（绝不传历史数据）
        llm_plan = None
        if mode == "llm" and http_pool is not None:
            llm_plan = _try_llm_query_plan(clean, ledgers, last_query_spec, settings, http_pool)

        p_word, p_alias = _extract_person_hint(clean)
        c_lbl, c_terms = _extract_category_terms(clean)
        df, dt, d_lbl = _parse_date_range(clean, settings.timezone)

        if llm_plan:
            if llm_plan.get("template_id") in ledger_map:
                target_tid = llm_plan["template_id"]
            if p_word is None and llm_plan.get("person"):
                p_word = str(llm_plan["person"]).strip()
                p_alias = bool(llm_plan.get("person_is_alias", False))
            if not c_terms and llm_plan.get("category_terms"):
                c_terms = [str(x).strip() for x in llm_plan["category_terms"] if str(x).strip()]
                c_lbl = str(llm_plan.get("category_label") or (c_terms[0] if c_terms else "")).strip() or None
            if not df and llm_plan.get("date_from"):
                df = str(llm_plan["date_from"])
            if not dt and llm_plan.get("date_to"):
                dt = str(llm_plan["date_to"])
            if df and dt and not d_lbl:
                d_lbl = f"{df} 至 {dt}"

        person_val = p_word
        person_is_alias = p_alias
        cat_label = c_lbl
        cat_terms = c_terms
        date_from = df
        date_to = dt
        date_label = d_lbl

        # 若本轮是日期/范围追问且未重提模板/人名/类别，自动继承上一次查账条件
        is_followup = bool(last_query_spec) and (
            (date_from or date_to) and not person_val and not cat_terms and not target_tid
        )
        if is_followup and last_query_spec:
            target_tid = last_query_spec.get("template_id")
            person_val = last_query_spec.get("_person")
            cat_label = last_query_spec.get("_category_label")
            cat_terms = list(last_query_spec.get("_category_terms") or [])
            all_categories_ok = bool(last_query_spec.get("_all_categories", False))

    # 3. 确定目标模板（未显式指定时用动态路由器定位）
    if not target_tid or target_tid not in ledger_map:
        # 费用/出差/报销类问句若只含人名+费用，直接走路由器；路由器不确定则先澄清
        route = route_template(clean, ledgers, settings=settings, http_pool=http_pool, mode="offline")
        if route["action"] == "select":
            target_tid = route["selected_template_id"]
        else:
            # 跨多模板有模糊时返回 query_clarify，让用户点选要查的台账
            options = [
                {
                    "label": c["name"],
                    "clarify_action": "query_template",
                    "clarify_payload": {
                        "template_id": c["template_id"],
                        "person": person_val,
                        "person_is_alias": person_is_alias,
                        "category_label": cat_label,
                        "category_terms": cat_terms,
                        "date_from": date_from,
                        "date_to": date_to,
                        "date_label": date_label,
                    },
                }
                for c in route["candidates"]
            ]
            return {
                "card_type": "query_clarify",
                "text_content": "请先确认您要查询哪一份台账：",
                "payload": {"reason": "template_ambiguous", "options": options, "question": "请先确认您要查询哪一份台账："},
                "last_query_spec": last_query_spec,
                "pending_query_clarify": {"reason": "template_ambiguous", "options": options},
            }

    tpl_info = query_engine.repo.get_template_version(target_tid)
    if not tpl_info:
        return {
            "card_type": "error",
            "text_content": f"未找到目标台账模板：{target_tid}",
            "payload": {"code": "template_not_found"},
            "last_query_spec": last_query_spec,
            "pending_query_clarify": None,
        }
    spec: TemplateSpec = tpl_info["spec"]
    tpl_name: str = tpl_info["name"]

    person_field = _find_person_field(spec)
    cat_field = _find_category_field(spec)

    # 4. 本地同姓/别名人员歧义检测（严禁把韩总与韩明合并为一人！）
    if person_val and person_field and clarify_action != "query_person":
        p_key, p_lbl = person_field
        matched_persons = query_engine.list_distinct_field_values(
            target_tid, "header", p_key, keyword=person_val, limit=20
        )
        # 若为模糊同姓/老X称谓且库中命中 >= 2 位，或精确值未命中但去前缀后命中 >= 2 位，必先澄清
        if (person_is_alias and len(matched_persons) >= 2) or (
            len(matched_persons) >= 2 and person_val not in matched_persons
        ):
            options = [
                {
                    "label": f"{mp}（{p_lbl}）",
                    "clarify_action": "query_person",
                    "clarify_payload": {
                        "template_id": target_tid,
                        "person": mp,
                        "person_is_alias": False,
                        "category_label": cat_label,
                        "category_terms": cat_terms,
                        "date_from": date_from,
                        "date_to": date_to,
                        "date_label": date_label,
                        "all_categories": all_categories_ok,
                    },
                }
                for mp in matched_persons
            ]
            return {
                "card_type": "query_clarify",
                "text_content": f"「{person_val}」在已确认台账中匹配到多位人员，请点选具体要查询的对象（已禁止自动合并统计）：",
                "payload": {
                    "reason": "person_ambiguous",
                    "question": f"「{person_val}」匹配到多位人员，请选择具体查询对象：",
                    "options": options,
                },
                "last_query_spec": last_query_spec,
                "pending_query_clarify": {"reason": "person_ambiguous", "options": options},
            }
        # 同姓/别名若唯一命中 1 人（例如库中只有「韩总」），自动收束为该精准姓名便于核对
        if person_is_alias and len(matched_persons) == 1:
            person_val = matched_persons[0]

    # 5. 类别不明确先问（仅在有明确人员/「这笔费用」但未指明具体类别，且库中存在多类别时）
    has_ambiguous_cat_cue = (not cat_terms) and (not all_categories_ok) and (
        person_val is not None or "这笔" in clean or "费用" in clean
    )
    if has_ambiguous_cat_cue and cat_field and clarify_action != "query_category":
        c_key, c_lbl = cat_field
        distinct_cats = query_engine.list_distinct_field_values(target_tid, "detail", c_key, limit=12)
        if len(distinct_cats) >= 2:
            options = [
                {
                    "label": f"仅看「{dc}」",
                    "clarify_action": "query_category",
                    "clarify_payload": {
                        "template_id": target_tid,
                        "person": person_val,
                        "category_label": dc,
                        "category_terms": [dc],
                        "date_from": date_from,
                        "date_to": date_to,
                        "date_label": date_label,
                    },
                }
                for dc in distinct_cats
            ]
            options.append(
                {
                    "label": "查询全部类别",
                    "clarify_action": "query_category",
                    "clarify_payload": {
                        "template_id": target_tid,
                        "person": person_val,
                        "category_label": None,
                        "category_terms": [],
                        "all_categories": True,
                        "date_from": date_from,
                        "date_to": date_to,
                        "date_label": date_label,
                    },
                }
            )
            return {
                "card_type": "query_clarify",
                "text_content": f"「{tpl_name}」中有多种明细类别，请先确认您要查哪一类：",
                "payload": {
                    "reason": "category_ambiguous",
                    "question": f"请确认要查询的{c_lbl}：",
                    "options": options,
                },
                "last_query_spec": last_query_spec,
                "pending_query_clarify": {"reason": "category_ambiguous", "options": options},
            }

    # 6. 组装严格受限的 QuerySpec（人员限定 header，类别限定 detail）
    field_filters: list[FieldFilter] = []
    condition_chips: list[str] = [f"台账：{tpl_name}"]
    if person_val and person_field:
        p_key, p_lbl = person_field
        field_filters.append(FieldFilter(field_key=p_key, op="eq", value=person_val))
        condition_chips.append(f"{p_lbl}：{person_val}")
    if cat_terms and cat_field:
        c_key, c_lbl = cat_field
        field_filters.append(FieldFilter(field_key=c_key, op="contains_any", value=cat_terms))
        condition_chips.append(f"{c_lbl}包含：{' / '.join(cat_terms)}")
    if date_from or date_to:
        condition_chips.append(f"日期：{date_label or f'{date_from or ''}~{date_to or ''}'}")

    q_spec = QuerySpec(
        template_id=target_tid,
        view_mode="line_items",
        date_from=date_from,
        date_to=date_to,
        field_filters=field_filters,
        page=1,
        page_size=200,
    )
    q_res = query_engine.execute(q_spec, paginate=False)

    # 7. 本地确定性渲染结论文本（严格区分 无记录 / 真实0元 / 缺价不计0 / 混合单小计）
    summary = q_res["summary"]
    rec_cnt = int(summary["distinct_record_count"])
    item_cnt = int(summary["matched_item_count"])
    matched_amt = summary["matched_total_amount"]
    whole_amt = summary["distinct_whole_records_amount"]
    missing_rows = int(summary["missing_price_rows"])
    unit_aggs = summary.get("unit_aggregates") or []
    matched_items = q_res.get("matched_items") or []
    matched_records = q_res.get("matched_records") or []

    dates = sorted({str(r.get("record_date")) for r in matched_records if r.get("record_date")})
    date_span = f"{dates[0]} 至 {dates[-1]}" if len(dates) >= 2 else (dates[0] if dates else "")

    draft_warning = (
        f"当前对话仍有 1 份未确认草稿（{active_draft_label or '待确认表单'}），尚未入账，因此未计入本次已确认台账统计。"
        if has_uncommitted_draft
        else None
    )

    if rec_cnt == 0:
        headline = "已确认台账中暂无匹配记录"
        answer_text = f"在已确认的「{tpl_name}」台账中暂无符合条件的记录。"
        if draft_warning:
            answer_text += f"（提示：{draft_warning}）"
        result_kind = "no_records"
    elif q_res.get("has_incompatible_versions"):
        headline = "存在口径不兼容的多版本，已分列展示"
        answer_text = q_res.get("version_incompatibility_notice") or headline
        result_kind = "incompatible_versions"
    elif matched_amt is None and missing_rows > 0:
        headline = f"命中 {rec_cnt} 单 {item_cnt} 行，但均缺少金额/单价"
        answer_text = f"共命中 {rec_cnt} 条已确认单据（{item_cnt} 行明细），但均缺少金额/单价，暂无法计算合计（缺价不计为 0）。"
        result_kind = "all_missing_price"
    elif matched_amt is not None and float(matched_amt) == 0.0:
        headline = "合计 0 元"
        answer_text = f"共命中 {rec_cnt} 条已确认单据（{item_cnt} 行明细），合计 0 元。"
        result_kind = "zero_amount"
    elif matched_amt is not None:
        headline = _format_money(float(matched_amt))
        answer_text = f"已确认台账中，匹配明细合计为 {headline}（共 {rec_cnt} 单、{item_cnt} 行明细"
        if date_span:
            answer_text += f"，日期：{date_span}"
        answer_text += "）。"
        if whole_amt is not None and abs(float(whole_amt) - float(matched_amt)) > 0.0001:
            answer_text += f" 所属整单参考总额（含未命中明细）：{_format_money(float(whole_amt))}（未混入本次口径）。"
        if missing_rows > 0:
            answer_text += f" 另有 {missing_rows} 行缺价未计入。"
        result_kind = "amount"
    else:
        u_txt = "、".join(f"{u['total_quantity']} {u['unit']}" for u in unit_aggs) or f"{item_cnt} 行"
        headline = u_txt
        answer_text = f"共命中 {rec_cnt} 单、{item_cnt} 行明细（数量汇总：{u_txt}）。"
        result_kind = "quantity_only"

    # 持久化查询上下文，供下一轮日期追问复用
    saved_ctx = q_spec.model_dump()
    saved_ctx["_person"] = person_val
    saved_ctx["_category_label"] = cat_label
    saved_ctx["_category_terms"] = cat_terms
    saved_ctx["_all_categories"] = all_categories_ok

    return {
        "card_type": "query_result",
        "text_content": answer_text,
        "payload": {
            "result_kind": result_kind,
            "headline": headline,
            "template_id": target_tid,
            "template_name": tpl_name,
            "condition_chips": condition_chips,
            "date_span": date_span,
            "distinct_record_count": rec_cnt,
            "matched_item_count": item_cnt,
            "matched_total_amount": matched_amt,
            "distinct_whole_records_amount": whole_amt,
            "missing_price_rows": missing_rows,
            "unit_aggregates": unit_aggs,
            "has_incompatible_versions": q_res.get("has_incompatible_versions", False),
            "version_incompatibility_notice": q_res.get("version_incompatibility_notice"),
            "version_breakdown": q_res.get("version_breakdown") or [],
            "draft_warning": draft_warning,
            "matched_records": [
                {
                    "record_id": r["record_id"],
                    "seq_no": r["seq_no"],
                    "record_date": r["record_date"],
                    "primary_subject": r["primary_subject"],
                    "computed_total_amount": r["computed_total_amount"],
                    "matched_subtotal_amount": r["matched_subtotal_amount"],
                    "download_url": f"/api/records/{r['record_id']}/download",
                }
                for r in matched_records[:20]
            ],
            "matched_items": [
                {
                    "record_id": it["record_id"],
                    "seq_no": it["seq_no"],
                    "record_date": it["record_date"],
                    "material_or_item": it["material_or_item"],
                    "quantity": it["quantity"],
                    "unit": it["unit"],
                    "unit_price": it["unit_price"],
                    "amount": it["amount"],
                    "missing_price": it["missing_price"],
                }
                for it in matched_items[:50]
            ],
            "export_query_spec": q_spec.model_dump(),
        },
        "last_query_spec": saved_ctx,
        "pending_query_clarify": None,
    }
