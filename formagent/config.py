"""
FormAgent 全局配置管理模块。

模块定位：
    集中读取环境变量与运行期配置，管理持久化数据目录（数据库、原模板封存、
    导入原件归档、试填及正式导出目录）、项目时区、Web 服务默认本机绑定地址，
    以及默认关闭的可选外部大模型配置。

核心边界：
    1. 默认关闭外部大模型（llm_enabled=False），未显式开启时绝不外发业务数据。
    2. 初始化阶段主动清理环境中的 socks 代理变量，避免 httpx 客户端在未装 socksio
       时因环境残留代理设置而抛错。
    3. 所有路径统一通过 pathlib.Path 规范化，避免相对路径漂移与路径穿越风险。

外部依赖：
    - os / pathlib / dataclasses（Python 标准库）
    - zoneinfo（Python 3.9+ 标准库，用于校验项目时区）
    - python-dotenv（可选加载 .env 文件）
"""

# ==================== 【块 1】标准库与可选 .env 加载 ====================
from __future__ import annotations

import os  # 读取与清理进程环境变量
from dataclasses import dataclass  # 定义不可变/结构化配置对象
from pathlib import Path  # 跨平台路径解析与目录创建
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError  # 校验项目时区合法性

try:
    # 若环境安装了 python-dotenv，则加载工作区根目录的 .env（不覆盖已有环境变量）
    from dotenv import load_dotenv

    load_dotenv(override=False)  # 仅补充未设置的环境变量
except ImportError:
    # 未安装 python-dotenv 时静默跳过，直接使用系统环境变量
    pass


# ==================== 【块 2】环境变量安全清洗与解析辅助 ====================
def _sanitize_proxy_env() -> None:
    """
    清理进程中可能导致 httpx 崩溃的 SOCKS 代理环境变量。

    参数：
        无。

    返回值：
        None。

    关键约束：
        仅当代理地址以 socks:// / socks5:// / socks4:// 开头时移除，
        避免在未安装 socksio 扩展时触发 httpx ImportError。
    """
    # 需要检查的常见代理环境变量名（含大小写形式）
    proxy_keys = ("ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy")
    for key in proxy_keys:
        # 读取当前代理环境变量值并转为小写做前缀判断
        val = os.environ.get(key, "").strip().lower()
        if val.startswith(("socks://", "socks4://", "socks4a://", "socks5://", "socks5h://")):
            # 移除不兼容的 SOCKS 代理配置，防止影响 httpx 连接池初始化
            os.environ.pop(key, None)


def _parse_bool(raw: str | None, default: bool = False) -> bool:
    """
    将环境变量字符串安全解析为布尔值。

    参数：
        raw: 环境变量原始字符串。
        default: 当 raw 为空或无法识别时的默认值。

    返回值：
        解析后的布尔值。
    """
    if raw is None or not raw.strip():
        # 未配置时直接返回默认值
        return default
    # 统一转小写并去除首尾空白
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    # 无法识别的取值退回默认安全值
    return default


def _validate_timezone(tz_name: str) -> str:
    """
    校验时区名称是否合法，非法时回退到 Asia/Shanghai。

    参数：
        tz_name: 目标 IANA 时区名称（例如 Asia/Shanghai）。

    返回值：
        合法的 IANA 时区名称字符串。
    """
    candidate = (tz_name or "").strip() or "Asia/Shanghai"
    try:
        # 尝试构建 ZoneInfo 实例以验证系统/tzdata 是否支持该时区
        ZoneInfo(candidate)
        return candidate
    except ZoneInfoNotFoundError:
        # 若环境缺少 tzdata 或配置拼写有误，回退到默认上海时区
        return "Asia/Shanghai"


# ==================== 【块 3】Settings 配置数据类与目录布局 ====================
@dataclass(frozen=True)
class Settings:
    """
    FormAgent 运行期配置对象（只读冻结）。

    属性说明：
        data_dir: 持久化数据根目录。
        db_path: SQLite 主台账数据库文件路径。
        templates_dir: 原模板只读封存目录。
        template_inbox_dir: 专用模板待导入收件目录（与只读封存目录严格分离）。
        imports_dir: 旧 Excel 原件只读封存目录。
        exports_dir: 导出文件总目录。
        generated_dir: 正式单笔回填文件目录。
        preview_dir: 模板试填临时文件目录。
        continuous_exports_dir: 标准连续台账全量导出目录。
        filtered_exports_dir: 筛选双 Sheet 报表导出目录。
        timezone: 项目默认时区名称。
        host: Web 服务绑定主机地址（默认 127.0.0.1）。
        port: Web 服务监听端口（默认 8000）。
        llm_enabled: 是否显式启用外部大模型。
        llm_base_url: OpenAI 兼容接口 Base URL。
        llm_api_key: 外部模型 API Key（仅内存持有，不落盘日志）。
        llm_model: 外部模型名称。
        llm_timeout: 外部模型请求超时秒数。
    """

    data_dir: Path
    db_path: Path
    templates_dir: Path
    template_inbox_dir: Path
    imports_dir: Path
    exports_dir: Path
    generated_dir: Path
    preview_dir: Path
    continuous_exports_dir: Path
    filtered_exports_dir: Path
    timezone: str
    host: str
    port: int
    llm_enabled: bool
    llm_base_url: str
    llm_api_key: str
    llm_model: str
    llm_timeout: float

    def ensure_directories(self) -> None:
        """
        确保持久化数据根目录及所有子目录存在。

        参数：
            无。

        返回值：
            None。
        """
        # 依次创建数据库父目录、模板封存目录、专用收件目录、导入目录与各类导出目录
        for target in (
            self.data_dir,
            self.db_path.parent,
            self.templates_dir,
            self.template_inbox_dir,
            self.imports_dir,
            self.exports_dir,
            self.generated_dir,
            self.preview_dir,
            self.continuous_exports_dir,
            self.filtered_exports_dir,
        ):
            # exist_ok=True 确保重复调用幂等安全
            target.mkdir(parents=True, exist_ok=True)


# ==================== 【块 4】配置加载工厂函数 ====================
def load_settings(data_dir_override: str | Path | None = None) -> Settings:
    """
    从当前环境变量构建 Settings 实例。

    参数：
        data_dir_override: 可选的数据目录覆盖路径，主要用于测试或脚本指定独立目录。

    返回值：
        已规范化路径的 Settings 实例。
    """
    # 先清洗可能引发 httpx 异常的 SOCKS 代理环境变量
    _sanitize_proxy_env()

    # 解析数据根目录并转为绝对路径
    raw_data_dir = data_dir_override or os.environ.get("FORMAGENT_DATA_DIR") or "./data"
    data_dir = Path(raw_data_dir).expanduser().resolve()

    # 解析各项导出与封存子目录路径
    exports_dir = data_dir / "exports"
    # 解析监听端口，非法数字回退到 8000
    try:
        port = int(os.environ.get("FORMAGENT_PORT", "8000"))
    except ValueError:
        port = 8000

    # 解析模型超时秒数，非法数字回退到 20.0 秒
    try:
        llm_timeout = float(os.environ.get("FORMAGENT_LLM_TIMEOUT", "20.0"))
    except ValueError:
        llm_timeout = 20.0

    # 解析专用模板待导入收件目录（默认位于 data_dir/template_inbox，支持环境变量独立覆盖）
    raw_inbox_dir = (os.environ.get("FORMAGENT_TEMPLATE_INBOX_DIR") or "").strip()
    template_inbox_dir = (
        Path(raw_inbox_dir).expanduser().resolve()
        if raw_inbox_dir
        else (data_dir / "template_inbox")
    )

    # 构建并返回只读配置对象
    return Settings(
        data_dir=data_dir,
        db_path=data_dir / "formagent.db",
        templates_dir=data_dir / "templates",
        template_inbox_dir=template_inbox_dir,
        imports_dir=data_dir / "imports",
        exports_dir=exports_dir,
        generated_dir=exports_dir / "generated",
        preview_dir=exports_dir / "previews",
        continuous_exports_dir=exports_dir / "continuous",
        filtered_exports_dir=exports_dir / "filtered",
        timezone=_validate_timezone(os.environ.get("FORMAGENT_TIMEZONE", "Asia/Shanghai")),
        host=(os.environ.get("FORMAGENT_HOST") or "127.0.0.1").strip() or "127.0.0.1",
        port=port,
        llm_enabled=_parse_bool(os.environ.get("FORMAGENT_LLM_ENABLED"), default=False),
        llm_base_url=(os.environ.get("FORMAGENT_LLM_BASE_URL") or "").strip().rstrip("/"),
        llm_api_key=(os.environ.get("FORMAGENT_LLM_API_KEY") or "").strip(),
        llm_model=(os.environ.get("FORMAGENT_LLM_MODEL") or "").strip(),
        llm_timeout=max(1.0, llm_timeout),
    )


# ==================== 【块 5】默认只读配置实例与运行时常量 ====================
# 模块级默认时区常量，供离线提取器等无状态工具函数参考
DEFAULT_TIMEZONE = _validate_timezone(os.environ.get("FORMAGENT_TIMEZONE", "Asia/Shanghai"))
