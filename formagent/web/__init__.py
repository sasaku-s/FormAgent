"""
FormAgent 统一网页服务子包。

模块定位：
    提供 FastAPI 应用工厂、REST API 路由以及单页三入口前端静态资源托管。
"""

# ==================== 【块 1】子包公共导出 ====================
from formagent.web.app import app, create_app  # FastAPI 应用实例与工厂函数

# 显式声明对外导出的符号列表
__all__ = ["app", "create_app"]
