"""
FormAgent FastAPI 应用主模块与全量 REST API 路由。

模块定位：
    1. 提供统一单页三入口（模板中心 / 智能填表 / 台账查询与续记）的全部后端接口；
    2. 在应用生命周期启动阶段执行目录初始化、SQLite Schema 建表与未完成记录恢复
       （recover_incomplete_records）；
    3. 暴露 /api/integration/* 受控只读接口供 TestAgent 与未来总控调用；
    4. 托管 formagent/web/static/ 下的纯原生 HTML/CSS/JS 前端。

核心边界：
    - 严禁在 API 层泄漏 llm_api_key 明文。
    - 所有文件下载接口严格校验路径位于数据目录内，防止路径穿越。
    - 单页凭证超行抛出 CapacityExceededError 时返回 422，保留完整草稿不丢数据。

外部依赖：
    - contextlib / os / shutil / tempfile / pathlib / dataclasses（Python 标准库）
    - fastapi>=0.115.0 / pydantic>=2.7.0
    - formagent.*
"""

# ==================== 【块 1】标准库与 FastAPI 导入 ====================
from __future__ import annotations

import shutil  # 保存上传文件流至临时目录
import tempfile  # 创建安全临时上传文件
import threading  # 同幂等键进程内并发串行锁
import time  # 计算连通性探测耗时
from contextlib import asynccontextmanager  # FastAPI 生命周期管理
from dataclasses import replace  # 内存更新可选模型运行期配置
from pathlib import Path  # 安全路径处理
from typing import Any  # 通用类型标注
from urllib.parse import urlsplit  # 解析 Origin / Referer 执行同源校验

import httpx  # 执行短超时禁用重定向的连通性探测
from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile  # Web 框架与上传组件
from fastapi.responses import FileResponse, HTMLResponse  # 文件下载与首页响应
from fastapi.staticfiles import StaticFiles  # 静态资源挂载
from pydantic import BaseModel  # 运行期局部请求模型

from formagent.chat.service import ChatService  # V2 统一对话编排服务
from formagent.config import Settings, load_settings  # 配置加载
from formagent.config_store import (  # V2 模型配置持久化、双层端点绑定与 Windows 凭据管理器后端
    CredentialStore,
    CredentialStoreError,
    build_credential_target,
    create_default_credential_store,
    delete_llm_profile,
    endpoint_fingerprint,
    endpoint_identity,
    get_llm_profile_path,
    instance_target_prefix,
    is_truthy_env,
    is_valid_target_for_instance,
    load_llm_profile,
    read_bound_secret,
    restore_settings_on_startup,
    save_llm_profile,
    scrub_secret,
    validate_and_normalize_base_url,
    write_bound_secret,
)
from formagent.db.connection import DatabaseManager  # 数据库连接管理
from formagent.db.repository import FormRepository  # 核心仓储
from formagent.extraction.context_hook import NoopContextProvider  # 预留知识库只读钩子
from formagent.extraction.http_client import HttpClientPool  # 连接池
from formagent.extraction.llm_extractor import extract_with_llm  # 可选模型提取
from formagent.extraction.offline_extractor import extract_offline  # 离线提取
from formagent.integration.service import IntegrationService  # 受控只读集成门面
from formagent.legacy.importer import LegacyImporter  # 旧表续记引擎
from formagent.query.engine import QueryEngine  # 统一受限查询引擎
from formagent.schemas import (  # Pydantic 契约
    ChatDraftCommitRequest,
    ChatDraftSwitchTemplateRequest,
    ChatDraftUpdateRequest,
    ChatMessageRequest,
    ChatSessionCreateRequest,
    CommitRecordRequest,
    CommitRecordResponse,
    ExtractRequest,
    IntegrationDraftRequest,
    LegacyCommitRequest,
    QuerySpec,
    RecordDeleteRequest,
    RecordRestoreRequest,
    TemplateSpec,
    TemplateVersionSaveRequest,
)
from formagent.templates.exporter import (  # 连续台账与筛选导出
    export_continuous_ledger_xlsx,
    export_filtered_report_xlsx,
)
from formagent.templates.inbox import (  # 专用模板收件目录安全护栏与清单
    MAX_TEMPLATE_FILE_BYTES,
    MAX_TEMPLATE_FILE_MB,
    list_inbox_files,
    validate_inbox_file_path,
)
from formagent.templates.preview import (  # 模板真实版式预览与轻量缩略图缓存
    build_docx_layout_preview,
    build_xlsx_layout_preview,
    get_cached_template_preview,
)
from formagent.templates.renderer import (  # 保真回填与文件校验
    CapacityExceededError,
    MixedUnitFormulaError,
    check_mixed_unit_formula_risk,
    render_formal_record,
    render_preview_copy,
    verify_generated_file,
)
from formagent.templates.scanner import sanitize_filename, scan_template_file  # 模板扫描

# 前端静态目录绝对路径
_STATIC_DIR = Path(__file__).resolve().parent / "static"


# ==================== 【块 2】局部请求模型与安全路径校验辅助 ====================
class _PreviewRenderReq(BaseModel):
    """模板试填预览请求体。"""

    archived_path: str
    spec: TemplateSpec
    header: dict[str, Any] = {}
    items: list[dict[str, Any]] = []


class _ScanInboxReq(BaseModel):
    """从专用收件目录安全扫描模板请求体。"""

    path: str


class _RuntimeLlmConfigReq(BaseModel):
    """模型配置更新请求体（persist=False 仅驻留内存，persist=True 写入凭据管理器与非敏感 JSON）。"""

    llm_enabled: bool = False
    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_model: str = ""
    persist: bool = False


class _TestLlmConfigReq(BaseModel):
    """模型连通性测试请求体（仅发送极简 ping，零业务数据与密钥回显）。"""

    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_model: str = ""


def _validate_same_host_url(raw_origin_or_ref: str, host_header: str, label: str) -> None:
    """校验 Origin 或 Referer 精确匹配当前本机 Host（防跨站域名、跨端口与 null 伪造）。"""
    cleaned = (raw_origin_or_ref or "").strip()
    if not cleaned or cleaned.lower() == "null":
        raise HTTPException(status_code=403, detail=f"已拒绝可疑跨站请求（非法 {label} 头）。")
    parsed = urlsplit(cleaned)
    scheme = (parsed.scheme or "").lower()
    hostname = (parsed.hostname or "").lower()
    netloc = (parsed.netloc or "").lower()
    if scheme not in ("http", "https") or hostname not in ("127.0.0.1", "localhost"):
        raise HTTPException(status_code=403, detail=f"已拒绝跨站请求（{label} 非本机回环地址）。")
    if netloc != (host_header or "").strip().lower():
        raise HTTPException(status_code=403, detail=f"已拒绝跨站请求（{label} 与当前 Host 不一致）。")


def _assert_local_same_origin(request: Request) -> None:
    """
    敏感模型配置接口同源与防 CSRF 守卫。

    校验逻辑：
        1. 必须携带自定义请求头 X-FormAgent-Request: 1（阻止浏览器简单跨站请求）；
        2. 若存在 Sec-Fetch-Site，仅允许 same-origin 或 none；
        3. 若存在 Origin（或无 Origin 但有 Referer），必须为本机回环且 netloc 与 Host 精确一致。
    """
    if request.headers.get("x-formagent-request", "").strip() != "1":
        raise HTTPException(status_code=403, detail="已拒绝未经授权的跨站请求（缺少 X-FormAgent-Request 头）。")

    sec_fetch = request.headers.get("sec-fetch-site", "").strip().lower()
    if sec_fetch and sec_fetch not in ("same-origin", "none"):
        raise HTTPException(status_code=403, detail=f"已拒绝跨站请求（Sec-Fetch-Site={sec_fetch}）。")

    host_header = request.headers.get("host", "").strip()
    origin = request.headers.get("origin")
    if origin is not None:
        _validate_same_host_url(origin, host_header, "Origin")
        return

    referer = request.headers.get("referer")
    if referer is not None:
        _validate_same_host_url(referer, host_header, "Referer")


def _ensure_under_dir(target: Path, allowed_root: Path) -> Path:
    """
    校验目标文件位于允许的数据根目录之下，防止路径穿越下载敏感文件。

    参数：
        target: 待访问路径。
        allowed_root: 允许的根目录。

    返回值：
        解析后的安全绝对路径。
    """
    resolved_target = target.resolve()
    resolved_root = allowed_root.resolve()
    try:
        resolved_target.relative_to(resolved_root)
    except ValueError as exc:
        raise HTTPException(status_code=403, detail="禁止访问数据目录之外的文件路径。") from exc
    if not resolved_target.exists() or not resolved_target.is_file():
        raise HTTPException(status_code=404, detail="目标文件不存在或已被清理。")
    return resolved_target


# ==================== 【块 3】FastAPI 应用工厂与生命周期管理 ====================
def create_app(
    data_dir_override: str | Path | None = None,
    credential_store: CredentialStore | None = None,
) -> FastAPI:
    """
    创建并装配 FormAgent FastAPI 应用实例。

    参数：
        data_dir_override: 可选的数据目录覆盖路径（便于测试隔离）。
        credential_store: 可选凭据存储后端注入（测试可模拟非 Windows 或存储故障）。

    返回值：
        配置完成的 FastAPI 实例。
    """
    # 使用可变容器持有运行期状态，避免模块级全局变量污染
    state: dict[str, Any] = {}
    # 按 idempotency_key 粒度的并发锁表，防止同键并发请求互相覆写或触发 WinError 32
    idem_locks_guard = threading.Lock()
    idem_locks: dict[str, threading.Lock] = {}
    # 模型配置保存/清除/状态读取互斥锁，防止并发保存与清除交错导致端点与密钥错配
    llm_config_lock = threading.Lock()

    def _get_idem_lock(key: str) -> threading.Lock:
        """
        获取或创建指定幂等键对应的进程内互斥锁，保证同键提交严格串行化。

        参数：
            key: 客户端幂等提交标识。

        返回值：
            threading.Lock 实例。
        """
        with idem_locks_guard:
            lock = idem_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                idem_locks[key] = lock
            return lock

    init_settings = load_settings(data_dir_override=data_dir_override)
    cred_store: CredentialStore = (
        credential_store if credential_store is not None else create_default_credential_store()
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        """应用启动与关闭生命周期钩子：初始化库表、恢复持久化模型配置、执行恢复并清理连接池。"""
        init_settings.ensure_directories()
        # 按优先级恢复用户明确保存的模型配置（强制离线 > 持久化配置 > 环境变量/默认离线）
        settings, llm_meta = restore_settings_on_startup(init_settings, cred_store)
        db = DatabaseManager(settings.db_path)
        db.initialize()
        repo = FormRepository(db)
        recovery_summary = repo.recover_incomplete_records(settings.generated_dir, verify_generated_file)
        http_pool = HttpClientPool(timeout=settings.llm_timeout)
        query_engine = QueryEngine(repo)
        importer = LegacyImporter(repo, settings.imports_dir)
        integration = IntegrationService(settings, repo, query_engine, http_pool)
        context_provider = NoopContextProvider()
        chat_service = ChatService(
            settings=settings,
            repo=repo,
            query_engine=query_engine,
            integration=integration,
            http_pool=http_pool,
            commit_fn=_execute_entry_commit,
        )

        state.update(
            {
                "settings": settings,
                "cred_store": cred_store,
                "llm_meta": llm_meta,
                "db": db,
                "repo": repo,
                "http_pool": http_pool,
                "query_engine": query_engine,
                "importer": importer,
                "integration": integration,
                "context_provider": context_provider,
                "chat_service": chat_service,
                "recovery_summary": recovery_summary,
            }
        )
        try:
            yield
        finally:
            http_pool.close()

    app = FastAPI(title="FormAgent", version="0.1.0", lifespan=lifespan)

    if _STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")

    # ---------- 3.1 首页与运行状态接口 ----------
    @app.get("/", response_class=HTMLResponse)
    def index_page() -> HTMLResponse:
        """返回统一单页三入口 HTML 页面。"""
        index_file = _STATIC_DIR / "index.html"
        if not index_file.exists():
            return HTMLResponse("<h1>FormAgent</h1><p>静态前端资源未找到。</p>", status_code=404)
        # 首页响应显式禁用缓存，避免前端改版后浏览器继续读取旧版静态页面
        return HTMLResponse(
            index_file.read_text(encoding="utf-8"),
            headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
        )

    def _is_forced_offline() -> bool:
        """判定当前实例是否处于强制离线态（启动快照或进程环境任一为真均拦截启用与外发）。"""
        meta = state.get("llm_meta") or {}
        return bool(meta.get("llm_forced_offline") or is_truthy_env("FORMAGENT_FORCE_OFFLINE"))

    def _resolve_reusable_key_locked(norm_url: str, incoming_key: str) -> tuple[str, bool]:
        """
        在 llm_config_lock 保护下解析待使用的 API Key。

        安全约束：
            仅当新地址与密钥绑定的端点精确一致时才允许复用；
            从凭据管理器读取时二次校验目标名合法性与密文信封内 endpoint。
        """
        if incoming_key:
            return (incoming_key, False)
        cur: Settings = state["settings"]
        meta: dict[str, Any] = state["llm_meta"]
        target_id = endpoint_identity(norm_url)
        cur_id = endpoint_identity(cur.llm_base_url)
        saved_id = endpoint_identity(meta.get("saved_base_url") or "")

        # 仅在与当前内存密钥绑定的端点完全一致时复用内存密钥
        if cur.llm_api_key and target_id is not None and target_id == cur_id:
            return (cur.llm_api_key, False)

        # 若与已保存配置端点完全一致，校验四段式目标名与信封 endpoint 后按需读取
        if meta.get("llm_has_saved_key") and target_id is not None and target_id == saved_id:
            store: CredentialStore = state["cred_store"]
            saved_target = str(meta.get("credential_target") or "")
            if is_valid_target_for_instance(saved_target, cur.data_dir, base_url=norm_url):
                try:
                    saved_key = read_bound_secret(store, saved_target, norm_url)
                    if saved_key:
                        return (saved_key, False)
                except CredentialStoreError:
                    pass

        # 若存在历史地址但本次地址已变更且未填新密钥，明确标记为换地址拦截
        has_any_old_url = bool(cur_id or saved_id)
        if has_any_old_url and target_id is not None and target_id != cur_id and target_id != saved_id:
            return ("", True)
        return ("", False)

    def _build_status_locked() -> dict[str, Any]:
        """在 llm_config_lock 保护下构建不含任何密钥的非敏感运行状态快照。"""
        s: Settings = state["settings"]
        db: DatabaseManager = state["db"]
        store: CredentialStore = state["cred_store"]
        meta: dict[str, Any] = state["llm_meta"]
        forced_off = _is_forced_offline()
        llm_ready = bool(
            (not forced_off)
            and s.llm_enabled
            and s.llm_base_url
            and s.llm_api_key
            and s.llm_model
        )
        return {
            "mode": "llm" if llm_ready else "offline",
            "mode_label": f"兼容模型模式（{s.llm_model}）" if llm_ready else "离线规则演示模式 · 零外部发送",
            "llm_enabled": False if forced_off else s.llm_enabled,
            "llm_configured": llm_ready,
            "llm_forced_offline": forced_off,
            "llm_base_url": s.llm_base_url,
            "llm_model": s.llm_model,
            "llm_persisted": bool(meta.get("llm_persisted")),
            "llm_has_saved_key": bool(meta.get("llm_has_saved_key")),
            "llm_has_runtime_key": bool(s.llm_api_key),
            "llm_source": "forced_offline" if forced_off else str(meta.get("llm_source") or ("session" if llm_ready else "offline")),
            "credential_store_supported": bool(store.supported),
            "credential_store_name": store.backend_name,
            "llm_restore_warning": meta.get("llm_restore_warning"),
            "llm_saved_at": meta.get("llm_saved_at"),
            "timezone": s.timezone,
            "data_dir": str(s.data_dir),
            "cache_epoch": db.cache_epoch,
            "recovery_summary": state["recovery_summary"],
        }

    @app.get("/api/status")
    def get_status() -> dict[str, Any]:
        """返回当前运行模式、持久化非敏感状态与启动恢复统计（严禁返回密钥或密钥片段）。"""
        with llm_config_lock:
            return _build_status_locked()

    @app.post("/api/llm-config")
    def update_runtime_llm_config(req: _RuntimeLlmConfigReq, request: Request) -> dict[str, Any]:
        """
        更新模型配置（严格区分 persist=True 写时复制永久保存 与 persist=False 仅本次内存生效）。

        安全规则：
            1. 校验同源与 X-FormAgent-Request 请求头；
            2. 强制离线模式下严禁启用外部模型或执行持久化保存（HTTP 403）；
            3. 校验并规范化 Base URL；更换服务地址且未填写新密钥时拒绝沿用旧密钥；
            4. persist=True 采用写时复制：先写新随机槽位 new_target，再原子写 llm_profile.json；
               若写盘失败仅回滚 new_target，完整保留可用旧配置 A；成功后尽力清理旧槽位。
        """
        _assert_local_same_origin(request)
        raw_url = req.llm_base_url.strip()
        norm_url = ""
        if raw_url:
            try:
                norm_url = validate_and_normalize_base_url(raw_url)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        incoming_key = req.llm_api_key.strip()
        model_clean = req.llm_model.strip()

        with llm_config_lock:
            if _is_forced_offline() and (req.llm_enabled or req.persist):
                raise HTTPException(
                    status_code=403,
                    detail="当前服务处于强制离线模式（FORMAGENT_FORCE_OFFLINE），运行期禁止启用外部模型或保存启用配置；请解除强制离线后重启服务。",
                )

            cur: Settings = state["settings"]
            store: CredentialStore = state["cred_store"]
            meta: dict[str, Any] = state["llm_meta"]

            # 仅在非持久化且关闭开关且未填新密钥时，允许切换回纯离线并清空内存密钥
            if not req.persist and not req.llm_enabled and not incoming_key:
                updated = replace(
                    cur,
                    llm_enabled=False,
                    llm_base_url=norm_url,
                    llm_api_key="",
                    llm_model=model_clean,
                )
                state["settings"] = updated
                state["integration"].settings = updated
                state["chat_service"].settings = updated
                meta["llm_source"] = "forced_offline" if _is_forced_offline() else "offline"
                return _build_status_locked()

            # 解析密钥并严格阻断跨端点沿用旧密钥
            resolved_key, changed_without_key = _resolve_reusable_key_locked(norm_url, incoming_key)
            if changed_without_key:
                raise HTTPException(
                    status_code=400,
                    detail="检测到服务地址已更换，出于安全保护不会沿用旧地址密钥，请重新输入新地址对应的访问密钥。",
                )

            if req.llm_enabled:
                if not norm_url:
                    raise HTTPException(status_code=400, detail="启用兼容模型时必须填写服务地址（Base URL）。")
                if not model_clean:
                    raise HTTPException(status_code=400, detail="启用兼容模型时必须填写模型名称（Model）。")
                if not resolved_key:
                    raise HTTPException(status_code=400, detail="启用兼容模型时必须填写访问密钥（API Key）。")

            if req.persist:
                if not store.supported:
                    raise HTTPException(
                        status_code=400,
                        detail=f"{store.backend_name}，无法永久保存密钥，请改用「仅本次使用」。",
                    )
                if not norm_url or not model_clean:
                    raise HTTPException(status_code=400, detail="记住配置时需填写合法的服务地址与模型名称。")
                if not resolved_key:
                    raise HTTPException(status_code=400, detail="记住配置时必须提供访问密钥以加密保存至 Windows 凭据管理器。")

                # 写时复制：永远生成全新随机槽位 new_target，绝不原地覆写正在使用的旧槽位 old_target
                old_target = str(meta.get("credential_target") or "")
                ep_hash = endpoint_fingerprint(norm_url)
                new_target = build_credential_target(cur.data_dir, norm_url)

                # Step 1：先向新槽位写入带规范端点绑定的加密信封
                try:
                    write_bound_secret(store, new_target, norm_url, resolved_key)
                except CredentialStoreError as exc:
                    safe_msg = scrub_secret(str(exc), resolved_key, incoming_key)
                    raise HTTPException(status_code=500, detail=safe_msg) from exc

                # Step 2：原子写入 llm_profile.json；失败时仅清理新建孤儿 new_target，保留旧配置 A 完好可用
                try:
                    profile = save_llm_profile(
                        cur.data_dir,
                        enabled=bool(req.llm_enabled),
                        base_url=norm_url,
                        model=model_clean,
                        endpoint_fingerprint=ep_hash,
                        credential_target=new_target,
                    )
                except OSError as exc:
                    try:
                        store.delete(new_target)
                    except CredentialStoreError:
                        pass
                    safe_err = scrub_secret(str(exc), resolved_key, incoming_key)
                    raise HTTPException(
                        status_code=500,
                        detail=f"保存模型配置文件失败（{type(exc).__name__}：{safe_err[:120]}），原已保存配置未受影响。",
                    ) from exc

                # Step 3：提交新内存态并尽力清理不再使用的旧槽位（清理失败不回滚已成功的新配置）
                cleanup_warn: str | None = None
                if old_target and old_target != new_target and is_valid_target_for_instance(old_target, cur.data_dir):
                    try:
                        store.delete(old_target)
                    except CredentialStoreError:
                        cleanup_warn = "新配置已生效，但旧凭据槽位自动清理未成功，如需彻底清理可稍后执行「清除保存配置」。"

                updated = replace(
                    cur,
                    llm_enabled=bool(req.llm_enabled),
                    llm_base_url=norm_url,
                    llm_api_key=resolved_key,
                    llm_model=model_clean,
                )
                state["settings"] = updated
                state["integration"].settings = updated
                state["chat_service"].settings = updated
                meta.update(
                    {
                        "llm_persisted": True,
                        "llm_has_saved_key": True,
                        "llm_source": "persisted" if req.llm_enabled else "offline",
                        "llm_restore_warning": cleanup_warn,
                        "llm_saved_at": profile["updated_at"],
                        "saved_base_url": norm_url,
                        "saved_endpoint_fingerprint": ep_hash,
                        "credential_target": new_target,
                    }
                )
                return _build_status_locked()

            # persist=False：仅本次运行内存生效，绝不修改磁盘配置文件或凭据管理器
            updated = replace(
                cur,
                llm_enabled=bool(req.llm_enabled),
                llm_base_url=norm_url,
                llm_api_key=resolved_key,
                llm_model=model_clean,
            )
            state["settings"] = updated
            state["integration"].settings = updated
            state["chat_service"].settings = updated
            llm_ready = bool(updated.llm_enabled and updated.llm_base_url and updated.llm_api_key and updated.llm_model)
            meta["llm_source"] = "session" if llm_ready else "offline"
            return _build_status_locked()

    @app.post("/api/llm-config/test")
    def test_llm_config(req: _TestLlmConfigReq, request: Request) -> dict[str, Any]:
        """
        向目标兼容端点发送极简 ping 探测真实连通性与 OpenAI 协议兼容性。

        安全规则：
            - 强制离线模式下直接 HTTP 403 零外发；
            - 仅在 llm_config_lock 锁内提取只读密钥，锁外发网络请求避免阻塞并发接口；
            - 禁 3xx 重定向、校验 HTTP 2xx 确为合法 Chat Completions JSON 结构、错误体绝不透传上游原文。
        """
        _assert_local_same_origin(request)
        try:
            norm_url = validate_and_normalize_base_url(req.llm_base_url)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        model_clean = req.llm_model.strip()
        if not model_clean:
            raise HTTPException(status_code=400, detail="请先填写模型名称（Model）后再测试连接。")

        incoming_key = req.llm_api_key.strip()
        with llm_config_lock:
            if _is_forced_offline():
                raise HTTPException(
                    status_code=403,
                    detail="当前服务处于强制离线模式（FORMAGENT_FORCE_OFFLINE），禁止发起任何外部连通性测试请求。",
                )
            resolved_key, changed_without_key = _resolve_reusable_key_locked(norm_url, incoming_key)

        if changed_without_key:
            raise HTTPException(
                status_code=400,
                detail="服务地址与已保存地址不一致，出于安全保护不会沿用旧密钥，请重新输入密钥后再测试连接。",
            )
        if not resolved_key:
            raise HTTPException(status_code=400, detail="请先输入访问密钥（API Key）后再测试连接。")

        endpoint = f"{norm_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {resolved_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": model_clean,
            "messages": [{"role": "user", "content": "ping"}],
            "max_tokens": 1,
            "temperature": 0,
        }
        start_t = time.monotonic()
        try:
            with httpx.Client(
                timeout=httpx.Timeout(12.0),
                trust_env=False,
                follow_redirects=False,
            ) as client:
                resp = client.post(endpoint, headers=headers, json=payload)
            latency_ms = int((time.monotonic() - start_t) * 1000)

            if 300 <= resp.status_code < 400:
                return {
                    "ok": False,
                    "status_code": resp.status_code,
                    "latency_ms": latency_ms,
                    "message": f"上游地址返回重定向（HTTP {resp.status_code}），已拒绝跟随跳转以防密钥泄露，请直接填写最终端点地址。",
                }
            if 200 <= resp.status_code < 300:
                # 严禁仅凭 HTTP 200 判成功，必须核验为 OpenAI Chat Completions 兼容 JSON 结构
                try:
                    body = resp.json()
                except Exception:
                    return {
                        "ok": False,
                        "status_code": resp.status_code,
                        "latency_ms": latency_ms,
                        "message": "端点返回 HTTP 200 但响应不是合法 JSON（可能不是 OpenAI 兼容接口），请检查 Base URL。",
                    }
                choices = body.get("choices") if isinstance(body, dict) else None
                valid_proto = (
                    isinstance(choices, list)
                    and len(choices) > 0
                    and isinstance(choices[0], dict)
                    and any(k in choices[0] for k in ("message", "text", "delta"))
                )
                if not valid_proto:
                    return {
                        "ok": False,
                        "status_code": resp.status_code,
                        "latency_ms": latency_ms,
                        "message": "端点返回 HTTP 200 但响应结构不符合 OpenAI Chat Completions 兼容协议（缺少有效 choices），请检查接口路径。",
                    }
                return {
                    "ok": True,
                    "status_code": resp.status_code,
                    "latency_ms": latency_ms,
                    "message": f"连接成功且协议兼容（HTTP {resp.status_code}，耗时 {latency_ms} ms）。",
                }
            if resp.status_code in (401, 403):
                return {
                    "ok": False,
                    "status_code": resp.status_code,
                    "latency_ms": latency_ms,
                    "message": f"鉴权失败（HTTP {resp.status_code}），请核对访问密钥是否有效或是否有权访问该模型。",
                }
            if resp.status_code == 404:
                return {
                    "ok": False,
                    "status_code": resp.status_code,
                    "latency_ms": latency_ms,
                    "message": "端点路径不存在（HTTP 404），请确认 Base URL 是否包含 /v1。",
                }
            # 绝不直接回显上游 5xx/4xx 原始 body，防止上游异常把请求头密钥回显出来
            return {
                "ok": False,
                "status_code": resp.status_code,
                "latency_ms": latency_ms,
                "message": f"上游返回异常状态（HTTP {resp.status_code}），请检查服务地址与模型名称。",
            }
        except httpx.TimeoutException:
            latency_ms = int((time.monotonic() - start_t) * 1000)
            return {
                "ok": False,
                "status_code": None,
                "latency_ms": latency_ms,
                "message": f"连接超时（已等待 {latency_ms} ms），请检查网络或服务地址。",
            }
        except Exception as exc:
            latency_ms = int((time.monotonic() - start_t) * 1000)
            safe_detail = scrub_secret(str(exc), resolved_key, incoming_key)
            return {
                "ok": False,
                "status_code": None,
                "latency_ms": latency_ms,
                "message": f"连接失败：{type(exc).__name__}（{safe_detail[:120]}）",
            }

    @app.post("/api/llm-config/clear")
    def clear_llm_config(request: Request) -> dict[str, Any]:
        """
        彻底清除已保存凭据、llm_profile.json 与内存密钥（内存优先清零，部分失败精准汇报）。
        """
        _assert_local_same_origin(request)
        with llm_config_lock:
            cur: Settings = state["settings"]
            store: CredentialStore = state["cred_store"]
            meta: dict[str, Any] = state["llm_meta"]
            old_key = cur.llm_api_key
            old_target = str(meta.get("credential_target") or "")

            # 第一步无条件先清空内存密钥并退回离线，确保即使外部删除失败也不会继续持有或外发旧密钥
            updated = replace(
                cur,
                llm_enabled=False,
                llm_base_url="",
                llm_api_key="",
                llm_model="",
            )
            state["settings"] = updated
            state["integration"].settings = updated
            state["chat_service"].settings = updated

            cred_errs: list[str] = []
            enum_err: str | None = None
            file_err: str | None = None
            cred_deleted_count = 0
            file_deleted = False

            # 收集本实例全部合法待删目标（兼容强制离线态 meta 为空 & 历史旧槽位残留）
            targets_to_delete: set[str] = set()
            if old_target and is_valid_target_for_instance(old_target, cur.data_dir):
                targets_to_delete.add(old_target)

            disk_profile, _ = load_llm_profile(cur.data_dir)
            if disk_profile is not None:
                disk_tgt = str(disk_profile.get("credential_target") or "").strip()
                if disk_tgt and is_valid_target_for_instance(disk_tgt, cur.data_dir, base_url=disk_profile["base_url"]):
                    targets_to_delete.add(disk_tgt)

            try:
                prefix_pat = f"{instance_target_prefix(cur.data_dir)}*"
                for found_tgt in store.enumerate_targets(prefix_pat):
                    if is_valid_target_for_instance(found_tgt, cur.data_dir):
                        targets_to_delete.add(found_tgt)
            except CredentialStoreError as exc:
                enum_err = scrub_secret(str(exc), old_key)

            failed_targets: list[str] = []
            for tgt in sorted(targets_to_delete):
                try:
                    if store.delete(tgt):
                        cred_deleted_count += 1
                except CredentialStoreError as exc:
                    failed_targets.append(tgt)
                    cred_errs.append(scrub_secret(str(exc), old_key))

            try:
                file_deleted = delete_llm_profile(cur.data_dir)
            except OSError as exc:
                file_err = scrub_secret(f"{type(exc).__name__}：{str(exc)[:100]}", old_key)

            profile_still_exists = get_llm_profile_path(cur.data_dir).exists()
            has_cred_left = bool(failed_targets or enum_err)
            meta.update(
                {
                    "llm_persisted": profile_still_exists,
                    "llm_has_saved_key": has_cred_left,
                    "llm_source": "forced_offline" if _is_forced_offline() else "offline",
                    "llm_saved_at": meta.get("llm_saved_at") if profile_still_exists else None,
                    "saved_base_url": meta.get("saved_base_url") if profile_still_exists else "",
                    "saved_endpoint_fingerprint": meta.get("saved_endpoint_fingerprint") if profile_still_exists else "",
                    "credential_target": failed_targets[0] if failed_targets else "",
                }
            )

            if enum_err or cred_errs or file_err:
                done_parts = ["内存密钥已清空并切回离线"]
                if not cred_errs and not enum_err:
                    done_parts.append(f"已删除 {cred_deleted_count} 个凭据条目" if cred_deleted_count else "无待删凭据条目")
                elif cred_deleted_count:
                    done_parts.append(f"已删除 {cred_deleted_count} 个凭据条目")
                if not file_err:
                    done_parts.append("已删除配置文件" if file_deleted else "无待删配置文件")
                fail_parts = []
                if enum_err:
                    fail_parts.append(f"枚举本实例凭据失败（{enum_err}）")
                if cred_errs:
                    fail_parts.append(f"删除 Windows 凭据失败（{'；'.join(cred_errs)}）")
                if file_err:
                    fail_parts.append(f"删除配置文件失败（{file_err}）")
                msg = f"清除未完全成功：{'、'.join(done_parts)}；失败项：{'；'.join(fail_parts)}。"
                meta["llm_restore_warning"] = msg
                raise HTTPException(status_code=500, detail=msg)

            meta["llm_restore_warning"] = None
            return {
                "cleared": True,
                "partial_failure": False,
                "deleted_targets_count": cred_deleted_count,
                **_build_status_locked(),
            }

    # ---------- 3.2 模板中心接口 ----------
    def _enrich_scan_response(
        scan_res: Any,
        repo: FormRepository,
        source_label: str,
        source_path_display: str | None = None,
    ) -> dict[str, Any]:
        """为上传或收件目录扫描结果统一叠加完整版式预览、重名/同内容查重与来源标识。"""
        payload = scan_res.model_dump()
        archived_fp = Path(scan_res.archived_path)
        try:
            layout_preview = (
                build_xlsx_layout_preview(archived_fp, scan_res.suggested_spec)
                if scan_res.file_type == "xlsx"
                else build_docx_layout_preview(archived_fp, scan_res.suggested_spec)
            )
        except Exception as exc:
            layout_preview = {
                "file_type": scan_res.file_type,
                "fallback": True,
                "warning": f"版式预览生成失败（{type(exc).__name__}），可继续查看字段结构。",
            }
        dup_matches = repo.find_duplicate_templates(orig_file_sha256=scan_res.orig_file_sha256)
        payload["layout_preview"] = layout_preview
        payload["duplicate_matches"] = dup_matches
        payload["source_label"] = source_label
        if source_path_display:
            payload["inbox_source_path"] = source_path_display
        return payload

    @app.get("/api/templates")
    def api_list_templates() -> dict[str, Any]:
        """列出所有启用的模板及当前版本，增量附带版式缩略图、版本数与字段统计。"""
        repo: FormRepository = state["repo"]
        items = repo.list_templates(include_inactive=False)
        enriched: list[dict[str, Any]] = []
        for tpl in items:
            raw_spec = tpl.get("spec")
            spec_obj = TemplateSpec.model_validate(raw_spec) if raw_spec else None
            preview, file_readable, warn = get_cached_template_preview(
                tpl.get("orig_file_path"),
                str(tpl.get("file_type") or "xlsx"),
                tpl.get("orig_file_sha256"),
                spec_obj,
            )
            versions = repo.list_template_versions(tpl["template_id"])
            hdr_cnt = len(spec_obj.header_fields) if spec_obj else 0
            det_cnt = len(spec_obj.detail_table.columns) if (spec_obj and spec_obj.detail_table.enabled) else 0
            enriched.append(
                {
                    **tpl,
                    "thumbnail": preview.get("thumbnail"),
                    "version_count": len(versions) or (1 if tpl.get("version_no") else 0),
                    "header_count": hdr_cnt,
                    "detail_count": det_cnt,
                    "file_readable": file_readable,
                    "preview_warning": warn,
                }
            )
        return {"templates": enriched}

    @app.get("/api/templates/inbox")
    def api_list_template_inbox() -> dict[str, Any]:
        """只读列举专用收件目录内的合法待导入模板文件（主动跳过链接与重解析点）。"""
        s: Settings = state["settings"]
        repo: FormRepository = state["repo"]
        s.template_inbox_dir.mkdir(parents=True, exist_ok=True)
        sha_map = repo.get_template_sha_map()
        return list_inbox_files(s.template_inbox_dir, existing_sha_map=sha_map)

    @app.post("/api/templates/scan-inbox")
    def api_scan_template_from_inbox(req: _ScanInboxReq, request: Request) -> dict[str, Any]:
        """
        从专用收件目录安全读取并只读封存模板副本后返回扫描与版式预览结果。

        安全保证：
            - 受 _assert_local_same_origin(request) 保护，防跨站触发本机扫描；
            - validate_inbox_file_path 严格拒绝越界、UNC、设备路径、ADS 与符号链接/Junction；
            - 绝不修改或删除收件目录原件，绝不自动入库保存。
        """
        _assert_local_same_origin(request)
        s: Settings = state["settings"]
        repo: FormRepository = state["repo"]
        try:
            safe_path = validate_inbox_file_path(req.path, s.template_inbox_dir)
            scan_res = scan_template_file(safe_path, safe_path.name, s.templates_dir)
            return _enrich_scan_response(scan_res, repo, source_label="inbox", source_path_display=str(safe_path))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"模板解析失败（可能文件已损坏）：{type(exc).__name__}") from exc

    @app.get("/api/templates/{template_id}/preview")
    def api_preview_saved_template(
        template_id: str,
        version_id: str | None = Query(default=None),
    ) -> dict[str, Any]:
        """获取已保存模板（或指定历史不可变版本）的完整真实版式预览与版本历史。"""
        repo: FormRepository = state["repo"]
        tpl_info = repo.get_template_version(template_id, version_id)
        if not tpl_info:
            raise HTTPException(status_code=404, detail="未找到指定模板或版本。")
        spec_obj: TemplateSpec = tpl_info["spec"]
        layout_preview, file_readable, warn = get_cached_template_preview(
            tpl_info.get("orig_file_path"),
            str(tpl_info.get("file_type") or "xlsx"),
            tpl_info.get("orig_file_sha256"),
            spec_obj,
        )
        versions = repo.list_template_versions(template_id)
        return {
            "template_id": tpl_info["template_id"],
            "name": tpl_info["name"],
            "aliases": tpl_info["aliases"],
            "file_type": tpl_info["file_type"],
            "ledger_mode": tpl_info["ledger_mode"],
            "description": tpl_info["description"],
            "version_id": tpl_info["version_id"],
            "version_no": tpl_info["version_no"],
            "orig_file_sha256": tpl_info["orig_file_sha256"],
            "schema_compatibility_key": tpl_info["schema_compatibility_key"],
            "created_at": tpl_info["created_at"],
            "spec": spec_obj.model_dump(),
            "layout_preview": layout_preview,
            "versions": versions,
            "file_readable": file_readable,
            "warning": warn,
        }

    @app.post("/api/templates/scan")
    def api_scan_template(file: UploadFile = File(...)) -> dict[str, Any]:
        """上传 .xlsx/.docx 模板（限制 20 MB），只读封存并返回结构扫描、版式预览与重复提示。"""
        s: Settings = state["settings"]
        repo: FormRepository = state["repo"]
        orig_name = file.filename or "template.xlsx"
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(delete=False, suffix=Path(orig_name).suffix) as tmp:
                tmp_path = Path(tmp.name)
                total = 0
                # 分块流式写入并实时校验体积上限，避免超大上传撑爆内存或磁盘
                while True:
                    chunk = file.file.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_TEMPLATE_FILE_BYTES:
                        raise ValueError(
                            f"上传文件超过 {MAX_TEMPLATE_FILE_MB} MB 体积上限，已拒绝接收。"
                        )
                    tmp.write(chunk)
            if total <= 0:
                raise ValueError("上传的模板文件为空（0 字节）。")
            scan_res = scan_template_file(tmp_path, orig_name, s.templates_dir)
            return _enrich_scan_response(scan_res, repo, source_label="upload")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"模板解析失败（可能文件已损坏）：{type(exc).__name__}") from exc
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)

    @app.post("/api/templates/preview-render")
    def api_preview_render(req: _PreviewRenderReq) -> dict[str, Any]:
        """按当前绑定配置试填样例，生成试填副本供核对下载。"""
        s: Settings = state["settings"]
        orig_path = _ensure_under_dir(Path(req.archived_path), s.templates_dir)
        try:
            out_path = render_preview_copy(orig_path, s.preview_dir, req.spec, req.header, req.items)
        except (CapacityExceededError, MixedUnitFormulaError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"试填失败：{exc}") from exc
        return {"preview_filename": out_path.name, "download_url": f"/api/templates/preview-file/{out_path.name}"}

    @app.get("/api/templates/preview-file/{filename}")
    def api_download_preview_file(filename: str) -> FileResponse:
        """下载模板试填预览副本（显式 attachment 触发原生下载）。"""
        s: Settings = state["settings"]
        safe = sanitize_filename(filename)
        file_path = _ensure_under_dir(s.preview_dir / safe, s.preview_dir)
        return FileResponse(path=str(file_path), filename=file_path.name, content_disposition_type="attachment")

    @app.post("/api/templates/save")
    def api_save_template(
        req: TemplateVersionSaveRequest,
        template_id: str | None = Query(default=None),
    ) -> dict[str, Any]:
        """保存模板不可变新版本。"""
        s: Settings = state["settings"]
        repo: FormRepository = state["repo"]
        _ensure_under_dir(Path(req.archived_path), s.templates_dir)
        try:
            res = repo.save_template_version(
                name=req.name,
                aliases=req.aliases,
                description=req.description,
                orig_file_path=req.archived_path,
                orig_file_sha256=req.orig_file_sha256,
                spec=req.spec,
                template_id=template_id,
            )
            return res
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # ---------- 3.3 智能填表与两阶段入库接口 ----------
    @app.post("/api/entry/extract")
    def api_extract_entry(req: ExtractRequest) -> dict[str, Any]:
        """自然语言提取与多轮补全（严格遵守手改锁与零外传默认策略）。"""
        s: Settings = state["settings"]
        repo: FormRepository = state["repo"]
        tpl_info = repo.get_template_version(req.template_id, req.version_id)
        if not tpl_info:
            raise HTTPException(status_code=404, detail="未找到指定模板或版本。")

        spec: TemplateSpec = tpl_info["spec"]
        vid: str = tpl_info["version_id"]
        # 调用预留只读知识库钩子（首版为空实现，有返回提示时拼入 notices）
        ref_hints = state["context_provider"].lookup_hints(spec, req.user_text)

        if req.mode == "llm":
            res = extract_with_llm(
                settings=s,
                http_pool=state["http_pool"],
                template_id=req.template_id,
                version_id=vid,
                spec=spec,
                user_text=req.user_text,
                current_draft=req.current_draft,
            )
        else:
            res = extract_offline(
                template_id=req.template_id,
                version_id=vid,
                spec=spec,
                user_text=req.user_text,
                current_draft=req.current_draft,
                timezone_name=s.timezone,
            )
        # 将非空知识库参考提示追加到返回 notices，避免静默丢弃
        for h in ref_hints or []:
            txt = h.get("excerpt") or h.get("title") or str(h)
            if txt:
                res.notices.append(f"参考提示：{txt}")
        return res.model_dump()

    def _execute_entry_commit(req: CommitRecordRequest) -> CommitRecordResponse:
        """两阶段防撕裂正式确认入库共用核心（旧表单页与 V2 对话草稿卡统一复用）。"""
        s: Settings = state["settings"]
        repo: FormRepository = state["repo"]
        tpl_info = repo.get_template_version(req.draft.template_id, req.draft.version_id)
        if not tpl_info:
            raise HTTPException(status_code=404, detail="未找到草稿关联的模板版本。")
        spec: TemplateSpec = tpl_info["spec"]
        orig_template_path = _ensure_under_dir(Path(tpl_info["orig_file_path"]), s.templates_dir)

        # 必填字段提交前校验（不通过返回 422，保留完整草稿供用户补齐）
        missing_errors: list[str] = []
        for hf in spec.header_fields:
            raw_v = req.draft.header.get(hf.field_key)
            s_v = "" if raw_v is None else str(raw_v).strip()
            if s_v.startswith("MISSING_YEAR:"):
                missing_errors.append(f"表头「{hf.label}」日期缺少具体年份，请先补充完整日期")
            elif hf.required and not s_v:
                missing_errors.append(f"必填表头「{hf.label}」不能为空")
        if spec.detail_table.enabled:
            req_cols = [c for c in spec.detail_table.columns if c.required and not c.is_formula_col]
            for r_idx, row_item in enumerate(req.draft.items, start=1):
                for rc in req_cols:
                    rv = row_item.get(rc.field_key)
                    if rv is None or str(rv).strip() == "":
                        missing_errors.append(f"第 {r_idx} 行必填列「{rc.label}」不能为空")
        if missing_errors:
            raise HTTPException(status_code=422, detail="；".join(missing_errors))

        # 单页凭证容量前置校验：超出上限时阻止建单并保留草稿
        if spec.ledger_mode == "voucher" and spec.detail_table.max_rows is not None:
            if len(req.draft.items) > spec.detail_table.max_rows:
                raise HTTPException(
                    status_code=422,
                    detail=str(CapacityExceededError(len(req.draft.items), spec.detail_table.max_rows)),
                )

        # 通用混合单位误加公式前置拦截：必须在 Step 1 入库之前完成，确保数据库与文件零新增
        try:
            check_mixed_unit_formula_risk(orig_template_path, spec, req.draft.items)
        except MixedUnitFormulaError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        # 同一幂等键在进程内严格串行执行 Step 1-3，杜绝并发 3 次同键竞争出表或覆写状态
        with _get_idem_lock(req.idempotency_key):
            # Step 1: 写入 pending_render 或直接重放已 committed 幂等结果
            prep = repo.prepare_pending_record(
                idempotency_key=req.idempotency_key,
                draft=req.draft,
                spec=spec,
                source_type=req.source_type,
                extractor_mode=req.extractor_mode,
            )
            if prep["action"] == "replay":
                if prep.get("is_deleted"):
                    return CommitRecordResponse(
                        record_id=prep["record_id"],
                        seq_no=prep["seq_no"],
                        status="committed",
                        replayed=True,
                        generated_file_path=prep["generated_file_path"],
                        computed_total_amount=prep["computed_total_amount"],
                        missing_price_count=prep["missing_price_count"],
                        message=f"检测到重复提交（原单 #{prep['seq_no']} 已在台账中删除并保留编号与原件），未新增重复记录；如需恢复请前往台账「已删除」列表。",
                    )
                return CommitRecordResponse(
                    record_id=prep["record_id"],
                    seq_no=prep["seq_no"],
                    status="committed",
                    replayed=True,
                    generated_file_path=prep["generated_file_path"],
                    computed_total_amount=prep["computed_total_amount"],
                    missing_price_count=prep["missing_price_count"],
                    message="检测到重复提交（幂等命中），已直接返回原单据记录。",
                )

            rec_id = prep["record_id"]
            # Step 2: 事务外渲染临时副本并回读校验，通过后原子替换落盘
            try:
                out_path = render_formal_record(
                    orig_template_path=orig_template_path,
                    generated_dir=s.generated_dir,
                    record_id=rec_id,
                    spec=spec,
                    header=req.draft.header,
                    items=req.draft.items,
                )
            except (CapacityExceededError, MixedUnitFormulaError) as exc:
                repo.mark_record_failed(rec_id, str(exc))
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            except Exception as exc:
                repo.mark_record_failed(rec_id, str(exc))
                raise HTTPException(status_code=500, detail=f"出表失败（草稿已保留可重试）：{exc}") from exc

            # Step 3: 推进状态为 committed 并刷新读缓存版本号
            repo.finalize_committed_record(rec_id, str(out_path))
            return CommitRecordResponse(
                record_id=rec_id,
                seq_no=prep["seq_no"],
                status="committed",
                replayed=False,
                generated_file_path=str(out_path),
                computed_total_amount=prep["computed_total_amount"],
                missing_price_count=prep["missing_price_count"],
                message="已正式确认入库并生成原格式文件。",
            )

    @app.post("/api/entry/commit", response_model=CommitRecordResponse)
    def api_commit_entry(req: CommitRecordRequest) -> CommitRecordResponse:
        """两阶段防撕裂正式确认入库与原格式出表（幂等键防连点重复）。"""
        return _execute_entry_commit(req)

    # ---------- 3.4 台账查询、原单追溯与三种导出接口 ----------
    @app.post("/api/query")
    def api_query_ledger(req: QuerySpec) -> dict[str, Any]:
        """统一受限台账查询入口（网页筛选与导出共用）。"""
        qe: QueryEngine = state["query_engine"]
        try:
            return qe.execute(req)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/records/{record_id}")
    def api_get_record_detail(record_id: str) -> dict[str, Any]:
        """获取单笔单据完整主单、明细与修订历史。"""
        repo: FormRepository = state["repo"]
        detail = repo.get_record_detail(record_id)
        if not detail:
            raise HTTPException(status_code=404, detail="未找到指定单据记录。")
        return detail

    @app.get("/api/records/{record_id}/download")
    def api_download_record_file(record_id: str) -> FileResponse:
        """导出 1：下载单笔原格式生成文件或历史导入原件副本（仅允许已确认记录）。"""
        s: Settings = state["settings"]
        repo: FormRepository = state["repo"]
        detail = repo.get_record_detail(record_id)
        if not detail:
            raise HTTPException(status_code=404, detail="未找到指定单据记录。")
        if detail.get("status") != "committed":
            raise HTTPException(status_code=409, detail=f"单据当前状态为 {detail.get('status')}，未确认完成前禁止下载。")
        if not detail.get("generated_file_path"):
            raise HTTPException(status_code=404, detail="该单据暂无关联的可下载文件。")
        file_path = _ensure_under_dir(Path(detail["generated_file_path"]), s.data_dir)
        headers = {"X-FormAgent-Record-Status": "deleted"} if detail.get("is_deleted") else None
        return FileResponse(path=str(file_path), filename=file_path.name, content_disposition_type="attachment", headers=headers)

    @app.post("/api/records/{record_id}/delete")
    def api_delete_record(record_id: str, req: RecordDeleteRequest) -> dict[str, Any]:
        """单笔整单可恢复删除（保留原件、审计与编号；重复调用安全幂等）。"""
        repo: FormRepository = state["repo"]
        try:
            return repo.soft_delete_record(record_id, reason=req.reason)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/records/{record_id}/restore")
    def api_restore_record(record_id: str, req: RecordRestoreRequest) -> dict[str, Any]:
        """恢复已软删除的单据，恢复后立即准确计入一次查询、统计与导出。"""
        repo: FormRepository = state["repo"]
        try:
            return repo.restore_record(record_id, reason=req.reason)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/records-deleted")
    def api_list_deleted_records(template_id: str | None = Query(default=None)) -> dict[str, Any]:
        """列出已软删除（回收站）台账单据清单，可选按模板筛选。"""
        repo: FormRepository = state["repo"]
        return {"records": repo.list_deleted_records(template_id=template_id)}

    @app.get("/api/exports/continuous/{template_id}")
    def api_export_continuous(template_id: str) -> FileResponse:
        """导出 2：生成并下载标准连续台账全量新副本 (.xlsx)。"""
        s: Settings = state["settings"]
        repo: FormRepository = state["repo"]
        tpl_info = repo.get_template_version(template_id)
        if not tpl_info:
            raise HTTPException(status_code=404, detail="未找到指定模板。")
        # 拉取该模板全部 committed 记录用于连续台账全量导出（不截断分页）
        qe: QueryEngine = state["query_engine"]
        q_res = qe.execute(QuerySpec(template_id=template_id, view_mode="records"), paginate=False)
        full_details = []
        for r in q_res["matched_records"]:
            d = repo.get_record_detail(r["record_id"])
            if d:
                full_details.append(d)
        out_path = export_continuous_ledger_xlsx(
            exports_dir=s.continuous_exports_dir,
            template_name=tpl_info["name"],
            spec=tpl_info["spec"],
            full_records=full_details,
        )
        return FileResponse(path=str(out_path), filename=out_path.name, content_disposition_type="attachment")

    @app.post("/api/exports/filtered")
    def api_export_filtered(req: QuerySpec) -> FileResponse:
        """导出 3：生成并下载筛选结果双 Sheet 报表 (.xlsx)。"""
        s: Settings = state["settings"]
        repo: FormRepository = state["repo"]
        qe: QueryEngine = state["query_engine"]
        tpl_info = repo.get_template_version(req.template_id, req.version_id)
        if not tpl_info:
            raise HTTPException(status_code=404, detail="未找到指定模板。")
        # 导出时关闭分页，保证完整导出所有命中记录与明细
        q_res = qe.execute(req, paginate=False)
        out_path = export_filtered_report_xlsx(
            exports_dir=s.filtered_exports_dir,
            template_name=tpl_info["name"],
            spec=tpl_info["spec"],
            query_result=q_res,
        )
        return FileResponse(path=str(out_path), filename=out_path.name, content_disposition_type="attachment")

    # ---------- 3.5 旧 Excel 续记接口 ----------
    @app.post("/api/legacy/preview")
    def api_legacy_preview(
        template_id: str = Form(...),
        source_key: str = Form(...),
        sheet_name: str | None = Form(default=None),
        file: UploadFile = File(...),
    ) -> dict[str, Any]:
        """上传旧 Excel 原件并执行只读封存、合计行/前导零识别与重传冲突比对。"""
        importer: LegacyImporter = state["importer"]
        orig_name = file.filename or "legacy.xlsx"
        with tempfile.NamedTemporaryFile(delete=False, suffix=Path(orig_name).suffix) as tmp:
            shutil.copyfileobj(file.file, tmp)
            tmp_path = Path(tmp.name)
        try:
            return importer.upload_and_preview(tmp_path, orig_name, template_id, source_key, sheet_name)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            tmp_path.unlink(missing_ok=True)

    @app.post("/api/legacy/commit")
    def api_legacy_commit(req: LegacyCommitRequest) -> dict[str, Any]:
        """确认旧 Excel 新增行与冲突裁决并入库。"""
        s: Settings = state["settings"]
        importer: LegacyImporter = state["importer"]
        _ensure_under_dir(Path(req.archive_path), s.imports_dir)
        try:
            return importer.commit_legacy_import(req)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/legacy/batches")
    def api_legacy_batches(template_id: str | None = Query(default=None)) -> dict[str, Any]:
        """列出旧 Excel 历史导入批次。"""
        repo: FormRepository = state["repo"]
        return {"batches": repo.list_import_batches(template_id=template_id)}

    @app.get("/api/legacy/sources")
    def api_legacy_sources(template_id: str | None = Query(default=None)) -> dict[str, Any]:
        """列出已托管来源工作表。"""
        repo: FormRepository = state["repo"]
        return {"sources": repo.list_managed_sources(template_id=template_id)}

    # ---------- 3.6 TestAgent / 总控受控只读集成接口 ----------
    @app.get("/api/integration/ledgers")
    def api_integration_ledgers() -> dict[str, Any]:
        """返回启用台账元信息与字段语义（零真实样本泄露）。"""
        svc: IntegrationService = state["integration"]
        return {"ledgers": svc.list_ledgers()}

    @app.post("/api/integration/query")
    def api_integration_query(req: QuerySpec) -> dict[str, Any]:
        """受控只读查账接口（只查 committed 记录）。"""
        svc: IntegrationService = state["integration"]
        try:
            return svc.query_ledger(req)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/integration/managed-sources")
    def api_integration_managed_sources() -> dict[str, Any]:
        """返回精确到 (source_key, sheet_name) 的已托管来源与双哈希。"""
        svc: IntegrationService = state["integration"]
        return {"managed_sources": svc.list_managed_sources()}

    @app.post("/api/integration/drafts")
    def api_integration_create_draft(req: IntegrationDraftRequest) -> dict[str, Any]:
        """仅生成待人工确认草稿与网页跳转地址，严禁绕过人工确认直接入账。"""
        svc: IntegrationService = state["integration"]
        try:
            return svc.create_draft_handoff(req)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # ---------- 3.7 V2 统一对话工作台接口 ----------
    @app.get("/api/chat/sessions")
    def api_list_chat_sessions() -> dict[str, Any]:
        """列出全部持久化对话会话摘要。"""
        repo: FormRepository = state["repo"]
        return {"sessions": repo.list_chat_sessions()}

    @app.post("/api/chat/sessions")
    def api_create_chat_session(req: ChatSessionCreateRequest) -> dict[str, Any]:
        """创建新的持久化对话会话。"""
        repo: FormRepository = state["repo"]
        return {"session": repo.create_chat_session(title=req.title)}

    @app.get("/api/chat/sessions/{session_id}")
    def api_get_chat_session(session_id: str) -> dict[str, Any]:
        """获取指定会话完整消息列表与活跃草稿状态。"""
        chat_svc: ChatService = state["chat_service"]
        try:
            return chat_svc.get_session_detail(session_id)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.delete("/api/chat/sessions/{session_id}")
    def api_delete_chat_session(session_id: str) -> dict[str, Any]:
        """删除对话会话及级联消息（绝不触碰任何已入账台账与文件）。"""
        repo: FormRepository = state["repo"]
        ok = repo.delete_chat_session(session_id)
        if not ok:
            raise HTTPException(status_code=404, detail="未找到指定对话会话。")
        return {"deleted": True, "ledger_untouched": True}

    @app.post("/api/chat/sessions/{session_id}/message")
    def api_send_chat_message(session_id: str, req: ChatMessageRequest) -> dict[str, Any]:
        """向会话发送自然语言消息或响应澄清卡片。"""
        chat_svc: ChatService = state["chat_service"]
        try:
            return chat_svc.handle_message(
                session_id,
                text=req.text,
                selected_template_id=req.selected_template_id,
                clarify_action=req.clarify_action,
                clarify_payload=req.clarify_payload,
                requested_mode=req.mode,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.put("/api/chat/sessions/{session_id}/draft")
    def api_update_chat_draft(session_id: str, req: ChatDraftUpdateRequest) -> dict[str, Any]:
        """保存用户在草稿卡片上的手动修改并实时返回试算金额与单位统计。"""
        chat_svc: ChatService = state["chat_service"]
        try:
            return chat_svc.save_draft_edit(session_id, req.draft)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/chat/sessions/{session_id}/draft/switch-template")
    def api_switch_chat_draft_template(session_id: str, req: ChatDraftSwitchTemplateRequest) -> dict[str, Any]:
        """在草稿卡片上切换目标模板并保留原始输入重提取。"""
        chat_svc: ChatService = state["chat_service"]
        try:
            return chat_svc.switch_draft_template(
                session_id,
                target_template_id=req.target_template_id,
                source_text=req.source_text,
                requested_mode=req.mode,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/chat/sessions/{session_id}/draft/commit")
    def api_commit_chat_draft(session_id: str, req: ChatDraftCommitRequest) -> dict[str, Any]:
        """人工确认对话草稿入账并锁定历史草稿卡防重复提交。"""
        chat_svc: ChatService = state["chat_service"]
        try:
            return chat_svc.commit_draft(
                session_id,
                draft_override=req.draft,
                draft_message_id=req.draft_message_id,
                idempotency_key=req.idempotency_key,
                extractor_mode=req.extractor_mode,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/chat/sessions/{session_id}/draft/cancel")
    def api_cancel_chat_draft(session_id: str) -> dict[str, Any]:
        """显式放弃当前会话未确认草稿（未写入正式台账）。"""
        chat_svc: ChatService = state["chat_service"]
        try:
            return chat_svc.cancel_draft(session_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    return app


# ==================== 【块 4】默认 ASGI 应用实例 ====================
# 供 `uvicorn formagent.web.app:app` 直接加载
app = create_app()
