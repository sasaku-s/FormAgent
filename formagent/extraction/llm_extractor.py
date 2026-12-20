"""
FormAgent 可选 OpenAI 兼容大模型提取器模块（隐私最小化 + 降级容错加固）。

模块定位：
    1. 仅当 Settings.llm_enabled 为 True 且配置完整时才发起调用；
    2. 严禁外发任何历史 form_records、查询结果或密钥；仅发送脱敏字段元信息、
       当前系统日期/时区、本次用户输入与当前草稿最小必要字段；
    3. 兼容不支持 response_format=json_object 的上游端点（遇 HTTP 400/422 自动重试一次不带该参数）；
    4. 容错剥离 Markdown JSON 代码块、清洗数值中的千分位逗号与「元」单位（无法解析返回 None，绝不补 0）；
    5. 任何网络/超时/格式异常均清晰降级回退至离线规则提取。

外部依赖：
    - json / re / datetime / zoneinfo（Python 标准库）
    - formagent.config.Settings
    - formagent.extraction.http_client.HttpClientPool
    - formagent.extraction.offline_extractor
"""

# ==================== 【块 1】标准库与内部模块导入 ====================
from __future__ import annotations

import json  # 解析模型返回的 JSON 载荷
import re  # 剥离 Markdown 代码块围栏
from datetime import datetime  # 注入当前本地日期
from typing import Any  # 类型标注
from zoneinfo import ZoneInfo  # 项目时区解析

from formagent.config import Settings  # 全局运行配置
from formagent.config_store import scrub_secret  # 脱敏异常消息防止带出密钥
from formagent.extraction.http_client import HttpClientPool  # 连接池管理
from formagent.extraction.offline_extractor import (  # 手改锁合并与离线兜底
    compute_draft_totals,
    extract_offline,
    merge_draft_with_manual_lock,
)
from formagent.schemas import (  # 请求/响应数据契约
    DraftPayload,
    ExtractResponse,
    TemplateSpec,
)


# ==================== 【块 2】脱敏元信息构造与返回清洗辅助 ====================
def _build_schema_prompt(spec: TemplateSpec) -> str:
    """构造发送给外部模型的纯结构化字段定义（严禁包含任何历史台账记录）。"""
    payload = {
        "header_fields": [
            {
                "field_key": f.field_key,
                "label": f.label,
                "aliases": f.aliases,
                "field_type": f.field_type,
                "required": f.required,
                "unit": f.unit,
                "semantic_role": f.semantic_role,
            }
            for f in spec.header_fields
        ],
        "detail_columns": [
            {
                "field_key": c.field_key,
                "label": c.label,
                "aliases": c.aliases,
                "field_type": c.field_type,
                "unit": c.unit,
                "semantic_role": c.semantic_role,
                "is_formula_col": c.is_formula_col,
            }
            for c in spec.detail_table.columns
            if not c.is_formula_col
        ],
    }
    return json.dumps(payload, ensure_ascii=False)


def _strip_json_fence(raw_text: str) -> str:
    """剥离模型可能包裹的 ```json ... ``` 代码块围栏。"""
    txt = (raw_text or "").strip()
    m = re.match(r"^```(?:json)?\s*(.*?)\s*```$", txt, flags=re.DOTALL | re.IGNORECASE)
    if m:
        return m.group(1).strip()
    return txt


def _clean_numeric_value(val: Any, field_type: str) -> Any:
    """清洗模型输出的数值字符串（逗号与元），无法解析时严格返回 None 绝不填 0。"""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return int(val) if field_type == "integer" and float(val).is_integer() else float(val)
    cleaned = str(val).strip().replace(",", "").replace("元", "").strip()
    if not cleaned:
        return None
    try:
        num = float(cleaned)
    except ValueError:
        return None
    return int(num) if field_type == "integer" and num.is_integer() else num


def _sanitize_extracted_payload(
    new_header: dict[str, Any],
    new_items: list[dict[str, Any]],
    spec: TemplateSpec,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """按模板字段类型清洗模型返回数值，守住缺价不计零边界。"""
    hdr_types = {hf.field_key: hf.field_type for hf in spec.header_fields}
    det_types = {c.field_key: c.field_type for c in spec.detail_table.columns}

    clean_header: dict[str, Any] = {}
    for k, v in new_header.items():
        if k not in hdr_types:
            continue
        if hdr_types[k] in ("number", "integer"):
            cv = _clean_numeric_value(v, hdr_types[k])
            if cv is not None:
                clean_header[k] = cv
        elif v is not None and str(v).strip() != "":
            clean_header[k] = str(v).strip()

    clean_items: list[dict[str, Any]] = []
    for row in new_items:
        c_row: dict[str, Any] = {}
        for k, v in row.items():
            if k not in det_types:
                continue
            if det_types[k] in ("number", "integer"):
                c_row[k] = _clean_numeric_value(v, det_types[k])
            elif v is not None and str(v).strip() != "":
                c_row[k] = str(v).strip()
        if any(val is not None for val in c_row.values()):
            clean_items.append(c_row)
    return (clean_header, clean_items)


# ==================== 【块 3】可选兼容模型提取统一入口 ====================
def extract_with_llm(
    settings: Settings,
    http_pool: HttpClientPool,
    template_id: str,
    version_id: str,
    spec: TemplateSpec,
    user_text: str,
    current_draft: DraftPayload | None = None,
) -> ExtractResponse:
    """
    使用显式启用的 OpenAI 兼容模型提取结构化草稿；未开启或失败时安全回退离线模式。
    """
    # 1. 严格检查开关与配置完整性，未启用时绝不发起网络请求
    if not settings.llm_enabled or not (settings.llm_base_url and settings.llm_api_key and settings.llm_model):
        return extract_offline(
            template_id=template_id,
            version_id=version_id,
            spec=spec,
            user_text=user_text,
            current_draft=current_draft,
            timezone_name=settings.timezone,
            extra_notices=["外部模型未显式开启或配置不完整，已自动保持在离线规则模式（零外部发送）。"],
        )

    # 2. 注入当前系统日期与时区 + 脱敏字段定义 + 最小化当前草稿（绝不附带任何历史台账）
    now_date = datetime.now(ZoneInfo(settings.timezone)).strftime("%Y-%m-%d")
    schema_desc = _build_schema_prompt(spec)
    minimal_draft = (
        {"header": current_draft.header, "items": current_draft.items}
        if current_draft is not None
        else {"header": {}, "items": []}
    )
    system_prompt = (
        f"你是结构化表单提取助手。当前日期为 {now_date}（时区 {settings.timezone}），"
        "请将「今天」「昨天」「前天」按该日期换算为 YYYY-MM-DD；缺年份（如仅说「12月16日」）时保留为 MISSING_YEAR:MM-DD 供用户确认。"
        "请严格返回合法 JSON 对象，键包含 header（对象）、items（数组）、unmapped_hints（字符串数组，记录输入中无对应字段的信息）。"
        "缺单价或未提及字段必须置为 null，严禁编造或填 0。"
        f"字段定义：{schema_desc}"
    )
    endpoint = f"{settings.llm_base_url}/chat/completions"
    headers = {
        "Authorization": f"Bearer {settings.llm_api_key}",
        "Content-Type": "application/json",
    }
    base_body: dict[str, Any] = {
        "model": settings.llm_model,
        "temperature": 0.0,
        "messages": [
            {"role": "system", "content": system_prompt},
            {
                "role": "user",
                "content": json.dumps(
                    {"current_draft": minimal_draft, "user_text": user_text},
                    ensure_ascii=False,
                ),
            },
        ],
    }

    # 3. 发起同步请求；若上游拒绝 response_format（400/422），自动降级重试一次不带该参数
    try:
        client = http_pool.get_client()
        resp = client.post(
            endpoint,
            headers=headers,
            json={**base_body, "response_format": {"type": "json_object"}},
        )
        # 显式拦截 3xx 重定向，严禁把 Authorization 密钥头跟随跳转发送给第三方地址
        if 300 <= resp.status_code < 400:
            raise ValueError(f"上游地址返回重定向（HTTP {resp.status_code}），已拒绝跟随以防密钥泄露。")
        if resp.status_code in (400, 422):
            resp = client.post(endpoint, headers=headers, json=base_body)
            if 300 <= resp.status_code < 400:
                raise ValueError(f"上游地址返回重定向（HTTP {resp.status_code}），已拒绝跟随以防密钥泄露。")
        resp.raise_for_status()
        data = resp.json()
        raw_content = data["choices"][0]["message"]["content"]
        parsed = json.loads(_strip_json_fence(raw_content))
        if not isinstance(parsed, dict):
            raise ValueError("模型返回内容不是 JSON 对象")
        raw_header = parsed.get("header") if isinstance(parsed.get("header"), dict) else {}
        raw_items = parsed.get("items") if isinstance(parsed.get("items"), list) else []
        clean_header, clean_items = _sanitize_extracted_payload(
            raw_header,
            [it for it in raw_items if isinstance(it, dict)],
            spec,
        )
        raw_hints = parsed.get("unmapped_hints")
        unmapped_hints = (
            [str(h).strip() for h in raw_hints if str(h).strip()]
            if isinstance(raw_hints, list)
            else []
        )
    except Exception as exc:
        safe_err = scrub_secret(str(exc), settings.llm_api_key)
        reason = "上游重定向已被安全拦截" if "重定向" in safe_err else type(exc).__name__
        return extract_offline(
            template_id=template_id,
            version_id=version_id,
            spec=spec,
            user_text=user_text,
            current_draft=current_draft,
            timezone_name=settings.timezone,
            extra_notices=[f"兼容模型调用失败（{reason}），已安全降级为离线规则提取。"],
        )

    # 4. 合并手改锁并计算试算金额
    merged_draft, conflicts, req_qs = merge_draft_with_manual_lock(
        current_draft=current_draft,
        template_id=template_id,
        version_id=version_id,
        spec=spec,
        new_header=clean_header,
        new_items=clean_items,
        new_derived_hints={},
    )
    computed_total, missing_cnt = compute_draft_totals(merged_draft, spec)
    notices = ["本次已通过显式启用的兼容模型提取（仅发送脱敏字段定义与本次输入，未发送历史台账）。"]
    if missing_cnt > 0:
        notices.append(f"有 {missing_cnt} 行明细缺少单价或金额，暂未计入合计。")

    return ExtractResponse(
        extractor_mode="llm",
        draft=merged_draft,
        follow_up_questions=req_qs,
        conflicts=conflicts,
        computed_total_amount=computed_total,
        missing_price_count=missing_cnt,
        notices=notices,
        unmapped_hints=unmapped_hints,
    )
