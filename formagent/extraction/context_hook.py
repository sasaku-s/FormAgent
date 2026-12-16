"""
FormAgent 知识库辅助填表只读扩展插槽模块。

模块定位：
    按 V2 联合终稿要求，为后续阶段「根据知识库制度/合同内容辅助填表（待定）」
    预留低侵入的只读接口 Protocol，首版默认提供空实现 NoopContextProvider。

核心边界：
    1. 本接口为纯只读提示槽位，绝不允许自动写入草稿或直接入账。
    2. 首版不引入任何 Chroma / RAG 检索依赖，保证安装轻量。
"""

# ==================== 【块 1】标准库与契约导入 ====================
from __future__ import annotations

from typing import Any, Protocol  # 定义结构化接口协议

from formagent.schemas import TemplateSpec  # 模板绑定规格


# ==================== 【块 2】只读扩展插槽协议与默认空实现 ====================
class ReferenceContextProvider(Protocol):
    """
    只读知识库辅助填表接口协议（预留插槽）。

    功能：
        后续阶段可接入只读检索器，根据模板字段与用户输入返回制度条款提示。
    """

    def lookup_hints(self, template_spec: TemplateSpec, user_text: str) -> list[dict[str, Any]]:
        """
        查询与当前填表相关的只读参考提示（首版不修改草稿内容）。

        参数：
            template_spec: 当前选中模板的绑定规格。
            user_text: 用户自然语言输入文本。

        返回值：
            参考提示列表（每项可包含 title、excerpt、source）。
        """
        ...


class NoopContextProvider:
    """
    首版默认空实现：不查询任何外部知识库，直接返回空提示列表。
    """

    def lookup_hints(self, template_spec: TemplateSpec, user_text: str) -> list[dict[str, Any]]:
        """
        空实现固定返回空列表。

        参数：
            template_spec: 模板绑定规格（未使用）。
            user_text: 用户输入文本（未使用）。

        返回值：
            空列表 []。
        """
        # 返回 List 处理结果
        return []
