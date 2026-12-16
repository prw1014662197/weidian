"""店铺商品库导入服务（Excel → shop_product 批量 Upsert）。

支持列名：
- 商品ID、型号ID（必填）
- 商品标题、商品型号、商品类型、预计完工月份（可选）
"""

from __future__ import annotations

import io
import logging
import re
import unicodedata
from datetime import date, datetime
from typing import Any

from openpyxl import load_workbook
from sqlalchemy import func, select
from sqlalchemy.dialects.mysql import insert as mysql_insert

from app.core.db import SessionLocal
from app.core.errors import BusinessError, NotFoundError
from app.models import ShopProduct

logger = logging.getLogger(__name__)

MAX_PRODUCT_ROWS = 10000

_HEADER_ALIASES: dict[str, list[str]] = {
    "product_id": [
        "商品ID", "商品id", "商品编号", "本店商品ID", "product_id", "productid",
    ],
    "model_id": [
        "型号ID", "型号id", "SKU ID", "SKU编号", "SKU_ID", "sku",
        "规格ID", "model_id", "modelid",
    ],
    "product_title": [
        "商品标题", "标题", "商品名称", "product_title", "producttitle",
    ],
    "product_model": [
        "商品型号", "型号", "规格", "product_model", "productmodel",
    ],
    "product_type": [
        "商品类型", "类型", "商品属性", "product_type", "producttype", "type",
    ],
    "expected_finish_month": [
        "预计完工月份", "预计完工时间", "完工月份", "预计工期",
        "expected_finish_month", "finish_month",
    ],
}

_FIELD_LABELS = {
    "product_id": "商品ID",
    "model_id": "型号ID",
    "product_title": "商品标题",
    "product_model": "商品型号",
    "product_type": "商品类型",
    "expected_finish_month": "预计完工月份",
}

_ALIAS_INDEX: dict[str, str] = {}


def _normalize(value: Any) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).strip().replace("\ufeff", "")
    text = re.sub(r"[（(][^）)]*[）)]", "", text)
    text = text.replace("（", "(").replace("）", ")").replace("：", ":")
    for char in (" ", "_", "/", "\\", "-", "(", ")", ":", "#", "*", "·", ".", "、"):
        text = text.replace(char, "")
    return text.lower()


for _field, _aliases in _HEADER_ALIASES.items():
    for _alias in _aliases:
        _ALIAS_INDEX[_normalize(_alias)] = _field


def _text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    text = str(value).strip()
    return text or None


def _normalize_type(value: Any) -> str | None:
    text = _text(value)
    if not text:
        return None
    lower = text.lower()
    if "预售" in text or "presale" in lower or "pre-sale" in lower:
        return "预售"
    if "现货" in text or "stock" in lower:
        return "现货"
    return text


def _normalize_month(value: Any) -> str | None:
    if value is None or value == "":
        return None
    if isinstance(value, (datetime, date)):
        return f"{value.year:04d}-{value.month:02d}"
    text = str(value).strip()
    match = re.search(r"(\d{4})\D{0,4}(\d{1,2})", text)
    if match:
        month = int(match.group(2))
        if 1 <= month <= 12:
            return f"{int(match.group(1)):04d}-{month:02d}"
    return text[:20] or None


def _build_header_map(headers: list[str]) -> tuple[dict[str, int], list[str]]:
    mapping: dict[str, int] = {}
    ignored: list[str] = []
    for index, header in enumerate(headers):
        raw = str(header).strip() if header is not None else ""
        if not raw:
            continue
        field = _ALIAS_INDEX.get(_normalize(raw))
        if field is None:
            ignored.append(raw)
        elif field not in mapping:
            mapping[field] = index
    return mapping, ignored


def _read_rows(content: bytes) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    try:
        workbook = load_workbook(io.BytesIO(content), data_only=True)
    except Exception as exc:  # noqa: BLE001
        raise BusinessError("无法解析 Excel，请确认文件是有效的 .xlsx") from exc

    try:
        sheet = workbook.active
        if sheet is None:
            raise BusinessError("Excel 中没有可读取的工作表")

        all_rows = list(sheet.iter_rows(values_only=True))
        header_index = None
        single_cell_index = None
        for index, row in enumerate(all_rows[:10]):
            non_empty = [
                cell for cell in (row or ())
                if cell is not None and str(cell).strip()
            ]
            if len(non_empty) >= 2:
                header_index = index
                break
            if non_empty and single_cell_index is None:
                single_cell_index = index
        if header_index is None:
            header_index = single_cell_index
        if header_index is None:
            raise BusinessError("Excel 是空文件")

        headers = [
            str(cell).strip() if cell is not None else ""
            for cell in (all_rows[header_index] or ())
        ]
        mapping, ignored = _build_header_map(headers)

        if "product_id" not in mapping:
            available = "、".join(header for header in headers if header) or "（空）"
            raise BusinessError(
                "缺少必需表头：商品ID。当前表头：" + available[:200]
            )
        if "model_id" not in mapping:
            available = "、".join(header for header in headers if header) or "（空）"
            raise BusinessError(
                "缺少必需表头：型号ID（SKU ID）。当前表头：" + available[:200]
            )

        rows_by_key: dict[tuple[str, str], dict[str, Any]] = {}
        skipped = 0
        for values in all_rows[header_index + 1:]:
            if values is None or all(
                value is None or str(value).strip() == "" for value in values
            ):
                continue

            def cell(field: str) -> Any:
                index = mapping.get(field)
                return values[index] if index is not None and index < len(values) else None

            product_id = _text(cell("product_id"))
            model_id = _text(cell("model_id"))
            if not product_id or not model_id:
                skipped += 1
                continue

            rows_by_key[(product_id, model_id)] = {
                "商品ID": product_id,
                "型号ID": model_id,
                "商品标题": _text(cell("product_title")),
                "商品型号": _text(cell("product_model")),
                "商品类型": _normalize_type(cell("product_type")),
                "预计完工月份": _normalize_month(cell("expected_finish_month")),
            }
            if len(rows_by_key) > MAX_PRODUCT_ROWS:
                raise BusinessError(
                    f"单次最多导入 {MAX_PRODUCT_ROWS} 条商品，请拆分文件后重试"
                )

        if not rows_by_key:
            raise BusinessError("Excel 中没有有效商品行（商品ID/型号ID 为空）")

        fields = [_FIELD_LABELS[field] for field in mapping]
        return list(rows_by_key.values()), fields, ignored[:50]
    finally:
        workbook.close()


def import_products(filename: str, content: bytes) -> dict[str, Any]:
    """导入/更新店铺商品库（按 商品ID + 型号ID Upsert）。"""
    if not filename.lower().endswith(".xlsx"):
        raise BusinessError("仅支持 .xlsx 文件")
    if not content:
        raise BusinessError("上传文件为空")
    if len(content) > 30 * 1024 * 1024:
        raise BusinessError("文件超过 30MB，请拆分后再上传")

    rows, fields, ignored = _read_rows(content)

    table = ShopProduct.__table__
    with SessionLocal() as db:
        stmt = mysql_insert(table).values(rows)
        stmt = stmt.on_duplicate_key_update(
            {
                # 本次没提供的空值不覆盖历史数据
                "商品标题": func.coalesce(
                    stmt.inserted.商品标题, table.c["商品标题"]
                ),
                "商品型号": func.coalesce(
                    stmt.inserted.商品型号, table.c["商品型号"]
                ),
                "商品类型": func.coalesce(
                    stmt.inserted.商品类型, table.c["商品类型"]
                ),
                "预计完工月份": func.coalesce(
                    stmt.inserted.预计完工月份, table.c["预计完工月份"]
                ),
            }
        )
        result = db.execute(stmt)
        db.commit()

    logger.info(
        "商品库导入完成：%d 行（去重后），影响行数 %s，字段 %s",
        len(rows),
        result.rowcount,
        fields,
    )
    return {
        "rows": len(rows),
        "affected": int(result.rowcount or 0),
        "fields": fields,
        "ignored_headers": ignored,
    }


def _product_item(product: ShopProduct) -> dict[str, Any]:
    return {
        "id": product.id,
        "product_id": product.product_id,
        "product_title": product.product_title,
        "product_model": product.product_model,
        "model_id": product.model_id,
        "product_type": product.product_type,
        "can_ship": bool(product.can_ship),
        "arrival_time": product.arrival_time,
        "expected_finish_month": product.expected_finish_month,
    }


def list_products() -> dict[str, Any]:
    """商品配置中心：返回全部商品。"""
    with SessionLocal() as db:
        products = db.scalars(
            select(ShopProduct).order_by(ShopProduct.id)
        ).all()
        items = [_product_item(product) for product in products]
    return {"items": items}


def _normalize_arrival(value: str | None) -> str | None:
    if value is None or str(value).strip() == "":
        return None
    normalized = _normalize_month(value)
    if not normalized or not re.match(r"^\d{4}-\d{2}$", normalized):
        raise BusinessError("arrival_time 格式应为 YYYY-MM，例如 2026-05")
    return normalized


def update_product_config(
    product_pk: int, can_ship: bool, arrival_time: str | None
) -> dict[str, Any]:
    """更新单个商品的可发货开关与预计到货时间。"""
    with SessionLocal() as db:
        product = db.get(ShopProduct, product_pk)
        if product is None:
            raise NotFoundError(f"商品不存在：{product_pk}")
        product.can_ship = bool(can_ship)
        product.arrival_time = _normalize_arrival(arrival_time)
        db.commit()
        return _product_item(product)
