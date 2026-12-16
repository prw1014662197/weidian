"""复核纳入服务（阶段五）。

把未发货数据表中的行纳入处理后订单数据表：
- 未发货行软删：状态置“已纳入”，不物理删除；
- 同订单号合并：按处理后表的“商品行明细(JSON)”重新拼接商品字符串，
  商品字段与明细同步更新；
- 唯一索引冲突：先 SELECT ... FOR UPDATE 再插入（同订单号只一行）；
- 每次纳入写误判样本表（模型判错、被人为撤销拦截的证据）。
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.core.constants import OrderStatus, TaskStatus, UndeliveredType
from app.core.db import SessionLocal
from app.core.errors import BusinessError, NotFoundError
from app.models import (
    ExportRecord,
    MisjudgeSample,
    ProcessedOrder,
    ProcessTask,
    RawOrder,
    UndeliveredOrder,
)
from app.services.product_format import (
    build_line_dict,
    format_product_line,
    format_products,
)

logger = logging.getLogger(__name__)


def _fill_missing_line_fields(raw: RawOrder, line: dict[str, Any]) -> bool:
    """用 raw_order 补齐商品行缺失字段（仅补空值，不覆盖已有值）。"""
    changed = False
    for key in ("product_name", "product_model", "quantity", "product_id", "sku_id"):
        current = line.get(key)
        incoming = getattr(raw, key, None)
        if (current is None or current == "") and incoming not in (None, ""):
            line[key] = incoming
            changed = True
    return changed


def _recover_line_fields(
    db, line: dict[str, Any], order_no: str
) -> dict[str, Any]:
    """用 raw_order 补全缺失的 product_name/model/quantity/ids。

    只查 raw_order，不依赖 shop_product，不改动任何商品库判定逻辑。
    历史批次中若 product_name 为空，会优先从同订单 + 商品ID + SKU ID、
    再到同商品ID + SKU ID 的其他 raw_order 行补全。
    """
    line = dict(line)
    needs_recovery = (
        not str(line.get("product_name") or "").strip()
        or line.get("product_model") is None
        or line.get("quantity") in (None, "")
        or not line.get("product_id")
        or not line.get("sku_id")
    )
    if not needs_recovery:
        return line

    candidates: list[RawOrder] = []
    raw_order_id = line.get("raw_order_id")
    if raw_order_id:
        raw = db.get(RawOrder, raw_order_id)
        if raw is not None:
            candidates.append(raw)

    if not str(line.get("product_name") or "").strip():
        pid = line.get("product_id")
        sid = line.get("sku_id")
        if pid or sid:
            stmt = select(RawOrder).where(
                RawOrder.order_no == order_no,
                RawOrder.product_name.isnot(None),
                RawOrder.product_name != "",
            )
            if pid:
                stmt = stmt.where(RawOrder.product_id == pid)
            if sid:
                stmt = stmt.where(RawOrder.sku_id == sid)
            candidates.extend(
                db.scalars(
                    stmt.order_by(RawOrder.raw_order_id.desc()).limit(5)
                ).all()
            )

    if (
        not str(line.get("product_name") or "").strip()
        and line.get("product_id")
        and line.get("sku_id")
    ):
        candidates.extend(
            db.scalars(
                select(RawOrder)
                .where(
                    RawOrder.product_id == line.get("product_id"),
                    RawOrder.sku_id == line.get("sku_id"),
                    RawOrder.product_name.isnot(None),
                    RawOrder.product_name != "",
                )
                .order_by(RawOrder.raw_order_id.desc())
                .limit(5)
            ).all()
        )

    seen_raw_ids: set[int] = set()
    for raw in candidates:
        if raw.raw_order_id in seen_raw_ids:
            continue
        seen_raw_ids.add(raw.raw_order_id)
        before_name = str(line.get("product_name") or "").strip()
        _fill_missing_line_fields(raw, line)
        after_name = str(line.get("product_name") or "").strip()
        if not before_name and after_name:
            logger.warning(
                "商品行缺少 product_name，已从 raw_order 补全：order_no=%s "
                "raw_order_id=%s sku_id=%s product_name=%r",
                order_no,
                line.get("raw_order_id"),
                line.get("sku_id"),
                after_name,
            )
    return line


def _line_from_undelivered(
    db, row: UndeliveredOrder
) -> dict[str, Any]:
    """把未发货记录转成完整商品行明细（含名称/型号/件数/商品ID/SKU ID）。"""
    line = build_line_dict(
        raw_order_id=row.raw_order_id,
        product_name=row.product_name,
        product_model=row.product_model,
        quantity=row.quantity,
        product_id=row.product_id,
        sku_id=row.sku_id,
        flags=["复核纳入"],
        undelivered_ids=[row.undelivered_id],
    )
    return _recover_line_fields(db, line, row.order_no)


def _line_from_raw(db, raw: RawOrder) -> dict[str, Any]:
    """该订单其它未被单独拦截的原始行（用于留言/存疑这类整单纳入）。"""
    line = build_line_dict(
        raw_order_id=raw.raw_order_id,
        product_name=raw.product_name,
        product_model=raw.product_model,
        quantity=raw.quantity,
        product_id=raw.product_id,
        sku_id=raw.sku_id,
        flags=["复核纳入"],
        undelivered_ids=[],
    )
    return _recover_line_fields(db, line, raw.order_no)


def _append_line(processed: ProcessedOrder, line: dict[str, Any]) -> bool:
    """追加商品行并按明细整体重拼商品字符串（两者始终同步）。

    同一 raw_order_id 已存在时不重复追加（存疑行在生成阶段已复制进处理后表）。
    product_name 为空的行由统一拼装函数跳过并记 WARN，不写入明细。
    返回是否真正追加。
    """
    if not format_product_line(line):
        return False

    lines = (
        list(processed.product_lines)
        if isinstance(processed.product_lines, list)
        else []
    )
    raw_order_id = line.get("raw_order_id")
    if raw_order_id is not None and any(
        item.get("raw_order_id") == raw_order_id for item in lines
    ):
        return False
    lines.append(line)
    processed.product_lines = lines
    processed.products = format_products(lines)

    # 若该订单已建立 AI 追加快照，复核新纳入的真实商品行也必须进入快照基准；
    # 否则下一次 AI 快照重算会把该行从“商品”字符串中挤掉（明细仍在，但导出缺失）。
    if processed.original_products_snapshot is not None:
        addition = format_products([line])
        if addition:
            snapshot = processed.original_products_snapshot.strip()
            processed.original_products_snapshot = (
                f"{snapshot},{addition}" if snapshot else addition
            )
    return True


def _merge_lines_into_processed(
    db,
    processed: ProcessedOrder,
    new_lines: list[dict[str, Any]],
) -> None:
    """与既有处理后订单合并：修复旧明细缺失字段 → 追加新行 → 统一重拼商品串。"""
    existing = (
        processed.product_lines
        if isinstance(processed.product_lines, list)
        else []
    )
    repaired: list[dict[str, Any]] = []
    for item in existing:
        if not isinstance(item, dict):
            logger.warning(
                "订单 %s 的既有商品行不是对象，重拼时跳过：%r",
                processed.order_no,
                item,
            )
            continue
        fixed = _recover_line_fields(db, item, processed.order_no)
        if not format_product_line(fixed):
            logger.warning(
                "订单 %s 的既有商品行缺少有效商品名称/件数，已从明细中跳过：raw_order_id=%s",
                processed.order_no,
                fixed.get("raw_order_id"),
            )
            continue
        repaired.append(fixed)
    processed.product_lines = repaired

    for item in new_lines:
        _append_line(processed, item)

    # 即使没有新行追加（重复 raw_order_id），也按修复后的明细重新拼装一次
    processed.products = format_products(processed.product_lines)


def _order_level_extra_lines(
    db,
    row: UndeliveredOrder,
    existing_lines: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """留言/存疑是整单级拦截：纳入时应带上该订单其它未被单独拦截的商品行。

    - 排除已存在于处理后表的行（避免存疑行重复）；
    - 排除仍以“地址/拆单”单独挂在未发货表中的行（它们需单独复核）。
    """
    if row.undelivered_type not in (
        UndeliveredType.MESSAGE.value,
        UndeliveredType.DOUBT.value,
    ):
        return []

    existing_ids = {
        item.get("raw_order_id") for item in existing_lines
    } | {row.raw_order_id}
    blocked_ids = set(
        db.scalars(
            select(UndeliveredOrder.raw_order_id).where(
                UndeliveredOrder.import_batch_id == row.import_batch_id,
                UndeliveredOrder.order_no == row.order_no,
                UndeliveredOrder.undelivered_id != row.undelivered_id,
                UndeliveredOrder.undelivered_status == OrderStatus.PENDING.value,
                UndeliveredOrder.undelivered_type.in_(
                    [UndeliveredType.ADDRESS.value, UndeliveredType.SPLIT.value]
                ),
            )
        ).all()
    )

    extra: list[dict[str, Any]] = []
    raw_rows = db.scalars(
        select(RawOrder)
        .where(
            RawOrder.import_batch_id == row.import_batch_id,
            RawOrder.order_no == row.order_no,
        )
        .order_by(RawOrder.raw_order_id)
    ).all()
    for raw in raw_rows:
        if raw.raw_order_id in existing_ids or raw.raw_order_id in blocked_ids:
            continue
        line = _line_from_raw(db, raw)
        if not format_product_line(line):
            logger.warning(
                "订单 %s 的原始行 %s 商品名称/件数无效，复核纳入时跳过该行",
                row.order_no,
                raw.raw_order_id,
            )
            continue
        extra.append(line)
    return extra


def _assert_include_allowed(row: UndeliveredOrder, export: ExportRecord) -> None:
    """校验归属与可纳入性（地址明显错误的行标红，禁止纳入）。"""
    if row.import_batch_id != export.import_batch_id:
        raise BusinessError(
            f"未发货记录 {row.undelivered_id} 不属于导出记录 {export.export_id} 的批次"
        )
    if row.export_id not in (None, export.export_id):
        raise BusinessError(
            f"未发货记录 {row.undelivered_id} 属于其他导出记录，不能纳入本次复核"
        )

    basis = row.decision_basis or {}
    if (
        row.undelivered_type == UndeliveredType.ADDRESS.value
        and basis.get("severity") == "critical"
    ):
        raise BusinessError(
            f"未发货记录 {row.undelivered_id}（订单 {row.order_no}）地址明显错误，"
            "属于标红不可纳入项"
        )


def include_undelivered(export_id: int, undelivered_ids: list[int]) -> dict[str, Any]:
    """把选中的未发货行纳入处理后表。

    Returns:
        {"export_id", "included", "merged", "created", "skipped"}
        - included：本次实际纳入的记录数（行）
        - merged：其中与既有处理后订单合并的行数
        - created：其中新建处理后订单的行数
        - skipped：已是已纳入/已作废而跳过的记录ID
    """
    ids = sorted({int(item) for item in undelivered_ids})
    if not ids:
        raise BusinessError("请至少选择一条未发货记录")

    with SessionLocal() as db:
        export = db.get(ExportRecord, export_id)
        if export is None:
            raise NotFoundError(f"导出记录不存在：{export_id}")

        rows = db.scalars(
            select(UndeliveredOrder)
            .where(UndeliveredOrder.undelivered_id.in_(ids))
            .order_by(UndeliveredOrder.undelivered_id)
            .with_for_update()
        ).all()
        found_ids = {row.undelivered_id for row in rows}
        missing = [item for item in ids if item not in found_ids]
        if missing:
            raise NotFoundError(f"未发货记录不存在：{missing}")

        # 先整体校验，避免部分写入
        for row in rows:
            _assert_include_allowed(row, export)

        included = merged = created = 0
        skipped: list[int] = []

        for row in rows:
            if row.undelivered_status != OrderStatus.PENDING.value:
                skipped.append(row.undelivered_id)
                continue

            line = _line_from_undelivered(db, row)
            if not format_product_line(line):
                logger.warning(
                    "未发货记录 %s（订单 %s）商品名称为空或件数无效，跳过纳入",
                    row.undelivered_id,
                    row.order_no,
                )
                skipped.append(row.undelivered_id)
                continue
            # 先查后插：(导出记录ID, 订单编号) 联合唯一，跨批次隔离，同批次防重
            processed = db.scalars(
                select(ProcessedOrder)
                .where(
                    ProcessedOrder.export_id == export.export_id,
                    ProcessedOrder.order_no == row.order_no,
                )
                .with_for_update()
            ).first()

            existing_lines = (
                list(processed.product_lines)
                if processed is not None and isinstance(processed.product_lines, list)
                else []
            )
            # 留言/存疑是整单级拦截，纳入时补齐其它未被单独拦截的行
            new_lines = [line] + _order_level_extra_lines(db, row, existing_lines)
            products_text = format_products(new_lines)
            if not products_text:
                logger.warning(
                    "未发货记录 %s（订单 %s）重拼后商品为空，跳过纳入",
                    row.undelivered_id,
                    row.order_no,
                )
                skipped.append(row.undelivered_id)
                continue

            if processed is None:
                candidate = ProcessedOrder(
                    # 必须与本次导出记录绑定，联合唯一索引不允许 NULL 去重
                    export_id=export.export_id,
                    order_no=row.order_no,
                    products=products_text,
                    recipient_name=row.recipient_name,
                    recipient_phone=row.recipient_phone,
                    recipient_address=row.recipient_address,
                    seller_note=row.seller_note,
                    product_lines=new_lines,
                )
                try:
                    # SAVEPOINT：并发下若唯一索引冲突，回退后改为合并
                    with db.begin_nested():
                        db.add(candidate)
                        db.flush()
                except IntegrityError:
                    logger.warning(
                        "订单 %s 并发插入冲突，改为合并到既有处理后订单", row.order_no
                    )
                    try:
                        db.expunge(candidate)
                    except Exception:  # noqa: BLE001 - 已从会话移除时忽略
                        pass
                    processed = db.scalars(
                        select(ProcessedOrder)
                        .where(
                            ProcessedOrder.export_id == export.export_id,
                            ProcessedOrder.order_no == row.order_no,
                        )
                        .with_for_update()
                    ).one()
                    _merge_lines_into_processed(db, processed, new_lines)
                    merged += 1
                else:
                    processed = candidate
                    created += 1
            else:
                _merge_lines_into_processed(db, processed, new_lines)
                # 同一导出记录内已存在该订单，合并商品行
                merged += 1

            row.undelivered_status = OrderStatus.INCLUDED.value
            if row.export_id is None:
                row.export_id = export.export_id

            db.add(
                MisjudgeSample(
                    undelivered_id=row.undelivered_id,
                    raw_message=row.buyer_message,
                    products=format_products([line]),
                    model_verdict=(
                        f"{row.undelivered_type}：{row.undelivered_reason or ''}"
                    )[:500],
                    confidence=row.confidence,
                    human_correction="纳入处理（人工撤销拦截）",
                )
            )
            included += 1

        db.commit()

    return {
        "export_id": export_id,
        "included": included,
        "merged": merged,
        "created": created,
        "skipped": skipped,
    }


def get_export_summary(export_id: int) -> dict[str, Any]:
    """导出记录概要：快照值 + 当前实际单数，供导出前提示与复核页展示。"""
    with SessionLocal() as db:
        export = db.get(ExportRecord, export_id)
        if export is None:
            raise NotFoundError(f"导出记录不存在：{export_id}")

        task = db.scalars(
            select(ProcessTask).where(ProcessTask.import_batch_id == export.import_batch_id)
        ).first()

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
        undelivered_rows = int(
            db.scalar(
                select(func.count(UndeliveredOrder.undelivered_id)).where(
                    UndeliveredOrder.export_id == export.export_id,
                    UndeliveredOrder.undelivered_status == OrderStatus.PENDING.value,
                )
            ) or 0
        )

        return {
            "export_id": export.export_id,
            "import_batch_id": export.import_batch_id,
            "task_status": task.status if task else TaskStatus.FAILED.value,
            "exported_at": export.exported_at,
            "operator": export.operator,
            "processed_orders": processed_orders,
            "undelivered_orders": undelivered_orders,
            "undelivered_rows": undelivered_rows,
            "snapshot_exported_orders": export.exported_order_count,
            "snapshot_undelivered_orders": export.undelivered_order_count,
            "processed_table_id": export.processed_table_id,
            "undelivered_table_id": export.undelivered_table_id,
        }


def list_undelivered(export_id: int, status: str | None = None) -> dict[str, Any]:
    """未发货列表（复核抽屉）：按导出记录查询，可按状态过滤。"""
    if status is not None and status not in OrderStatus.values():
        raise BusinessError(
            f"非法状态 {status!r}，可选值：{'、'.join(OrderStatus.values())}"
        )

    with SessionLocal() as db:
        export = db.get(ExportRecord, export_id)
        if export is None:
            raise NotFoundError(f"导出记录不存在：{export_id}")

        stmt = (
            select(UndeliveredOrder)
            .where(UndeliveredOrder.export_id == export_id)
            .order_by(UndeliveredOrder.undelivered_id)
        )
        if status is not None:
            stmt = stmt.where(UndeliveredOrder.undelivered_status == status)
        rows = db.scalars(stmt).all()

        items = []
        for row in rows:
            basis = row.decision_basis if isinstance(row.decision_basis, dict) else {}
            severity = basis.get("severity")
            if row.undelivered_type == UndeliveredType.ADDRESS.value and not severity:
                severity = "warning"
            thought = basis.get("thought")
            if not thought and isinstance(basis.get("basis"), dict):
                thought = basis["basis"].get("rationale")
            items.append(
                {
                    "undelivered_id": row.undelivered_id,
                    "order_no": row.order_no,
                    "product_name": row.product_name,
                    "product_model": row.product_model,
                    "quantity": row.quantity,
                    "undelivered_type": row.undelivered_type,
                    "undelivered_reason": row.undelivered_reason,
                    "reply_script": row.reply_script,
                    "confidence": (
                        float(row.confidence) if row.confidence is not None else None
                    ),
                    "undelivered_status": row.undelivered_status,
                    "severity": severity,
                    "buyer_message": row.buyer_message,
                    "thought": thought,
                }
            )

    return {"export_id": export_id, "items": items}
