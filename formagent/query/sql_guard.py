"""
FormAgent 纯只读 SQL 二次静态纵深审计闸门模块。

模块定位：
    借鉴 TestAgent 的 SQL AST 纵深防御思想，在 QueryEngine 编译出参数化 SQL 后、
    提交只读 SQLite 连接执行前，进行独立静态 AST 审计（5 道防线）：
    1. 非空与单语句校验（严禁分号多语句堆叠）；
    2. 根节点白名单校验（仅允许 Select / Union / Subquery）；
    3. 全树 AST 遍历拦截任何写操作与管理命令节点；
    4. 禁止访问 sqlite_master / sqlite_schema 等系统元数据表；
    5. 禁止调用 load_extension 等高危系统函数。

核心边界：
    - 零全局耦合，仅依赖 re 与 sqlglot。
    - 绝不执行动态 SQL 字符串，仅作编译后 SQL 的只读二次审计闸门。

外部依赖：
    - re（Python 标准库）
    - sqlglot>=25.0.0
"""

# ==================== 【块 1】标准库与 sqlglot AST 导入 ====================
from __future__ import annotations

import re  # 拦截高危系统表名与关键字兜底检查
import sqlglot  # SQL 词法与 AST 解析器
from sqlglot import exp  # AST 节点类型定义

# 禁止出现的系统表与危险函数标识（不区分大小写）
_FORBIDDEN_IDENTIFIERS = {
    "sqlite_master",
    "sqlite_temp_master",
    "sqlite_schema",
    "sqlite_temp_schema",
    "load_extension",
    "fts3_tokenizer",
    "randomblob",
}
# 禁止出现的写操作/DDL/会话控制关键字（作为 AST 之上的正则双保险）
_FORBIDDEN_KEYWORDS_RE = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|REPLACE|TRUNCATE|ATTACH|DETACH|PRAGMA|VACUUM|REINDEX)\b",
    re.IGNORECASE,
)


# ==================== 【块 2】只读审计异常与 5 道防线校验器 ====================
class SqlGuardError(ValueError):
    """
    SQL 语句未通过只读纵深审计时抛出的安全异常。
    """


def assert_readonly_sql(sql: str) -> None:
    """
    对即将执行的 SQL 执行 5 道静态只读 AST 纵深审计，不通过立即抛出 SqlGuardError。

    参数：
        sql: 参数化编译后的 SQL 字符串。

    返回值：
        None（校验通过静默返回）。
    """
    cleaned = (sql or "").strip()
    # 判断条件 UnaryOp 是否成立
    if not cleaned:
        raise SqlGuardError("SQL 语句不能为空。")

    # 防线 1：正则快速拦截显式写关键词（不依赖字符串字面量误杀，后续还会做 AST 确认）
    # 剥离单引号字符串字面量后再检查关键词，避免正常业务筛选词误触发
    without_literals = re.sub(r"'(?:''|[^'])*'", "''", cleaned)
    # 判断条件 _FORBIDDEN_KEYWORDS_RE.search() 是否成立
    if _FORBIDDEN_KEYWORDS_RE.search(without_literals):
        raise SqlGuardError("检测到非只读 SQL 关键词，已拒绝执行。")

    # 防线 2：禁止访问系统元数据表与高危扩展函数
    lowered_no_lit = without_literals.lower()
    # 遍历 _FORBIDDEN_IDENTIFIERS 中的每一项
    for bad_ident in _FORBIDDEN_IDENTIFIERS:
        if re.search(rf"\b{re.escape(bad_ident)}\b", lowered_no_lit):
            raise SqlGuardError(f"禁止访问系统表或高危函数：{bad_ident}")

    # 防线 3：使用 sqlglot 解析为 AST，强制仅允许单条语句
    try:
        statements = sqlglot.parse(cleaned, read="sqlite")
    except Exception as exc:
        raise SqlGuardError(f"SQL 语法解析失败：{exc}") from exc

    # 判断条件 BoolOp 是否成立
    if len(statements) != 1 or statements[0] is None:
        raise SqlGuardError("仅允许执行单条 SELECT/WITH 只读查询语句。")

    # 设置 root 的值
    root = statements[0]

    # 防线 4：根节点必须为 Select 或 Union（CTE WITH 挂在 Select 上）
    if not isinstance(root, (exp.Select, exp.Union)):
        raise SqlGuardError(f"不允许的 SQL 根节点类型：{type(root).__name__}")

    # 防线 5：全树遍历确保不存在任何嵌套写节点或 Command 节点
    forbidden_node_types = tuple(
        t
        for t in (
            getattr(exp, "Insert", None),
            getattr(exp, "Update", None),
            getattr(exp, "Delete", None),
            getattr(exp, "Drop", None),
            getattr(exp, "Alter", None),
            getattr(exp, "Create", None),
            getattr(exp, "Command", None),
            getattr(exp, "Pragma", None),
        )
        if t is not None
    )
    # 遍历 root.walk() 中的每一项
    for node in root.walk():
        # 判断条件 BoolOp 是否成立
        if forbidden_node_types and isinstance(node, forbidden_node_types):
            raise SqlGuardError(f"AST 中存在禁止的非只读节点：{type(node).__name__}")
