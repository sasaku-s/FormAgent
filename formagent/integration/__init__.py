"""
FormAgent 外部受控集成接口子包。

模块定位：
    为 TestAgent 及未来统一总控提供严格受控的只读台账接口与草稿交接入口，
    不开放任何绕过人工确认的直接入账通道，也不暴露真实明细样本给元数据接口。
"""

# ==================== 【块 1】子包公共导出 ====================
from formagent.integration.service import IntegrationService  # 受控只读集成门面

# 显式声明对外导出的符号列表
__all__ = ["IntegrationService"]
