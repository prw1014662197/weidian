"""FastAPI 应用入口。

启动时连接 MySQL 与 Redis 并打印自检结果；提供 /health 与阶段五业务接口。
"""

import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app import __version__
from app.api import router as api_router
from app.core.config import get_settings
from app.core.db import check_mysql, dispose_engine
from app.core.redis import check_redis, close_redis
from app.schemas import DependencyHealth, HealthResponse

settings = get_settings()

logging.basicConfig(
    level=logging.DEBUG if settings.DEBUG else logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
)
logger = logging.getLogger("weidian")


def _log_dependency(name: str, health: dict) -> None:
    """启动自检结果打印（成功 INFO，失败 ERROR）。"""
    if health["ok"]:
        detail = ", ".join(f"{k}={v}" for k, v in health["info"].items())
        logger.info("[启动自检] %s 连接成功 | %s | %sms", name, detail, health["latency_ms"])
    else:
        logger.error("[启动自检] %s 连接失败 | %s", name, health.get("error"))


@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用生命周期：启动自检 + 关闭释放资源。"""
    logger.info("正在启动 %s v%s（env=%s）...", settings.APP_NAME, __version__, settings.APP_ENV)

    mysql_health, redis_health = await asyncio.gather(
        asyncio.to_thread(check_mysql),
        asyncio.to_thread(check_redis),
    )
    _log_dependency("MySQL", mysql_health)
    _log_dependency("Redis", redis_health)

    if not mysql_health["ok"] or not redis_health["ok"]:
        # 骨架阶段不因依赖不可用而阻止启动，/health 会如实上报 degraded
        logger.warning("存在不可用依赖，服务以 degraded 状态启动")

    yield

    close_redis()
    dispose_engine()
    logger.info("应用已关闭，MySQL 连接池与 Redis 连接已释放")


app = FastAPI(
    title=settings.APP_NAME,
    version=__version__,
    description="微店智能助手后端（复核 / 导出 / 统计接口）",
    lifespan=lifespan,
)

app.include_router(api_router)

# ---------------- 前端静态资源 ----------------
STATIC_DIR = Path(__file__).resolve().parent / "static"
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    """访问根路径直接返回单页应用入口。"""
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/health", response_model=HealthResponse, tags=["system"], summary="健康检查")
def health() -> HealthResponse:
    """每次请求实时探测 MySQL 与 Redis，任一失败则整体为 degraded。"""
    mysql_health = check_mysql()
    redis_health = check_redis()

    ok = mysql_health["ok"] and redis_health["ok"]
    return HealthResponse(
        status="ok" if ok else "degraded",
        app=settings.APP_NAME,
        env=settings.APP_ENV,
        version=__version__,
        time=datetime.now(),
        mysql=DependencyHealth(**mysql_health),
        redis=DependencyHealth(**redis_health),
    )


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "app.main:app",
        host=settings.APP_HOST,
        port=settings.APP_PORT,
        reload=settings.DEBUG,
    )
