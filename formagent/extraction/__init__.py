"""
FormAgent 自然语言提取与手改锁子包。

模块定位：
    提供线程安全 httpx 连接池（http_client）、预留知识库只读钩子（context_hook）、
    离线确定性规则提取器（offline_extractor）以及默认关闭的可选兼容模型提取器（llm_extractor）。
"""

# ==================== 【块 1】子包公共导出 ====================
from formagent.extraction.context_hook import (  # 知识库只读扩展插槽
    NoopContextProvider,
    ReferenceContextProvider,
)
from formagent.extraction.http_client import HttpClientPool  # 线程安全连接池
from formagent.extraction.llm_extractor import extract_with_llm  # 可选外部模型提取入口
from formagent.extraction.offline_extractor import extract_offline  # 离线确定性提取入口

# 显式声明对外导出的符号列表
__all__ = [
    "HttpClientPool",
    "NoopContextProvider",
    "ReferenceContextProvider",
    "extract_offline",
    "extract_with_llm",
]
