"""处理后订单“商品”字符串的统一拼装函数。

node_generating（首次生成处理结果）与 review_service（复核纳入/重拼）必须共用
这里的函数，保证格式 100% 一致：
- 有型号：`商品名称(型号)*件数`
- 无型号：`商品名称*件数`
- 多行用英文逗号 `,` 分隔
- product_name 为空的行跳过并记录 WARN 日志，不产出空片段/空商品列
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)


def build_line_dict(
    *,
    raw_order_id: Any = None,
    product_name: Any = None,
    product_model: Any = None,
    quantity: Any = 1,
    product_id: Any = None,
    sku_id: Any = None,
    **extra: Any,
) -> dict[str, Any]:
    """构造统一键名的商品行字典。

    核心键固定为：raw_order_id / product_name / product_model / quantity /
    product_id / sku_id；flags、undelivered_ids 等业务字段通过 extra 透传。
    node_generating 与复核纳入都通过本函数构造行，避免字段漏赋值/键名漂移。
    """
    line: dict[str, Any] = {
        "raw_order_id": raw_order_id,
        "product_name": product_name,
        "product_model": product_model,
        "quantity": quantity,
        "product_id": product_id,
        "sku_id": sku_id,
    }
    line.update(extra)
    return line


def format_product_line(line: dict[str, Any]) -> str:
    """拼装单行商品字符串；product_name 为空/非法时返回空串并记 WARN。"""
    if not isinstance(line, dict):
        logger.warning("商品行不是字典对象，已跳过：%r", line)
        return ""

    name = str(line.get("product_name") or "").strip()
    if not name:
        logger.warning(
            "商品行 product_name 为空，已跳过：raw_order_id=%s product_model=%r quantity=%r",
            line.get("raw_order_id"),
            line.get("product_model"),
            line.get("quantity"),
        )
        return ""

    model = str(line.get("product_model") or "").strip()
    raw_quantity = line.get("quantity", 1)
    try:
        quantity = int(raw_quantity)
    except (TypeError, ValueError):
        logger.warning(
            "商品行件数非法，已跳过：product_name=%r quantity=%r",
            name,
            raw_quantity,
        )
        return ""
    if quantity <= 0:
        logger.warning(
            "商品行件数 <= 0，已跳过：product_name=%r quantity=%r",
            name,
            raw_quantity,
        )
        return ""

    if model:
        return f"{name}({model})*{quantity}"
    return f"{name}*{quantity}"


def format_products(lines: list[dict[str, Any]] | None) -> str:
    """拼装多行商品字符串；跳过 product_name 为空的行并记 WARN。"""
    parts: list[str] = []
    for line in lines or []:
        part = format_product_line(line)
        if part:
            parts.append(part)
    return ",".join(parts)


__all__ = ["build_line_dict", "format_product_line", "format_products"]
