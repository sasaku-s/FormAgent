"""
FormAgent 旧 Excel 台账续记子包。

模块定位：
    提供旧 Excel 只读封存、工作表预览、前导零与合计行识别、基于多重集频次的
    重传比对与冲突裁决、以及增量续记入库能力。
"""

# ==================== 【块 1】子包公共导出 ====================
from formagent.legacy.importer import LegacyImporter  # 旧表续记核心引擎

# 显式声明对外导出的符号列表
__all__ = ["LegacyImporter"]
