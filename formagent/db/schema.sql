-- ============================================================================
-- FormAgent SQLite 通用权威台账 Schema（9 张核心表）
-- 约束：开启外键约束与 WAL 模式，历史单据永久绑定提交时的 template_version。
-- ============================================================================

PRAGMA foreign_keys = ON;

-- 1. 模板主表：记录台账名称、别称（供后续第 8 节查账识别）、文件类型与当前版本指针
CREATE TABLE IF NOT EXISTS templates (
    template_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    aliases_json TEXT NOT NULL DEFAULT '[]',
    file_type TEXT NOT NULL CHECK (file_type IN ('xlsx', 'docx')),
    ledger_mode TEXT NOT NULL DEFAULT 'voucher' CHECK (ledger_mode IN ('voucher', 'continuous')),
    description TEXT NOT NULL DEFAULT '',
    current_version_id TEXT NULL,
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- 2. 模板不可变版本表：每次修改字段映射必生成新版本，历史单据永不漂移
CREATE TABLE IF NOT EXISTS template_versions (
    version_id TEXT PRIMARY KEY,
    template_id TEXT NOT NULL,
    version_no INTEGER NOT NULL,
    orig_file_path TEXT NOT NULL,
    orig_file_sha256 TEXT NOT NULL,
    spec_json TEXT NOT NULL,
    schema_compatibility_key TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (template_id) REFERENCES templates(template_id) ON DELETE CASCADE,
    UNIQUE (template_id, version_no)
);

-- 3. 托管来源表：以 (source_key, sheet_name) 为精确粒度防双算，避免误屏蔽同文件其他未迁入工作表
CREATE TABLE IF NOT EXISTS managed_sources (
    source_id TEXT PRIMARY KEY,
    template_id TEXT NOT NULL,
    source_key TEXT NOT NULL,
    sheet_name TEXT NOT NULL,
    orig_filename TEXT NOT NULL,
    file_sha256 TEXT NOT NULL,
    file_md5 TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'archived')),
    registered_at TEXT NOT NULL,
    FOREIGN KEY (template_id) REFERENCES templates(template_id) ON DELETE CASCADE,
    UNIQUE (source_key, sheet_name)
);

-- 4. 旧 Excel 导入批次表：相同台账+来源工作表+相同 file_sha256 重复上传直接返回原批次
CREATE TABLE IF NOT EXISTS import_batches (
    batch_id TEXT PRIMARY KEY,
    template_id TEXT NOT NULL,
    version_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    orig_archive_path TEXT NOT NULL,
    file_sha256 TEXT NOT NULL,
    file_md5 TEXT NOT NULL,
    total_rows INTEGER NOT NULL DEFAULT 0,
    imported_rows INTEGER NOT NULL DEFAULT 0,
    skipped_rows INTEGER NOT NULL DEFAULT 0,
    conflict_rows INTEGER NOT NULL DEFAULT 0,
    summary_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    FOREIGN KEY (template_id) REFERENCES templates(template_id) ON DELETE CASCADE,
    FOREIGN KEY (version_id) REFERENCES template_versions(version_id),
    FOREIGN KEY (source_id) REFERENCES managed_sources(source_id)
);

-- 5. 主单据记录表：正式台账查询强制 WHERE status = 'committed'
CREATE TABLE IF NOT EXISTS form_records (
    record_id TEXT PRIMARY KEY,
    seq_no INTEGER NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    template_id TEXT NOT NULL,
    version_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending_render', 'committed', 'failed')),
    source_type TEXT NOT NULL CHECK (source_type IN ('agent_entry', 'legacy_import', 'manual_revision')),
    import_batch_id TEXT NULL,
    source_sheet TEXT NULL,
    source_row_no INTEGER NULL,
    record_date TEXT NULL,
    primary_subject TEXT NULL,
    header_json TEXT NOT NULL DEFAULT '{}',
    computed_total_amount REAL NULL,
    missing_price_count INTEGER NOT NULL DEFAULT 0,
    generated_file_path TEXT NULL,
    error_message TEXT NULL,
    extractor_mode TEXT NOT NULL DEFAULT 'offline',
    deleted_at TEXT NULL,
    deleted_reason TEXT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (template_id) REFERENCES templates(template_id),
    FOREIGN KEY (version_id) REFERENCES template_versions(version_id),
    FOREIGN KEY (import_batch_id) REFERENCES import_batches(batch_id)
);

-- 6. 明细行表：缺单价/缺金额严格存 NULL 且 missing_price = 1，绝不填 0
CREATE TABLE IF NOT EXISTS form_line_items (
    item_id INTEGER PRIMARY KEY AUTOINCREMENT,
    record_id TEXT NOT NULL,
    row_index INTEGER NOT NULL,
    source_row_no INTEGER NULL,
    business_key TEXT NULL,
    row_fingerprint TEXT NOT NULL,
    material_or_item TEXT NULL,
    spec TEXT NULL,
    unit TEXT NULL,
    quantity REAL NULL,
    unit_price REAL NULL,
    amount REAL NULL,
    missing_price INTEGER NOT NULL DEFAULT 0,
    row_json TEXT NOT NULL DEFAULT '{}',
    FOREIGN KEY (record_id) REFERENCES form_records(record_id) ON DELETE CASCADE
);

-- 7. 自定义字段规范化索引表：文本/数值/标准日期分列保存，支撑任意非材料表单筛选与汇总
CREATE TABLE IF NOT EXISTS record_field_values (
    val_id INTEGER PRIMARY KEY AUTOINCREMENT,
    record_id TEXT NOT NULL,
    item_id INTEGER NULL,
    scope TEXT NOT NULL CHECK (scope IN ('header', 'detail')),
    field_key TEXT NOT NULL,
    field_label TEXT NOT NULL,
    field_type TEXT NOT NULL,
    unit TEXT NULL,
    semantic_role TEXT NULL,
    value_text TEXT NULL,
    value_num REAL NULL,
    value_date TEXT NULL,
    FOREIGN KEY (record_id) REFERENCES form_records(record_id) ON DELETE CASCADE,
    FOREIGN KEY (item_id) REFERENCES form_line_items(item_id) ON DELETE CASCADE
);

-- 8. 单据修订历史表：保留完整前后值、操作人、时间与原因，绝不物理抹除历史
CREATE TABLE IF NOT EXISTS record_revisions (
    revision_id TEXT PRIMARY KEY,
    record_id TEXT NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('conflict_overwrite', 'manual_edit', 'recovery')),
    before_json TEXT NOT NULL,
    after_json TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    actor TEXT NOT NULL DEFAULT 'local_user',
    created_at TEXT NOT NULL,
    FOREIGN KEY (record_id) REFERENCES form_records(record_id) ON DELETE CASCADE
);

-- 9. 审计日志表：记录模板注册、导入、出表、恢复与修订等关键事件
CREATE TABLE IF NOT EXISTS audit_logs (
    log_id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type TEXT NOT NULL,
    target_id TEXT NOT NULL,
    detail_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

-- 常用查询与防重索引
CREATE INDEX IF NOT EXISTS idx_templates_active ON templates(is_active);
CREATE INDEX IF NOT EXISTS idx_versions_template ON template_versions(template_id, version_no);
CREATE INDEX IF NOT EXISTS idx_batches_lookup ON import_batches(template_id, source_id, file_sha256);
CREATE INDEX IF NOT EXISTS idx_records_committed ON form_records(template_id, status, record_date);
CREATE INDEX IF NOT EXISTS idx_records_batch ON form_records(import_batch_id);
CREATE INDEX IF NOT EXISTS idx_items_record ON form_line_items(record_id, row_index);
CREATE INDEX IF NOT EXISTS idx_items_fingerprint ON form_line_items(row_fingerprint);
CREATE INDEX IF NOT EXISTS idx_field_values_query ON record_field_values(field_key, scope, value_text, value_num, value_date);
CREATE INDEX IF NOT EXISTS idx_field_values_record ON record_field_values(record_id, item_id);
CREATE INDEX IF NOT EXISTS idx_revisions_record ON record_revisions(record_id, created_at);

-- ============================================================================
-- V2 增量会话与对话消息表（与 9 张权威台账表完全解耦，旧库启动自动补建）
-- 约束：删除对话仅级联删除 chat_messages，绝不触碰 form_records 及已生成文件。
-- ============================================================================

-- 10. 对话会话表：草稿状态与查账上下文严格分字段存储，防止插问查账覆写草稿
CREATE TABLE IF NOT EXISTS chat_sessions (
    session_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    active_draft_json TEXT NULL,
    active_idempotency_key TEXT NULL,
    active_draft_status TEXT NOT NULL DEFAULT 'none' CHECK (active_draft_status IN ('none', 'clarifying', 'editing', 'committed')),
    pending_route_json TEXT NULL,
    last_query_spec_json TEXT NULL,
    pending_query_clarify_json TEXT NULL,
    last_template_id TEXT NULL
);

-- 11. 对话消息表：持久化保存文本与结构化卡片，便于刷新后还原只读锁定状态
CREATE TABLE IF NOT EXISTS chat_messages (
    message_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant', 'system')),
    card_type TEXT NOT NULL DEFAULT 'text' CHECK (card_type IN ('text', 'template_clarify', 'draft', 'commit_receipt', 'query_result', 'query_clarify', 'error')),
    text_content TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    FOREIGN KEY (session_id) REFERENCES chat_sessions(session_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_chat_messages_session ON chat_messages(session_id, created_at);
CREATE INDEX IF NOT EXISTS idx_chat_sessions_updated ON chat_sessions(updated_at DESC);
