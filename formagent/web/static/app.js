/**
 * FormAgent 统一单页三入口前端控制器（纯原生 ES6，零外部依赖）。
 *
 * 功能分区：
 *   1. 全局状态、安全转义、Toast 与内联提示横幅
 *   2. 运行状态、模板列表与默认入口自动选模板
 *   3. 主导航、键盘无障碍（Ctrl+Enter / Esc / 左右方向键）与运行信息弹层
 *   4. 入口 1：智能填表（一键示例草稿、手改锁、即时试算、防连点确认与下载结果卡）
 *   5. 入口 2：台账与续记（中文字段下拉筛选、双视图、中文详情、旧表续记中文徽标）
 *   6. 入口 3：模板中心（扫描预警、角色冲突预检、试填下载、不可变新版本保存）
 */
(() => {
  "use strict";

  // ==================== 【块 1】全局状态与通用工具 ====================
  // 全局轻量状态容器（不存放任何外部模型密钥）
  const appState = {
    status: null,
    templates: [],
    scannedTemplate: null,
    draft: null,
    idempotencyKey: generateIdempotencyKey(),
    isCommitting: false,
    legacyPreview: null,
    lastQuerySpec: null,
    followUpQuestions: [],
    activeTab: "entry",
  };

  // 数据来源内部值与中文徽标映射
  const SOURCE_LABELS = {
    agent_entry: { text: "智能填表", cls: "badge-agent" },
    legacy_import: { text: "旧表导入", cls: "badge-legacy" },
    manual_revision: { text: "人工修订", cls: "badge-revision" },
  };

  // 旧表续记预览状态内部值与中文徽标映射
  const LEGACY_STATUS_LABELS = {
    new_row: { text: "新增行", cls: "badge-new" },
    existing_match: { text: "已存在（跳过）", cls: "badge-skip" },
    matched_unchanged: { text: "已存在（跳过）", cls: "badge-skip" },
    conflict_row: { text: "存在差异（待裁决）", cls: "badge-conflict" },
    uncertain_row: { text: "待核实", cls: "badge-revision" },
  };

  // 一键体验虚构示例定义（仅调用提取接口填充草稿，严禁自动确认入账）
  const DEMO_EXAMPLES = {
    material_missing_year: {
      templateHint: "混合单位安全版",
      resetDraft: true,
      text: "12 月 16 日阳光花园二期进了两批料，华东建材供货。螺纹钢 12.5 吨，每吨 3850 元，C30 混凝土 40 方，每方 420 元。",
    },
    material_followup: {
      templateHint: null,
      resetDraft: false,
      text: "2026 年，验收人张三",
    },
    material_missing_price: {
      templateHint: "混合单位安全版",
      resetDraft: true,
      text: "今天阳光花园二期进了两批料，华东建材供货，验收人张三。螺纹钢 10 吨，每吨 3800 元，袋装水泥 15 吨。",
    },
    expense_travel: {
      templateHint: "报销",
      resetDraft: true,
      text: "2026 年 12 月 16 日工程部李四申请工地差旅报销，高铁往返 2 张 680 元，现场住宿 1 张 320 元。",
    },
  };

  const TAB_ORDER = ["entry", "ledger", "templates"];

  function generateIdempotencyKey() {
    return "idem_" + Date.now().toString(36) + "_" + Math.random().toString(36).slice(2, 10);
  }

  // 统一 HTML 安全转义函数，杜绝 DOM XSS 与表格结构破坏
  function escapeHtml(val) {
    return String(val ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  // 在右上角显示非阻断 Toast 提示条（替代 window.alert，最多同时保留 2 条避免遮挡表单）
  function showToast(message, type = "info", durationMs = 3000) {
    const container = document.getElementById("toast-container");
    if (!container) return;
    const text = String(message || "");

    // 同一文案去重并置顶刷新，防止连点重复刷屏
    Array.from(container.querySelectorAll(".toast")).forEach((existing) => {
      if (existing.dataset.msg === text) existing.remove();
    });
    // 严格限制同时最多展示 2 条，避免遮挡右上角字段与导航栏
    while (container.children.length >= 2) {
      container.firstElementChild.remove();
    }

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
      window.setTimeout(() => {
        if (toast.isConnected) toast.remove();
      }, type === "error" ? Math.max(durationMs, 4200) : durationMs);
    }
  }

  // 更新各入口顶部内联错误或状态横幅，便于用户在页面内持续查看原因与建议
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
    closeBtn.setAttribute("aria-label", "关闭提示横幅");
    closeBtn.textContent = "×";
    closeBtn.onclick = () => setFeedbackBanner(bannerId, "");
    el.innerHTML = "";
    el.append(span, closeBtn);
  }

  // 统一 HTTP 请求封装，自动提取后端 detail 中文错误消息
  async function apiFetch(url, options = {}) {
    const resp = await fetch(url, options);
    const contentType = resp.headers.get("content-type") || "";
    if (!resp.ok) {
      let detail = `请求失败 (${resp.status})`;
      if (contentType.includes("application/json")) {
        const errData = await resp.json();
        detail = errData.detail || JSON.stringify(errData);
      }
      throw new Error(detail);
    }
    if (contentType.includes("application/json")) {
      return await resp.json();
    }
    return resp;
  }

  // 格式化来源徽标 HTML
  function renderSourceBadge(sourceType) {
    const meta = SOURCE_LABELS[sourceType] || { text: sourceType || "未知来源", cls: "badge-legacy" };
    return `<span class="data-badge ${meta.cls}">${escapeHtml(meta.text)}</span>`;
  }

  // 格式化旧表预览状态徽标 HTML
  function renderLegacyStatusBadge(diffStatus) {
    const meta = LEGACY_STATUS_LABELS[diffStatus] || { text: diffStatus || "待核对", cls: "badge-skip" };
    return `<span class="data-badge ${meta.cls}">${escapeHtml(meta.text)}</span>`;
  }

  // 从模板 spec 构造 field_key -> 中文 label 映射表
  function buildFieldLabelMap(templateId) {
    const tpl = appState.templates.find((t) => t.template_id === templateId);
    const labelMap = {};
    if (!tpl || !tpl.spec) return labelMap;
    for (const hf of tpl.spec.header_fields || []) {
      if (hf.field_key && hf.label) labelMap[hf.field_key] = hf.label;
    }
    for (const col of tpl.spec.detail_table?.columns || []) {
      if (col.field_key && col.label) labelMap[col.field_key] = col.label;
    }
    return labelMap;
  }

  // 按文件名从响应头解析下载名称，回退到默认中文文件名
  function extractFilenameFromHeader(resp, fallbackName) {
    const disp = resp.headers.get("content-disposition") || "";
    const utfMatch = disp.match(/filename\*=UTF-8''([^;]+)/i);
    if (utfMatch && utfMatch[1]) {
      try {
        return decodeURIComponent(utfMatch[1]);
      } catch {
        return fallbackName;
      }
    }
    const plainMatch = disp.match(/filename="([^"]+)"/i);
    if (plainMatch && plainMatch[1]) return plainMatch[1];
    return fallbackName;
  }

  // ==================== 【块 2】运行状态、模板列表与默认选择 ====================
  async function refreshStatus() {
    const data = await apiFetch("/api/status");
    appState.status = data;
    const badge = document.getElementById("mode-badge");
    const badgeText = document.getElementById("mode-badge-text");
    const isLlm = data.mode === "llm";
    badge.className = "status-pill " + (isLlm ? "status-pill-llm" : "status-pill-offline");
    badgeText.textContent = isLlm ? `兼容模型 · ${data.llm_model}` : "本地离线 · 数据不出本机";

    // 将路径与同步序号收纳进「运行信息」弹层，保持顶栏清爽
    document.getElementById("info-mode").textContent = isLlm
      ? `兼容模型模式（${data.llm_model}）`
      : "本地离线模式 · 数据不出本机";
    document.getElementById("info-timezone").textContent = data.timezone || "-";
    document.getElementById("info-data-dir").textContent = data.data_dir || "-";
    document.getElementById("info-sync-seq").textContent = String(data.cache_epoch ?? "-");

    document.getElementById("llm-enabled-chk").checked = Boolean(data.llm_enabled);
    document.getElementById("llm-base-url").value = data.llm_base_url || "";
    document.getElementById("llm-model").value = data.llm_model || "";
  }

  // 查找优先默认模板（若存在名称含「混合单位安全版」的模板则优先选中）
  function findPreferredTemplateId() {
    if (!appState.templates.length) return "";
    const safe = appState.templates.find((t) => String(t.name || "").includes("混合单位安全版"));
    return safe ? safe.template_id : appState.templates[0].template_id;
  }

  // 按当前查账模板同步刷新「筛选字段」中文下拉框
  function refreshQueryCustomFieldOptions() {
    const sel = document.getElementById("query-custom-key");
    if (!sel) return;
    const prevVal = sel.value;
    const tid = document.getElementById("query-template-select").value;
    const tpl = appState.templates.find((t) => t.template_id === tid);

    sel.innerHTML = "";
    const allOpt = document.createElement("option");
    allOpt.value = "";
    allOpt.textContent = "全部字段";
    sel.appendChild(allOpt);

    if (tpl && tpl.spec) {
      const hdrFields = tpl.spec.header_fields || [];
      if (hdrFields.length) {
        const hdrGroup = document.createElement("optgroup");
        hdrGroup.label = "表头字段";
        hdrFields.forEach((hf) => {
          const opt = document.createElement("option");
          opt.value = hf.field_key;
          opt.textContent = hf.label || hf.field_key;
          hdrGroup.appendChild(opt);
        });
        sel.appendChild(hdrGroup);
      }

      const detCols = tpl.spec.detail_table?.columns || [];
      if (detCols.length) {
        const detGroup = document.createElement("optgroup");
        detGroup.label = "明细字段";
        detCols.forEach((col) => {
          const opt = document.createElement("option");
          opt.value = col.field_key;
          opt.textContent = col.label || col.field_key;
          detGroup.appendChild(opt);
        });
        sel.appendChild(detGroup);
      }
    }

    if (prevVal && Array.from(sel.options).some((o) => o.value === prevVal)) {
      sel.value = prevVal;
    }
  }

  async function refreshTemplates() {
    const data = await apiFetch("/api/templates");
    appState.templates = data.templates || [];
    const preferredId = findPreferredTemplateId();
    const selectors = ["entry-template-select", "legacy-template-select", "query-template-select"];

    for (const sid of selectors) {
      const sel = document.getElementById(sid);
      const prevVal = sel.value;
      sel.innerHTML = "";
      if (appState.templates.length === 0) {
        const opt = document.createElement("option");
        opt.value = "";
        opt.textContent = "暂无已配置模板，请先前往模板中心创建";
        sel.appendChild(opt);
      } else {
        for (const t of appState.templates) {
          const opt = document.createElement("option");
          opt.value = t.template_id;
          const typeLabel = t.file_type === "docx" ? "Word" : "Excel";
          opt.textContent = `${t.name}（v${t.version_no || 1} · ${typeLabel}）`;
          sel.appendChild(opt);
        }
        if (prevVal && appState.templates.some((x) => x.template_id === prevVal)) {
          sel.value = prevVal;
        } else if (preferredId) {
          sel.value = preferredId;
        }
      }
    }

    // 同步空模板提示与查账字段中文下拉
    const noTplTip = document.getElementById("entry-no-template-tip");
    noTplTip.classList.toggle("hidden", appState.templates.length > 0);
    refreshQueryCustomFieldOptions();
  }

  // ==================== 【块 3】导航切换、弹层抽屉与键盘无障碍 ====================
  function switchTab(tabName) {
    const target = TAB_ORDER.includes(tabName) ? tabName : "entry";
    appState.activeTab = target;
    document.querySelectorAll(".tab-btn").forEach((b) => {
      const active = b.dataset.tab === target;
      b.classList.toggle("active", active);
      b.setAttribute("aria-selected", active ? "true" : "false");
      b.setAttribute("tabindex", active ? "0" : "-1");
    });
    document.querySelectorAll(".tab-panel").forEach((p) => {
      p.classList.toggle("active", p.id === `tab-${target}`);
    });
  }

  function closeRuntimePopover() {
    const pop = document.getElementById("runtime-info-popover");
    const btn = document.getElementById("toggle-runtime-info-btn");
    if (pop) pop.classList.add("hidden");
    if (btn) btn.setAttribute("aria-expanded", "false");
  }

  function closeLlmDrawer() {
    const drawer = document.getElementById("llm-drawer");
    const btn = document.getElementById("toggle-llm-drawer-btn");
    if (drawer) drawer.classList.add("hidden");
    if (btn) btn.setAttribute("aria-expanded", "false");
  }

  function closeRecordDetail() {
    const modal = document.getElementById("record-detail-modal");
    if (modal) modal.classList.add("hidden");
  }

  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
    // 支持在导航栏内使用左右方向键切换入口
    btn.addEventListener("keydown", (ev) => {
      if (ev.key !== "ArrowRight" && ev.key !== "ArrowLeft") return;
      ev.preventDefault();
      const idx = TAB_ORDER.indexOf(btn.dataset.tab);
      const nextIdx = ev.key === "ArrowRight"
        ? (idx + 1) % TAB_ORDER.length
        : (idx - 1 + TAB_ORDER.length) % TAB_ORDER.length;
      const nextTab = TAB_ORDER[nextIdx];
      switchTab(nextTab);
      const nextBtn = document.querySelector(`.tab-btn[data-tab="${nextTab}"]`);
      if (nextBtn) nextBtn.focus();
    });
  });

  // 运行信息弹层开关与外部点击收起
  document.getElementById("toggle-runtime-info-btn").addEventListener("click", (ev) => {
    ev.stopPropagation();
    const pop = document.getElementById("runtime-info-popover");
    const willOpen = pop.classList.contains("hidden");
    closeLlmDrawer();
    pop.classList.toggle("hidden", !willOpen);
    ev.currentTarget.setAttribute("aria-expanded", willOpen ? "true" : "false");
  });

  document.addEventListener("click", (ev) => {
    const anchor = ev.target.closest(".popover-anchor");
    if (!anchor) closeRuntimePopover();
  });

  // 模型配置抽屉开关
  document.getElementById("toggle-llm-drawer-btn").addEventListener("click", () => {
    const drawer = document.getElementById("llm-drawer");
    const willOpen = drawer.classList.contains("hidden");
    closeRuntimePopover();
    drawer.classList.toggle("hidden", !willOpen);
    document.getElementById("toggle-llm-drawer-btn").setAttribute("aria-expanded", willOpen ? "true" : "false");
  });
  document.getElementById("close-llm-drawer-btn").addEventListener("click", closeLlmDrawer);

  document.getElementById("save-llm-cfg-btn").addEventListener("click", async () => {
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
      closeLlmDrawer();
      showToast("模型运行配置已更新（仅内存生效，未写入磁盘）", "success");
    } catch (err) {
      showToast(err.message, "error", 6500);
    }
  });

  // 全局 Esc 键收起弹层、模型配置抽屉与单据详情层
  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape") {
      closeRuntimePopover();
      closeLlmDrawer();
      closeRecordDetail();
    }
  });

  document.getElementById("entry-goto-templates-btn").addEventListener("click", () => switchTab("templates"));

  // ==================== 【块 4】入口 3：模板中心三步中文绑定 ====================
  function renderBindingRows(containerId, items, isHeader) {
    const box = document.getElementById(containerId);
    box.innerHTML = "";
    const hdrRow = document.createElement("div");
    hdrRow.className = "binding-row binding-header" + (isHeader ? " binding-row-header" : "");
    hdrRow.innerHTML = isHeader
      ? "<span>中文字段名</span><span>目标格/占位符</span><span>类型</span><span>语义角色</span><span class=\"chk-col\">必填</span><span class=\"chk-col\">操作</span>"
      : "<span>中文列名</span><span>列号</span><span>类型</span><span>语义角色</span><span class=\"chk-col\">必填</span><span class=\"chk-col\">公式列</span><span class=\"chk-col\">操作</span>";
    box.appendChild(hdrRow);

    items.forEach((item, idx) => {
      const row = document.createElement("div");
      row.className = "binding-row" + (isHeader ? " binding-row-header" : "");

      const lblInput = document.createElement("input");
      lblInput.type = "text";
      lblInput.value = item.label || "";
      lblInput.placeholder = "中文名称";
      lblInput.onchange = () => {
        item.label = lblInput.value;
        // 保留原始英文占位符别名（如 Word），避免修改中文名后丢失匹配线索
        const prevAliases = Array.isArray(item.aliases) ? item.aliases : [];
        const rawRef = isHeader ? item.target_ref : item.column_ref;
        const nextAliases = [lblInput.value];
        if (rawRef && prevAliases.includes(rawRef) && !nextAliases.includes(rawRef)) {
          nextAliases.push(rawRef);
        }
        item.aliases = nextAliases;
      };

      const refInput = document.createElement("input");
      refInput.type = "text";
      refInput.value = isHeader ? (item.target_ref || "") : (item.column_ref || "");
      refInput.placeholder = isHeader ? "格坐标/占位符" : "列字母/列号";
      refInput.onchange = () => {
        if (isHeader) item.target_ref = refInput.value;
        else item.column_ref = refInput.value;
      };

      const typeSel = document.createElement("select");
      [["text", "文本"], ["number", "数值"], ["integer", "整数"], ["date", "日期"]].forEach(([v, t]) => {
        const o = document.createElement("option");
        o.value = v;
        o.textContent = t;
        typeSel.appendChild(o);
      });
      typeSel.value = item.field_type || "text";
      typeSel.onchange = () => { item.field_type = typeSel.value; };

      const roleSel = document.createElement("select");
      [
        ["none", "普通字段"],
        ["date", "业务日期"],
        ["subject", "核心对象"],
        ["material_or_item", "品名/科目"],
        ["spec", "规格"],
        ["unit", "单位"],
        ["quantity", "数量"],
        ["unit_price", "单价"],
        ["amount", "金额"],
        ["business_key", "业务编码"],
      ].forEach(([v, t]) => {
        const o = document.createElement("option");
        o.value = v;
        o.textContent = t;
        roleSel.appendChild(o);
      });
      roleSel.value = item.semantic_role || "none";
      roleSel.onchange = () => { item.semantic_role = roleSel.value; };

      const reqChk = document.createElement("input");
      reqChk.type = "checkbox";
      reqChk.checked = Boolean(item.required);
      reqChk.title = "必填";
      reqChk.onchange = () => { item.required = reqChk.checked; };

      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "btn btn-secondary btn-sm";
      delBtn.textContent = "删";
      delBtn.onclick = () => {
        items.splice(idx, 1);
        renderBindingRows(containerId, items, isHeader);
      };

      if (isHeader) {
        row.append(lblInput, refInput, typeSel, roleSel, reqChk, delBtn);
      } else {
        const flagChk = document.createElement("input");
        flagChk.type = "checkbox";
        flagChk.checked = Boolean(item.is_formula_col);
        flagChk.title = "公式列（只读跳过）";
        flagChk.onchange = () => { item.is_formula_col = flagChk.checked; };
        row.append(lblInput, refInput, typeSel, roleSel, reqChk, flagChk, delBtn);
      }
      box.appendChild(row);
    });
  }

  // 与后端 validate_template_spec 同口径的前端角色冲突预检
  function validateTemplateSpecRolesClient(spec) {
    const hdrUnique = { subject: "核心对象", date: "业务日期", business_key: "业务编码" };
    const detUnique = {
      material_or_item: "品名/科目",
      quantity: "数量",
      unit: "单位",
      unit_price: "单价",
      amount: "金额",
      business_key: "业务编码",
    };
    const hdrSeen = {};
    for (const hf of spec.header_fields || []) {
      if (hdrUnique[hf.semantic_role]) {
        hdrSeen[hf.semantic_role] = hdrSeen[hf.semantic_role] || [];
        hdrSeen[hf.semantic_role].push(hf.label);
      }
    }
    for (const [role, labels] of Object.entries(hdrSeen)) {
      if (labels.length > 1) {
        throw new Error(`表头语义角色冲突：「${hdrUnique[role]}」被多个字段重复绑定（${labels.join("、")}），请仅保留一个。`);
      }
    }
    if (spec.detail_table && spec.detail_table.enabled) {
      const detSeen = {};
      for (const col of spec.detail_table.columns || []) {
        if (detUnique[col.semantic_role]) {
          detSeen[col.semantic_role] = detSeen[col.semantic_role] || [];
          detSeen[col.semantic_role].push(col.label);
        }
      }
      for (const [role, labels] of Object.entries(detSeen)) {
        if (labels.length > 1) {
          throw new Error(`明细语义角色冲突：「${detUnique[role]}」被多个列重复绑定（${labels.join("、")}），请仅保留一个。`);
        }
      }
    }
  }

  document.getElementById("tpl-scan-btn").addEventListener("click", async () => {
    const fileInput = document.getElementById("tpl-file-input");
    if (!fileInput.files.length) {
      setFeedbackBanner("tpl-feedback", "请先选择一个 .xlsx 或 .docx 模板文件。", "warning");
      showToast("请先选择模板文件", "warning");
      return;
    }
    const fd = new FormData();
    fd.append("file", fileInput.files[0]);
    try {
      setFeedbackBanner("tpl-feedback", "");
      const scan = await apiFetch("/api/templates/scan", { method: "POST", body: fd });
      appState.scannedTemplate = scan;

      const warnBox = document.getElementById("tpl-warnings");
      if (scan.warnings && scan.warnings.length) {
        warnBox.classList.remove("hidden");
        warnBox.innerHTML = "<strong>结构预警：</strong><ul>" + scan.warnings.map((w) => `<li>${escapeHtml(w)}</li>`).join("") + "</ul>";
      } else {
        warnBox.classList.add("hidden");
      }

      const previewBox = document.getElementById("tpl-preview-box");
      if (scan.file_type === "xlsx") {
        const firstSheet = scan.sheet_names[0];
        const grid = (scan.excel_grids && scan.excel_grids[firstSheet]) || [];
        const mergedText = (scan.merged_ranges[firstSheet] || []).map(escapeHtml).join("，") || "无";
        let html = `<p class="preview-meta">工作表：<strong>${escapeHtml(firstSheet)}</strong>　|　合并区域：${mergedText}</p><table><tbody>`;
        grid.forEach((r) => {
          html += "<tr>";
          r.forEach((cell) => {
            const cls = cell.is_formula ? "cell-formula" : "";
            html += `<td class="${cls}" title="${escapeHtml(cell.coord)}">${escapeHtml(cell.value || "")}</td>`;
          });
          html += "</tr>";
        });
        html += "</tbody></table>";
        previewBox.innerHTML = html;
      } else {
        const phText = (scan.word_placeholders || []).map(escapeHtml).join("、") || "无";
        previewBox.innerHTML = `<div class="empty-state"><p><strong>Word 占位符：</strong>${phText}</p><p>检测到表格数量：${escapeHtml((scan.word_tables || []).length)}</p></div>`;
      }

      const spec = scan.suggested_spec;
      document.getElementById("tpl-ledger-mode").value = spec.ledger_mode;
      document.getElementById("tpl-start-row").value = spec.detail_table.start_row || 7;
      document.getElementById("tpl-max-rows").value = spec.detail_table.max_rows ?? "";
      renderBindingRows("tpl-header-bindings", spec.header_fields, true);
      renderBindingRows("tpl-detail-bindings", spec.detail_table.columns, false);
      document.getElementById("tpl-preview-download-link").classList.add("hidden");
      setFeedbackBanner("tpl-feedback", "模板结构已扫描完成，请核对右侧字段映射后试填或保存新版本。", "success");
      showToast("模板扫描成功", "success");
    } catch (err) {
      setFeedbackBanner("tpl-feedback", "模板扫描失败：" + err.message, "error");
      showToast(err.message, "error", 6500);
    }
  });

  document.getElementById("add-header-binding-btn").addEventListener("click", () => {
    if (!appState.scannedTemplate) {
      setFeedbackBanner("tpl-feedback", "请先上传并扫描模板，再新增表头字段。", "warning");
      return;
    }
    const list = appState.scannedTemplate.suggested_spec.header_fields;
    list.push({
      field_key: "hdr_" + (list.length + 1),
      label: "新表头字段",
      aliases: ["新表头字段"],
      field_type: "text",
      required: false,
      semantic_role: "none",
      sheet_name: appState.scannedTemplate.sheet_names[0] || null,
      target_ref: "B2",
    });
    renderBindingRows("tpl-header-bindings", list, true);
  });

  document.getElementById("add-detail-binding-btn").addEventListener("click", () => {
    if (!appState.scannedTemplate) {
      setFeedbackBanner("tpl-feedback", "请先上传并扫描模板，再新增明细列。", "warning");
      return;
    }
    const list = appState.scannedTemplate.suggested_spec.detail_table.columns;
    list.push({
      field_key: "col_" + (list.length + 1),
      label: "新明细列",
      aliases: ["新明细列"],
      field_type: "text",
      required: false,
      semantic_role: "none",
      column_ref: "B",
      is_formula_col: false,
    });
    renderBindingRows("tpl-detail-bindings", list, false);
  });

  function collectCurrentTemplateSpec() {
    const scan = appState.scannedTemplate;
    if (!scan) throw new Error("请先上传并扫描模板");
    const spec = scan.suggested_spec;
    spec.ledger_mode = document.getElementById("tpl-ledger-mode").value;
    spec.detail_table.start_row = parseInt(document.getElementById("tpl-start-row").value || "7", 10);
    const maxRowsRaw = document.getElementById("tpl-max-rows").value.trim();
    spec.detail_table.max_rows = maxRowsRaw ? parseInt(maxRowsRaw, 10) : null;
    spec.detail_table.enabled = spec.detail_table.columns.length > 0;
    return spec;
  }

  document.getElementById("tpl-preview-download-link").addEventListener("click", () => {
    showToast("已触发试填副本下载", "info");
  });

  document.getElementById("tpl-preview-render-btn").addEventListener("click", async () => {
    try {
      const spec = collectCurrentTemplateSpec();
      const sampleHeader = {};
      spec.header_fields.forEach((f) => {
        sampleHeader[f.field_key] = f.field_type === "date" ? "2026-12-16" : `样例${f.label}`;
      });
      const sampleItem = {};
      spec.detail_table.columns.forEach((c) => {
        if (!c.is_formula_col) {
          sampleItem[c.field_key] = c.field_type in { number: 1, integer: 1 } ? 10 : `样例${c.label}`;
        }
      });
      const res = await apiFetch("/api/templates/preview-render", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          archived_path: appState.scannedTemplate.archived_path,
          spec,
          header: sampleHeader,
          items: [sampleItem],
        }),
      });
      const link = document.getElementById("tpl-preview-download-link");
      link.href = res.download_url;
      link.classList.remove("hidden");
      setFeedbackBanner("tpl-feedback", "试填副本已生成，请点击「下载试填副本」核对版式。", "success");
      showToast("试填副本已生成", "success");
    } catch (err) {
      setFeedbackBanner("tpl-feedback", "试填生成失败：" + err.message, "error");
      showToast(err.message, "error", 6500);
    }
  });

  document.getElementById("tpl-save-version-btn").addEventListener("click", async () => {
    const statusEl = document.getElementById("tpl-save-status");
    try {
      const spec = collectCurrentTemplateSpec();
      validateTemplateSpecRolesClient(spec);
      const name = document.getElementById("tpl-name-input").value.trim();
      if (!name) throw new Error("请填写模板名称");
      const aliases = document.getElementById("tpl-aliases-input").value.split(/[,，]/).map((s) => s.trim()).filter(Boolean);
      const res = await apiFetch("/api/templates/save", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          name,
          aliases,
          description: "",
          archived_path: appState.scannedTemplate.archived_path,
          orig_file_sha256: appState.scannedTemplate.orig_file_sha256,
          spec,
        }),
      });
      const msg = `已保存模板「${name}」（版本 v${res.version_no}）`;
      statusEl.textContent = msg;
      statusEl.className = "status-msg";
      setFeedbackBanner("tpl-feedback", msg, "success");
      showToast(msg, "success");
      await refreshTemplates();
    } catch (err) {
      const msg = "保存失败：" + err.message;
      statusEl.textContent = msg;
      statusEl.className = "status-msg";
      setFeedbackBanner("tpl-feedback", msg, "error");
      showToast(err.message, "error", 6500);
    }
  });

  // ==================== 【块 5】入口 1：智能填表与手改锁 ====================
  function getSelectedEntryTemplate() {
    const tid = document.getElementById("entry-template-select").value;
    return appState.templates.find((t) => t.template_id === tid) || null;
  }

  function toFloatOrNullClient(val) {
    if (val === null || val === undefined || typeof val === "boolean") return null;
    if (typeof val === "number") return Number.isFinite(val) ? val : null;
    const txt = String(val).replace(/,/g, "").trim();
    if (!txt) return null;
    const n = Number(txt);
    return Number.isFinite(n) ? n : null;
  }

  // 与后端 compute_draft_totals 同口径的即时试算（严守手改锁，缺价绝不计 0）
  function recomputeDraftTotalsClient() {
    const tpl = getSelectedEntryTemplate();
    const draft = appState.draft;
    const totalEl = document.getElementById("entry-total-amount");
    const missEl = document.getElementById("entry-missing-price-count");
    if (!tpl || !draft) {
      totalEl.textContent = "暂无（缺单价/未配置）";
      missEl.textContent = "0";
      return null;
    }
    const roleCol = {};
    for (const c of (tpl.spec.detail_table?.columns || [])) {
      if (c.semantic_role && c.semantic_role !== "none" && !roleCol[c.semantic_role]) {
        roleCol[c.semantic_role] = c.field_key;
      }
    }
    const amtKey = roleCol.amount || "";
    const qtyKey = roleCol.quantity || "";
    const priceKey = roleCol.unit_price || "";
    const hasPriceCfg = Boolean(priceKey || amtKey);
    const lockedSet = new Set(draft.manually_edited_item_cells || []);

    let total = 0;
    let hasAmount = false;
    let missingCnt = 0;

    draft.items.forEach((row, idx) => {
      const qty = qtyKey ? toFloatOrNullClient(row[qtyKey]) : null;
      const price = priceKey ? toFloatOrNullClient(row[priceKey]) : null;
      const explicitAmt = amtKey ? toFloatOrNullClient(row[amtKey]) : null;
      const amtLocked = Boolean(amtKey && lockedSet.has(`${idx}.${amtKey}`));

      let amt = null;
      if (amtLocked) {
        amt = explicitAmt !== null ? Math.round(explicitAmt * 10000) / 10000 : null;
      } else if (qty !== null && price !== null) {
        amt = Math.round(qty * price * 10000) / 10000;
        if (amtKey) row[amtKey] = amt;
      } else if (explicitAmt !== null) {
        amt = Math.round(explicitAmt * 10000) / 10000;
      }

      if (hasPriceCfg && amt === null) {
        missingCnt += 1;
      } else if (amt !== null) {
        total += amt;
        hasAmount = true;
      }
    });

    const roundedTotal = hasAmount ? Math.round(total * 10000) / 10000 : null;
    totalEl.textContent = roundedTotal !== null ? `${roundedTotal} 元` : "暂无（缺单价/未配置）";
    missEl.textContent = String(missingCnt);
    return roundedTotal;
  }

  function updateEntryCapacityBadge(tpl, draft) {
    const countEl = document.getElementById("entry-row-count");
    const maxEl = document.getElementById("entry-max-rows-label");
    const warnEl = document.getElementById("entry-capacity-warning");
    const scrollHint = document.getElementById("entry-scroll-hint");
    const rowCnt = draft ? draft.items.length : 0;
    const maxRows = tpl && tpl.spec && tpl.spec.ledger_mode === "voucher" ? tpl.spec.detail_table?.max_rows : null;
    countEl.textContent = String(rowCnt);
    maxEl.textContent = maxRows !== null && maxRows !== undefined ? String(maxRows) : "不限";
    const over = maxRows !== null && maxRows !== undefined && rowCnt > maxRows;
    warnEl.classList.toggle("hidden", !over);
    scrollHint.classList.toggle("hidden", rowCnt <= 6);
  }

  // 渲染追问区（当用户手改补齐必填字段后自动消去陈旧追问，绝不绕过后端 422 校验）
  function renderFollowUpQuestions() {
    const tpl = getSelectedEntryTemplate();
    const draft = appState.draft;
    const qBox = document.getElementById("entry-questions");
    if (!qBox) return;

    let questions = Array.isArray(appState.followUpQuestions) ? appState.followUpQuestions : [];
    if (tpl && draft && questions.length) {
      questions = questions.filter((q) => {
        const fk = q.field_key || "";
        if (!fk) return true;
        // 若追问的是表头字段且用户已填入合法非残缺值，则自动移除该条陈旧追问
        if (Object.prototype.hasOwnProperty.call(draft.header || {}, fk)) {
          const v = String(draft.header[fk] ?? "").trim();
          if (v && !v.startsWith("MISSING_YEAR:")) return false;
        }
        return true;
      });
      appState.followUpQuestions = questions;
    }

    if (questions.length) {
      qBox.classList.remove("hidden");
      qBox.innerHTML = "<strong>待补充确认：</strong><ul>" + questions.map((q) => `<li>${escapeHtml(q.question)}</li>`).join("") + "</ul>";
    } else {
      qBox.classList.add("hidden");
      qBox.innerHTML = "";
    }
  }

  // 根据列语义返回更贴合阅读的列宽与对齐样式类
  function getDraftColClass(col) {
    if (col.semantic_role === "material_or_item") return "col-wide";
    if (col.semantic_role === "spec") return "col-spec";
    if (col.semantic_role === "unit") return "col-compact";
    if (col.semantic_role === "amount") return "col-amt";
    if (col.semantic_role === "quantity" || col.semantic_role === "unit_price" || col.field_type === "number" || col.field_type === "integer") {
      return "col-num";
    }
    return "col-spec";
  }

  function renderDraftEditor(scrollToBottom = false) {
    const tpl = getSelectedEntryTemplate();
    const draft = appState.draft;
    const hdrBox = document.getElementById("entry-header-editor");
    const itemsBox = document.getElementById("entry-items-editor");
    if (!tpl || !draft) {
      hdrBox.innerHTML = "";
      itemsBox.innerHTML = `<div class="empty-state"><p>请选择一个可用模板后开始录入或体验示例草稿。</p></div>`;
      updateEntryCapacityBadge(tpl, null);
      recomputeDraftTotalsClient();
      renderFollowUpQuestions();
      return;
    }

    recomputeDraftTotalsClient();
    updateEntryCapacityBadge(tpl, draft);

    const spec = tpl.spec;
    hdrBox.innerHTML = "";
    spec.header_fields.forEach((hf) => {
      const lbl = document.createElement("label");
      const locked = draft.manually_edited_header_keys.includes(hf.field_key);
      lbl.className = "field-label";
      const titleSpan = document.createElement("span");
      titleSpan.textContent = hf.label + (hf.required ? " *" : "");
      lbl.appendChild(titleSpan);
      if (locked) {
        const chip = document.createElement("span");
        chip.className = "lock-chip";
        chip.textContent = "已手改";
        lbl.appendChild(chip);
      }

      const inp = document.createElement("input");
      inp.type = "text";
      inp.value = draft.header[hf.field_key] ?? "";
      inp.placeholder = hf.required ? `请填写${hf.label}` : "选填";
      if (locked) inp.className = "cell-locked";
      inp.onchange = () => {
        draft.header[hf.field_key] = inp.value;
        if (!draft.manually_edited_header_keys.includes(hf.field_key)) {
          draft.manually_edited_header_keys.push(hf.field_key);
        }
        renderDraftEditor();
      };
      lbl.appendChild(inp);
      hdrBox.appendChild(lbl);
    });

    if (!draft.items.length) {
      itemsBox.innerHTML = "";
      const empty = document.createElement("div");
      empty.className = "empty-state";
      const p = document.createElement("p");
      p.textContent = "当前暂无明细行，可在左侧输入业务描述自动提取、点击上方示例体验，或直接手动新增一行。";
      const addBtn = document.createElement("button");
      addBtn.type = "button";
      addBtn.className = "btn btn-secondary btn-sm";
      addBtn.textContent = "+ 新增一行明细";
      addBtn.onclick = () => document.getElementById("entry-add-row-btn").click();
      empty.append(p, addBtn);
      itemsBox.appendChild(empty);
      renderFollowUpQuestions();
      return;
    }

    const cols = spec.detail_table.columns || [];
    const tbl = document.createElement("table");
    tbl.className = "draft-items-table";
    const theadWrap = document.createElement("thead");
    const thead = document.createElement("tr");
    cols.forEach((c) => {
      const th = document.createElement("th");
      th.className = getDraftColClass(c);
      if (c.field_type === "number" || c.field_type === "integer" || c.semantic_role === "amount" || c.semantic_role === "quantity" || c.semantic_role === "unit_price") {
        th.classList.add("num-cell");
      }
      th.textContent = c.label;
      thead.appendChild(th);
    });
    const opTh = document.createElement("th");
    opTh.className = "col-op";
    opTh.textContent = "操作";
    thead.appendChild(opTh);
    theadWrap.appendChild(thead);
    tbl.appendChild(theadWrap);

    const tbody = document.createElement("tbody");
    draft.items.forEach((rowObj, rIdx) => {
      const tr = document.createElement("tr");
      cols.forEach((c) => {
        const td = document.createElement("td");
        td.className = getDraftColClass(c);
        const cellId = `${rIdx}.${c.field_key}`;
        const isLocked = draft.manually_edited_item_cells.includes(cellId);
        const isNumericCol = c.field_type === "number" || c.field_type === "integer" || c.semantic_role === "amount" || c.semantic_role === "quantity" || c.semantic_role === "unit_price";

        const wrap = document.createElement("div");
        wrap.className = "cell-input-wrap";

        const inp = document.createElement("input");
        inp.type = "text";
        inp.value = rowObj[c.field_key] ?? "";
        if (isNumericCol) inp.classList.add("input-num");
        if (isLocked) inp.classList.add("cell-locked");
        inp.setAttribute("aria-label", `第 ${rIdx + 1} 行 ${c.label}`);
        inp.onchange = () => {
          rowObj[c.field_key] = inp.value === "" ? null : inp.value;
          if (!draft.manually_edited_item_cells.includes(cellId)) {
            draft.manually_edited_item_cells.push(cellId);
          }
          renderDraftEditor();
        };
        wrap.appendChild(inp);

        if (isLocked) {
          const lockTag = document.createElement("span");
          lockTag.className = "cell-lock-tag";
          lockTag.textContent = "已手改";
          wrap.appendChild(lockTag);
        }

        td.appendChild(wrap);
        tr.appendChild(td);
      });

      const delTd = document.createElement("td");
      delTd.className = "col-op";
      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "btn btn-ghost btn-sm";
      delBtn.textContent = "删行";
      delBtn.onclick = () => {
        draft.items.splice(rIdx, 1);
        // 同步重算手改锁行索引：删除当前行锁标记，并将大于当前行号的锁索引减 1
        draft.manually_edited_item_cells = draft.manually_edited_item_cells
          .map((cid) => {
            const dotPos = cid.indexOf(".");
            if (dotPos <= 0) return null;
            const rowNum = parseInt(cid.slice(0, dotPos), 10);
            const fKey = cid.slice(dotPos + 1);
            if (rowNum === rIdx) return null;
            if (rowNum > rIdx) return `${rowNum - 1}.${fKey}`;
            return cid;
          })
          .filter(Boolean);
        renderDraftEditor();
      };
      delTd.appendChild(delBtn);
      tr.appendChild(delTd);
      tbody.appendChild(tr);
    });
    tbl.appendChild(tbody);
    itemsBox.innerHTML = "";
    itemsBox.appendChild(tbl);
    if (scrollToBottom) {
      itemsBox.scrollTop = itemsBox.scrollHeight;
    }
    renderFollowUpQuestions();
  }

  function resetEntryDraft() {
    const tpl = getSelectedEntryTemplate();
    appState.followUpQuestions = [];
    appState.idempotencyKey = generateIdempotencyKey();
    document.getElementById("entry-download-link").classList.add("hidden");
    document.getElementById("entry-commit-status").classList.add("hidden");
    document.getElementById("entry-commit-status").textContent = "";
    document.getElementById("entry-success-card").classList.add("hidden");
    document.getElementById("entry-notices").classList.add("hidden");
    document.getElementById("entry-questions").classList.add("hidden");
    document.getElementById("entry-conflicts").classList.add("hidden");
    setFeedbackBanner("entry-feedback", "");

    if (!tpl) {
      appState.draft = null;
      renderDraftEditor();
      return;
    }
    appState.draft = {
      template_id: tpl.template_id,
      version_id: tpl.current_version_id,
      header: {},
      items: [],
      manually_edited_header_keys: [],
      manually_edited_item_cells: [],
      derived_hints: {},
    };
    renderDraftEditor();
  }

  async function runEntryExtract() {
    const tpl = getSelectedEntryTemplate();
    const userText = document.getElementById("entry-user-text").value.trim();
    if (!tpl) {
      setFeedbackBanner("entry-feedback", "请先选择或创建一个台账模板。", "warning");
      showToast("请先选择模板", "warning");
      return;
    }
    if (!userText) {
      setFeedbackBanner("entry-feedback", "请输入业务描述，或点击上方一键体验示例。", "warning");
      showToast("请输入业务描述", "warning");
      return;
    }
    const mode = appState.status && appState.status.mode === "llm" ? "llm" : "offline";
    const extractBtn = document.getElementById("entry-extract-btn");
    extractBtn.disabled = true;
    try {
      setFeedbackBanner("entry-feedback", "");
      const res = await apiFetch("/api/entry/extract", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          template_id: tpl.template_id,
          version_id: tpl.current_version_id,
          user_text: userText,
          current_draft: appState.draft,
          mode,
        }),
      });
      appState.draft = res.draft;
      appState.followUpQuestions = res.follow_up_questions || [];
      renderDraftEditor();

      const nBox = document.getElementById("entry-notices");
      if (res.notices && res.notices.length) {
        nBox.classList.remove("hidden");
        nBox.innerHTML = "<strong>提取提示：</strong><ul>" + res.notices.map((n) => `<li>${escapeHtml(n)}</li>`).join("") + "</ul>";
      } else {
        nBox.classList.add("hidden");
      }

      const cBox = document.getElementById("entry-conflicts");
      if (res.conflicts && res.conflicts.length) {
        cBox.classList.remove("hidden");
        cBox.innerHTML = "<strong>手改保护与冲突提示：</strong><ul>" + res.conflicts.map((c) => `<li>${escapeHtml(c.message)}</li>`).join("") + "</ul>";
      } else {
        cBox.classList.add("hidden");
      }

      // 保持与后端试算结果一致
      document.getElementById("entry-total-amount").textContent =
        res.computed_total_amount !== null ? `${res.computed_total_amount} 元` : "暂无（缺单价/未配置）";
      document.getElementById("entry-missing-price-count").textContent = String(res.missing_price_count || 0);
      showToast("草稿已解析更新，请核对后手动确认入账", "info");
    } catch (err) {
      setFeedbackBanner("entry-feedback", "智能解析失败：" + err.message, "error");
      showToast(err.message, "error", 6500);
    } finally {
      extractBtn.disabled = false;
    }
  }

  // 一键体验示例按钮绑定（严格只调提取接口生成草稿，绝不自动入账）
  document.querySelectorAll(".pill-btn[data-example]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const cfg = DEMO_EXAMPLES[btn.dataset.example];
      if (!cfg) return;
      if (cfg.templateHint) {
        const matchedTpl = appState.templates.find((t) => String(t.name || "").includes(cfg.templateHint));
        if (matchedTpl) {
          document.getElementById("entry-template-select").value = matchedTpl.template_id;
        }
      }
      if (cfg.resetDraft) {
        resetEntryDraft();
      }
      document.getElementById("entry-user-text").value = cfg.text;
      await runEntryExtract();
    });
  });

  document.getElementById("entry-new-draft-btn").addEventListener("click", () => {
    document.getElementById("entry-user-text").value = "";
    resetEntryDraft();
    showToast("已新建空白草稿", "info");
  });
  document.getElementById("entry-template-select").addEventListener("change", resetEntryDraft);
  document.getElementById("entry-extract-btn").addEventListener("click", runEntryExtract);

  // 业务描述框支持 Ctrl+Enter（或 macOS Cmd+Enter）快捷触发解析
  document.getElementById("entry-user-text").addEventListener("keydown", (ev) => {
    if ((ev.ctrlKey || ev.metaKey) && ev.key === "Enter") {
      ev.preventDefault();
      runEntryExtract();
    }
  });

  document.getElementById("entry-add-row-btn").addEventListener("click", () => {
    const tpl = getSelectedEntryTemplate();
    if (!tpl) {
      setFeedbackBanner("entry-feedback", "请先选择或创建一个台账模板。", "warning");
      return;
    }
    if (!appState.draft) resetEntryDraft();
    appState.draft.items.push({});
    renderDraftEditor(true);
  });

  document.getElementById("entry-download-link").addEventListener("click", () => {
    showToast("已触发原格式文件下载", "info");
  });
  document.getElementById("entry-success-download-btn").addEventListener("click", () => {
    showToast("已触发原格式文件下载", "info");
  });
  document.getElementById("entry-success-goto-ledger-btn").addEventListener("click", () => {
    const tpl = getSelectedEntryTemplate();
    if (tpl) {
      document.getElementById("query-template-select").value = tpl.template_id;
      refreshQueryCustomFieldOptions();
    }
    switchTab("ledger");
    document.getElementById("query-run-btn").click();
  });
  document.getElementById("entry-success-next-btn").addEventListener("click", () => {
    document.getElementById("entry-user-text").value = "";
    resetEntryDraft();
    showToast("已准备好录入下一笔新单据", "info");
  });

  document.getElementById("entry-commit-btn").addEventListener("click", async () => {
    if (!appState.draft || appState.isCommitting) return;
    const btn = document.getElementById("entry-commit-btn");
    const statusEl = document.getElementById("entry-commit-status");
    const origText = btn.textContent;
    appState.isCommitting = true;
    btn.disabled = true;
    btn.textContent = "正在核验并生成原格式文件...";
    setFeedbackBanner("entry-feedback", "");

    try {
      const res = await apiFetch("/api/entry/commit", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          idempotency_key: appState.idempotencyKey,
          draft: appState.draft,
          source_type: "agent_entry",
          extractor_mode: appState.status && appState.status.mode === "llm" ? "llm" : "offline",
        }),
      });

      const dlUrl = `/api/records/${encodeURIComponent(res.record_id)}/download`;
      // 成功卡片内已有醒目主下载按钮，隐藏上方重复下载链接避免视觉冗余
      const dl = document.getElementById("entry-download-link");
      dl.href = dlUrl;
      dl.classList.add("hidden");

      // 填充翠绿成功结果卡片
      document.getElementById("entry-success-title").textContent = res.message || "已正式确认入库并生成原格式文件";
      document.getElementById("entry-success-seq").textContent = `#${res.seq_no ?? "-"}`;
      document.getElementById("entry-success-id").textContent = res.record_id;
      document.getElementById("entry-success-total").textContent =
        res.computed_total_amount !== null && res.computed_total_amount !== undefined
          ? `${res.computed_total_amount} 元`
          : "暂无（缺价未计零）";
      document.getElementById("entry-success-replay").classList.toggle("hidden", !res.replayed);
      document.getElementById("entry-success-download-btn").href = dlUrl;
      document.getElementById("entry-success-card").classList.remove("hidden");

      statusEl.classList.add("hidden");
      statusEl.textContent = "";
      showToast(res.replayed ? "已拦截重复提交，返回原单据" : "确认入账成功，原格式文件已生成", res.replayed ? "warning" : "success");
      await refreshStatus();
    } catch (err) {
      const errMsg = "提交拦截 / 失败：" + err.message;
      statusEl.textContent = errMsg;
      statusEl.className = "status-msg hidden";
      setFeedbackBanner("entry-feedback", errMsg, "error");
      showToast(err.message, "error", 7000);
    } finally {
      appState.isCommitting = false;
      btn.disabled = false;
      btn.textContent = origText;
    }
  });

  // ==================== 【块 6】入口 2：共享台账查询、中文详情与旧表续记 ====================
  document.getElementById("query-template-select").addEventListener("change", () => {
    refreshQueryCustomFieldOptions();
  });

  document.getElementById("legacy-preview-btn").addEventListener("click", async () => {
    const tid = document.getElementById("legacy-template-select").value;
    const srcKey = document.getElementById("legacy-source-key").value.trim();
    const sheet = document.getElementById("legacy-sheet-name").value.trim();
    const fInput = document.getElementById("legacy-file-input");
    if (!tid || !srcKey || !fInput.files.length) {
      const msg = "请选择目标模板、填写来源标识名称并上传 .xlsx 原件。";
      setFeedbackBanner("ledger-feedback", msg, "warning");
      showToast(msg, "warning");
      return;
    }
    const fd = new FormData();
    fd.append("template_id", tid);
    fd.append("source_key", srcKey);
    if (sheet) fd.append("sheet_name", sheet);
    fd.append("file", fInput.files[0]);

    try {
      setFeedbackBanner("ledger-feedback", "");
      const preview = await apiFetch("/api/legacy/preview", { method: "POST", body: fd });
      appState.legacyPreview = { ...preview, template_id: tid, source_key: srcKey };
      const box = document.getElementById("legacy-preview-result");
      box.classList.remove("hidden");

      if (preview.is_exact_duplicate_batch) {
        box.innerHTML = `<div class="alert-box" style="margin:0;">${escapeHtml(preview.message)}</div>`;
        document.getElementById("legacy-commit-btn").classList.add("hidden");
        showToast("检测到完全相同的历史批次，已自动跳过", "warning");
        return;
      }
      let html = `<p class="preview-meta">解析工作表：<strong>${escapeHtml(preview.selected_sheet)}</strong>　|　新增 ${escapeHtml(preview.new_count)} 行　|　已存在跳过 ${escapeHtml(preview.matched_count)} 行　|　存在差异 ${escapeHtml(preview.conflict_count)} 行　|　自动排除合计行 ${escapeHtml((preview.summary_rows_skipped || []).length)} 行</p>`;
      html += "<table><thead><tr><th>行号</th><th>状态</th><th>业务键</th><th>说明</th><th>裁决（冲突行可选）</th></tr></thead><tbody>";
      preview.rows.forEach((r) => {
        const pidEsc = escapeHtml(r.preview_row_id);
        let decHtml = r.diff_status === "new_row"
          ? `<label class="checkbox-line" style="margin:0;"><input type="checkbox" class="legacy-new-chk" value="${pidEsc}" checked /><span>导入</span></label>`
          : "<span class=\"muted\">-</span>";
        if (r.diff_status === "conflict_row") {
          decHtml = `<select class="legacy-conflict-sel" data-pid="${pidEsc}" data-target="${escapeHtml(r.conflict_target_record_id || "")}">
            <option value="keep_existing">保留原值</option>
            <option value="overwrite">修订覆写（留审计）</option>
            <option value="insert_new">作为新行导入</option>
          </select>`;
        }
        html += `<tr><td class="num-text">${escapeHtml(r.source_row_no)}</td><td>${renderLegacyStatusBadge(r.diff_status)}</td><td class="num-text">${escapeHtml(r.business_key || "")}</td><td>${escapeHtml(r.diff_note || "")}</td><td>${decHtml}</td></tr>`;
      });
      html += "</tbody></table>";
      box.innerHTML = html;
      document.getElementById("legacy-commit-btn").classList.remove("hidden");
      showToast("旧表比对预览已生成，请确认导入范围与冲突裁决", "success");
    } catch (err) {
      setFeedbackBanner("ledger-feedback", "旧表预览失败：" + err.message, "error");
      showToast(err.message, "error", 6500);
    }
  });

  document.getElementById("legacy-commit-btn").addEventListener("click", async () => {
    const pv = appState.legacyPreview;
    if (!pv) return;
    const selectedNew = Array.from(document.querySelectorAll(".legacy-new-chk:checked")).map((el) => el.value);
    const decisions = Array.from(document.querySelectorAll(".legacy-conflict-sel")).map((sel) => ({
      preview_row_id: sel.dataset.pid,
      decision: sel.value,
      target_record_id: sel.dataset.target || null,
      reason: "网页人工冲突裁决",
    }));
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
      setFeedbackBanner("ledger-feedback", res.message, "success");
      showToast(res.message, "success");
      await refreshStatus();
    } catch (err) {
      setFeedbackBanner("ledger-feedback", "旧表导入失败：" + err.message, "error");
      showToast(err.message, "error", 6500);
    }
  });

  function buildCurrentQuerySpec() {
    const tid = document.getElementById("query-template-select").value;
    if (!tid) throw new Error("请先选择台账模板");
    const customKey = document.getElementById("query-custom-key").value.trim();
    const customVal = document.getElementById("query-custom-val").value.trim();
    const src = document.getElementById("query-source-type").value;
    return {
      template_id: tid,
      view_mode: document.getElementById("query-view-mode").value,
      date_from: document.getElementById("query-date-from").value || null,
      date_to: document.getElementById("query-date-to").value || null,
      source_types: src ? [src] : [],
      keyword: document.getElementById("query-keyword").value.trim() || null,
      field_filters: customKey && customVal ? [{ field_key: customKey, op: "contains", value: customVal }] : [],
      page: 1,
      page_size: 100,
    };
  }

  function clearQueryFilters() {
    document.getElementById("query-date-from").value = "";
    document.getElementById("query-date-to").value = "";
    document.getElementById("query-keyword").value = "";
    document.getElementById("query-source-type").value = "";
    document.getElementById("query-custom-key").value = "";
    document.getElementById("query-custom-val").value = "";
    document.getElementById("query-view-mode").value = "records";
    setFeedbackBanner("ledger-feedback", "");
  }

  document.getElementById("query-clear-btn").addEventListener("click", () => {
    clearQueryFilters();
    showToast("已清空筛选条件", "info");
  });

  document.getElementById("query-run-btn").addEventListener("click", async () => {
    try {
      setFeedbackBanner("ledger-feedback", "");
      const spec = buildCurrentQuerySpec();
      appState.lastQuerySpec = spec;
      const res = await apiFetch("/api/query", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(spec),
      });

      const sumBox = document.getElementById("query-summary-box");
      sumBox.classList.remove("hidden");
      const unitsTxt = (res.summary.unit_aggregates || []).map((u) => `${escapeHtml(u.unit)}: ${escapeHtml(u.total_quantity)}`).join("；") || (res.has_incompatible_versions ? "存在不兼容版本，见下方分列" : "无");
      const subtotalDisplay = res.has_incompatible_versions ? "不兼容版本禁止合并" : (res.summary.matched_total_amount ?? "无/缺价");
      sumBox.innerHTML = `
        <div class="summary-item"><span class="summary-label">命中单据（去重）</span><strong class="summary-value num-text">${escapeHtml(res.summary.distinct_record_count)}</strong></div>
        <div class="summary-item"><span class="summary-label">命中明细行</span><strong class="summary-value num-text">${escapeHtml(res.summary.matched_item_count)}</strong></div>
        <div class="summary-item"><span class="summary-label">筛选匹配小计</span><strong class="summary-value num-text">${escapeHtml(subtotalDisplay)}</strong></div>
        <div class="summary-item"><span class="summary-label">分单位数量</span><strong class="summary-value num-text">${unitsTxt}</strong></div>
        <div class="summary-item"><span class="summary-label">缺价行数</span><strong class="summary-value num-text">${escapeHtml(res.summary.missing_price_rows)}</strong></div>
      `;

      const verWarn = document.getElementById("query-version-warning");
      if (res.has_incompatible_versions) {
        verWarn.classList.remove("hidden");
        const verItems = (res.version_breakdown || []).map((vb) => {
          const vbUnits = (vb.unit_aggregates || []).map((u) => `${escapeHtml(u.unit)}: ${escapeHtml(u.total_quantity)}`).join("，") || "无数量";
          return `<li>版本 v${escapeHtml(vb.version_no)}：单据 ${escapeHtml(vb.distinct_record_count)} 张，明细 ${escapeHtml(vb.matched_item_count)} 行，匹配小计 ${escapeHtml(vb.matched_total_amount ?? "无/缺价")} 元，分单位统计：${vbUnits}</li>`;
        }).join("");
        verWarn.innerHTML = `<strong>${escapeHtml(res.version_incompatibility_notice || "存在口径不兼容的历史模板版本")}</strong><ul>${verItems}</ul>`;
      } else {
        verWarn.classList.add("hidden");
      }

      const tblBox = document.getElementById("query-results-table");
      closeRecordDetail();
      if (!res.has_records) {
        tblBox.innerHTML = "";
        const empty = document.createElement("div");
        empty.className = "empty-state";
        const p = document.createElement("p");
        p.textContent = "当前筛选条件下暂无已入账记录。";
        const clrBtn = document.createElement("button");
        clrBtn.type = "button";
        clrBtn.className = "btn btn-secondary btn-sm";
        clrBtn.textContent = "清空筛选并重查";
        clrBtn.onclick = () => {
          clearQueryFilters();
          document.getElementById("query-run-btn").click();
        };
        empty.append(p, clrBtn);
        tblBox.appendChild(empty);
        return;
      }

      if (spec.view_mode === "records") {
        let html = "<table><thead><tr><th>流水号</th><th>日期</th><th>核心对象</th><th>来源</th><th class=\"num-cell\">整单金额</th><th class=\"num-cell\">筛选小计</th><th>操作</th></tr></thead><tbody>";
        res.matched_records.forEach((r) => {
          const ridEsc = escapeHtml(r.record_id);
          html += `<tr><td class="num-text">${escapeHtml(r.seq_no)}</td><td class="num-text">${escapeHtml(r.record_date || "")}</td><td>${escapeHtml(r.primary_subject || "")}</td><td>${renderSourceBadge(r.source_type)}</td><td class="num-cell">${escapeHtml(r.computed_total_amount ?? "缺价")}</td><td class="num-cell">${escapeHtml(r.matched_subtotal_amount ?? "缺价")}</td><td><div class="table-action-cell"><button type="button" class="btn btn-secondary btn-sm record-detail-btn" data-rid="${ridEsc}">查看详情</button><a class="inline-dl-link" href="/api/records/${encodeURIComponent(r.record_id)}/download" download>下载原格式</a></div></td></tr>`;
        });
        html += "</tbody></table>";
        tblBox.innerHTML = html;
        tblBox.querySelectorAll(".record-detail-btn").forEach((btn) => {
          btn.addEventListener("click", () => loadRecordDetail(btn.dataset.rid));
        });
        tblBox.querySelectorAll(".inline-dl-link").forEach((a) => {
          a.addEventListener("click", () => showToast("已触发原格式文件下载", "info"));
        });
      } else {
        let html = "<table><thead><tr><th>单据编号</th><th>日期</th><th>品名/科目</th><th class=\"num-cell\">数量</th><th>单位</th><th class=\"num-cell\">单价</th><th class=\"num-cell\">金额</th></tr></thead><tbody>";
        res.matched_items.forEach((it) => {
          html += `<tr><td class="num-text">${escapeHtml(it.record_id)}</td><td class="num-text">${escapeHtml(it.record_date || "")}</td><td>${escapeHtml(it.material_or_item || "")}</td><td class="num-cell">${escapeHtml(it.quantity ?? "")}</td><td>${escapeHtml(it.unit || "")}</td><td class="num-cell">${escapeHtml(it.unit_price ?? "")}</td><td class="num-cell">${escapeHtml(it.amount ?? (it.missing_price ? "缺价" : ""))}</td></tr>`;
        });
        html += "</tbody></table>";
        tblBox.innerHTML = html;
      }
    } catch (err) {
      setFeedbackBanner("ledger-feedback", "查询失败：" + err.message, "error");
      showToast(err.message, "error", 6500);
    }
  });

  // 同页触发 Blob 下载（避免新标签页弹窗）并弹出 Toast 反馈
  async function triggerBlobExport(url, options, fallbackName, successTip) {
    const resp = await apiFetch(url, options);
    const filename = extractFilenameFromHeader(resp, fallbackName);
    const blob = await resp.blob();
    const objUrl = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = objUrl;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    window.setTimeout(() => URL.revokeObjectURL(objUrl), 2000);
    showToast(`${successTip}：${filename}`, "success");
  }

  document.getElementById("export-continuous-btn").addEventListener("click", async () => {
    const tid = document.getElementById("query-template-select").value;
    if (!tid) {
      setFeedbackBanner("ledger-feedback", "请先选择要导出的台账模板。", "warning");
      showToast("请先选择模板", "warning");
      return;
    }
    try {
      await triggerBlobExport(
        `/api/exports/continuous/${encodeURIComponent(tid)}`,
        {},
        "continuous_ledger.xlsx",
        "已开始下载连续台账全量副本"
      );
    } catch (err) {
      setFeedbackBanner("ledger-feedback", "连续台账导出失败：" + err.message, "error");
      showToast(err.message, "error", 6500);
    }
  });

  document.getElementById("export-filtered-btn").addEventListener("click", async () => {
    try {
      const spec = buildCurrentQuerySpec();
      await triggerBlobExport(
        "/api/exports/filtered",
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(spec),
        },
        "filtered_report.xlsx",
        "已开始下载筛选双 Sheet 报表"
      );
    } catch (err) {
      setFeedbackBanner("ledger-feedback", "筛选报表导出失败：" + err.message, "error");
      showToast(err.message, "error", 6500);
    }
  });

  // 将修订快照对象转为易读的中文键值文本，避免直接暴露内部 field_key
  function formatSnapshotWithLabels(snapshotObj, labelMap) {
    if (!snapshotObj || typeof snapshotObj !== "object") return "无";
    const entries = Object.entries(snapshotObj);
    if (!entries.length) return "无";
    return entries.map(([k, v]) => {
      const cnKey = labelMap[k] || k;
      const valStr = typeof v === "object" && v !== null ? JSON.stringify(v) : String(v ?? "");
      return `${cnKey}：${valStr}`;
    }).join("；");
  }

  // 加载并展示单笔单据完整表头（映射中文标签）、明细与修订审计历史
  async function loadRecordDetail(recordId) {
    try {
      const detail = await apiFetch(`/api/records/${encodeURIComponent(recordId)}`);
      const modal = document.getElementById("record-detail-modal");
      const labelMap = buildFieldLabelMap(detail.template_id);

      const hdrCards = Object.entries(detail.header || {})
        .map(([k, v]) => {
          const cnLabel = labelMap[k] || k;
          return `<div class="detail-kv-item"><span class="detail-kv-label">${escapeHtml(cnLabel)}</span><span class="detail-kv-value">${escapeHtml(v ?? "")}</span></div>`;
        })
        .join("");

      const itemRows = (detail.items || [])
        .map((it) => `<tr><td class="num-text">${escapeHtml(it.row_index + 1)}</td><td>${escapeHtml(it.material_or_item || "")}</td><td class="num-cell">${escapeHtml(it.quantity ?? "")}</td><td>${escapeHtml(it.unit ?? "")}</td><td class="num-cell">${escapeHtml(it.unit_price ?? "")}</td><td class="num-cell">${escapeHtml(it.amount ?? (it.missing_price ? "缺价" : ""))}</td></tr>`)
        .join("");

      const revRows = (detail.revisions || [])
        .map((rv) => {
          const beforeStr = escapeHtml(formatSnapshotWithLabels(rv.before, labelMap));
          const afterStr = escapeHtml(formatSnapshotWithLabels(rv.after, labelMap));
          return `<li><div><span class="num-text">[${escapeHtml(rv.created_at)}]</span> <strong>${escapeHtml(rv.action)}</strong> · 原因：${escapeHtml(rv.reason)}</div><div class="muted">修订前：${beforeStr}</div><div class="muted">修订后：${afterStr}</div></li>`;
        })
        .join("") || "<li>无修订记录</li>";

      modal.innerHTML = `
        <div class="detail-head">
          <h3>单据详情：${escapeHtml(detail.record_id)}（${escapeHtml(detail.template_name)} v${escapeHtml(detail.version_no)}）</h3>
          <button type="button" id="close-record-detail-btn" class="btn btn-ghost btn-sm">关闭 (Esc)</button>
        </div>
        <div class="detail-kv-grid">${hdrCards || "<div class=\"muted\">无表头字段</div>"}</div>
        <div class="table-wrap" style="margin-top:0;">
          <table><thead><tr><th class="num-cell">行序</th><th>品名/科目</th><th class="num-cell">数量</th><th>单位</th><th class="num-cell">单价</th><th class="num-cell">金额</th></tr></thead><tbody>${itemRows}</tbody></table>
        </div>
        <h4 style="margin:14px 0 6px;font-size:13px;">修订与审计历史</h4>
        <ul class="rev-list">${revRows}</ul>
      `;
      modal.classList.remove("hidden");
      document.getElementById("close-record-detail-btn").addEventListener("click", closeRecordDetail);
      modal.scrollIntoView({ behavior: "smooth", block: "nearest" });
    } catch (err) {
      setFeedbackBanner("ledger-feedback", "加载单据详情失败：" + err.message, "error");
      showToast(err.message, "error", 6500);
    }
  }

  // ==================== 【块 7】启动初始化（默认进入智能填表并自动选模板） ====================
  (async () => {
    try {
      await refreshStatus();
      await refreshTemplates();
      const params = new URLSearchParams(window.location.search);
      const urlTab = params.get("tab");
      switchTab(urlTab && TAB_ORDER.includes(urlTab) ? urlTab : "entry");

      const urlTid = params.get("template_id");
      if (urlTid && appState.templates.some((t) => t.template_id === urlTid)) {
        document.getElementById("entry-template-select").value = urlTid;
        document.getElementById("query-template-select").value = urlTid;
        document.getElementById("legacy-template-select").value = urlTid;
        refreshQueryCustomFieldOptions();
      }
      // 开屏即初始化草稿编辑器，保证右侧随时可录入核对
      resetEntryDraft();
    } catch (err) {
      console.error("初始化失败:", err);
      showToast("页面初始化失败：" + err.message, "error", 8000);
    }
  })();
})();
