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
    items.forEach((item, idx) => {
      const row = document.createElement("div");
      row.className = "binding-row";

      const lblInput = document.createElement("input");
      lblInput.type = "text";
      lblInput.value = item.label || "";
      lblInput.placeholder = "中文名称";
      lblInput.onchange = () => {
        item.label = lblInput.value;
        item.aliases = [lblInput.value];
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

      const flagChk = document.createElement("input");
      flagChk.type = "checkbox";
      flagChk.checked = isHeader ? false : Boolean(item.is_formula_col);
      flagChk.disabled = isHeader;
      flagChk.title = isHeader ? "表头" : "公式列(只读跳过)";
      flagChk.onchange = () => { if (!isHeader) item.is_formula_col = flagChk.checked; };

      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "btn btn-secondary btn-sm";
      delBtn.textContent = "删";
      delBtn.onclick = () => {
        items.splice(idx, 1);
        renderBindingRows(containerId, items, isHeader);
      };

      row.append(lblInput, refInput, typeSel, roleSel, reqChk, flagChk, delBtn);
      box.appendChild(row);
    });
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
        warnBox.innerHTML = "<strong>结构预警：</strong>" + scan.warnings.join("；");
      } else {
        warnBox.classList.add("hidden");
      }

      const previewBox = document.getElementById("tpl-preview-box");
      if (scan.file_type === "xlsx") {
        const firstSheet = scan.sheet_names[0];
        const grid = (scan.excel_grids && scan.excel_grids[firstSheet]) || [];
        let html = `<p class="muted">工作表：${firstSheet} | 合并区：${(scan.merged_ranges[firstSheet] || []).join(", ") || "无"}</p><table>`;
        grid.forEach((r) => {
          html += "<tr>";
          r.forEach((cell) => {
            const cls = cell.is_formula ? "cell-formula" : "";
            html += `<td class="${cls}" title="${cell.coord}">${cell.value || ""}</td>`;
          });
          html += "</tr>";
        });
        html += "</table>";
        previewBox.innerHTML = html;
      } else {
        previewBox.innerHTML = `<p>检测到占位符：${(scan.word_placeholders || []).join(", ") || "无"}</p><p>检测到表格数：${(scan.word_tables || []).length}</p>`;
      }

      const spec = scan.suggested_spec;
      document.getElementById("tpl-ledger-mode").value = spec.ledger_mode;
      document.getElementById("tpl-start-row").value = spec.detail_table.start_row || 7;
      document.getElementById("tpl-max-rows").value = spec.detail_table.max_rows || "";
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
      alert(err.message);
    }
  });

  // ==================== 4. Tab 2：智能填表与手改锁 ====================
  function getSelectedEntryTemplate() {
    const tid = document.getElementById("entry-template-select").value;
    return appState.templates.find((t) => t.template_id === tid) || null;
  }

  function renderDraftEditor() {
    const tpl = getSelectedEntryTemplate();
    const draft = appState.draft;
    const hdrBox = document.getElementById("entry-header-editor");
    const itemsBox = document.getElementById("entry-items-editor");
    if (!tpl || !draft) {
      hdrBox.innerHTML = "";
      itemsBox.innerHTML = "";
      return;
    }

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
        renderDraftEditor();
      };
      delTd.appendChild(delBtn);
      tr.appendChild(delTd);
      tbl.appendChild(tr);
    });
    itemsBox.innerHTML = "";
    itemsBox.appendChild(tbl);
  }

  document.getElementById("entry-new-draft-btn").addEventListener("click", () => {
    const tpl = getSelectedEntryTemplate();
    if (!tpl) return;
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
    renderDraftEditor();
  });

  document.getElementById("entry-add-row-btn").addEventListener("click", () => {
    const tpl = getSelectedEntryTemplate();
    if (!tpl) return;
    if (!appState.draft) {
      document.getElementById("entry-new-draft-btn").click();
    }
    appState.draft.items.push({});
    renderDraftEditor();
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

      const qBox = document.getElementById("entry-questions");
      if (res.follow_up_questions && res.follow_up_questions.length) {
        qBox.classList.remove("hidden");
        qBox.innerHTML = "<strong>待补充确认：</strong><ul>" + res.follow_up_questions.map((q) => `<li>${q.question}</li>`).join("") + "</ul>";
      } else {
        qBox.classList.add("hidden");
      }

      const cBox = document.getElementById("entry-conflicts");
      if (res.conflicts && res.conflicts.length) {
        cBox.classList.remove("hidden");
        cBox.innerHTML = "<strong>手改冲突提示：</strong><ul>" + res.conflicts.map((c) => `<li>${c.message}</li>`).join("") + "</ul>";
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
        box.innerHTML = `<p class="alert-box">${preview.message}</p>`;
        document.getElementById("legacy-commit-btn").classList.add("hidden");
        return;
      }
      let html = `<p>解析工作表：<strong>${preview.selected_sheet}</strong> | 新增 ${preview.new_count} 行 | 匹配跳过 ${preview.matched_count} 行 | 冲突 ${preview.conflict_count} 行 | 排除合计行 ${preview.summary_rows_skipped.length} 行</p>`;
      html += "<table><tr><th>行号</th><th>状态</th><th>业务键</th><th>说明</th><th>裁决（冲突行可选）</th></tr>";
      preview.rows.forEach((r) => {
        let decHtml = r.diff_status === "new_row" ? `<input type="checkbox" class="legacy-new-chk" value="${r.preview_row_id}" checked /> 导入` : "-";
        if (r.diff_status === "conflict_row") {
          decHtml = `<select class="legacy-conflict-sel" data-pid="${r.preview_row_id}" data-target="${r.conflict_target_record_id || ""}">
            <option value="keep_existing">保留原值</option>
            <option value="overwrite">修订覆写(留审计)</option>
            <option value="insert_new">作为新行导入</option>
          </select>`;
        }
        html += `<tr><td>${r.source_row_no}</td><td>${r.diff_status}</td><td>${r.business_key || ""}</td><td>${r.diff_note || ""}</td><td>${decHtml}</td></tr>`;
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
      const unitsTxt = (res.summary.unit_aggregates || []).map((u) => `${u.unit}: ${u.total_quantity}`).join("；") || "无";
      sumBox.innerHTML = `
        <span>命中单据(去重): <strong>${res.summary.distinct_record_count}</strong></span>
        <span>命中明细行: <strong>${res.summary.matched_item_count}</strong></span>
        <span>筛选匹配小计: <strong>${res.summary.matched_total_amount ?? "无/缺价"}</strong></span>
        <span>分单位数量: <strong>${unitsTxt}</strong></span>
        <span>缺价行数: <strong>${res.summary.missing_price_rows}</strong></span>
      `;

      const verWarn = document.getElementById("query-version-warning");
      if (res.has_incompatible_versions) {
        verWarn.classList.remove("hidden");
        verWarn.textContent = "存在口径不兼容的历史模板版本，分列统计：" + JSON.stringify(res.version_breakdown);
      } else {
        verWarn.classList.add("hidden");
      }

      const tblBox = document.getElementById("query-results-table");
      if (!res.has_records) {
        tblBox.innerHTML = `<p class="muted">当前条件下查无已确认记录。</p>`;
        return;
      }
      if (spec.view_mode === "records") {
        let html = "<table><tr><th>流水号</th><th>日期</th><th>核心对象</th><th>来源</th><th>整单金额</th><th>筛选小计</th><th>操作</th></tr>";
        res.matched_records.forEach((r) => {
          html += `<tr><td>${r.seq_no}</td><td>${r.record_date || ""}</td><td>${r.primary_subject || ""}</td><td>${r.source_type}</td><td>${r.computed_total_amount ?? ""}</td><td>${r.matched_subtotal_amount ?? ""}</td><td><a href="/api/records/${r.record_id}/download" target="_blank">下载原格式</a></td></tr>`;
        });
        html += "</table>";
        tblBox.innerHTML = html;
      } else {
        let html = "<table><tr><th>单据ID</th><th>日期</th><th>品名/科目</th><th>数量</th><th>单位</th><th>单价</th><th>金额</th></tr>";
        res.matched_items.forEach((it) => {
          html += `<tr><td>${it.record_id}</td><td>${it.record_date || ""}</td><td>${it.material_or_item || ""}</td><td>${it.quantity ?? ""}</td><td>${it.unit || ""}</td><td>${it.unit_price ?? ""}</td><td>${it.amount ?? (it.missing_price ? "缺价" : "")}</td></tr>`;
        });
        html += "</table>";
        tblBox.innerHTML = html;
      }
    } catch (err) {
      alert(err.message);
    }
  });

  document.getElementById("export-continuous-btn").addEventListener("click", () => {
    const tid = document.getElementById("query-template-select").value;
    if (!tid) return alert("请先选择模板");
    window.open(`/api/exports/continuous/${tid}`, "_blank");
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

  // 启动初始化
  (async () => {
    try {
      await refreshStatus();
      await refreshTemplates();
      const params = new URLSearchParams(window.location.search);
      if (params.get("tab")) switchTab(params.get("tab"));
    } catch (err) {
      console.error("初始化失败:", err);
    }
  })();
})();
