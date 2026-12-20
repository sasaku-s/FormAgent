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
    recordStatuses: {},
    supportsRecordDelete: false,
    supportsLlmPersist: false,
    supportsTemplatePreview: false,
    supportsTemplateInbox: false,
    ledgerSubTab: "grouped",
    ledgerTimeRange: "all",
    ledgerSelectedDate: null,
    ledgerSelectedCategory: null,
    ledgerOverviewRes: null,
    ledgerTrendRes: null,
    ledgerRankingRes: null,
    ledgerActiveRes: null,
    ledgerCategoryField: null,
    legacyStep: 1,
    legacyFilterStatus: "all",
    legacySelectedNewIds: new Set(),
    legacyConflictDecisions: {},
    themePref: "system",
    templateSubView: "library",
    templateFormatFilter: "all",
    templateSearchKeyword: "",
    preselectedTemplate: null,
    editingTemplateId: null,
    inboxData: null,
    modalPreviewData: null,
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

  // ==================== 【块 1.5】Apple 风格外观主题控制（浅色 / 深色 / 跟随系统） ====================
  /**
   * 仅读取非敏感外观偏好键 formagent_theme，绝不将密钥或业务数据写入 localStorage。
   */
  function readStoredThemePref() {
    try {
      const saved = window.localStorage.getItem("formagent_theme");
      if (saved === "light" || saved === "dark" || saved === "system") return saved;
    } catch {
      // 无痕/禁用存储环境下安全回退跟随系统
    }
    return "system";
  }

  /**
   * 应用指定外观偏好并同步分段控件选中态与无障碍属性。
   */
  function applyThemePreference(pref, { persist = true } = {}) {
    const clean = pref === "light" || pref === "dark" || pref === "system" ? pref : "system";
    state.themePref = clean;
    if (persist) {
      try {
        window.localStorage.setItem("formagent_theme", clean);
      } catch {
        // 忽略存储写入异常，保持当前会话生效
      }
    }
    const sysDark = Boolean(window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches);
    const resolved = clean === "dark" || (clean === "system" && sysDark) ? "dark" : "light";
    const root = document.documentElement;
    root.dataset.theme = resolved;
    root.dataset.themePref = clean;
    root.style.colorScheme = resolved;
    root.style.backgroundColor = resolved === "dark" ? "#0b0b0d" : "#f2f2f7";

    document.querySelectorAll("#theme-segmented .theme-seg-btn").forEach((btn) => {
      const active = btn.dataset.themeChoice === clean;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-checked", active ? "true" : "false");
    });
  }

  /**
   * 初始化主题分段控件与系统深浅色实时监听。
   */
  function initThemeController() {
    applyThemePreference(readStoredThemePref(), { persist: false });
    const btns = Array.from(document.querySelectorAll("#theme-segmented .theme-seg-btn"));
    btns.forEach((btn, idx) => {
      btn.onclick = () => applyThemePreference(btn.dataset.themeChoice);
      btn.onkeydown = (ev) => {
        if (ev.key !== "ArrowLeft" && ev.key !== "ArrowRight") return;
        ev.preventDefault();
        const nextIdx = (idx + (ev.key === "ArrowRight" ? 1 : -1) + btns.length) % btns.length;
        btns[nextIdx].focus();
        applyThemePreference(btns[nextIdx].dataset.themeChoice);
      };
    });
    if (window.matchMedia) {
      const mq = window.matchMedia("(prefers-color-scheme: dark)");
      const onChange = () => {
        if (state.themePref === "system") applyThemePreference("system", { persist: false });
      };
      if (mq.addEventListener) mq.addEventListener("change", onChange);
      else if (mq.addListener) mq.addListener(onChange);
    }
  }

  // ==================== 【块 2】状态栏、后端能力探测、模板列表与视图切换 ====================
  /**
   * 按后端真实支持情况显隐台账回收站标签与兼容提示，防止旧后端下出现不可用按钮或 404 请求。
   */
  function applyDeleteCapabilityUI() {
    const supported = Boolean(state.supportsRecordDelete);
    const delTab = document.getElementById("ledger-tab-deleted");
    const compatNote = document.getElementById("ledger-delete-compat-note");
    if (delTab) delTab.classList.toggle("hidden", !supported);
    if (compatNote) compatNote.classList.toggle("hidden", supported);
    if (!supported) {
      if (state.ledgerSubTab === "deleted") {
        state.ledgerSubTab = "grouped";
      }
      document.getElementById("ledger-grouped-pane")?.classList.toggle("hidden", state.ledgerSubTab !== "grouped");
      document.getElementById("ledger-items-pane")?.classList.toggle("hidden", state.ledgerSubTab !== "items");
      document.getElementById("ledger-deleted-pane")?.classList.add("hidden");
      document.getElementById("ledger-tab-grouped")?.classList.toggle("active", state.ledgerSubTab === "grouped");
      document.getElementById("ledger-tab-items")?.classList.toggle("active", state.ledgerSubTab === "items");
      document.getElementById("ledger-tab-deleted")?.classList.remove("active");
      closeDeleteConfirmModal();
    }
  }

  /**
   * 复用单次只读 /openapi.json 请求同时探测「整单软删除」与「模型持久化」两项后端能力。
   */
  async function detectRecordDeleteSupport() {
    try {
      const resp = await fetch("/openapi.json", { cache: "no-store" });
      if (!resp.ok) {
        state.supportsRecordDelete = false;
        state.supportsLlmPersist = false;
      } else {
        const spec = await resp.json();
        const paths = spec && spec.paths ? spec.paths : {};
        const hasDel = Boolean(paths["/api/records/{record_id}/delete"]?.post);
        const hasRes = Boolean(paths["/api/records/{record_id}/restore"]?.post);
        const hasList = Boolean(paths["/api/records-deleted"]?.get);
        state.supportsRecordDelete = hasDel && hasRes && hasList;
        state.supportsLlmPersist = Boolean(
          paths["/api/llm-config/test"]?.post && paths["/api/llm-config/clear"]?.post
        );
        // 同步探测模板版式预览与专用收件目录能力，避免旧后端下触发 404 控制台报错
        state.supportsTemplatePreview = Boolean(paths["/api/templates/{template_id}/preview"]?.get);
        state.supportsTemplateInbox = Boolean(
          paths["/api/templates/inbox"]?.get && paths["/api/templates/scan-inbox"]?.post
        );
      }
    } catch {
      state.supportsRecordDelete = false;
      state.supportsLlmPersist = false;
      state.supportsTemplatePreview = false;
      state.supportsTemplateInbox = false;
    }
    applyDeleteCapabilityUI();
    applyTemplateInboxCapabilityUI();
    if (state.status) renderLlmDrawerStatus(state.status);
    return state.supportsRecordDelete;
  }

  /**
   * 规范化端点 URL 仅用于前端比较“服务地址是否已变动”（用于实时提示重填密钥）。
   */
  function normalizeEndpointForCompare(rawUrl) {
    const t = String(rawUrl || "").trim();
    if (!t) return "";
    try {
      const u = new URL(t);
      const port = u.port || (u.protocol === "https:" ? "443" : "80");
      return `${u.protocol}//${u.hostname.toLowerCase()}:${port}${u.pathname.replace(/\/+$/, "")}`;
    } catch {
      return t.toLowerCase().replace(/\/+$/, "");
    }
  }

  /**
   * 当用户修改 Base URL 且密钥框为空时，实时提示重填密钥以防跨端点误用旧密钥。
   */
  function updateLlmUrlChangeHint() {
    const warn = document.getElementById("llm-url-change-warning");
    const keyInp = document.getElementById("llm-api-key");
    const urlInp = document.getElementById("llm-base-url");
    if (!warn || !keyInp || !urlInp) return;
    const data = state.status || {};
    const hasKnownKey = Boolean(data.llm_has_saved_key || data.llm_has_runtime_key);
    const oldNorm = normalizeEndpointForCompare(data.llm_base_url || "");
    const curNorm = normalizeEndpointForCompare(urlInp.value || "");
    // 仅在已知存在旧密钥且端点确实变动且未输入新密钥时显示黄色警示条
    const changed = hasKnownKey && Boolean(oldNorm) && curNorm !== oldNorm && !keyInp.value.trim();
    warn.classList.toggle("hidden", !changed);
  }

  /**
   * 根据后端返回的 /api/status 非敏感元状态与能力探测结果渲染模型配置抽屉。
   * 重点覆盖：强制离线锁定、旧后端禁用防误报、非 Windows 降级提示与保存来源区分。
   */
  function renderLlmDrawerStatus(data) {
    const card = document.getElementById("llm-source-card");
    const titleEl = document.getElementById("llm-source-title");
    const metaEl = document.getElementById("llm-source-meta");
    const warnEl = document.getElementById("llm-restore-warning");
    const persistBtn = document.getElementById("save-llm-persist-btn");
    const sessionBtn = document.getElementById("save-llm-session-btn");
    const unsupNote = document.getElementById("llm-cred-unsupported-note");
    const keyInp = document.getElementById("llm-api-key");
    if (!card || !titleEl || !metaEl) return;

    const forcedOff = Boolean(data.llm_forced_offline);
    const src = forcedOff ? "forced_offline" : (data.llm_source || (data.mode === "llm" ? "session" : "offline"));
    card.className = "llm-source-card";
    if (src === "persisted" || (!forcedOff && data.llm_persisted && data.llm_has_saved_key && data.mode === "llm")) {
      card.classList.add("source-persisted");
      titleEl.textContent = "已记住配置 · 密钥安全保存在 Windows 凭据管理器";
    } else if (src === "session") {
      card.classList.add("source-session");
      titleEl.textContent = "仅本次运行生效 · 重启后不保留";
    } else if (src === "forced_offline") {
      titleEl.textContent = "强制离线模式 · 已禁止启用外部模型";
    } else if (src === "env") {
      card.classList.add("source-session");
      titleEl.textContent = "环境变量配置生效 · 未写入本机配置文件";
    } else {
      titleEl.textContent = "本地离线模式 · 数据不出本机";
    }

    const parts = [];
    if (data.llm_saved_at) parts.push(`上次保存：${String(data.llm_saved_at).replace("T", " ").slice(0, 19)} UTC`);
    if (data.llm_has_saved_key) parts.push("凭据管理器已存密钥");
    else if (data.llm_has_runtime_key) parts.push("仅内存持有密钥");
    else parts.push("未保存密钥");
    metaEl.textContent = parts.join(" · ");

    if (warnEl) {
      if (data.llm_restore_warning) {
        warnEl.textContent = String(data.llm_restore_warning);
        warnEl.classList.remove("hidden");
      } else {
        warnEl.textContent = "";
        warnEl.classList.add("hidden");
      }
    }

    const canPersistApi = Boolean(state.supportsLlmPersist);
    const canPersist = (!forcedOff) && canPersistApi && data.credential_store_supported !== false;
    const testBtn = document.getElementById("test-llm-conn-btn");
    const clearBtn = document.getElementById("clear-llm-cfg-btn");
    if (persistBtn) persistBtn.disabled = !canPersist;
    if (testBtn) testBtn.disabled = forcedOff || !canPersistApi;
    if (clearBtn) clearBtn.disabled = !canPersistApi;
    // 强制离线态下同步禁用「仅本次使用」的启用提交，避免用户误操作触发 403
    if (sessionBtn) sessionBtn.disabled = forcedOff;
    if (unsupNote) {
      if (forcedOff) {
        unsupNote.textContent = "当前服务启动时启用了强制离线（FORMAGENT_FORCE_OFFLINE），如需启用模型或测试连接，请解除强制离线后重启服务；仍可随时执行「清除保存配置」。";
        unsupNote.classList.remove("hidden");
      } else if (!canPersistApi) {
        unsupNote.textContent = "当前运行中的后端尚未重启加载持久化接口，请重启服务后使用永久保存；当前仍可使用『仅本次使用』。";
        unsupNote.classList.remove("hidden");
      } else if (data.credential_store_supported === false) {
        unsupNote.textContent = `${data.credential_store_name || "当前系统不支持加密凭据存储"}，请改用「仅本次使用」。`;
        unsupNote.classList.remove("hidden");
      } else {
        unsupNote.textContent = "";
        unsupNote.classList.add("hidden");
      }
    }

    if (keyInp) {
      keyInp.placeholder = (data.llm_has_saved_key || data.llm_has_runtime_key)
        ? "已保存密钥，留空保持不变；更换地址须重新填写"
        : "sk-...";
    }
    updateLlmUrlChangeHint();
  }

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
    renderLlmDrawerStatus(data);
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
    // 同步回收站按模板筛选下拉
    const delSel = document.getElementById("deleted-template-filter");
    if (delSel) {
      const prevDel = delSel.value;
      delSel.innerHTML = '<option value="">全部模板</option>';
      state.templates.forEach((t) => {
        const o = document.createElement("option");
        o.value = t.template_id;
        o.textContent = t.name;
        delSel.appendChild(o);
      });
      if (prevDel && state.templates.some((x) => x.template_id === prevDel)) delSel.value = prevDel;
    }
    refreshQueryCustomFieldOptions();
    syncTplSaveTargetOptions();
    renderTemplateLibrary();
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
    const titleMap = { chat: "智能填表与查账对话", ledger: "台账与续记", templates: "模板中心" };
    document.getElementById("topbar-view-title").textContent = titleMap[target];
    document.getElementById("back-to-chat-btn").classList.toggle("hidden", target === "chat");
    if (target === "ledger") {
      // 切入台账与续记自动加载最新宽面板统计、趋势图、排行条与日期分组清单
      if (state.supportsRecordDelete) {
        refreshDeletedRecords({ onlyBadge: state.ledgerSubTab !== "deleted" }).catch(() => {});
      }
      if (document.getElementById("query-template-select")?.value) {
        refreshLedgerDashboard({ refreshOverview: true }).catch(() => {});
      }
    }
    if (target === "templates") {
      // 每次切入模板中心默认回到模板库首页并刷新最新列表
      switchTemplateSubView("library");
      refreshTemplates().catch(() => {});
    }
    closeMobileSidebar();
  }

  function closeDeleteConfirmModal() {
    document.getElementById("delete-record-modal").classList.add("hidden");
    document.getElementById("delete-modal-backdrop").classList.add("hidden");
  }

  /**
   * 关闭模板版式预览弹窗并清理临时视图引用。
   */
  function closeTemplatePreviewModal() {
    document.getElementById("tpl-preview-modal")?.classList.add("hidden");
    document.getElementById("tpl-preview-modal-backdrop")?.classList.add("hidden");
    state.modalPreviewData = null;
  }

  /**
   * 关闭分步「续记 Excel」侧滑抽屉。
   */
  function closeLegacyDrawer() {
    document.getElementById("legacy-import-drawer")?.classList.add("hidden");
    document.getElementById("legacy-drawer-backdrop")?.classList.add("hidden");
  }

  function closeOverlays() {
    document.getElementById("runtime-info-popover").classList.add("hidden");
    document.getElementById("toggle-runtime-info-btn").setAttribute("aria-expanded", "false");
    document.getElementById("llm-drawer").classList.add("hidden");
    document.getElementById("llm-drawer-backdrop").classList.add("hidden");
    closeLegacyDrawer();
    closeDeleteConfirmModal();
    closeTemplatePreviewModal();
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
    state.recordStatuses = data.record_statuses || {};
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
      const liveSt = state.recordStatuses?.[pl.committed_record_id];
      const isDel = Boolean(liveSt && liveSt.is_deleted);
      if (isDel) {
        const delChip = document.createElement("span");
        delChip.className = "chip chip-deleted";
        delChip.textContent = "该单据已删除（不计入新统计）";
        titleRow.querySelector(".card-title-left")?.appendChild(delChip);
      }
      const viewBtn = document.createElement("button");
      viewBtn.type = "button";
      viewBtn.className = "btn btn-secondary btn-sm";
      viewBtn.textContent = isDel ? "查看已删除原单 / 恢复" : "查看已入账原单";
      viewBtn.onclick = () => loadRecordDetail(pl.committed_record_id);
      acts.appendChild(viewBtn);
    }
    card.appendChild(acts);
    return card;
  }

  function renderCommitReceiptCard(msg) {
    const pl = msg.payload || {};
    const liveSt = state.recordStatuses?.[pl.record_id];
    const isDeleted = Boolean(liveSt && liveSt.is_deleted);
    const card = document.createElement("div");
    card.className = "chat-card chat-card-receipt" + (isDeleted ? " card-record-deleted" : "");
    card.innerHTML = `
      <div class="card-title-row">
        <div class="card-title-left">
          ${isDeleted ? '<span class="chip chip-deleted">已删除（不计入新统计）</span>' : '<span class="chip chip-ok">已入账</span>'}
          <span class="card-title-text">${escapeHtml(pl.template_name || "正式单据")}</span>
          ${pl.replayed ? '<span class="chip chip-warn">重复提交已防重放</span>' : ""}
        </div>
        <span class="num-text" style="font-size:12px;">流水号 #${escapeHtml(pl.seq_no ?? "-")}</span>
      </div>
      ${isDeleted ? `<div class="muted" style="color:#991b1b;margin-bottom:6px;">该单据已于 ${escapeHtml(formatShortTime(liveSt.deleted_at))} 移入已删除列表${liveSt.deleted_reason ? `（原因：${escapeHtml(liveSt.deleted_reason)}）` : ""}，原件与编号已保留，可查看详情后恢复。</div>` : ""}
      <div class="receipt-meta">
        <span>单据编号：<strong class="num-text">${escapeHtml(pl.record_id || "-")}</strong></span>
        <span>${isDeleted ? "原入账总额：" : "入账总额："}<strong class="num-text">${escapeHtml(formatMoney(pl.computed_total_amount))}</strong></span>
        <span>缺价行数：<strong class="num-text">${escapeHtml(pl.missing_price_count ?? 0)}</strong></span>
      </div>
    `;
    const acts = document.createElement("div");
    acts.className = "actions";
    const dlBtn = document.createElement("a");
    dlBtn.className = isDeleted ? "btn btn-secondary" : "btn btn-success";
    dlBtn.href = pl.download_url || `/api/records/${encodeURIComponent(pl.record_id)}/download`;
    dlBtn.setAttribute("download", "");
    dlBtn.textContent = isDeleted ? "下载归档原件" : "下载原格式文件";
    dlBtn.onclick = () => showToast(isDeleted ? "已触发归档原件下载" : "已触发原格式文件下载", "info");

    const detBtn = document.createElement("button");
    detBtn.type = "button";
    detBtn.className = isDeleted ? "btn btn-primary" : "btn btn-secondary";
    detBtn.textContent = isDeleted ? "查看原单 / 恢复" : "查看原单详情";
    detBtn.onclick = () => loadRecordDetail(pl.record_id);
    acts.append(dlBtn, detBtn);
    card.appendChild(acts);
    return card;
  }

  function renderQueryResultCard(msg) {
    const pl = msg.payload || {};
    const card = document.createElement("div");
    // 识别历史查询快照中现已被删除的单据，实时标注避免误导用户
    const deletedRefIds = new Set();
    for (const rec of pl.matched_records || []) {
      if (state.recordStatuses?.[rec.record_id]?.is_deleted) deletedRefIds.add(rec.record_id);
    }
    for (const it of pl.matched_items || []) {
      if (state.recordStatuses?.[it.record_id]?.is_deleted) deletedRefIds.add(it.record_id);
    }
    card.className = "chat-card chat-card-query" + (deletedRefIds.size ? " card-record-deleted" : "");

    const chipsHtml = (pl.condition_chips || []).map((c) => `<span class="chip chip-info">${escapeHtml(c)}</span>`).join("");
    const wholeNotice =
      pl.distinct_whole_records_amount !== null &&
      pl.distinct_whole_records_amount !== undefined &&
      pl.matched_total_amount !== null &&
      Math.abs(Number(pl.distinct_whole_records_amount) - Number(pl.matched_total_amount)) > 0.0001
        ? `<div class="muted">口径核对：所属整单参考总额（含未命中明细）为 <strong class="num-text">${escapeHtml(formatMoney(pl.distinct_whole_records_amount))}</strong>，未混入本次统计。</div>`
        : "";
    const deletedNotice = deletedRefIds.size
      ? `<div class="conflict-box" style="margin-top:8px;"><strong>历史快照提示：</strong>本结果中含 <strong class="num-text">${deletedRefIds.size}</strong> 笔现已删除的单据（下列已标「已删除」）。此处数字仅代表查询当时快照；重新提问或导出将按最新台账自动排除。</div>`
      : "";

    card.innerHTML = `
      <div class="card-title-row">
        <div class="card-title-left">
          <span class="card-title-text">已确认台账查询结论</span>
          <span class="chip">只读权威口径</span>
          ${deletedRefIds.size ? `<span class="chip chip-deleted">含 ${deletedRefIds.size} 笔已删除快照</span>` : ""}
        </div>
        <span class="muted num-text">${escapeHtml(pl.distinct_record_count ?? 0)} 单 · ${escapeHtml(pl.matched_item_count ?? 0)} 行明细</span>
      </div>
      ${deletedNotice}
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
        const rowDel = Boolean(it.record_id && state.recordStatuses?.[it.record_id]?.is_deleted);
        const amtTxt = it.amount !== null && it.amount !== undefined ? formatMoney(it.amount) : (it.missing_price ? "缺价" : "-");
        html += `<tr class="${rowDel ? "deleted-row-muted" : ""}"><td class="num-text no-strike">#${escapeHtml(it.seq_no ?? "-")}${rowDel ? ' <span class="chip chip-deleted" style="font-size:10px;padding:1px 5px;">已删除</span>' : ""}</td><td class="num-text">${escapeHtml(it.record_date || "")}</td><td>${escapeHtml(it.material_or_item || "")}</td><td class="num-cell">${escapeHtml(it.quantity ?? "")}</td><td>${escapeHtml(it.unit || "")}</td><td class="num-cell">${escapeHtml(amtTxt)}</td></tr>`;
      });
      html += `</tbody></table>`;
      wrap.innerHTML = html;
      card.appendChild(wrap);
    }

    // 原单溯源与导出操作
    const acts = document.createElement("div");
    acts.className = "actions";
    (pl.matched_records || []).slice(0, 4).forEach((rec) => {
      const rDel = Boolean(state.recordStatuses?.[rec.record_id]?.is_deleted);
      const viewBtn = document.createElement("button");
      viewBtn.type = "button";
      viewBtn.className = rDel ? "btn btn-danger-outline btn-sm" : "btn btn-secondary btn-sm";
      viewBtn.textContent = rDel ? `原单 #${rec.seq_no}（已删除/恢复）` : `查看原单 #${rec.seq_no}`;
      viewBtn.onclick = () => loadRecordDetail(rec.record_id);
      acts.appendChild(viewBtn);

      const dlA = document.createElement("a");
      dlA.className = "btn btn-ghost btn-sm";
      dlA.href = rec.download_url || `/api/records/${encodeURIComponent(rec.record_id)}/download`;
      dlA.setAttribute("download", "");
      dlA.textContent = rDel ? `归档 #${rec.seq_no}` : `下载 #${rec.seq_no}`;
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
    state.recordStatuses = detail.record_statuses || {};
    state.activeDraftLabel = detail.active_draft_label || null;
    refreshSessions().catch(() => {});
    renderChatArea();
  }

  /**
   * 同步更新对话输入栏上方的「已选定模板」提示徽标。
   */
  function renderPreselectedTemplateBar() {
    const bar = document.getElementById("selected-tpl-bar");
    const txt = document.getElementById("selected-tpl-bar-text");
    if (!bar || !txt) return;
    if (!state.preselectedTemplate) {
      bar.classList.add("hidden");
      return;
    }
    txt.textContent = `已选定模板：${state.preselectedTemplate.name}（v${state.preselectedTemplate.version_no || 1}），发送业务描述即直接按该模板建草稿`;
    bar.classList.remove("hidden");
  }

  /**
   * 设定预选模板并切回对话工作台，方便用户从模板库或预览弹窗一键填表。
   */
  function useTemplateInChat(tpl) {
    if (!tpl || !tpl.template_id) return;
    state.preselectedTemplate = {
      template_id: tpl.template_id,
      name: tpl.name,
      version_no: tpl.version_no || 1,
    };
    closeTemplatePreviewModal();
    switchView("chat");
    renderPreselectedTemplateBar();
    const ta = document.getElementById("chat-input");
    if (ta) ta.focus();
    showToast(`已选定「${tpl.name}」，请直接输入业务描述`, "success", 3200);
  }

  async function sendChatMessage(opts) {
    if (state.isSending) return;
    state.isSending = true;
    const sendBtn = document.getElementById("chat-send-btn");
    sendBtn.disabled = true;
    // 若用户从模板库预选了模板且本次未显式传入模板 ID，则随本次新填单消息携带
    const effectiveTid = opts.selected_template_id || (state.preselectedTemplate ? state.preselectedTemplate.template_id : null);
    const usedPreselect = !opts.selected_template_id && Boolean(state.preselectedTemplate);
    try {
      if (!state.currentSessionId) {
        await createNewSession();
      }
      const res = await apiFetch(`/api/chat/sessions/${encodeURIComponent(state.currentSessionId)}/message`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          text: opts.text ?? "",
          selected_template_id: effectiveTid,
          clarify_action: opts.clarify_action || null,
          clarify_payload: opts.clarify_payload || {},
        }),
      });
      applySessionDetail(res);
      // 生成草稿或已进入处理后自动清理一次性预选条，避免后续无关消息误用旧模板
      if (usedPreselect) {
        state.preselectedTemplate = null;
        renderPreselectedTemplateBar();
      }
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

  // ==================== 【块 5】统一单据详情、修订历史、整单删除确认与恢复 ====================
  function formatSnapshotWithLabels(obj, labelMap) {
    if (!obj || typeof obj !== "object") return "无";
    const entries = Object.entries(obj);
    if (!entries.length) return "无";
    return entries.map(([k, v]) => `${labelMap[k] || k}：${typeof v === "object" && v !== null ? JSON.stringify(v) : String(v ?? "")}`).join("；");
  }

  async function syncViewsAfterRecordMutation(refreshModalRecordId = null) {
    // 1. 同步刷新当前会话实时单据状态（确保历史卡片立即标清「已删除 / 已恢复」）
    if (state.currentSessionId) {
      await openSession(state.currentSessionId).catch(() => {});
    }
    // 2. 同步刷新台账状态与回收站数量角标
    await refreshStatus().catch(() => {});
    if (state.supportsRecordDelete) {
      await refreshDeletedRecords({ onlyBadge: state.ledgerSubTab !== "deleted" }).catch(() => {});
    }
    if (state.currentView === "ledger" && document.getElementById("query-template-select")?.value) {
      await refreshLedgerDashboard({ refreshOverview: true }).catch(() => {});
    }
    // 3. 如需刷新已打开的详情弹窗，重新拉取最新详情
    if (refreshModalRecordId) {
      await loadRecordDetail(refreshModalRecordId);
    }
  }

  async function restoreRecordById(recordId, { reopenDetail = false } = {}) {
    if (!state.supportsRecordDelete) {
      showToast("当前后台服务暂未加载恢复接口，重启更新后可用。", "info");
      return;
    }
    try {
      const res = await apiFetch(`/api/records/${encodeURIComponent(recordId)}/restore`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ reason: "界面人工恢复" }),
      });
      showToast(res.message || "已恢复单据", res.already_active ? "info" : "success");
      setFeedbackBanner("ledger-feedback", res.message || "已恢复单据", "success");
      await syncViewsAfterRecordMutation(reopenDetail ? recordId : null);
    } catch (err) {
      showToast("恢复单据失败：" + err.message, "error");
    }
  }

  async function openDeleteRecordConfirm(detailOrId) {
    if (!state.supportsRecordDelete) {
      showToast("当前后台服务暂未加载删除接口，重启更新后可用。", "info");
      return;
    }
    let detail = detailOrId;
    if (typeof detailOrId === "string") {
      try {
        detail = await apiFetch(`/api/records/${encodeURIComponent(detailOrId)}`);
      } catch (err) {
        return showToast("读取待删除单据详情失败：" + err.message, "error");
      }
    }
    if (!detail) return;
    if (detail.is_deleted) {
      showToast(`单据 #${detail.seq_no} 已在已删除列表中，无需重复删除`, "info");
      return;
    }

    const modal = document.getElementById("delete-record-modal");
    const backdrop = document.getElementById("delete-modal-backdrop");
    const items = detail.items || [];
    const itemRows = items
      .map((it) => `<tr><td class="num-text">${escapeHtml(it.row_index + 1)}</td><td>${escapeHtml(it.material_or_item || "")}</td><td class="num-cell">${escapeHtml(it.quantity ?? "")}</td><td>${escapeHtml(it.unit || "")}</td><td class="num-cell">${escapeHtml(it.amount ?? (it.missing_price ? "缺价" : ""))}</td></tr>`)
      .join("") || '<tr><td colspan="5" class="muted">无明细行</td></tr>';

    modal.innerHTML = `
      <div class="detail-head">
        <h3>确认删除整单（可随时恢复）：#${escapeHtml(detail.seq_no)}</h3>
        <button type="button" id="cancel-delete-x-btn" class="btn btn-ghost btn-sm">关闭</button>
      </div>
      <div class="conflict-box" style="margin-top:0;margin-bottom:10px;">
        确认后，以下整笔单据及 <strong>${escapeHtml(items.length)} 行全部明细</strong>将移入「已删除（回收站）」，立即从新查询、统计和导出中排除；<strong>原件、审计日志与流水编号均完整保留</strong>，可随时恢复。
      </div>
      <div class="detail-kv-grid">
        <div class="detail-kv-item"><span class="detail-kv-label">流水号 / 单据编号</span><span class="detail-kv-value num-text">#${escapeHtml(detail.seq_no)} / ${escapeHtml(detail.record_id)}</span></div>
        <div class="detail-kv-item"><span class="detail-kv-label">所属台账</span><span class="detail-kv-value">${escapeHtml(detail.template_name || "")}</span></div>
        <div class="detail-kv-item"><span class="detail-kv-label">业务日期</span><span class="detail-kv-value num-text">${escapeHtml(detail.record_date || "未填")}</span></div>
        <div class="detail-kv-item"><span class="detail-kv-label">核心对象</span><span class="detail-kv-value">${escapeHtml(detail.primary_subject || "未填")}</span></div>
        <div class="detail-kv-item"><span class="detail-kv-label">整单金额</span><span class="detail-kv-value num-text">${escapeHtml(formatMoney(detail.computed_total_amount))}</span></div>
        <div class="detail-kv-item"><span class="detail-kv-label">受影响明细行数</span><span class="detail-kv-value num-text">${escapeHtml(items.length)} 行</span></div>
      </div>
      <div class="table-wrap" style="max-height:220px;margin-top:0;">
        <table><thead><tr><th class="num-cell">行序</th><th>品名/科目</th><th class="num-cell">数量</th><th>单位</th><th class="num-cell">金额</th></tr></thead><tbody>${itemRows}</tbody></table>
      </div>
      <label class="field-label" style="margin-top:10px;">删除原因（可选，留存审计记录）
        <input type="text" id="delete-reason-input" maxlength="200" placeholder="例如：录入重复、业务取消、演示测试记录" />
      </label>
      <div class="actions" style="justify-content:flex-end;">
        <button type="button" id="cancel-delete-btn" class="btn btn-secondary">取消</button>
        <button type="button" id="confirm-delete-btn" class="btn btn-danger">确认删除整单</button>
      </div>
    `;
    modal.classList.remove("hidden");
    backdrop.classList.remove("hidden");

    const cancelFn = () => closeDeleteConfirmModal();
    document.getElementById("cancel-delete-x-btn").onclick = cancelFn;
    document.getElementById("cancel-delete-btn").onclick = cancelFn;
    document.getElementById("confirm-delete-btn").onclick = async () => {
      const btn = document.getElementById("confirm-delete-btn");
      const reason = document.getElementById("delete-reason-input").value.trim();
      btn.disabled = true;
      btn.textContent = "正在移入回收站...";
      try {
        const res = await apiFetch(`/api/records/${encodeURIComponent(detail.record_id)}/delete`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ reason }),
        });
        closeDeleteConfirmModal();
        showToast(res.message || "已移入已删除列表", res.already_deleted ? "info" : "success", 4500);
        setFeedbackBanner("ledger-feedback", res.message || "已移入已删除列表", "success");
        const detailOpen = !document.getElementById("record-detail-modal").classList.contains("hidden");
        await syncViewsAfterRecordMutation(detailOpen ? detail.record_id : null);
      } catch (err) {
        btn.disabled = false;
        btn.textContent = "确认删除整单";
        showToast("删除失败：" + err.message, "error", 5000);
      }
    };
  }

  async function refreshDeletedRecords({ onlyBadge = false } = {}) {
    if (!state.supportsRecordDelete) return;
    const filterTid = document.getElementById("deleted-template-filter")?.value || "";
    let allRes;
    try {
      const resp = await fetch("/api/records-deleted");
      if (resp.status === 404 || resp.status === 405) {
        // 运行时兜底：若服务不支持回收站接口，立即降级隐藏入口且不弹报错
        state.supportsRecordDelete = false;
        applyDeleteCapabilityUI();
        return;
      }
      if (!resp.ok) {
        let detail = `请求失败 (${resp.status})`;
        const ct = resp.headers.get("content-type") || "";
        if (ct.includes("application/json")) {
          const err = await resp.json();
          detail = err.detail || JSON.stringify(err);
        }
        throw new Error(detail);
      }
      allRes = await resp.json();
    } catch (err) {
      if (!onlyBadge) throw err;
      return;
    }
    const allCount = (allRes.records || []).length;
    const badge = document.getElementById("deleted-count-badge");
    if (badge) {
      badge.textContent = String(allCount);
      badge.classList.toggle("hidden", allCount === 0);
    }
    if (onlyBadge) return;

    const list = filterTid ? (allRes.records || []).filter((r) => r.template_id === filterTid) : (allRes.records || []);
    const box = document.getElementById("deleted-records-table");
    if (!box) return;
    if (!list.length) {
      box.innerHTML = '<div class="empty-state"><p>当前没有已删除的单据。</p></div>';
      return;
    }
    let html = '<table><thead><tr><th>流水号</th><th>所属台账</th><th>日期</th><th>核心对象</th><th class="num-cell">整单金额</th><th class="num-cell">明细数</th><th>删除时间</th><th>删除原因</th><th>操作</th></tr></thead><tbody>';
    list.forEach((r) => {
      html += `<tr><td class="num-text">#${escapeHtml(r.seq_no)}</td><td>${escapeHtml(r.template_name)}</td><td class="num-text">${escapeHtml(r.record_date || "")}</td><td>${escapeHtml(r.primary_subject || "")}</td><td class="num-cell">${escapeHtml(r.computed_total_amount ?? "缺价")}</td><td class="num-cell">${escapeHtml(r.item_count)}</td><td class="num-text">${escapeHtml(formatShortTime(r.deleted_at))}</td><td>${escapeHtml(r.deleted_reason || "-")}</td><td><div class="table-action-cell"><button type="button" class="btn btn-secondary btn-sm del-view-btn" data-rid="${escapeHtml(r.record_id)}">查看详情</button><button type="button" class="btn btn-primary btn-sm del-restore-btn" data-rid="${escapeHtml(r.record_id)}">恢复</button>${r.has_file ? `<a class="inline-dl-link" href="/api/records/${encodeURIComponent(r.record_id)}/download" download>原件</a>` : ""}</div></td></tr>`;
    });
    box.innerHTML = html + "</tbody></table>";
    box.querySelectorAll(".del-view-btn").forEach((b) => { b.onclick = () => loadRecordDetail(b.dataset.rid); });
    box.querySelectorAll(".del-restore-btn").forEach((b) => { b.onclick = () => restoreRecordById(b.dataset.rid); });
  }

  /**
   * 切换台账与续记下方视图（日期清单 / 明细表 / 回收站）。
   */
  function switchLedgerSubTab(tab) {
    if (!state.supportsRecordDelete && tab === "deleted") {
      applyDeleteCapabilityUI();
      return;
    }
    const next = ["grouped", "items", "deleted"].includes(tab) ? tab : "grouped";
    state.ledgerSubTab = next;
    document.getElementById("ledger-tab-grouped")?.classList.toggle("active", next === "grouped");
    document.getElementById("ledger-tab-grouped")?.setAttribute("aria-selected", next === "grouped" ? "true" : "false");
    document.getElementById("ledger-tab-items")?.classList.toggle("active", next === "items");
    document.getElementById("ledger-tab-items")?.setAttribute("aria-selected", next === "items" ? "true" : "false");
    document.getElementById("ledger-tab-deleted")?.classList.toggle("active", next === "deleted");
    document.getElementById("ledger-tab-deleted")?.setAttribute("aria-selected", next === "deleted" ? "true" : "false");
    document.getElementById("ledger-grouped-pane")?.classList.toggle("hidden", next !== "grouped");
    document.getElementById("ledger-items-pane")?.classList.toggle("hidden", next !== "items");
    document.getElementById("ledger-deleted-pane")?.classList.toggle("hidden", next !== "deleted");
    if (next === "deleted") refreshDeletedRecords().catch((err) => showToast(err.message, "error"));
  }

  async function loadRecordDetail(recordId) {
    try {
      const detail = await apiFetch(`/api/records/${encodeURIComponent(recordId)}`);
      const modal = document.getElementById("record-detail-modal");
      const backdrop = document.getElementById("detail-modal-backdrop");
      const labelMap = buildFieldLabelMap(detail.template_id);
      const isDeleted = Boolean(detail.is_deleted);
      const hdrCards = Object.entries(detail.header || {})
        .map(([k, v]) => `<div class="detail-kv-item"><span class="detail-kv-label">${escapeHtml(labelMap[k] || k)}</span><span class="detail-kv-value">${escapeHtml(v ?? "")}</span></div>`)
        .join("");
      const itemRows = (detail.items || [])
        .map((it) => `<tr><td class="num-text">${escapeHtml(it.row_index + 1)}</td><td>${escapeHtml(it.material_or_item || "")}</td><td class="num-cell">${escapeHtml(it.quantity ?? "")}</td><td>${escapeHtml(it.unit ?? "")}</td><td class="num-cell">${escapeHtml(it.unit_price ?? "")}</td><td class="num-cell">${escapeHtml(it.amount ?? (it.missing_price ? "缺价" : ""))}</td></tr>`)
        .join("");
      const revRows = (detail.revisions || [])
        .map((rv) => `<li><div><span class="num-text">[${escapeHtml(rv.created_at)}]</span> <strong>${escapeHtml(rv.action)}</strong> · 原因：${escapeHtml(rv.reason)}</div><div class="muted">修订前：${escapeHtml(formatSnapshotWithLabels(rv.before, labelMap))}</div><div class="muted">修订后：${escapeHtml(formatSnapshotWithLabels(rv.after, labelMap))}</div></li>`)
        .join("");
      const eventLabels = {
        record_committed: "正式入账",
        record_deleted: "软删除（移入回收站）",
        record_restored: "从回收站恢复",
      };
      const auditRows = (detail.audit_events || [])
        .map((ev) => {
          const d = ev.detail || {};
          const reasonTxt = d.reason ? ` · 原因：${d.reason}` : "";
          return `<li><span class="num-text">[${escapeHtml(ev.created_at)}]</span> <strong>${escapeHtml(eventLabels[ev.event_type] || ev.event_type)}</strong>${escapeHtml(reasonTxt)}</li>`;
        })
        .join("");
      const historyHtml = (revRows || auditRows) ? `${auditRows}${revRows}` : "<li>无修订或删除审计记录</li>";

      modal.innerHTML = `
        <div class="detail-head">
          <h3>单据详情：#${escapeHtml(detail.seq_no)} / ${escapeHtml(detail.record_id)}（${escapeHtml(detail.template_name)} v${escapeHtml(detail.version_no)}） ${isDeleted ? '<span class="chip chip-deleted">已删除</span>' : ""}</h3>
          <button type="button" id="close-detail-modal-btn" class="btn btn-ghost btn-sm">关闭 (Esc)</button>
        </div>
        ${(isDeleted && state.supportsRecordDelete) ? `<div class="deleted-banner"><span>该单据已于 <strong class="num-text">${escapeHtml(detail.deleted_at || "")}</strong> 删除${detail.deleted_reason ? `（原因：${escapeHtml(detail.deleted_reason)}）` : ""}，当前不计入新查询、统计与导出；原件与编号已保留。</span><button type="button" id="detail-restore-btn" class="btn btn-primary btn-sm">恢复单据</button></div>` : (isDeleted ? `<div class="deleted-banner"><span>该单据已于 <strong class="num-text">${escapeHtml(detail.deleted_at || "")}</strong> 删除，当前后台服务暂未加载恢复接口。</span></div>` : "")}
        <div class="detail-kv-grid">${hdrCards || '<div class="muted">无表头字段</div>'}</div>
        <div class="table-wrap" style="margin-top:0;">
          <table><thead><tr><th class="num-cell">行序</th><th>品名/科目</th><th class="num-cell">数量</th><th>单位</th><th class="num-cell">单价</th><th class="num-cell">金额</th></tr></thead><tbody>${itemRows}</tbody></table>
        </div>
        <div class="actions" style="justify-content:space-between;margin-top:12px;">
          <div style="display:flex;gap:8px;flex-wrap:wrap;">
            ${detail.generated_file_path ? `<a class="btn btn-secondary btn-sm" href="/api/records/${encodeURIComponent(detail.record_id)}/download" download>${isDeleted ? "下载归档原件" : "下载原格式文件"}</a>` : ""}
          </div>
          ${(state.supportsRecordDelete && !isDeleted && detail.status === "committed") ? '<button type="button" id="detail-delete-btn" class="btn btn-danger-outline btn-sm">删除整单（可恢复）</button>' : ""}
        </div>
        <h4 style="margin:12px 0 4px;font-size:15px;">修订与删除审计历史</h4>
        <ul class="rev-list">${historyHtml}</ul>
      `;
      modal.classList.remove("hidden");
      backdrop.classList.remove("hidden");
      document.getElementById("close-detail-modal-btn").onclick = closeOverlays;
      const delBtn = document.getElementById("detail-delete-btn");
      if (delBtn) delBtn.onclick = () => openDeleteRecordConfirm(detail);
      const resBtn = document.getElementById("detail-restore-btn");
      if (resBtn) resBtn.onclick = () => restoreRecordById(detail.record_id, { reopenDetail: true });
    } catch (err) {
      showToast("加载单据详情失败：" + err.message, "error");
    }
  }

  // ==================== 【块 6】管理视图：台账与续记 + 模板中心 ====================
  /**
   * 格式化字节大小为易读中文文件体积（B / KB / MB）。
   */
  function formatFileSize(bytes) {
    const n = Number(bytes || 0);
    if (!Number.isFinite(n) || n <= 0) return "0 B";
    if (n < 1024) return `${n} B`;
    if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
    return `${(n / (1024 * 1024)).toFixed(2)} MB`;
  }

  /**
   * 安全转义文本并将 {{placeholder}} 高亮渲染为彩色胶囊标签（零 XSS）。
   */
  function renderTextWithPlaceholders(text) {
    const raw = String(text ?? "");
    const re = /\{\{\s*([^{}]+?)\s*\}\}/g;
    let out = "";
    let lastIdx = 0;
    let match;
    while ((match = re.exec(raw)) !== null) {
      out += escapeHtml(raw.slice(lastIdx, match.index));
      out += `<span class="tpl-docx-ph">{{${escapeHtml(match[1].trim())}}}</span>`;
      lastIdx = re.lastIndex;
    }
    out += escapeHtml(raw.slice(lastIdx));
    return out;
  }

  /**
   * 按后端真实能力显隐专用收件目录面板，旧后端下优雅降级且不发 404 请求。
   */
  function applyTemplateInboxCapabilityUI() {
    const compatNote = document.getElementById("tpl-inbox-compat-note");
    const body = document.getElementById("tpl-inbox-body");
    const ok = Boolean(state.supportsTemplateInbox);
    if (compatNote) compatNote.classList.toggle("hidden", ok);
    if (body) body.classList.toggle("hidden", !ok);
  }

  /**
   * 同步「步骤 2：保存方式」下拉框，支持新建模板或升级指定已有模板为不可变新版本。
   */
  function syncTplSaveTargetOptions() {
    const sel = document.getElementById("tpl-save-target-select");
    if (!sel) return;
    const prev = state.editingTemplateId || sel.value || "";
    sel.innerHTML = '<option value="">新建为独立模板（v1）</option>';
    state.templates.forEach((t) => {
      const opt = document.createElement("option");
      opt.value = t.template_id;
      opt.textContent = `升级「${t.name}」为新版本（当前 v${t.version_no || 1} → v${(t.version_no || 1) + 1}）`;
      sel.appendChild(opt);
    });
    if (prev && state.templates.some((t) => t.template_id === prev)) {
      sel.value = prev;
    } else {
      sel.value = "";
    }
  }

  /**
   * 构建模板库卡片内的可辨识版式缩略图 HTML（Excel 真实合并迷你网格 / Word 迷你纸张骨架）。
   */
  function buildMiniThumbnailHtml(tpl) {
    const thumb = tpl.thumbnail;
    const ft = String(tpl.file_type || "xlsx").toLowerCase();
    const fallbackBadge = tpl.file_readable === false
      ? '<span class="tpl-card-thumb-fallback-tag">原件不可读</span>'
      : "";

    if (thumb && thumb.file_type === "docx") {
      const linesHtml = (thumb.lines || [])
        .map((ln) => `<div class="mini-docx-line">${renderTextWithPlaceholders(ln.text || "")}</div>`)
        .join("");
      let tblHtml = "";
      if (thumb.table && Array.isArray(thumb.table.headers) && thumb.table.headers.length) {
        const hdrCells = thumb.table.headers
          .map((h) => `<div class="mini-docx-tbl-cell">${escapeHtml(h)}</div>`)
          .join("");
        const emptyCells = thumb.table.headers
          .map(() => '<div class="mini-docx-tbl-cell">&nbsp;</div>')
          .join("");
        const footHtml = thumb.table.has_footer
          ? `<div class="mini-docx-tbl-foot">含表尾/签字 · 共 ${escapeHtml(thumb.table.row_count)} 行</div>`
          : "";
        tblHtml = `<div class="mini-docx-table"><div class="mini-docx-tbl-row mini-docx-tbl-hdr">${hdrCells}</div><div class="mini-docx-tbl-row">${emptyCells}</div>${footHtml}</div>`;
      }
      return `${fallbackBadge}<div class="mini-docx-paper"><div class="mini-docx-title">${escapeHtml(thumb.title || tpl.name)}</div>${linesHtml}${tblHtml}</div>`;
    }

    if (thumb && thumb.file_type === "xlsx" && Array.isArray(thumb.rows) && thumb.rows.length) {
      let bodyRows = "";
      thumb.rows.forEach((row) => {
        let cellsHtml = "";
        row.forEach((cell) => {
          if (cell.hidden_by_merge) return;
          const classes = [];
          if (cell.is_bold) classes.push("mc-bold");
          if (cell.has_border) classes.push("mc-border");
          if (cell.has_fill) classes.push("mc-fill");
          if (cell.is_formula) classes.push("mc-formula");
          if (cell.align_h === "center") classes.push("mc-center");
          const rs = cell.rowspan && cell.rowspan > 1 ? ` rowspan="${cell.rowspan}"` : "";
          const cs = cell.colspan && cell.colspan > 1 ? ` colspan="${cell.colspan}"` : "";
          const val = cell.is_formula ? "ƒx" : (cell.value || "");
          cellsHtml += `<td class="${classes.join(" ")}"${rs}${cs}>${escapeHtml(val)}</td>`;
        });
        bodyRows += `<tr>${cellsHtml}</tr>`;
      });
      return `${fallbackBadge}<div class="mini-xlsx-sheet"><table class="mini-xlsx-table"><tbody>${bodyRows}</tbody></table></div>`;
    }

    // 兼容旧后端未返回 thumbnail 时的轻量字段骨架兜底
    const spec = tpl.spec || {};
    const hdrLabels = (spec.header_fields || []).slice(0, 4).map((f) => f.label || f.field_key);
    const detLabels = (spec.detail_table?.columns || []).slice(0, 5).map((c) => c.label || c.field_key);
    if (ft === "docx") {
      return `<div class="mini-docx-paper"><div class="mini-docx-title">${escapeHtml(tpl.name)}</div><div class="mini-docx-line">${escapeHtml(hdrLabels.join(" · ") || "Word 模板")}</div>${detLabels.length ? `<div class="mini-docx-table"><div class="mini-docx-tbl-row mini-docx-tbl-hdr">${detLabels.map((d) => `<div class="mini-docx-tbl-cell">${escapeHtml(d)}</div>`).join("")}</div><div class="mini-docx-tbl-row">${detLabels.map(() => '<div class="mini-docx-tbl-cell">&nbsp;</div>').join("")}</div></div>` : ""}</div>`;
    }
    return `<div class="mini-xlsx-sheet"><table class="mini-xlsx-table"><tbody><tr><td colspan="${Math.max(detLabels.length, 4)}" class="mc-bold mc-center mc-fill">${escapeHtml(tpl.name)}</td></tr><tr>${(hdrLabels.length ? hdrLabels : ["表头字段"]).map((h) => `<td class="mc-border">${escapeHtml(h)}</td>`).join("")}</tr><tr class="mc-fill">${(detLabels.length ? detLabels : ["明细列"]).map((d) => `<td class="mc-bold mc-border">${escapeHtml(d)}</td>`).join("")}</tr></tbody></table></div>`;
  }

  /**
   * 渲染模板库卡片网格（支持名称/别称/说明实时搜索与 Excel/Word 格式筛选）。
   */
  function renderTemplateLibrary() {
    const grid = document.getElementById("tpl-library-grid");
    if (!grid) return;
    const kw = (state.templateSearchKeyword || "").trim().toLowerCase();
    const fmt = state.templateFormatFilter || "all";

    const filtered = state.templates.filter((t) => {
      if (fmt !== "all" && String(t.file_type || "").toLowerCase() !== fmt) return false;
      if (!kw) return true;
      const hay = [t.name, t.description, ...(t.aliases || [])].join(" ").toLowerCase();
      return hay.includes(kw);
    });

    if (!state.templates.length) {
      grid.innerHTML = `
        <div class="empty-state card" style="grid-column:1 / -1;padding:34px 18px;">
          <p style="margin-bottom:10px;">模板库暂时为空，添加一份 Excel 或 Word 模板后即可自动识别填表。</p>
          <button type="button" id="empty-add-tpl-btn" class="btn btn-primary">+ 添加模板</button>
        </div>`;
      document.getElementById("empty-add-tpl-btn")?.addEventListener("click", () => switchTemplateSubView("add", { resetEditor: true }));
      return;
    }

    if (!filtered.length) {
      grid.innerHTML = `
        <div class="empty-state card" style="grid-column:1 / -1;padding:28px 18px;">
          <p>未找到匹配「${escapeHtml(kw || fmt)}」的模板，试试清空搜索词或切换格式筛选。</p>
        </div>`;
      return;
    }

    grid.innerHTML = filtered
      .map((t) => {
        const isDocx = String(t.file_type || "").toLowerCase() === "docx";
        const fmtCls = isDocx ? "tpl-fmt-docx" : "tpl-fmt-xlsx";
        const fmtText = isDocx ? "Word" : "Excel";
        const modeText = t.ledger_mode === "continuous" ? "连续台账" : "单页凭证";
        const hdrCnt = t.header_count ?? (t.spec?.header_fields?.length || 0);
        const detCnt = t.detail_count ?? (t.spec?.detail_table?.enabled ? (t.spec?.detail_table?.columns?.length || 0) : 0);
        const verCnt = t.version_count || 1;
        return `
          <article class="tpl-card" data-tid="${escapeHtml(t.template_id)}">
            <div class="tpl-card-thumb" role="button" tabindex="0" aria-label="预览模板 ${escapeHtml(t.name)}">
              ${buildMiniThumbnailHtml(t)}
            </div>
            <div class="tpl-card-body">
              <div class="tpl-card-title-row">
                <h3 class="tpl-card-name">${escapeHtml(t.name)}</h3>
                <span class="tpl-fmt-badge ${fmtCls}">${fmtText}</span>
              </div>
              <div class="tpl-card-badges">
                <span class="tpl-ver-badge">v${escapeHtml(t.version_no || 1)}${verCnt > 1 ? ` · 共 ${escapeHtml(verCnt)} 版` : ""}</span>
                <span class="tpl-ver-badge">${escapeHtml(modeText)}</span>
              </div>
              <div class="tpl-card-meta">表头 ${escapeHtml(hdrCnt)} 项 · 明细 ${escapeHtml(detCnt)} 列${t.description ? ` · ${escapeHtml(t.description)}` : ""}</div>
              <div class="tpl-card-actions">
                <button type="button" class="btn btn-secondary btn-sm tpl-card-preview-btn" data-tid="${escapeHtml(t.template_id)}">预览版式</button>
                <button type="button" class="btn btn-primary btn-sm tpl-card-use-btn" data-tid="${escapeHtml(t.template_id)}">直接使用</button>
              </div>
            </div>
          </article>`;
      })
      .join("");

    grid.querySelectorAll(".tpl-card").forEach((card) => {
      const tid = card.dataset.tid;
      const tplObj = state.templates.find((x) => x.template_id === tid);
      const openFn = () => openTemplatePreviewModal(tid);
      const thumb = card.querySelector(".tpl-card-thumb");
      const nameEl = card.querySelector(".tpl-card-name");
      if (thumb) {
        thumb.onclick = openFn;
        thumb.onkeydown = (ev) => {
          if (ev.key === "Enter" || ev.key === " ") {
            ev.preventDefault();
            openFn();
          }
        };
      }
      if (nameEl) nameEl.onclick = openFn;
      card.querySelector(".tpl-card-preview-btn").onclick = openFn;
      card.querySelector(".tpl-card-use-btn").onclick = () => useTemplateInChat(tplObj);
    });
  }

  /**
   * 渲染单个 Excel 工作表的真实合并布局网格 HTML（支持绑定标签高亮）。
   */
  function buildExcelSheetTableHtml(sheet) {
    if (!sheet || !Array.isArray(sheet.rows)) {
      return '<div class="empty-state"><p>暂无可预览单元格。</p></div>';
    }
    const letters = sheet.col_letters || [];
    let headHtml = '<tr><th class="tpl-col-hdr" style="width:36px;">#</th>';
    letters.forEach((lt) => { headHtml += `<th class="tpl-col-hdr">${escapeHtml(lt)}</th>`; });
    headHtml += "</tr>";

    let bodyHtml = "";
    sheet.rows.forEach((row, rIdx) => {
      bodyHtml += `<tr><td class="tpl-row-hdr num-text">${rIdx + 1}</td>`;
      row.forEach((cell) => {
        if (cell.hidden_by_merge) return;
        const cls = ["tpl-x-cell"];
        if (cell.has_border) cls.push("xc-border");
        if (cell.is_bold) cls.push("xc-bold");
        if (cell.has_fill) cls.push("xc-fill");
        if (cell.is_formula) cls.push("xc-formula");
        if (cell.align_h === "center") cls.push("xc-center");
        if (cell.align_h === "right") cls.push("xc-right");
        let badgeHtml = "";
        if (cell.binding_tag) {
          const isHdr = String(cell.binding_tag).startsWith("header:");
          const lbl = String(cell.binding_tag).replace(/^(header|detail):/, "");
          cls.push(isHdr ? "xc-bound-header" : "xc-bound-detail");
          badgeHtml = `<span class="tpl-bind-chip ${isHdr ? "tpl-bind-hdr" : "tpl-bind-det"}">${isHdr ? "表头" : "明细"}:${escapeHtml(lbl)}</span>`;
        }
        const rs = cell.rowspan && cell.rowspan > 1 ? ` rowspan="${cell.rowspan}"` : "";
        const cs = cell.colspan && cell.colspan > 1 ? ` colspan="${cell.colspan}"` : "";
        bodyHtml += `<td class="${cls.join(" ")}"${rs}${cs} title="${escapeHtml(cell.coord || "")}">${escapeHtml(cell.value || "")}${badgeHtml}</td>`;
      });
      bodyHtml += "</tr>";
    });
    const note = (sheet.total_rows > sheet.preview_rows || sheet.total_cols > sheet.preview_cols)
      ? `<p class="muted" style="margin:6px 2px 0;">原表共 ${escapeHtml(sheet.total_rows)} 行 × ${escapeHtml(sheet.total_cols)} 列，当前预览前 ${escapeHtml(sheet.preview_rows)} 行 × ${escapeHtml(sheet.preview_cols)} 列（含 ${escapeHtml(sheet.merged_count || 0)} 处合并区）。</p>`
      : `<p class="muted" style="margin:6px 2px 0;">共 ${escapeHtml(sheet.total_rows)} 行 × ${escapeHtml(sheet.total_cols)} 列 · 合并区 ${escapeHtml(sheet.merged_count || 0)} 处（琥珀底为公式保护格，青框为表头绑定格，蓝底为明细列标题）。</p>`;
    return `<div class="tpl-excel-wrap"><table class="tpl-excel-table"><thead>${headHtml}</thead><tbody>${bodyHtml}</tbody></table></div>${note}`;
  }

  /**
   * 在任意容器内渲染完整模板版式预览（Excel 多工作表合并网格 / Word 段落表格真序纸张）。
   */
  function renderLayoutPreviewInto(container, layoutPreview, warningText = null) {
    if (!container) return;
    if (!layoutPreview) {
      container.innerHTML = '<div class="empty-state"><p>暂无版式预览数据。</p></div>';
      return;
    }
    const warnHtml = warningText
      ? `<div class="alert-box" style="margin:0 0 10px;">${escapeHtml(warningText)}</div>`
      : (layoutPreview.warning ? `<div class="alert-box" style="margin:0 0 10px;">${escapeHtml(layoutPreview.warning)}</div>` : "");

    if (layoutPreview.file_type === "docx") {
      const blocks = layoutPreview.blocks || [];
      if (!blocks.length) {
        container.innerHTML = `${warnHtml}<div class="empty-state"><p>Word 模板暂未检测到文本段落或表格。</p></div>`;
        return;
      }
      const inner = blocks
        .map((blk) => {
          if (blk.kind === "paragraph") {
            const alignStyle = blk.align === "center" ? "text-align:center;" : (blk.align === "right" ? "text-align:right;" : "");
            if (blk.is_heading) {
              return `<div class="tpl-docx-heading" style="${alignStyle}">${renderTextWithPlaceholders(blk.text || "")}</div>`;
            }
            return `<p class="tpl-docx-para" style="${alignStyle}">${renderTextWithPlaceholders(blk.text || "")}</p>`;
          }
          if (blk.kind === "table") {
            const tag = `表格 #${(blk.table_index ?? 0) + 1}（共 ${escapeHtml(blk.row_count)} 行 × ${escapeHtml(blk.col_count)} 列${blk.is_bound_detail_table ? " · 已绑定明细表" : ""}）`;
            const rowsHtml = (blk.rows || [])
              .map((row) => {
                const isHdr = row.some((c) => c.is_header_row);
                const isSample = row.some((c) => c.is_sample_row);
                const rowCls = isHdr ? "wd-hdr-row" : (isSample ? "wd-sample-row" : "");
                const tds = row
                  .map((c) => {
                    const cs = c.colspan && c.colspan > 1 ? ` colspan="${c.colspan}"` : "";
                    const cellContent = c.text ? renderTextWithPlaceholders(c.text) : (isSample ? '<span class="muted">（数据样例行）</span>' : "&nbsp;");
                    return `<td${cs}>${cellContent}</td>`;
                  })
                  .join("");
                return `<tr class="${rowCls}">${tds}</tr>`;
              })
              .join("");
            return `<div><div class="tpl-docx-table-tag">${escapeHtml(tag)}</div><div class="tpl-docx-tbl-wrap"><table class="tpl-docx-table"><tbody>${rowsHtml}</tbody></table></div></div>`;
          }
          return "";
        })
        .join("");
      container.innerHTML = `${warnHtml}<div class="tpl-docx-paper">${inner}</div>`;
      return;
    }

    // Excel：支持多工作表标签切换
    const sheets = layoutPreview.sheets || [];
    if (!sheets.length) {
      container.innerHTML = `${warnHtml}<div class="empty-state"><p>Excel 模板不包含可预览工作表。</p></div>`;
      return;
    }
    const tabsHtml = sheets.length > 1
      ? `<div class="tpl-sheet-tabs" role="tablist">${sheets.map((s, idx) => `<button type="button" class="tpl-sheet-tab ${idx === 0 ? "active" : ""}" data-sidx="${idx}">${escapeHtml(s.name)}</button>`).join("")}</div>`
      : `<div class="muted" style="margin-bottom:6px;">工作表：<strong>${escapeHtml(sheets[0].name)}</strong></div>`;
    container.innerHTML = `${warnHtml}${tabsHtml}<div class="tpl-excel-host">${buildExcelSheetTableHtml(sheets[0])}</div>`;

    if (sheets.length > 1) {
      const host = container.querySelector(".tpl-excel-host");
      container.querySelectorAll(".tpl-sheet-tab").forEach((btn) => {
        btn.onclick = () => {
          const i = Number(btn.dataset.sidx || 0);
          container.querySelectorAll(".tpl-sheet-tab").forEach((b) => b.classList.toggle("active", b === btn));
          if (host) host.innerHTML = buildExcelSheetTableHtml(sheets[i]);
        };
      });
    }
  }

  /**
   * 切换模板中心子视图：template library（默认）与 add/edit（双入口添加/绑定升级）。
   */
  function switchTemplateSubView(subView, { resetEditor = false, titleText = null } = {}) {
    state.templateSubView = subView === "add" ? "add" : "library";
    const isAdd = state.templateSubView === "add";
    document.getElementById("tpl-library-view")?.classList.toggle("hidden", isAdd);
    document.getElementById("tpl-add-view")?.classList.toggle("hidden", !isAdd);
    if (!isAdd) {
      // 返回模板库时清空添加/扫描页残留的反馈横幅，避免误导用户
      setFeedbackBanner("tpl-feedback", "");
      return;
    }

    const titleEl = document.getElementById("tpl-add-view-title");
    if (titleEl) titleEl.textContent = titleText || (state.editingTemplateId ? "调整模板绑定与升级新版本" : "添加模板与字段绑定");

    if (resetEditor) {
      state.editingTemplateId = null;
      state.scannedTemplate = null;
      document.getElementById("tpl-name-input").value = "";
      document.getElementById("tpl-aliases-input").value = "";
      document.getElementById("tpl-desc-input").value = "";
      document.getElementById("tpl-warnings")?.classList.add("hidden");
      document.getElementById("tpl-duplicate-box")?.classList.add("hidden");
      document.getElementById("tpl-scan-source-meta")?.classList.add("hidden");
      document.getElementById("tpl-preview-download-link")?.classList.add("hidden");
      document.getElementById("tpl-save-status")?.classList.add("hidden");
      document.getElementById("tpl-preview-box").innerHTML = '<div class="empty-state"><p>请在上方上传文件，或从专用收件目录选取/粘贴路径后预览完整版式。</p></div>';
      document.getElementById("tpl-header-bindings").innerHTML = "";
      document.getElementById("tpl-detail-bindings").innerHTML = "";
      syncTplSaveTargetOptions();
    }
    applyTemplateInboxCapabilityUI();
    if (state.supportsTemplateInbox) {
      refreshTemplateInbox().catch((err) => showToast("读取专用收件目录失败：" + err.message, "error"));
    }
  }

  /**
   * 刷新专用收件目录文件清单，展示重复 SHA 标签与不安全链接跳过计数。
   */
  async function refreshTemplateInbox() {
    if (!state.supportsTemplateInbox) {
      applyTemplateInboxCapabilityUI();
      return;
    }
    const listBox = document.getElementById("tpl-inbox-file-list");
    const pathEl = document.getElementById("tpl-inbox-dir-path");
    const unsafeNote = document.getElementById("tpl-inbox-unsafe-note");
    try {
      const data = await apiFetch("/api/templates/inbox");
      state.inboxData = data;
      if (pathEl) pathEl.textContent = data.inbox_dir || "";
      if (unsafeNote) {
        if ((data.skipped_unsafe_count || 0) > 0) {
          unsafeNote.textContent = `安全提示：已自动跳过 ${data.skipped_unsafe_count} 个符号链接 / 目录联接 / 重解析点，未读取其内容。`;
          unsafeNote.classList.remove("hidden");
        } else {
          unsafeNote.classList.add("hidden");
        }
      }
      if (!listBox) return;
      const files = data.files || [];
      if (!files.length) {
        listBox.innerHTML = `<div class="empty-state" style="padding:14px;"><p>收件目录当前为空。将 <strong>.xlsx</strong> 或 <strong>.docx</strong> 文件复制到上方目录后，点击「刷新目录」即可选取（原件不会被修改或删除）。</p></div>`;
        return;
      }
      listBox.innerHTML = files
        .map((f) => {
          const isDocx = f.file_type === "docx";
          const dupHtml = (f.duplicate_templates && f.duplicate_templates.length)
            ? `<span class="data-badge badge-revision">库中已存在：${escapeHtml(f.duplicate_templates.map((d) => `${d.name} v${d.version_no}`).join("、"))}</span>`
            : "";
          return `
            <div class="tpl-inbox-item">
              <div class="tpl-inbox-item-info">
                <div class="tpl-inbox-item-name">${escapeHtml(f.rel_path || f.filename)}</div>
                <div class="tpl-inbox-item-meta">
                  <span class="tpl-fmt-badge ${isDocx ? "tpl-fmt-docx" : "tpl-fmt-xlsx"}">${isDocx ? "Word" : "Excel"}</span>
                  <span class="num-text">${escapeHtml(formatFileSize(f.size_bytes))}</span>
                  <span class="num-text">${escapeHtml(formatShortTime(f.modified_at))}</span>
                  ${dupHtml}
                </div>
              </div>
              <button type="button" class="btn btn-primary btn-sm tpl-inbox-pick-btn" data-rel="${escapeHtml(f.rel_path || f.filename)}">预览选用</button>
            </div>`;
        })
        .join("");
      listBox.querySelectorAll(".tpl-inbox-pick-btn").forEach((btn) => {
        btn.onclick = () => scanTemplateFromInbox(btn.dataset.rel);
      });
    } catch (err) {
      if (listBox) listBox.innerHTML = `<div class="empty-state"><p>读取收件目录失败：${escapeHtml(err.message)}</p></div>`;
      throw err;
    }
  }

  /**
   * 复制专用收件目录绝对路径（兼容无 navigator.clipboard 的非 HTTPS/受限环境，零 window.alert）。
   */
  async function copyInboxDirPath() {
    const dirText = (state.inboxData?.inbox_dir || document.getElementById("tpl-inbox-dir-path")?.textContent || "").trim();
    if (!dirText || dirText === "加载中...") {
      showToast("尚未获取到收件目录路径，请先点击刷新目录", "warning");
      return;
    }
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(dirText);
        showToast("已复制收件目录路径", "success");
        return;
      }
    } catch {
      // 降级到临时 textarea 复制，兼容旧式或无权限上下文
    }
    const ta = document.createElement("textarea");
    ta.value = dirText;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    let ok = false;
    try {
      ok = document.execCommand("copy");
    } catch {
      ok = false;
    }
    ta.remove();
    if (ok) {
      showToast("已复制收件目录路径", "success");
    } else {
      showToast("未能自动复制，请手动选中路径文本复制", "info", 4000);
    }
  }

  /**
   * 调用服务端安全校验接口扫描专用收件目录内的模板文件（附带 CSRF 自定义头）。
   */
  async function scanTemplateFromInbox(pathStr) {
    const cleaned = String(pathStr || "").trim();
    if (!cleaned) {
      setFeedbackBanner("tpl-feedback", "请从列表点击文件，或粘贴收件目录内的文件路径。", "warning");
      return;
    }
    try {
      const scan = await apiFetch("/api/templates/scan-inbox", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-FormAgent-Request": "1",
        },
        body: JSON.stringify({ path: cleaned }),
      });
      applyScanResultToEditor(scan, `来源：专用收件目录只读副本（${scan.inbox_source_path || cleaned}）· 原件未被修改或删除`);
      setFeedbackBanner("tpl-feedback", "已从收件目录生成只读封存副本并完成扫描预览，请核对后显式点击「确认保存为新版本」。", "success");
    } catch (err) {
      setFeedbackBanner("tpl-feedback", "收件目录扫描被拒绝：" + err.message, "error");
      showToast(err.message, "error", 5200);
    }
  }

  /**
   * 将扫描接口（上传或收件目录）返回的完整结果填充至预览区、查重提示与步骤 2 绑定表单。
   */
  function applyScanResultToEditor(scan, sourceNote) {
    state.scannedTemplate = scan;
    state.editingTemplateId = null;
    syncTplSaveTargetOptions();

    const metaEl = document.getElementById("tpl-scan-source-meta");
    if (metaEl) {
      metaEl.textContent = sourceNote || "";
      metaEl.classList.toggle("hidden", !sourceNote);
    }

    const wb = document.getElementById("tpl-warnings");
    if (scan.warnings?.length) {
      wb.classList.remove("hidden");
      wb.innerHTML = "<strong>结构预警：</strong><ul>" + scan.warnings.map((w) => `<li>${escapeHtml(w)}</li>`).join("") + "</ul>";
    } else {
      wb.classList.add("hidden");
    }

    // 同内容 SHA-256 重复检测提示，支持一键选择升级为现有模板新版本或改名新建
    const dupBox = document.getElementById("tpl-duplicate-box");
    const shaDups = scan.duplicate_matches?.by_sha256 || [];
    if (dupBox) {
      if (shaDups.length) {
        const first = shaDups[0];
        dupBox.innerHTML = `<div><strong>检测到相同内容模板：</strong>库中已存在内容完全一致的模板「${escapeHtml(first.name)}（v${escapeHtml(first.version_no)}）」。为防静默覆盖，请选择以下操作：</div>
          <div class="tpl-dup-actions">
            <button type="button" id="tpl-dup-upgrade-btn" class="btn btn-secondary btn-sm">作为「${escapeHtml(first.name)}」的新版本 v${escapeHtml((first.version_no || 1) + 1)} 升级</button>
            <button type="button" id="tpl-dup-new-btn" class="btn btn-ghost btn-sm">改名另存为新模板</button>
          </div>`;
        dupBox.classList.remove("hidden");
        document.getElementById("tpl-dup-upgrade-btn").onclick = () => {
          state.editingTemplateId = first.template_id;
          syncTplSaveTargetOptions();
          document.getElementById("tpl-name-input").value = first.name;
          showToast(`已切换为升级「${first.name}」新版本`, "info");
        };
        document.getElementById("tpl-dup-new-btn").onclick = () => {
          state.editingTemplateId = null;
          syncTplSaveTargetOptions();
          document.getElementById("tpl-name-input").focus();
        };
      } else {
        dupBox.classList.add("hidden");
      }
    }

    // 渲染完整版式预览（兼容旧版 scan 结果仅含 excel_grids 的情形）
    const pb = document.getElementById("tpl-preview-box");
    if (scan.layout_preview) {
      renderLayoutPreviewInto(pb, scan.layout_preview);
    } else if (scan.file_type === "xlsx") {
      const sh = scan.sheet_names[0];
      const grid = (scan.excel_grids && scan.excel_grids[sh]) || [];
      let html = `<p class="preview-meta">工作表：<strong>${escapeHtml(sh)}</strong></p><div class="tpl-excel-wrap"><table class="tpl-excel-table"><tbody>`;
      grid.forEach((r) => { html += "<tr>" + r.map((c) => `<td class="tpl-x-cell ${c.is_formula ? "xc-formula" : ""}">${escapeHtml(c.value || "")}</td>`).join("") + "</tr>"; });
      pb.innerHTML = html + "</tbody></table></div>";
    } else {
      pb.innerHTML = `<div class="empty-state"><p>Word 占位符：${escapeHtml((scan.word_placeholders || []).join("、") || "无")}</p></div>`;
    }

    const sp = scan.suggested_spec;
    document.getElementById("tpl-ledger-mode").value = sp.ledger_mode;
    document.getElementById("tpl-start-row").value = sp.detail_table.start_row || 7;
    document.getElementById("tpl-max-rows").value = sp.detail_table.max_rows ?? "";
    renderBindingRows("tpl-header-bindings", sp.header_fields, true);
    renderBindingRows("tpl-detail-bindings", sp.detail_table.columns, false);
    document.getElementById("tpl-preview-download-link")?.classList.add("hidden");
    document.getElementById("tpl-save-status")?.classList.add("hidden");
  }

  /**
   * 从预览弹窗载入指定模板规格进入步骤 2「调整绑定与试填」升级模式。
   */
  function loadTemplateIntoEditorForUpgrade(pvData) {
    if (!pvData || !pvData.spec) return;
    const verEntry = (pvData.versions || []).find((v) => v.version_id === pvData.version_id) || (pvData.versions || [])[0];
    const archivedPath = verEntry?.orig_file_path || state.templates.find((t) => t.template_id === pvData.template_id)?.orig_file_path || "";
    const clonedSpec = JSON.parse(JSON.stringify(pvData.spec));
    closeTemplatePreviewModal();
    switchTemplateSubView("add", { titleText: `调整「${pvData.name}」绑定并升级新版本` });
    state.editingTemplateId = pvData.template_id;
    state.scannedTemplate = {
      file_type: pvData.file_type,
      orig_file_sha256: pvData.orig_file_sha256,
      archived_path: archivedPath,
      sheet_names: clonedSpec.detail_table?.sheet_name ? [clonedSpec.detail_table.sheet_name] : [],
      suggested_spec: clonedSpec,
      layout_preview: pvData.layout_preview || null,
      warnings: pvData.warning ? [pvData.warning] : [],
    };
    syncTplSaveTargetOptions();
    document.getElementById("tpl-name-input").value = pvData.name || "";
    document.getElementById("tpl-aliases-input").value = (pvData.aliases || []).join(", ");
    document.getElementById("tpl-desc-input").value = pvData.description || "";
    document.getElementById("tpl-ledger-mode").value = clonedSpec.ledger_mode || "voucher";
    document.getElementById("tpl-start-row").value = clonedSpec.detail_table?.start_row || 7;
    document.getElementById("tpl-max-rows").value = clonedSpec.detail_table?.max_rows ?? "";
    renderBindingRows("tpl-header-bindings", clonedSpec.header_fields || [], true);
    renderBindingRows("tpl-detail-bindings", clonedSpec.detail_table?.columns || [], false);
    const metaEl = document.getElementById("tpl-scan-source-meta");
    if (metaEl) {
      metaEl.textContent = `当前基于「${pvData.name}」v${pvData.version_no} 调整；保存后将新增不可变版本，历史版本保持不变。`;
      metaEl.classList.remove("hidden");
    }
    document.getElementById("tpl-duplicate-box")?.classList.add("hidden");
    renderLayoutPreviewInto(document.getElementById("tpl-preview-box"), pvData.layout_preview, pvData.warning);
  }

  /**
   * 打开已保存模板的版式预览与版本管理弹窗（旧后端不支持 preview 接口时优雅回退字段视图）。
   */
  async function openTemplatePreviewModal(templateId, versionId = null) {
    const modal = document.getElementById("tpl-preview-modal");
    const backdrop = document.getElementById("tpl-preview-modal-backdrop");
    if (!modal || !backdrop) return;

    const listHit = state.templates.find((t) => t.template_id === templateId);
    if (!state.supportsTemplatePreview) {
      // 旧后端兼容：不发 /preview 请求，直接基于列表内 spec 展示清晰字段结构视图与「使用此模板填表」
      if (!listHit) return showToast("未找到模板信息", "error");
      const hdrs = (listHit.spec?.header_fields || []).map((f) => `<span class="tpl-docx-ph">${escapeHtml(f.label)}</span>`).join(" ");
      const cols = (listHit.spec?.detail_table?.columns || []).map((c) => `<th>${escapeHtml(c.label)}</th>`).join("");
      modal.innerHTML = `
        <div class="tpl-modal-head">
          <h3>${escapeHtml(listHit.name)} <span class="tpl-ver-badge">v${escapeHtml(listHit.version_no || 1)}</span></h3>
          <div class="tpl-modal-head-actions">
            <button type="button" id="tpl-modal-use-btn" class="btn btn-primary btn-sm">使用此模板填表</button>
            <button type="button" id="tpl-modal-close-btn" class="btn btn-ghost btn-sm">关闭 (Esc)</button>
          </div>
        </div>
        <div class="alert-box" style="margin:0;">当前运行中的后台服务暂未加载完整版式预览接口，已展示字段结构视图；重启加载新版服务后即可查看真实 Excel/Word 布局。</div>
        <div class="tpl-modal-body" style="padding-top:8px;">
          <p class="muted"><strong>表头字段：</strong>${hdrs || "无"}</p>
          ${cols ? `<div class="table-wrap"><table><thead><tr>${cols}</tr></thead></table></div>` : ""}
        </div>`;
      modal.classList.remove("hidden");
      backdrop.classList.remove("hidden");
      document.getElementById("tpl-modal-close-btn").onclick = closeTemplatePreviewModal;
      document.getElementById("tpl-modal-use-btn").onclick = () => useTemplateInChat(listHit);
      return;
    }

    try {
      const qs = versionId ? `?version_id=${encodeURIComponent(versionId)}` : "";
      const pv = await apiFetch(`/api/templates/${encodeURIComponent(templateId)}/preview${qs}`);
      state.modalPreviewData = pv;
      const isDocx = String(pv.file_type || "").toLowerCase() === "docx";
      const versions = pv.versions || [];
      const verOptions = versions
        .map((v) => `<option value="${escapeHtml(v.version_id)}" ${v.version_id === pv.version_id ? "selected" : ""}>v${escapeHtml(v.version_no)}${v.is_current ? "（当前）" : ""}</option>`)
        .join("");
      const verRows = versions
        .map((v) => `<tr><td class="num-text">v${escapeHtml(v.version_no)}${v.is_current ? ' <span class="tpl-fmt-badge tpl-fmt-xlsx">当前</span>' : ""}</td><td class="num-text">${escapeHtml(formatShortTime(v.created_at))}</td><td class="num-text">${escapeHtml(v.header_count)} / ${escapeHtml(v.detail_count)}</td><td class="num-text" title="${escapeHtml(v.orig_file_sha256 || "")}">${escapeHtml(String(v.orig_file_sha256 || "").slice(0, 12))}…</td><td class="num-text">${escapeHtml(v.schema_compatibility_key || "-")}</td></tr>`)
        .join("");

      modal.innerHTML = `
        <div class="tpl-modal-head">
          <h3>
            <span>${escapeHtml(pv.name)}</span>
            <span class="tpl-fmt-badge ${isDocx ? "tpl-fmt-docx" : "tpl-fmt-xlsx"}">${isDocx ? "Word" : "Excel"}</span>
            <select id="tpl-modal-version-select" style="width:auto;margin:0;padding:4px 8px;font-size:12px;">${verOptions}</select>
          </h3>
          <div class="tpl-modal-head-actions">
            <button type="button" id="tpl-modal-use-btn" class="btn btn-primary btn-sm">使用此模板填表</button>
            <button type="button" id="tpl-modal-edit-btn" class="btn btn-secondary btn-sm">调整绑定与试填</button>
            <button type="button" id="tpl-modal-ver-btn" class="btn btn-ghost btn-sm">版本管理</button>
            <button type="button" id="tpl-modal-close-btn" class="btn btn-ghost btn-sm">关闭 (Esc)</button>
          </div>
        </div>
        <div id="tpl-modal-ver-panel" class="tpl-ver-panel hidden">
          <div class="muted" style="margin-bottom:6px;">不可变历史版本清单（共 ${escapeHtml(versions.length)} 版）：</div>
          <table><thead><tr><th>版本</th><th>创建时间</th><th>表头/明细数</th><th>SHA-256 摘要</th><th>口径兼容性指纹</th></tr></thead><tbody>${verRows}</tbody></table>
        </div>
        <div id="tpl-modal-preview-body" class="tpl-modal-body"></div>`;
      modal.classList.remove("hidden");
      backdrop.classList.remove("hidden");

      renderLayoutPreviewInto(document.getElementById("tpl-modal-preview-body"), pv.layout_preview, pv.warning);
      document.getElementById("tpl-modal-close-btn").onclick = closeTemplatePreviewModal;
      document.getElementById("tpl-modal-use-btn").onclick = () => useTemplateInChat(pv);
      document.getElementById("tpl-modal-edit-btn").onclick = () => loadTemplateIntoEditorForUpgrade(pv);
      document.getElementById("tpl-modal-ver-btn").onclick = () => {
        document.getElementById("tpl-modal-ver-panel")?.classList.toggle("hidden");
      };
      document.getElementById("tpl-modal-version-select").onchange = (ev) => {
        openTemplatePreviewModal(templateId, ev.target.value);
      };
    } catch (err) {
      showToast("加载模板预览失败：" + err.message, "error");
    }
  }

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

  // ==================== 【块 6.5】Apple 日历/健康风格台账宽面板、趋势图、排行条与分步续记 ====================
  /**
   * 将 Date 对象格式化为本地 YYYY-MM-DD（用于本月/近30天/上月分段计算，避免 UTC 时区偏移）。
   */
  function formatLocalYmd(d) {
    const y = d.getFullYear();
    const m = String(d.getMonth() + 1).padStart(2, "0");
    const day = String(d.getDate()).padStart(2, "0");
    return `${y}-${m}-${day}`;
  }

  /**
   * 返回某年某月的起止 YYYY-MM-DD（monthIndex 为 0 基）。
   */
  function getMonthBounds(year, monthIndex) {
    const start = new Date(year, monthIndex, 1);
    const end = new Date(year, monthIndex + 1, 0);
    return { date_from: formatLocalYmd(start), date_to: formatLocalYmd(end) };
  }

  /**
   * 根据当前时间分段控件计算基准起止日期（全部 / 本月 / 近30天 / 上月 / 自定义）。
   */
  function resolveTimeRangeBounds() {
    const range = state.ledgerTimeRange || "all";
    const now = new Date();
    if (range === "this_month") {
      return getMonthBounds(now.getFullYear(), now.getMonth());
    }
    if (range === "last_month") {
      return getMonthBounds(now.getFullYear(), now.getMonth() - 1);
    }
    if (range === "last_30d") {
      const start = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 29);
      return { date_from: formatLocalYmd(start), date_to: formatLocalYmd(now) };
    }
    if (range === "custom") {
      return {
        date_from: document.getElementById("query-date-from")?.value || null,
        date_to: document.getElementById("query-date-to")?.value || null,
      };
    }
    return { date_from: null, date_to: null };
  }

  /**
   * 判断模板是否声明了金额或单价语义列（用于无金额模板自动切为笔数统计）。
   */
  function templateHasAmountField(tpl) {
    if (!tpl || !tpl.spec || !tpl.spec.detail_table?.enabled) return false;
    return (tpl.spec.detail_table.columns || []).some(
      (c) => c.semantic_role === "amount" || c.semantic_role === "unit_price"
    );
  }

  /**
   * 判断模板是否声明了计量单位列或固定单位（无单位列时隐藏「未标单位」干扰标签）。
   */
  function templateHasUnitField(tpl) {
    if (!tpl || !tpl.spec || !tpl.spec.detail_table?.enabled) return false;
    const cols = tpl.spec.detail_table.columns || [];
    const qCol = cols.find((c) => c.semantic_role === "quantity");
    return Boolean(cols.some((c) => c.semantic_role === "unit") || (qCol && qCol.unit));
  }

  /**
   * 自适应选取分类排行分组字段（严禁硬编码模板名）：
   * 优先明细 material_or_item → 其次表头 subject → 最后首个文本字段。
   */
  function pickLedgerCategoryField(tpl) {
    if (!tpl || !tpl.spec) return null;
    const cols = tpl.spec.detail_table?.enabled ? (tpl.spec.detail_table.columns || []) : [];
    const hdrs = tpl.spec.header_fields || [];
    const matCol = cols.find((c) => c.semantic_role === "material_or_item");
    if (matCol) return { field_key: matCol.field_key, label: matCol.label || matCol.field_key, scope: "detail" };
    const subjHdr = hdrs.find((h) => h.semantic_role === "subject");
    if (subjHdr) return { field_key: subjHdr.field_key, label: subjHdr.label || subjHdr.field_key, scope: "header" };
    const firstTextCol = cols.find((c) => c.field_type === "text" && !c.is_formula_col);
    if (firstTextCol) return { field_key: firstTextCol.field_key, label: firstTextCol.label || firstTextCol.field_key, scope: "detail" };
    const firstTextHdr = hdrs.find((h) => h.field_type === "text");
    if (firstTextHdr) return { field_key: firstTextHdr.field_key, label: firstTextHdr.label || firstTextHdr.field_key, scope: "header" };
    return null;
  }

  /**
   * 构建基础查询规格（不含图表日期点击与分类点击联动），供趋势柱图与分类排行保留完整可点兄弟项。
   */
  function buildBaseQuerySpec(groupByField = null) {
    const tid = document.getElementById("query-template-select")?.value || "";
    if (!tid) throw new Error("请先选择台账模板");
    const bounds = resolveTimeRangeBounds();
    const ck = document.getElementById("query-custom-key")?.value?.trim() || "";
    const cv = document.getElementById("query-custom-val")?.value?.trim() || "";
    const src = document.getElementById("query-source-type")?.value || "";
    const kw = document.getElementById("query-keyword")?.value?.trim() || "";
    const filters = [];
    if (ck && cv) filters.push({ field_key: ck, op: "contains", value: cv });
    return {
      template_id: tid,
      view_mode: "line_items",
      date_from: bounds.date_from,
      date_to: bounds.date_to,
      source_types: src ? [src] : [],
      keyword: kw || null,
      field_filters: filters,
      group_by_field: groupByField || null,
      page: 1,
      page_size: 500,
    };
  }

  /**
   * 趋势图专用查询规格：含时间范围 + 已选分类 + 高级筛选，但不含图表选中日期，
   * 保证选中某一分类后趋势图只反映该分类的真实日/月分布，且各日期柱仍可切换。
   */
  function buildTrendQuerySpec() {
    const base = buildBaseQuerySpec(null);
    if (state.ledgerSelectedCategory) {
      base.field_filters = [
        ...base.field_filters,
        {
          field_key: state.ledgerSelectedCategory.field_key,
          op: "eq",
          value: state.ledgerSelectedCategory.value,
        },
      ];
    }
    return base;
  }

  /**
   * 分类排行专用查询规格：含时间范围 + 已选日期 + 高级筛选，但不含已选分类，
   * 保留同一时间/日期下其他全部分类以便一键切换对比。
   */
  function buildRankingQuerySpec(catField) {
    const base = buildBaseQuerySpec(catField ? catField.field_key : null);
    if (state.ledgerSelectedDate) {
      base.date_from = state.ledgerSelectedDate.dateFrom;
      base.date_to = state.ledgerSelectedDate.dateTo;
    }
    return base;
  }

  /**
   * 判断模板是否在表头或明细配置了业务编码（business_key），用于续记时判断是否具备可靠去重/冲突检测能力。
   */
  function templateHasBusinessKey(tpl) {
    if (!tpl || !tpl.spec) return false;
    const h = (tpl.spec.header_fields || []).some((f) => f.semantic_role === "business_key");
    const d = tpl.spec.detail_table?.enabled
      ? (tpl.spec.detail_table.columns || []).some((c) => c.semantic_role === "business_key")
      : false;
    return h || d;
  }

  /**
   * 汇总、日期清单、明细表与「导出筛选报表」100% 共用的唯一权威查询规格。
   */
  function buildCurrentQuerySpec(viewModeOverride = null) {
    const base = buildBaseQuerySpec(null);
    if (viewModeOverride) base.view_mode = viewModeOverride;
    if (state.ledgerSelectedDate) {
      base.date_from = state.ledgerSelectedDate.dateFrom;
      base.date_to = state.ledgerSelectedDate.dateTo;
    }
    if (state.ledgerSelectedCategory) {
      base.field_filters = [
        ...base.field_filters,
        {
          field_key: state.ledgerSelectedCategory.field_key,
          op: "eq",
          value: state.ledgerSelectedCategory.value,
        },
      ];
    }
    return base;
  }

  /**
   * 格式化紧凑金额刻度标签（如 12000 → 1.2万），保证图表 Y 轴与柱顶清爽不拥挤。
   */
  function formatCompactNumber(val) {
    const n = Number(val);
    if (!Number.isFinite(n)) return "";
    if (Math.abs(n) >= 10000) return `${(n / 10000).toFixed(n % 10000 === 0 ? 0 : 1)}万`;
    return Number.isInteger(n) ? String(n) : n.toFixed(1);
  }

  /**
   * 渲染宽面板左侧核心摘要（严格执行：缺价不计零、不兼容版本不强合、无金额自动切笔数）。
   */
  function renderLedgerHeroSummary(res, tpl) {
    const box = document.getElementById("ledger-hero-summary");
    if (!box) return;
    const sum = res?.summary || {};
    const recCnt = Number(sum.distinct_record_count || 0);
    const itemCnt = Number(sum.matched_item_count || 0);
    const missingRows = Number(sum.missing_price_rows || 0);
    const hasAmtCol = templateHasAmountField(tpl);
    const incompat = Boolean(res?.has_incompatible_versions);
    const knownAmt = sum.matched_total_amount;
    const unitAggs = templateHasUnitField(tpl)
      ? (sum.unit_aggregates || [])
      : (sum.unit_aggregates || []).filter((u) => u.unit && u.unit !== "未标单位");

    if (!res || !res.has_records || recCnt === 0) {
      box.innerHTML = `
        <div class="ledger-stat-eyebrow">${escapeHtml(tpl?.name || "当前台账")}</div>
        <div class="ledger-stat-value num-text">暂无记录</div>
        <div class="ledger-stat-sub">当前筛选条件下没有已确认单据，可通过对话录入或点击右上「续记 Excel」导入。</div>`;
      return;
    }

    // 有金额口径、版本兼容且存在至少一笔已知金额时突出展示已知金额；否则切换为笔数，绝不虚构 0 元
    const showMoney = hasAmtCol && !incompat && knownAmt !== null && knownAmt !== undefined;
    const eyebrow = showMoney
      ? (missingRows > 0 ? "已知金额汇总（不含缺价行）" : "当前筛选总金额")
      : (incompat ? "命中单据（多版本分列）" : (hasAmtCol ? "命中单据（全缺价未计零）" : "当前筛选总单据"));
    const mainVal = showMoney ? formatMoney(knownAmt) : `共 ${recCnt} 单`;
    const unitsHtml = unitAggs.length
      ? `<div class="ledger-stat-units">${unitAggs.map((u) => `<span class="ledger-unit-pill">${escapeHtml(u.total_quantity)} ${escapeHtml(u.unit)}</span>`).join("")}</div>`
      : "";
    const missingHtml = missingRows > 0
      ? `<div class="ledger-missing-note">含 ${escapeHtml(missingRows)} 行缺价，未计为 0</div>`
      : "";
    box.innerHTML = `
      <div class="ledger-stat-eyebrow">${escapeHtml(eyebrow)}</div>
      <div class="ledger-stat-value num-text">${escapeHtml(mainVal)}</div>
      <div class="ledger-stat-sub">共 ${escapeHtml(recCnt)} 单 · ${escapeHtml(itemCnt)} 行明细</div>
      ${unitsHtml}
      ${missingHtml}`;
  }

  /**
   * 按日期或月份分桶构建趋势柱图数据（跨度 <= 45 天按日，> 45 天自动按月聚合）。
   * 缺价统计严格基于当前命中明细行（matched_items），杜绝混合单按分类过滤时串入无关行缺价点。
   */
  function buildTrendBuckets(trendRes, tpl) {
    const records = trendRes?.matched_records || [];
    const items = trendRes?.matched_items || [];
    if (!records.length) return { mode: "day", metric: "count", buckets: [] };
    const hasAmtCol = templateHasAmountField(tpl);
    const hasDetailTable = Boolean(tpl?.spec?.detail_table?.enabled);
    const incompat = Boolean(trendRes?.has_incompatible_versions);
    const useAmount = hasAmtCol && !incompat && trendRes?.summary?.matched_total_amount !== null;

    // 基于命中明细精确按日期累计缺价行数，仅当模板无明细表时才回退主单 missing_price_count
    const missingByDate = new Map();
    if (hasDetailTable) {
      items.forEach((it) => {
        if (!it.missing_price) return;
        const d = String(it.record_date || "").slice(0, 10);
        if (!/^\d{4}-\d{2}-\d{2}$/.test(d)) return;
        missingByDate.set(d, (missingByDate.get(d) || 0) + 1);
      });
    }

    const dated = records
      .map((r) => String(r.record_date || "").slice(0, 10))
      .filter((d) => /^\d{4}-\d{2}-\d{2}$/.test(d))
      .sort();
    let mode = "day";
    if (dated.length >= 2) {
      const spanMs = new Date(`${dated[dated.length - 1]}T00:00:00`).getTime() - new Date(`${dated[0]}T00:00:00`).getTime();
      if (spanMs / 86400000 > 45) mode = "month";
    }

    const map = new Map();
    records.forEach((r) => {
      const rawDate = String(r.record_date || "").slice(0, 10);
      if (!/^\d{4}-\d{2}-\d{2}$/.test(rawDate)) return;
      const key = mode === "month" ? rawDate.slice(0, 7) : rawDate;
      if (!map.has(key)) {
        let dateFrom = key;
        let dateTo = key;
        if (mode === "month") {
          const [yy, mm] = key.split("-").map(Number);
          const b = getMonthBounds(yy, mm - 1);
          dateFrom = b.date_from;
          dateTo = b.date_to;
        }
        map.set(key, {
          key,
          shortLabel: mode === "month" ? key.slice(2) : key.slice(5),
          dateFrom,
          dateTo,
          amount: 0,
          hasAmount: false,
          count: 0,
          missingPriceCount: 0,
        });
      }
      const b = map.get(key);
      b.count += 1;
      if (!hasDetailTable) {
        b.missingPriceCount += Number(r.missing_price_count || 0);
      }
      if (r.matched_subtotal_amount !== null && r.matched_subtotal_amount !== undefined) {
        b.amount = Math.round((b.amount + Number(r.matched_subtotal_amount)) * 10000) / 10000;
        b.hasAmount = true;
      }
    });

    if (hasDetailTable) {
      missingByDate.forEach((cnt, rawDate) => {
        const key = mode === "month" ? rawDate.slice(0, 7) : rawDate;
        const b = map.get(key);
        if (b) b.missingPriceCount += cnt;
      });
    }

    const buckets = Array.from(map.values()).sort((a, b) => a.key.localeCompare(b.key));
    return { mode, metric: useAmount ? "amount" : "count", buckets };
  }

  /**
   * 同步更新趋势图横向滚动提示（>6 天或发生实际溢出时清晰提示左右滑动）。
   */
  function updateTrendScrollHint(host, bucketCount) {
    const hintEl = document.getElementById("ledger-chart-scroll-hint");
    if (!host || !hintEl) return;
    const isOverflow = bucketCount > 6 || host.scrollWidth > host.clientWidth + 2;
    if (!isOverflow) {
      hintEl.classList.add("hidden");
      hintEl.textContent = "";
      return;
    }
    const atEnd = host.scrollLeft + host.clientWidth >= host.scrollWidth - 4;
    hintEl.textContent = atEnd
      ? `共 ${bucketCount} 项 · 已滑至末尾`
      : `共 ${bucketCount} 项 · 左右滑动查看更多 →`;
    hintEl.classList.remove("hidden");
  }

  /**
   * 渲染 Apple 健康风格蓝色圆角趋势柱状图（支持分类联动范围明示、CSS Grid 6 天零截断、>6 天可滑提示）。
   */
  function renderLedgerTrendChart(trendRes, tpl) {
    const host = document.getElementById("ledger-trend-chart");
    const titleEl = document.getElementById("ledger-chart-title");
    const hintEl = document.getElementById("ledger-chart-scroll-hint");
    if (!host) return;
    const { mode, metric, buckets } = buildTrendBuckets(trendRes, tpl);
    if (titleEl) {
      const mTxt = metric === "amount" ? "金额趋势" : "单量趋势";
      const unitTxt = mode === "month" ? "按月" : "按日";
      const catScope = state.ledgerSelectedCategory
        ? ` · 仅含 ${state.ledgerSelectedCategory.label}：${state.ledgerSelectedCategory.value}`
        : "";
      titleEl.textContent = `${mTxt}（${unitTxt}${catScope}）`;
    }
    if (!buckets.length) {
      host.innerHTML = '<div class="trend-empty">暂无可绘制的日期趋势数据</div>';
      if (hintEl) hintEl.classList.add("hidden");
      return;
    }

    const vals = buckets.map((b) => (metric === "amount" ? (b.hasAmount ? b.amount : 0) : b.count));
    const maxVal = Math.max(...vals, 1);
    const hasSel = Boolean(state.ledgerSelectedDate);
    const wrapCls = buckets.length > 6 ? "trend-bars-wrap is-scrollable" : "trend-bars-wrap is-fit";

    // 简洁 3 档 Y 轴刻度（放在独立的 .trend-plot-area 内，顶部预留 12px 防最大值文字被裁切）
    const gridsHtml = [0, 0.5, 1]
      .map((ratio) => {
        const pct = ratio * 100;
        const yTxt = formatCompactNumber(Math.round(maxVal * ratio * 10) / 10);
        return `<div class="trend-grid-line" style="bottom:${pct}%;"></div><span class="trend-y-label" style="bottom:${pct}%;">${escapeHtml(yTxt)}</span>`;
      })
      .join("");

    const barsHtml = buckets
      .map((b, idx) => {
        const v = vals[idx];
        const heightPct = v > 0 ? Math.max(8, Math.round((v / maxVal) * 100)) : 4;
        const isActive = state.ledgerSelectedDate?.key === b.key;
        const disp = metric === "amount"
          ? (b.hasAmount ? formatCompactNumber(b.amount) : "缺价")
          : `${b.count}单`;
        const missDot = b.missingPriceCount > 0 ? '<span class="trend-missing-dot" title="含缺价行，未计为 0"></span>' : "";
        const ariaText = `${b.key}，${metric === "amount" ? (b.hasAmount ? formatMoney(b.amount) : "全缺价未计零") : `${b.count} 单`}${b.missingPriceCount > 0 ? `，含 ${b.missingPriceCount} 行缺价` : ""}`;
        return `<button type="button" class="trend-bar-btn ${isActive ? "active" : ""}" data-bkey="${escapeHtml(b.key)}" data-bfrom="${escapeHtml(b.dateFrom)}" data-bto="${escapeHtml(b.dateTo)}" data-blabel="${escapeHtml(b.key)}" aria-pressed="${isActive ? "true" : "false"}" aria-label="${escapeHtml(ariaText)}" title="${escapeHtml(ariaText)}">
          <span class="trend-bar-val">${escapeHtml(disp)}${missDot}</span>
          <span class="trend-bar-col" style="height:${heightPct}%;"></span>
        </button>`;
      })
      .join("");

    const labelsHtml = buckets
      .map((b) => `<span class="trend-x-label ${state.ledgerSelectedDate?.key === b.key ? "active" : ""}">${escapeHtml(b.shortLabel)}</span>`)
      .join("");

    host.innerHTML = `<div class="${wrapCls}" style="--bar-count:${buckets.length};"><div class="trend-plot-area">${gridsHtml}<div class="trend-bars-stage ${hasSel ? "has-selection" : ""}">${barsHtml}</div></div><div class="trend-labels-row">${labelsHtml}</div></div>`;
    host.scrollLeft = 0;
    updateTrendScrollHint(host, buckets.length);
    host.onscroll = () => updateTrendScrollHint(host, buckets.length);

    const barBtns = Array.from(host.querySelectorAll(".trend-bar-btn"));
    const toggleBar = (btn) => {
      const k = btn.dataset.bkey;
      if (state.ledgerSelectedDate?.key === k) {
        state.ledgerSelectedDate = null;
      } else {
        state.ledgerSelectedDate = {
          key: k,
          label: btn.dataset.blabel,
          dateFrom: btn.dataset.bfrom,
          dateTo: btn.dataset.bto,
        };
      }
      refreshLedgerDashboard({ refreshOverview: false }).catch((e) => showToast(e.message, "error"));
    };
    barBtns.forEach((btn, idx) => {
      btn.onclick = () => toggleBar(btn);
      btn.onkeydown = (ev) => {
        if (ev.key === "ArrowLeft" || ev.key === "ArrowRight") {
          ev.preventDefault();
          const next = (idx + (ev.key === "ArrowRight" ? 1 : -1) + barBtns.length) % barBtns.length;
          barBtns[next].focus();
        }
      };
    });
  }

  /**
   * 渲染宽面板底部紧凑分类排行条（Top 6，自适应字段，支持点击/键盘联动 field_filters eq 筛选）。
   */
  function renderLedgerCategoryRanking(overviewRes, tpl, catField) {
    const section = document.getElementById("ledger-ranking-section");
    const host = document.getElementById("ledger-category-ranking");
    const titleEl = document.getElementById("ledger-ranking-title");
    if (!section || !host) return;
    const rows = overviewRes?.summary?.grouped_summary || overviewRes?.grouped_summary || [];
    if (!catField || !rows.length || overviewRes?.has_incompatible_versions) {
      section.classList.add("hidden");
      return;
    }

    const hasAmtCol = templateHasAmountField(tpl);
    const useAmount = hasAmtCol && rows.some((r) => r.matched_amount !== null && r.matched_amount !== undefined);
    const sorted = [...rows]
      .sort((a, b) => {
        const av = useAmount ? Number(a.matched_amount || 0) : Number(a.item_count ?? a.record_count ?? 0);
        const bv = useAmount ? Number(b.matched_amount || 0) : Number(b.item_count ?? b.record_count ?? 0);
        return bv - av;
      })
      .slice(0, 6);

    const maxV = Math.max(
      ...sorted.map((r) => (useAmount ? Number(r.matched_amount || 0) : Number(r.item_count ?? r.record_count ?? 0))),
      1
    );
    if (titleEl) {
      const scopeTxt = state.ledgerSelectedDate
        ? `仅 ${state.ledgerSelectedDate.label} 全部分类 · 可点击切换`
        : "当前时间范围全部分类 · 可点击切换";
      titleEl.textContent = `按「${catField.label}」构成（${scopeTxt}）`;
    }

    host.innerHTML = sorted
      .map((r) => {
        const gVal = String(r.group_value || "未填写");
        const cnt = Number(r.item_count ?? r.record_count ?? 0);
        const rawV = useAmount ? Number(r.matched_amount || 0) : cnt;
        const pct = rawV > 0 ? Math.max(4, Math.round((rawV / maxV) * 100)) : 2;
        const active = state.ledgerSelectedCategory?.field_key === catField.field_key && state.ledgerSelectedCategory?.value === gVal;
        const valText = useAmount
          ? (r.matched_amount !== null && r.matched_amount !== undefined ? `${formatMoney(r.matched_amount)} · ${cnt} 项` : `缺价 · ${cnt} 项`)
          : `${cnt} ${catField.scope === "header" ? "单" : "项"}`;
        return `<button type="button" class="rank-row-btn ${active ? "active" : ""}" data-gval="${escapeHtml(gVal)}" aria-pressed="${active ? "true" : "false"}">
          <span class="rank-label">${escapeHtml(gVal)}</span>
          <span class="rank-track"><span class="rank-fill" style="width:${pct}%;"></span></span>
          <span class="rank-value">${escapeHtml(valText)}</span>
        </button>`;
      })
      .join("");

    host.querySelectorAll(".rank-row-btn").forEach((btn) => {
      btn.onclick = () => {
        const gv = btn.dataset.gval;
        if (gv === "未填写") return showToast("「未填写」分组不支持精确等值筛选", "info");
        if (state.ledgerSelectedCategory?.field_key === catField.field_key && state.ledgerSelectedCategory?.value === gv) {
          state.ledgerSelectedCategory = null;
        } else {
          state.ledgerSelectedCategory = { field_key: catField.field_key, label: catField.label, value: gv };
        }
        refreshLedgerDashboard({ refreshOverview: false }).catch((e) => showToast(e.message, "error"));
      };
    });
    section.classList.remove("hidden");
  }

  /**
   * 渲染宽面板底部可清除条件胶囊条。
   */
  function renderLedgerActiveChips() {
    const box = document.getElementById("ledger-active-chips");
    if (!box) return;
    const chips = [];
    const rangeLabelMap = { this_month: "本月", last_30d: "近30天", last_month: "上月", custom: "自定义日期" };
    if (state.ledgerTimeRange !== "all") {
      chips.push({ kind: "range", text: `时间：${rangeLabelMap[state.ledgerTimeRange] || state.ledgerTimeRange}` });
    }
    if (state.ledgerSelectedDate) {
      chips.push({ kind: "date", text: `图表日期：${state.ledgerSelectedDate.label}` });
    }
    if (state.ledgerSelectedCategory) {
      chips.push({ kind: "category", text: `${state.ledgerSelectedCategory.label}：${state.ledgerSelectedCategory.value}` });
    }
    const kw = document.getElementById("query-keyword")?.value?.trim();
    if (kw) chips.push({ kind: "keyword", text: `关键词：${kw}` });
    const src = document.getElementById("query-source-type")?.value;
    if (src) chips.push({ kind: "source", text: `来源：${(SOURCE_LABELS[src] || {}).text || src}` });
    const ck = document.getElementById("query-custom-key")?.value;
    const cv = document.getElementById("query-custom-val")?.value?.trim();
    if (ck && cv) chips.push({ kind: "custom", text: `字段包含：${cv}` });

    if (!chips.length) {
      box.classList.add("hidden");
      box.innerHTML = "";
      return;
    }
    box.innerHTML =
      chips.map((c) => `<button type="button" class="active-filter-chip" data-kind="${escapeHtml(c.kind)}">${escapeHtml(c.text)} ×</button>`).join("") +
      '<button type="button" id="ledger-chips-clear-all" class="btn btn-ghost btn-sm">清除筛选</button>';
    box.classList.remove("hidden");
    box.querySelectorAll(".active-filter-chip").forEach((btn) => {
      btn.onclick = () => {
        const k = btn.dataset.kind;
        let needOverview = false;
        if (k === "range") { setLedgerTimeRange("all"); return; }
        if (k === "date") state.ledgerSelectedDate = null;
        if (k === "category") state.ledgerSelectedCategory = null;
        if (k === "keyword") { document.getElementById("query-keyword").value = ""; needOverview = true; }
        if (k === "source") { document.getElementById("query-source-type").value = ""; needOverview = true; }
        if (k === "custom") { document.getElementById("query-custom-val").value = ""; needOverview = true; }
        refreshLedgerDashboard({ refreshOverview: needOverview }).catch((e) => showToast(e.message, "error"));
      };
    });
    document.getElementById("ledger-chips-clear-all")?.addEventListener("click", clearAllLedgerFilters);
  }

  /**
   * 渲染下方 Apple 日历/健康风格日期分组清单（整行点击打开详情弹窗，金额等宽右对齐）。
   */
  function renderLedgerGroupedList(res, tpl) {
    const box = document.getElementById("ledger-grouped-list");
    if (!box) return;
    const records = res?.matched_records || [];
    if (!records.length) {
      box.innerHTML = '<div class="ledger-date-group"><div class="empty-state"><p>当前条件下暂无已确认单据。</p></div></div>';
      return;
    }
    // 按 record_id 精确汇总命中明细行中的品名摘要与缺价行数（防止混合单按分类过滤时误标无关行缺价）
    const hasDetailTable = Boolean(tpl?.spec?.detail_table?.enabled);
    const itemSummaryMap = new Map();
    const missingByRecord = new Map();
    (res?.matched_items || []).forEach((it) => {
      if (it.missing_price) {
        missingByRecord.set(it.record_id, (missingByRecord.get(it.record_id) || 0) + 1);
      }
      if (!it.material_or_item) return;
      if (!itemSummaryMap.has(it.record_id)) itemSummaryMap.set(it.record_id, []);
      const arr = itemSummaryMap.get(it.record_id);
      if (arr.length < 2 && !arr.includes(it.material_or_item)) arr.push(it.material_or_item);
    });

    const groups = new Map();
    records.forEach((r) => {
      const dk = r.record_date || "未标注日期";
      if (!groups.has(dk)) groups.set(dk, []);
      groups.get(dk).push(r);
    });

    const hasAmtCol = templateHasAmountField(tpl);
    box.innerHTML = Array.from(groups.entries())
      .map(([dk, list]) => {
        const rowsHtml = list
          .map((r) => {
            const sm = SOURCE_LABELS[r.source_type] || { text: r.source_type, cls: "badge-legacy" };
            const subItems = itemSummaryMap.get(r.record_id) || [];
            const metaText = [`#${r.seq_no}`, subItems.join("、")].filter(Boolean).join(" · ");
            const hasMiss = hasDetailTable
              ? (missingByRecord.get(r.record_id) || 0) > 0
              : Number(r.missing_price_count || 0) > 0;
            let amtHtml = "";
            if (!hasAmtCol) {
              amtHtml = `<span class="ledger-row-amount is-missing" style="color:var(--text-secondary);">1 单</span>`;
            } else if (r.matched_subtotal_amount !== null && r.matched_subtotal_amount !== undefined) {
              amtHtml = `<span class="ledger-row-amount">${escapeHtml(formatMoney(r.matched_subtotal_amount))}</span>`;
            } else {
              amtHtml = `<span class="ledger-row-amount is-missing">缺价未计零</span>`;
            }
            const delBtn = state.supportsRecordDelete
              ? `<button type="button" class="btn btn-danger-outline btn-sm rec-del-btn" data-rid="${escapeHtml(r.record_id)}">删除</button>`
              : "";
            return `<div class="ledger-record-row" role="button" tabindex="0" data-rid="${escapeHtml(r.record_id)}">
              <div class="ledger-row-main">
                <div class="ledger-row-title-line">
                  <span class="ledger-row-subject">${escapeHtml(r.primary_subject || "未填写主体")}</span>
                  <span class="data-badge ${sm.cls}">${escapeHtml(sm.text)}</span>
                  ${hasMiss ? '<span class="chip chip-warn">含缺价</span>' : ""}
                </div>
                <div class="ledger-row-meta">${escapeHtml(metaText)}</div>
              </div>
              <div class="ledger-row-right">
                ${amtHtml}
                <div class="ledger-row-actions">
                  <button type="button" class="btn btn-secondary btn-sm rec-det-btn" data-rid="${escapeHtml(r.record_id)}">详情</button>
                  ${delBtn}
                  <a class="inline-dl-link" href="/api/records/${encodeURIComponent(r.record_id)}/download" download>下载</a>
                </div>
              </div>
            </div>`;
          })
          .join("");
        return `<div class="ledger-date-group">
          <div class="ledger-date-group-head"><span>${escapeHtml(dk)}</span><span>${escapeHtml(list.length)} 单</span></div>
          ${rowsHtml}
        </div>`;
      })
      .join("");

    box.querySelectorAll(".ledger-record-row").forEach((row) => {
      const rid = row.dataset.rid;
      row.onclick = (ev) => {
        if (ev.target.closest("button, a")) return;
        loadRecordDetail(rid);
      };
      row.onkeydown = (ev) => {
        if ((ev.key === "Enter" || ev.key === " ") && !ev.target.closest("button, a")) {
          ev.preventDefault();
          loadRecordDetail(rid);
        }
      };
    });
    box.querySelectorAll(".rec-det-btn").forEach((b) => { b.onclick = () => loadRecordDetail(b.dataset.rid); });
    box.querySelectorAll(".rec-del-btn").forEach((b) => { b.onclick = () => openDeleteRecordConfirm(b.dataset.rid); });
  }

  /**
   * 渲染匹配明细表视图（与汇总/日期清单/导出 100% 共用 effectiveQuerySpec）。
   */
  function renderLedgerItemsTable(res) {
    const tblBox = document.getElementById("query-results-table");
    if (!tblBox) return;
    const items = res?.matched_items || [];
    if (!items.length) {
      tblBox.innerHTML = '<div class="empty-state"><p>当前条件下暂无匹配明细行。</p></div>';
      return;
    }
    let html = '<table><thead><tr><th>单号</th><th>日期</th><th>品名/科目</th><th class="num-cell">数量</th><th>单位</th><th class="num-cell">单价</th><th class="num-cell">金额</th><th>操作</th></tr></thead><tbody>';
    items.forEach((it) => {
      html += `<tr><td class="num-text">#${escapeHtml(it.seq_no ?? "-")}</td><td class="num-text">${escapeHtml(it.record_date || "")}</td><td>${escapeHtml(it.material_or_item || "")}</td><td class="num-cell">${escapeHtml(it.quantity ?? "")}</td><td>${escapeHtml(it.unit || "")}</td><td class="num-cell">${escapeHtml(it.unit_price ?? "")}</td><td class="num-cell">${escapeHtml(it.amount !== null && it.amount !== undefined ? it.amount : (it.missing_price ? "缺价" : ""))}</td><td><button type="button" class="btn btn-secondary btn-sm rec-det-btn" data-rid="${escapeHtml(it.record_id)}">查看原单</button></td></tr>`;
    });
    tblBox.innerHTML = html + "</tbody></table>";
    tblBox.querySelectorAll(".rec-det-btn").forEach((b) => { b.onclick = () => loadRecordDetail(b.dataset.rid); });
  }

  /**
   * 刷新台账宽分析面板、趋势柱图、分类排行条、日期清单与明细表（三层口径联动且按需并发去重请求）。
   */
  async function refreshLedgerDashboard({ refreshOverview = true } = {}) {
    const tid = document.getElementById("query-template-select")?.value || "";
    if (!tid) return;
    const tpl = state.templates.find((t) => t.template_id === tid) || null;
    const catField = pickLedgerCategoryField(tpl);
    state.ledgerCategoryField = catField;
    setFeedbackBanner("ledger-feedback", "");

    const hasDate = Boolean(state.ledgerSelectedDate);
    const hasCat = Boolean(state.ledgerSelectedCategory);
    const postQuery = (spec) =>
      apiFetch("/api/query", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(spec),
      });

    if (!hasDate && !hasCat) {
      // 无子筛选：仅发 1 次权威请求同时驱动摘要、趋势、排行、清单与明细表
      const baseRes = await postQuery(buildBaseQuerySpec(catField ? catField.field_key : null));
      state.ledgerOverviewRes = baseRes;
      state.ledgerTrendRes = baseRes;
      state.ledgerRankingRes = baseRes;
      state.ledgerActiveRes = baseRes;
    } else if (hasCat && !hasDate) {
      // 仅选分类：趋势图与汇总/清单共用已选分类结果；排行保留未选分类的全量结果供切换
      const needRank = refreshOverview || !state.ledgerRankingRes || state.ledgerRankingRes === state.ledgerActiveRes;
      const tasks = [postQuery(buildTrendQuerySpec())];
      if (needRank) tasks.push(postQuery(buildRankingQuerySpec(catField)));
      const [trendRes, rankRes] = await Promise.all(tasks);
      state.ledgerTrendRes = trendRes;
      state.ledgerActiveRes = trendRes;
      if (rankRes) state.ledgerRankingRes = rankRes;
    } else if (hasDate && !hasCat) {
      // 仅选日期：排行与汇总/清单共用已选日期结果；趋势图保留完整日期轴供切换
      const needTrend = refreshOverview || !state.ledgerTrendRes || state.ledgerTrendRes === state.ledgerActiveRes;
      const tasks = [postQuery(buildRankingQuerySpec(catField))];
      if (needTrend) tasks.push(postQuery(buildTrendQuerySpec()));
      const [rankRes, trendRes] = await Promise.all(tasks);
      state.ledgerRankingRes = rankRes;
      state.ledgerActiveRes = rankRes;
      if (trendRes) state.ledgerTrendRes = trendRes;
    } else {
      // 同时选中日期 + 分类：并发拉齐三层精确口径
      const [trendRes, rankRes, activeRes] = await Promise.all([
        postQuery(buildTrendQuerySpec()),
        postQuery(buildRankingQuerySpec(catField)),
        postQuery(buildCurrentQuerySpec("line_items")),
      ]);
      state.ledgerTrendRes = trendRes;
      state.ledgerRankingRes = rankRes;
      state.ledgerActiveRes = activeRes;
    }

    const vw = document.getElementById("query-version-warning");
    if (vw) {
      if (state.ledgerActiveRes.has_incompatible_versions) {
        vw.classList.remove("hidden");
        vw.textContent = state.ledgerActiveRes.version_incompatibility_notice || "存在不兼容版本，已分列统计。";
      } else {
        vw.classList.add("hidden");
      }
    }

    renderLedgerHeroSummary(state.ledgerActiveRes, tpl);
    renderLedgerTrendChart(state.ledgerTrendRes, tpl);
    renderLedgerCategoryRanking(state.ledgerRankingRes, tpl, catField);
    renderLedgerActiveChips();
    renderLedgerGroupedList(state.ledgerActiveRes, tpl);
    renderLedgerItemsTable(state.ledgerActiveRes);
  }

  function setLedgerTimeRange(range) {
    state.ledgerTimeRange = range || "all";
    state.ledgerSelectedDate = null;
    document.querySelectorAll("#ledger-time-seg .ledger-time-btn").forEach((btn) => {
      const active = btn.dataset.range === state.ledgerTimeRange;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-checked", active ? "true" : "false");
    });
    document.getElementById("ledger-custom-date-row")?.classList.toggle("hidden", state.ledgerTimeRange !== "custom");
    if (state.ledgerTimeRange !== "custom") {
      refreshLedgerDashboard({ refreshOverview: true }).catch((e) => showToast(e.message, "error"));
    }
  }

  function clearAllLedgerFilters() {
    state.ledgerTimeRange = "all";
    state.ledgerSelectedDate = null;
    state.ledgerSelectedCategory = null;
    ["query-date-from", "query-date-to", "query-keyword", "query-source-type", "query-custom-key", "query-custom-val"].forEach((id) => {
      const el = document.getElementById(id);
      if (el) el.value = "";
    });
    document.querySelectorAll("#ledger-time-seg .ledger-time-btn").forEach((btn) => {
      const active = btn.dataset.range === "all";
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-checked", active ? "true" : "false");
    });
    document.getElementById("ledger-custom-date-row")?.classList.add("hidden");
    refreshLedgerDashboard({ refreshOverview: true }).catch((e) => showToast(e.message, "error"));
  }

  // ---------- 分步「续记 Excel」抽屉控制器 ----------
  function setLegacyStep(stepNo) {
    state.legacyStep = stepNo;
    [1, 2, 3].forEach((n) => {
      document.getElementById(`legacy-step-${n}`)?.classList.toggle("hidden", n !== stepNo);
    });
    document.querySelectorAll(".legacy-stepper .legacy-step").forEach((el) => {
      const n = Number(el.dataset.step || 0);
      el.classList.toggle("active", n === stepNo);
      el.classList.toggle("done", n < stepNo);
    });
  }

  function openLegacyDrawer() {
    closeOverlays();
    const curTid = document.getElementById("query-template-select")?.value;
    const legSel = document.getElementById("legacy-template-select");
    if (curTid && legSel && state.templates.some((t) => t.template_id === curTid)) {
      legSel.value = curTid;
    }
    setLegacyStep(state.legacyPreview ? state.legacyStep : 1);
    document.getElementById("legacy-import-drawer")?.classList.remove("hidden");
    document.getElementById("legacy-drawer-backdrop")?.classList.remove("hidden");
  }

  /**
   * 评估当前续记预览是否具备可靠的 business_key 去重与冲突检测条件，返回边界说明。
   */
  function analyzeLegacyDedupCapability(pv) {
    const tpl = state.templates.find((t) => t.template_id === pv?.template_id) || null;
    const hasTplBizKey = templateHasBusinessKey(tpl);
    const rows = pv?.rows || [];
    const rowsWithBizKey = rows.filter((r) => String(r.business_key || "").trim() !== "").length;
    const reliable = hasTplBizKey && (rows.length === 0 || rowsWithBizKey > 0);
    return { hasTplBizKey, rowsWithBizKey, reliable };
  }

  /**
   * 渲染续记步骤 2 顶部去重边界提示与非误导性统计卡（严禁在无业务键时用裸 0 暗示无重复/无冲突）。
   */
  function renderLegacyDedupHeader(pv) {
    const warnEl = document.getElementById("legacy-dedup-warning");
    const skipMetaEl = document.getElementById("legacy-skip-meta");
    const countsEl = document.getElementById("legacy-diff-counts");
    if (!pv || !countsEl) return;

    const { hasTplBizKey, reliable } = analyzeLegacyDedupCapability(pv);
    if (warnEl) {
      if (!reliable) {
        warnEl.className = "alert-box";
        warnEl.textContent = !hasTplBizKey
          ? "当前模板未配置「业务编码（business_key）」，系统无法按业务单号可靠去重或识别字段变更冲突；仅会对同一工作表完全一致的历史导入行跳过，且不会与对话录入记录自动判重。请逐行核对下方实际内容后再确认导入。"
          : "本表各行的「业务编码（business_key）」为空，系统无法按单号可靠去重或检测改值冲突；仅对同表完全一致的历史导入行跳过。请逐行核对实际内容。";
        warnEl.classList.remove("hidden");
      } else {
        warnEl.className = "question-box";
        warnEl.textContent = "已按业务编码（business_key）与整行内容指纹完成增量、重复与改值冲突比对。";
        warnEl.classList.remove("hidden");
      }
    }

    if (skipMetaEl) {
      const skippedSum = (pv.summary_rows_skipped || []).length;
      const anomCnt = (pv.anomaly_rows || []).length;
      const parts = [];
      if (skippedSum > 0) parts.push(`已自动排除疑似合计行 ${skippedSum} 行`);
      if (anomCnt > 0) parts.push(`异常待留意 ${anomCnt} 行`);
      skipMetaEl.textContent = parts.join(" · ");
      skipMetaEl.classList.toggle("hidden", parts.length === 0);
    }

    if (!reliable) {
      const mCnt = Number(pv.matched_count || 0);
      const card2Val = mCnt > 0 ? String(mCnt) : "无法可靠去重";
      const card2Cls = mCnt > 0 ? "legacy-diff-num" : "legacy-diff-num is-text";
      const card2Sub = mCnt > 0 ? "同表完全一致跳过（非业务键去重）" : "无业务键 · 仅同表完全一致可跳过";
      countsEl.innerHTML = `
        <div class="legacy-diff-card is-new"><span class="legacy-diff-num">${escapeHtml(pv.new_count ?? 0)}</span><span class="legacy-diff-label">待人工确认导入</span></div>
        <div class="legacy-diff-card is-warn"><span class="${card2Cls}">${escapeHtml(card2Val)}</span><span class="legacy-diff-label">重复检测受限</span><span class="legacy-diff-sub">${escapeHtml(card2Sub)}</span></div>
        <div class="legacy-diff-card is-warn"><span class="legacy-diff-num is-text">未启用冲突检测</span><span class="legacy-diff-label">改值冲突</span><span class="legacy-diff-sub">需模板配置业务编码</span></div>`;
      return;
    }

    countsEl.innerHTML = `
      <div class="legacy-diff-card is-new"><span class="legacy-diff-num">${escapeHtml(pv.new_count ?? 0)}</span><span class="legacy-diff-label">新增行</span></div>
      <div class="legacy-diff-card"><span class="legacy-diff-num">${escapeHtml(pv.matched_count ?? 0)}</span><span class="legacy-diff-label">重复跳过</span></div>
      <div class="legacy-diff-card is-conflict"><span class="legacy-diff-num">${escapeHtml(pv.conflict_count ?? 0)}</span><span class="legacy-diff-label">冲突待裁决</span></div>`;
  }

  /**
   * 按语义角色优先级排序续记行字段（使用模板中文字段名，严禁裸露英文 key）。
   */
  function buildOrderedLegacyFields(tpl, headerObj, detailObj) {
    const roleOrder = {
      business_key: 1,
      date: 2,
      subject: 3,
      material_or_item: 4,
      spec: 5,
      quantity: 6,
      unit: 7,
      unit_price: 8,
      amount: 9,
      none: 20,
    };
    const metaMap = {};
    if (tpl?.spec) {
      (tpl.spec.header_fields || []).forEach((f) => { metaMap[f.field_key] = { label: f.label || f.field_key, role: f.semantic_role || "none", ord: roleOrder[f.semantic_role] ?? 20 }; });
      (tpl.spec.detail_table?.columns || []).forEach((c) => { metaMap[c.field_key] = { label: c.label || c.field_key, role: c.semantic_role || "none", ord: roleOrder[c.semantic_role] ?? 20 }; });
    }
    const merged = { ...(headerObj || {}), ...(detailObj || {}) };
    return Object.entries(merged)
      .filter(([, v]) => v !== null && v !== undefined && String(v).trim() !== "")
      .map(([k, v]) => {
        const meta = metaMap[k] || { label: k, role: "none", ord: 30 };
        const disp = meta.role === "amount" && toFloatOrNull(v) !== null ? formatMoney(v) : String(v);
        return { key: k, label: meta.label, value: disp, raw: v, role: meta.role, ord: meta.ord };
      })
      .sort((a, b) => a.ord - b.ord || a.label.localeCompare(b.label));
  }

  /**
   * 构造冲突行「系统原值 vs 本次新值」逐字段差异对比表 HTML。
   */
  function buildConflictDiffTableHtml(tpl, row) {
    const snap = row.conflict_existing_snapshot;
    if (!snap) return "";
    const labelMap = buildFieldLabelMap(state.legacyPreview?.template_id);
    const oldAll = { ...(snap.header || {}), ...(snap.detail || {}) };
    const newAll = { ...(row.header || {}), ...(row.detail || {}) };
    const allKeys = Array.from(new Set([...Object.keys(oldAll), ...Object.keys(newAll)]));
    const changed = [];
    allKeys.forEach((k) => {
      const ov = oldAll[k] === null || oldAll[k] === undefined ? "" : String(oldAll[k]).trim();
      const nv = newAll[k] === null || newAll[k] === undefined ? "" : String(newAll[k]).trim();
      if (ov !== nv) {
        changed.push({
          label: labelMap[k] || k,
          oldText: ov || "（空）",
          newText: nv || "（空）",
        });
      }
    });
    if (!changed.length) return "";
    const trs = changed
      .map((d) => `<tr><td><strong>${escapeHtml(d.label)}</strong></td><td class="diff-old">${escapeHtml(d.oldText)}</td><td class="diff-new">${escapeHtml(d.newText)}</td></tr>`)
      .join("");
    return `<div class="legacy-conflict-diff">
      <div class="legacy-conflict-diff-head">冲突字段对照（共 ${escapeHtml(changed.length)} 处差异，请确认保留原值、修订覆写或作为新行）</div>
      <table><thead><tr><th>字段名</th><th>系统原值</th><th>本次新值</th></tr></thead><tbody>${trs}</tbody></table>
    </div>`;
  }

  function renderLegacyDiffTable() {
    const pv = state.legacyPreview;
    const box = document.getElementById("legacy-preview-result");
    if (!pv || !box) return;
    if (pv.is_exact_duplicate_batch) {
      box.innerHTML = `<div class="alert-box" style="margin:8px;">${escapeHtml(pv.message || "该文件已完全导入过，无需重复入账。")}</div>`;
      return;
    }
    const tpl = state.templates.find((t) => t.template_id === pv.template_id) || null;
    const filter = state.legacyFilterStatus || "all";
    const rows = (pv.rows || []).filter((r) => {
      if (filter === "all") return true;
      if (filter === "skip") return r.diff_status === "existing_match" || r.diff_status === "matched_unchanged";
      return r.diff_status === filter;
    });
    if (!rows.length) {
      box.innerHTML = '<div class="empty-state"><p>当前状态筛选下没有差异行。</p></div>';
      return;
    }

    const cardsHtml = rows
      .map((r) => {
        const lm = LEGACY_STATUS_LABELS[r.diff_status] || { text: r.diff_status, cls: "badge-skip" };
        const pid = r.preview_row_id;
        const cardCls = r.diff_status === "conflict_row"
          ? "legacy-row-card is-conflict"
          : (r.diff_status === "existing_match" || r.diff_status === "matched_unchanged" ? "legacy-row-card is-skip" : "legacy-row-card");
        const bizChip = r.business_key ? `<span class="chip chip-info">业务编码：${escapeHtml(r.business_key)}</span>` : "";
        const missChip = r.missing_price ? '<span class="chip chip-warn">缺价未计零</span>' : "";
        let ctrlHtml = '<span class="muted">自动跳过</span>';
        if (r.diff_status === "new_row") {
          const checked = state.legacySelectedNewIds.has(pid) ? "checked" : "";
          ctrlHtml = `<label style="display:inline-flex;align-items:center;gap:6px;margin:0;cursor:pointer;font-size:14px;"><input type="checkbox" class="legacy-new-chk" value="${escapeHtml(pid)}" ${checked} /><span>确认导入</span></label>`;
        } else if (r.diff_status === "conflict_row") {
          const curDec = state.legacyConflictDecisions[pid]?.decision || "keep_existing";
          ctrlHtml = `<select class="legacy-conflict-sel" data-pid="${escapeHtml(pid)}" data-target="${escapeHtml(r.conflict_target_record_id || "")}" style="margin:0;width:auto;font-size:14px;padding:5px 9px;">
            <option value="keep_existing" ${curDec === "keep_existing" ? "selected" : ""}>保留原值</option>
            <option value="overwrite" ${curDec === "overwrite" ? "selected" : ""}>修订覆写</option>
            <option value="insert_new" ${curDec === "insert_new" ? "selected" : ""}>作为新行</option>
          </select>`;
        }
        const orderedFields = buildOrderedLegacyFields(tpl, r.header, r.detail);
        const fieldsHtml = orderedFields.length
          ? orderedFields.map((f) => `<div class="legacy-kv"><span class="legacy-kv-k">${escapeHtml(f.label)}</span><span class="legacy-kv-v">${escapeHtml(f.value)}</span></div>`).join("")
          : '<div class="muted">（未解析到可展示字段）</div>';
        const missKv = r.missing_price ? '<div class="legacy-kv"><span class="legacy-kv-k">金额状态</span><span class="legacy-kv-v is-missing">缺价未计零</span></div>' : "";
        const conflictDiffHtml = r.diff_status === "conflict_row" ? buildConflictDiffTableHtml(tpl, r) : "";
        return `<article class="${cardCls}" data-lstatus="${escapeHtml(r.diff_status)}">
          <div class="legacy-row-card-head">
            <div class="legacy-row-head-left">
              <span class="legacy-row-no">第 ${escapeHtml(r.source_row_no)} 行</span>
              <span class="data-badge ${lm.cls}">${escapeHtml(lm.text)}</span>
              ${bizChip}${missChip}
            </div>
            <div>${ctrlHtml}</div>
          </div>
          <div class="legacy-row-fields">${fieldsHtml}${missKv}</div>
          ${conflictDiffHtml}
          <div class="muted" style="margin:0;">${escapeHtml(r.diff_note || "")}</div>
        </article>`;
      })
      .join("");

    box.innerHTML = `<div class="legacy-row-list">${cardsHtml}</div>`;
    box.querySelectorAll(".legacy-new-chk").forEach((chk) => {
      chk.onchange = () => {
        if (chk.checked) state.legacySelectedNewIds.add(chk.value);
        else state.legacySelectedNewIds.delete(chk.value);
      };
    });
    box.querySelectorAll(".legacy-conflict-sel").forEach((sel) => {
      sel.onchange = () => {
        state.legacyConflictDecisions[sel.dataset.pid] = {
          preview_row_id: sel.dataset.pid,
          decision: sel.value,
          target_record_id: sel.dataset.target || null,
          reason: "网页人工冲突裁决",
        };
      };
    });
  }

  function renderLegacyConfirmSummary() {
    const pv = state.legacyPreview;
    const box = document.getElementById("legacy-confirm-summary");
    if (!pv || !box) return;
    const { reliable } = analyzeLegacyDedupCapability(pv);
    const newCnt = state.legacySelectedNewIds.size;
    const decVals = Object.values(state.legacyConflictDecisions);
    const overwriteCnt = decVals.filter((d) => d.decision === "overwrite").length;
    const insertCnt = decVals.filter((d) => d.decision === "insert_new").length;
    const keepCnt = decVals.filter((d) => d.decision === "keep_existing").length;
    const warnLi = !reliable
      ? '<li style="color:var(--warn-text);"><strong>去重提醒：</strong>当前模板未配置或本表缺少「业务编码」，本次仅按您逐行人工勾选导入，不会与对话录入记录自动判重。</li>'
      : "";
    box.innerHTML = `
      <div><strong>即将写入台账的人工核对摘要</strong></div>
      <ul style="margin:8px 0 0;padding-left:20px;">
        <li>工作表：<strong>${escapeHtml(pv.selected_sheet || "-")}</strong> · 来源标识：<strong>${escapeHtml(pv.source_key || "-")}</strong></li>
        <li>勾选导入新增行：<strong class="num-text">${escapeHtml(newCnt)}</strong> 行</li>
        <li>冲突裁决：修订覆写 <strong class="num-text">${escapeHtml(overwriteCnt)}</strong> 项、作为新行 <strong class="num-text">${escapeHtml(insertCnt)}</strong> 项、保留原值 <strong class="num-text">${escapeHtml(keepCnt)}</strong> 项</li>
        ${warnLi}
        <li>历史原件已只读封存且绝不修改；点击下方按钮后才正式入账。</li>
      </ul>`;
  }

  function buildCurrentQuerySpecCompat() {
    return buildCurrentQuerySpec("line_items");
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
      document.getElementById("llm-clear-confirm-box")?.classList.add("hidden");
      document.getElementById("llm-test-result")?.classList.add("hidden");
      if (state.status) renderLlmDrawerStatus(state.status);
      document.getElementById("llm-drawer").classList.remove("hidden");
      document.getElementById("llm-drawer-backdrop").classList.remove("hidden");
    };
    document.getElementById("close-llm-drawer-btn").onclick = closeOverlays;
    document.getElementById("llm-drawer-backdrop").onclick = closeOverlays;
    document.getElementById("detail-modal-backdrop").onclick = closeOverlays;
    document.getElementById("delete-modal-backdrop").onclick = closeDeleteConfirmModal;
    document.getElementById("tpl-preview-modal-backdrop").onclick = closeTemplatePreviewModal;
    document.getElementById("clear-selected-tpl-btn").onclick = () => {
      state.preselectedTemplate = null;
      renderPreselectedTemplateBar();
    };
    document.getElementById("ledger-tab-grouped").onclick = () => switchLedgerSubTab("grouped");
    document.getElementById("ledger-tab-items").onclick = () => switchLedgerSubTab("items");
    document.getElementById("ledger-tab-deleted").onclick = () => switchLedgerSubTab("deleted");
    document.getElementById("open-legacy-drawer-btn").onclick = openLegacyDrawer;
    document.getElementById("close-legacy-drawer-btn").onclick = closeLegacyDrawer;
    document.getElementById("legacy-drawer-backdrop").onclick = closeLegacyDrawer;
    document.getElementById("deleted-template-filter").onchange = () => refreshDeletedRecords().catch((e) => showToast(e.message, "error"));
    document.getElementById("deleted-refresh-btn").onclick = () => refreshDeletedRecords().catch((e) => showToast(e.message, "error"));

    // Base URL 或密钥变化时实时提示是否需要重填密钥
    document.getElementById("llm-base-url").addEventListener("input", updateLlmUrlChangeHint);
    document.getElementById("llm-api-key").addEventListener("input", updateLlmUrlChangeHint);

    /**
     * 提交模型配置更新请求（附带同源自定义头 X-FormAgent-Request: 1）。
     * persist=true 永久保存前二次核验后端能力与强制离线态，杜绝假成功提示。
     */
    const submitLlmConfig = async (persist) => {
      if (state.status?.llm_forced_offline) {
        showToast("当前服务处于强制离线模式，禁止启用外部模型或保存启用配置。", "warning", 5000);
        return;
      }
      if (persist && !state.supportsLlmPersist) {
        showToast("当前运行中的后端尚未重启加载持久化接口，请重启服务后使用永久保存；当前仍可使用『仅本次使用』。", "warning", 5000);
        return;
      }
      const testBox = document.getElementById("llm-test-result");
      testBox?.classList.add("hidden");
      try {
        await apiFetch("/api/llm-config", {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "X-FormAgent-Request": "1",
          },
          body: JSON.stringify({
            llm_enabled: document.getElementById("llm-enabled-chk").checked,
            llm_base_url: document.getElementById("llm-base-url").value,
            llm_model: document.getElementById("llm-model").value,
            llm_api_key: document.getElementById("llm-api-key").value,
            persist,
          }),
        });
        await refreshStatus();
        document.getElementById("llm-clear-confirm-box")?.classList.add("hidden");
        showToast(
          persist
            ? "已记住配置（密钥加密保存在 Windows 凭据管理器）并应用生效"
            : "已仅本次运行应用配置（仅内存生效，重启后不保留）",
          "success",
          4200
        );
      } catch (err) {
        showToast(err.message, "error", 5500);
      }
    };
    document.getElementById("save-llm-persist-btn").onclick = () => submitLlmConfig(true);
    document.getElementById("save-llm-session-btn").onclick = () => submitLlmConfig(false);

    // 连通性测试回调：仅发极简 ping 并展示协议兼容性与耗时，绝不显示密钥
    document.getElementById("test-llm-conn-btn").onclick = async () => {
      const btn = document.getElementById("test-llm-conn-btn");
      const box = document.getElementById("llm-test-result");
      btn.disabled = true;
      btn.textContent = "测试中...";
      box.className = "llm-test-result";
      box.textContent = "正在发送极简连通性探测（零历史台账）...";
      box.classList.remove("hidden");
      try {
        const res = await apiFetch("/api/llm-config/test", {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "X-FormAgent-Request": "1",
          },
          body: JSON.stringify({
            llm_base_url: document.getElementById("llm-base-url").value,
            llm_model: document.getElementById("llm-model").value,
            llm_api_key: document.getElementById("llm-api-key").value,
          }),
        });
        box.className = "llm-test-result " + (res.ok ? "ok" : "fail");
        box.textContent = res.message || (res.ok ? "连接成功" : "连接失败");
      } catch (err) {
        box.className = "llm-test-result fail";
        box.textContent = err.message;
      } finally {
        btn.disabled = false;
        btn.textContent = "测试连接";
      }
    };

    // 清除保存配置回调：展开页内二次确认气泡（零 window.confirm），确认后同步清理凭据/文件/内存
    document.getElementById("clear-llm-cfg-btn").onclick = () => {
      document.getElementById("llm-clear-confirm-box").classList.remove("hidden");
    };
    document.getElementById("cancel-clear-llm-btn").onclick = () => {
      document.getElementById("llm-clear-confirm-box").classList.add("hidden");
    };
    document.getElementById("confirm-clear-llm-btn").onclick = async () => {
      try {
        await apiFetch("/api/llm-config/clear", {
          method: "POST",
          headers: { "X-FormAgent-Request": "1" },
        });
        document.getElementById("llm-clear-confirm-box").classList.add("hidden");
        document.getElementById("llm-test-result").classList.add("hidden");
        await refreshStatus();
        showToast("已清除已保存密钥、本机配置文件与内存配置，已切回离线模式", "success", 4500);
      } catch (err) {
        showToast("清除配置失败：" + err.message, "error", 5500);
      }
    };

    document.addEventListener("keydown", (ev) => {
      if (ev.key !== "Escape") return;
      if (!document.getElementById("delete-record-modal").classList.contains("hidden")) {
        closeDeleteConfirmModal();
        return;
      }
      closeOverlays();
    });

    // 台账与续记（Apple 日历/健康宽面板 + 趋势图 + 分类排行条 + 分步续记抽屉）
    document.getElementById("query-template-select").onchange = () => {
      state.ledgerSelectedDate = null;
      state.ledgerSelectedCategory = null;
      refreshQueryCustomFieldOptions();
      refreshLedgerDashboard({ refreshOverview: true }).catch((e) => showToast(e.message, "error"));
    };
    const timeBtns = Array.from(document.querySelectorAll("#ledger-time-seg .ledger-time-btn"));
    timeBtns.forEach((btn, idx) => {
      btn.onclick = () => setLedgerTimeRange(btn.dataset.range);
      btn.onkeydown = (ev) => {
        if (ev.key !== "ArrowLeft" && ev.key !== "ArrowRight") return;
        ev.preventDefault();
        const nextIdx = (idx + (ev.key === "ArrowRight" ? 1 : -1) + timeBtns.length) % timeBtns.length;
        timeBtns[nextIdx].focus();
        setLedgerTimeRange(timeBtns[nextIdx].dataset.range);
      };
    });
    document.getElementById("ledger-apply-custom-date-btn").onclick = () => {
      state.ledgerSelectedDate = null;
      refreshLedgerDashboard({ refreshOverview: true }).catch((e) => showToast(e.message, "error"));
    };
    document.getElementById("toggle-ledger-more-filters").onclick = (ev) => {
      const panel = document.getElementById("ledger-more-filters-panel");
      const open = panel.classList.toggle("hidden") === false;
      ev.currentTarget.setAttribute("aria-expanded", open ? "true" : "false");
    };
    document.getElementById("query-clear-btn").onclick = clearAllLedgerFilters;
    document.getElementById("query-run-btn").onclick = () => {
      state.ledgerSelectedDate = null;
      refreshLedgerDashboard({ refreshOverview: true }).catch((err) => {
        setFeedbackBanner("ledger-feedback", "查询失败：" + err.message, "error");
        showToast(err.message, "error");
      });
    };
    document.getElementById("export-continuous-btn").onclick = async () => {
      const tid = document.getElementById("query-template-select").value;
      if (!tid) return showToast("请先选择模板", "warning");
      try { await triggerBlobDownload(`/api/exports/continuous/${encodeURIComponent(tid)}`, {}, "continuous_ledger.xlsx", "已下载连续台账"); }
      catch (err) { showToast(err.message, "error"); }
    };
    document.getElementById("export-filtered-btn").onclick = async () => {
      try { await triggerBlobDownload("/api/exports/filtered", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(buildCurrentQuerySpec("records")) }, "filtered_report.xlsx", "已下载筛选报表"); }
      catch (err) { showToast(err.message, "error"); }
    };

    // 分步「续记 Excel」抽屉事件（禁止自动入库，须走 1→2→3 人工确认）
    document.getElementById("legacy-preview-btn").onclick = async () => {
      const tid = document.getElementById("legacy-template-select").value;
      const srcKey = document.getElementById("legacy-source-key").value.trim();
      const sheet = document.getElementById("legacy-sheet-name").value.trim();
      const f = document.getElementById("legacy-file-input");
      if (!tid || !srcKey || !f.files.length) return showToast("请选择模板、填写来源标识并上传 .xlsx 文件。", "warning");
      const fd = new FormData();
      fd.append("template_id", tid); fd.append("source_key", srcKey);
      if (sheet) fd.append("sheet_name", sheet);
      fd.append("file", f.files[0]);
      try {
        const pv = await apiFetch("/api/legacy/preview", { method: "POST", body: fd });
        state.legacyPreview = { ...pv, template_id: tid, source_key: srcKey };
        state.legacyFilterStatus = "all";
        state.legacySelectedNewIds = new Set((pv.rows || []).filter((r) => r.diff_status === "new_row").map((r) => r.preview_row_id));
        state.legacyConflictDecisions = {};
        (pv.rows || []).filter((r) => r.diff_status === "conflict_row").forEach((r) => {
          state.legacyConflictDecisions[r.preview_row_id] = {
            preview_row_id: r.preview_row_id,
            decision: "keep_existing",
            target_record_id: r.conflict_target_record_id || null,
            reason: "网页人工冲突裁决",
          };
        });
        renderLegacyDedupHeader(state.legacyPreview);
        document.querySelectorAll("#legacy-filter-pills .tpl-filter-pill").forEach((p) => {
          p.classList.toggle("active", p.dataset.lstatus === "all");
        });
        document.getElementById("legacy-goto-step3-btn").disabled = Boolean(pv.is_exact_duplicate_batch);
        renderLegacyDiffTable();
        setLegacyStep(2);
      } catch (err) { showToast("旧表预览失败：" + err.message, "error", 5000); }
    };
    document.querySelectorAll("#legacy-filter-pills .tpl-filter-pill").forEach((pill) => {
      pill.onclick = () => {
        state.legacyFilterStatus = pill.dataset.lstatus || "all";
        document.querySelectorAll("#legacy-filter-pills .tpl-filter-pill").forEach((p) => p.classList.toggle("active", p === pill));
        renderLegacyDiffTable();
      };
    });
    document.getElementById("legacy-back-step1-btn").onclick = () => setLegacyStep(1);
    document.getElementById("legacy-goto-step3-btn").onclick = () => {
      if (!state.legacyPreview || state.legacyPreview.is_exact_duplicate_batch) return;
      renderLegacyConfirmSummary();
      setLegacyStep(3);
    };
    document.getElementById("legacy-back-step2-btn").onclick = () => setLegacyStep(2);
    document.getElementById("legacy-commit-btn").onclick = async () => {
      const pv = state.legacyPreview; if (!pv) return;
      const selectedNew = Array.from(state.legacySelectedNewIds);
      const decisions = Object.values(state.legacyConflictDecisions);
      try {
        const res = await apiFetch("/api/legacy/commit", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            archive_path: pv.archive_path,
            orig_filename: pv.orig_filename,
            file_sha256: pv.file_sha256,
            file_md5: pv.file_md5,
            template_id: pv.template_id,
            source_key: pv.source_key,
            sheet_name: pv.selected_sheet,
            selected_new_row_ids: selectedNew,
            conflict_decisions: decisions,
          }),
        });
        state.legacyPreview = null;
        setLegacyStep(1);
        closeLegacyDrawer();
        setFeedbackBanner("ledger-feedback", res.message, "success");
        showToast(res.message, "success", 4500);
        await refreshStatus();
        if (document.getElementById("query-template-select")?.value === pv.template_id) {
          await refreshLedgerDashboard({ refreshOverview: true });
        }
      } catch (err) { showToast("旧表导入失败：" + err.message, "error", 5000); }
    };

    // 模板中心：模板库搜索筛选、预览弹窗、双入口（上传 + 专用收件目录）与升级保存
    document.getElementById("open-tpl-add-btn").onclick = () => switchTemplateSubView("add", { resetEditor: true });
    document.getElementById("back-to-tpl-library-btn").onclick = () => {
      switchTemplateSubView("library");
      refreshTemplates().catch(() => {});
    };
    document.getElementById("tpl-search-input").addEventListener("input", (ev) => {
      state.templateSearchKeyword = ev.target.value || "";
      renderTemplateLibrary();
    });
    // 限定作用域至 #view-templates，避免覆盖续记抽屉 #legacy-filter-pills 的筛选点击事件
    document.querySelectorAll("#view-templates .tpl-filter-pill").forEach((pill) => {
      pill.onclick = () => {
        state.templateFormatFilter = pill.dataset.format || "all";
        document.querySelectorAll("#view-templates .tpl-filter-pill").forEach((p) => p.classList.toggle("active", p === pill));
        renderTemplateLibrary();
      };
    });
    document.getElementById("tpl-save-target-select").onchange = (ev) => {
      const targetId = ev.target.value || "";
      state.editingTemplateId = targetId || null;
      if (targetId) {
        const hit = state.templates.find((t) => t.template_id === targetId);
        if (hit && !document.getElementById("tpl-name-input").value.trim()) {
          document.getElementById("tpl-name-input").value = hit.name;
        }
      }
    };
    document.getElementById("tpl-inbox-copy-btn").onclick = copyInboxDirPath;
    document.getElementById("tpl-inbox-refresh-btn").onclick = () => {
      refreshTemplateInbox().then(() => showToast("已刷新专用收件目录", "info", 1800)).catch((e) => showToast(e.message, "error"));
    };
    document.getElementById("tpl-inbox-scan-path-btn").onclick = () => {
      scanTemplateFromInbox(document.getElementById("tpl-inbox-path-input").value);
    };
    document.getElementById("tpl-inbox-path-input").addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") {
        ev.preventDefault();
        scanTemplateFromInbox(ev.target.value);
      }
    });

    document.getElementById("tpl-scan-btn").onclick = async () => {
      const fi = document.getElementById("tpl-file-input");
      if (!fi.files.length) return setFeedbackBanner("tpl-feedback", "请先选择 .xlsx 或 .docx 文件。", "warning");
      const fd = new FormData(); fd.append("file", fi.files[0]);
      try {
        const scan = await apiFetch("/api/templates/scan", { method: "POST", body: fd });
        applyScanResultToEditor(scan, `来源：浏览器上传只读副本（${fi.files[0].name}）· 未自动入库`);
        setFeedbackBanner("tpl-feedback", "扫描完成，请核对版式预览与右侧字段映射后试填或确认保存。", "success");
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
        const desc = (document.getElementById("tpl-desc-input")?.value || "").trim();
        const targetTid = document.getElementById("tpl-save-target-select")?.value || state.editingTemplateId || "";
        const qs = targetTid ? `?template_id=${encodeURIComponent(targetTid)}` : "";
        const res = await apiFetch(`/api/templates/save${qs}`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            name,
            aliases,
            description: desc,
            archived_path: state.scannedTemplate.archived_path,
            orig_file_sha256: state.scannedTemplate.orig_file_sha256,
            spec: sp,
          }),
        });
        const msg = `已保存模板「${name}」（v${res.version_no}），返回模板库即可预览或在对话中使用！`;
        stEl.textContent = msg; stEl.className = "status-msg";
        setFeedbackBanner("tpl-feedback", msg, "success"); showToast(msg, "success");
        await refreshTemplates();
        if (state.supportsTemplateInbox) {
          refreshTemplateInbox().catch(() => {});
        }
      } catch (err) {
        stEl.textContent = "保存失败：" + err.message; stEl.className = "status-msg";
        setFeedbackBanner("tpl-feedback", "保存失败：" + err.message, "error"); showToast(err.message, "error");
      }
    };
  }

  (async () => {
    initThemeController();
    bindEvents();
    try {
      await refreshStatus();
      await detectRecordDeleteSupport();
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
