"""物流承运商招标调度服务 后端服务入口。

启动：uvicorn app.main:app --host 127.0.0.1 --port 8000
健康检查：GET /api/health
"""
from __future__ import annotations

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.dispatch_feature import router as feature_router
from app.intake import router as intake_router
from app.routers.handoff import router as handoff_router
from app.config import settings
from app.routers import ROUTERS
from app.services.handoff import HandoffError
from app.store import store

app = FastAPI(title="物流承运商招标调度服务", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(HandoffError)
async def handoff_error_handler(_request, exc: HandoffError) -> JSONResponse:
    """交接业务规则冲突统一返回 4xx，并保留机器可读 code。"""
    return JSONResponse(
        status_code=exc.status_code,
        content={"ok": False, "code": exc.code, "message": exc.message, "detail": exc.message},
    )


@app.get("/api/health")
def health() -> dict[str, object]:
    """健康检查：确认服务已经监听、示例数据已经就绪。"""
    return {"ok": True, "app": settings.app_name, "modules": len(store.module_names())}


@app.get("/api/overview")
def overview() -> dict[str, object]:
    """运营概览：把各业务模块的待处理量汇总成看板卡片。"""
    return store.overview()


# 语义化交接接口含固定路径（/api/handoff/query 等），必须在通用动态资源路由
# /api/{module}/{entry_id} 之前注册，避免 "query" 被当作 entry_id 拦截。
app.include_router(feature_router)
app.include_router(intake_router)
app.include_router(handoff_router)
for module in ROUTERS:
    app.include_router(module.router)
