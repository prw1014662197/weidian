"""处理后订单只读分页查询（智能助手 · 订单查询模式）。

只读取 processed_order（按 export_id 隔离），不做搜索、不做写操作；
导出记录不存在返回 404，关联任务不是“完成”返回 400。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import func, select

from app.core.constants import TaskStatus
from app.core.db import SessionLocal
from app.core.errors import BusinessError, NotFoundError
from app.models import ExportRecord, ProcessTask, ProcessedOrder


def _has_ai_gift(order: ProcessedOrder) -> bool:
    """是否含 AI 追加赠品：追加记录非空，或 product_lines 含赠品行。"""
    if isinstance(order.append_log, list) and len(order.append_log) > 0:
        return True
    lines = order.product_lines if isinstance(order.product_lines, list) else []
    for line in lines:
        if not isinstance(line, dict):
            continue
        if line.get("is_gift") or line.get("source") == "ai_append":
            return True
        flags = line.get("flags")
        if isinstance(flags, list) and "AI追加赠品" in flags:
            return True
    return False


def list_processed_orders(
    export_id: int, page: int = 1, size: int = 20
) -> dict[str, Any]:
    page = max(1, int(page))
    size = max(1, min(int(size), 100))

    with SessionLocal() as db:
        export = db.get(ExportRecord, export_id)
        if export is None:
            raise NotFoundError(f"导出记录不存在：{export_id}")

        task = db.scalars(
            select(ProcessTask).where(
                ProcessTask.import_batch_id == export.import_batch_id
            )
        ).first()
        if task is None or task.status != TaskStatus.COMPLETED.value:
            raise BusinessError(
                f"导出记录 {export_id} 关联任务尚未完成，暂不支持订单查询"
            )

        total = int(
            db.scalar(
                select(func.count(ProcessedOrder.processed_id)).where(
                    ProcessedOrder.export_id == export_id
                )
            )
            or 0
        )
        rows = list(
            db.scalars(
                select(ProcessedOrder)
                .where(ProcessedOrder.export_id == export_id)
                .order_by(ProcessedOrder.processed_id)
                .limit(size)
                .offset((page - 1) * size)
            ).all()
        )

        items = [
            {
                "processed_id": row.processed_id,
                "order_no": row.order_no,
                "products": row.products or "",
                "recipient_name": row.recipient_name,
                "recipient_phone": row.recipient_phone,
                "recipient_address": row.recipient_address,
                "seller_note": row.seller_note,
                "product_lines": (
                    row.product_lines
                    if isinstance(row.product_lines, list)
                    else None
                ),
                "has_gift": _has_ai_gift(row),
            }
            for row in rows
        ]

    return {
        "export_id": export_id,
        "total": total,
        "page": page,
        "size": size,
        "items": items,
    }


__all__ = ["list_processed_orders"]
