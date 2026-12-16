"""Redis 客户端（连接池单例）。

阶段二只做连接与健康检查；阶段四队列会复用 `get_redis()`：
任务队列 + 处理中队列（BRPOPLPUSH）都基于同一个客户端。
"""

import logging
import time

import redis
from redis.backoff import NoBackoff
from redis.retry import Retry

from app.core.config import get_settings

logger = logging.getLogger(__name__)

settings = get_settings()

_redis_pool = redis.ConnectionPool(
    host=settings.REDIS_HOST,
    port=settings.REDIS_PORT,
    db=settings.REDIS_DB,
    password=settings.REDIS_PASSWORD or None,
    decode_responses=True,          # 队列里直接存任务ID字符串
    socket_connect_timeout=settings.REDIS_SOCKET_TIMEOUT,
    socket_timeout=settings.REDIS_SOCKET_TIMEOUT,
    health_check_interval=30,
    # 健康检查与业务命令快速失败：不启用客户端自动重试，
    # 重试策略由业务层（任务状态机 / 兜底扫描）决定。
    retry=Retry(NoBackoff(), 0),
)

# 阻塞命令（BRPOPLPUSH）专用连接池：
# socket_timeout 必须为 None，否则会早于 BRPOP 的阻塞时间超时。
_blocking_pool = redis.ConnectionPool(
    host=settings.REDIS_HOST,
    port=settings.REDIS_PORT,
    db=settings.REDIS_DB,
    password=settings.REDIS_PASSWORD or None,
    decode_responses=True,
    socket_connect_timeout=settings.REDIS_SOCKET_TIMEOUT,
    socket_timeout=None,
    retry=Retry(NoBackoff(), 0),
)


def get_redis() -> redis.Redis:
    """获取共享连接池的 Redis 客户端（线程安全，worker 中可直接使用）。"""
    return redis.Redis(connection_pool=_redis_pool)


def get_blocking_redis() -> redis.Redis:
    """阻塞命令专用客户端（BRPOPLPUSH），读超时交给命令自身的 timeout 控制。"""
    return redis.Redis(connection_pool=_blocking_pool)


def check_redis() -> dict:
    """连通性自检，返回可直接序列化为 JSON 的字典（不抛异常）。"""
    started = time.perf_counter()
    client = get_redis()
    try:
        client.ping()
        server_info = client.info("server")
        return {
            "ok": True,
            "latency_ms": round((time.perf_counter() - started) * 1000, 2),
            "info": {
                "version": server_info.get("redis_version"),
                "db": settings.REDIS_DB,
            },
        }
    except Exception as exc:  # noqa: BLE001 - 健康检查需要捕获所有异常
        logger.warning("Redis 连接失败: %s", exc)
        return {
            "ok": False,
            "latency_ms": round((time.perf_counter() - started) * 1000, 2),
            "info": {},
            "error": str(exc),
        }


def close_redis() -> None:
    """应用关闭时断开连接池。"""
    _redis_pool.disconnect()
    _blocking_pool.disconnect()
