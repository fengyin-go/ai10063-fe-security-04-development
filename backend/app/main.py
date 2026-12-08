"""AI 智能合同审查台 后端服务入口。

启动：uvicorn app.main:app --host 127.0.0.1 --port 8000
健康检查：GET /api/health
"""
from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from app.contract_ai import router as ai_router
from app.config import settings
from app.delivery.workflow import WorkflowError
from app.routers import ROUTERS
from app.routers.release_accept import edge_router, router as release_accept_router
from app.store import store
from app.triage_feature import router as triage_router

app = FastAPI(title="AI 智能合同审查台", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(WorkflowError)
async def workflow_error_handler(_request: Request, exc: WorkflowError) -> JSONResponse:
    return JSONResponse(status_code=404, content={"ok": False, "detail": str(exc)})


@app.get("/api/health")
def health() -> dict[str, object]:
    """健康检查：确认服务已经监听、示例数据已经就绪。"""
    return {"ok": True, "app": settings.app_name, "modules": len(store.module_names())}


@app.get("/api/overview")
def overview() -> dict[str, object]:
    """运营概览：把各业务模块的待处理量汇总成看板卡片。"""
    return store.overview()


# 静态交付验收接口与交付边缘必须先于 /api/{module} 动态路由注册，
# 避免 /api/release-accept/... 被当作模块 key 分派。
app.include_router(release_accept_router)
app.include_router(edge_router)
# 本地静态工作台 /desk/index.html 依赖的反馈分拣接口。
app.include_router(triage_router)
# 资源路由含 /api/{module}，必须放在 health / overview 之后注册，
# 否则固定路径会被动态路径抢先匹配。
app.include_router(ai_router)
for module in ROUTERS:
    app.include_router(module.router)

# 本地静态工作台 /desk（frontend/public/desk）。存在时由后端直接托管，
# 这样只启动后端也能打开普通版页面并经 /api/triage 看到反馈记录；
# 容器化后端只打包 ./backend 时该目录不存在，自动跳过（前端由 Vite/静态服务器提供）。
_DESK_DIR = Path(__file__).resolve().parents[2] / "frontend" / "public" / "desk"
if _DESK_DIR.is_dir():
    app.mount("/desk", StaticFiles(directory=str(_DESK_DIR), html=True), name="desk")
