"""FastAPI 入口。启动校验（§2.2/§19.9）。"""
from __future__ import annotations

import asyncio
import logging
import sys
import re
import uuid
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from app.api.routes import router
from app.db.admission import Busy
from app.bootstrap import build_deps
from app.config import get_settings
from app.graph.build import build_graph
from app.graph.v4 import build_v4_graph
from app.graph.checkpointer import open_checkpointer
from app.observability import metrics as M


logging.basicConfig(level=logging.INFO)
log = logging.getLogger("aftersale")

# Windows 的默认 ProactorEventLoop 不被 psycopg 异步驱动支持；启用 Postgres Checkpointer 时切 Selector。
# 必须在 uvicorn 创建事件循环之前生效（模块导入阶段），否则启动会静默降级为内存 Checkpointer。
if sys.platform == "win32" and get_settings().checkpoint_backend == "postgres":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    log.info("Checkpointer=postgres：Windows 下切换为 SelectorEventLoop（psycopg 要求）")


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    settings.check_deployment()
    if settings.deferred and (settings.checkpoint_backend != "postgres" or settings.database_url.startswith("memory")):
        raise RuntimeError("Deferred jobs require shared Postgres and checkpoints")
    if settings.app_env not in ("development", "test") and (
            len(settings.jwt_secret.encode()) < 32 or settings.jwt_secret == "change-me-in-secrets"):
        raise RuntimeError("JWT_SECRET must be configured")
    violations = settings.startup_violations()
    if violations:
        # 拒绝启动自动处置流程；仅保留只读/人工（§2.2）
        log.warning("LLM 启动校验未通过，进入只读/人工模式：%s", violations)
    if not settings.finance_real_writes_enabled:
        log.warning("FINANCE_REAL_WRITES_ENABLED=false：外部资金写保持禁用（沙箱模式）")
    deps = build_deps(settings)
    # HITL 暂停点持久化：postgres 时跨重启/多副本可恢复，失败按 CHECKPOINT_STRICT 降级或拒绝启动
    ckpt = await open_checkpointer(settings)
    if settings.deferred and not ckpt.durable:
        raise RuntimeError("Deferred jobs require durable checkpoints")
    if not ckpt.durable:
        log.warning("Checkpointer 非持久化：%s（重启后待审批的 interrupt 会丢失）", ckpt.detail)
    app.state.checkpointer = ckpt
    # 同时构建 V3/V4：deps.graph 保持 V3 兼容；V4 仅按工单版本路由选择。
    v3_settings = deps.settings.model_copy(update={"workflow_v4_enabled": False})
    v3_deps = deps.__class__(**{**deps.__dict__, "settings": v3_settings})
    deps.graph = build_graph(v3_deps, checkpointer=ckpt.saver)
    deps.v4_graph = build_v4_graph(deps, checkpointer=ckpt.saver)
    app.state.deps = deps
    app.state.startup_violations = violations
    try:
        yield
    finally:
        await ckpt.aclose()
        if hasattr(deps.persistence,"sf"):
            await deps.persistence.sf.kw["bind"].dispose()


app = FastAPI(title="aftersale-agent", version="4.0", lifespan=lifespan)
app.include_router(router)


@app.exception_handler(Busy)
async def admission_error(request: Request, exc: Busy):
    return JSONResponse({"detail": exc.reason}, status_code=429,
                        headers={"Retry-After": str(exc.retry)})


@app.middleware("http")
async def _observe(request: Request, call_next):
    """HTTP 指标中间件：路径去掉 UUID，避免标签基数爆炸。"""
    started = time.perf_counter()
    supplied = request.headers.get("x-trace-id", "")
    request.state.trace_id = supplied if re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", supplied) else str(uuid.uuid4())
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
        response.headers["X-Trace-Id"] = request.state.trace_id
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response
    finally:
        path = getattr(request.scope.get("route"), "path", "unmatched")
        method = request.method if request.method in {"GET","POST","PUT","PATCH","DELETE","HEAD","OPTIONS"} else "OTHER"
        if path != "/metrics":
            M.HTTP_REQUESTS.labels(method=method, path=path, status=str(status)).inc()
            M.HTTP_LATENCY.labels(method=method).observe((time.perf_counter() - started) * 1000)


async def availability():
    settings = get_settings()
    try:
        async with asyncio.timeout(3):
            health = await app.state.deps.persistence.health()
            ckpt = app.state.checkpointer
            if ckpt.durable:
                await ckpt.saver.aget_tuple({"configurable": {"thread_id": "_readiness_"}})
    except Exception:
        M.STORAGE_READY.set(0)
        return False, []
    M.STORAGE_READY.set(1)
    required = {"saga", "agent"} if settings.deferred else set()
    for service in sorted(required | health.keys(), key=lambda name: health.get(name, (99999, {}))[0], reverse=True):
        age, counters = health.get(service, (99999, {}))
        M.WORKER_AGE.labels(service=service).set(age)
        for key in ("queued","expired","unknown","manual"):
            if key in counters:
                M.BACKLOG.labels(kind=key).set(counters[key])
    return True, sorted(k for k in required if k not in health or health[k][0] > 60)


@app.get("/metrics")
async def metrics_endpoint() -> Response:
    await availability()
    return Response(content=M.render(), media_type=M.content_type())


@app.get("/health")
async def health() -> dict:
    return {"status":"ok"}


@app.get("/ready")
async def ready():
    s = get_settings()
    db, stale = await availability()
    ckpt = getattr(app.state, "checkpointer", None)
    ok = db and not stale and not s.startup_violations()
    return JSONResponse({"ready":ok, "storage":db, "stale_workers":stale,
                         "startup_violations":s.startup_violations(),
                         "llm_enabled":s.llm_enabled, "finance_real_writes_enabled":s.finance_real_writes_enabled,
                         "checkpointer":getattr(ckpt,"backend","unknown"),
                         "checkpointer_durable":bool(getattr(ckpt,"durable",False))},
                        status_code=200 if ok else 503)
