"""
FormAgent V2 模型配置持久化、双层端点绑定与 Windows 凭据管理器安全存储模块。

模块定位：
    1. 将非敏感模型配置（开关、Base URL、Model、端点指纹、四段式凭据目标名、更新时间）
       以白名单和严格类型校验原子写入 `<data_dir>/llm_profile.json`，严禁任何密钥字段落盘；
    2. 将敏感 API Key 与规范化服务端点封装进结构化 JSON 信封，再交由 Windows 凭据管理器
       原生接口（advapi32.dll）加密存储，实现「目标名端点哈希 + 密文信封端点」双层严格绑定；
    3. 每次持久化生成全新随机 slot_id 目标名（写时复制），彻底避免 A->B 保存失败覆盖可用旧 A；
    4. 非 Windows 平台返回 UnsupportedCredentialStore（supported=False），绝不降级写明文到磁盘；
    5. 提供 URL 合法性校验、端点规范串/指纹、目标名归属校验、密钥脱敏与启动安全降级恢复。

安全边界：
    - 严禁把密钥写入 TargetName、Comment、日志、异常文本或 JSON 配置文件。
    - 本模块纯标准库实现（ctypes / hashlib / json / re / uuid / urllib），零第三方依赖。
"""

# ==================== 【块 1】标准库导入与常量定义 ====================
from __future__ import annotations

import ctypes  # 调用 Windows 原生 advapi32.dll 凭据管理器 API
import hashlib  # 生成 data_dir 与服务端点隔离哈希
import json  # 读写非敏感配置与绑定信封 JSON
import os  # 原子替换、路径规范化与环境变量读取
import re  # 命名空间清洗、目标名格式校验与控制字符检测
import sys  # 判定运行平台（win32 vs 非 Windows）
import uuid  # 生成写时复制随机 slot_id
from abc import ABC, abstractmethod  # 凭据存储后端抽象基类
from dataclasses import replace  # 构造更新后的只读 Settings 实例
from datetime import datetime, timezone  # 生成 UTC ISO 时间戳
from pathlib import Path  # 跨平台路径操作
from typing import Any  # 通用类型标注
from urllib.parse import urlsplit  # 严格解析与规范化服务地址

from formagent.config import Settings  # 运行期只读配置数据类

# Windows 凭据管理器常量
_CRED_TYPE_GENERIC = 1  # 通用凭据类型
_CRED_PERSIST_LOCAL_MACHINE = 2  # 当前用户加密持久保存（跨进程与重启有效）
_ERROR_NOT_FOUND = 1168  # Windows API 条目不存在错误码
_MAX_CREDENTIAL_BLOB_BYTES = 2560  # Windows 凭据管理器单条 Blob 字节上限
_FIXED_CRED_USERNAME = "FormAgentLocalUser"  # 固定非敏感用户名标识
_FIXED_CRED_COMMENT = "FormAgent V2 模型访问密钥（端点绑定加密信封）"  # 固定非敏感备注

# 非敏感配置文件名、版本与严格白名单字段集合
LLM_PROFILE_FILENAME = "llm_profile.json"
_PROFILE_SCHEMA_VERSION = 1
_ENVELOPE_SCHEMA_VERSION = 1
_ALLOWED_PROFILE_KEYS = frozenset({
    "schema_version",
    "enabled",
    "base_url",
    "model",
    "endpoint_fingerprint",
    "credential_target",
    "updated_at",
})
# 禁止落盘或从配置文件采信的敏感键名特征
_FORBIDDEN_SECRET_KEYS = frozenset({
    "api_key",
    "llm_api_key",
    "secret",
    "token",
    "password",
    "authorization",
})
# 合法命名空间字符过滤正则与 slot_id 格式正则
_SAFE_NS_RE = re.compile(r"[^A-Za-z0-9._-]+")
_SLOT_ID_RE = re.compile(r"^[0-9a-f]{8}$")
_CTRL_OR_WS_RE = re.compile(r"[\s\x00-\x1f\x7f]")


# ==================== 【块 2】异常、URL 规范化、双层指纹与脱敏辅助 ====================
class CredentialStoreError(RuntimeError):
    """凭据存储读写、信封校验或删除失败时抛出的受控异常（消息已脱敏）。"""


def _utc_now_iso() -> str:
    """返回当前 UTC 时间的 ISO-8601 字符串。"""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def is_truthy_env(name: str) -> bool:
    """判断指定环境变量是否为真值开关（1/true/yes/on）。"""
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def scrub_secret(text: str, *secrets: str) -> str:
    """
    将异常信息或日志文本中可能出现的任何敏感密钥替换为 [REDACTED]。

    参数：
        text: 原始文本或异常消息。
        *secrets: 待脱敏的密钥明文列表（空字符串或过短片段会被忽略）。

    返回值：
        脱敏后的安全字符串。
    """
    cleaned = str(text or "")
    for sec in secrets:
        token = (sec or "").strip()
        if len(token) >= 4 and token in cleaned:
            cleaned = cleaned.replace(token, "[REDACTED]")
    return cleaned


def _resolve_namespace(namespace: str | None = None) -> str:
    """清洗并规范化凭据命名空间（默认 FormAgent，仅保留安全字符）。"""
    raw_ns = namespace if namespace is not None else os.environ.get("FORMAGENT_CREDENTIAL_NAMESPACE", "FormAgent")
    return _SAFE_NS_RE.sub("", (raw_ns or "").strip())[:64] or "FormAgent"


def _data_dir_hash(data_dir: Path) -> str:
    """计算规范化数据目录路径的 12 位 SHA-256 指纹，用于隔离不同实例。"""
    norm_dir = os.path.normcase(os.path.normpath(str(Path(data_dir).expanduser().resolve())))
    return hashlib.sha256(norm_dir.encode("utf-8")).hexdigest()[:12]


def validate_and_normalize_base_url(raw_url: str) -> str:
    """
    严格校验并规范化 OpenAI 兼容服务 Base URL。

    校验规则：
        1. 禁止包含空白字符或控制字符；
        2. 仅允许 http 或 https 协议；
        3. 要求非空 hostname，且严禁在 URL 中内嵌账号或密码；
        4. 禁止查询参数（?）或锚点（#）；
        5. scheme 与 hostname 统一小写化，去除末尾多余斜杠。
    """
    candidate = (raw_url or "").strip()
    if not candidate:
        raise ValueError("服务地址（Base URL）不能为空。")
    if _CTRL_OR_WS_RE.search(candidate):
        raise ValueError("服务地址不能包含空白或控制字符。")

    parsed = urlsplit(candidate)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise ValueError("服务地址仅支持 http:// 或 https:// 协议。")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("出于安全保护，禁止在服务地址中内嵌账号或密码。")
    if not parsed.hostname:
        raise ValueError("服务地址缺少合法的主机名（hostname）。")
    if parsed.query or parsed.fragment:
        raise ValueError("服务地址请勿包含查询参数（?）或锚点（#）。")

    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("服务地址中的端口号不合法。") from exc

    host = parsed.hostname.lower()
    host_part = f"[{host}]" if ":" in host else host
    port_part = f":{port}" if port is not None else ""
    path_part = parsed.path.rstrip("/")
    return f"{scheme}://{host_part}{port_part}{path_part}"


def endpoint_identity(url: str) -> tuple[str, str, int, str] | None:
    """
    提取 URL 的规范端点四元组 (scheme, hostname, effective_port, normalized_path)。
    """
    cleaned = (url or "").strip()
    if not cleaned:
        return None
    try:
        norm = validate_and_normalize_base_url(cleaned)
    except ValueError:
        return None
    parsed = urlsplit(norm)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    eff_port = parsed.port if parsed.port is not None else (443 if scheme == "https" else 80)
    norm_path = parsed.path.rstrip("/")
    return (scheme, host, eff_port, norm_path)


def canonical_endpoint_str(url: str) -> str:
    """
    由 endpoint_identity 构造唯一规范端点字符串（用于指纹计算与加密信封绑定）。

    示例：
        "https://API.Example.com/v1/" -> "https://api.example.com:443/v1"
    """
    ident = endpoint_identity(url)
    if ident is None:
        raise ValueError("服务地址不合法，无法生成规范端点标识。")
    scheme, host, eff_port, norm_path = ident
    host_part = f"[{host}]" if ":" in host else host
    return f"{scheme}://{host_part}:{eff_port}{norm_path}"


def endpoint_fingerprint(url: str) -> str:
    """计算规范端点的 12 位 SHA-256 指纹，写入目标名与配置文件供快速防篡改校验。"""
    canon = canonical_endpoint_str(url)
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()[:12]


def instance_target_prefix(data_dir: Path, namespace: str | None = None) -> str:
    """
    返回当前实例在凭据管理器中的目标名前缀 `{safe_ns}:llm:{dir_hash}:`，
    供「清除保存配置」安全枚举本实例残留槽位（严禁越界触碰其他实例）。
    """
    safe_ns = _resolve_namespace(namespace)
    dir_hash = _data_dir_hash(data_dir)
    return f"{safe_ns}:llm:{dir_hash}:"


def build_credential_target(
    data_dir: Path,
    base_url: str,
    namespace: str | None = None,
    slot_id: str | None = None,
) -> str:
    """
    构造四段式严格隔离与写时复制凭据目标名：
        `{safe_ns}:llm:{dir_hash}:{ep_hash}:{slot_id}`

    设计目的：
        - dir_hash 防止跨数据目录读取或误删；
        - ep_hash 在目标名层面绑定服务端点，仅改 JSON 地址也会在读取前直接被拒绝；
        - slot_id 使每次保存写入新槽位，避免 A->B 保存失败时破坏可用旧配置 A。
    """
    safe_ns = _resolve_namespace(namespace)
    dir_hash = _data_dir_hash(data_dir)
    ep_hash = endpoint_fingerprint(base_url)
    eff_slot = (slot_id or uuid.uuid4().hex[:8]).strip().lower()
    if not _SLOT_ID_RE.match(eff_slot):
        raise ValueError("凭据槽位标识（slot_id）必须为 8 位小写十六进制字符。")
    return f"{safe_ns}:llm:{dir_hash}:{ep_hash}:{eff_slot}"


def is_valid_target_for_instance(
    target_name: str,
    data_dir: Path,
    base_url: str | None = None,
    namespace: str | None = None,
) -> bool:
    """
    校验给定凭据目标名是否严格属于当前实例（及可选指定端点）。

    当 base_url 非空时，还要求第 4 段端点哈希精确等于 endpoint_fingerprint(base_url)。
    """
    cleaned = (target_name or "").strip()
    if not cleaned:
        return False
    safe_ns = _resolve_namespace(namespace)
    dir_hash = _data_dir_hash(data_dir)
    if base_url is not None:
        try:
            ep_hash = endpoint_fingerprint(base_url)
        except ValueError:
            return False
        ep_pat = re.escape(ep_hash)
    else:
        ep_pat = r"[0-9a-f]{12}"
    pattern = rf"^{re.escape(safe_ns)}:llm:{re.escape(dir_hash)}:{ep_pat}:[0-9a-f]{{8}}$"
    return bool(re.match(pattern, cleaned))


# ==================== 【块 3】凭据存储抽象与 Windows 原生实现 ====================
class CredentialStore(ABC):
    """凭据存储后端抽象基类，便于跨平台降级与隔离单元测试注入。"""

    @property
    @abstractmethod
    def supported(self) -> bool:
        """当前平台/后端是否支持持久化安全存储。"""

    @property
    @abstractmethod
    def backend_name(self) -> str:
        """面向界面的后端中文名称。"""

    @abstractmethod
    def write(self, target_name: str, secret: str) -> None:
        """加密写入指定目标名的载荷；失败抛出 CredentialStoreError。"""

    @abstractmethod
    def read(self, target_name: str) -> str | None:
        """读取指定目标名的载荷；不存在返回 None，读取异常抛出 CredentialStoreError。"""

    @abstractmethod
    def delete(self, target_name: str) -> bool:
        """删除指定目标名的条目；不存在时幂等返回 False，失败抛出 CredentialStoreError。"""

    def enumerate_targets(self, filter_pattern: str) -> list[str]:
        """按通配符前缀枚举当前后端中属于本实例的目标名（默认返回空列表，不支持枚举时由子类覆盖）。"""
        return []


class UnsupportedCredentialStore(CredentialStore):
    """非 Windows 平台的安全占位后端（supported=False，绝不写明文到磁盘）。"""

    def __init__(self, reason: str = "当前非 Windows 系统，不支持 Windows 凭据管理器") -> None:
        """记录不支持原因说明。"""
        self._reason = reason

    @property
    def supported(self) -> bool:
        """恒返回 False，提示上层仅允许内存临时使用。"""
        return False

    @property
    def backend_name(self) -> str:
        """返回不可用原因说明。"""
        return self._reason

    def write(self, target_name: str, secret: str) -> None:
        """拒绝持久化写入，绝不退化为明文落盘。"""
        raise CredentialStoreError(f"{self._reason}，无法永久保存密钥。请改用「仅本次使用」。")

    def read(self, target_name: str) -> str | None:
        """不支持读取持久化密钥，统一返回 None。"""
        return None

    def delete(self, target_name: str) -> bool:
        """无持久化条目可删，幂等返回 False。"""
        return False


if sys.platform == "win32":
    from ctypes import wintypes  # 仅在 Windows 平台加载 Win32 基础类型

    class _CREDENTIALW(ctypes.Structure):
        """Win32 CREDENTIALW 结构体精确内存布局映射（供 advapi32.dll 调用）。"""

        _fields_ = [
            ("Flags", wintypes.DWORD),
            ("Type", wintypes.DWORD),
            ("TargetName", wintypes.LPWSTR),
            ("Comment", wintypes.LPWSTR),
            ("LastWritten", wintypes.FILETIME),
            ("CredentialBlobSize", wintypes.DWORD),
            ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
            ("Persist", wintypes.DWORD),
            ("AttributeCount", wintypes.DWORD),
            ("Attributes", ctypes.c_void_p),
            ("TargetAlias", wintypes.LPWSTR),
            ("UserName", wintypes.LPWSTR),
        ]


class WindowsCredentialStore(CredentialStore):
    """基于 advapi32.dll 原生接口的 Windows 凭据管理器存储后端。"""

    def __init__(self) -> None:
        """初始化 advapi32 函数签名（use_last_error=True 确保准确捕获 Win32 错误码）。"""
        if sys.platform != "win32":
            raise CredentialStoreError("WindowsCredentialStore 仅支持 Windows 系统。")
        self._advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        self._advapi32.CredWriteW.argtypes = [ctypes.POINTER(_CREDENTIALW), wintypes.DWORD]
        self._advapi32.CredWriteW.restype = wintypes.BOOL
        self._advapi32.CredReadW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.POINTER(ctypes.POINTER(_CREDENTIALW)),
        ]
        self._advapi32.CredReadW.restype = wintypes.BOOL
        self._advapi32.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
        self._advapi32.CredDeleteW.restype = wintypes.BOOL
        self._advapi32.CredEnumerateW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(ctypes.POINTER(ctypes.POINTER(_CREDENTIALW))),
        ]
        self._advapi32.CredEnumerateW.restype = wintypes.BOOL
        self._advapi32.CredFree.argtypes = [ctypes.c_void_p]
        self._advapi32.CredFree.restype = None

    @property
    def supported(self) -> bool:
        """Windows 平台支持原生加密凭据持久化。"""
        return True

    @property
    def backend_name(self) -> str:
        """返回后端中文名称。"""
        return "Windows 凭据管理器"

    def write(self, target_name: str, secret: str) -> None:
        """将载荷以 UTF-16LE 编码加密写入当前用户 Windows 凭据管理器。"""
        if not target_name or not target_name.strip():
            raise CredentialStoreError("凭据目标名不能为空。")
        clean_secret = secret or ""
        if not clean_secret:
            raise CredentialStoreError("凭据载荷不能为空，无法写入凭据管理器。")
        blob_bytes = clean_secret.encode("utf-16-le")
        if len(blob_bytes) > _MAX_CREDENTIAL_BLOB_BYTES:
            raise CredentialStoreError(
                f"凭据载荷过长（UTF-16LE 编码 {len(blob_bytes)} 字节，超出 Windows 凭据管理器上限 {_MAX_CREDENTIAL_BLOB_BYTES} 字节）。"
            )

        blob_buf = (ctypes.c_ubyte * len(blob_bytes)).from_buffer_copy(blob_bytes)
        cred = _CREDENTIALW()
        cred.Flags = 0
        cred.Type = _CRED_TYPE_GENERIC
        cred.TargetName = target_name
        cred.Comment = _FIXED_CRED_COMMENT
        cred.CredentialBlobSize = len(blob_bytes)
        cred.CredentialBlob = ctypes.cast(blob_buf, ctypes.POINTER(ctypes.c_ubyte))
        cred.Persist = _CRED_PERSIST_LOCAL_MACHINE
        cred.AttributeCount = 0
        cred.Attributes = None
        cred.TargetAlias = None
        cred.UserName = _FIXED_CRED_USERNAME

        ctypes.set_last_error(0)
        ok = self._advapi32.CredWriteW(ctypes.byref(cred), 0)
        if not ok:
            err_code = ctypes.get_last_error()
            raise CredentialStoreError(f"写入 Windows 凭据管理器失败（系统错误码 {err_code}）。")

    def read(self, target_name: str) -> str | None:
        """从当前用户 Windows 凭据管理器读取载荷；不存在时返回 None。"""
        if not target_name or not target_name.strip():
            return None
        cred_ptr = ctypes.POINTER(_CREDENTIALW)()
        ctypes.set_last_error(0)
        ok = self._advapi32.CredReadW(target_name, _CRED_TYPE_GENERIC, 0, ctypes.byref(cred_ptr))
        if not ok:
            err_code = ctypes.get_last_error()
            if err_code == _ERROR_NOT_FOUND:
                return None
            raise CredentialStoreError(f"读取 Windows 凭据管理器失败（系统错误码 {err_code}）。")
        try:
            cred = cred_ptr.contents
            size = int(cred.CredentialBlobSize)
            if size <= 0 or not cred.CredentialBlob:
                return None
            raw = ctypes.string_at(cred.CredentialBlob, size)
            return raw.decode("utf-16-le")
        except UnicodeDecodeError as exc:
            raise CredentialStoreError("已保存凭据内容解码失败，请清除后重新保存密钥。") from exc
        finally:
            if cred_ptr:
                self._advapi32.CredFree(cred_ptr)

    def delete(self, target_name: str) -> bool:
        """删除当前用户 Windows 凭据管理器中对应条目；不存在时幂等返回 False。"""
        if not target_name or not target_name.strip():
            return False
        ctypes.set_last_error(0)
        ok = self._advapi32.CredDeleteW(target_name, _CRED_TYPE_GENERIC, 0)
        if not ok:
            err_code = ctypes.get_last_error()
            if err_code == _ERROR_NOT_FOUND:
                return False
            raise CredentialStoreError(f"删除 Windows 凭据管理器条目失败（系统错误码 {err_code}）。")
        return True

    def enumerate_targets(self, filter_pattern: str) -> list[str]:
        """按通配符前缀枚举当前用户 Windows 凭据目标名（用于测试清理反证，绝不读取密钥）。"""
        count = wintypes.DWORD(0)
        creds_ptr = ctypes.POINTER(ctypes.POINTER(_CREDENTIALW))()
        ctypes.set_last_error(0)
        ok = self._advapi32.CredEnumerateW(filter_pattern, 0, ctypes.byref(count), ctypes.byref(creds_ptr))
        if not ok:
            err_code = ctypes.get_last_error()
            if err_code == _ERROR_NOT_FOUND:
                return []
            raise CredentialStoreError(f"枚举 Windows 凭据目标失败（系统错误码 {err_code}）。")
        try:
            return [
                str(creds_ptr[i].contents.TargetName)
                for i in range(int(count.value))
                if creds_ptr[i] and creds_ptr[i].contents.TargetName
            ]
        finally:
            if creds_ptr:
                self._advapi32.CredFree(creds_ptr)


def create_default_credential_store() -> CredentialStore:
    """按当前操作系统返回默认的凭据存储后端。"""
    if sys.platform == "win32":
        return WindowsCredentialStore()
    return UnsupportedCredentialStore()


# ==================== 【块 4】端点绑定加密信封读写（防错配双保险） ====================
def write_bound_secret(store: CredentialStore, target_name: str, base_url: str, secret: str) -> None:
    """
    将密钥与规范化服务端点打包为结构化 JSON 信封后写入凭据存储。

    设计原因：
        即使目标名意外被篡改或复用，读取端也会二次核对密文信封内的 endpoint 字段，
        杜绝把端点 A 的密钥错配发给端点 B。
    """
    clean_secret = secret or ""
    if not clean_secret:
        raise CredentialStoreError("访问密钥不能为空，无法写入凭据管理器。")
    canon_ep = canonical_endpoint_str(base_url)
    envelope = json.dumps(
        {"v": _ENVELOPE_SCHEMA_VERSION, "endpoint": canon_ep, "api_key": clean_secret},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    # 提前执行 UTF-16LE 长度核验，防止超长密钥被底库截断或报错带出明文
    blob_len = len(envelope.encode("utf-16-le"))
    if blob_len > _MAX_CREDENTIAL_BLOB_BYTES:
        raise CredentialStoreError(
            f"访问密钥与绑定信封过长（{blob_len} 字节，超出上限 {_MAX_CREDENTIAL_BLOB_BYTES} 字节）。"
        )
    store.write(target_name, envelope)


def read_bound_secret(store: CredentialStore, target_name: str, expected_base_url: str) -> str | None:
    """
    读取并严格校验凭据信封中的版本与服务端点绑定关系。

    返回值：
        - 凭据不存在返回 None；
        - 信封格式非法、版本不支持或 endpoint 与 expected_base_url 不一致时抛出 CredentialStoreError。
    """
    raw_blob = store.read(target_name)
    if raw_blob is None:
        return None
    expected_ep = canonical_endpoint_str(expected_base_url)
    try:
        parsed = json.loads(raw_blob)
    except Exception as exc:
        raise CredentialStoreError("已保存凭据信封格式非法，已拒绝使用，请清除后重新保存密钥。") from exc
    if not isinstance(parsed, dict):
        raise CredentialStoreError("已保存凭据信封结构非法，已拒绝使用。")
    ver = parsed.get("v")
    ep = parsed.get("endpoint")
    key = parsed.get("api_key")
    # 显式使用 type(ver) is int 排除 bool 子类 True==1 的隐蔽漏洞
    if type(ver) is not int or ver != _ENVELOPE_SCHEMA_VERSION:
        raise CredentialStoreError("已保存凭据信封版本不受支持，已拒绝使用，请重新保存密钥。")
    if not isinstance(ep, str) or not isinstance(key, str) or not key:
        raise CredentialStoreError("已保存凭据信封字段缺失或类型非法，已拒绝使用。")
    if ep != expected_ep:
        raise CredentialStoreError("已保存凭据绑定的服务地址与当前配置不一致，已拒绝错配使用。")
    return key


# ==================== 【块 5】非敏感配置 llm_profile.json 严格校验与原子读写 ====================
def get_llm_profile_path(data_dir: Path) -> Path:
    """返回指定数据目录下的非敏感模型配置文件路径。"""
    return Path(data_dir).resolve() / LLM_PROFILE_FILENAME


def _contains_forbidden_key(obj: Any) -> str | None:
    """递归检查对象中是否意外夹带任何敏感字段名。"""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if str(k).strip().lower() in _FORBIDDEN_SECRET_KEYS:
                return str(k)
            found = _contains_forbidden_key(v)
            if found:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _contains_forbidden_key(item)
            if found:
                return found
    return None


def save_llm_profile(
    data_dir: Path,
    *,
    enabled: bool,
    base_url: str,
    model: str,
    endpoint_fingerprint: str,
    credential_target: str,
) -> dict[str, Any]:
    """
    以严格白名单字段原子写入非敏感配置文件 `<data_dir>/llm_profile.json`。

    安全铁律：
        显式断言不含任何 api_key/secret/token 等敏感字段，采用同目录临时文件 + os.replace 原子替换。
    """
    profile_path = get_llm_profile_path(data_dir)
    profile_path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "schema_version": _PROFILE_SCHEMA_VERSION,
        "enabled": bool(enabled),
        "base_url": str(base_url or "").strip(),
        "model": str(model or "").strip(),
        "endpoint_fingerprint": str(endpoint_fingerprint or "").strip(),
        "credential_target": str(credential_target or "").strip(),
        "updated_at": _utc_now_iso(),
    }
    assert set(payload.keys()) == _ALLOWED_PROFILE_KEYS, "llm_profile.json 包含非白名单字段"
    assert _contains_forbidden_key(payload) is None, "严禁将敏感密钥写入 llm_profile.json"

    tmp_path = profile_path.with_name(f"{profile_path.name}.tmp")
    try:
        tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp_path, profile_path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
    return payload


def load_llm_profile(data_dir: Path) -> tuple[dict[str, Any] | None, str | None]:
    """
    严格类型校验读取 `<data_dir>/llm_profile.json`，返回 `(profile_dict | None, warning | None)`。

    铁律：
        - 绝不使用松散 bool("false")/int("1")/str(123) 强转；
        - 任何版本不符、字段类型非法、夹带敏感字段或 JSON 损坏均安全返回 (None, 中文告警)，绝不崩溃。
    """
    profile_path = get_llm_profile_path(data_dir)
    if not profile_path.exists():
        return (None, None)
    try:
        raw = json.loads(profile_path.read_text(encoding="utf-8"))
    except Exception:
        return (None, "已保存的模型配置文件损坏或格式非法，已安全降级为离线模式，请重新配置。")
    if not isinstance(raw, dict):
        return (None, "已保存的模型配置文件根节点必须为 JSON 对象，已安全降级为离线模式，请重新配置。")

    bad_key = _contains_forbidden_key(raw)
    if bad_key:
        return (
            None,
            "检测到模型配置文件夹带敏感字段，已拒绝加载并安全降级为离线模式，请清除后重新通过「记住配置并应用」保存。",
        )

    extra_keys = set(raw.keys()) - _ALLOWED_PROFILE_KEYS
    if extra_keys:
        return (None, "已保存的模型配置文件包含未知字段，已安全降级为离线模式，请重新配置。")

    # schema_version 必须严格为 int 且等于 1（显式排除 bool）
    ver = raw.get("schema_version")
    if type(ver) is not int or ver != _PROFILE_SCHEMA_VERSION:
        return (None, "已保存的模型配置版本号非法或不受支持，已安全降级为离线模式，请重新配置。")

    # enabled 必须严格为 bool（防止字符串 "false" 被误判为 True）
    enabled = raw.get("enabled")
    if type(enabled) is not bool:
        return (None, "已保存的模型配置启用开关类型非法（须为布尔值），已安全降级为离线模式，请重新配置。")

    raw_url = raw.get("base_url")
    model = raw.get("model")
    ep_fp = raw.get("endpoint_fingerprint")
    cred_target = raw.get("credential_target")
    updated_at = raw.get("updated_at")
    if not (isinstance(raw_url, str) and isinstance(model, str) and isinstance(ep_fp, str) and isinstance(cred_target, str)):
        return (None, "已保存的模型配置字段类型非法（地址/模型/指纹/目标名须为字符串），已安全降级为离线模式，请重新配置。")
    if updated_at is not None and not isinstance(updated_at, str):
        return (None, "已保存的模型配置更新时间字段类型非法，已安全降级为离线模式，请重新配置。")

    try:
        norm_url = validate_and_normalize_base_url(raw_url)
    except ValueError:
        return (None, "已保存的模型服务地址格式不合法，已安全降级为离线模式，请重新配置。")

    profile = {
        "schema_version": ver,
        "enabled": enabled,
        "base_url": norm_url,
        "model": model.strip(),
        "endpoint_fingerprint": ep_fp.strip().lower(),
        "credential_target": cred_target.strip(),
        "updated_at": updated_at.strip() if isinstance(updated_at, str) and updated_at.strip() else None,
    }
    return (profile, None)


def delete_llm_profile(data_dir: Path) -> bool:
    """幂等删除 `<data_dir>/llm_profile.json`，返回是否实际删除了文件。"""
    profile_path = get_llm_profile_path(data_dir)
    if not profile_path.exists():
        return False
    profile_path.unlink(missing_ok=True)
    return True


# ==================== 【块 6】启动阶段配置恢复与双层端点绑定校验 ====================
def restore_settings_on_startup(
    base_settings: Settings,
    store: CredentialStore,
) -> tuple[Settings, dict[str, Any]]:
    """
    在应用启动时按明确优先级恢复模型配置与安全元状态。

    优先级：
        1. FORMAGENT_FORCE_OFFLINE 为真 -> 强制离线（绝不读凭据或外发请求，并记录 llm_forced_offline=True）；
        2. 存在 `<data_dir>/llm_profile.json` -> 先做严格类型校验与目标名/端点指纹双重校验，
           通过后才读取并核验密文信封内 endpoint；任一环节失败均安全降级为离线并给出中文告警；
        3. 否则 -> 保持 base_settings（默认离线，或仅当用户自行通过环境变量完整注入时标 env）。
    """
    meta: dict[str, Any] = {
        "llm_forced_offline": False,
        "llm_persisted": False,
        "llm_has_saved_key": False,
        "llm_source": "offline",
        "llm_restore_warning": None,
        "llm_saved_at": None,
        "saved_base_url": "",
        "saved_endpoint_fingerprint": "",
        "credential_target": "",
    }

    # 优先级 1：显式强制离线开关（运行期也会继续锁定禁止启用模型或发测试请求）
    if is_truthy_env("FORMAGENT_FORCE_OFFLINE"):
        meta["llm_forced_offline"] = True
        meta["llm_source"] = "forced_offline"
        meta["llm_restore_warning"] = "当前已启用强制离线模式（FORMAGENT_FORCE_OFFLINE），不会读取保存密钥或发起任何外部模型请求。"
        return (
            replace(base_settings, llm_enabled=False, llm_api_key=""),
            meta,
        )

    # 优先级 2：读取用户明确保存的非敏感配置文件（含严格类型与版本校验）
    profile, profile_warn = load_llm_profile(base_settings.data_dir)
    if profile_warn is not None or profile is None:
        if profile_warn:
            meta["llm_restore_warning"] = profile_warn
            return (replace(base_settings, llm_enabled=False, llm_api_key=""), meta)
        # 无配置文件：走优先级 3（默认离线或环境变量配置）
        env_ready = bool(
            base_settings.llm_enabled
            and base_settings.llm_base_url
            and base_settings.llm_api_key
            and base_settings.llm_model
        )
        meta["llm_source"] = "env" if env_ready else "offline"
        return (base_settings, meta)

    # 双层绑定第一道防线：核验 endpoint_fingerprint 与四段式目标名严格匹配当前实例与 base_url
    expected_ep_hash = endpoint_fingerprint(profile["base_url"])
    prof_ep_hash = profile["endpoint_fingerprint"]
    prof_target = profile["credential_target"]
    if prof_ep_hash != expected_ep_hash or not is_valid_target_for_instance(
        prof_target,
        base_settings.data_dir,
        base_url=profile["base_url"],
    ):
        meta.update(
            {
                "llm_persisted": False,
                "llm_has_saved_key": False,
                "llm_source": "offline",
                "llm_saved_at": profile["updated_at"],
                "saved_base_url": "",
                "saved_endpoint_fingerprint": "",
                "credential_target": "",
                "llm_restore_warning": (
                    "检测到配置文件的数据目录、凭据命名空间或服务端点与当前绑定不一致，"
                    "已拒绝读取凭据并安全降级为离线模式，请重新输入密钥并保存。"
                ),
            }
        )
        return (
            replace(
                base_settings,
                llm_enabled=False,
                llm_base_url=profile["base_url"],
                llm_model=profile["model"],
                llm_api_key="",
            ),
            meta,
        )

    meta.update(
        {
            "llm_persisted": True,
            "llm_saved_at": profile["updated_at"],
            "saved_base_url": profile["base_url"],
            "saved_endpoint_fingerprint": expected_ep_hash,
            "credential_target": prof_target,
        }
    )

    # 非 Windows 平台：保留地址和模型名供核对，安全降级为离线
    if not store.supported:
        meta["llm_source"] = "offline"
        meta["llm_restore_warning"] = "当前非 Windows 系统，无法读取 Windows 凭据管理器中的密钥，已安全降级为离线模式。"
        return (
            replace(
                base_settings,
                llm_enabled=False,
                llm_base_url=profile["base_url"],
                llm_model=profile["model"],
                llm_api_key="",
            ),
            meta,
        )

    # 双层绑定第二道防线：读取解密并校验密文信封内的 endpoint 与 profile["base_url"] 严格相等
    try:
        saved_key = read_bound_secret(store, prof_target, profile["base_url"])
    except CredentialStoreError as exc:
        meta["llm_source"] = "offline"
        meta["llm_has_saved_key"] = False
        meta["llm_restore_warning"] = (
            f"已恢复模型地址与模型名称，但凭据校验或读取失败（{exc}），已安全降级为离线模式，请重新输入密钥并保存。"
        )
        return (
            replace(
                base_settings,
                llm_enabled=False,
                llm_base_url=profile["base_url"],
                llm_model=profile["model"],
                llm_api_key="",
            ),
            meta,
        )

    if not saved_key:
        meta["llm_source"] = "offline"
        meta["llm_has_saved_key"] = False
        meta["llm_restore_warning"] = (
            "已恢复模型地址与模型名称，但在当前 Windows 用户凭据管理器中未找到已保存密钥，"
            "已安全降级为离线模式，请重新输入密钥并保存。"
        )
        return (
            replace(
                base_settings,
                llm_enabled=False,
                llm_base_url=profile["base_url"],
                llm_model=profile["model"],
                llm_api_key="",
            ),
            meta,
        )

    # 校验全部通过：按用户保存的 enabled 开关恢复运行态
    meta["llm_has_saved_key"] = True
    eff_enabled = bool(profile["enabled"] and profile["base_url"] and profile["model"])
    meta["llm_source"] = "persisted" if eff_enabled else "offline"
    return (
        replace(
            base_settings,
            llm_enabled=eff_enabled,
            llm_base_url=profile["base_url"],
            llm_model=profile["model"],
            llm_api_key=saved_key,
        ),
        meta,
    )
