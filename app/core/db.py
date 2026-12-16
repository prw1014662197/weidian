"""数据库连接（SQLAlchemy 2.0，同步引擎 + PyMySQL）。

选择同步引擎的原因：后台 worker 是单进程串行消费（阶段四），
同步模型在 FastAPI 与 worker 中可共用一套会话，避免双栈。
FastAPI 中同步的 DB 操作请放在 `def` 路由里（自动走线程池），
或使用 `asyncio.to_thread`。
"""

import logging
import time
from collections.abc import Generator

from sqlalchemy import create_engine, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.core.config import get_settings

logger = logging.getLogger(__name__)

settings = get_settings()

engine = create_engine(
    settings.database_url,
    pool_pre_ping=True,          # 取连接前探活，避免 MySQL 8 小时断连
    pool_recycle=settings.MYSQL_POOL_RECYCLE,
    pool_size=settings.MYSQL_POOL_SIZE,
    max_overflow=10,
    echo=settings.SQL_ECHO,
    future=True,
)

SessionLocal = sessionmaker(
    bind=engine,
    autoflush=False,
    autocommit=False,
    expire_on_commit=False,
)


class Base(DeclarativeBase):
    """所有 ORM 模型的基类。"""


def get_db() -> Generator[Session, None, None]:
    """FastAPI 依赖：每个请求一个 Session，用完关闭。"""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def check_mysql() -> dict:
    """连通性自检，返回可直接序列化为 JSON 的字典（不抛异常）。"""
    started = time.perf_counter()
    try:
        with engine.connect() as conn:
            version = conn.execute(text("SELECT VERSION()")).scalar_one()
            database = conn.execute(text("SELECT DATABASE()")).scalar_one()
            charset = conn.execute(text("SELECT @@character_set_database")).scalar_one()
        return {
            "ok": True,
            "latency_ms": round((time.perf_counter() - started) * 1000, 2),
            "info": {
                "version": version,
                "database": database,
                "charset": charset,
            },
        }
    except Exception as exc:  # noqa: BLE001 - 健康检查需要捕获所有异常
        logger.warning("MySQL 连接失败: %s", exc)
        return {
            "ok": False,
            "latency_ms": round((time.perf_counter() - started) * 1000, 2),
            "info": {},
            "error": str(exc),
        }


def dispose_engine() -> None:
    """应用关闭时释放连接池。"""
    engine.dispose()
