"""
FormAgent 模板扫描、保真回填与多格式导出子包。

模块定位：
    聚合模板结构扫描（scanner）、原格式保真回填（renderer）以及连续台账与
    筛选结果双 Sheet 导出（exporter）。
"""

# ==================== 【块 1】子包公共导出 ====================
from formagent.templates.exporter import (  # 连续台账与筛选报表导出器
    export_continuous_ledger_xlsx,
    export_filtered_report_xlsx,
)
from formagent.templates.renderer import (  # 保真回填引擎与异常/校验函数
    CapacityExceededError,
    MixedUnitFormulaError,
    check_mixed_unit_formula_risk,
    detect_unconditional_qty_sum_formulas,
    render_formal_record,
    render_preview_copy,
    verify_generated_file,
)
from formagent.templates.scanner import (  # 模板只读封存与结构扫描
    archive_readonly_file,
    scan_template_file,
)

# 显式声明对外导出的符号列表
__all__ = [
    "CapacityExceededError",
    "MixedUnitFormulaError",
    "archive_readonly_file",
    "check_mixed_unit_formula_risk",
    "detect_unconditional_qty_sum_formulas",
    "export_continuous_ledger_xlsx",
    "export_filtered_report_xlsx",
    "render_formal_record",
    "render_preview_copy",
    "scan_template_file",
    "verify_generated_file",
]
