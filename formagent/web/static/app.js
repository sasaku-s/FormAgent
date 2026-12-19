/**
 * FormAgent V2 统一对话工作台前端控制器（纯原生 ES6，零外部依赖）。
 *
 * 功能分区：
 *   1. 全局状态、安全转义、Toast 与反馈横幅（零 window.alert / confirm / prompt）
 *   2. 运行状态、模板列表、侧栏抽屉、模型配置抽屉与运行信息弹层
 *   3. 持久化会话管理（新建/切换/删除+页内确认气泡）
 *   4. 对话消息流与 5 类结构化卡片渲染（选表澄清/可编辑草稿/确认回执/精准查账/查账澄清）
 *   5. 底部统一输入栏（Enter 发送 / Shift+Enter 换行 / isComposing 兼容中文输入法）
 *   6. 完整保留的管理视图：台账与续记（中文筛选/导出/旧表导入）、模板中心
 *   7. 统一单据详情与修订历史弹窗
 */
(() => {
  "use strict";

  // ==================== 【块 1】全局状态与通用工具 ====================
  const state = {
    status: null,
    templates: [],
    sessions: [],
    currentSessionId: null,
    currentSession: null,
    currentMessages: [],
    activeDraftLabel: null,
    pendingDeleteSessionId: null,
    scannedTemplate: null,
    legacyPreview: null,
    currentView: "chat",
    isSending: false,
    isComposing: false,
  };

  const SOURCE_LABELS = {
    agent_entry: { text: "智能填表", cls: "badge-agent" },
    legacy_import: { text: "旧表导入", cls: "badge-legacy" },
    manual_revision: { text: "人工修订", cls: "badge-revision" },
  };
  const LEGACY_STATUS_LABELS = {
    new_row: { text: "新增行", cls: "badge-new" },
    existing_match: { text: "已存在（跳过）", cls: "badge-skip" },
    matched_unchanged: { text: "已存在（跳过）", cls: "badge-skip" },
    conflict_row: { text: "存在差异（待裁决）", cls: "badge-conflict" },
    uncertain_row: { text: "待核实", cls: "badge-revision" },
  };

  function escapeHtml(val) {
    return String(val ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function formatMoney(val) {
    if (val === null || val === undefined || val === "") return "暂无（缺价未计零）";
    const num = Number(val);
    if (!Number.isFinite(num)) return String(val);
    return Number.isInteger(num) ? `${num.toLocaleString("en-US")} 元` : `${num.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })} 元`;
  }

  function formatShortTime(iso) {
    if (!iso) return "";
    return String(iso).slice(5, 16).replace("T", " ");
  }

  function showToast(message, type = "info", durationMs = 3000) {
    const container = document.getElementById("toast-container");
    if (!container) return;
    const text = String(message || "");
    Array.from(container.querySelectorAll(".toast")).forEach((el) => {
      if (el.dataset.msg === text) el.remove();
    });
    while (container.children.length >= 2) container.firstElementChild.remove();

    const toast = document.createElement("div");
    toast.className = `toast toast-${type}`;
    toast.dataset.msg = text;
    toast.setAttribute("role", type === "error" ? "alert" : "status");
    const msgEl = document.createElement("span");
    msgEl.className = "toast-msg";
    msgEl.textContent = text;
    const closeBtn = document.createElement("button");
    closeBtn.type = "button";
    closeBtn.className = "toast-close";
    closeBtn.setAttribute("aria-label", "关闭提示");
    closeBtn.textContent = "×";
    closeBtn.onclick = () => toast.remove();
    toast.append(msgEl, closeBtn);
    container.appendChild(toast);
    if (durationMs > 0) {
      window.setTimeout(() => { if (toast.isConnected) toast.remove(); }, type === "error" ? 4500 : durationMs);
    }
  }

  function setFeedbackBanner(bannerId, message, type = "info") {
    const el = document.getElementById(bannerId);
    if (!el) return;
    if (!message) {
      el.className = "feedback-banner hidden";
      el.innerHTML = "";
      return;
    }
    el.className = `feedback-banner feedback-banner-${type}`;
    const span = document.createElement("span");
    span.textContent = String(message);
    const closeBtn = document.createElement("button");
    closeBtn.type = "button";
    closeBtn.className = "banner-close-btn";
    closeBtn.textContent = "×";
    closeBtn.onclick = () => setFeedbackBanner(bannerId, "");
    el.innerHTML = "";
    el.append(span, closeBtn);
  }

  async function apiFetch(url, options = {}) {
    const resp = await fetch(url, options);
    const ct = resp.headers.get("content-type") || "";
    if (!resp.ok) {
      let detail = `请求失败 (${resp.status})`;
      if (ct.includes("application/json")) {
        const err = await resp.json();
        detail = err.detail || JSON.stringify(err);
      }
      throw new Error(detail);
    }
    return ct.includes("application/json") ? await resp.json() : resp;
  }

  function extractFilename(resp, fallback) {
    const disp = resp.headers.get("content-disposition") || "";
    const utfM = disp.match(/filename\*=UTF-8''([^;]+)/i);
    if (utfM && utfM[1]) {
      try { return decodeURIComponent(utfM[1]); } catch { return fallback; }
    }
    const plainM = disp.match(/filename="([^"]+)"/i);
    return plainM && plainM[1] ? plainM[1] : fallback;
  }

  async function triggerBlobDownload(url, options, fallbackName, toastLabel) {
    const resp = await apiFetch(url, options);
    const filename = extractFilename(resp, fallbackName);
    const blob = await resp.blob();
    const objUrl = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = objUrl;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    window.setTimeout(() => URL.revokeObjectURL(objUrl), 2000);
    showToast(`${toastLabel}：${filename}`, "success");
  }

  function buildFieldLabelMap(templateId) {
    const tpl = state.templates.find((t) => t.template_id === templateId);
    const map = {};
    if (!tpl || !tpl.spec) return map;
    for (const hf of tpl.spec.header_fields || []) if (hf.field_key) map[hf.field_key] = hf.label || hf.field_key;
    for (const col of tpl.spec.detail_table?.columns || []) if (col.field_key) map[col.field_key] = col.label || col.field_key;
    return map;
  }

  function toFloatOrNull(val) {
    if (val === null || val === undefined || typeof val === "boolean") return null;
    if (typeof val === "number") return Number.isFinite(val) ? val : null;
    const t = String(val).replace(/,/g, "").replace(/元/g, "").trim();
    if (!t) return null;
    const n = Number(t);
    return Number.isFinite(n) ? n : null;
  }

  // ==================== 【块 2】状态栏、模板列表与视图切换 ====================
  async function refreshStatus() {
    const data = await apiFetch("/api/status");
    state.status = data;
    const isLlm = data.mode === "llm";
    document.getElementById("mode-badge").className = "status-pill " + (isLlm ? "status-pill-llm" : "status-pill-offline");
    document.getElementById("mode-badge-text").textContent = isLlm ? `兼容模型 · ${data.llm_model}` : "离线规则模式";
    document.getElementById("sidebar-mode-dot").className = "status-dot " + (isLlm ? "dot-llm" : "dot-offline");
    document.getElementById("sidebar-mode-label").textContent = isLlm ? `模型已启用 · ${data.llm_model}` : "本地离线 · 模型配置";
    document.getElementById("info-mode").textContent = isLlm ? `兼容模型模式（${data.llm_model}）` : "本地离线模式 · 数据不出本机";
    document.getElementById("info-timezone").textContent = data.timezone || "-";
    document.getElementById("info-data-dir").textContent = data.data_dir || "-";
    document.getElementById("info-sync-seq").textContent = String(data.cache_epoch ?? "-");
    document.getElementById("llm-enabled-chk").checked = Boolean(data.llm_enabled);
    document.getElementById("llm-base-url").value = data.llm_base_url || "";
    document.getElementById("llm-model").value = data.llm_model || "";
    // 绝不回显明文密钥
    document.getElementById("llm-api-key").value = "";
  }

  function refreshQueryCustomFieldOptions() {
    const sel = document.getElementById("query-custom-key");
    if (!sel) return;
    const prev = sel.value;
    const tpl = state.templates.find((t) => t.template_id === document.getElementById("query-template-select").value);
    sel.innerHTML = "";
    const allOpt = document.createElement("option");
    allOpt.value = "";
    allOpt.textContent = "全部字段";
    sel.appendChild(allOpt);
    if (tpl && tpl.spec) {
      const hfs = tpl.spec.header_fields || [];
      if (hfs.length) {
        const g = document.createElement("optgroup");
        g.label = "表头字段";
        hfs.forEach((hf) => { const o = document.createElement("option"); o.value = hf.field_key; o.textContent = hf.label; g.appendChild(o); });
        sel.appendChild(g);
      }
      const cols = tpl.spec.detail_table?.columns || [];
      if (cols.length) {
        const g = document.createElement("optgroup");
        g.label = "明细字段";
        cols.forEach((c) => { const o = document.createElement("option"); o.value = c.field_key; o.textContent = c.label; g.appendChild(o); });
        sel.appendChild(g);
      }
    }
    if (prev && Array.from(sel.options).some((o) => o.value === prev)) sel.value = prev;
  }

  async function refreshTemplates() {
    const data = await apiFetch("/api/templates");
    state.templates = data.templates || [];
    for (const sid of ["query-template-select", "legacy-template-select"]) {
      const sel = document.getElementById(sid);
      const prev = sel.value;
      sel.innerHTML = "";
      if (!state.templates.length) {
        const o = document.createElement("option");
        o.value = "";
        o.textContent = "暂无已配置模板";
        sel.appendChild(o);
      } else {
        state.templates.forEach((t) => {
          const o = document.createElement("option");
          o.value = t.template_id;
          o.textContent = `${t.name}（v${t.version_no || 1} · ${t.file_type === "docx" ? "Word" : "Excel"}）`;
          sel.appendChild(o);
        });
        if (prev && state.templates.some((x) => x.template_id === prev)) sel.value = prev;
      }
    }
    refreshQueryCustomFieldOptions();
  }

  function closeMobileSidebar() {
    document.querySelector(".app-shell").classList.remove("mobile-sidebar-open");
    document.getElementById("sidebar-backdrop").classList.add("hidden");
  }

  function switchView(viewName) {
    const target = ["chat", "ledger", "templates"].includes(viewName) ? viewName : "chat";
    state.currentView = target;
    document.querySelectorAll(".view-panel").forEach((p) => p.classList.toggle("active", p.id === `view-${target}`));
    document.querySelectorAll(".sidebar-nav-btn").forEach((b) => b.classList.toggle("active", b.dataset.view === target));
    const titleMap = { chat: "智能填表与查账对话", ledger: "台账查询与旧表续记", templates: "模板中心" };
    document.getElementById("topbar-view-title").textContent = titleMap[target];
    document.getElementById("back-to-chat-btn").classList.toggle("hidden", target === "chat");
    closeMobileSidebar();
  }

  function closeOverlays() {
    document.getElementById("runtime-info-popover").classList.add("hidden");
    document.getElementById("toggle-runtime-info-btn").setAttribute("aria-expanded", "false");
    document.getElementById("llm-drawer").classList.add("hidden");
    document.getElementById("llm-drawer-backdrop").classList.add("hidden");
    document.getElementById("record-detail-modal").classList.add("hidden");
    document.getElementById("detail-modal-backdrop").classList.add("hidden");
    closeMobileSidebar();
  }

  // ==================== 【块 3】持久化会话侧栏 ====================
  async function refreshSessions() {
    const data = await apiFetch("/api/chat/sessions");
    state.sessions = data.sessions || [];
    renderSessionList();
  }

  function renderSessionList() {
    const box = document.getElementById("session-list");
    box.innerHTML = "";
    if (!state.sessions.length) {
      box.innerHTML = `<div class="muted" style="padding:8px 6px;">暂无历史对话</div>`;
      return;
    }
    state.sessions.forEach((s) => {
      const wrap = document.createElement("div");
      const item = document.createElement("div");
      item.className = "session-item" + (s.session_id === state.currentSessionId ? " active" : "");
      item.setAttribute("role", "listitem");

      const hasDraft = s.active_draft_status === "clarifying" || s.active_draft_status === "editing";
      const main = document.createElement("div");
      main.className = "session-main";
      main.innerHTML = `
        <div class="session-title-row">
          ${hasDraft ? '<span class="draft-dot" title="有未确认草稿"></span>' : ""}
          <span class="session-title">${escapeHtml(s.title || "新对话")}</span>
        </div>
        <div class="session-time">${escapeHtml(formatShortTime(s.updated_at))}</div>
      `;
      main.onclick = async () => {
        state.pendingDeleteSessionId = null;
        await openSession(s.session_id);
        switchView("chat");
      };

      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "session-del-btn";
      delBtn.title = "删除对话（不删台账）";
      delBtn.setAttribute("aria-label", `删除对话 ${s.title}`);
      delBtn.textContent = "×";
      delBtn.onclick = (ev) => {
        ev.stopPropagation();
        state.pendingDeleteSessionId = state.pendingDeleteSessionId === s.session_id ? null : s.session_id;
        renderSessionList();
      };

      item.append(main, delBtn);
      wrap.appendChild(item);

      // 页内确认气泡（绝不使用 window.confirm）
      if (state.pendingDeleteSessionId === s.session_id) {
        const confirmBox = document.createElement("div");
        confirmBox.className = "session-confirm-box";
        confirmBox.innerHTML = `<div>仅删除该对话记录，<strong>不会删除已入账台账与文件</strong>。确认删除？</div>`;
        const acts = document.createElement("div");
        acts.className = "session-confirm-actions";
        const cancelBtn = document.createElement("button");
        cancelBtn.type = "button";
        cancelBtn.className = "btn btn-ghost btn-sm";
        cancelBtn.textContent = "取消";
        cancelBtn.onclick = (e) => { e.stopPropagation(); state.pendingDeleteSessionId = null; renderSessionList(); };
        const okBtn = document.createElement("button");
        okBtn.type = "button";
        okBtn.className = "btn btn-danger-sm";
        okBtn.textContent = "确认删除";
        okBtn.onclick = async (e) => { e.stopPropagation(); await deleteSession(s.session_id); };
        acts.append(cancelBtn, okBtn);
        confirmBox.appendChild(acts);
        wrap.appendChild(confirmBox);
      }

      box.appendChild(wrap);
    });
  }

  async function createNewSession() {
    const res = await apiFetch("/api/chat/sessions", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ title: "新对话" }),
    });
    const sess = res.session;
    state.currentSessionId = sess.session_id;
    state.currentSession = sess;
    state.currentMessages = [];
    state.activeDraftLabel = null;
    await refreshSessions();
    renderChatArea();
    switchView("chat");
    document.getElementById("chat-input").focus();
    return sess;
  }

  async function openSession(sessionId) {
    const data = await apiFetch(`/api/chat/sessions/${encodeURIComponent(sessionId)}`);
    state.currentSessionId = sessionId;
    state.currentSession = data.session;
    state.currentMessages = data.messages || [];
    state.activeDraftLabel = data.active_draft_label || null;
    renderSessionList();
    renderChatArea();
  }

  async function deleteSession(sessionId) {
    try {
      await apiFetch(`/api/chat/sessions/${encodeURIComponent(sessionId)}`, { method: "DELETE" });
      state.pendingDeleteSessionId = null;
      showToast("已删除对话记录（已入账台账完整保留）", "info");
      if (state.currentSessionId === sessionId) {
        state.currentSessionId = null;
        state.currentSession = null;
        state.currentMessages = [];
        state.activeDraftLabel = null;
      }
      await refreshSessions();
      if (!state.currentSessionId && state.sessions.length) {
        await openSession(state.sessions[0].session_id);
      } else {
        renderChatArea();
      }
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  // ==================== 【块 4】对话消息流与 5 类结构化卡片 ====================
  function scrollChatBottom() {
    const sc = document.getElementById("chat-scroll-area");
    if (sc) sc.scrollTop = sc.scrollHeight;
  }

  function updateActiveDraftBar() {
    const bar = document.getElementById("active-draft-bar");
    const txt = document.getElementById("active-draft-bar-text");
    const s = state.currentSession;
    const active = s && (s.active_draft_status === "clarifying" || s.active_draft_status === "editing") && s.active_draft;
    if (active) {
      bar.classList.remove("hidden");
      txt.textContent = `当前草稿未入账：${state.activeDraftLabel || "待确认表单"} · 直接输入可补全草稿，也可随时提问查账（不会覆盖草稿）`;
    } else {
      bar.classList.add("hidden");
    }
  }

  function renderChatArea() {
    updateActiveDraftBar();
    const welcome = document.getElementById("chat-welcome");
    const list = document.getElementById("chat-messages");
    if (!state.currentMessages.length) {
      welcome.classList.remove("hidden");
      list.classList.add("hidden");
      list.innerHTML = "";
      return;
    }
    welcome.classList.add("hidden");
    list.classList.remove("hidden");
    list.innerHTML = "";

    state.currentMessages.forEach((msg) => {
      const row = document.createElement("div");
      row.className = "msg-row " + (msg.role === "user" ? "msg-row-user" : "msg-row-assistant");
      if (msg.role === "user") {
        const bubble = document.createElement("div");
        bubble.className = "msg-bubble-user";
        bubble.textContent = msg.text_content || "";
        row.appendChild(bubble);
      } else {
        if (msg.text_content) {
          const txt = document.createElement("div");
          txt.className = "msg-text-assistant";
          txt.textContent = msg.text_content;
          row.appendChild(txt);
        }
        if (msg.card_type === "template_clarify") row.appendChild(renderTemplateClarifyCard(msg));
        else if (msg.card_type === "draft") row.appendChild(renderDraftCard(msg));
        else if (msg.card_type === "commit_receipt") row.appendChild(renderCommitReceiptCard(msg));
        else if (msg.card_type === "query_result") row.appendChild(renderQueryResultCard(msg));
        else if (msg.card_type === "query_clarify") row.appendChild(renderQueryClarifyCard(msg));
        else if (msg.card_type === "error") row.appendChild(renderErrorCard(msg));
      }
      list.appendChild(row);
    });
    scrollChatBottom();
  }

  function renderErrorCard(msg) {
    const card = document.createElement("div");
    card.className = "chat-card chat-card-error";
    card.textContent = msg.text_content || "请求被拦截或执行失败。";
    return card;
  }

  function renderTemplateClarifyCard(msg) {
    const pl = msg.payload || {};
    const card = document.createElement("div");
    card.className = "chat-card chat-card-clarify";
    const isNoMatch = pl.action === "no_match";
    card.innerHTML = `
      <div class="card-title-row">
        <div class="card-title-left">
          <span class="card-title-text">${isNoMatch ? "未找到匹配模板" : "请确认本次使用的模板"}</span>
          <span class="chip chip-info">${isNoMatch ? "需选表或新建" : "选表澄清"}</span>
        </div>
      </div>
      <div style="font-size:13px;color:#0c4a6e;">${escapeHtml(pl.reason || "请选择目标模板：")}</div>
    `;
    const opts = document.createElement("div");
    opts.className = "option-pills";
    (pl.candidates || []).forEach((c) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "opt-btn";
      btn.textContent = c.name;
      btn.onclick = () => sendChatMessage({
        text: "",
        selected_template_id: c.template_id,
        clarify_action: "select_template",
        clarify_payload: { display_label: c.name },
      });
      opts.appendChild(btn);
    });
    const newTplBtn = document.createElement("button");
    newTplBtn.type = "button";
    newTplBtn.className = "btn btn-secondary btn-sm";
    newTplBtn.textContent = "去模板中心新建";
    newTplBtn.onclick = () => switchView("templates");
    opts.appendChild(newTplBtn);
    card.appendChild(opts);
    return card;
  }

  function renderQueryClarifyCard(msg) {
    const pl = msg.payload || {};
    const card = document.createElement("div");
    card.className = "chat-card chat-card-clarify";
    card.innerHTML = `
      <div class="card-title-row">
        <div class="card-title-left">
          <span class="card-title-text">查账范围待确认</span>
          <span class="chip chip-info">避免误统计</span>
        </div>
      </div>
      <div style="font-size:13px;color:#0c4a6e;">${escapeHtml(pl.question || msg.text_content || "请选择具体筛选条件：")}</div>
    `;
    const opts = document.createElement("div");
    opts.className = "option-pills";
    (pl.options || []).forEach((opt) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "opt-btn";
      btn.textContent = opt.label;
      btn.onclick = () => sendChatMessage({
        text: "",
        clarify_action: opt.clarify_action,
        clarify_payload: { ...(opt.clarify_payload || {}), display_label: opt.label },
      });
      opts.appendChild(btn);
    });
    card.appendChild(opts);
    return card;
  }

  function recomputeCardTotalsLocal(draft, spec) {
    const roleCol = {};
    for (const c of spec.detail_table?.columns || []) {
      if (c.semantic_role && c.semantic_role !== "none" && !roleCol[c.semantic_role]) roleCol[c.semantic_role] = c.field_key;
    }
    const amtKey = roleCol.amount || "";
    const qtyKey = roleCol.quantity || "";
    const priceKey = roleCol.unit_price || "";
    const unitKey = roleCol.unit || "";
    const lockedSet = new Set(draft.manually_edited_item_cells || []);
    const hasPriceCfg = Boolean(priceKey || amtKey);

    let total = 0;
    let hasAmt = false;
    let missingCnt = 0;
    const unitMap = {};

    (draft.items || []).forEach((row, idx) => {
      const qty = qtyKey ? toFloatOrNull(row[qtyKey]) : null;
      const price = priceKey ? toFloatOrNull(row[priceKey]) : null;
      const explicit = amtKey ? toFloatOrNull(row[amtKey]) : null;
      const amtLocked = Boolean(amtKey && lockedSet.has(`${idx}.${amtKey}`));

      let amt = null;
      if (amtLocked) amt = explicit;
      else if (qty !== null && price !== null) { amt = Math.round(qty * price * 10000) / 10000; if (amtKey) row[amtKey] = amt; }
      else amt = explicit;

      if (hasPriceCfg && amt === null) missingCnt += 1;
      else if (amt !== null) { total += amt; hasAmt = true; }

      if (qty !== null && qtyKey) {
        const qColObj = (spec.detail_table?.columns || []).find((c) => c.field_key === qtyKey);
        if (unitKey || (qColObj && qColObj.unit)) {
          const uk = unitKey ? (String(row[unitKey] || "").trim() || (qColObj?.unit || "未标单位")) : (qColObj?.unit || "未标单位");
          unitMap[uk] = Math.round(((unitMap[uk] || 0) + qty) * 10000) / 10000;
        }
      }
    });

    return {
      total: hasAmt ? Math.round(total * 10000) / 10000 : null,
      missingCnt,
      units: Object.entries(unitMap).map(([unit, total_quantity]) => ({ unit, total_quantity })),
    };
  }

  function renderDraftCard(msg) {
    const pl = msg.payload || {};
    const spec = pl.spec || { header_fields: [], detail_table: { columns: [] } };
    const draft = pl.draft || { header: {}, items: [], manually_edited_header_keys: [], manually_edited_item_cells: [] };
    const locked = Boolean(pl.locked);

    const card = document.createElement("div");
    card.className = "chat-card chat-card-draft" + (locked ? " locked" : "");
    card.dataset.draftMsgId = msg.message_id;

    // 标题栏
    const titleRow = document.createElement("div");
    titleRow.className = "card-title-row";
    const lockLabel = pl.committed_record_id
      ? `已确认入账 · 不可重复提交`
      : (pl.lock_reason === "superseded" ? "已更新至下方新草稿" : (pl.lock_reason === "switched" ? "已切换模板" : (pl.lock_reason === "cancelled" ? "已放弃" : "只读")));
    titleRow.innerHTML = `
      <div class="card-title-left">
        <span class="card-title-text">${escapeHtml(pl.template_name || "待确认草稿")}</span>
        <span class="chip">v${escapeHtml(pl.version_no || 1)} · ${pl.file_type === "docx" ? "Word" : "Excel"}</span>
        ${locked ? `<span class="chip chip-lock">${escapeHtml(lockLabel)}</span>` : `<span class="chip chip-warn">待人工确认</span>`}
      </div>
      <span class="chip">${escapeHtml(pl.extractor_mode === "llm" ? "兼容模型提取" : "离线规则提取")}</span>
    `;
    card.appendChild(titleRow);

    if (!locked) {
      // 模板切换栏
      const swRow = document.createElement("div");
      swRow.className = "draft-switch-row";
      const swLbl = document.createElement("span");
      swLbl.className = "muted";
      swLbl.textContent = "模板不合适？切换后保留原句重提：";
      const swSel = document.createElement("select");
      state.templates.forEach((t) => {
        const o = document.createElement("option");
        o.value = t.template_id;
        o.textContent = t.name;
        if (t.template_id === pl.template_id) o.selected = true;
        swSel.appendChild(o);
      });
      const swBtn = document.createElement("button");
      swBtn.type = "button";
      swBtn.className = "btn btn-secondary btn-sm";
      swBtn.textContent = "切换模板";
      swBtn.onclick = async () => {
        if (swSel.value === pl.template_id) return showToast("当前已是该模板", "info");
        try {
          const res = await apiFetch(`/api/chat/sessions/${encodeURIComponent(state.currentSessionId)}/draft/switch-template`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ target_template_id: swSel.value, source_text: pl.source_text || "" }),
          });
          applySessionDetail(res);
          showToast("已切换模板并保留原句重新提取", "success");
        } catch (err) {
          showToast(err.message, "error");
        }
      };
      swRow.append(swLbl, swSel, swBtn);
      card.appendChild(swRow);
    }

    // 预警提示区容器（原地更新，避免改一格重绘整张卡片导致 Tab 失焦）
    const warnContainer = document.createElement("div");
    card.appendChild(warnContainer);

    const renderWarningsInPlace = () => {
      warnContainer.innerHTML = "";
      if (pl.mixed_unit_warning) {
        const w = document.createElement("div");
        w.className = "conflict-box";
        w.innerHTML = `<strong>混合单位误加公式预警：</strong>${escapeHtml(pl.mixed_unit_warning)}`;
        warnContainer.appendChild(w);
      }
      if (pl.unmapped_hints && pl.unmapped_hints.length) {
        const u = document.createElement("div");
        u.className = "alert-box";
        u.innerHTML = "<strong>未映射字段提示：</strong><ul>" + pl.unmapped_hints.map((h) => `<li>${escapeHtml(h)}</li>`).join("") + "</ul>";
        warnContainer.appendChild(u);
      }
      if (pl.follow_up_questions && pl.follow_up_questions.length && !locked && !pl.locked) {
        const q = document.createElement("div");
        q.className = "question-box";
        q.innerHTML = "<strong>待补全确认：</strong><ul>" + pl.follow_up_questions.map((it) => `<li>${escapeHtml(it.question)}</li>`).join("") + "</ul>";
        warnContainer.appendChild(q);
      }
      if (pl.conflicts && pl.conflicts.length) {
        const c = document.createElement("div");
        c.className = "conflict-box";
        c.innerHTML = "<strong>手改锁保护提示：</strong><ul>" + pl.conflicts.map((it) => `<li>${escapeHtml(it.message)}</li>`).join("") + "</ul>";
        warnContainer.appendChild(c);
      }
    };
    renderWarningsInPlace();

    // 汇总条引用（供原地刷新金额/缺价行数/分单位数量）
    const sumBar = document.createElement("div");
    sumBar.className = "summary-bar";

    const renderSummaryInPlace = () => {
      const localTotals = recomputeCardTotalsLocal(draft, spec);
      const unitsTxt = (localTotals.units || []).map((u) => `${u.total_quantity} ${u.unit}`).join("、");
      sumBar.innerHTML = `
        <span>参考总金额：<strong class="num-text">${escapeHtml(localTotals.total !== null ? formatMoney(localTotals.total) : "暂无（缺价不计零）")}</strong></span>
        <span>缺价行数：<strong class="num-text">${escapeHtml(localTotals.missingCnt)}</strong></span>
        ${unitsTxt ? `<span>分单位数量：<strong class="num-text">${escapeHtml(unitsTxt)}</strong></span>` : ""}
      `;
    };

    // 串行化保存 Promise，确保用户在修改后立即点击确认入账时先等保存落盘，避免竞态
    let inFlightSave = Promise.resolve();
    let isSubmitting = false;

    const persistDraft = async (rerenderCard = false) => {
      if (locked || pl.locked || isSubmitting) return;
      // 先立刻原地刷新前端试算汇总，保证 Tab 切换与视觉反馈零延迟
      if (!rerenderCard) renderSummaryInPlace();
      const saveTask = async () => {
        try {
          const res = await apiFetch(`/api/chat/sessions/${encodeURIComponent(state.currentSessionId)}/draft`, {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ draft }),
          });
          // 若请求返回时卡片已提交锁定或正在提交，不回写旧状态以免覆盖锁定态
          if (pl.locked || isSubmitting) return;
          pl.draft = res.draft;
          pl.computed_total_amount = res.computed_total_amount;
          pl.missing_price_count = res.missing_price_count;
          pl.unit_aggregates = res.unit_aggregates;
          pl.follow_up_questions = res.follow_up_questions;
          pl.mixed_unit_warning = res.mixed_unit_warning;
          if (state.currentSession) {
            state.currentSession.active_draft = { ...res.draft, _draft_message_id: msg.message_id, _source_text: pl.source_text || "" };
            state.currentSession.active_draft_status = res.active_draft_status;
          }
          if (rerenderCard) {
            renderChatArea();
          } else {
            // 原地刷新预警与汇总，严格保留输入框 DOM 与 Tab 焦点不滚底
            renderWarningsInPlace();
            renderSummaryInPlace();
          }
        } catch (err) {
          if (!pl.locked) showToast("保存手改失败：" + err.message, "error");
        }
      };
      inFlightSave = inFlightSave.then(saveTask);
      await inFlightSave;
    };

    // 表头可编辑区
    const hdrGrid = document.createElement("div");
    hdrGrid.className = "header-editor-grid";
    hdrGrid.style.marginTop = "10px";

    (spec.header_fields || []).forEach((hf) => {
      const lbl = document.createElement("label");
      lbl.className = "field-label";
      const isLockedCell = (draft.manually_edited_header_keys || []).includes(hf.field_key);
      const val = String(draft.header[hf.field_key] ?? "");
      lbl.innerHTML = `<span>${escapeHtml(hf.label)}${hf.required ? " *" : ""}</span>${isLockedCell ? '<span class="lock-chip">已手改</span>' : ""}`;
      const inp = document.createElement("input");
      inp.type = "text";
      inp.value = val;
      inp.disabled = locked;
      inp.placeholder = hf.required ? `请填写${hf.label}` : "选填";
      inp.setAttribute("aria-label", hf.label);
      if (isLockedCell) inp.classList.add("cell-locked");
      if (val.startsWith("MISSING_YEAR:")) inp.style.borderColor = "#f59e0b";
      inp.onchange = async () => {
        draft.header[hf.field_key] = inp.value;
        draft.manually_edited_header_keys = Array.from(new Set([...(draft.manually_edited_header_keys || []), hf.field_key]));
        // 原地更新手改锁外观，绝不销毁输入框
        inp.classList.add("cell-locked");
        if (!lbl.querySelector(".lock-chip")) {
          const chip = document.createElement("span");
          chip.className = "lock-chip";
          chip.textContent = "已手改";
          lbl.insertBefore(chip, inp);
        }
        if (!String(inp.value).startsWith("MISSING_YEAR:")) inp.style.borderColor = "";
        await persistDraft(false);
      };
      lbl.appendChild(inp);
      hdrGrid.appendChild(lbl);
    });
    card.appendChild(hdrGrid);

    // 明细可编辑表格
    const secBar = document.createElement("div");
    secBar.className = "section-bar";
    const rowCount = (draft.items || []).length;
    const maxRows = pl.max_rows;
    secBar.innerHTML = `<h3>明细内容（<span class="num-text">${rowCount}</span> / <span class="num-text">${maxRows ?? "不限"}</span> 行）${maxRows && rowCount > maxRows ? '<span class="chip chip-warn" style="margin-left:6px;background:#fef2f2;color:#b91c1c;border-color:#fca5a5;">已超容量</span>' : ""}</h3>`;
    if (!locked) {
      const addBtn = document.createElement("button");
      addBtn.type = "button";
      addBtn.className = "btn btn-secondary btn-sm";
      addBtn.textContent = "+ 新增一行";
      addBtn.onclick = async () => {
        draft.items = draft.items || [];
        draft.items.push({});
        await persistDraft(true);
      };
      secBar.appendChild(addBtn);
    }
    card.appendChild(secBar);

    const cols = spec.detail_table?.columns || [];
    const tblWrap = document.createElement("div");
    tblWrap.className = "table-wrap";
    tblWrap.style.marginTop = "4px";
    const tbl = document.createElement("table");
    tbl.className = "draft-items-table";
    const thead = document.createElement("thead");
    const htr = document.createElement("tr");
    cols.forEach((c) => {
      const th = document.createElement("th");
      th.textContent = c.label;
      if (["number", "integer"].includes(c.field_type) || ["quantity", "unit_price", "amount"].includes(c.semantic_role)) th.classList.add("num-cell");
      htr.appendChild(th);
    });
    if (!locked) { const opTh = document.createElement("th"); opTh.textContent = "操作"; htr.appendChild(opTh); }
    thead.appendChild(htr);
    tbl.appendChild(thead);

    const tbody = document.createElement("tbody");
    // 记录金额格引用以便修改数量/单价时原地刷新未锁定金额格显示
    const rowAmtInputs = {};
    (draft.items || []).forEach((rowObj, rIdx) => {
      const tr = document.createElement("tr");
      cols.forEach((c) => {
        const td = document.createElement("td");
        const cid = `${rIdx}.${c.field_key}`;
        const cellLocked = (draft.manually_edited_item_cells || []).includes(cid);
        const inp = document.createElement("input");
        inp.type = "text";
        inp.disabled = locked;
        inp.value = rowObj[c.field_key] ?? "";
        inp.setAttribute("aria-label", `第 ${rIdx + 1} 行 ${c.label}`);
        if (["number", "integer"].includes(c.field_type) || ["quantity", "unit_price", "amount"].includes(c.semantic_role)) inp.classList.add("input-num");
        if (cellLocked) inp.classList.add("cell-locked");
        if (c.semantic_role === "amount") rowAmtInputs[rIdx] = { inp, fieldKey: c.field_key };
        inp.onchange = async () => {
          rowObj[c.field_key] = inp.value === "" ? null : inp.value;
          draft.manually_edited_item_cells = Array.from(new Set([...(draft.manually_edited_item_cells || []), cid]));
          inp.classList.add("cell-locked");
          // 原地重算并同步未锁定的金额单元格显示（不重建 DOM、不丢 Tab 焦点）
          renderSummaryInPlace();
          const amtInfo = rowAmtInputs[rIdx];
          if (amtInfo && document.activeElement !== amtInfo.inp && !draft.manually_edited_item_cells.includes(`${rIdx}.${amtInfo.fieldKey}`)) {
            amtInfo.inp.value = rowObj[amtInfo.fieldKey] ?? "";
          }
          await persistDraft(false);
        };
        td.appendChild(inp);
        tr.appendChild(td);
      });
      if (!locked) {
        const delTd = document.createElement("td");
        const delBtn = document.createElement("button");
        delBtn.type = "button";
        delBtn.className = "btn btn-ghost btn-sm";
        delBtn.textContent = "删";
        delBtn.onclick = async () => {
          draft.items.splice(rIdx, 1);
          draft.manually_edited_item_cells = (draft.manually_edited_item_cells || [])
            .map((cid) => {
              const dot = cid.indexOf(".");
              if (dot <= 0) return null;
              const rn = parseInt(cid.slice(0, dot), 10);
              if (rn === rIdx) return null;
              return rn > rIdx ? `${rn - 1}${cid.slice(dot)}` : cid;
            })
            .filter(Boolean);
          await persistDraft(true);
        };
        delTd.appendChild(delBtn);
        tr.appendChild(delTd);
      }
      tbody.appendChild(tr);
    });
    tbl.appendChild(tbody);
    tblWrap.appendChild(tbl);
    card.appendChild(tblWrap);

    // 渲染初始汇总条
    renderSummaryInPlace();
    card.appendChild(sumBar);

    // 操作按钮区
    const acts = document.createElement("div");
    acts.className = "actions";
    if (!locked) {
      const commitBtn = document.createElement("button");
      commitBtn.type = "button";
      commitBtn.className = "btn btn-primary";
      commitBtn.textContent = "确认入账并出表";
      commitBtn.onclick = async () => {
        if (isSubmitting) return;
        // 先等待可能正在进行的单格失焦保存请求落盘，消除手改与点击提交竞态
        await inFlightSave;
        isSubmitting = true;
        commitBtn.disabled = true;
        commitBtn.textContent = "正在核验并出表...";
        try {
          const res = await apiFetch(`/api/chat/sessions/${encodeURIComponent(state.currentSessionId)}/draft/commit`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              draft,
              draft_message_id: msg.message_id,
              idempotency_key: pl.idempotency_key,
              extractor_mode: state.status?.mode === "llm" ? "llm" : "offline",
            }),
          });
          pl.locked = true;
          applySessionDetail(res.session);
          await refreshStatus();
          showToast(res.replayed ? "已防重放返回原单据" : "已正式确认入账并生成原格式文件", res.replayed ? "warning" : "success");
        } catch (err) {
          isSubmitting = false;
          showToast(err.message, "error", 5500);
          commitBtn.disabled = false;
          commitBtn.textContent = "确认入账并出表";
        }
      };

      const previewBtn = document.createElement("button");
      previewBtn.type = "button";
      previewBtn.className = "btn btn-secondary";
      previewBtn.textContent = "试填预览下载";
      previewBtn.onclick = async () => {
        try {
          const tpl = state.templates.find((t) => t.template_id === pl.template_id);
          if (!tpl) throw new Error("未找到关联模板原件路径");
          const pv = await apiFetch("/api/templates/preview-render", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ archived_path: tpl.orig_file_path, spec, header: draft.header, items: draft.items }),
          });
          await triggerBlobDownload(pv.download_url, {}, pv.preview_filename, "已下载试填预览副本");
        } catch (err) {
          showToast("试填预览失败：" + err.message, "error");
        }
      };

      acts.append(commitBtn, previewBtn);
    } else if (pl.committed_record_id) {
      const viewBtn = document.createElement("button");
      viewBtn.type = "button";
      viewBtn.className = "btn btn-secondary btn-sm";
      viewBtn.textContent = "查看已入账原单";
      viewBtn.onclick = () => loadRecordDetail(pl.committed_record_id);
      acts.appendChild(viewBtn);
    }
    card.appendChild(acts);
    return card;
  }

  function renderCommitReceiptCard(msg) {
    const pl = msg.payload || {};
    const card = document.createElement("div");
    card.className = "chat-card chat-card-receipt";
    card.innerHTML = `
      <div class="card-title-row">
        <div class="card-title-left">
          <span class="chip chip-ok">已入账</span>
          <span class="card-title-text">${escapeHtml(pl.template_name || "正式单据")}</span>
          ${pl.replayed ? '<span class="chip chip-warn">重复提交已防重放</span>' : ""}
        </div>
        <span class="num-text" style="font-size:12px;">流水号 #${escapeHtml(pl.seq_no ?? "-")}</span>
      </div>
      <div class="receipt-meta">
        <span>单据编号：<strong class="num-text">${escapeHtml(pl.record_id || "-")}</strong></span>
        <span>入账总额：<strong class="num-text">${escapeHtml(formatMoney(pl.computed_total_amount))}</strong></span>
        <span>缺价行数：<strong class="num-text">${escapeHtml(pl.missing_price_count ?? 0)}</strong></span>
      </div>
    `;
    const acts = document.createElement("div");
    acts.className = "actions";
    const dlBtn = document.createElement("a");
    dlBtn.className = "btn btn-success";
    dlBtn.href = pl.download_url || `/api/records/${encodeURIComponent(pl.record_id)}/download`;
    dlBtn.setAttribute("download", "");
    dlBtn.textContent = "下载原格式文件";
    dlBtn.onclick = () => showToast("已触发原格式文件下载", "info");

    const detBtn = document.createElement("button");
    detBtn.type = "button";
    detBtn.className = "btn btn-secondary";
    detBtn.textContent = "查看原单详情";
    detBtn.onclick = () => loadRecordDetail(pl.record_id);
    acts.append(dlBtn, detBtn);
    card.appendChild(acts);
    return card;
  }

  function renderQueryResultCard(msg) {
    const pl = msg.payload || {};
    const card = document.createElement("div");
    card.className = "chat-card chat-card-query";

    const chipsHtml = (pl.condition_chips || []).map((c) => `<span class="chip chip-info">${escapeHtml(c)}</span>`).join("");
    const wholeNotice =
      pl.distinct_whole_records_amount !== null &&
      pl.distinct_whole_records_amount !== undefined &&
      pl.matched_total_amount !== null &&
      Math.abs(Number(pl.distinct_whole_records_amount) - Number(pl.matched_total_amount)) > 0.0001
        ? `<div class="muted">口径核对：所属整单参考总额（含未命中明细）为 <strong class="num-text">${escapeHtml(formatMoney(pl.distinct_whole_records_amount))}</strong>，未混入本次统计。</div>`
        : "";

    card.innerHTML = `
      <div class="card-title-row">
        <div class="card-title-left">
          <span class="card-title-text">已确认台账查询结论</span>
          <span class="chip">只读权威口径</span>
        </div>
        <span class="muted num-text">${escapeHtml(pl.distinct_record_count ?? 0)} 单 · ${escapeHtml(pl.matched_item_count ?? 0)} 行明细</span>
      </div>
      <div class="query-headline">${escapeHtml(pl.headline || "暂无匹配记录")}</div>
      ${wholeNotice}
      <div class="chip-row">${chipsHtml}</div>
      ${pl.draft_warning ? `<div class="alert-box"><strong>未入账草稿提醒：</strong>${escapeHtml(pl.draft_warning)}</div>` : ""}
      ${pl.has_incompatible_versions ? `<div class="alert-box">${escapeHtml(pl.version_incompatibility_notice || "存在口径不兼容的多版本")}</div>` : ""}
    `;

    // 可追溯明细表
    const items = pl.matched_items || [];
    if (items.length) {
      const wrap = document.createElement("div");
      wrap.className = "table-wrap";
      let html = `<table><thead><tr><th>单号</th><th>日期</th><th>类别/品名</th><th class="num-cell">数量</th><th>单位</th><th class="num-cell">金额</th></tr></thead><tbody>`;
      items.forEach((it) => {
        const amtTxt = it.amount !== null && it.amount !== undefined ? formatMoney(it.amount) : (it.missing_price ? "缺价" : "-");
        html += `<tr><td class="num-text">#${escapeHtml(it.seq_no ?? "-")}</td><td class="num-text">${escapeHtml(it.record_date || "")}</td><td>${escapeHtml(it.material_or_item || "")}</td><td class="num-cell">${escapeHtml(it.quantity ?? "")}</td><td>${escapeHtml(it.unit || "")}</td><td class="num-cell">${escapeHtml(amtTxt)}</td></tr>`;
      });
      html += `</tbody></table>`;
      wrap.innerHTML = html;
      card.appendChild(wrap);
    }

    // 原单溯源与导出操作
    const acts = document.createElement("div");
    acts.className = "actions";
    (pl.matched_records || []).slice(0, 4).forEach((rec) => {
      const viewBtn = document.createElement("button");
      viewBtn.type = "button";
      viewBtn.className = "btn btn-secondary btn-sm";
      viewBtn.textContent = `查看原单 #${rec.seq_no}`;
      viewBtn.onclick = () => loadRecordDetail(rec.record_id);
      acts.appendChild(viewBtn);

      const dlA = document.createElement("a");
      dlA.className = "btn btn-ghost btn-sm";
      dlA.href = rec.download_url || `/api/records/${encodeURIComponent(rec.record_id)}/download`;
      dlA.setAttribute("download", "");
      dlA.textContent = `下载 #${rec.seq_no}`;
      acts.appendChild(dlA);
    });

    if (pl.export_query_spec && pl.distinct_record_count > 0) {
      const expBtn = document.createElement("button");
      expBtn.type = "button";
      expBtn.className = "btn btn-primary btn-sm";
      expBtn.textContent = "导出筛选报表 (.xlsx)";
      expBtn.onclick = async () => {
        try {
          await triggerBlobDownload(
            "/api/exports/filtered",
            { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(pl.export_query_spec) },
            "filtered_report.xlsx",
            "已导出筛选双 Sheet 报表"
          );
        } catch (err) {
          showToast(err.message, "error");
        }
      };
      acts.appendChild(expBtn);
    }

    if (pl.template_id) {
      const openLedgerBtn = document.createElement("button");
      openLedgerBtn.type = "button";
      openLedgerBtn.className = "btn btn-ghost btn-sm";
      openLedgerBtn.textContent = "在台账页展开";
      openLedgerBtn.onclick = () => {
        document.getElementById("query-template-select").value = pl.template_id;
        refreshQueryCustomFieldOptions();
        switchView("ledger");
        document.getElementById("query-run-btn").click();
      };
      acts.appendChild(openLedgerBtn);
    }

    if (acts.children.length) card.appendChild(acts);
    return card;
  }

  function applySessionDetail(detail) {
    if (!detail || !detail.session) return;
    state.currentSessionId = detail.session.session_id;
    state.currentSession = detail.session;
    state.currentMessages = detail.messages || [];
    state.activeDraftLabel = detail.active_draft_label || null;
    refreshSessions().catch(() => {});
    renderChatArea();
  }

  async function sendChatMessage(opts) {
    if (state.isSending) return;
    state.isSending = true;
    const sendBtn = document.getElementById("chat-send-btn");
    sendBtn.disabled = true;
    try {
      if (!state.currentSessionId) {
        await createNewSession();
      }
      const res = await apiFetch(`/api/chat/sessions/${encodeURIComponent(state.currentSessionId)}/message`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          text: opts.text ?? "",
          selected_template_id: opts.selected_template_id || null,
          clarify_action: opts.clarify_action || null,
          clarify_payload: opts.clarify_payload || {},
        }),
      });
      applySessionDetail(res);
    } catch (err) {
      showToast(err.message, "error", 5000);
    } finally {
      state.isSending = false;
      sendBtn.disabled = false;
    }
  }

  function autoResizeInput() {
    const ta = document.getElementById("chat-input");
    ta.style.height = "auto";
    const nextH = Math.min(ta.scrollHeight, 150);
    ta.style.height = nextH + "px";
    ta.style.overflowY = ta.scrollHeight > 150 ? "auto" : "hidden";
  }

  async function submitInputBox() {
    const ta = document.getElementById("chat-input");
    const text = ta.value.trim();
    if (!text) return;
    ta.value = "";
    autoResizeInput();
    await sendChatMessage({ text });
  }

  // ==================== 【块 5】统一单据详情与修订历史弹窗 ====================
  function formatSnapshotWithLabels(obj, labelMap) {
    if (!obj || typeof obj !== "object") return "无";
    const entries = Object.entries(obj);
    if (!entries.length) return "无";
    return entries.map(([k, v]) => `${labelMap[k] || k}：${typeof v === "object" && v !== null ? JSON.stringify(v) : String(v ?? "")}`).join("；");
  }

  async function loadRecordDetail(recordId) {
    try {
      const detail = await apiFetch(`/api/records/${encodeURIComponent(recordId)}`);
      const modal = document.getElementById("record-detail-modal");
      const backdrop = document.getElementById("detail-modal-backdrop");
      const labelMap = buildFieldLabelMap(detail.template_id);
      const hdrCards = Object.entries(detail.header || {})
        .map(([k, v]) => `<div class="detail-kv-item"><span class="detail-kv-label">${escapeHtml(labelMap[k] || k)}</span><span class="detail-kv-value">${escapeHtml(v ?? "")}</span></div>`)
        .join("");
      const itemRows = (detail.items || [])
        .map((it) => `<tr><td class="num-text">${escapeHtml(it.row_index + 1)}</td><td>${escapeHtml(it.material_or_item || "")}</td><td class="num-cell">${escapeHtml(it.quantity ?? "")}</td><td>${escapeHtml(it.unit ?? "")}</td><td class="num-cell">${escapeHtml(it.unit_price ?? "")}</td><td class="num-cell">${escapeHtml(it.amount ?? (it.missing_price ? "缺价" : ""))}</td></tr>`)
        .join("");
      const revRows = (detail.revisions || [])
        .map((rv) => `<li><div><span class="num-text">[${escapeHtml(rv.created_at)}]</span> <strong>${escapeHtml(rv.action)}</strong> · 原因：${escapeHtml(rv.reason)}</div><div class="muted">修订前：${escapeHtml(formatSnapshotWithLabels(rv.before, labelMap))}</div><div class="muted">修订后：${escapeHtml(formatSnapshotWithLabels(rv.after, labelMap))}</div></li>`)
        .join("") || "<li>无修订记录</li>";
      modal.innerHTML = `
        <div class="detail-head">
          <h3>单据详情：${escapeHtml(detail.record_id)}（${escapeHtml(detail.template_name)} v${escapeHtml(detail.version_no)}）</h3>
          <button type="button" id="close-detail-modal-btn" class="btn btn-ghost btn-sm">关闭 (Esc)</button>
        </div>
        <div class="detail-kv-grid">${hdrCards || '<div class="muted">无表头字段</div>'}</div>
        <div class="table-wrap" style="margin-top:0;">
          <table><thead><tr><th class="num-cell">行序</th><th>品名/科目</th><th class="num-cell">数量</th><th>单位</th><th class="num-cell">单价</th><th class="num-cell">金额</th></tr></thead><tbody>${itemRows}</tbody></table>
        </div>
        <h4 style="margin:12px 0 4px;font-size:13px;">修订与审计历史</h4>
        <ul class="rev-list">${revRows}</ul>
      `;
      modal.classList.remove("hidden");
      backdrop.classList.remove("hidden");
      document.getElementById("close-detail-modal-btn").onclick = closeOverlays;
    } catch (err) {
      showToast("加载单据详情失败：" + err.message, "error");
    }
  }

  // ==================== 【块 6】管理视图：台账与续记 + 模板中心 ====================
  function renderBindingRows(containerId, items, isHeader) {
    const box = document.getElementById(containerId);
    box.innerHTML = "";
    const hdr = document.createElement("div");
    hdr.className = "binding-row binding-header" + (isHeader ? " binding-row-header" : "");
    hdr.innerHTML = isHeader
      ? '<span>中文字段名</span><span>目标格/占位符</span><span>类型</span><span>语义角色</span><span class="chk-col">必填</span><span class="chk-col">操作</span>'
      : '<span>中文列名</span><span>列号</span><span>类型</span><span>语义角色</span><span class="chk-col">必填</span><span class="chk-col">公式列</span><span class="chk-col">操作</span>';
    box.appendChild(hdr);

    items.forEach((item, idx) => {
      const row = document.createElement("div");
      row.className = "binding-row" + (isHeader ? " binding-row-header" : "");
      const lblInput = document.createElement("input");
      lblInput.type = "text"; lblInput.value = item.label || "";
      lblInput.onchange = () => { item.label = lblInput.value; item.aliases = [lblInput.value]; };
      const refInput = document.createElement("input");
      refInput.type = "text"; refInput.value = isHeader ? (item.target_ref || "") : (item.column_ref || "");
      refInput.onchange = () => { if (isHeader) item.target_ref = refInput.value; else item.column_ref = refInput.value; };
      const typeSel = document.createElement("select");
      [["text", "文本"], ["number", "数值"], ["integer", "整数"], ["date", "日期"]].forEach(([v, t]) => {
        const o = document.createElement("option"); o.value = v; o.textContent = t; typeSel.appendChild(o);
      });
      typeSel.value = item.field_type || "text";
      typeSel.onchange = () => { item.field_type = typeSel.value; };
      const roleSel = document.createElement("select");
      [["none", "普通字段"], ["date", "业务日期"], ["subject", "核心对象"], ["material_or_item", "品名/科目"], ["spec", "规格"], ["unit", "单位"], ["quantity", "数量"], ["unit_price", "单价"], ["amount", "金额"], ["business_key", "业务编码"]].forEach(([v, t]) => {
        const o = document.createElement("option"); o.value = v; o.textContent = t; roleSel.appendChild(o);
      });
      roleSel.value = item.semantic_role || "none";
      roleSel.onchange = () => { item.semantic_role = roleSel.value; };
      const reqChk = document.createElement("input");
      reqChk.type = "checkbox"; reqChk.checked = Boolean(item.required);
      reqChk.onchange = () => { item.required = reqChk.checked; };
      const delBtn = document.createElement("button");
      delBtn.type = "button"; delBtn.className = "btn btn-secondary btn-sm"; delBtn.textContent = "删";
      delBtn.onclick = () => { items.splice(idx, 1); renderBindingRows(containerId, items, isHeader); };
      if (isHeader) {
        row.append(lblInput, refInput, typeSel, roleSel, reqChk, delBtn);
      } else {
        const flagChk = document.createElement("input");
        flagChk.type = "checkbox"; flagChk.checked = Boolean(item.is_formula_col);
        flagChk.onchange = () => { item.is_formula_col = flagChk.checked; };
        row.append(lblInput, refInput, typeSel, roleSel, reqChk, flagChk, delBtn);
      }
      box.appendChild(row);
    });
  }

  function validateTemplateSpecRolesClient(spec) {
    const hdrUnique = { subject: "核心对象", date: "业务日期", business_key: "业务编码" };
    const detUnique = { material_or_item: "品名/科目", quantity: "数量", unit: "单位", unit_price: "单价", amount: "金额", business_key: "业务编码" };
    const check = (list, map, prefix) => {
      const seen = {};
      for (const f of list || []) {
        if (map[f.semantic_role]) { seen[f.semantic_role] = seen[f.semantic_role] || []; seen[f.semantic_role].push(f.label); }
      }
      for (const [r, labels] of Object.entries(seen)) {
        if (labels.length > 1) throw new Error(`${prefix}语义角色冲突：「${map[r]}」重复绑定（${labels.join("、")}），请仅保留一个。`);
      }
    };
    check(spec.header_fields, hdrUnique, "表头");
    if (spec.detail_table?.enabled) check(spec.detail_table.columns, detUnique, "明细");
  }

  function buildCurrentQuerySpec() {
    const tid = document.getElementById("query-template-select").value;
    if (!tid) throw new Error("请先选择台账模板");
    const ck = document.getElementById("query-custom-key").value.trim();
    const cv = document.getElementById("query-custom-val").value.trim();
    const src = document.getElementById("query-source-type").value;
    return {
      template_id: tid,
      view_mode: document.getElementById("query-view-mode").value,
      date_from: document.getElementById("query-date-from").value || null,
      date_to: document.getElementById("query-date-to").value || null,
      source_types: src ? [src] : [],
      keyword: document.getElementById("query-keyword").value.trim() || null,
      field_filters: ck && cv ? [{ field_key: ck, op: "contains", value: cv }] : [],
      page: 1,
      page_size: 100,
    };
  }

  // ==================== 【块 7】事件绑定与启动初始化 ====================
  function bindEvents() {
    // 侧栏与导航
    document.getElementById("toggle-sidebar-btn").onclick = () => {
      if (window.innerWidth <= 768) {
        const shell = document.querySelector(".app-shell");
        const open = !shell.classList.contains("mobile-sidebar-open");
        shell.classList.toggle("mobile-sidebar-open", open);
        document.getElementById("sidebar-backdrop").classList.toggle("hidden", !open);
      } else {
        document.querySelector(".app-shell").classList.toggle("sidebar-collapsed");
      }
    };
    document.getElementById("collapse-sidebar-btn").onclick = () => {
      if (window.innerWidth <= 768) closeMobileSidebar();
      else document.querySelector(".app-shell").classList.add("sidebar-collapsed");
    };
    document.getElementById("sidebar-backdrop").onclick = closeMobileSidebar;
    document.getElementById("new-chat-btn").onclick = () => createNewSession().catch((e) => showToast(e.message, "error"));
    document.getElementById("nav-chat-btn").onclick = () => switchView("chat");
    document.getElementById("nav-ledger-btn").onclick = () => switchView("ledger");
    document.getElementById("nav-templates-btn").onclick = () => switchView("templates");
    document.getElementById("back-to-chat-btn").onclick = () => switchView("chat");

    // 欢迎页示例快捷卡片（仅发消息/建草稿，绝不自动入账）
    document.querySelectorAll(".example-card[data-prompt]").forEach((btn) => {
      btn.onclick = () => sendChatMessage({ text: btn.dataset.prompt });
    });

    // 输入框与中文输入法兼容
    const ta = document.getElementById("chat-input");
    ta.addEventListener("input", autoResizeInput);
    ta.addEventListener("compositionstart", () => { state.isComposing = true; });
    ta.addEventListener("compositionend", () => { state.isComposing = false; });
    ta.addEventListener("keydown", (ev) => {
      if ((ev.ctrlKey || ev.metaKey) && ev.key === "Enter") {
        ev.preventDefault();
        submitInputBox();
        return;
      }
      if (ev.key === "Enter" && !ev.shiftKey && !state.isComposing && !ev.isComposing) {
        ev.preventDefault();
        submitInputBox();
      }
    });
    document.getElementById("chat-send-btn").onclick = submitInputBox;

    // 放弃草稿
    document.getElementById("cancel-active-draft-btn").onclick = async () => {
      if (!state.currentSessionId) return;
      try {
        const res = await apiFetch(`/api/chat/sessions/${encodeURIComponent(state.currentSessionId)}/draft/cancel`, { method: "POST" });
        applySessionDetail(res);
        showToast("已放弃当前草稿", "info");
      } catch (err) {
        showToast(err.message, "error");
      }
    };

    // 运行信息与模型抽屉
    document.getElementById("toggle-runtime-info-btn").onclick = (ev) => {
      ev.stopPropagation();
      const pop = document.getElementById("runtime-info-popover");
      const open = pop.classList.contains("hidden");
      closeOverlays();
      pop.classList.toggle("hidden", !open);
      ev.currentTarget.setAttribute("aria-expanded", open ? "true" : "false");
    };
    document.addEventListener("click", (ev) => {
      if (!ev.target.closest(".popover-anchor")) {
        document.getElementById("runtime-info-popover").classList.add("hidden");
      }
    });
    document.getElementById("open-llm-drawer-btn").onclick = () => {
      closeOverlays();
      document.getElementById("llm-drawer").classList.remove("hidden");
      document.getElementById("llm-drawer-backdrop").classList.remove("hidden");
    };
    document.getElementById("close-llm-drawer-btn").onclick = closeOverlays;
    document.getElementById("llm-drawer-backdrop").onclick = closeOverlays;
    document.getElementById("detail-modal-backdrop").onclick = closeOverlays;
    document.getElementById("save-llm-cfg-btn").onclick = async () => {
      try {
        await apiFetch("/api/llm-config", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            llm_enabled: document.getElementById("llm-enabled-chk").checked,
            llm_base_url: document.getElementById("llm-base-url").value,
            llm_model: document.getElementById("llm-model").value,
            llm_api_key: document.getElementById("llm-api-key").value,
          }),
        });
        await refreshStatus();
        closeOverlays();
        showToast("模型运行配置已更新（仅内存生效，未落盘）", "success");
      } catch (err) {
        showToast(err.message, "error");
      }
    };

    document.addEventListener("keydown", (ev) => { if (ev.key === "Escape") closeOverlays(); });

    // 台账视图事件
    document.getElementById("query-template-select").onchange = refreshQueryCustomFieldOptions;
    document.getElementById("query-clear-btn").onclick = () => {
      ["query-date-from", "query-date-to", "query-keyword", "query-source-type", "query-custom-key", "query-custom-val"].forEach((id) => { document.getElementById(id).value = ""; });
      document.getElementById("query-view-mode").value = "records";
      setFeedbackBanner("ledger-feedback", "");
    };
    document.getElementById("query-run-btn").onclick = async () => {
      try {
        setFeedbackBanner("ledger-feedback", "");
        const spec = buildCurrentQuerySpec();
        const res = await apiFetch("/api/query", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(spec) });
        const sumBox = document.getElementById("query-summary-box");
        sumBox.classList.remove("hidden");
        const unitsTxt = (res.summary.unit_aggregates || []).map((u) => `${escapeHtml(u.unit)}: ${escapeHtml(u.total_quantity)}`).join("；") || "无";
        sumBox.innerHTML = `<span>命中单据：<strong class="num-text">${escapeHtml(res.summary.distinct_record_count)}</strong></span><span>明细行：<strong class="num-text">${escapeHtml(res.summary.matched_item_count)}</strong></span><span>匹配小计：<strong class="num-text">${escapeHtml(res.has_incompatible_versions ? "不兼容版本分列" : (res.summary.matched_total_amount ?? "无/缺价"))}</strong></span><span>分单位数量：<strong class="num-text">${unitsTxt}</strong></span><span>缺价行数：<strong class="num-text">${escapeHtml(res.summary.missing_price_rows)}</strong></span>`;
        const vw = document.getElementById("query-version-warning");
        if (res.has_incompatible_versions) { vw.classList.remove("hidden"); vw.textContent = res.version_incompatibility_notice || "存在不兼容版本"; } else vw.classList.add("hidden");
        const tblBox = document.getElementById("query-results-table");
        if (!res.has_records) { tblBox.innerHTML = '<div class="empty-state"><p>当前条件下暂无已入账记录。</p></div>'; return; }
        if (spec.view_mode === "records") {
          let html = '<table><thead><tr><th>流水号</th><th>日期</th><th>核心对象</th><th>来源</th><th class="num-cell">整单金额</th><th class="num-cell">筛选小计</th><th>操作</th></tr></thead><tbody>';
          res.matched_records.forEach((r) => {
            const sm = SOURCE_LABELS[r.source_type] || { text: r.source_type, cls: "badge-legacy" };
            html += `<tr><td class="num-text">${escapeHtml(r.seq_no)}</td><td class="num-text">${escapeHtml(r.record_date || "")}</td><td>${escapeHtml(r.primary_subject || "")}</td><td><span class="data-badge ${sm.cls}">${escapeHtml(sm.text)}</span></td><td class="num-cell">${escapeHtml(r.computed_total_amount ?? "缺价")}</td><td class="num-cell">${escapeHtml(r.matched_subtotal_amount ?? "缺价")}</td><td><div class="table-action-cell"><button type="button" class="btn btn-secondary btn-sm rec-det-btn" data-rid="${escapeHtml(r.record_id)}">查看详情</button><a class="inline-dl-link" href="/api/records/${encodeURIComponent(r.record_id)}/download" download>下载</a></div></td></tr>`;
          });
          tblBox.innerHTML = html + "</tbody></table>";
          tblBox.querySelectorAll(".rec-det-btn").forEach((b) => { b.onclick = () => loadRecordDetail(b.dataset.rid); });
        } else {
          let html = '<table><thead><tr><th>单号</th><th>日期</th><th>品名/科目</th><th class="num-cell">数量</th><th>单位</th><th class="num-cell">单价</th><th class="num-cell">金额</th></tr></thead><tbody>';
          res.matched_items.forEach((it) => {
            html += `<tr><td class="num-text">${escapeHtml(it.record_id)}</td><td class="num-text">${escapeHtml(it.record_date || "")}</td><td>${escapeHtml(it.material_or_item || "")}</td><td class="num-cell">${escapeHtml(it.quantity ?? "")}</td><td>${escapeHtml(it.unit || "")}</td><td class="num-cell">${escapeHtml(it.unit_price ?? "")}</td><td class="num-cell">${escapeHtml(it.amount ?? (it.missing_price ? "缺价" : ""))}</td></tr>`;
          });
          tblBox.innerHTML = html + "</tbody></table>";
        }
      } catch (err) {
        setFeedbackBanner("ledger-feedback", "查询失败：" + err.message, "error");
        showToast(err.message, "error");
      }
    };
    document.getElementById("export-continuous-btn").onclick = async () => {
      const tid = document.getElementById("query-template-select").value;
      if (!tid) return showToast("请先选择模板", "warning");
      try { await triggerBlobDownload(`/api/exports/continuous/${encodeURIComponent(tid)}`, {}, "continuous_ledger.xlsx", "已下载连续台账"); }
      catch (err) { showToast(err.message, "error"); }
    };
    document.getElementById("export-filtered-btn").onclick = async () => {
      try { await triggerBlobDownload("/api/exports/filtered", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(buildCurrentQuerySpec()) }, "filtered_report.xlsx", "已下载筛选报表"); }
      catch (err) { showToast(err.message, "error"); }
    };

    // 旧表续记
    document.getElementById("legacy-preview-btn").onclick = async () => {
      const tid = document.getElementById("legacy-template-select").value;
      const srcKey = document.getElementById("legacy-source-key").value.trim();
      const sheet = document.getElementById("legacy-sheet-name").value.trim();
      const f = document.getElementById("legacy-file-input");
      if (!tid || !srcKey || !f.files.length) return setFeedbackBanner("ledger-feedback", "请选择模板、填写来源标识并上传 .xlsx 文件。", "warning");
      const fd = new FormData();
      fd.append("template_id", tid); fd.append("source_key", srcKey);
      if (sheet) fd.append("sheet_name", sheet);
      fd.append("file", f.files[0]);
      try {
        const pv = await apiFetch("/api/legacy/preview", { method: "POST", body: fd });
        state.legacyPreview = { ...pv, template_id: tid, source_key: srcKey };
        const box = document.getElementById("legacy-preview-result");
        box.classList.remove("hidden");
        if (pv.is_exact_duplicate_batch) { box.innerHTML = `<div class="alert-box" style="margin:0;">${escapeHtml(pv.message)}</div>`; document.getElementById("legacy-commit-btn").classList.add("hidden"); return; }
        let html = `<p class="preview-meta">工作表：<strong>${escapeHtml(pv.selected_sheet)}</strong> | 新增 ${pv.new_count} 行 | 跳过 ${pv.matched_count} 行 | 冲突 ${pv.conflict_count} 行</p><table><thead><tr><th>行号</th><th>状态</th><th>业务键</th><th>说明</th><th>裁决</th></tr></thead><tbody>`;
        pv.rows.forEach((r) => {
          const lm = LEGACY_STATUS_LABELS[r.diff_status] || { text: r.diff_status, cls: "badge-skip" };
          const pid = escapeHtml(r.preview_row_id);
          let dec = r.diff_status === "new_row" ? `<input type="checkbox" class="legacy-new-chk" value="${pid}" checked /> 导入` : "-";
          if (r.diff_status === "conflict_row") dec = `<select class="legacy-conflict-sel" data-pid="${pid}" data-target="${escapeHtml(r.conflict_target_record_id || "")}"><option value="keep_existing">保留原值</option><option value="overwrite">修订覆写</option><option value="insert_new">作为新行</option></select>`;
          html += `<tr><td class="num-text">${escapeHtml(r.source_row_no)}</td><td><span class="data-badge ${lm.cls}">${escapeHtml(lm.text)}</span></td><td>${escapeHtml(r.business_key || "")}</td><td>${escapeHtml(r.diff_note || "")}</td><td>${dec}</td></tr>`;
        });
        box.innerHTML = html + "</tbody></table>";
        document.getElementById("legacy-commit-btn").classList.remove("hidden");
      } catch (err) { setFeedbackBanner("ledger-feedback", "旧表预览失败：" + err.message, "error"); showToast(err.message, "error"); }
    };
    document.getElementById("legacy-commit-btn").onclick = async () => {
      const pv = state.legacyPreview; if (!pv) return;
      const selectedNew = Array.from(document.querySelectorAll(".legacy-new-chk:checked")).map((e) => e.value);
      const decisions = Array.from(document.querySelectorAll(".legacy-conflict-sel")).map((s) => ({ preview_row_id: s.dataset.pid, decision: s.value, target_record_id: s.dataset.target || null, reason: "网页人工冲突裁决" }));
      try {
        const res = await apiFetch("/api/legacy/commit", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ archive_path: pv.archive_path, orig_filename: pv.orig_filename, file_sha256: pv.file_sha256, file_md5: pv.file_md5, template_id: pv.template_id, source_key: pv.source_key, sheet_name: pv.selected_sheet, selected_new_row_ids: selectedNew, conflict_decisions: decisions }) });
        setFeedbackBanner("ledger-feedback", res.message, "success"); showToast(res.message, "success"); await refreshStatus();
      } catch (err) { setFeedbackBanner("ledger-feedback", "旧表导入失败：" + err.message, "error"); showToast(err.message, "error"); }
    };

    // 模板中心
    document.getElementById("tpl-scan-btn").onclick = async () => {
      const fi = document.getElementById("tpl-file-input");
      if (!fi.files.length) return setFeedbackBanner("tpl-feedback", "请先选择 .xlsx 或 .docx 文件。", "warning");
      const fd = new FormData(); fd.append("file", fi.files[0]);
      try {
        const scan = await apiFetch("/api/templates/scan", { method: "POST", body: fd });
        state.scannedTemplate = scan;
        const wb = document.getElementById("tpl-warnings");
        if (scan.warnings?.length) { wb.classList.remove("hidden"); wb.innerHTML = "<strong>结构预警：</strong><ul>" + scan.warnings.map((w) => `<li>${escapeHtml(w)}</li>`).join("") + "</ul>"; } else wb.classList.add("hidden");
        const pb = document.getElementById("tpl-preview-box");
        if (scan.file_type === "xlsx") {
          const sh = scan.sheet_names[0];
          const grid = (scan.excel_grids && scan.excel_grids[sh]) || [];
          let html = `<p class="preview-meta">工作表：<strong>${escapeHtml(sh)}</strong></p><table><tbody>`;
          grid.forEach((r) => { html += "<tr>" + r.map((c) => `<td class="${c.is_formula ? "cell-formula" : ""}">${escapeHtml(c.value || "")}</td>`).join("") + "</tr>"; });
          pb.innerHTML = html + "</tbody></table>";
        } else {
          pb.innerHTML = `<div class="empty-state"><p>Word 占位符：${escapeHtml((scan.word_placeholders || []).join("、") || "无")}</p></div>`;
        }
        const sp = scan.suggested_spec;
        document.getElementById("tpl-ledger-mode").value = sp.ledger_mode;
        document.getElementById("tpl-start-row").value = sp.detail_table.start_row || 7;
        document.getElementById("tpl-max-rows").value = sp.detail_table.max_rows ?? "";
        renderBindingRows("tpl-header-bindings", sp.header_fields, true);
        renderBindingRows("tpl-detail-bindings", sp.detail_table.columns, false);
        setFeedbackBanner("tpl-feedback", "扫描完成，请核对右侧字段映射后试填或保存新版本。", "success");
      } catch (err) { setFeedbackBanner("tpl-feedback", "模板扫描失败：" + err.message, "error"); showToast(err.message, "error"); }
    };
    document.getElementById("add-header-binding-btn").onclick = () => {
      if (!state.scannedTemplate) return;
      const list = state.scannedTemplate.suggested_spec.header_fields;
      list.push({ field_key: "hdr_" + (list.length + 1), label: "新表头字段", aliases: ["新表头字段"], field_type: "text", required: false, semantic_role: "none", sheet_name: state.scannedTemplate.sheet_names[0] || null, target_ref: "B2" });
      renderBindingRows("tpl-header-bindings", list, true);
    };
    document.getElementById("add-detail-binding-btn").onclick = () => {
      if (!state.scannedTemplate) return;
      const list = state.scannedTemplate.suggested_spec.detail_table.columns;
      list.push({ field_key: "col_" + (list.length + 1), label: "新明细列", aliases: ["新明细列"], field_type: "text", required: false, semantic_role: "none", column_ref: "B", is_formula_col: false });
      renderBindingRows("tpl-detail-bindings", list, false);
    };
    const collectSpec = () => {
      if (!state.scannedTemplate) throw new Error("请先上传并扫描模板");
      const sp = state.scannedTemplate.suggested_spec;
      sp.ledger_mode = document.getElementById("tpl-ledger-mode").value;
      sp.detail_table.start_row = parseInt(document.getElementById("tpl-start-row").value || "7", 10);
      const mr = document.getElementById("tpl-max-rows").value.trim();
      sp.detail_table.max_rows = mr ? parseInt(mr, 10) : null;
      sp.detail_table.enabled = sp.detail_table.columns.length > 0;
      return sp;
    };
    document.getElementById("tpl-preview-render-btn").onclick = async () => {
      try {
        const sp = collectSpec();
        const hdr = {}; sp.header_fields.forEach((f) => { hdr[f.field_key] = f.field_type === "date" ? "2026-12-16" : `样例${f.label}`; });
        const it = {}; sp.detail_table.columns.forEach((c) => { if (!c.is_formula_col) it[c.field_key] = ["number", "integer"].includes(c.field_type) ? 10 : `样例${c.label}`; });
        const res = await apiFetch("/api/templates/preview-render", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ archived_path: state.scannedTemplate.archived_path, spec: sp, header: hdr, items: [it] }) });
        const link = document.getElementById("tpl-preview-download-link");
        link.href = res.download_url; link.classList.remove("hidden");
        showToast("试填副本已生成", "success");
      } catch (err) { setFeedbackBanner("tpl-feedback", "试填失败：" + err.message, "error"); showToast(err.message, "error"); }
    };
    document.getElementById("tpl-save-version-btn").onclick = async () => {
      const stEl = document.getElementById("tpl-save-status");
      try {
        const sp = collectSpec();
        validateTemplateSpecRolesClient(sp);
        const name = document.getElementById("tpl-name-input").value.trim();
        if (!name) throw new Error("请填写模板名称");
        const aliases = document.getElementById("tpl-aliases-input").value.split(/[,，]/).map((x) => x.trim()).filter(Boolean);
        const res = await apiFetch("/api/templates/save", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ name, aliases, description: "", archived_path: state.scannedTemplate.archived_path, orig_file_sha256: state.scannedTemplate.orig_file_sha256, spec: sp }) });
        const msg = `已保存模板「${name}」（v${res.version_no}），返回对话即可自动命中！`;
        stEl.textContent = msg; stEl.className = "status-msg";
        setFeedbackBanner("tpl-feedback", msg, "success"); showToast(msg, "success");
        await refreshTemplates();
      } catch (err) {
        stEl.textContent = "保存失败：" + err.message; stEl.className = "status-msg";
        setFeedbackBanner("tpl-feedback", "保存失败：" + err.message, "error"); showToast(err.message, "error");
      }
    };
  }

  (async () => {
    bindEvents();
    try {
      await refreshStatus();
      await refreshTemplates();
      await refreshSessions();
      if (state.sessions.length) {
        await openSession(state.sessions[0].session_id);
      } else {
        renderChatArea();
      }
      const params = new URLSearchParams(window.location.search);
      const tab = params.get("tab");
      if (tab === "ledger" || tab === "templates") switchView(tab);
      else switchView("chat");
    } catch (err) {
      console.error("初始化失败:", err);
      showToast("页面初始化失败：" + err.message, "error", 6000);
    }
  })();
})();
