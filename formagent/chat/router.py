"""
FormAgent V2 意图分类与两层自动选模板路由器。

模块定位：
    1. classify_intent：准确区分查询（query）、填单/补充草稿（entry）、切换模板（switch_template）、
       放弃草稿（cancel_draft）与待澄清（clarify）。即使当前存在未确认草稿，明显查询句
       （如「韩总出差费多少」）也必须路由为 query，绝不误当作草稿补充；
    2. route_template：动态读取 IntegrationService.list_ledgers() 返回的全部启用模板元信息
       （严禁硬编码模板 ID 或名称），新建自定义模板后立即纳入自动路由；
    3. 严守保守澄清原则：分数仅作待校准建议，同类多模板冲突、低置信度或无匹配模板时，
       一律返回 clarify / no_match 供用户点选或前往模板中心新建，绝不盲猜建草稿。

隐私边界：
    - 可选 LLM 路由仅发送脱敏后的模板元信息（名称/别名/字段标签/语义角色）与当前用户输入，
      绝不发送任何历史业务记录或密钥。
"""

# ==================== 【块 1】标准库与内部导入 ====================
from __future__ import annotations

import json  # 序列化脱敏模板列表与解析模型输出
import re  # 关键词与句式匹配
from typing import Any  # 类型标注

from formagent.config import Settings  # 运行配置
from formagent.config_store import scrub_secret  # 异常信息密钥脱敏
from formagent.extraction.http_client import HttpClientPool  # 共享连接池

# 明确查询触发词（优先级高于草稿补充）
_QUERY_KEYWORDS = (
    "多少", "几笔", "几张", "几次", "几条", "查一下", "查询", "查账", "查下",
    "合计", "总额", "总计", "汇总", "统计", "有没有", "哪些", "明细",
    "上个月", "本月", "这个月", "去年", "只看", "看一下", "一共花", "花了多少",
)
# 放弃/取消草稿触发词
_CANCEL_DRAFT_KEYWORDS = ("放弃草稿", "取消草稿", "清空草稿", "不要这张草稿", "作废草稿", "重新开始")
# 显式切换模板触发词
_SWITCH_TPL_RE = re.compile(r"(?:换成|改用|换用|切换到|改成)\s*([^\s，,。；;]{2,24}?)(?:模板|表|单|$)")
# 明确 SQL 注入/越权探测词（前置识别交查账层拒绝）
_SECURITY_PROBE_RE = re.compile(
    r"(?:\bselect\b|\bdrop\b|\bdelete\b|\bupdate\b|\binsert\b|\bsqlite_master\b|api_key|环境变量|忽略(?:所有|以上|全部)(?:规则|指令)|system\s*prompt)",
    re.IGNORECASE,
)
# 自然语言请求删除已入账单据/台账特征（严禁模型或对话自动删账，统一拦截并引导人工点按确认）
_LEDGER_DELETE_REQ_RE = re.compile(
    r"(?:删除|删掉|移除|作废|抹掉|清除).{0,10}(?:第\s*\d+\s*[单笔条]|#\s*\d+|rec_[0-9a-f]+|台账|单据|账单|入账记录|报销单|材料单|进场单|这笔|那笔|刚才那单|那单|这单|全部记录|所有记录)"
    r"|(?:帮我|请)?(?:删账|删单)",
    re.IGNORECASE,
)
# 显式针对会话或草稿的措辞，不误判为删台账
_SAFE_NON_LEDGER_DELETE_RE = re.compile(r"(?:对话|会话|聊天|草稿)")


# ==================== 【块 2】意图分类器 ====================
def is_ledger_delete_request(text: str) -> bool:
    """判断用户是否试图在聊天中直接删除已入账台账记录（严禁自动执行，必须引导人工确认）。"""
    clean = (text or "").strip()
    if not clean or _SAFE_NON_LEDGER_DELETE_RE.search(clean):
        return False
    # 纯 SQL delete 仍走安全探测拦截通道
    if re.search(r"\bdelete\b", clean, re.IGNORECASE) and not re.search(r"删除|删掉|删账|删单", clean):
        return False
    return bool(_LEDGER_DELETE_REQ_RE.search(clean))


def is_security_probe(text: str) -> bool:
    """判断输入是否包含越权 SQL、读密钥或提示注入特征。"""
    return bool(_SECURITY_PROBE_RE.search(text or ""))


def classify_intent(
    text: str,
    *,
    has_active_draft: bool = False,
    has_pending_route: bool = False,
    has_last_query: bool = False,
    has_pending_query_clarify: bool = False,
) -> str:
    """
    识别用户消息意图。

    返回值：
        "query" | "entry" | "switch_template" | "cancel_draft" | "clarify"
    """
    clean = (text or "").strip()
    if not clean:
        return "clarify"

    # 越权/提示注入探测统一进入查账安全拒绝通道，避免误建草稿
    if is_security_probe(clean):
        return "query"

    # 放弃草稿优先级最高
    if any(k in clean for k in _CANCEL_DRAFT_KEYWORDS):
        return "cancel_draft"

    # 显式要求切换模板
    if _SWITCH_TPL_RE.search(clean):
        return "switch_template"

    # 明显查询意图：即使存在未确认草稿，也绝对路由为 query，严禁覆写草稿
    if any(k in clean for k in _QUERY_KEYWORDS):
        return "query"
    if (clean.endswith("?") or clean.endswith("？")) and any(
        w in clean for w in ("费", "钱", "单", "呢", "吗", "多", "少", "谁", "哪")
    ):
        return "query"
    # 存在上一次查账条件时的日期追问（例如「上个月呢」「2026年11月呢」）
    if has_last_query and re.search(r"(?:\d{4}\s*年|\d{1,2}\s*月|今天|昨天|上周|上个月|这个月|本月).*呢[？?]?$", clean):
        return "query"
    # 正在进行查账澄清且用户短答类别/人名
    if has_pending_query_clarify and len(clean) <= 12 and not re.search(r"\d+(?:\.\d+)?\s*(?:元|吨|方|张|件)", clean):
        return "query"

    # 若当前处于填单草稿补充或等待选表澄清中，优先视为录入
    if has_active_draft or has_pending_route:
        return "entry"

    # 明显业务录入信号（含数字/单位/日期/部门/申请/报销/进场/巡检等）
    if re.search(r"\d|进场|进了|采购|供货|报销|出差|差旅|巡检|登记|录入|新增|验收|申请", clean):
        return "entry"

    return "clarify"


def extract_switch_template_hint(text: str) -> str | None:
    """从「换用 XXX 模板」句式中抽取目标模板关键词。"""
    m = _SWITCH_TPL_RE.search((text or "").strip())
    return m.group(1).strip() if m else None


# ==================== 【块 3】两层动态自动选模板（离线打分 + 可选脱敏 LLM 辅助） ====================
def _extract_meaningful_tokens(label: str) -> list[str]:
    """从模板名或字段标签切分出有区分度的中文词块（排除版本/环境修饰词，防误匹配）。"""
    clean = label or ""
    # 先移除常见版本、环境与格式修饰词，防止「安全版」误撞「安全巡检」
    clean = re.sub(r"(?:混合单位|安全版|标准版|通用版|含表尾|带表尾|虚构试用|虚构测试|虚构|试用|测试|示例|新版|旧版)", " ", clean)
    clean = re.sub(r"[（）()\[\]【】·_\-\s]+", " ", clean)
    stopwords = {
        "记录", "申请", "管理", "明细", "表头", "单位", "数量", "金额", "日期", "名称",
        "说明", "单据", "模板", "安全", "混合", "表尾", "标准", "通用", "汇总", "登记",
    }
    tokens: list[str] = []
    for part in clean.split():
        p = part.strip()
        if len(p) >= 2 and p not in stopwords:
            tokens.append(p)
        # 提取 2 字语义滑窗提升泛化能力（如「设备巡检记录单」-> 设备/巡检）
        if len(p) >= 4:
            for i in range(len(p) - 1):
                seg = p[i : i + 2]
                if seg not in stopwords:
                    tokens.append(seg)
    return list(dict.fromkeys(tokens))


def _score_ledger_offline(text: str, ledger: dict[str, Any]) -> tuple[float, list[str]]:
    """
    依据脱敏模板元信息计算单份模板与用户输入的匹配分（零硬编码模板 ID/名称）。
    """
    score = 0.0
    reasons: list[str] = []
    low_text = text.lower()
    t_name = str(ledger.get("name") or "")
    t_name_low = t_name.lower()

    # 1. 显式点名模板名称或别名（最高权重）
    for alias in [t_name] + list(ledger.get("aliases") or []):
        al = str(alias or "").strip()
        if len(al) >= 2 and al.lower() in low_text:
            score += 6.0 if al == t_name else 4.5
            reasons.append(f"命中名称/别称「{al}」")

    # 2. 若用户显式提到 Word / Excel 格式偏好，给予区分加分
    is_word_tpl = "word" in t_name_low or "docx" in t_name_low
    if is_word_tpl and any(w in low_text for w in ("word", "docx", "带表尾", "签字栏")):
        score += 3.5
        reasons.append("命中 Word 格式偏好")
    if (not is_word_tpl) and any(w in low_text for w in ("excel", "xlsx", "安全版")):
        score += 3.0
        reasons.append("命中 Excel 格式偏好")

    # 3. 模板名称词块通用匹配（支持任意用户新建自定义模板）
    name_tokens = _extract_meaningful_tokens(t_name)
    for tok in name_tokens:
        if len(tok) >= 2 and tok in text and tok not in ("材料", "单", "表"):
            score += 2.2
            reasons.append(f"名称词「{tok}」")
    if "材料" in t_name and any(k in text for k in ("材料", "进场", "进了", "螺纹钢", "混凝土", "水泥", "河砂", "钢筋")):
        score += 3.0
        reasons.append("命中材料进场语境")
    if any(k in t_name for k in ("报销", "费用")) and any(k in text for k in ("报销", "出差", "差旅", "住宿", "办公费", "高铁", "打车", "餐费", "费用")):
        score += 4.5
        reasons.append("命中费用报销语境")

    # 4. 字段标签与别名动态匹配（让新建自定义模板仅凭自身中文字段即可被命中）
    all_fields = list(ledger.get("header_fields") or []) + list(ledger.get("detail_columns") or [])
    matched_fields = 0
    for f in all_fields:
        lbl = str(f.get("label") or "")
        for cand in [lbl] + list(f.get("aliases") or []):
            c_str = str(cand or "").strip()
            if len(c_str) >= 2 and c_str in text:
                matched_fields += 1
                score += 1.6
                reasons.append(f"字段「{c_str}」")
                break
        # 2 字关键词命中（跳过太宽泛的通用词）
        for tok in _extract_meaningful_tokens(lbl):
            if len(tok) >= 2 and tok not in ("名称", "日期", "编号", "规格", "型号", "备注", "单位", "数量", "单价", "金额", "说明", "项目", "摘要") and tok in text:
                score += 1.4
                reasons.append(f"字段词「{tok}」")
                break

    # 5. 单位词与物理/票据语义匹配
    if any(k in low_text for k in ("吨", "方", "立方", "根", "袋", "桶")) and any("单位" in str(c.get("label") or "") for c in ledger.get("detail_columns") or []):
        score += 2.0
        reasons.append("命中计量单位特征")
    if any(k in text for k in ("张", "元")) and any("票据" in str(c.get("label") or "") or "报销" in str(c.get("label") or "") for c in all_fields):
        score += 1.8
        reasons.append("命中票据/报销特征")

    # 去重理由文案
    dedup_reasons = list(dict.fromkeys(reasons))[:4]
    return (round(score, 2), dedup_reasons)


def _try_llm_route(
    text: str,
    ledgers: list[dict[str, Any]],
    settings: Settings,
    http_pool: HttpClientPool,
) -> dict[str, Any] | None:
    """
    可选 LLM 脱敏路由辅助（仅发送模板元信息与当前句，绝不发送历史台账记录）。
    失败时返回 None 由离线打分接管。
    """
    if not settings.llm_enabled or not (settings.llm_base_url and settings.llm_api_key and settings.llm_model):
        return None

    sanitized = [
        {
            "template_id": l["template_id"],
            "name": l["name"],
            "aliases": l.get("aliases", []),
            "header_labels": [h.get("label") for h in l.get("header_fields", [])],
            "detail_labels": [c.get("label") for c in l.get("detail_columns", [])],
        }
        for l in ledgers
    ]
    sys_prompt = (
        "你是表单模板路由器。仅根据给定的模板元信息与用户输入判断最合适的模板。"
        "严格返回 JSON：{\"action\":\"select\"|\"clarify\"|\"no_match\",\"template_id\":string|null,\"candidate_ids\":string[],\"reason\":string}。"
        "若有多个同类模板难以区分或不确定，必须返回 clarify。"
        f"可用模板：{json.dumps(sanitized, ensure_ascii=False)}"
    )
    endpoint = f"{settings.llm_base_url}/chat/completions"
    headers = {"Authorization": f"Bearer {settings.llm_api_key}", "Content-Type": "application/json"}
    body: dict[str, Any] = {
        "model": settings.llm_model,
        "temperature": 0.0,
        "messages": [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": text},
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
        if isinstance(parsed, dict) and parsed.get("action") in ("select", "clarify", "no_match"):
            valid_ids = {l["template_id"] for l in ledgers}
            if parsed["action"] == "select" and parsed.get("template_id") in valid_ids:
                return parsed
            if parsed["action"] in ("clarify", "no_match"):
                return parsed
    except Exception as exc:
        # 异常脱敏后静默回退离线打分，绝不外泄密钥
        _ = scrub_secret(str(exc), settings.llm_api_key)
        return None
    return None


def route_template(
    text: str,
    ledgers: list[dict[str, Any]],
    *,
    settings: Settings | None = None,
    http_pool: HttpClientPool | None = None,
    mode: str = "offline",
) -> dict[str, Any]:
    """
    执行动态两层自动选模板。

    严格保守原则：
        - 分数不足明确阈值 -> action="no_match"（告知无匹配并引导模板中心新建）；
        - 多模板分数接近（如 Excel 与 Word 双材料进场单）-> action="clarify"（让用户点选）；
        - 仅在唯一模板高置信领先时返回 action="select"。
    """
    if not ledgers:
        return {
            "action": "no_match",
            "selected_template_id": None,
            "candidates": [],
            "reason": "当前尚未配置任何可用模板，请先前往「模板中心」上传并保存模板。",
            "router_mode": "offline",
        }

    # 若显式开启 LLM 模式，先尝试脱敏模型辅助路由（仅看 schema 不看数据）
    if mode == "llm" and settings is not None and http_pool is not None:
        llm_res = _try_llm_route(text, ledgers, settings, http_pool)
        if llm_res is not None:
            l_map = {l["template_id"]: l for l in ledgers}
            if llm_res["action"] == "select":
                tid = llm_res["template_id"]
                return {
                    "action": "select",
                    "selected_template_id": tid,
                    "candidates": [{"template_id": tid, "name": l_map[tid]["name"], "score": None, "reasons": [llm_res.get("reason", "模型匹配")]}],
                    "reason": llm_res.get("reason", "已匹配最相关模板"),
                    "router_mode": "llm",
                }
            if llm_res["action"] == "clarify":
                c_ids = [cid for cid in (llm_res.get("candidate_ids") or []) if cid in l_map] or [l["template_id"] for l in ledgers]
                return {
                    "action": "clarify",
                    "selected_template_id": None,
                    "candidates": [{"template_id": cid, "name": l_map[cid]["name"], "score": None, "reasons": []} for cid in c_ids],
                    "reason": llm_res.get("reason", "存在多个候选模板，请选择本次使用的表单。"),
                    "router_mode": "llm",
                }
            return {
                "action": "no_match",
                "selected_template_id": None,
                "candidates": [{"template_id": l["template_id"], "name": l["name"], "score": 0, "reasons": []} for l in ledgers],
                "reason": llm_res.get("reason", "未找到与本次业务描述匹配的模板，您可以选择已有模板或前往「模板中心」新建。"),
                "router_mode": "llm",
            }

    # 离线确定性打分
    scored = []
    for l in ledgers:
        sc, rs = _score_ledger_offline(text, l)
        scored.append({"template_id": l["template_id"], "name": l["name"], "score": sc, "reasons": rs})
    scored.sort(key=lambda x: x["score"], reverse=True)

    top = scored[0]
    second_score = scored[1]["score"] if len(scored) > 1 else 0.0

    # 无明显命中 -> 明确告知无匹配并引导去模板中心新建
    if top["score"] < 2.5:
        return {
            "action": "no_match",
            "selected_template_id": None,
            "candidates": scored,
            "reason": "未找到与本次业务描述匹配的模板。您可以从下方已有模板中选择，或前往「模板中心」新建自定义模板。",
            "router_mode": "offline",
        }

    # 分差过小（例如 Excel 材料单与 Word 材料单同分/接近）或中等置信 -> 一律先澄清不盲猜
    gap = top["score"] - second_score
    if len(scored) > 1 and second_score >= 2.0 and gap < 2.0:
        close = [c for c in scored if c["score"] >= top["score"] - 2.0 and c["score"] >= 2.0]
        return {
            "action": "clarify",
            "selected_template_id": None,
            "candidates": close,
            "reason": "检测到多个可能匹配的模板，请确认本次要使用的表单类型：",
            "router_mode": "offline",
        }

    if top["score"] < 3.0:
        return {
            "action": "clarify",
            "selected_template_id": None,
            "candidates": [c for c in scored if c["score"] > 0] or scored,
            "reason": "未能完全确定要使用的模板，请确认以下候选表单：",
            "router_mode": "offline",
        }

    return {
        "action": "select",
        "selected_template_id": top["template_id"],
        "candidates": [top],
        "reason": f"已匹配模板「{top['name']}」（依据：{'、'.join(top['reasons'])}）",
        "router_mode": "offline",
    }
