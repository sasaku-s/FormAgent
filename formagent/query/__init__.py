"""
FormAgent 统一受限查询与只读 SQL 审计子包。

模块定位：
    聚合纯静态只读 SQL 二次纵深审计闸门（sql_guard）与受限 QuerySpec
    参数化查询及严格计量聚合引擎（engine）。
"""

# ==================== 【块 1】子包公共导出 ====================
from formagent.query.engine import QueryEngine  # 受限查询与严格聚合引擎
from formagent.query.sql_guard import SqlGuardError, assert_readonly_sql  # SQL 只读纵深闸门

# 显式声明对外导出的符号列表
__all__ = ["QueryEngine", "SqlGuardError", "assert_readonly_sql"]
