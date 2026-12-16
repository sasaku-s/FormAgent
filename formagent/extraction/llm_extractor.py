"""
FormAgent 可选 OpenAI 兼容大模型提取器模块。

模块定位：
    1. 仅当 Settings.llm_enabled 为 True 且用户请求 mode='llm'、同时配置了完整
       llm_base_url / llm_api_key / llm_model 时才发起调用；
    2. 严禁默认外传任何业务数据；调用时仅发送模板字段说明（中文名/别名/类型/单位/必填）
       与本次用户输入，绝不发送台账历史记录或明细；
    3. 复用线程安全 HttpClientPool 持久化连接池；
    4. 严格解析模型返回的 JSON 结构，任何网络/超时/格式异常均清晰降级提示并回退离线结果，
       绝不伪造数据。

核心边界：
    - 默认关闭，关闭状态下严禁发起任何网络请求。

外部依赖：
    - json（Python 标准库）
    - formagent.config.Settings
    - formagent.extraction.http_client.HttpClientPool
    - formagent.extraction.offline_extractor
"""

# ==================== 【块 1】标准库与内部模块导入 ====================
from __future__ import annotations

import json  # 解析模型返回的 JSON 载荷
from typing import Any  # 类型标注

from formagent.config import Settings  # 全局运行配置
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


# ==================== 【块 2】脱敏字段元信息构造（绝不附带台账明细） ====================
def _build_schema_prompt(spec: TemplateSpec) -> str:
    """
    构造发送给外部模型的纯结构化字段说明（严禁包含任何历史台账记录）。

    参数：
        spec: 模板绑定规格。

    返回值：
        结构化 JSON 描述字符串。
    """
    # 设置 payload 的值
    payload = {
        "header_fields": [
            {
                "field_key": f.field_key,
                "label": f.label,
                "aliases": f.aliases,
                "field_type": f.field_type,
                "required": f.required,
                "unit": f.unit,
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
                "is_formula_col": c.is_formula_col,
            }
            for c in spec.detail_table.columns
            if not c.is_formula_col
        ],
    }
    # 返回 json.dumps() 处理结果
    return json.dumps(payload, ensure_ascii=False)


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

    参数：
        settings: 全局配置对象。
        http_pool: 线程安全 httpx 连接池。
        template_id: 模板 ID。
        version_id: 模板版本 ID。
        spec: 模板绑定规格。
        user_text: 本次用户输入文本。
        current_draft: 可选既有草稿（用于多轮补全）。

    返回值：
        ExtractResponse 提取结果（失败时自动降级并带清晰提示）。
    """
    # 1. 严格检查开关与配置完整性，未启用时绝不发起网络请求
    if not settings.llm_enabled or not (settings.llm_base_url and settings.llm_api_key and settings.llm_model):
        # 返回 extract_offline() 处理结果
        return extract_offline(
            template_id=template_id,
            version_id=version_id,
            spec=spec,
            user_text=user_text,
            current_draft=current_draft,
            timezone_name=settings.timezone,
            extra_notices=["外部模型未显式开启或配置不完整，已自动保持在离线规则模式（零外部发送）。"],
        )

    # 2. 组装仅含字段元信息与本次用户输入的 Chat Completions 请求体
    schema_desc = _build_schema_prompt(spec)
    # 设置 system_prompt 的值
    system_prompt = (
        "你是结构化表单提取助手。请严格根据给定字段定义从用户输入中提取 JSON，"
        "顶层必须且仅包含 header（对象）与 items（数组）两个键；缺单价或未提及字段请置为 null，严禁编造或填 0。"
        f"字段定义：{schema_desc}"
    )
    endpoint = f"{settings.llm_base_url}/chat/completions"
    # 初始化带类型标注的变量 req_body
    req_body: dict[str, Any] = {
        "model": settings.llm_model,
        "temperature": 0.0,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_text},
        ],
    }

    # 3. 发起同步请求并做严格异常处理与降级
    try:
        # 调用 http_pool.get_client() 并赋值给 client
        client = http_pool.get_client()
        # 调用 client.post() 并赋值给 resp
        resp = client.post(
            endpoint,
            headers={
                "Authorization": f"Bearer {settings.llm_api_key}",
                "Content-Type": "application/json",
            },
            json=req_body,
        )
        # 调用 resp.raise_for_status
        resp.raise_for_status()
        # 调用 resp.json() 并赋值给 data
        data = resp.json()
        raw_content = data["choices"][0]["message"]["content"]
        # 调用 json.loads() 并赋值给 parsed
        parsed = json.loads(raw_content)
        # 判断条件 UnaryOp 是否成立
        if not isinstance(parsed, dict):
            raise ValueError("模型返回内容不是 JSON 对象")
        new_header = parsed.get("header") if isinstance(parsed.get("header"), dict) else {}
        new_items = parsed.get("items") if isinstance(parsed.get("items"), list) else []
        # 设置 clean_items 的值
        clean_items = [it for it in new_items if isinstance(it, dict)]
    except Exception as exc:
        # 任何超时、鉴权失败或 JSON 解析异常均回退离线提取并清晰告知原因
        return extract_offline(
            template_id=template_id,
            version_id=version_id,
            spec=spec,
            user_text=user_text,
            current_draft=current_draft,
            timezone_name=settings.timezone,
            extra_notices=[f"兼容模型调用失败（{type(exc).__name__}），已安全降级为离线规则提取。"],
        )

    # 4. 合并手改锁并计算试算金额
    merged_draft, conflicts, req_qs = merge_draft_with_manual_lock(
        current_draft=current_draft,
        template_id=template_id,
        version_id=version_id,
        spec=spec,
        new_header=new_header,
        new_items=clean_items,
        new_derived_hints={},
    )
    # 调用 compute_draft_totals() 并赋值给 Tuple
    computed_total, missing_cnt = compute_draft_totals(merged_draft, spec)
    notices = ["本次已通过显式启用的兼容模型提取（仅发送字段定义与本次输入，未发送历史台账）。"]
    # 判断条件 Compare 是否成立
    if missing_cnt > 0:
        notices.append(f"有 {missing_cnt} 行明细缺少单价或金额，暂未计入合计。")

    # 返回 ExtractResponse() 处理结果
    return ExtractResponse(
        extractor_mode="llm",
        draft=merged_draft,
        follow_up_questions=req_qs,
        conflicts=conflicts,
        computed_total_amount=computed_total,
        missing_price_count=missing_cnt,
        notices=notices,
    )
