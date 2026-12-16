"""
FormAgent 受控只读集成门面模块（供 TestAgent 与未来总控调用）。

模块定位：
    1. list_ledgers()：返回所有启用台账的 template_id、name、aliases 及字段语义元信息，
       严禁包含任何真实明细行或样本数据；
    2. query_ledger(query_spec)：复用统一 QueryEngine，严格只读且拒绝写操作，
       返回最新已确认记录的统计汇总、分单位数量、缺价未计入数与原单追溯入口；
    3. list_managed_sources()：返回按 (source_key, sheet_name) 精确登记的托管源与哈希，
       供 TestAgent 屏蔽 DuckDB 同工作表旧快照防双算，同时保留同文件其他工作表可查；
    4. create_draft_handoff(req)：仅生成待人工确认草稿与网页跳转 URL，绝不直接入账。

核心边界：
    - 仅限 FormAgent 侧暴露服务能力，不修改 TestAgent 任何文件。
    - 严禁在此模块提供任何跳过人工确认的正式写入接口。

外部依赖：
    - formagent.config.Settings
    - formagent.db.repository.FormRepository
    - formagent.extraction.offline_extractor / llm_extractor
    - formagent.query.engine.QueryEngine
"""

# ==================== 【块 1】标准库与内部模块导入 ====================
from __future__ import annotations

from typing import Any  # 通用字典类型标注

from formagent.config import Settings  # 全局配置
from formagent.db.repository import FormRepository  # 核心仓储
from formagent.extraction.http_client import HttpClientPool  # 连接池
from formagent.extraction.llm_extractor import extract_with_llm  # 可选兼容模型提取
from formagent.extraction.offline_extractor import extract_offline  # 离线提取
from formagent.query.engine import QueryEngine  # 统一查询引擎
from formagent.schemas import IntegrationDraftRequest, QuerySpec  # 请求契约


# ==================== 【块 2】IntegrationService 受控集成门面 ====================
class IntegrationService:
    """
    供 TestAgent 与未来总控调用的受控只读门面。

    功能：
        隔离外部调度与内部写操作，所有查询走 QueryEngine，所有填表请求止步于草稿。
    """

    def __init__(
        self,
        settings: Settings,
        repo: FormRepository,
        query_engine: QueryEngine,
        http_pool: HttpClientPool,
    ) -> None:
        """
        初始化集成门面。

        参数：
            settings: 运行期配置。
            repo: 核心仓储。
            query_engine: 统一查询引擎。
            http_pool: 可选模型连接池。

        返回值：
            None。
        """
        # 绑定配置、仓储、统一查询引擎与可选模型连接池
        self.settings = settings
        # 设置 self.repo 的值
        self.repo = repo
        # 设置 self.query_engine 的值
        self.query_engine = query_engine
        # 设置 self.http_pool 的值
        self.http_pool = http_pool

    def list_ledgers(self) -> list[dict[str, Any]]:
        """
        返回所有启用台账的元信息与字段语义（严禁返回任何真实明细或样本数据）。

        参数：
            无。

        返回值：
            台账元信息列表。
        """
        # 仅读取处于启用状态的模板元信息
        templates = self.repo.list_templates(include_inactive=False)
        # 初始化带类型标注的变量 ledgers
        ledgers: list[dict[str, Any]] = []
        # 遍历 templates 中的每一项
        for tpl in templates:
            spec = tpl.get("spec") or {}
            # 提取表头字段的脱敏语义定义（不含任何业务值）
            header_meta = [
                {
                    "field_key": f.get("field_key"),
                    "label": f.get("label"),
                    "aliases": f.get("aliases", []),
                    "field_type": f.get("field_type"),
                    "unit": f.get("unit"),
                    "semantic_role": f.get("semantic_role"),
                }
                for f in spec.get("header_fields", [])
            ]
            # 提取明细列的脱敏语义定义
            detail_cols = [
                {
                    "field_key": c.get("field_key"),
                    "label": c.get("label"),
                    "aliases": c.get("aliases", []),
                    "field_type": c.get("field_type"),
                    "unit": c.get("unit"),
                    "semantic_role": c.get("semantic_role"),
                }
                for c in (spec.get("detail_table") or {}).get("columns", [])
            ]
            # 组装单份台账的只读结构契约
            ledgers.append(
                {
                    "template_id": tpl["template_id"],
                    "name": tpl["name"],
                    "aliases": tpl.get("aliases", []),
                    "ledger_mode": tpl.get("ledger_mode"),
                    "current_version_id": tpl.get("current_version_id"),
                    "version_no": tpl.get("version_no"),
                    "schema_compatibility_key": tpl.get("schema_compatibility_key"),
                    "header_fields": header_meta,
                    "detail_columns": detail_cols,
                }
            )
        # 返回 ledgers 处理结果
        return ledgers

    def query_ledger(self, query_spec: QuerySpec) -> dict[str, Any]:
        """
        受控只读台账查询入口（仅读取 committed 记录）。

        参数：
            query_spec: 受限查询条件契约。

        返回值：
            包含汇总、分单位数量、缺价提示与原单追溯入口的查询结果字典。
        """
        # 返回 self.query_engine.execute() 处理结果
        return self.query_engine.execute(query_spec)

    def list_managed_sources(self) -> list[dict[str, Any]]:
        """
        返回精确到 (source_key, sheet_name) 的已托管来源工作表及指纹，供防双算核对。

        参数：
            无。

        返回值：
            托管源列表（含 file_sha256 与 file_md5）。
        """
        # 返回 self.repo.list_managed_sources() 处理结果
        return self.repo.list_managed_sources()

    def create_draft_handoff(self, req: IntegrationDraftRequest) -> dict[str, Any]:
        """
        仅生成待人工确认的填表草稿与网页跳转地址，严禁直接入账。

        参数：
            req: 外部传入的自然语言建草稿请求。

        返回值：
            包含提取草稿、追问列表、网页确认 URL 与 requires_human_confirmation=True 的字典。
        """
        # 校验目标模板及启用版本是否存在
        tpl_info = self.repo.get_template_version(req.template_id)
        # 判断条件 UnaryOp 是否成立
        if not tpl_info:
            raise ValueError(f"未找到模板：{req.template_id}")

        # 按调用模式执行结构化草稿提取（默认走离线规则）
        if req.mode == "llm":
            # 调用 extract_with_llm() 并赋值给 result
            result = extract_with_llm(
                settings=self.settings,
                http_pool=self.http_pool,
                template_id=req.template_id,
                version_id=tpl_info["version_id"],
                spec=tpl_info["spec"],
                user_text=req.user_text,
            )
        else:
            # 调用 extract_offline() 并赋值给 result
            result = extract_offline(
                template_id=req.template_id,
                version_id=tpl_info["version_id"],
                spec=tpl_info["spec"],
                user_text=req.user_text,
                timezone_name=self.settings.timezone,
            )

        # 显式标记必须由人工在网页端核对确认，绝不允许绕过直接入账
        return {
            "requires_human_confirmation": True,
            "committed": False,
            "web_confirm_url": f"/?tab=entry&template_id={req.template_id}",
            "extract_result": result.model_dump(),
        }
