"""Excel 导出服务（阶段五）。

三种导出：
- processed   仅处理后订单数据表（未发货订单一律不在内）
- undelivered 仅未发货数据表（只导出状态=未处理的行，已纳入/已作废不导出）
- combined    同一个 Excel 两个 Sheet：处理后订单 + 未发货订单
"""

from __future__ import annotations

import io
import json
from datetime import datetime
from typing import Any, Literal

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from sqlalchemy import func, select

from app.core.constants import OrderStatus
from app.core.db import SessionLocal
from app.core.errors import BusinessError, NotFoundError
from app.models import (
    ExportRecord,
    ProcessTask,
    ProcessedOrder,
    UndeliveredOrder,
)

ExportScope = Literal["processed", "undelivered", "combined"]

_XLSX_MEDIA_TYPE = (
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
)

PROCESSED_HEADERS = [
    "订单编号",
    "商品",
    "收货人/提货人姓名",
    "收货人/提货人手机号",
    "收货/提货详细地址",
    "卖家备注",
    "商品行明细(JSON)",
    "导出记录ID",
]

UNDELIVERED_HEADERS = [
    "订单编号",
    "商品名称",
    "商品型号",
    "件数",
    "未发类型",
    "未发原因",
    "回复话术",
    "置信度",
    "处理状态",
    "收货人/提货人姓名",
    "收货人/提货人手机号",
    "收货/提货详细地址",
    "买家留言",
    "卖家备注",
]


def _json_text(value: Any) -> str:
    if value is None:
        return ""
    return json.dumps(value, ensure_ascii=False, default=str)


def _processed_values(row: ProcessedOrder) -> list[Any]:
    return [
        row.order_no,
        row.products,
        row.recipient_name,
        row.recipient_phone,
        row.recipient_address,
        row.seller_note,
        _json_text(row.product_lines),
        row.export_id,
    ]


def _undelivered_values(row: UndeliveredOrder) -> list[Any]:
    return [
        row.order_no,
        row.product_name,
        row.product_model,
        row.quantity,
        row.undelivered_type,
        row.undelivered_reason,
        row.reply_script,
        float(row.confidence) if row.confidence is not None else "",
        row.undelivered_status,
        row.recipient_name,
        row.recipient_phone,
        row.recipient_address,
        row.buyer_message,
        row.seller_note,
    ]


def _write_sheet(ws, headers: list[str], rows: list[list[Any]]) -> None:
    ws.append(headers)
    header_fill = PatternFill("solid", fgColor="FFDCE8")  # 浅粉，贴合前端主色
    for cell in ws[1]:
        cell.font = Font(bold=True)
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")

    for values in rows:
        ws.append(["" if value is None else value for value in values])

    for row in ws.iter_rows(min_row=2):
        for cell in row:
            cell.alignment = Alignment(vertical="top", wrap_text=True)

    # 依据内容长度设置列宽（上限 60，避免地址/话术撑爆）
    for column_index, header in enumerate(headers, start=1):
        width = max(
            [len(str(header))]
            + [
                len(str(values[column_index - 1]))
                for values in rows
                if column_index - 1 < len(values) and values[column_index - 1] is not None
            ]
        )
        ws.column_dimensions[get_column_letter(column_index)].width = min(
            max(width + 2, 10), 60
        )

    ws.freeze_panes = "A2"


def _load_export(export_id: int) -> ExportRecord:
    with SessionLocal() as db:
        export = db.get(ExportRecord, export_id)
        if export is None:
            raise NotFoundError(f"导出记录不存在：{export_id}")
        return export


def _load_processed(export_id: int) -> list[ProcessedOrder]:
    with SessionLocal() as db:
        return list(
            db.scalars(
                select(ProcessedOrder)
                .where(ProcessedOrder.export_id == export_id)
                .order_by(ProcessedOrder.processed_id)
            ).all()
        )


def _load_undelivered(export_id: int) -> list[UndeliveredOrder]:
    with SessionLocal() as db:
        return list(
            db.scalars(
                select(UndeliveredOrder)
                .where(
                    UndeliveredOrder.export_id == export_id,
                    UndeliveredOrder.undelivered_status == OrderStatus.PENDING.value,
                )
                .order_by(UndeliveredOrder.undelivered_id)
            ).all()
        )


def build_export(export_id: int, scope: ExportScope) -> tuple[bytes, str]:
    """生成 Excel，返回 (文件字节, 建议文件名)。"""
    if scope not in ("processed", "undelivered", "combined"):
        raise BusinessError(f"不支持的导出范围：{scope}")

    export = _load_export(export_id)
    timestamp = datetime.now().strftime("%Y%m%d%H%M%S")

    workbook = Workbook()
    workbook.remove(workbook.active)  # 删除默认空 Sheet

    processed_rows: list[ProcessedOrder] = []
    undelivered_rows: list[UndeliveredOrder] = []

    if scope in ("processed", "combined"):
        processed_rows = _load_processed(export_id)
        ws = workbook.create_sheet("处理后订单")
        _write_sheet(
            ws,
            PROCESSED_HEADERS,
            [_processed_values(row) for row in processed_rows],
        )

    if scope in ("undelivered", "combined"):
        undelivered_rows = _load_undelivered(export_id)
        ws = workbook.create_sheet("未发货订单")
        _write_sheet(
            ws,
            UNDELIVERED_HEADERS,
            [_undelivered_values(row) for row in undelivered_rows],
        )

    buffer = io.BytesIO()
    workbook.save(buffer)
    data = buffer.getvalue()

    if scope == "processed":
        filename = f"处理后订单_{export_id}_{timestamp}.xlsx"
    elif scope == "undelivered":
        filename = f"未发货订单_{export_id}_{timestamp}.xlsx"
    else:
        filename = f"导出记录_{export.export_id}_{timestamp}.xlsx"
    return data, filename


def list_exports(limit: int = 50) -> dict[str, Any]:
    """导出记录列表：关联任务状态与当前单数，供记录页展示。"""
    limit = max(1, min(int(limit), 200))

    with SessionLocal() as db:
        exports = db.scalars(
            select(ExportRecord)
            .order_by(ExportRecord.exported_at.desc(), ExportRecord.export_id.desc())
            .limit(limit)
        ).all()

        items = []
        for export in exports:
            task_status = db.scalar(
                select(ProcessTask.status).where(
                    ProcessTask.import_batch_id == export.import_batch_id
                )
            )
            processed_orders = int(
                db.scalar(
                    select(func.count(func.distinct(ProcessedOrder.order_no))).where(
                        ProcessedOrder.export_id == export.export_id
                    )
                ) or 0
            )
            undelivered_orders = int(
                db.scalar(
                    select(func.count(func.distinct(UndeliveredOrder.order_no))).where(
                        UndeliveredOrder.export_id == export.export_id,
                        UndeliveredOrder.undelivered_status == OrderStatus.PENDING.value,
                    )
                ) or 0
            )
            items.append(
                {
                    "export_id": export.export_id,
                    "import_batch_id": export.import_batch_id,
                    "exported_at": export.exported_at,
                    "operator": export.operator,
                    "task_status": task_status or "未知",
                    "processed_orders": processed_orders,
                    "undelivered_orders": undelivered_orders,
                }
            )

    return {"items": items}


__all__ = [
    "ExportScope",
    "build_export",
    "list_exports",
    "_XLSX_MEDIA_TYPE",
    "PROCESSED_HEADERS",
    "UNDELIVERED_HEADERS",
]
