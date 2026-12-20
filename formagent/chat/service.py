"""
FormAgent V2 统一对话编排服务。

模块定位：
    1. 串联 chat_sessions/chat_messages 持久化、意图分类、动态自动选模板、
       自然语言填单/多轮补全/切换模板/手改锁保存、两阶段防撕裂入账与受限查账；
    2. 严守会话状态隔离：插问查账绝不覆写 active_draft；删除对话绝不删除已入账台账；
    3. 严守防重复提交：草稿入账成功后将对应历史草稿卡片标为 locked=True + committed_record_id，
       刷新网页或旧卡再次点击均安全幂等拦截，绝不生成重复单据。
"""

# ==================== 【块 1】标准库与内部导入 ====================
from __future__ import annotations

import uuid  # 生成每份新草稿独立幂等键
from pathlib import Path  # 检查混合单位风险所需模板路径
from typing import Any, Callable  # 提交回调注入

from formagent.chat.nl_query import execute_nl_query  # 受限自然语言查账
from formagent.chat.router import (  # 意图分类与动态选表
    classify_intent,
    extract_switch_template_hint,
    is_ledger_delete_request,
    route_template,
)
from formagent.config import Settings  # 运行配置
from formagent.db.repository import FormRepository  # 会话与权威台账仓储
from formagent.extraction.http_client import HttpClientPool  # 共享连接池
from formagent.extraction.llm_extractor import extract_with_llm  # 可选兼容模型提取
from formagent.extraction.offline_extractor import compute_draft_totals, extract_offline  # 离线提取与试算
from formagent.integration.service import IntegrationService  # 动态读取脱敏模板元信息
from formagent.query.engine import QueryEngine  # 权威只读查询引擎
from formagent.schemas import (  # 数据契约
    CommitRecordRequest,
    CommitRecordResponse,
    DraftPayload,
    ExtractResponse,
)
from formagent.templates.renderer import (  # 混合单位危险公式实时预警
    MixedUnitFormulaError,
    check_mixed_unit_formula_risk,
)


def _new_idem_key() -> str:
    """生成与现有入账契约一致的草稿幂等键。"""
    return f"chat_idem_{uuid.uuid4().hex[:16]}"


def _compute_unit_summary(draft: DraftPayload, spec: Any) -> list[dict[str, Any]]:
    """按计量单位汇总草稿明细数量（无单位列且无固定单位时跳过，避免出现「未标单位」干扰）。"""
    role_col = {c.semantic_role: c for c in spec.detail_table.columns if c.semantic_role != "none"}
    q_col = role_col.get("quantity")
    u_col = role_col.get("unit")
    if not q_col or (not u_col and not q_col.unit):
        return []
    q_key = q_col.field_key
    u_key = u_col.field_key if u_col else None
    agg: dict[str, float] = {}
    for row in draft.items:
        raw_q = row.get(q_key)
        if raw_q is None or raw_q == "" or isinstance(raw_q, bool):
            continue
        try:
            qf = float(str(raw_q).replace(",", "").strip())
        except ValueError:
            continue
        uk = (str(row.get(u_key) or "").strip() or (q_col.unit or "未标单位")) if u_key else (q_col.unit or "未标单位")
        agg[uk] = round(agg.get(uk, 0.0) + qf, 4)
    return [{"unit": u, "total_quantity": q} for u, q in agg.items()]


# ==================== 【块 2】ChatService 对话编排核心类 ====================
class ChatService:
    """统一对话工作台编排门面。"""

    def __init__(
        self,
        settings: Settings,
        repo: FormRepository,
        query_engine: QueryEngine,
        integration: IntegrationService,
        http_pool: HttpClientPool,
        commit_fn: Callable[[CommitRecordRequest], CommitRecordResponse],
    ) -> None:
        """
        初始化统一对话编排服务并绑定共享依赖。

        参数：
            settings: 运行期配置对象。
            repo: 会话与权威台账仓储。
            query_engine: 统一只读查账引擎。
            integration: 脱敏模板元信息门面。
            http_pool: 共享 HTTP 连接池。
            commit_fn: 复用的两阶段防撕裂入账提交回调。
        """
        self.settings = settings
        self.repo = repo
        self.query_engine = query_engine
        self.integration = integration
        self.http_pool = http_pool
        # 复用 FastAPI 主应用内的两阶段防撕裂 + 按幂等键加锁提交函数
        self.commit_fn = commit_fn

    def _effective_mode(self, requested_mode: str | None) -> str:
        """解析实际提取/规划模式（未传时按是否已配置兼容模型自动判定）。"""
        llm_ready = bool(
            self.settings.llm_enabled
            and self.settings.llm_base_url
            and self.settings.llm_api_key
            and self.settings.llm_model
        )
        if requested_mode == "offline":
            return "offline"
        if requested_mode == "llm":
            return "llm" if llm_ready else "offline"
        return "llm" if llm_ready else "offline"

    def _build_draft_card_payload(
        self,
        tpl_info: dict[str, Any],
        extract_res: ExtractResponse,
        idempotency_key: str,
        source_text: str,
        route_reason: str = "",
        locked: bool = False,
        committed_record_id: str | None = None,
    ) -> dict[str, Any]:
        """组装前端可直接渲染的可编辑草稿卡片载荷（含混合单位实时预警）。"""
        spec = tpl_info["spec"]
        mixed_warning = None
        try:
            orig_fp = Path(tpl_info["orig_file_path"])
            if orig_fp.exists():
                check_mixed_unit_formula_risk(orig_fp, spec, extract_res.draft.items)
        except MixedUnitFormulaError as exc:
            mixed_warning = str(exc)

        return {
            "template_id": tpl_info["template_id"],
            "template_name": tpl_info["name"],
            "version_id": tpl_info["version_id"],
            "version_no": tpl_info["version_no"],
            "file_type": spec.file_type,
            "ledger_mode": spec.ledger_mode,
            "max_rows": spec.detail_table.max_rows if spec.ledger_mode == "voucher" else None,
            "spec": spec.model_dump(),
            "idempotency_key": idempotency_key,
            "source_text": source_text,
            "route_reason": route_reason,
            "extractor_mode": extract_res.extractor_mode,
            "draft": extract_res.draft.model_dump(),
            "follow_up_questions": [q.model_dump() for q in extract_res.follow_up_questions],
            "conflicts": [c.model_dump() for c in extract_res.conflicts],
            "computed_total_amount": extract_res.computed_total_amount,
            "missing_price_count": extract_res.missing_price_count,
            "unit_aggregates": _compute_unit_summary(extract_res.draft, spec),
            "notices": extract_res.notices,
            "unmapped_hints": extract_res.unmapped_hints,
            "mixed_unit_warning": mixed_warning,
            "locked": locked,
            "committed_record_id": committed_record_id,
        }

    def _run_extract(
        self,
        tpl_info: dict[str, Any],
        user_text: str,
        current_draft: DraftPayload | None,
        mode: str,
    ) -> ExtractResponse:
        """统一执行离线或可选 LLM 提取。"""
        if mode == "llm":
            return extract_with_llm(
                settings=self.settings,
                http_pool=self.http_pool,
                template_id=tpl_info["template_id"],
                version_id=tpl_info["version_id"],
                spec=tpl_info["spec"],
                user_text=user_text,
                current_draft=current_draft,
            )
        return extract_offline(
            template_id=tpl_info["template_id"],
            version_id=tpl_info["version_id"],
            spec=tpl_info["spec"],
            user_text=user_text,
            current_draft=current_draft,
            timezone_name=self.settings.timezone,
        )

    def _maybe_update_title(self, session: dict[str, Any], text: str) -> None:
        """首条有效业务消息自动生成简洁会话标题。"""
        if session.get("title") in ("新对话", "", None) and (text or "").strip():
            short = (text or "").strip().replace("\n", " ")[:20]
            self.repo.update_chat_session_state(session["session_id"], title=short)

    def _get_active_draft_label(self, session: dict[str, Any]) -> str | None:
        """返回当前未确认草稿对应的模板中文名。"""
        ad = session.get("active_draft")
        if not ad or session.get("active_draft_status") not in ("clarifying", "editing"):
            return None
        tid = ad.get("template_id")
        if not tid:
            return None
        tpl = self.repo.get_template_version(tid)
        return tpl["name"] if tpl else None

    def handle_message(
        self,
        session_id: str,
        *,
        text: str = "",
        selected_template_id: str | None = None,
        clarify_action: str | None = None,
        clarify_payload: dict[str, Any] | None = None,
        requested_mode: str | None = None,
    ) -> dict[str, Any]:
        """处理用户发送的自然语言消息或澄清卡片点击。"""
        session = self.repo.get_chat_session(session_id)
        if not session:
            raise ValueError("未找到指定对话会话。")

        clean_text = (text or "").strip()
        c_payload = clarify_payload or {}
        mode = self._effective_mode(requested_mode)
        ledgers = self.integration.list_ledgers()

        # 记录用户侧消息（澄清按钮点击若未传 text，生成清晰简短动作描述）
        user_display = clean_text
        if not user_display and clarify_action == "select_template" and selected_template_id:
            t_hit = next((l["name"] for l in ledgers if l["template_id"] == selected_template_id), selected_template_id)
            user_display = f"选择模板：{t_hit}"
        elif not user_display and clarify_action:
            user_display = str(c_payload.get("display_label") or "确认筛选条件")

        if user_display:
            self.repo.append_chat_message(session_id, "user", "text", user_display, {})
            self._maybe_update_title(session, user_display)

        has_active_draft = bool(
            session.get("active_draft")
            and session.get("active_draft_status") in ("clarifying", "editing")
        )
        pending_route = session.get("pending_route")
        has_pending_route = bool(pending_route)

        # 0. 安全铁律：严禁通过聊天或大模型自动删除已入账台账单据（引导人工二次确认）
        if clean_text and is_ledger_delete_request(clean_text):
            self.repo.append_chat_message(
                session_id,
                "assistant",
                "text",
                "出于台账安全考虑，对话与模型禁止自动删除已入账单据。请前往左侧「台账与续记」点击目标单据的「删除」，或在查账卡片点击「查看原单」后在详情弹窗中核对明细并人工确认删除（删除可恢复，原件与编号均保留）。",
                {"blocked_auto_delete": True},
            )
            return self.get_session_detail(session_id)

        # 1. 处理查账澄清卡片回调
        if clarify_action in ("query_template", "query_person", "query_category"):
            q_out = execute_nl_query(
                clean_text or str((session.get("pending_query_clarify") or {}).get("orig_text") or ""),
                query_engine=self.query_engine,
                ledgers=ledgers,
                settings=self.settings,
                http_pool=self.http_pool,
                last_query_spec=session.get("last_query_spec"),
                clarify_action=clarify_action,
                clarify_payload=c_payload,
                has_uncommitted_draft=has_active_draft,
                active_draft_label=self._get_active_draft_label(session),
                mode=mode,
            )
            # 严格仅更新查账字段，绝不覆写 active_draft
            self.repo.update_chat_session_state(
                session_id,
                last_query_spec=q_out["last_query_spec"],
                pending_query_clarify=q_out["pending_query_clarify"],
            )
            self.repo.append_chat_message(session_id, "assistant", q_out["card_type"], q_out["text_content"], q_out["payload"])
            return self.get_session_detail(session_id)

        # 2. 处理选表澄清卡片回调（使用 pending_route 中保存的原始输入文本建草稿）
        if clarify_action == "select_template" and selected_template_id:
            tpl_info = self.repo.get_template_version(selected_template_id)
            if not tpl_info:
                self.repo.append_chat_message(session_id, "assistant", "error", "所选模板不存在或已停用。", {})
                return self.get_session_detail(session_id)
            orig_text = clean_text or str((pending_route or {}).get("source_text") or "")
            if not orig_text:
                orig_text = ""
            ext_res = (
                self._run_extract(tpl_info, orig_text, None, mode)
                if orig_text
                else ExtractResponse(
                    extractor_mode=mode,
                    draft=DraftPayload(template_id=tpl_info["template_id"], version_id=tpl_info["version_id"]),
                )
            )
            idem_key = _new_idem_key()
            draft_status = "clarifying" if ext_res.follow_up_questions else "editing"
            card_payload = self._build_draft_card_payload(
                tpl_info, ext_res, idem_key, orig_text, route_reason="已按您的选择锁定模板"
            )
            self.repo.update_chat_session_state(
                session_id,
                active_draft=card_payload["draft"],
                active_idempotency_key=idem_key,
                active_draft_status=draft_status,
                pending_route=None,
                last_template_id=tpl_info["template_id"],
            )
            msg = self.repo.append_chat_message(
                session_id,
                "assistant",
                "draft",
                f"已选用「{tpl_info['name']}」生成待确认草稿，请核对后点击确认入账。",
                {**card_payload, "_source_text": orig_text},
            )
            # 把 message_id 写入草稿上下文方便前端准确绑定与后续锁定
            self.repo.update_chat_session_state(
                session_id,
                active_draft={**card_payload["draft"], "_draft_message_id": msg["message_id"], "_source_text": orig_text},
            )
            return self.get_session_detail(session_id)

        # 3. 意图分类（即使有进行中草稿，查询意图绝不覆写草稿）
        intent = classify_intent(
            clean_text,
            has_active_draft=has_active_draft,
            has_pending_route=has_pending_route,
            has_last_query=bool(session.get("last_query_spec")),
            has_pending_query_clarify=bool(session.get("pending_query_clarify")),
        )

        # 3a. 放弃草稿
        if intent == "cancel_draft":
            return self.cancel_draft(session_id)

        # 3b. 显式切换模板（保留原始录入句重提取）
        if intent == "switch_template":
            hint = extract_switch_template_hint(clean_text) or ""
            hit = next((l for l in ledgers if hint and hint.lower() in l["name"].lower()), None)
            if not hit:
                route_res = route_template(hint or clean_text, ledgers, settings=self.settings, http_pool=self.http_pool, mode="offline")
                self.repo.append_chat_message(
                    session_id,
                    "assistant",
                    "template_clarify",
                    f"未精确匹配到「{hint}」，请直接点选要切换的模板：",
                    {"action": "clarify", "candidates": route_res["candidates"], "reason": "请选择要切换的目标模板"},
                )
                return self.get_session_detail(session_id)
            prev_source = (session.get("active_draft") or {}).get("_source_text") or (pending_route or {}).get("source_text") or ""
            return self.switch_draft_template(session_id, hit["template_id"], prev_source, mode)

        # 3c. 受限自然语言查账（绝不改动 active_draft）
        if intent == "query":
            q_out = execute_nl_query(
                clean_text,
                query_engine=self.query_engine,
                ledgers=ledgers,
                settings=self.settings,
                http_pool=self.http_pool,
                last_query_spec=session.get("last_query_spec"),
                has_uncommitted_draft=has_active_draft,
                active_draft_label=self._get_active_draft_label(session),
                mode=mode,
            )
            p_clarify = q_out["pending_query_clarify"]
            if p_clarify:
                p_clarify["orig_text"] = clean_text
            self.repo.update_chat_session_state(
                session_id,
                last_query_spec=q_out["last_query_spec"],
                pending_query_clarify=p_clarify,
            )
            self.repo.append_chat_message(
                session_id, "assistant", q_out["card_type"], q_out["text_content"], q_out["payload"]
            )
            return self.get_session_detail(session_id)

        # 3c-ext. 若用户从模板库/预览弹窗显式选定了模板（无活跃草稿且非查询意图），跳过模糊自动选表澄清直接按指定模板生成草稿
        if selected_template_id and not clarify_action and not has_active_draft and clean_text and intent in ("entry", "clarify"):
            tpl_info = self.repo.get_template_version(selected_template_id)
            if not tpl_info:
                self.repo.append_chat_message(session_id, "assistant", "error", "所选模板不存在或已停用，请重新在模板中心选择。", {})
                return self.get_session_detail(session_id)
            ext_res = self._run_extract(tpl_info, clean_text, None, mode)
            idem_key = _new_idem_key()
            card_payload = self._build_draft_card_payload(
                tpl_info,
                ext_res,
                idem_key,
                clean_text,
                route_reason=f"已按您预选的模板「{tpl_info['name']}」生成待确认草稿",
            )
            draft_status = "clarifying" if ext_res.follow_up_questions else "editing"
            summary_tip = (
                f"已按您选定的「{tpl_info['name']}」生成草稿，请核对后点击「确认入账并出表」。"
                if not ext_res.follow_up_questions
                else f"已按您选定的「{tpl_info['name']}」生成草稿，请继续补充缺失必填项后入账。"
            )
            msg = self.repo.append_chat_message(session_id, "assistant", "draft", summary_tip, card_payload)
            self.repo.update_chat_session_state(
                session_id,
                active_draft={**card_payload["draft"], "_draft_message_id": msg["message_id"], "_source_text": clean_text},
                active_idempotency_key=idem_key,
                active_draft_status=draft_status,
                pending_route=None,
                last_template_id=tpl_info["template_id"],
            )
            return self.get_session_detail(session_id)

        # 3d. 无法明确判定意图 -> 友好引导
        if intent == "clarify":
            self.repo.append_chat_message(
                session_id,
                "assistant",
                "text",
                "您可以直接描述一笔业务来填表（如「韩总出差费 5000」），或者直接提问查账（如「韩总出差费多少」）。",
                {},
            )
            return self.get_session_detail(session_id)

        # 4. 填单 / 补充草稿流程
        if has_pending_route and not has_active_draft:
            # 选表澄清后若用户直接手打模板名/关键词（如「混合单位安全版」「用Word含表尾」），保留原句建草稿
            cand_ids = [c.get("template_id") for c in (pending_route.get("candidates") or []) if c.get("template_id")]
            cand_ledgers = [l for l in ledgers if l["template_id"] in cand_ids] or ledgers
            matched_cand = self._match_pending_route_reply(clean_text, cand_ledgers)
            if matched_cand is not None:
                tpl_info = self.repo.get_template_version(matched_cand["template_id"])
                if tpl_info:
                    orig_text = str(pending_route.get("source_text") or "").strip()
                    ext_res = (
                        self._run_extract(tpl_info, orig_text, None, mode)
                        if orig_text
                        else ExtractResponse(
                            extractor_mode=mode,
                            draft=DraftPayload(template_id=tpl_info["template_id"], version_id=tpl_info["version_id"]),
                        )
                    )
                    idem_key = _new_idem_key()
                    card_payload = self._build_draft_card_payload(
                        tpl_info, ext_res, idem_key, orig_text, route_reason=f"已按回复选择「{tpl_info['name']}」并保留原句提取"
                    )
                    msg = self.repo.append_chat_message(
                        session_id,
                        "assistant",
                        "draft",
                        f"已选用「{tpl_info['name']}」并保留原句生成待确认草稿，请核对后点击确认入账。",
                        {**card_payload, "_source_text": orig_text},
                    )
                    self.repo.update_chat_session_state(
                        session_id,
                        active_draft={**card_payload["draft"], "_draft_message_id": msg["message_id"], "_source_text": orig_text},
                        active_idempotency_key=idem_key,
                        active_draft_status="clarifying" if ext_res.follow_up_questions else "editing",
                        pending_route=None,
                        last_template_id=tpl_info["template_id"],
                    )
                    return self.get_session_detail(session_id)

        if has_active_draft:
            cur_raw = dict(session["active_draft"])
            cur_raw.pop("_draft_message_id", None)
            prev_source = str(cur_raw.pop("_source_text", "") or "")
            cur_draft = DraftPayload.model_validate(cur_raw)
            tpl_info = self.repo.get_template_version(cur_draft.template_id, cur_draft.version_id)
            if not tpl_info:
                self.repo.append_chat_message(session_id, "assistant", "error", "当前草稿关联模板不存在。", {})
                return self.get_session_detail(session_id)

            ext_res = self._run_extract(tpl_info, clean_text, cur_draft, mode)
            idem_key = session.get("active_idempotency_key") or _new_idem_key()
            combined_src = (prev_source + "\n" + clean_text).strip() if prev_source else clean_text
            card_payload = self._build_draft_card_payload(
                tpl_info, ext_res, idem_key, combined_src, route_reason="已补充更新当前草稿（手改锁已保留）"
            )
            draft_status = "clarifying" if ext_res.follow_up_questions else "editing"
            msg = self.repo.append_chat_message(
                session_id,
                "assistant",
                "draft",
                "已根据您的补充更新草稿，请核对后点击确认入账。" if not ext_res.follow_up_questions else "已更新草稿，仍有待补充项，请继续输入或在卡片中填写。",
                card_payload,
            )
            # 锁定旧的草稿卡片，防止用户在多张历史卡之间混淆重复提交
            self._lock_previous_draft_cards(session_id, exclude_message_id=msg["message_id"], reason="superseded")
            self.repo.update_chat_session_state(
                session_id,
                active_draft={**card_payload["draft"], "_draft_message_id": msg["message_id"], "_source_text": combined_src},
                active_idempotency_key=idem_key,
                active_draft_status=draft_status,
                pending_route=None,
                last_template_id=tpl_info["template_id"],
            )
            return self.get_session_detail(session_id)

        # 5. 全新填单 -> 先动态自动选模板（保守澄清原则，绝不盲猜）
        route_res = route_template(
            clean_text,
            ledgers,
            settings=self.settings,
            http_pool=self.http_pool,
            mode=mode,
        )
        if route_res["action"] != "select":
            self.repo.update_chat_session_state(
                session_id,
                pending_route={"source_text": clean_text, "candidates": route_res["candidates"], "action": route_res["action"]},
            )
            self.repo.append_chat_message(
                session_id,
                "assistant",
                "template_clarify",
                route_res["reason"],
                {
                    "action": route_res["action"],
                    "reason": route_res["reason"],
                    "source_text": clean_text,
                    "candidates": route_res["candidates"],
                    "router_mode": route_res["router_mode"],
                },
            )
            return self.get_session_detail(session_id)

        tpl_info = self.repo.get_template_version(route_res["selected_template_id"])
        if not tpl_info:
            self.repo.append_chat_message(session_id, "assistant", "error", "选中的模板已失效。", {})
            return self.get_session_detail(session_id)

        ext_res = self._run_extract(tpl_info, clean_text, None, mode)
        idem_key = _new_idem_key()
        card_payload = self._build_draft_card_payload(
            tpl_info, ext_res, idem_key, clean_text, route_reason=route_res["reason"]
        )
        draft_status = "clarifying" if ext_res.follow_up_questions else "editing"
        summary_tip = (
            f"已自动匹配「{tpl_info['name']}」并生成草稿，请核对后点击「确认入账并出表」。"
            if not ext_res.follow_up_questions
            else f"已自动匹配「{tpl_info['name']}」并生成草稿，请继续补充缺失必填项后入账。"
        )
        msg = self.repo.append_chat_message(session_id, "assistant", "draft", summary_tip, card_payload)
        self.repo.update_chat_session_state(
            session_id,
            active_draft={**card_payload["draft"], "_draft_message_id": msg["message_id"], "_source_text": clean_text},
            active_idempotency_key=idem_key,
            active_draft_status=draft_status,
            pending_route=None,
            last_template_id=tpl_info["template_id"],
        )
        return self.get_session_detail(session_id)

    def _match_pending_route_reply(self, reply_text: str, cand_ledgers: list[dict[str, Any]]) -> dict[str, Any] | None:
        """
        将用户在选表澄清后的短文字回复与候选模板匹配，命中唯一候选时返回该模板元信息。
        """
        clean = (reply_text or "").strip()
        if not clean or len(clean) > 40:
            return None
        low = clean.lower()
        # 1. 优先按格式特征/模板核心子串匹配
        hits: list[dict[str, Any]] = []
        for l in cand_ledgers:
            name = str(l.get("name") or "")
            name_low = name.lower()
            aliases = [str(a).lower() for a in (l.get("aliases") or [])]
            if clean in name or any(clean in a or (len(a) >= 2 and a in low) for a in aliases):
                hits.append(l)
                continue
            if ("word" in low or "docx" in low or "表尾" in clean) and ("word" in name_low or "表尾" in name):
                hits.append(l)
                continue
            if ("excel" in low or "xlsx" in low or "安全版" in clean) and ("word" not in name_low and "excel" not in low or "安全版" in name):
                if ("安全版" in clean and "安全版" in name) or ("excel" in low and "word" not in name_low):
                    hits.append(l)
                    continue
        if len(hits) == 1:
            return hits[0]
        # 2. 回退使用路由器在候选池内做一次窄范围打分（仅在唯一 select 时采纳）
        route = route_template(clean, cand_ledgers, settings=self.settings, http_pool=self.http_pool, mode="offline")
        if route["action"] == "select" and route.get("selected_template_id"):
            return next((l for l in cand_ledgers if l["template_id"] == route["selected_template_id"]), None)
        return None

    def _lock_previous_draft_cards(
        self,
        session_id: str,
        *,
        exclude_message_id: str | None = None,
        committed_record_id: str | None = None,
        reason: str = "committed",
    ) -> None:
        """锁定历史草稿卡载荷，保证刷新页面后依然只读不可重复提交。"""
        for m in self.repo.list_chat_messages(session_id):
            if m["card_type"] != "draft":
                continue
            if exclude_message_id and m["message_id"] == exclude_message_id:
                continue
            payload = dict(m["payload"] or {})
            if payload.get("locked"):
                continue
            payload["locked"] = True
            payload["lock_reason"] = reason
            if committed_record_id:
                payload["committed_record_id"] = committed_record_id
            self.repo.update_chat_message_payload(m["message_id"], payload)

    def save_draft_edit(self, session_id: str, draft: DraftPayload) -> dict[str, Any]:
        """保存用户在草稿卡片上的手动修改并实时重算金额与分单位数量。"""
        session = self.repo.get_chat_session(session_id)
        if not session:
            raise ValueError("未找到指定对话会话。")
        if session.get("active_draft_status") not in ("clarifying", "editing") or not session.get("active_draft"):
            raise ValueError("当前会话没有可编辑的进行中草稿。")

        prev_meta = session["active_draft"]
        draft_msg_id = prev_meta.get("_draft_message_id")
        source_text = prev_meta.get("_source_text", "")
        tpl_info = self.repo.get_template_version(draft.template_id, draft.version_id)
        if not tpl_info:
            raise ValueError("未找到草稿关联的模板版本。")

        spec = tpl_info["spec"]
        total, miss_cnt = compute_draft_totals(draft, spec)
        units = _compute_unit_summary(draft, spec)

        # 检查是否仍有未填必填表头或必填明细列
        remaining_qs = []
        for hf in spec.header_fields:
            val = draft.header.get(hf.field_key)
            if hf.required and (val is None or str(val).strip() == "" or str(val).startswith("MISSING_YEAR:")):
                remaining_qs.append({"field_key": hf.field_key, "question": f"请补充必填表头「{hf.label}」。", "reason": "missing_required"})
        req_detail_cols = [c for c in spec.detail_table.columns if c.required and not c.is_formula_col]
        for idx, row in enumerate(draft.items):
            for rc in req_detail_cols:
                rv = row.get(rc.field_key)
                if rv is None or str(rv).strip() == "":
                    remaining_qs.append({"field_key": f"{idx}.{rc.field_key}", "question": f"请补充第 {idx + 1} 行必填列「{rc.label}」。", "reason": "missing_required"})

        mixed_warning = None
        try:
            orig_fp = Path(tpl_info["orig_file_path"])
            if orig_fp.exists():
                check_mixed_unit_formula_risk(orig_fp, spec, draft.items)
        except MixedUnitFormulaError as exc:
            mixed_warning = str(exc)

        updated_status = "clarifying" if remaining_qs else "editing"
        self.repo.update_chat_session_state(
            session_id,
            active_draft={**draft.model_dump(), "_draft_message_id": draft_msg_id, "_source_text": source_text},
            active_draft_status=updated_status,
        )
        # 同步更新对应草稿卡片消息的持久化内容，刷新不丢失手改结果
        if draft_msg_id:
            for m in self.repo.list_chat_messages(session_id):
                if m["message_id"] == draft_msg_id:
                    pl = dict(m["payload"] or {})
                    pl["draft"] = draft.model_dump()
                    pl["computed_total_amount"] = total
                    pl["missing_price_count"] = miss_cnt
                    pl["unit_aggregates"] = units
                    pl["follow_up_questions"] = remaining_qs
                    pl["mixed_unit_warning"] = mixed_warning
                    self.repo.update_chat_message_payload(draft_msg_id, pl)
                    break

        return {
            "draft": draft.model_dump(),
            "computed_total_amount": total,
            "missing_price_count": miss_cnt,
            "unit_aggregates": units,
            "follow_up_questions": remaining_qs,
            "mixed_unit_warning": mixed_warning,
            "active_draft_status": updated_status,
        }

    def switch_draft_template(
        self,
        session_id: str,
        target_template_id: str,
        source_text: str | None = None,
        requested_mode: str | None = None,
    ) -> dict[str, Any]:
        """显式切换当前草稿模板，保留原始输入文本按新模板重新提取。"""
        session = self.repo.get_chat_session(session_id)
        if not session:
            raise ValueError("未找到指定对话会话。")
        tpl_info = self.repo.get_template_version(target_template_id)
        if not tpl_info:
            raise ValueError("目标模板不存在或已停用。")

        orig_text = (source_text or "").strip()
        if not orig_text:
            orig_text = str((session.get("active_draft") or {}).get("_source_text") or (session.get("pending_route") or {}).get("source_text") or "")

        mode = self._effective_mode(requested_mode)
        ext_res = (
            self._run_extract(tpl_info, orig_text, None, mode)
            if orig_text
            else ExtractResponse(
                extractor_mode=mode,
                draft=DraftPayload(template_id=tpl_info["template_id"], version_id=tpl_info["version_id"]),
            )
        )
        idem_key = _new_idem_key()
        card_payload = self._build_draft_card_payload(
            tpl_info, ext_res, idem_key, orig_text, route_reason=f"已切换至「{tpl_info['name']}」并保留原句重新提取"
        )
        msg = self.repo.append_chat_message(
            session_id,
            "assistant",
            "draft",
            f"已切换为「{tpl_info['name']}」，请核对新草稿。",
            card_payload,
        )
        self._lock_previous_draft_cards(session_id, exclude_message_id=msg["message_id"], reason="switched")
        self.repo.update_chat_session_state(
            session_id,
            active_draft={**card_payload["draft"], "_draft_message_id": msg["message_id"], "_source_text": orig_text},
            active_idempotency_key=idem_key,
            active_draft_status="clarifying" if ext_res.follow_up_questions else "editing",
            pending_route=None,
            last_template_id=tpl_info["template_id"],
        )
        return self.get_session_detail(session_id)

    def commit_draft(
        self,
        session_id: str,
        *,
        draft_override: DraftPayload | None = None,
        draft_message_id: str | None = None,
        idempotency_key: str | None = None,
        extractor_mode: str = "offline",
    ) -> dict[str, Any]:
        """
        人工确认入账：严格复用原两阶段防撕裂提交与幂等锁，成功后锁定历史草稿卡并追加回执卡。
        """
        session = self.repo.get_chat_session(session_id)
        if not session:
            raise ValueError("未找到指定对话会话。")

        # 若客户端点的是已锁定或已失效的历史草稿卡，严格拦截防绕过提交
        if draft_message_id:
            for m in self.repo.list_chat_messages(session_id):
                if m["message_id"] != draft_message_id:
                    continue
                pl = m["payload"] or {}
                if pl.get("committed_record_id"):
                    rid = pl["committed_record_id"]
                    detail = self.repo.get_record_detail(rid)
                    if detail:
                        if detail.get("is_deleted"):
                            return {
                                "replayed": True,
                                "is_deleted": True,
                                "record_id": rid,
                                "seq_no": detail["seq_no"],
                                "message": f"该草稿对应的单据 #{detail['seq_no']} 已在台账中删除（原件与编号已保留），禁止通过旧草稿卡绕过重复提交；如需恢复请前往台账「已删除」列表。",
                                "session": self.get_session_detail(session_id),
                            }
                        return {
                            "replayed": True,
                            "is_deleted": False,
                            "record_id": rid,
                            "seq_no": detail["seq_no"],
                            "message": "该草稿已确认入账，已锁定防止重复提交。",
                            "session": self.get_session_detail(session_id),
                        }
                if pl.get("locked"):
                    raise ValueError("该历史草稿卡已失效或已切换，请操作下方最新草稿。")

        raw_active = session.get("active_draft")
        if draft_override is None and not raw_active:
            raise ValueError("当前会话没有待确认入账的草稿。")

        if draft_override is not None:
            draft_to_commit = draft_override
        else:
            cleaned = dict(raw_active)
            cleaned.pop("_draft_message_id", None)
            cleaned.pop("_source_text", None)
            draft_to_commit = DraftPayload.model_validate(cleaned)

        idem = idempotency_key or session.get("active_idempotency_key") or _new_idem_key()
        commit_res = self.commit_fn(
            CommitRecordRequest(
                idempotency_key=idem,
                draft=draft_to_commit,
                source_type="agent_entry",
                extractor_mode="llm" if extractor_mode == "llm" else "offline",
            )
        )

        # 入账成功：锁定全部未锁草稿卡，追加绿色确认回执卡，并清空 active_draft 以便继续下一笔
        self._lock_previous_draft_cards(session_id, committed_record_id=commit_res.record_id, reason="committed")
        tpl_info = self.repo.get_template_version(draft_to_commit.template_id, draft_to_commit.version_id)
        receipt_payload = {
            "record_id": commit_res.record_id,
            "seq_no": commit_res.seq_no,
            "template_id": draft_to_commit.template_id,
            "template_name": tpl_info["name"] if tpl_info else "",
            "computed_total_amount": commit_res.computed_total_amount,
            "missing_price_count": commit_res.missing_price_count,
            "replayed": commit_res.replayed,
            "download_url": f"/api/records/{commit_res.record_id}/download",
            "message": commit_res.message,
        }
        self.repo.append_chat_message(
            session_id,
            "assistant",
            "commit_receipt",
            f"已正式入账 #{commit_res.seq_no}（{commit_res.record_id}）。" if not commit_res.replayed else "检测到重复提交（幂等命中），已返回原单据回执。",
            receipt_payload,
        )
        self.repo.update_chat_session_state(
            session_id,
            active_draft=None,
            active_idempotency_key=None,
            active_draft_status="committed",
            pending_route=None,
        )
        return {
            "replayed": commit_res.replayed,
            "record_id": commit_res.record_id,
            "seq_no": commit_res.seq_no,
            "computed_total_amount": commit_res.computed_total_amount,
            "message": commit_res.message,
            "session": self.get_session_detail(session_id),
        }

    def cancel_draft(self, session_id: str) -> dict[str, Any]:
        """显式放弃当前会话未确认草稿并锁定旧草稿卡。"""
        session = self.repo.get_chat_session(session_id)
        if not session:
            raise ValueError("未找到指定对话会话。")
        self._lock_previous_draft_cards(session_id, reason="cancelled")
        self.repo.update_chat_session_state(
            session_id,
            active_draft=None,
            active_idempotency_key=None,
            active_draft_status="none",
            pending_route=None,
        )
        self.repo.append_chat_message(session_id, "assistant", "text", "已放弃当前草稿（未写入正式台账）。", {})
        return self.get_session_detail(session_id)

    def get_session_detail(self, session_id: str) -> dict[str, Any]:
        """返回会话元信息、全量持久化消息、活跃草稿状态及引用单据实时状态映射。"""
        session = self.repo.get_chat_session(session_id)
        if not session:
            raise ValueError("未找到指定对话会话。")
        messages = self.repo.list_chat_messages(session_id)
        # 收集会话内所有卡片引用的 record_id，附带最新删除/恢复状态供前端实时标注
        ref_ids: list[str] = []
        for m in messages:
            pl = m.get("payload") or {}
            ctype = m.get("card_type")
            if ctype == "draft" and pl.get("committed_record_id"):
                ref_ids.append(str(pl["committed_record_id"]))
            elif ctype == "commit_receipt" and pl.get("record_id"):
                ref_ids.append(str(pl["record_id"]))
            elif ctype == "query_result":
                for rec in pl.get("matched_records") or []:
                    if rec.get("record_id"):
                        ref_ids.append(str(rec["record_id"]))
                for it in pl.get("matched_items") or []:
                    if it.get("record_id"):
                        ref_ids.append(str(it["record_id"]))
        record_statuses = self.repo.get_record_statuses(ref_ids)
        return {
            "session": session,
            "messages": messages,
            "active_draft_label": self._get_active_draft_label(session),
            "record_statuses": record_statuses,
        }
