"""统计服务：拦截总数、人工撤销率、低置信度占比、误判趋势。

口径：
- 拦截总数：未发货表的记录数（行）；
- 人工撤销：复核时被纳入处理后表的记录（状态=已纳入），撤销率=已纳入/拦截总数；
- 低置信度：置信度 < LOW_CONFIDENCE_THRESHOLD（默认 0.7）的判定行占比，
  分母是“有置信度判定”的行（拆单等无置信度的行不计入）；
- 误判趋势：按误判样本的创建日期聚合，缺失日期补 0，便于前端直接画图。
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select

from app.core.config import get_settings
from app.core.constants import OrderStatus
from app.core.db import SessionLocal
from app.core.errors import NotFoundError
from app.models import ExportRecord, MisjudgeSample, UndeliveredOrder

settings = get_settings()


def _rate(numerator: int, denominator: int) -> float:
    if denominator <= 0:
        return 0.0
    return round(numerator / denominator, 4)


def get_stats(export_id: int | None = None, days: int = 30) -> dict[str, Any]:
    """返回统计结果；export_id 为空时统计全库（可配合前端的全局看板）。"""
    start_date = date.today() - timedelta(days=days - 1)
    start_dt = datetime.combine(start_date, time.min)

    with SessionLocal() as db:
        if export_id is not None:
            exists = db.get(ExportRecord, export_id)
            if exists is None:
                raise NotFoundError(f"导出记录不存在：{export_id}")

        base_filters = []
        if export_id is not None:
            base_filters.append(UndeliveredOrder.export_id == export_id)

        intercepted_total = int(
            db.scalar(
                select(func.count(UndeliveredOrder.undelivered_id)).where(*base_filters)
            ) or 0
        )
        included_total = int(
            db.scalar(
                select(func.count(UndeliveredOrder.undelivered_id)).where(
                    *base_filters,
                    UndeliveredOrder.undelivered_status == OrderStatus.INCLUDED.value,
                )
            ) or 0
        )
        judged_total = int(
            db.scalar(
                select(func.count(UndeliveredOrder.undelivered_id)).where(
                    *base_filters,
                    UndeliveredOrder.confidence.is_not(None),
                )
            ) or 0
        )
        low_confidence_total = int(
            db.scalar(
                select(func.count(UndeliveredOrder.undelivered_id)).where(
                    *base_filters,
                    UndeliveredOrder.confidence.is_not(None),
                    UndeliveredOrder.confidence
                    < Decimal(str(settings.LOW_CONFIDENCE_THRESHOLD)),
                )
            ) or 0
        )

        trend_query = (
            select(
                func.date(MisjudgeSample.created_at).label("day"),
                func.count(MisjudgeSample.sample_id).label("cnt"),
            )
            .join(
                UndeliveredOrder,
                UndeliveredOrder.undelivered_id == MisjudgeSample.undelivered_id,
            )
            .where(MisjudgeSample.created_at >= start_dt)
        )
        if export_id is not None:
            trend_query = trend_query.where(UndeliveredOrder.export_id == export_id)
        trend_rows = db.execute(
            trend_query.group_by(func.date(MisjudgeSample.created_at))
        ).all()

    counts = {
        (row.day.isoformat() if hasattr(row.day, "isoformat") else str(row.day)): int(row.cnt)
        for row in trend_rows
    }
    trend = []
    for offset in range(days):
        day = start_date + timedelta(days=offset)
        iso = day.isoformat()
        trend.append({"date": iso, "count": counts.get(iso, 0)})

    return {
        "export_id": export_id,
        "days": days,
        "intercepted_total": intercepted_total,
        "included_total": included_total,
        "reversal_rate": _rate(included_total, intercepted_total),
        "judged_total": judged_total,
        "low_confidence_total": low_confidence_total,
        "low_confidence_rate": _rate(low_confidence_total, judged_total),
        "misjudge_trend": trend,
    }
