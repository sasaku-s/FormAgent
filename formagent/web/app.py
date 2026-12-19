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
from contextlib import asynccontextmanager  # FastAPI 生命周期管理
from dataclasses import replace  # 内存更新可选模型运行期配置
from pathlib import Path  # 安全路径处理
from typing import Any  # 通用类型标注

from fastapi import FastAPI, File, Form, HTTPException, Query, UploadFile  # Web 框架与上传组件
from fastapi.responses import FileResponse, HTMLResponse  # 文件下载与首页响应
from fastapi.staticfiles import StaticFiles  # 静态资源挂载
from pydantic import BaseModel  # 运行期局部请求模型

from formagent.chat.service import ChatService  # V2 统一对话编排服务
from formagent.config import Settings, load_settings  # 配置加载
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


class _RuntimeLlmConfigReq(BaseModel):
    """运行期内存切换兼容模型配置请求体（不落盘密钥）。"""

    llm_enabled: bool = False
    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_model: str = ""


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
def create_app(data_dir_override: str | Path | None = None) -> FastAPI:
    """
    创建并装配 FormAgent FastAPI 应用实例。

    参数：
        data_dir_override: 可选的数据目录覆盖路径（便于测试隔离）。

    返回值：
        配置完成的 FastAPI 实例。
    """
    # 使用可变容器持有运行期状态，避免模块级全局变量污染
    state: dict[str, Any] = {}
    # 按 idempotency_key 粒度的并发锁表，防止同键并发请求互相覆写或触发 WinError 32
    idem_locks_guard = threading.Lock()
    idem_locks: dict[str, threading.Lock] = {}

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

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        """应用启动与关闭生命周期钩子：初始化库表、执行恢复并清理连接池。"""
        settings: Settings = init_settings
        settings.ensure_directories()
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

    @app.get("/api/status")
    def get_status() -> dict[str, Any]:
        """返回当前运行模式、数据目录摘要与启动恢复统计（不返回密钥）。"""
        s: Settings = state["settings"]
        db: DatabaseManager = state["db"]
        llm_ready = bool(s.llm_enabled and s.llm_base_url and s.llm_api_key and s.llm_model)
        return {
            "mode": "llm" if llm_ready else "offline",
            "mode_label": f"兼容模型模式（{s.llm_model}）" if llm_ready else "离线规则演示模式 · 零外部发送",
            "llm_enabled": s.llm_enabled,
            "llm_configured": llm_ready,
            "llm_base_url": s.llm_base_url,
            "llm_model": s.llm_model,
            "timezone": s.timezone,
            "data_dir": str(s.data_dir),
            "cache_epoch": db.cache_epoch,
            "recovery_summary": state["recovery_summary"],
        }

    @app.post("/api/llm-config")
    def update_runtime_llm_config(req: _RuntimeLlmConfigReq) -> dict[str, Any]:
        """在内存中更新可选兼容模型开关与配置（绝不写入磁盘；关闭且未传新 Key 时同步清空内存密钥）。"""
        cur: Settings = state["settings"]
        incoming_key = req.llm_api_key.strip()
        # 关闭模型且未显式传入新密钥时，主动清空内存残留密钥保障卫生
        next_key = "" if (not req.llm_enabled and not incoming_key) else (incoming_key or cur.llm_api_key)
        updated = replace(
            cur,
            llm_enabled=req.llm_enabled,
            llm_base_url=req.llm_base_url.strip().rstrip("/"),
            llm_api_key=next_key,
            llm_model=req.llm_model.strip(),
        )
        state["settings"] = updated
        state["integration"].settings = updated
        state["chat_service"].settings = updated
        return get_status()

    # ---------- 3.2 模板中心接口 ----------
    @app.get("/api/templates")
    def api_list_templates() -> dict[str, Any]:
        """列出所有启用的模板及当前版本。"""
        repo: FormRepository = state["repo"]
        return {"templates": repo.list_templates(include_inactive=False)}

    @app.post("/api/templates/scan")
    def api_scan_template(file: UploadFile = File(...)) -> dict[str, Any]:
        """上传 .xlsx/.docx 模板，只读封存并返回结构扫描结果与候选绑定。"""
        s: Settings = state["settings"]
        orig_name = file.filename or "template.xlsx"
        with tempfile.NamedTemporaryFile(delete=False, suffix=Path(orig_name).suffix) as tmp:
            shutil.copyfileobj(file.file, tmp)
            tmp_path = Path(tmp.name)
        try:
            scan_res = scan_template_file(tmp_path, orig_name, s.templates_dir)
            return scan_res.model_dump()
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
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
