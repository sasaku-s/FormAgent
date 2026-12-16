"""
FormAgent 线程安全 HTTP 连接池管理模块。

模块定位：
    为可选外部 OpenAI 兼容模型调用提供线程安全、懒加载的 httpx.Client 持久化连接池，
    零全局单例强制耦合，支持按需创建与优雅关闭。

核心边界：
    1. 仅当用户显式开启外部模型模式时才会被调用方初始化；离线模式下绝不建立任何网络连接。
    2. trust_env=False 防止读取系统残留的不兼容代理导致连接失败。

外部依赖：
    - threading（Python 标准库）
    - httpx>=0.27.0
"""

# ==================== 【块 1】标准库与 httpx 导入 ====================
from __future__ import annotations

import threading  # 线程锁保障多线程下连接池懒加载安全
import httpx  # 同步 HTTP 客户端与连接池


# ==================== 【块 2】HttpClientPool 线程安全连接池 ====================
class HttpClientPool:
    """
    线程安全懒加载 httpx.Client 包装器。

    功能：
        复用底层 TCP/TLS 连接以降低多次模型调用开销，支持超时配置与显式关闭。
    """

    def __init__(self, timeout: float = 20.0) -> None:
        """
        初始化连接池配置（此时不立即建立网络资源）。

        参数：
            timeout: 单次请求超时时间（秒）。

        返回值：
            None。
        """
        # 保存安全下限为 1 秒的请求超时阈值
        self._timeout = max(1.0, float(timeout))
        # 创建互斥锁，防止并发首次调用时重复创建连接池
        self._lock = threading.Lock()
        # 懒加载占位，未开启模型时保持为 None
        self._client: httpx.Client | None = None

    def get_client(self) -> httpx.Client:
        """
        获取或懒加载创建 httpx.Client 实例。

        参数：
            无。

        返回值：
            可复用的 httpx.Client 实例。
        """
        # 双重检查锁：仅在首次使用或已关闭时重建客户端实例
        if self._client is None or self._client.is_closed:
            # 进入上下文管理器并自动管理资源生命周期
            with self._lock:
                # 判断条件 BoolOp 是否成立
                if self._client is None or self._client.is_closed:
                    # 禁用 trust_env 防止宿主系统 SOCKS 代理环境变量干扰
                    self._client = httpx.Client(
                        timeout=httpx.Timeout(self._timeout),
                        limits=httpx.Limits(max_keepalive_connections=5, max_connections=10),
                        trust_env=False,
                    )
        # 返回 self._client 处理结果
        return self._client

    def close(self) -> None:
        """
        安全关闭底层连接池，释放网络句柄。

        参数：
            无。

        返回值：
            None。
        """
        # 加锁检查并关闭活跃的 httpx 客户端
        with self._lock:
            # 判断条件 BoolOp 是否成立
            if self._client is not None and not self._client.is_closed:
                # 关闭资源连接（self._client.close）
                self._client.close()
                # 设置 self._client 的值
                self._client = None
