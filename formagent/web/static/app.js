// ==================== FormAgent 统一单页三入口前端控制器（纯原生 ES6） ====================
(() => {
  "use strict";

  // 全局轻量状态容器（不存放密钥）
  const appState = {
    status: null,
    templates: [],
    scannedTemplate: null,
    draft: null,
    idempotencyKey: generateIdempotencyKey(),
    isCommitting: false,
    legacyPreview: null,
    lastQuerySpec: null,
  };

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

  // ==================== 1. 初始化与顶部状态栏 ====================
  async function refreshStatus() {
    const data = await apiFetch("/api/status");
    appState.status = data;
    const badge = document.getElementById("mode-badge");
    badge.textContent = data.mode_label;
    badge.className = "badge " + (data.mode === "llm" ? "badge-llm" : "badge-offline");
    document.getElementById("data-dir-summary").textContent = `数据目录: ${data.data_dir} | 时区: ${data.timezone} | 缓存版本: ${data.cache_epoch}`;
    document.getElementById("llm-enabled-chk").checked = Boolean(data.llm_enabled);
    document.getElementById("llm-base-url").value = data.llm_base_url || "";
    document.getElementById("llm-model").value = data.llm_model || "";
  }

  async function refreshTemplates() {
    const data = await apiFetch("/api/templates");
    appState.templates = data.templates || [];
    const selectors = ["entry-template-select", "legacy-template-select", "query-template-select"];
    for (const sid of selectors) {
      const sel = document.getElementById(sid);
      const prevVal = sel.value;
      sel.innerHTML = "";
      if (appState.templates.length === 0) {
        const opt = document.createElement("option");
        opt.value = "";
        opt.textContent = "暂无已配置模板，请先在模板中心创建";
        sel.appendChild(opt);
      } else {
        for (const t of appState.templates) {
          const opt = document.createElement("option");
          opt.value = t.template_id;
          opt.textContent = `${t.name} (v${t.version_no || 1} · ${t.file_type})`;
          sel.appendChild(opt);
        }
        if (prevVal && appState.templates.some((x) => x.template_id === prevVal)) {
          sel.value = prevVal;
        }
      }
    }
  }

  // ==================== 2. Tab 切换与 URL 参数直达 ====================
  function switchTab(tabName) {
    document.querySelectorAll(".tab-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.tab === tabName);
    });
    document.querySelectorAll(".tab-panel").forEach((p) => {
      p.classList.toggle("active", p.id === `tab-${tabName}`);
    });
  }

  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });

  document.getElementById("toggle-llm-drawer-btn").addEventListener("click", () => {
    document.getElementById("llm-drawer").classList.toggle("hidden");
  });
  document.getElementById("close-llm-drawer-btn").addEventListener("click", () => {
    document.getElementById("llm-drawer").classList.add("hidden");
  });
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
      document.getElementById("llm-drawer").classList.add("hidden");
    } catch (err) {
      alert(err.message);
    }
  });

  // ==================== 3. Tab 1：模板中心三步中文绑定 ====================
  function renderBindingRows(containerId, items, isHeader) {
    const box = document.getElementById(containerId);
    box.innerHTML = "";
    // 顶部渲染清晰的中文表头行，明确复选框含义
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
        // 保留原始英文占位符别名（如 Word），避免修改中文名后丢别名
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
        // 表头映射去掉无用的禁用公式列复选框（6 列更宽敞不截断）
        row.append(lblInput, refInput, typeSel, roleSel, reqChk, delBtn);
      } else {
        const flagChk = document.createElement("input");
        flagChk.type = "checkbox";
        flagChk.checked = Boolean(item.is_formula_col);
        flagChk.title = "公式列(只读跳过)";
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
      alert("请先选择 .xlsx 或 .docx 模板文件");
      return;
    }
    const fd = new FormData();
    fd.append("file", fileInput.files[0]);
    try {
      const scan = await apiFetch("/api/templates/scan", { method: "POST", body: fd });
      appState.scannedTemplate = scan;

      const warnBox = document.getElementById("tpl-warnings");
      if (scan.warnings && scan.warnings.length) {
        warnBox.classList.remove("hidden");
        warnBox.innerHTML = "<strong>结构预警：</strong>" + scan.warnings.map(escapeHtml).join("；");
      } else {
        warnBox.classList.add("hidden");
      }

      const previewBox = document.getElementById("tpl-preview-box");
      if (scan.file_type === "xlsx") {
        const firstSheet = scan.sheet_names[0];
        const grid = (scan.excel_grids && scan.excel_grids[firstSheet]) || [];
        const mergedText = (scan.merged_ranges[firstSheet] || []).map(escapeHtml).join(", ") || "无";
        let html = `<p class="muted">工作表：${escapeHtml(firstSheet)} | 合并区：${mergedText}</p><table>`;
        grid.forEach((r) => {
          html += "<tr>";
          r.forEach((cell) => {
            const cls = cell.is_formula ? "cell-formula" : "";
            html += `<td class="${cls}" title="${escapeHtml(cell.coord)}">${escapeHtml(cell.value || "")}</td>`;
          });
          html += "</tr>";
        });
        html += "</table>";
        previewBox.innerHTML = html;
      } else {
        const phText = (scan.word_placeholders || []).map(escapeHtml).join(", ") || "无";
        previewBox.innerHTML = `<p>检测到占位符：${phText}</p><p>检测到表格数：${(scan.word_tables || []).length}</p>`;
      }

      const spec = scan.suggested_spec;
      document.getElementById("tpl-ledger-mode").value = spec.ledger_mode;
      document.getElementById("tpl-start-row").value = spec.detail_table.start_row || 7;
      document.getElementById("tpl-max-rows").value = spec.detail_table.max_rows ?? "";
      renderBindingRows("tpl-header-bindings", spec.header_fields, true);
      renderBindingRows("tpl-detail-bindings", spec.detail_table.columns, false);
    } catch (err) {
      alert(err.message);
    }
  });

  document.getElementById("add-header-binding-btn").addEventListener("click", () => {
    if (!appState.scannedTemplate) return;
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
    if (!appState.scannedTemplate) return;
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
    } catch (err) {
      alert(err.message);
    }
  });

  document.getElementById("tpl-save-version-btn").addEventListener("click", async () => {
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
      document.getElementById("tpl-save-status").textContent = `已保存模板 ${name}（版本 v${res.version_no}）`;
      await refreshTemplates();
    } catch (err) {
      document.getElementById("tpl-save-status").textContent = "保存失败：" + err.message;
      alert(err.message);
    }
  });

  // ==================== 4. Tab 2：智能填表与手改锁 ====================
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
      return;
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

  function renderDraftEditor(scrollToBottom = false) {
    const tpl = getSelectedEntryTemplate();
    const draft = appState.draft;
    const hdrBox = document.getElementById("entry-header-editor");
    const itemsBox = document.getElementById("entry-items-editor");
    if (!tpl || !draft) {
      hdrBox.innerHTML = "";
      itemsBox.innerHTML = "";
      updateEntryCapacityBadge(tpl, null);
      recomputeDraftTotalsClient();
      return;
    }

    // 渲染前先执行一次同口径即时试算，确保表格内未锁定金额格与底部汇总同步刷新
    recomputeDraftTotalsClient();
    updateEntryCapacityBadge(tpl, draft);

    const spec = tpl.spec;
    hdrBox.innerHTML = "";
    spec.header_fields.forEach((hf) => {
      const lbl = document.createElement("label");
      const locked = draft.manually_edited_header_keys.includes(hf.field_key);
      lbl.textContent = hf.label + (hf.required ? " *" : "") + (locked ? " [手改已锁]" : "");
      const inp = document.createElement("input");
      inp.type = "text";
      inp.value = draft.header[hf.field_key] ?? "";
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

    const cols = spec.detail_table.columns || [];
    const tbl = document.createElement("table");
    const thead = document.createElement("tr");
    cols.forEach((c) => {
      const th = document.createElement("th");
      th.textContent = c.label;
      thead.appendChild(th);
    });
    const opTh = document.createElement("th");
    opTh.textContent = "操作";
    thead.appendChild(opTh);
    tbl.appendChild(thead);

    draft.items.forEach((rowObj, rIdx) => {
      const tr = document.createElement("tr");
      cols.forEach((c) => {
        const td = document.createElement("td");
        const cellId = `${rIdx}.${c.field_key}`;
        const isLocked = draft.manually_edited_item_cells.includes(cellId);
        const inp = document.createElement("input");
        inp.type = "text";
        inp.value = rowObj[c.field_key] ?? "";
        if (isLocked) inp.className = "cell-locked";
        inp.onchange = () => {
          rowObj[c.field_key] = inp.value === "" ? null : inp.value;
          if (!draft.manually_edited_item_cells.includes(cellId)) {
            draft.manually_edited_item_cells.push(cellId);
          }
          renderDraftEditor();
        };
        td.appendChild(inp);
        tr.appendChild(td);
      });
      const delTd = document.createElement("td");
      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "btn btn-secondary btn-sm";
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
      tbl.appendChild(tr);
    });
    itemsBox.innerHTML = "";
    itemsBox.appendChild(tbl);
    if (scrollToBottom) {
      itemsBox.scrollTop = itemsBox.scrollHeight;
    }
  }

  function resetEntryDraft() {
    const tpl = getSelectedEntryTemplate();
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
    appState.idempotencyKey = generateIdempotencyKey();
    document.getElementById("entry-download-link").classList.add("hidden");
    document.getElementById("entry-commit-status").textContent = "";
    document.getElementById("entry-notices").classList.add("hidden");
    document.getElementById("entry-questions").classList.add("hidden");
    document.getElementById("entry-conflicts").classList.add("hidden");
    renderDraftEditor();
  }

  document.getElementById("entry-new-draft-btn").addEventListener("click", resetEntryDraft);
  document.getElementById("entry-template-select").addEventListener("change", resetEntryDraft);

  document.getElementById("entry-add-row-btn").addEventListener("click", () => {
    const tpl = getSelectedEntryTemplate();
    if (!tpl) return;
    if (!appState.draft) {
      document.getElementById("entry-new-draft-btn").click();
    }
    appState.draft.items.push({});
    renderDraftEditor(true);
  });

  document.getElementById("entry-extract-btn").addEventListener("click", async () => {
    const tpl = getSelectedEntryTemplate();
    const userText = document.getElementById("entry-user-text").value.trim();
    if (!tpl || !userText) {
      alert("请选择模板并输入业务描述");
      return;
    }
    const mode = appState.status && appState.status.mode === "llm" ? "llm" : "offline";
    try {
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
      renderDraftEditor();

      const nBox = document.getElementById("entry-notices");
      if (res.notices && res.notices.length) {
        nBox.classList.remove("hidden");
        nBox.innerHTML = "<strong>提取提示：</strong><ul>" + res.notices.map((n) => `<li>${escapeHtml(n)}</li>`).join("") + "</ul>";
      } else {
        nBox.classList.add("hidden");
      }

      const qBox = document.getElementById("entry-questions");
      if (res.follow_up_questions && res.follow_up_questions.length) {
        qBox.classList.remove("hidden");
        qBox.innerHTML = "<strong>待补充确认：</strong><ul>" + res.follow_up_questions.map((q) => `<li>${escapeHtml(q.question)}</li>`).join("") + "</ul>";
      } else {
        qBox.classList.add("hidden");
      }

      const cBox = document.getElementById("entry-conflicts");
      if (res.conflicts && res.conflicts.length) {
        cBox.classList.remove("hidden");
        cBox.innerHTML = "<strong>手改冲突提示：</strong><ul>" + res.conflicts.map((c) => `<li>${escapeHtml(c.message)}</li>`).join("") + "</ul>";
      } else {
        cBox.classList.add("hidden");
      }

      document.getElementById("entry-total-amount").textContent =
        res.computed_total_amount !== null ? `${res.computed_total_amount} 元` : "暂无（缺单价/未配置）";
      document.getElementById("entry-missing-price-count").textContent = String(res.missing_price_count || 0);
    } catch (err) {
      alert(err.message);
    }
  });

  document.getElementById("entry-commit-btn").addEventListener("click", async () => {
    if (!appState.draft || appState.isCommitting) return;
    const btn = document.getElementById("entry-commit-btn");
    appState.isCommitting = true;
    btn.disabled = true;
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
      document.getElementById("entry-commit-status").textContent = `${res.message} 单据ID: ${res.record_id}`;
      const dl = document.getElementById("entry-download-link");
      dl.href = `/api/records/${res.record_id}/download`;
      dl.classList.remove("hidden");
      await refreshStatus();
    } catch (err) {
      document.getElementById("entry-commit-status").textContent = "提交拦截/失败：" + err.message;
    } finally {
      appState.isCommitting = false;
      btn.disabled = false;
    }
  });

  // ==================== 5. Tab 3：旧表续记与共享台账查询 ====================
  document.getElementById("legacy-preview-btn").addEventListener("click", async () => {
    const tid = document.getElementById("legacy-template-select").value;
    const srcKey = document.getElementById("legacy-source-key").value.trim();
    const sheet = document.getElementById("legacy-sheet-name").value.trim();
    const fInput = document.getElementById("legacy-file-input");
    if (!tid || !srcKey || !fInput.files.length) {
      alert("请选择模板、填写来源标识并上传 .xlsx 文件");
      return;
    }
    const fd = new FormData();
    fd.append("template_id", tid);
    fd.append("source_key", srcKey);
    if (sheet) fd.append("sheet_name", sheet);
    fd.append("file", fInput.files[0]);

    try {
      const preview = await apiFetch("/api/legacy/preview", { method: "POST", body: fd });
      appState.legacyPreview = { ...preview, template_id: tid, source_key: srcKey };
      const box = document.getElementById("legacy-preview-result");
      if (preview.is_exact_duplicate_batch) {
        box.innerHTML = `<p class="alert-box">${escapeHtml(preview.message)}</p>`;
        document.getElementById("legacy-commit-btn").classList.add("hidden");
        return;
      }
      let html = `<p>解析工作表：<strong>${escapeHtml(preview.selected_sheet)}</strong> | 新增 ${preview.new_count} 行 | 匹配跳过 ${preview.matched_count} 行 | 冲突 ${preview.conflict_count} 行 | 排除合计行 ${preview.summary_rows_skipped.length} 行</p>`;
      html += "<table><tr><th>行号</th><th>状态</th><th>业务键</th><th>说明</th><th>裁决（冲突行可选）</th></tr>";
      preview.rows.forEach((r) => {
        const pidEsc = escapeHtml(r.preview_row_id);
        let decHtml = r.diff_status === "new_row" ? `<input type="checkbox" class="legacy-new-chk" value="${pidEsc}" checked /> 导入` : "-";
        if (r.diff_status === "conflict_row") {
          decHtml = `<select class="legacy-conflict-sel" data-pid="${pidEsc}" data-target="${escapeHtml(r.conflict_target_record_id || "")}">
            <option value="keep_existing">保留原值</option>
            <option value="overwrite">修订覆写(留审计)</option>
            <option value="insert_new">作为新行导入</option>
          </select>`;
        }
        html += `<tr><td>${escapeHtml(r.source_row_no)}</td><td>${escapeHtml(r.diff_status)}</td><td>${escapeHtml(r.business_key || "")}</td><td>${escapeHtml(r.diff_note || "")}</td><td>${decHtml}</td></tr>`;
      });
      html += "</table>";
      box.innerHTML = html;
      document.getElementById("legacy-commit-btn").classList.remove("hidden");
    } catch (err) {
      alert(err.message);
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
      alert(res.message);
      await refreshStatus();
    } catch (err) {
      alert(err.message);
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

  document.getElementById("query-run-btn").addEventListener("click", async () => {
    try {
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
      const subtotalDisplay = res.has_incompatible_versions ? "不兼容版本禁止强行合并" : (res.summary.matched_total_amount ?? "无/缺价");
      sumBox.innerHTML = `
        <span>命中单据(去重): <strong>${escapeHtml(res.summary.distinct_record_count)}</strong></span>
        <span>命中明细行: <strong>${escapeHtml(res.summary.matched_item_count)}</strong></span>
        <span>筛选匹配小计: <strong>${escapeHtml(subtotalDisplay)}</strong></span>
        <span>分单位数量: <strong>${unitsTxt}</strong></span>
        <span>缺价行数: <strong>${escapeHtml(res.summary.missing_price_rows)}</strong></span>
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
      document.getElementById("record-detail-modal").classList.add("hidden");
      if (!res.has_records) {
        tblBox.innerHTML = `<p class="muted">当前条件下查无已确认记录。</p>`;
        return;
      }
      if (spec.view_mode === "records") {
        let html = "<table><tr><th>流水号</th><th>日期</th><th>核心对象</th><th>来源</th><th>整单金额</th><th>筛选小计</th><th>操作</th></tr>";
        res.matched_records.forEach((r) => {
          const ridEsc = escapeHtml(r.record_id);
          html += `<tr><td>${escapeHtml(r.seq_no)}</td><td>${escapeHtml(r.record_date || "")}</td><td>${escapeHtml(r.primary_subject || "")}</td><td>${escapeHtml(r.source_type)}</td><td>${escapeHtml(r.computed_total_amount ?? "")}</td><td>${escapeHtml(r.matched_subtotal_amount ?? "")}</td><td><button type="button" class="btn btn-secondary btn-sm record-detail-btn" data-rid="${ridEsc}">查看详情/修订历史</button> <a href="/api/records/${encodeURIComponent(r.record_id)}/download" download>下载原格式</a></td></tr>`;
        });
        html += "</table>";
        tblBox.innerHTML = html;
        tblBox.querySelectorAll(".record-detail-btn").forEach((btn) => {
          btn.addEventListener("click", () => loadRecordDetail(btn.dataset.rid));
        });
      } else {
        let html = "<table><tr><th>单据ID</th><th>日期</th><th>品名/科目</th><th>数量</th><th>单位</th><th>单价</th><th>金额</th></tr>";
        res.matched_items.forEach((it) => {
          html += `<tr><td>${escapeHtml(it.record_id)}</td><td>${escapeHtml(it.record_date || "")}</td><td>${escapeHtml(it.material_or_item || "")}</td><td>${escapeHtml(it.quantity ?? "")}</td><td>${escapeHtml(it.unit || "")}</td><td>${escapeHtml(it.unit_price ?? "")}</td><td>${escapeHtml(it.amount ?? (it.missing_price ? "缺价" : ""))}</td></tr>`;
        });
        html += "</table>";
        tblBox.innerHTML = html;
      }
    } catch (err) {
      alert(err.message);
    }
  });

  document.getElementById("export-continuous-btn").addEventListener("click", async () => {
    const tid = document.getElementById("query-template-select").value;
    if (!tid) return alert("请先选择模板");
    try {
      const resp = await apiFetch(`/api/exports/continuous/${encodeURIComponent(tid)}`);
      const blob = await resp.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = "continuous_ledger.xlsx";
      a.click();
      URL.revokeObjectURL(url);
    } catch (err) {
      alert(err.message);
    }
  });

  document.getElementById("export-filtered-btn").addEventListener("click", async () => {
    try {
      const spec = buildCurrentQuerySpec();
      const resp = await apiFetch("/api/exports/filtered", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(spec),
      });
      const blob = await resp.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = "filtered_report.xlsx";
      a.click();
      URL.revokeObjectURL(url);
    } catch (err) {
      alert(err.message);
    }
  });

  // 加载并展示单笔单据完整表头、明细与修订历史
  async function loadRecordDetail(recordId) {
    try {
      const detail = await apiFetch(`/api/records/${encodeURIComponent(recordId)}`);
      const modal = document.getElementById("record-detail-modal");
      const hdrPairs = Object.entries(detail.header || {})
        .map(([k, v]) => `<span><strong>${escapeHtml(k)}</strong>: ${escapeHtml(v)}</span>`)
        .join(" | ");
      const itemRows = (detail.items || [])
        .map((it) => `<tr><td>${escapeHtml(it.row_index + 1)}</td><td>${escapeHtml(it.material_or_item || "")}</td><td>${escapeHtml(it.quantity ?? "")}</td><td>${escapeHtml(it.unit ?? "")}</td><td>${escapeHtml(it.unit_price ?? "")}</td><td>${escapeHtml(it.amount ?? (it.missing_price ? "缺价" : ""))}</td></tr>`)
        .join("");
      const revRows = (detail.revisions || [])
        .map((rv) => {
          const beforeStr = escapeHtml(JSON.stringify(rv.before || {}));
          const afterStr = escapeHtml(JSON.stringify(rv.after || {}));
          return `<li><div>[${escapeHtml(rv.created_at)}] <strong>${escapeHtml(rv.action)}</strong> - 原因：${escapeHtml(rv.reason)}</div><div class="muted">修订前：${beforeStr}</div><div class="muted">修订后：${afterStr}</div></li>`;
        })
        .join("") || "<li>无修订记录</li>";
      modal.innerHTML = `
        <h3>单据详情：${escapeHtml(detail.record_id)}（模板 ${escapeHtml(detail.template_name)} v${escapeHtml(detail.version_no)}）</h3>
        <p>${hdrPairs || "无表头字段"}</p>
        <table><tr><th>行序</th><th>品名/科目</th><th>数量</th><th>单位</th><th>单价</th><th>金额</th></tr>${itemRows}</table>
        <h4>修订与审计历史</h4><ul>${revRows}</ul>
      `;
      modal.classList.remove("hidden");
    } catch (err) {
      alert(err.message);
    }
  }

  // 启动初始化：读取 URL 参数 tab 与 template_id 自动定位入口和模板
  (async () => {
    try {
      await refreshStatus();
      await refreshTemplates();
      const params = new URLSearchParams(window.location.search);
      if (params.get("tab")) switchTab(params.get("tab"));
      const urlTid = params.get("template_id");
      if (urlTid && appState.templates.some((t) => t.template_id === urlTid)) {
        document.getElementById("entry-template-select").value = urlTid;
        document.getElementById("query-template-select").value = urlTid;
        resetEntryDraft();
      }
    } catch (err) {
      console.error("初始化失败:", err);
    }
  })();
})();
