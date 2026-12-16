"""
FormAgent 数据持久化子包初始化模块。

模块定位：
    聚合数据库 Schema 加载、读写/只读连接管理与核心仓储接口，
    对外屏蔽底层 SQLite WAL 与事务隔离细节。
"""

# ==================== 【块 1】子包公共导出 ====================
from formagent.db.connection import DatabaseManager  # 数据库连接与缓存版本管理器
from formagent.db.repository import FormRepository  # 核心台账与模板版本仓储

# 显式声明对外导出的符号列表
__all__ = ["DatabaseManager", "FormRepository"]
