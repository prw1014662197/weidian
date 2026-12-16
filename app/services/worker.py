"""单 worker 进程：Redis 队列消费 + LangGraph 状态机执行。

启动：
    python -m app.services.worker
    python -m app.services.worker --once    # 只消费一条消息，调试用

可靠性：
- BRPOPLPUSH 把消息原子移入处理中队列；启动时先 recover_processing() 回搬残留消息；
- 每条消息处理完（无论成功/失败）都从处理中队列移除；
- 处理失败：MySQL 任务状态置“失败”、写失败原因、重试次数 +1、落操作日志，
  消息不自动重投，由商户/运维重新投递任务ID（run 消息）；
- 进程被强杀：消息留在处理中队列，重启后自动回队，配合 LangGraph checkpoint 续跑。
"""

from __future__ import annotations

import argparse
import logging
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command
from sqlalchemy import select

from app.core.config import get_settings
from app.core.constants import LogLevel, TaskStatus
from app.core.db import SessionLocal, check_mysql
from app.core.llm import LLMFatalError
from app.services.graph import build_graph
from app.models import OperationLog, ProcessTask
from app.services.queue import (
    ack_message,
    decode_message,
    pop_message,
    queue_depths,
    recover_processing,
    enqueue_run,
)
from app.core.redis import check_redis

settings = get_settings()
logger = logging.getLogger("weidian.worker")

_graph = None  # 在 main() 中用 SqliteSaver 编译后赋值


def _thread_config(task_id: int) -> dict[str, Any]:
    return {"configurable": {"thread_id": f"task:{task_id}"}}


def _load_task(task_id: int) -> dict[str, Any] | None:
    with SessionLocal() as db:
        task = db.get(ProcessTask, task_id)
        if task is None:
            return None
        return {
            "task_id": task.task_id,
            "batch_id": task.import_batch_id,
            "status": task.status,
        }


def _mark_failed(task_id: int, exc: Exception) -> None:
    if isinstance(exc, LLMFatalError):
        reason = str(exc).strip() or type(exc).__name__
    else:
        reason = f"{type(exc).__name__}: {exc}"
    reason = reason[:2000]
    with SessionLocal() as db:
        task = db.get(ProcessTask, task_id)
        if task is None:
            return
        task.status = TaskStatus.FAILED.value
        task.fail_reason = reason
        task.retry_count = (task.retry_count or 0) + 1
        db.add(
            OperationLog(
                task_id=task_id,
                import_batch_id=task.import_batch_id,
                stage="失败",
                level=LogLevel.ERROR.value,
                content=f"任务执行失败（第 {task.retry_count} 次）：{reason}",
            )
        )
        db.commit()
    logger.error("任务 %s 已置为失败：%s", task_id, reason)


def _invoke_run(task_id: int, batch_id: int, status: str) -> dict[str, Any]:
    """首次执行或失败重投：有 checkpoint 则续跑，否则从初始状态开始。"""
    config = _thread_config(task_id)
    try:
        has_checkpoint = bool(_graph.get_state(config).values)
    except Exception:  # noqa: BLE001 - 没有 checkpoint 时按首次执行处理
        has_checkpoint = False

    if has_checkpoint:
        logger.info("任务 %s 发现 checkpoint，从上次中断处继续", task_id)
        return _graph.invoke(None, config)
    return _graph.invoke(
        {"task_id": task_id, "batch_id": batch_id, "status": status},
        config,
    )


def _log_interrupt(task_id: int, result: Any) -> None:
    interrupts = None
    if isinstance(result, dict):
        interrupts = result.get("__interrupt__")
    if interrupts:
        logger.info("任务 %s 已暂停在待拆单确认处，等待 resume 消息", task_id)


def process_payload(payload: dict[str, Any]) -> None:
    """处理一条队列消息；业务异常由调用方统一置失败。"""
    task_id = int(payload["task_id"])
    message_type = payload["type"]
    info = _load_task(task_id)
    if info is None:
        logger.error("任务 %s 不存在，忽略消息", task_id)
        return

    status = info["status"]
    if message_type == "run":
        if status == TaskStatus.COMPLETED.value:
            logger.info("任务 %s 已处于完成状态，重复投递视为幂等，跳过", task_id)
            return
        if status == TaskStatus.AWAITING_SPLIT_CONFIRM.value:
            logger.info("任务 %s 正在等待拆单确认，忽略 run 消息（请投递 resume）", task_id)
            return
        result = _invoke_run(task_id, int(info["batch_id"]), status)
        _log_interrupt(task_id, result)
        return

    # message_type == "resume"
    if status != TaskStatus.AWAITING_SPLIT_CONFIRM.value:
        logger.warning(
            "任务 %s 当前状态为 %s，不在待拆单确认，忽略 resume 消息", task_id, status
        )
        return
    result = _graph.invoke(
        Command(resume=payload.get("decision")), _thread_config(task_id)
    )
    _log_interrupt(task_id, result)


def _scan_stuck_tasks() -> int:
    """兜底：把卡在“导入中”超过 N 分钟的任务重新投递。"""
    cutoff = datetime.now() - timedelta(minutes=settings.TASK_STUCK_MINUTES)
    with SessionLocal() as db:
        task_ids = db.scalars(
            select(ProcessTask.task_id)
            .where(
                ProcessTask.status == TaskStatus.IMPORTING.value,
                ProcessTask.created_at < cutoff,
            )
            .limit(100)
        ).all()

    requeued = 0
    for task_id in task_ids:
        if enqueue_run(task_id):
            requeued += 1
            logger.warning("兜底扫描：任务 %s 卡在导入中，已重新投递", task_id)
    return requeued


def _stuck_scan_loop(stop_event: threading.Event) -> None:
    while not stop_event.wait(settings.STUCK_SCAN_INTERVAL_SECONDS):
        try:
            _scan_stuck_tasks()
        except Exception:  # noqa: BLE001 - 扫描线程不能因单次异常退出
            logger.exception("定时扫描卡住任务失败")


def _ensure_dependencies() -> bool:
    mysql_health = check_mysql()
    redis_health = check_redis()
    if mysql_health["ok"]:
        logger.info("[worker 自检] MySQL 连接成功")
    else:
        logger.error("[worker 自检] MySQL 连接失败：%s", mysql_health.get("error"))
    if redis_health["ok"]:
        logger.info("[worker 自检] Redis 连接成功")
    else:
        logger.error("[worker 自检] Redis 连接失败：%s", redis_health.get("error"))
    return bool(mysql_health["ok"] and redis_health["ok"])


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(description="微店智能助手 · 单 worker 进程")
    parser.add_argument("--once", action="store_true", help="只消费一条消息后退出")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if settings.DEBUG else logging.INFO,
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
    )

    if not _ensure_dependencies():
        logger.error("依赖不可用，worker 退出")
        return 1

    checkpoint_path = Path(settings.CHECKPOINT_DB_PATH)
    checkpoint_path.parent.mkdir(parents=True, exist_ok=True)

    with SqliteSaver.from_conn_string(str(checkpoint_path)) as saver:
        saver.setup()
        global _graph
        _graph = build_graph(saver)

        recover_processing()
        stop_event = threading.Event()
        scanner = threading.Thread(
            target=_stuck_scan_loop, args=(stop_event,), daemon=True, name="stuck-scanner"
        )
        scanner.start()

        logger.info(
            "worker 启动完成 | queue=%s processing=%s | checkpoint=%s",
            queue_depths()["queue"], queue_depths()["processing"], checkpoint_path,
        )

        try:
            while True:
                try:
                    raw = pop_message(timeout=1 if args.once else None)
                except KeyboardInterrupt:
                    raise
                except Exception as exc:  # noqa: BLE001 - Redis 抖动不应杀死 worker
                    logger.error("读取队列失败：%s；2 秒后重试", exc)
                    time.sleep(2)
                    if args.once:
                        return 1
                    continue
                if raw is None:
                    if args.once:
                        logger.info("--once 模式：队列为空，退出")
                        break
                    continue

                try:
                    payload = decode_message(raw)
                except Exception:  # noqa: BLE001 - 非法消息直接丢弃，避免阻塞队列
                    logger.exception("非法队列消息，已丢弃：%s", raw)
                    ack_message(raw)
                    continue

                try:
                    process_payload(payload)
                except KeyboardInterrupt:
                    logger.warning(
                        "收到中断，消息保留在处理中队列，重启后会自动恢复：%s", raw
                    )
                    raise
                except Exception as exc:  # noqa: BLE001 - 单任务失败不影响 worker
                    logger.exception("任务 %s 执行失败", payload.get("task_id"))
                    _mark_failed(int(payload["task_id"]), exc)

                ack_message(raw)
                if args.once:
                    break
        except KeyboardInterrupt:
            logger.info("worker 收到 Ctrl+C，停止消费")
        finally:
            stop_event.set()
            logger.info("worker 已退出")

    return 0


if __name__ == "__main__":
    sys.exit(main())
