"""
FormAgent 专用模板收件目录（template_inbox）安全护栏与只读清单模块。

模块定位：
    1. 与只读封存目录 templates/ 严格分离，专门承接用户放入的待导入模板文件；
    2. 提供零越界路径校验（validate_inbox_file_path），阻止任意本机文件读取、
       UNC 网络路径、设备/扩展路径、协议前缀、NTFS 备用数据流（ADS）、
       相对越界（..）以及符号链接 / NTFS Junction / 重解析点跳转；
    3. 提供只读扫描清单（list_inbox_files），主动跳过并计数任何不安全链接项，
       附带 SHA-256 重复模板提示，绝不修改、移动或删除收件目录原件。

核心安全边界：
    - 严禁使用跟随链接的递归遍历（如 rglob）；统一通过 os.scandir 显式栈遍历，
      在进入子目录或读取文件前先执行 lstat 重解析点检测。
    - 严禁读取超过 20 MB 的异常大文件或不支持的带宏/旧版格式。
"""

# ==================== 【块 1】标准库导入与安全常量 ====================
from __future__ import annotations

import hashlib  # 计算待导入原件 SHA-256 指纹以识别库中重复模板
import os  # 执行 lstat、abspath、scandir 与 Windows 文件属性位检测
import re  # 检测盘符与协议/备用数据流格式
import stat  # 备用 symlink 位判定
from datetime import datetime, timezone  # 格式化文件修改时间为可读 UTC ISO 字符串
from pathlib import Path  # 路径规范化与 relative_to 边界校验
from typing import Any  # 通用类型标注

# 单份模板文件最大允许体积：20 MB
MAX_TEMPLATE_FILE_BYTES = 20 * 1024 * 1024
# 界面可展示的体积上限提示值（单位：MB）
MAX_TEMPLATE_FILE_MB = 20
# 单次收件目录扫描最多返回的合法文件数，避免误选超大目录拖慢接口
MAX_INBOX_LIST_COUNT = 200
# Windows NTFS 文件属性位：FILE_ATTRIBUTE_REPARSE_POINT（覆盖符号链接、Junction、重解析点）
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
# 允许导入的模板扩展名白名单
ALLOWED_INBOX_EXTENSIONS = {".xlsx", ".docx"}
# 明确拒绝并提示转换格式的历史或带宏扩展名
UNSUPPORTED_LEGACY_EXTENSIONS = {".xls", ".doc", ".xlsm", ".xlsb", ".docm"}
# Windows 盘符绝对路径前缀（如 C:\ 或 D:/）
_WIN_DRIVE_ABS_RE = re.compile(r"^[A-Za-z]:[\\/]")
# Windows 盘符相对路径前缀（如 C:foo.xlsx），视为歧义路径直接拒绝
_WIN_DRIVE_REL_RE = re.compile(r"^[A-Za-z]:(?![\\/])")
# 显式禁止的网络或本地协议前缀（小写比较）
_FORBIDDEN_PROTOCOLS = ("file://", "http://", "https://", "ftp://", "smb://")


# ==================== 【块 2】重解析点 / 符号链接 / Junction 检测 ====================
def is_reparse_or_symlink(path: Path) -> bool:
    """
    判断指定路径是否为符号链接、NTFS 目录联接（Junction）或任何重解析点。

    参数：
        path: 待检测的文件或目录路径。

    返回值：
        若命中符号链接或 Windows REPARSE_POINT 属性返回 True；路径不存在或为普通对象返回 False。

    关键约束：
        必须使用 os.lstat（不跟随链接），同时覆盖断链的 Junction 与普通符号链接。
    """
    try:
        # 优先执行 lstat 获取链接节点自身属性，避免跟随目标
        st = os.lstat(str(path))
    except OSError:
        # 目标不存在或无权 lstat 时先交由上层存在性检查处理
        return False

    # POSIX / 通用符号链接判定
    if stat.S_ISLNK(st.st_mode):
        return True

    # Windows 特有重解析点属性（涵盖 mklink /J 创建的 Junction 与符号链接）
    file_attrs = getattr(st, "st_file_attributes", 0)
    if file_attrs & _FILE_ATTRIBUTE_REPARSE_POINT:
        return True

    # 额外兜底调用 Path.is_symlink，覆盖少数兼容层差异
    try:
        return path.is_symlink()
    except OSError:
        return False


def _compute_file_sha256(file_path: Path) -> str:
    """分块计算文件 SHA-256 十六进制摘要，避免大文件一次性读入内存。"""
    digest = hashlib.sha256()
    with file_path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _check_extension_and_size(file_path: Path) -> str:
    """校验模板扩展名白名单与体积上限（0 < size <= 20 MB），返回小写无点格式名。"""
    ext = file_path.suffix.lower()
    if ext in UNSUPPORTED_LEGACY_EXTENSIONS:
        raise ValueError(f"暂不支持旧版或带宏格式 {ext}，请先另存为标准 .xlsx 或 .docx 后再添加。")
    if ext not in ALLOWED_INBOX_EXTENSIONS:
        raise ValueError(f"不支持的文件格式 {ext or '(无后缀)'}，仅允许 .xlsx 与 .docx 模板文件。")

    size = file_path.stat().st_size
    if size <= 0:
        raise ValueError("模板文件为空（0 字节），请确认原件内容完整。")
    if size > MAX_TEMPLATE_FILE_BYTES:
        raise ValueError(
            f"模板文件超过 {MAX_TEMPLATE_FILE_MB} MB 体积上限（当前 {size / (1024 * 1024):.1f} MB），已拒绝读取。"
        )
    return ext.lstrip(".")


def _normalize_for_compare(path_obj: Path) -> Path:
    """在 Windows 下统一大小写与分隔符后返回 Path，防止路径前缀误判。"""
    return Path(os.path.normcase(str(path_obj)))


# ==================== 【块 3】专用收件目录路径严格安全校验 ====================
def validate_inbox_file_path(raw_input: str, inbox_dir: Path) -> Path:
    """
    严格校验用户提交的收件目录文件路径（支持相对路径或目录内绝对路径）。

    安全检查顺序：
        1. 拒绝空输入、NUL、控制字符与换行符；
        2. 拒绝 UNC 网络路径（\\\\... / //...）、Windows 扩展/设备路径（\\\\?\\ / \\\\.\\）与协议前缀；
        3. 拒绝 NTFS 备用数据流（盘符之后再次出现冒号）与盘符相对路径（C:a.xlsx）；
        4. 拒绝任何显式越界段（..）；
        5. 校验收件目录本身不为链接/重解析点，并要求候选路径严格落于收件目录内；
        6. 逐级组件执行 is_reparse_or_symlink 检查，拦截中间目录 Junction 或文件符号链接；
        7. resolve() 后再次通过 relative_to(inbox_root) 兜底校验越界；
        8. 校验目标存在且为普通文件、扩展名合法、大小处于 (0, 20 MB]。

    参数：
        raw_input: 前端列表选中或用户手动粘贴的路径文本。
        inbox_dir: 配置的专用收件目录。

    返回值：
        已通过全部安全校验的真实绝对文件路径。
    """
    if raw_input is None:
        raise ValueError("文件路径不能为空。")

    # 先拦截控制字符（含 NUL、回车、换行），再去除首尾空白
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_input):
        raise ValueError("出于安全保护，路径中禁止包含 NUL、换行或控制字符。")

    cleaned = raw_input.strip()
    # 兼容 Windows 资源管理器「复制文件地址」自带的一对双引号
    if len(cleaned) >= 2 and cleaned[0] == '"' and cleaned[-1] == '"':
        cleaned = cleaned[1:-1].strip()
    if not cleaned:
        raise ValueError("文件路径不能为空，请从列表选择或粘贴收件目录内的文件路径。")

    low = cleaned.lower()
    # 拒绝协议前缀（file:// / http:// / https:// 等）
    if low.startswith(_FORBIDDEN_PROTOCOLS):
        raise ValueError("出于安全保护，禁止通过 file:// 或网络协议路径读取模板。")

    # 拒绝 Windows 扩展路径（\\?\）与设备路径（\\.\）
    if cleaned.startswith(("\\\\?\\", "\\\\.\\")):
        raise ValueError("出于安全保护，禁止使用 Windows 扩展路径或设备路径。")

    # 拒绝 UNC 网络共享路径（\\server\share 或 //server/share）
    if cleaned.startswith(("\\\\", "//")):
        raise ValueError("出于安全保护，禁止读取 UNC 网络路径或共享路径。")

    # 拒绝盘符相对路径（如 C:secret.xlsx，缺少根斜杠语义危险）
    if _WIN_DRIVE_REL_RE.match(cleaned):
        raise ValueError("出于安全保护，拒绝非法的盘符相对路径。")

    # 拒绝 NTFS 备用数据流（ADS）及其他夹带冒号的伪路径
    colon_check_part = cleaned[2:] if _WIN_DRIVE_ABS_RE.match(cleaned) else cleaned
    if ":" in colon_check_part:
        raise ValueError("出于安全保护，禁止路径中包含冒号或 NTFS 备用数据流（ADS）。")

    # 统一按正/反斜杠拆分路径段，拦截任何显式 '..' 越界段
    raw_segments = re.split(r"[\\/]+", cleaned)
    if any(seg == ".." for seg in raw_segments):
        raise ValueError("出于安全保护，禁止使用包含「..」的越界路径。")

    # 获取专用收件目录绝对路径（保留未 resolve 视图用于逐级链接检测）
    inbox_abs = Path(os.path.abspath(str(inbox_dir)))
    if not inbox_abs.exists() or not inbox_abs.is_dir():
        raise ValueError("专用收件目录不存在，请先点击刷新或检查服务数据目录配置。")
    if is_reparse_or_symlink(inbox_abs):
        raise ValueError("出于安全保护，专用收件目录本身禁止为符号链接或目录联接。")
    inbox_root_real = inbox_abs.resolve()

    # 构造候选绝对路径（兼容收件目录内相对路径与完整绝对路径）
    is_abs_input = bool(_WIN_DRIVE_ABS_RE.match(cleaned)) or cleaned.startswith(("/", "\\"))
    if is_abs_input:
        cand_abs = Path(os.path.abspath(cleaned))
    else:
        cand_abs = Path(os.path.abspath(str(inbox_abs / cleaned)))

    # 在逐级检测前先用规范化字符串判定候选路径是否落于收件目录之下（防目录名前缀碰撞）
    try:
        rel_parts = _normalize_for_compare(cand_abs).relative_to(_normalize_for_compare(inbox_abs)).parts
    except ValueError:
        try:
            rel_parts = _normalize_for_compare(cand_abs).relative_to(_normalize_for_compare(inbox_root_real)).parts
            inbox_walk_base = inbox_root_real
        except ValueError as exc:
            raise ValueError("出于安全保护，仅允许读取专用收件目录内的文件，已拒绝越界路径。") from exc
    else:
        inbox_walk_base = inbox_abs

    if not rel_parts:
        raise ValueError("请指定收件目录内的具体 .xlsx 或 .docx 文件，而非目录本身。")

    # 逐级组件检查符号链接 / NTFS Junction / 重解析点（涵盖中间目录与目标文件自身）
    walk_cur = inbox_walk_base
    for part in rel_parts:
        walk_cur = walk_cur / part
        if is_reparse_or_symlink(walk_cur):
            raise ValueError("出于安全保护，禁止通过符号链接、目录联接或重解析点读取文件。")

    # resolve() 后再次执行根目录包含校验作为最终防线
    resolved = walk_cur.resolve()
    try:
        resolved.relative_to(inbox_root_real)
    except ValueError as exc:
        raise ValueError("出于安全保护，仅允许读取专用收件目录内的文件，已拒绝越界路径。") from exc

    if not resolved.exists():
        raise ValueError("在专用收件目录中未找到指定文件，请确认文件名或点击「刷新目录」后重试。")
    if not resolved.is_file():
        raise ValueError("指定路径不是普通文件（不支持直接选择目录）。")

    # 最终核验扩展名与文件体积边界
    _check_extension_and_size(resolved)
    return resolved


# ==================== 【块 4】专用收件目录只读列举 ====================
def list_inbox_files(
    inbox_dir: Path,
    existing_sha_map: dict[str, list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """
    只读扫描专用收件目录内的合法 .xlsx / .docx 待导入文件列表。

    参数：
        inbox_dir: 专用收件目录路径。
        existing_sha_map: 库中已有模板按 orig_file_sha256 分组的简要信息映射，用于标记重复内容。

    返回值：
        包含 inbox_dir、files、skipped_unsafe_count、max_size_mb 与 truncated 的字典。
    """
    sha_map = existing_sha_map or {}
    inbox_abs = Path(os.path.abspath(str(inbox_dir)))
    inbox_abs.mkdir(parents=True, exist_ok=True)

    # 若收件目录本身被替换为符号链接/Junction，直接拒绝遍历并返回安全计数
    if is_reparse_or_symlink(inbox_abs):
        return {
            "inbox_dir": str(inbox_abs),
            "files": [],
            "skipped_unsafe_count": 1,
            "max_size_mb": MAX_TEMPLATE_FILE_MB,
            "truncated": False,
        }

    inbox_root_real = inbox_abs.resolve()
    files: list[dict[str, Any]] = []
    skipped_unsafe_count = 0
    truncated = False

    # 使用显式栈 + os.scandir 遍历，确保在进入任意子目录前都先执行重解析点拦截
    stack: list[Path] = [inbox_root_real]
    while stack:
        cur_dir = stack.pop()
        try:
            with os.scandir(str(cur_dir)) as it:
                # 先按名称排序保证返回列表稳定可读
                entries = sorted(list(it), key=lambda e: e.name.lower())
        except OSError:
            continue

        for entry in entries:
            entry_path = Path(entry.path)
            # 严禁跟随任何符号链接、Junction 或重解析点
            if is_reparse_or_symlink(entry_path):
                skipped_unsafe_count += 1
                continue

            try:
                st = os.lstat(str(entry_path))
            except OSError:
                continue

            if stat.S_ISDIR(st.st_mode):
                # 仅压入安全真实子目录继续扫描
                stack.append(entry_path)
                continue

            if not stat.S_ISREG(st.st_mode):
                continue

            ext = entry_path.suffix.lower()
            if ext not in ALLOWED_INBOX_EXTENSIONS:
                # 非模板格式静默跳过，避免污染收件列表
                continue

            if st.st_size <= 0 or st.st_size > MAX_TEMPLATE_FILE_BYTES:
                # 空文件或超限文件跳过不读取内容
                continue

            if len(files) >= MAX_INBOX_LIST_COUNT:
                truncated = True
                break

            try:
                sha256_hex = _compute_file_sha256(entry_path)
            except OSError:
                continue

            rel_path = entry_path.relative_to(inbox_root_real).as_posix()
            mtime_iso = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            dup_list = sha_map.get(sha256_hex, [])
            files.append(
                {
                    "rel_path": rel_path,
                    "filename": entry_path.name,
                    "full_path": str(entry_path),
                    "file_type": ext.lstrip("."),
                    "size_bytes": int(st.st_size),
                    "modified_at": mtime_iso,
                    "sha256": sha256_hex,
                    "duplicate_templates": dup_list,
                }
            )
        if truncated:
            break

    # 按修改时间倒序排列，方便用户刚放入的模板立即出现在最前面
    files.sort(key=lambda item: (item["modified_at"], item["filename"]), reverse=True)
    return {
        "inbox_dir": str(inbox_root_real),
        "files": files,
        "skipped_unsafe_count": skipped_unsafe_count,
        "max_size_mb": MAX_TEMPLATE_FILE_MB,
        "truncated": truncated,
    }
