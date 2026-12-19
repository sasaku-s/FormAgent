"""
FormAgent SQLite 数据库连接与缓存版本管理模块。

模块定位：
    管理 SQLite 数据库的建表初始化、写连接（WAL + 外键约束 + BEGIN IMMEDIATE 排他写锁）
    以及纯只读查询连接（URI mode=ro + PRAGMA query_only = ON），并维护进程内单调递增的
    缓存版本号 cache_epoch，确保每次正式提交或修订后，后续查询立即读取最新已确认快照。

核心边界：
    1. 只读查询严格走只读连接，即使上层出现意外写语句也会在数据库驱动层被直接拒绝。
    2. 写操作统一使用 write_transaction 上下文管理器，保证异常自动回滚、正常原子提交。
    3. 不依赖任何全局单例，所有状态收敛在 DatabaseManager 实例内部。

外部依赖：
    - sqlite3 / threading / contextlib / pathlib（Python 标准库）
"""

# ==================== 【块 1】标准库导入与 Schema 路径定位 ====================
from __future__ import annotations

import sqlite3  # Python 内置 SQLite 驱动
import threading  # 线程锁保护写序列化与缓存版本号递增
from contextlib import contextmanager  # 上下文管理器装饰器
from pathlib import Path  # 路径读取与 URI 构造
from typing import Iterator  # 迭代器类型标注

# 当前模块同目录下的权威建表 DDL 文件路径
_SCHEMA_SQL_PATH = Path(__file__).resolve().parent / "schema.sql"


# ==================== 【块 2】DatabaseManager 连接管理器 ====================
class DatabaseManager:
    """
    SQLite 连接生命周期与事务隔离管理器。

    功能：
        - 初始化数据库 Schema（9 张核心表与索引）。
        - 提供带 BEGIN IMMEDIATE 锁的写事务上下文，防止并发写入撕裂。
        - 提供严格只读连接（mode=ro + PRAGMA query_only = ON）供 QueryEngine 使用。
        - 维护 cache_epoch 版本号，供查询层感知数据提交变更。
    """

    def __init__(self, db_path: Path) -> None:
        """
        初始化数据库管理器（仅记录路径与锁，不立即打开长连接）。

        参数：
            db_path: SQLite 数据库文件绝对路径。

        返回值：
            None。
        """
        # 规范化数据库路径并确保父目录存在
        self.db_path = Path(db_path).resolve()
        # 进程内写锁，降低多线程下 SQLite busy 重试竞争
        self._write_lock = threading.RLock()
        # 单调递增的数据变更版本号（每次 committed/revision 后递增）
        self._cache_epoch = 0

    @property
    def cache_epoch(self) -> int:
        """
        读取当前已提交数据的缓存版本号。

        参数：
            无。

        返回值：
            当前单调递增的整数版本号。
        """
        return self._cache_epoch

    def bump_cache_epoch(self) -> int:
        """
        递增缓存版本号，通知后续新发起的查询直读最新已确认快照。

        参数：
            无。

        返回值：
            递增后的最新版本号。
        """
        with self._write_lock:
            # 原子递增版本号
            self._cache_epoch += 1
            return self._cache_epoch

    def initialize(self) -> None:
        """
        初始化数据库文件、WAL 日志模式并执行 schema.sql 建表脚本。

        参数：
            无。

        返回值：
            None。
        """
        # 确保数据库所在目录已创建
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        # 读取同目录下的 DDL 脚本
        schema_sql = _SCHEMA_SQL_PATH.read_text(encoding="utf-8")
        with self._write_lock:
            # 打开普通读写连接并设置高超时阈值
            conn = sqlite3.connect(str(self.db_path), timeout=30.0, isolation_level=None)
            try:
                # 开启 WAL 模式提升并发读性能
                conn.execute("PRAGMA journal_mode = WAL;")
                # 开启外键约束防止孤儿记录
                conn.execute("PRAGMA foreign_keys = ON;")
                # 设置等待锁超时为 30 秒
                conn.execute("PRAGMA busy_timeout = 30000;")
                # 执行幂等建表脚本（CREATE TABLE IF NOT EXISTS）
                conn.executescript(schema_sql)
                # 存量兼容：为既有数据库补齐软删除字段 deleted_at / deleted_reason（零重建表、零数据丢失）
                rec_cols = {
                    row[1]
                    for row in conn.execute("PRAGMA table_info(form_records)").fetchall()
                }
                if "deleted_at" not in rec_cols:
                    conn.execute("ALTER TABLE form_records ADD COLUMN deleted_at TEXT NULL")
                if "deleted_reason" not in rec_cols:
                    conn.execute("ALTER TABLE form_records ADD COLUMN deleted_reason TEXT NULL")
                # 在确认字段就绪后补建联合索引，加快有效记录筛选与回收站查询
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_records_active_deleted "
                    "ON form_records(template_id, status, deleted_at, record_date)"
                )
            finally:
                # 确保连接及时关闭释放文件句柄
                conn.close()

    @contextmanager
    def write_transaction(self) -> Iterator[sqlite3.Connection]:
        """
        获取受写锁保护的 SQLite 事务连接（使用 BEGIN IMMEDIATE 立即获取写锁）。

        参数：
            无。

        返回值：
            sqlite3.Connection 迭代器（支持字典风格 Row 访问）。

        关键约束：
            发生任何异常时自动 ROLLBACK，正常退出时自动 COMMIT。
        """
        with self._write_lock:
            # 使用手动事务控制（isolation_level=None）以便显式发出 BEGIN IMMEDIATE
            conn = sqlite3.connect(str(self.db_path), timeout=30.0, isolation_level=None)
            # 配置 Row 工厂方便按列名读取字段
            conn.row_factory = sqlite3.Row
            try:
                # 启用外键与忙等待超时
                conn.execute("PRAGMA foreign_keys = ON;")
                conn.execute("PRAGMA busy_timeout = 30000;")
                # 立即申请 RESERVED 写锁，避免读升级写时发生死锁
                conn.execute("BEGIN IMMEDIATE;")
                yield conn
                # 业务块无异常，提交事务
                conn.execute("COMMIT;")
            except Exception:
                # 发生异常时安全回滚（忽略连接已损坏时的二次异常）
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise
            finally:
                # 无论成败均关闭连接
                conn.close()

    @contextmanager
    def read_connection(self) -> Iterator[sqlite3.Connection]:
        """
        获取严格只读的 SQLite 连接（URI mode=ro + PRAGMA query_only = ON）。

        参数：
            无。

        返回值：
            只读 sqlite3.Connection 迭代器。

        关键约束：
            在数据库引擎层阻止任何 INSERT/UPDATE/DELETE/DDL 操作。
        """
        # 将本地路径转换为标准 file: URI 并附加 ?mode=ro 只读参数
        ro_uri = f"{self.db_path.as_uri()}?mode=ro"
        conn = sqlite3.connect(ro_uri, uri=True, timeout=30.0)
        # 配置 Row 工厂方便按列名读取结果
        conn.row_factory = sqlite3.Row
        try:
            # 显式开启只读模式作为双保险
            conn.execute("PRAGMA query_only = ON;")
            conn.execute("PRAGMA busy_timeout = 30000;")
            yield conn
        finally:
            # 查询结束立即关闭只读连接，释放 WAL 快照点
            conn.close()
