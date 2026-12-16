"""Redis 任务队列（单 worker 串行消费）。

设计（严格按项目文档）：
- 待处理队列 List + 处理中队列，用 BRPOPLPUSH 原子搬移，worker 挂掉任务不丢；
- 消息只有两种：run（新任务/重新投递）与 resume（待拆单确认后的“继续”）；
- Redis 只作触发信号，任务真实状态以 MySQL 处理任务表为准；
- 同任务 run 消息做去重（SET NX），避免定时扫描重复投递；
- worker 启动时把处理中队列里的残留消息搬回待处理队列。

消息格式（JSON 字符串）：
    {"type": "run",    "task_id": 1}
    {"type": "resume", "task_id": 1, "decision": {...}}
"""

from __future__ import annotations

import json
import logging
from typing import Any

from app.core.config import get_settings
from app.core.redis import get_blocking_redis, get_redis

logger = logging.getLogger(__name__)

settings = get_settings()

QUEUE_KEY = settings.TASK_QUEUE_KEY
PROCESSING_KEY = settings.TASK_PROCESSING_KEY
_DEDUPE_TTL_SECONDS = 3600


def _dedupe_key(message_type: str, task_id: int) -> str:
    return f"{settings.REDIS_KEY_PREFIX}queued:{message_type}:{task_id}"


def _encode(message_type: str, task_id: int, decision: dict[str, Any] | None = None) -> str:
    payload: dict[str, Any] = {"type": message_type, "task_id": int(task_id)}
    if decision is not None:
        payload["decision"] = decision
    return json.dumps(payload, ensure_ascii=False)


def _enqueue(message_type: str, task_id: int, decision: dict[str, Any] | None = None) -> bool:
    """带去重的入队；返回 False 表示已有同类型消息在途。"""
    client = get_redis()
    key = _dedupe_key(message_type, task_id)
    raw = _encode(message_type, task_id, decision)
    if not client.set(key, "1", nx=True, ex=_DEDUPE_TTL_SECONDS):
        logger.info("任务 %s 的 %s 消息已在队列/处理中，跳过重复投递", task_id, message_type)
        return False
    try:
        client.rpush(QUEUE_KEY, raw)
    except Exception:
        client.delete(key)
        raise
    logger.info("已投递任务 %s（type=%s）到队列 %s", task_id, message_type, QUEUE_KEY)
    return True


def enqueue_run(task_id: int) -> bool:
    """投递/重新投递：worker 将按 MySQL 当前状态决定从哪一步继续。"""
    return _enqueue("run", task_id)


def enqueue_resume(task_id: int, decision: dict[str, Any] | None = None) -> bool:
    """待拆单确认后投递“继续”消息，decision 为商户确认结果。

    decision 形如：
        {"mode": "default"}                          # 全部按默认策略
        {"mode": "confirm", "line_flags": {"1": true}}  # 行级修正（index -> 是否预售）
    """
    return _enqueue("resume", task_id, decision)


def pop_message(timeout: int | None = None) -> str | None:
    """从待处理队列取一条，同时原子放入处理中队列。"""
    timeout = settings.WORKER_BRPOP_TIMEOUT if timeout is None else timeout
    return get_blocking_redis().brpoplpush(QUEUE_KEY, PROCESSING_KEY, timeout=timeout)


def ack_message(raw: str) -> None:
    """处理完成（无论成功失败）后从处理中队列移除，并清理去重键。"""
    client = get_redis()
    client.lrem(PROCESSING_KEY, 1, raw)
    try:
        payload = json.loads(raw)
        client.delete(_dedupe_key(payload.get("type", "run"), int(payload["task_id"])))
    except (ValueError, KeyError, TypeError):
        logger.warning("无法解析的消息已移出处理中队列：%s", raw)


def recover_processing() -> int:
    """worker 启动时把处理中队列的残留消息按原顺序搬回待处理队列。"""
    client = get_redis()
    items = client.lrange(PROCESSING_KEY, 0, -1)
    if not items:
        return 0
    client.delete(PROCESSING_KEY)
    # 原处理中队列是 FIFO，逆向 LPUSH 可保持原有先后顺序
    for raw in reversed(items):
        client.lpush(QUEUE_KEY, raw)
    logger.warning("检测到 %d 条处理中残留消息，已重新入队", len(items))
    return len(items)


def decode_message(raw: str) -> dict[str, Any]:
    """解析队列消息并做最小校验；非法消息抛 ValueError。"""
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        raise ValueError("消息不是 JSON 对象")
    if payload.get("type") not in ("run", "resume"):
        raise ValueError(f"未知消息类型：{payload.get('type')!r}")
    task_id = int(payload["task_id"])
    if task_id <= 0:
        raise ValueError(f"非法任务ID：{task_id}")
    payload["task_id"] = task_id
    return payload


def queue_depths() -> dict[str, int]:
    """供排查/CLI 使用：待处理与处理中的消息数量。"""
    client = get_redis()
    return {
        "queue": int(client.llen(QUEUE_KEY)),
        "processing": int(client.llen(PROCESSING_KEY)),
    }
