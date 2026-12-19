"""
FormAgent 全量 Pydantic v2 数据契约模块。

模块定位：
    定义模板扫描、三步中文绑定、智能填表草稿与手改锁、旧 Excel 续记预览与冲突裁决、
    受限 QuerySpec 查询、以及 TestAgent / 总控受控只读接口的全部请求与响应模型。

核心边界：
    1. 仅负责数据结构声明与字段合法性校验，不包含数据库或文件系统 I/O。
    2. 缺单价、缺金额严格使用 float | None = None，绝不默认填 0。
    3. 严禁在 QuerySpec 中接收任意自由 SQL 字符串，仅允许白名单结构化条件。

外部依赖：
    - pydantic>=2.7.0（BaseModel、Field、field_validator）
"""

# ==================== 【块 1】标准库与 Pydantic 基础导入 ====================
from __future__ import annotations

from typing import Any, Literal  # 类型标注与字面量枚举约束

from pydantic import BaseModel, Field, field_validator  # Pydantic v2 模型基类与校验器


# ==================== 【块 2】模板字段绑定与扫描契约 ====================
FieldType = Literal["text", "number", "date", "integer"]  # 支持的字段数据类型
SemanticRole = Literal[
    "none",
    "date",
    "subject",
    "material_or_item",
    "spec",
    "unit",
    "quantity",
    "unit_price",
    "amount",
    "business_key",
]  # 字段语义角色，用于通用统计与后续自然语言查账


class HeaderFieldSpec(BaseModel):
    """
    表头字段映射规格。

    功能：
        描述模板表头区单个待填字段的中文名、别名、定位（Excel 坐标或 Word 占位符）、
        数据类型、是否必填与统计语义角色。
    """

    # 字段内部唯一键（英文/拼音/安全标识）
    field_key: str = Field(..., min_length=1, max_length=64)
    # 面向普通用户的中文显示名称
    label: str = Field(..., min_length=1, max_length=64)
    # 同义别名列表（供自然语言提取与后续查账匹配）
    aliases: list[str] = Field(default_factory=list)
    # 字段数据类型
    field_type: FieldType = "text"
    # 是否为提交前必填项
    required: bool = False
    # 默认单位（例如 元、吨）
    unit: str | None = None
    # 统计语义角色（例如 date 表示业务日期，subject 表示主单核心对象）
    semantic_role: SemanticRole = "none"
    # Excel 目标工作表名称（docx 可为空）
    sheet_name: str | None = None
    # Excel 单元格坐标（如 B3）或 Word 占位符键名（如 project_name）
    target_ref: str = Field(..., min_length=1, max_length=128)


class DetailColumnSpec(BaseModel):
    """
    明细表列映射规格。

    功能：
        描述明细表中单列的中文名称、列位置（Excel 列字母如 B 或 Word 表格列索引）、
        数据类型、单位与统计语义。
    """

    # 列字段内部唯一键
    field_key: str = Field(..., min_length=1, max_length=64)
    # 中文列标题
    label: str = Field(..., min_length=1, max_length=64)
    # 同义别名列表
    aliases: list[str] = Field(default_factory=list)
    # 列数据类型
    field_type: FieldType = "text"
    # 是否必填
    required: bool = False
    # 固定单位（若每行不同可留空并由 unit 列提供）
    unit: str | None = None
    # 统计语义角色（quantity/unit/unit_price/amount/material_or_item 等）
    semantic_role: SemanticRole = "none"
    # Excel 列字母（如 B）或 Word 列号字符串（如 0）
    column_ref: str = Field(..., min_length=1, max_length=16)
    # 是否为模板自带公式列（True 时写入阶段严格跳过，绝不覆盖公式）
    is_formula_col: bool = False


class DetailTableSpec(BaseModel):
    """
    明细区域整体规格。

    功能：
        描述明细区在模板中的工作表/表格索引、起始行、最大容量（单页凭证模式下
        超出即阻止生成并保留草稿）以及各列绑定配置。
    """

    # 是否启用明细表（纯表头单据可设为 False）
    enabled: bool = True
    # Excel 工作表名称
    sheet_name: str | None = None
    # Excel 明细起始行号（1 基）或 Word 表格索引（0 基）
    start_row: int = Field(default=7, ge=1)
    # 单页模板允许的最大明细行数（None 表示连续台账不限行数）
    max_rows: int | None = Field(default=None, ge=1)
    # Word 表格在文档中的索引（仅 docx 使用）
    word_table_index: int | None = Field(default=None, ge=0)
    # Word 明细样例行索引（仅 docx 使用）
    word_sample_row_index: int | None = Field(default=None, ge=0)
    # 明细列映射列表
    columns: list[DetailColumnSpec] = Field(default_factory=list)


class TemplateSpec(BaseModel):
    """
    模板完整绑定规格（随 template_versions 不可变保存）。

    功能：
        汇总表头字段、明细表配置、金额计算规则与自定义语义说明，
        作为渲染、提取、导入与查询的统一元信息契约。
    """

    # 模板文件类型（xlsx 或 docx）
    file_type: Literal["xlsx", "docx"]
    # 台账模式：voucher（单页凭证，超行拦截）或 continuous（连续台账）
    ledger_mode: Literal["voucher", "continuous"] = "voucher"
    # 表头字段映射列表
    header_fields: list[HeaderFieldSpec] = Field(default_factory=list)
    # 明细表配置
    detail_table: DetailTableSpec = Field(default_factory=DetailTableSpec)
    # 说明备注
    notes: str = ""


class TemplateScanResult(BaseModel):
    """
    模板首次上传扫描结果（供网页步骤 1 预览与步骤 2 中文绑定）。
    """

    # 文件类型
    file_type: Literal["xlsx", "docx"]
    # 原文件 SHA-256 指纹
    orig_file_sha256: str
    # 只读封存后的服务器内部相对/绝对路径摘要
    archived_path: str
    # 工作表名称列表（xlsx）
    sheet_names: list[str] = Field(default_factory=list)
    # Excel 只读预览网格（按 sheet_name 分组，每格含 coord/value/is_formula/is_merged）
    excel_grids: dict[str, list[list[dict[str, Any]]]] = Field(default_factory=dict)
    # Excel 合并单元格列表（按 sheet_name 分组）
    merged_ranges: dict[str, list[str]] = Field(default_factory=dict)
    # Excel 公式单元格列表（按 sheet_name 分组）
    formula_cells: dict[str, list[str]] = Field(default_factory=dict)
    # Word 占位符列表（docx）
    word_placeholders: list[str] = Field(default_factory=list)
    # Word 表格预览结构（docx）
    word_tables: list[dict[str, Any]] = Field(default_factory=list)
    # 发现的不支持结构或高风险结构预警列表
    warnings: list[str] = Field(default_factory=list)
    # 系统自动推测的候选绑定规格草稿（仅作建议，须人工核对）
    suggested_spec: TemplateSpec


class TemplateVersionSaveRequest(BaseModel):
    """
    保存模板新版本请求（网页步骤 3 通过后提交）。
    """

    # 模板名称
    name: str = Field(..., min_length=1, max_length=100)
    # 台账别称列表
    aliases: list[str] = Field(default_factory=list)
    # 模板描述
    description: str = ""
    # 原件封存路径（由上传扫描接口返回）
    archived_path: str = Field(..., min_length=1)
    # 原件 SHA-256 指纹
    orig_file_sha256: str = Field(..., min_length=64, max_length=64)
    # 人工核对后的完整绑定规格
    spec: TemplateSpec


# ==================== 【块 3】智能填表、提取与手改锁契约 ====================
class FollowUpQuestion(BaseModel):
    """
    信息缺失、模糊日期或数值冲突时的系统追问项。
    """

    # 目标字段键名（或全局标识）
    field_key: str
    # 追问中文提示
    question: str
    # 追问原因类型
    reason: Literal["missing_required", "ambiguous_date", "missing_year", "unit_unclear", "conflict"]


class FieldConflict(BaseModel):
    """
    后续输入与人工已修改字段发生冲突时的提示项（手改优先，不静默覆盖）。
    """

    # 冲突范围（header 或 detail）
    scope: Literal["header", "detail"]
    # 明细行下标（表头冲突时为 None）
    row_index: int | None = None
    # 字段键名
    field_key: str
    # 字段中文名
    label: str
    # 当前人工锁定值
    manual_value: Any
    # 新提取到的候选值
    extracted_value: Any
    # 冲突说明
    message: str


class DraftPayload(BaseModel):
    """
    前端与后端之间流转的完整填表草稿对象。
    """

    # 目标模板 ID
    template_id: str
    # 目标模板版本 ID
    version_id: str
    # 表头键值字典
    header: dict[str, Any] = Field(default_factory=dict)
    # 明细行字典列表
    items: list[dict[str, Any]] = Field(default_factory=list)
    # 已被人工手动编辑过的表头字段键名集合（保护不被后续提取静默覆盖）
    manually_edited_header_keys: list[str] = Field(default_factory=list)
    # 已被人工手动编辑过的明细单元格标识（格式："{row_index}.{field_key}"）
    manually_edited_item_cells: list[str] = Field(default_factory=list)
    # 相对日期自动换算来源提示（如 {"entry_date": "由'今天'按Asia/Shanghai换算"}）
    derived_hints: dict[str, str] = Field(default_factory=dict)


class ExtractRequest(BaseModel):
    """
    自然语言提取/多轮补全请求。
    """

    # 模板 ID
    template_id: str
    # 模板版本 ID（可选，默认取当前启用版本）
    version_id: str | None = None
    # 用户自然语言输入文本
    user_text: str = Field(..., min_length=1, max_length=8000)
    # 当前已存在的草稿（多轮补全时传入，用于合并与手改锁保护）
    current_draft: DraftPayload | None = None
    # 本次请求期望使用的模式（offline 或 llm；llm 仅在后端允许时生效）
    mode: Literal["offline", "llm"] = "offline"


class ExtractResponse(BaseModel):
    """
    自然语言提取结果响应。
    """

    # 实际使用的提取模式
    extractor_mode: Literal["offline", "llm"]
    # 更新后的完整草稿
    draft: DraftPayload
    # 系统追问列表
    follow_up_questions: list[FollowUpQuestion] = Field(default_factory=list)
    # 手改冲突提示列表
    conflicts: list[FieldConflict] = Field(default_factory=list)
    # 按已确认规则计算出的参考总金额（缺价部分不计入；全缺或未配置则为 None）
    computed_total_amount: float | None = None
    # 缺单价/缺金额的明细行数
    missing_price_count: int = 0
    # 提示信息（例如模型未启用回退离线、或上下文钩子提示）
    notices: list[str] = Field(default_factory=list)
    # 用户输入中模板无对应字段承接的额外信息提示
    unmapped_hints: list[str] = Field(default_factory=list)


class CommitRecordRequest(BaseModel):
    """
    确认生成文件并正式入库请求（带客户端幂等键）。
    """

    # 客户端生成的幂等键（同一草稿连点重试必须保持同一值）
    idempotency_key: str = Field(..., min_length=8, max_length=128)
    # 待提交草稿
    draft: DraftPayload
    # 来源类型（默认 agent_entry）
    source_type: Literal["agent_entry", "manual_revision"] = "agent_entry"
    # 使用的提取模式标记
    extractor_mode: Literal["offline", "llm"] = "offline"


class CommitRecordResponse(BaseModel):
    """
    确认入库响应。
    """

    # 记录 ID
    record_id: str
    # 流水序号
    seq_no: int
    # 状态（成功时为 committed）
    status: Literal["pending_render", "committed", "failed"]
    # 是否由幂等键命中历史已提交记录（True 表示防重重放，未新增记录）
    replayed: bool = False
    # 生成的原格式副本下载路径
    generated_file_path: str | None = None
    # 参考总金额
    computed_total_amount: float | None = None
    # 缺价行数
    missing_price_count: int = 0
    # 提示或错误信息
    message: str = ""


# ==================== 【块 4】旧 Excel 续记与冲突裁决契约 ====================
class LegacyConflictDecision(BaseModel):
    """
    旧表重传冲突行的逐条人工裁决项。
    """

    # 预览阶段生成的行临时标识
    preview_row_id: str
    # 裁决动作：keep_existing（保留原值）、overwrite（修订覆写并留审计）、insert_new（作为独立新行导入）、skip（跳过）
    decision: Literal["keep_existing", "overwrite", "insert_new", "skip"]
    # 若与既有记录冲突，关联的目标原 record_id
    target_record_id: str | None = None
    # 修订原因说明
    reason: str = ""


class LegacyCommitRequest(BaseModel):
    """
    旧 Excel 预览核对后的确认导入请求。
    """

    # 预览阶段返回的临时批次令牌/封存路径
    archive_path: str = Field(..., min_length=1)
    # 原始文件名
    orig_filename: str = Field(..., min_length=1)
    # 原文件 SHA-256
    file_sha256: str = Field(..., min_length=64, max_length=64)
    # 原文件 MD5
    file_md5: str = Field(..., min_length=32, max_length=32)
    # 目标台账模板 ID
    template_id: str
    # 来源逻辑键（例如用户指定的台账来源名或原文件名）
    source_key: str = Field(..., min_length=1, max_length=128)
    # 选中的 Excel 工作表名称
    sheet_name: str = Field(..., min_length=1, max_length=128)
    # 人工核对通过、确认导入的新增行编号列表（对应预览行 preview_row_id）
    selected_new_row_ids: list[str] = Field(default_factory=list)
    # 冲突行或不确定归属行的人工裁决列表
    conflict_decisions: list[LegacyConflictDecision] = Field(default_factory=list)


# ==================== 【块 5】统一受限 QuerySpec 与集成接口契约 ====================
FilterOp = Literal["eq", "contains", "contains_any", "gte", "lte", "in"]  # 允许的受限筛选操作符


class FieldFilter(BaseModel):
    """
    受限字段筛选条件（严禁包含 SQL 片段）。
    """

    # 白名单字段键名（对应模板表头或明细列 field_key）
    field_key: str = Field(..., min_length=1, max_length=64)
    # 操作符
    op: FilterOp = "eq"
    # 筛选值（in 操作符传列表，其余传标量）
    value: Any


class QuerySpec(BaseModel):
    """
    统一受限台账查询契约（网页筛选、导出、TestAgent 受控查询共用）。
    """

    # 目标模板 ID
    template_id: str = Field(..., min_length=1, max_length=64)
    # 可选指定版本 ID（留空时查该模板下全部 committed 记录并检查版本口径一致性）
    version_id: str | None = None
    # 查询视角：records（单据汇总视图）或 line_items（明细行视图）
    view_mode: Literal["records", "line_items"] = "records"
    # 业务日期起（YYYY-MM-DD）
    date_from: str | None = None
    # 业务日期止（YYYY-MM-DD）
    date_to: str | None = None
    # 数据来源过滤（空表示全部）
    source_types: list[Literal["agent_entry", "legacy_import", "manual_revision"]] = Field(default_factory=list)
    # 关键词模糊匹配（作用于主单对象与明细文本）
    keyword: str | None = None
    # 结构化字段筛选条件列表
    field_filters: list[FieldFilter] = Field(default_factory=list)
    # 可选分组统计字段键名（例如报销单按部门分组）
    group_by_field: str | None = None
    # 分页页码（1 基）
    page: int = Field(default=1, ge=1)
    # 每页条数（上限 500 防单次全表拖垮）
    page_size: int = Field(default=50, ge=1, le=500)

    @field_validator("date_from", "date_to")
    @classmethod
    def _validate_iso_date(cls, v: str | None) -> str | None:
        """
        校验起止日期格式为 YYYY-MM-DD（若非空）。

        参数：
            v: 日期字符串或 None。

        返回值：
            合法的日期字符串或 None。
        """
        if v is None or not v.strip():
            return None
        cleaned = v.strip()
        # 简单结构校验：长度为 10 且包含两个连字符
        if len(cleaned) != 10 or cleaned[4] != "-" or cleaned[7] != "-":
            raise ValueError("日期筛选必须使用 YYYY-MM-DD 格式")
        return cleaned


class IntegrationDraftRequest(BaseModel):
    """
    供 TestAgent / 未来总控调用的受控建草稿请求（仅建草稿，绝不直接入账）。
    """

    # 目标模板 ID
    template_id: str
    # 自然语言描述文本
    user_text: str = Field(..., min_length=1, max_length=8000)
    # 提取模式（默认离线规则）
    mode: Literal["offline", "llm"] = "offline"


# ==================== 【块 6】V2 统一对话工作台契约 ====================
class ChatSessionCreateRequest(BaseModel):
    """新建对话会话请求。"""

    title: str = Field(default="新对话", min_length=1, max_length=80)


class ChatMessageRequest(BaseModel):
    """向指定会话发送消息或响应澄清卡片的请求。"""

    text: str = Field(default="", max_length=8000)
    # 用户在选表澄清卡片点选的目标模板 ID
    selected_template_id: str | None = None
    # 澄清交互动作标识（如 select_template / query_category / query_person / query_template）
    clarify_action: str | None = None
    # 澄清卡片携带的结构化参数
    clarify_payload: dict[str, Any] = Field(default_factory=dict)
    # 可选指定提取/路由模式（未传时由后端按是否配置模型自动决定）
    mode: Literal["offline", "llm"] | None = None


class ChatDraftUpdateRequest(BaseModel):
    """用户在草稿卡片上手动修改表头或明细后的保存请求。"""

    draft: DraftPayload


class ChatDraftSwitchTemplateRequest(BaseModel):
    """用户在草稿卡片上显式切换模板并按原句重新提取的请求。"""

    target_template_id: str = Field(..., min_length=1, max_length=64)
    # 若留空则使用当前会话最近一次触发草稿的原始输入文本
    source_text: str | None = None
    mode: Literal["offline", "llm"] | None = None


class ChatDraftCommitRequest(BaseModel):
    """用户在草稿卡片上人工确认入账请求（严格走两阶段防撕裂提交）。"""

    # 可选覆盖当前草稿（提交前携带界面最新编辑值）
    draft: DraftPayload | None = None
    # 可选指定历史草稿消息 ID，用于提交后锁定该卡片防止重复提交
    draft_message_id: str | None = None
    # 可选幂等键（未传时复用会话绑定键）
    idempotency_key: str | None = None
    extractor_mode: Literal["offline", "llm"] = "offline"


# ==================== 【块 7】单据整单可恢复删除与恢复契约 ====================
class RecordDeleteRequest(BaseModel):
    """台账单据整单可恢复删除请求（保留原件、审计与编号，绝不物理抹除）。"""

    # 可选删除原因（便于审计与回收站追溯）
    reason: str = Field(default="", max_length=200)


class RecordRestoreRequest(BaseModel):
    """从已删除列表恢复单据请求（恢复后重新计入查询、统计与导出）。"""

    # 可选恢复原因说明
    reason: str = Field(default="", max_length=200)
