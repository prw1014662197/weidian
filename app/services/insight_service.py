"""智能问数服务（只读 + 预设分析看板）。

边界（死命令）：
- 只读取某一条已完成导出记录的 processed_order / undelivered_order（按 export_id 过滤）；
- 不碰 raw_order 做复杂分析，不碰处理中任务，不修改任何业务表；
- 每次 /ask 最多写一条 operation_log(stage="智能问数") 审计；
- 大模型只负责“自然语言 → query_plan JSON”，不生成 SQL、不执行写操作、不编造数字；
- 所有数字由本模块聚合计算，answer 由模板按计算结果生成。

口径说明：
- 总单数：processed_order 与 undelivered_order 的订单号并集去重；
- 未发货单数：未发货表中 未发订单状态=未处理 的去重订单号；
- 拦截率：存在未发货记录的去重订单号 / 总单数（含已纳入等全部状态）；
- 拦截分布：按未发货行的 未发类型 统计去重订单号（全部状态）；
- 预售占比：存在 未发类型=拆单 的订单号 / 总单数；
- 地区：解析订单收货地址的省/市，解析不出归“未知”；
- AI 赠品：读取 processed_order.追加记录(append_log)/原始商品快照，不修改数据。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime
from itertools import product
from typing import Any

from sqlalchemy import select

from app.agents import (
    INSIGHT_DIMENSIONS,
    INSIGHT_FILTER_FIELDS,
    INSIGHT_METRICS,
    parse_insight_question,
)
from app.core.config import get_settings
from app.core.constants import LogLevel, TaskStatus
from app.core.db import SessionLocal
from app.core.errors import BusinessError, NotFoundError, ServiceUnavailableError
from app.core.llm import LLMError
from app.core.redis import get_redis
from app.models import (
    ExportRecord,
    MisjudgeSample,
    OperationLog,
    ProcessTask,
    ProcessedOrder,
    UndeliveredOrder,
)

logger = logging.getLogger(__name__)
settings = get_settings()

INSIGHT_CACHE_TTL_SECONDS = 300
UNDELIVERED_TYPES = ("地址", "留言", "拆单", "存疑")
SORT_METRICS = ("count", "quantity", "order_count")

_UNDELIVERED_SCOPED_METRICS = {
    "undelivered_orders",
    "included_orders",
    "undelivered_by_type",
    "low_confidence_orders",
    "undelivered_reason_top",
    "misjudge_samples",
}
_PROCESSED_SCOPED_METRICS = {
    "processed_orders",
    "merged_orders",
    "top_products_by_qty",
    "top_products_by_orders",
    "gift_batches",
    "gift_total_items",
    "revoked_orders",
}


# =============================================================================
# 数据结构与基础解析
# =============================================================================
@dataclass
class RowCtx:
    undelivered_id: int
    order_no: str
    undelivered_type: str
    status: str
    reason: str
    confidence: float | None
    low_confidence_flag: bool
    address: str
    province: str
    city: str
    product_name: str
    product_model: str
    order_status: str
    decision_basis: dict[str, Any]


@dataclass
class OrderCtx:
    order_no: str
    processed_id: int | None
    lines: list[dict[str, Any]]
    address: str
    province: str
    city: str
    undelivered: list[RowCtx]
    gift_batch_ids: frozenset[str]
    gift_unnamed_batches: int
    gift_total_items: int
    gift_revoked: bool


@dataclass
class InsightContext:
    export_id: int
    import_batch_id: int
    orders: list[OrderCtx]
    orders_by_no: dict[str, OrderCtx]
    rows: list[RowCtx]
    misjudge_sample_undelivered_ids: list[int]


_MUNICIPALITIES = ("北京市", "上海市", "天津市", "重庆市")
_PROVINCE_RE = re.compile(r"^(.{2,12}?(?:特别行政区|自治区|省))")
_CITY_RE = re.compile(r"^(.{2,12}?(?:自治州|地区|盟|市))")
_PAREN_OPEN = {"(": ")", "（": "）"}
_PAREN_CLOSE = {")": "(", "）": "（"}


def _parse_region(address: Any) -> tuple[str, str]:
    """从中文地址解析省/市；解析不出归“未知”。"""
    text = re.sub(r"\s+", "", str(address or ""))
    if not text:
        return "未知", "未知"

    for municipality in _MUNICIPALITIES:
        if text.startswith(municipality):
            return municipality, municipality

    province = "未知"
    rest = text
    match = _PROVINCE_RE.match(text)
    if match:
        province = match.group(1)
        rest = text[len(province):]

    city = "未知"
    city_match = _CITY_RE.match(rest)
    if city_match:
        city = city_match.group(1)
    elif province == "未知":
        city_match = _CITY_RE.match(text)
        if city_match:
            city = city_match.group(1)
    return province, city


def _split_full_product_name(text: str) -> tuple[str, str]:
    """把 `商品名称(型号)` / `商品名称（型号）` 拆开；支持嵌套括号。"""
    name = str(text or "").strip()
    if not name or name[-1] not in _PAREN_CLOSE:
        return name, ""
    stack: list[str] = []
    open_index = -1
    for index in range(len(name) - 1, -1, -1):
        char = name[index]
        if char in _PAREN_CLOSE:
            stack.append(_PAREN_CLOSE[char])
        elif char in _PAREN_OPEN:
            if stack and stack[-1] == char:
                stack.pop()
                if not stack:
                    open_index = index
                    break
            else:
                return name, ""
    if open_index > 0 and not stack:
        return name[:open_index].strip(), name[open_index + 1:-1].strip()
    return name, ""


def _parse_products_string(text: str) -> list[dict[str, Any]]:
    lines: list[dict[str, Any]] = []
    for part in str(text or "").split(","):
        part = part.strip()
        if not part or "*" not in part:
            continue
        head, qty_text = part.rsplit("*", 1)
        qty_text = qty_text.strip()
        if not qty_text.isdigit():
            continue
        name, model = _split_full_product_name(head)
        if not name and not model:
            continue
        lines.append(
            {
                "product_name": name,
                "product_model": model,
                "quantity": int(qty_text),
            }
        )
    return lines


def _is_gift_line(line: dict[str, Any]) -> bool:
    if line.get("is_gift") or line.get("source") == "ai_append":
        return True
    flags = line.get("flags")
    return isinstance(flags, list) and "AI追加赠品" in flags


def _raw_product_lines(processed: ProcessedOrder) -> list[dict[str, Any]]:
    if isinstance(processed.product_lines, list):
        return [dict(line) for line in processed.product_lines if isinstance(line, dict)]
    return _parse_products_string(processed.products or "")


def _processed_sale_lines(processed: ProcessedOrder) -> list[dict[str, Any]]:
    """processed_order 的非赠品行，统一输出 full_name/quantity。"""
    result: list[dict[str, Any]] = []
    for line in _raw_product_lines(processed):
        if _is_gift_line(line):
            continue
        name = str(line.get("product_name") or "").strip()
        if not name:
            continue
        model = str(line.get("product_model") or "").strip()
        try:
            quantity = int(line.get("quantity") or 0)
        except (TypeError, ValueError):
            quantity = 0
        if quantity <= 0:
            continue
        result.append(
            {
                "product_name": name,
                "product_model": model,
                "full_name": f"{name}({model})" if model else name,
                "quantity": quantity,
            }
        )
    return result


def _extract_gift_info(processed: ProcessedOrder) -> tuple[frozenset[str], int, int, bool]:
    """(批次ID集合, 无名批次数, 赠品总件数, 是否已撤销)。"""
    log = processed.append_log if isinstance(processed.append_log, list) else []
    batch_ids: set[str] = set()
    unnamed = 0
    total_items = 0
    for entry in log:
        if not isinstance(entry, dict):
            continue
        batch_id = str(entry.get("batch_id") or "").strip()
        if batch_id:
            batch_ids.add(batch_id)
        else:
            unnamed += 1
        for change in entry.get("changes") or []:
            if not isinstance(change, dict):
                continue
            for item in change.get("added_items") or []:
                if not isinstance(item, dict):
                    continue
                try:
                    total_items += int(item.get("quantity") or 0)
                except (TypeError, ValueError):
                    continue

    if not log:
        gift_lines = [
            line for line in _raw_product_lines(processed) if _is_gift_line(line)
        ]
        if gift_lines:
            for line in gift_lines:
                try:
                    total_items += int(line.get("quantity") or 0)
                except (TypeError, ValueError):
                    continue
            unnamed += 1

    revoked = processed.original_products_snapshot is not None and not log
    return frozenset(batch_ids), unnamed, total_items, revoked


def _gift_stats_from_orders(orders: list[OrderCtx]) -> dict[str, int]:
    batch_ids: set[str] = set()
    unnamed = 0
    total_items = 0
    revoked = 0
    for order in orders:
        batch_ids.update(order.gift_batch_ids)
        unnamed += order.gift_unnamed_batches
        total_items += order.gift_total_items
        if order.gift_revoked:
            revoked += 1
    batches = len(batch_ids) + unnamed
    if batches == 0 and total_items > 0:
        batches = 1
    return {
        "batches": batches,
        "total_items": total_items,
        "revoked_orders": revoked,
    }


# =============================================================================
# 读取导出记录上下文
# =============================================================================
def _load_context(export_id: int) -> InsightContext:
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
                f"导出记录 {export_id} 关联任务尚未完成，暂不支持智能问数"
            )

        processed_rows = list(
            db.scalars(
                select(ProcessedOrder)
                .where(ProcessedOrder.export_id == export_id)
                .order_by(ProcessedOrder.processed_id)
            ).all()
        )
        undelivered_rows = list(
            db.scalars(
                select(UndeliveredOrder)
                .where(UndeliveredOrder.export_id == export_id)
                .order_by(UndeliveredOrder.undelivered_id)
            ).all()
        )
        sample_ids = [
            int(row[0])
            for row in db.execute(
                select(MisjudgeSample.undelivered_id)
                .join(
                    UndeliveredOrder,
                    UndeliveredOrder.undelivered_id == MisjudgeSample.undelivered_id,
                )
                .where(UndeliveredOrder.export_id == export_id)
            ).all()
        ]

        threshold = float(settings.LOW_CONFIDENCE_THRESHOLD)
        rows: list[RowCtx] = []
        for row in undelivered_rows:
            confidence = float(row.confidence) if row.confidence is not None else None
            basis = row.decision_basis if isinstance(row.decision_basis, dict) else {}
            low_flag = bool(
                (confidence is not None and confidence < threshold)
                or basis.get("low_confidence")
                or row.undelivered_type == "存疑"
            )
            province, city = _parse_region(row.recipient_address)
            rows.append(
                RowCtx(
                    undelivered_id=row.undelivered_id,
                    order_no=row.order_no,
                    undelivered_type=row.undelivered_type or "未知",
                    status=row.undelivered_status or "未知",
                    reason=(row.undelivered_reason or "未知").strip() or "未知",
                    confidence=confidence,
                    low_confidence_flag=low_flag,
                    address=row.recipient_address or "",
                    province=province,
                    city=city,
                    product_name=(row.product_name or "").strip(),
                    product_model=(row.product_model or "").strip(),
                    order_status=(row.order_status or "未知").strip() or "未知",
                    decision_basis=basis,
                )
            )

        rows_by_order: dict[str, list[RowCtx]] = defaultdict(list)
        for row in rows:
            rows_by_order[row.order_no].append(row)

        processed_by_no = {row.order_no: row for row in processed_rows}
        order_nos = sorted(set(processed_by_no) | set(rows_by_order))

        orders: list[OrderCtx] = []
        for order_no in order_nos:
            processed = processed_by_no.get(order_no)
            linked_rows = rows_by_order.get(order_no, [])
            lines = _processed_sale_lines(processed) if processed is not None else []
            address = (
                (processed.recipient_address if processed is not None else None)
                or next((r.address for r in linked_rows if r.address), "")
            )
            province, city = _parse_region(address)
            if processed is not None:
                batch_ids, unnamed, total_items, revoked = _extract_gift_info(processed)
            else:
                batch_ids, unnamed, total_items, revoked = frozenset(), 0, 0, False
            orders.append(
                OrderCtx(
                    order_no=order_no,
                    processed_id=processed.processed_id if processed is not None else None,
                    lines=lines,
                    address=address,
                    province=province,
                    city=city,
                    undelivered=linked_rows,
                    gift_batch_ids=batch_ids,
                    gift_unnamed_batches=unnamed,
                    gift_total_items=total_items,
                    gift_revoked=revoked,
                )
            )

        return InsightContext(
            export_id=export_id,
            import_batch_id=export.import_batch_id,
            orders=orders,
            orders_by_no={item.order_no: item for item in orders},
            rows=rows,
            misjudge_sample_undelivered_ids=sample_ids,
        )


# =============================================================================
# 聚合工具
# =============================================================================
def _product_stats(orders: list[OrderCtx]) -> dict[str, dict[str, Any]]:
    stats: dict[str, dict[str, Any]] = {}
    for order in orders:
        for line in order.lines:
            full_name = line["full_name"]
            entry = stats.get(full_name)
            if entry is None:
                entry = {
                    "full_name": full_name,
                    "product_name": line["product_name"],
                    "product_model": line["product_model"],
                    "quantity": 0,
                    "order_nos": set(),
                }
                stats[full_name] = entry
            entry["quantity"] += int(line["quantity"])
            entry["order_nos"].add(order.order_no)
    return stats


def _product_rows(
    orders: list[OrderCtx],
    *,
    default_sort_key: str,
    plan: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    stats = _product_stats(orders)
    rows = [
        {
            "full_name": item["full_name"],
            "product_name": item["product_name"],
            "product_model": item["product_model"],
            "quantity": item["quantity"],
            "order_count": len(item["order_nos"]),
        }
        for item in stats.values()
    ]
    plan = plan or {}
    sort = plan.get("sort")
    if sort:
        sort_key = sort["metric"]
        if sort_key not in ("quantity", "order_count"):
            raise BusinessError(
                f"不支持该统计口径：sort.metric={sort_key}（商品维度仅支持 quantity/order_count）"
            )
        order = sort["order"]
    else:
        sort_key = default_sort_key
        order = "desc"
    rows.sort(
        key=lambda row: (float(row[sort_key]), row["full_name"]),
        reverse=(order == "desc"),
    )
    limit = plan.get("limit")
    if limit is not None:
        rows = rows[: int(limit)]
    elif plan:
        rows = rows[:5]
    return rows


def _count_items(counter: Counter) -> list[dict[str, Any]]:
    return [
        {"name": str(name), "count": int(count)}
        for name, count in counter.items()
    ]


def _sort_count_items(
    items: list[dict[str, Any]],
    plan: dict[str, Any] | None,
    *,
    default_limit: int,
) -> list[dict[str, Any]]:
    plan = plan or {}
    sort = plan.get("sort")
    if sort:
        if sort["metric"] != "count":
            raise BusinessError(
                f"不支持该统计口径：sort.metric={sort['metric']}（该指标仅支持 count）"
            )
        order = sort["order"]
    else:
        order = "desc"
    items = sorted(
        items,
        key=lambda item: (int(item["count"]), str(item["name"])),
        reverse=(order == "desc"),
    )
    limit = plan.get("limit")
    if limit is not None:
        return items[: int(limit)]
    return items[:default_limit]


def _order_regions(orders: list[OrderCtx]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    province_counter = Counter(order.province or "未知" for order in orders)
    city_counter = Counter(order.city or "未知" for order in orders)
    return _count_items(province_counter), _count_items(city_counter)


def _region_top_value(
    orders: list[OrderCtx], plan: dict[str, Any] | None
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    plan = plan or {}
    provinces, cities = _order_regions(orders)
    if plan.get("sort"):
        if plan["sort"]["metric"] != "count":
            raise BusinessError(
                f"不支持该统计口径：sort.metric={plan['sort']['metric']}（地区 Top 仅支持 count）"
            )
        order = plan["sort"]["order"]
        reverse = order == "desc"
        provinces = sorted(
            provinces,
            key=lambda item: (item["count"], item["name"]),
            reverse=reverse,
        )
        cities = sorted(
            cities,
            key=lambda item: (item["count"], item["name"]),
            reverse=reverse,
        )
    else:
        provinces = sorted(
            provinces, key=lambda item: (-item["count"], item["name"])
        )
        cities = sorted(cities, key=lambda item: (-item["count"], item["name"]))
    limit = int(plan.get("limit")) if plan.get("limit") is not None else 10
    provinces = provinces[:limit]
    cities = cities[:limit]
    table_rows = [
        {"dimension": "province", "name": item["name"], "count": item["count"]}
        for item in provinces
    ] + [
        {"dimension": "city", "name": item["name"], "count": item["count"]}
        for item in cities
    ]
    return {"provinces": provinces, "cities": cities}, table_rows


def _preset_product_list(
    orders: list[OrderCtx], sort_key: str, limit: int = 5
) -> list[dict[str, Any]]:
    return _product_rows(
        orders,
        default_sort_key=sort_key,
        plan={"limit": limit, "sort": {"metric": sort_key, "order": "desc"}},
    )


# =============================================================================
# 预设分析（GET /insight，不调模型）
# =============================================================================
def get_insight(export_id: int) -> dict[str, Any]:
    ctx = _load_context(export_id)
    processed_ctxs = [o for o in ctx.orders if o.processed_id is not None]

    pending_rows = [row for row in ctx.rows if row.status == "未处理"]
    included_rows = [row for row in ctx.rows if row.status == "已纳入"]
    total_orders = len(ctx.orders)
    intercepted_orders = len({row.order_no for row in ctx.rows})
    undelivered_orders = len({row.order_no for row in pending_rows})
    included_orders = len({row.order_no for row in included_rows})
    intercept_rate = (
        round(intercepted_orders / total_orders, 4) if total_orders else 0.0
    )

    by_type = {
        type_name: len(
            {
                row.order_no
                for row in ctx.rows
                if row.undelivered_type == type_name
            }
        )
        for type_name in UNDELIVERED_TYPES
    }

    split_order_nos = {
        row.order_no for row in ctx.rows if row.undelivered_type == "拆单"
    }
    presale_ratio = (
        round(len(split_order_nos) / total_orders, 4) if total_orders else 0.0
    )
    merged_orders = len([o for o in processed_ctxs if len(o.lines) >= 2])

    provinces, cities = _order_regions(ctx.orders)
    provinces = sorted(provinces, key=lambda x: (-x["count"], x["name"]))[:10]
    cities = sorted(cities, key=lambda x: (-x["count"], x["name"]))[:10]

    gift = _gift_stats_from_orders(processed_ctxs)

    low_conf_orders = len(
        {row.order_no for row in ctx.rows if row.low_confidence_flag}
    )
    doubt_orders = len(
        {
            row.order_no
            for row in ctx.rows
            if row.undelivered_type == "存疑"
        }
    )
    reason_counter = Counter(row.reason for row in ctx.rows)
    reason_top = sorted(
        _count_items(reason_counter),
        key=lambda item: (-item["count"], item["name"]),
    )[:5]
    misjudge_samples = len(ctx.misjudge_sample_undelivered_ids)

    return {
        "export_id": export_id,
        "overview": {
            "total_orders": total_orders,
            "processed_orders": len(processed_ctxs),
            "undelivered_orders": undelivered_orders,
            "intercept_rate": intercept_rate,
            "included_orders": included_orders,
        },
        "undelivered_by_type": by_type,
        "top_products_by_qty": _preset_product_list(processed_ctxs, "quantity"),
        "top_products_by_orders": _preset_product_list(processed_ctxs, "order_count"),
        "presale_ratio": presale_ratio,
        "merged_orders": merged_orders,
        "regions": {"provinces": provinces, "cities": cities},
        "gift": gift,
        "exceptions": {
            "low_confidence_orders": low_conf_orders,
            "doubt_orders": doubt_orders,
            "reason_top": reason_top,
            "misjudge_samples": misjudge_samples,
        },
        "generated_at": datetime.now(),
    }


# =============================================================================
# query_plan 校验
# =============================================================================
def _validate_plan(raw_plan: Any) -> dict[str, Any]:
    if not isinstance(raw_plan, dict):
        raise BusinessError("不支持该统计口径：plan 必须是对象")
    unknown_plan_keys = set(raw_plan) - {"metrics", "dimensions", "filters", "sort", "limit"}
    if unknown_plan_keys:
        raise BusinessError(
            f"不支持该统计口径：未知 plan 字段 {sorted(unknown_plan_keys)}"
        )

    metrics = raw_plan.get("metrics")
    if not isinstance(metrics, list) or not metrics:
        raise BusinessError("不支持该统计口径：metrics 不能为空")
    normalized_metrics: list[str] = []
    for metric in metrics:
        if not isinstance(metric, str) or metric not in INSIGHT_METRICS:
            raise BusinessError(f"不支持该统计口径：metric={metric}")
        if metric not in normalized_metrics:
            normalized_metrics.append(metric)

    dimensions = raw_plan.get("dimensions") or []
    if not isinstance(dimensions, list):
        raise BusinessError("不支持该统计口径：dimensions 必须是数组")
    normalized_dimensions: list[str] = []
    for dimension in dimensions:
        if not isinstance(dimension, str) or dimension not in INSIGHT_DIMENSIONS:
            raise BusinessError(f"不支持该统计口径：dimension={dimension}")
        if dimension not in normalized_dimensions:
            normalized_dimensions.append(dimension)

    raw_filters = raw_plan.get("filters") or []
    if not isinstance(raw_filters, list):
        raise BusinessError("不支持该统计口径：filters 必须是数组")
    filters: list[dict[str, Any]] = []
    for raw_filter in raw_filters:
        if not isinstance(raw_filter, dict):
            raise BusinessError("不支持该统计口径：filter 必须是对象")
        if set(raw_filter) - {"field", "operator", "value"}:
            raise BusinessError("不支持该统计口径：filter 存在未知字段")
        field = raw_filter.get("field")
        operator = raw_filter.get("operator")
        value = raw_filter.get("value")
        if (
            not isinstance(field, str)
            or field not in INSIGHT_FILTER_FIELDS
            or not isinstance(operator, str)
            or operator not in INSIGHT_FILTER_FIELDS[field]
        ):
            raise BusinessError(
                f"不支持该统计口径：filter {field} {operator}"
            )
        if field == "undelivered_type":
            if (
                not isinstance(value, list)
                or not value
                or any(
                    not isinstance(item, str) or item not in UNDELIVERED_TYPES
                    for item in value
                )
            ):
                raise BusinessError(
                    "不支持该统计口径：undelivered_type 仅支持 地址/留言/拆单/存疑"
                )
            normalized_value: Any = [str(item) for item in value]
        elif field in ("province", "city"):
            if not isinstance(value, str) or not value.strip():
                raise BusinessError(
                    f"不支持该统计口径：{field} 必须是非空字符串"
                )
            normalized_value = value.strip()
        elif field == "product_name":
            if not isinstance(value, str) or not value.strip():
                raise BusinessError(
                    "不支持该统计口径：product_name 必须是非空字符串"
                )
            normalized_value = value.strip()
        else:  # confidence
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not (0 <= float(value) <= 1)
            ):
                raise BusinessError(
                    "不支持该统计口径：confidence 必须是 0~1 的数字"
                )
            normalized_value = float(value)
        filters.append(
            {"field": field, "operator": operator, "value": normalized_value}
        )

    sort = raw_plan.get("sort")
    normalized_sort: dict[str, str] | None = None
    if sort is not None:
        if (
            not isinstance(sort, dict)
            or set(sort) != {"metric", "order"}
        ):
            raise BusinessError(
                "不支持该统计口径：sort 必须为 {metric, order}"
            )
        sort_metric = sort.get("metric")
        sort_order = sort.get("order")
        if sort_metric not in SORT_METRICS:
            raise BusinessError(
                f"不支持该统计口径：sort.metric={sort_metric}"
            )
        if sort_order not in ("asc", "desc"):
            raise BusinessError(
                f"不支持该统计口径：sort.order={sort_order}"
            )
        normalized_sort = {"metric": sort_metric, "order": sort_order}

    limit = raw_plan.get("limit")
    if limit is not None:
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or not (1 <= limit <= 50)
        ):
            raise BusinessError(
                "不支持该统计口径：limit 必须是 1~50 的整数"
            )

    return {
        "metrics": normalized_metrics,
        "dimensions": normalized_dimensions,
        "filters": filters,
        "sort": normalized_sort,
        "limit": limit,
    }


# =============================================================================
# 过滤、维度聚合与指标计算
# =============================================================================
def _order_matches_filters(order: OrderCtx, filters: list[dict[str, Any]]) -> bool:
    for item in filters:
        field = item["field"]
        value = item["value"]
        if field == "province":
            if order.province != str(value):
                return False
        elif field == "city":
            if order.city != str(value):
                return False
        elif field == "product_name":
            needle = str(value)
            matched = any(
                needle in line["product_name"] or needle in line["full_name"]
                for line in order.lines
            ) or any(needle in row.product_name for row in order.undelivered)
            if not matched:
                return False
        elif field == "undelivered_type":
            allowed = {str(v) for v in value}
            if not any(row.undelivered_type in allowed for row in order.undelivered):
                return False
        elif field == "confidence":
            threshold = float(value)
            if not any(
                row.confidence is not None and row.confidence < threshold
                for row in order.undelivered
            ):
                return False
    return True


def _row_matches_filters(row: RowCtx, filters: list[dict[str, Any]]) -> bool:
    for item in filters:
        field = item["field"]
        value = item["value"]
        if field == "province":
            if row.province != str(value):
                return False
        elif field == "city":
            if row.city != str(value):
                return False
        elif field == "product_name":
            if str(value) not in row.product_name:
                return False
        elif field == "undelivered_type":
            allowed = {str(v) for v in value}
            if row.undelivered_type not in allowed:
                return False
        elif field == "confidence":
            threshold = float(value)
            if row.confidence is None or not (row.confidence < threshold):
                return False
    return True


def _dimension_value_order(order: OrderCtx, dimension: str) -> list[str]:
    if dimension == "province":
        return [order.province or "未知"]
    if dimension == "city":
        return [order.city or "未知"]
    if dimension == "undelivered_type":
        values = sorted({row.undelivered_type for row in order.undelivered})
        return values or ["未知"]
    if dimension == "product_name":
        values = sorted({line["product_name"] for line in order.lines})
        return values or ["未知"]
    if dimension == "product_model":
        values = sorted(
            {line["product_model"] or "未知" for line in order.lines}
        )
        return values or ["未知"]
    if dimension == "order_status":
        values = sorted({row.order_status for row in order.undelivered})
        return values or ["未知"]
    return ["未知"]


def _dimension_value_row(row: RowCtx, dimension: str) -> str:
    if dimension == "province":
        return row.province or "未知"
    if dimension == "city":
        return row.city or "未知"
    if dimension == "undelivered_type":
        return row.undelivered_type
    if dimension == "product_name":
        return row.product_name or "未知"
    if dimension == "product_model":
        return row.product_model or "未知"
    if dimension == "order_status":
        return row.order_status or "未知"
    return "未知"


def _dimension_table(
    plan: dict[str, Any],
    orders: list[OrderCtx],
) -> list[dict[str, Any]]:
    dims = plan["dimensions"]
    first_metric = plan["metrics"][0]
    if first_metric in _UNDELIVERED_SCOPED_METRICS:
        rows = plan.get("_filtered_rows", [])
        groups: dict[tuple[str, ...], set[str]] = defaultdict(set)
        for row in rows:
            key = tuple(_dimension_value_row(row, dim) for dim in dims)
            groups[key].add(row.order_no)
    else:
        if first_metric in _PROCESSED_SCOPED_METRICS:
            source_orders = [o for o in orders if o.processed_id is not None]
        else:
            source_orders = orders
        groups = defaultdict(set)
        for order in source_orders:
            value_lists = [_dimension_value_order(order, dim) for dim in dims]
            for combo in product(*value_lists):
                groups[tuple(combo)].add(order.order_no)

    result = []
    for combo, order_nos in groups.items():
        row = {dim: value for dim, value in zip(dims, combo)}
        row["count"] = len(order_nos)
        result.append(row)

    sort = plan.get("sort")
    if sort and sort["metric"] != "count":
        raise BusinessError(
            f"不支持该统计口径：sort.metric={sort['metric']}（维度明细仅支持 count）"
        )
    order_dir = sort["order"] if sort else "desc"
    result.sort(
        key=lambda row: (
            int(row["count"]),
            tuple(str(row[dim]) for dim in dims),
        ),
        reverse=(order_dir == "desc"),
    )
    limit = plan.get("limit")
    limit_value = int(limit) if limit is not None else 10
    return result[:limit_value]


def _compute_metric(
    metric: str,
    ctx: InsightContext,
    plan: dict[str, Any],
    *,
    filtered_orders: list[OrderCtx],
    filtered_processed: list[OrderCtx],
    filtered_rows: list[RowCtx],
) -> tuple[Any, list[dict[str, Any]] | None]:
    if metric == "total_orders":
        return len(filtered_orders), None

    if metric == "processed_orders":
        return len(filtered_processed), None

    if metric == "undelivered_orders":
        return (
            len(
                {
                    row.order_no
                    for row in filtered_rows
                    if row.status == "未处理"
                }
            ),
            None,
        )

    if metric == "included_orders":
        return (
            len(
                {
                    row.order_no
                    for row in filtered_rows
                    if row.status == "已纳入"
                }
            ),
            None,
        )

    if metric == "intercept_rate":
        total = len(filtered_orders)
        intercepted = sum(1 for order in filtered_orders if order.undelivered)
        return (round(intercepted / total, 4) if total else 0.0), None

    if metric == "undelivered_by_type":
        counts = {
            type_name: len(
                {
                    row.order_no
                    for row in filtered_rows
                    if row.undelivered_type == type_name
                }
            )
            for type_name in UNDELIVERED_TYPES
        }
        table_rows = sorted(
            [
                {"type": name, "name": name, "count": count}
                for name, count in counts.items()
            ],
            key=lambda item: (-item["count"], item["name"]),
        )
        table_rows = _sort_count_items(table_rows, plan, default_limit=4)
        return counts, table_rows

    if metric in ("top_products_by_qty", "top_products_by_orders"):
        default_key = (
            "quantity" if metric == "top_products_by_qty" else "order_count"
        )
        rows = _product_rows(
            filtered_processed,
            default_sort_key=default_key,
            plan=plan,
        )
        return rows, rows

    if metric == "presale_ratio":
        numerator = len(
            {
                row.order_no
                for row in filtered_rows
                if row.undelivered_type == "拆单"
            }
        )
        denominator = len(filtered_orders)
        return (round(numerator / denominator, 4) if denominator else 0.0), None

    if metric == "merged_orders":
        return (
            len([o for o in filtered_processed if len(o.lines) >= 2]),
            None,
        )

    if metric == "region_top":
        value, table_rows = _region_top_value(filtered_orders, plan)
        return value, table_rows

    if metric == "gift_batches":
        return _gift_stats_from_orders(filtered_processed)["batches"], None

    if metric == "gift_total_items":
        return _gift_stats_from_orders(filtered_processed)["total_items"], None

    if metric == "revoked_orders":
        return _gift_stats_from_orders(filtered_processed)["revoked_orders"], None

    if metric == "low_confidence_orders":
        return (
            len(
                {
                    row.order_no
                    for row in filtered_rows
                    if row.low_confidence_flag
                }
            ),
            None,
        )

    if metric == "undelivered_reason_top":
        counter = Counter(row.reason for row in filtered_rows)
        rows = _count_items(counter)
        rows = _sort_count_items(rows, plan, default_limit=5)
        return rows, rows

    if metric == "misjudge_samples":
        row_ids = {row.undelivered_id for row in filtered_rows}
        count = sum(
            1
            for undelivered_id in ctx.misjudge_sample_undelivered_ids
            if undelivered_id in row_ids
        )
        return count, None

    raise BusinessError(f"不支持该统计口径：metric={metric}")


def _execute_plan(
    ctx: InsightContext, plan: dict[str, Any]
) -> tuple[dict[str, Any], list[dict[str, Any]] | None]:
    filters = plan["filters"]
    filtered_orders = [
        order for order in ctx.orders if _order_matches_filters(order, filters)
    ]
    filtered_processed = [
        order for order in filtered_orders if order.processed_id is not None
    ]
    filtered_rows = [
        row for row in ctx.rows if _row_matches_filters(row, filters)
    ]

    metrics: dict[str, Any] = {}
    tables: dict[str, list[dict[str, Any]]] = {}
    for metric in plan["metrics"]:
        value, table_rows = _compute_metric(
            metric,
            ctx,
            plan,
            filtered_orders=filtered_orders,
            filtered_processed=filtered_processed,
            filtered_rows=filtered_rows,
        )
        metrics[metric] = value
        if table_rows is not None:
            tables[metric] = table_rows

    table: list[dict[str, Any]] | None = None
    if plan["dimensions"]:
        plan_for_dim = dict(plan)
        plan_for_dim["_filtered_rows"] = filtered_rows
        table = _dimension_table(plan_for_dim, filtered_orders)
    else:
        for metric in plan["metrics"]:
            if metric in tables:
                table = tables[metric]
                break

    return metrics, table


# =============================================================================
# 一句话结论（全部数字来自代码聚合结果）
# =============================================================================
def _format_product_list(rows: list[dict[str, Any]]) -> str:
    if not rows:
        return "暂无商品数据"
    return "、".join(
        f"{row['full_name']} {row['quantity']} 件（{row['order_count']} 单）"
        for row in rows
    )


def _build_answer(plan: dict[str, Any], metrics: dict[str, Any]) -> str:
    parts: list[str] = []
    for metric in plan["metrics"]:
        value = metrics.get(metric)
        if metric == "total_orders":
            parts.append(f"总单数为 {value} 单")
        elif metric == "processed_orders":
            parts.append(f"处理后订单为 {value} 单")
        elif metric == "undelivered_orders":
            parts.append(f"未发货订单为 {value} 单")
        elif metric == "intercept_rate":
            parts.append(f"拦截率为 {float(value) * 100:.1f}%")
        elif metric == "included_orders":
            parts.append(f"复核纳入为 {value} 单")
        elif metric == "undelivered_by_type":
            detail = "、".join(
                f"{name} {count} 单" for name, count in (value or {}).items()
            )
            parts.append(f"拦截分布：{detail}")
        elif metric == "top_products_by_qty":
            parts.append(f"按件数 Top 商品：{_format_product_list(value or [])}")
        elif metric == "top_products_by_orders":
            parts.append(f"按订单数 Top 商品：{_format_product_list(value or [])}")
        elif metric == "presale_ratio":
            parts.append(f"预售占比为 {float(value) * 100:.1f}%")
        elif metric == "merged_orders":
            parts.append(f"同单多件合并为 {value} 单")
        elif metric == "region_top":
            provinces = (value or {}).get("provinces") or []
            cities = (value or {}).get("cities") or []
            province_text = "、".join(
                f"{item['name']} {item['count']} 单" for item in provinces
            ) or "暂无"
            city_text = "、".join(
                f"{item['name']} {item['count']} 单" for item in cities
            ) or "暂无"
            parts.append(f"省份 Top：{province_text}；城市 Top：{city_text}")
        elif metric == "gift_batches":
            parts.append(f"AI 追加批次为 {value} 次")
        elif metric == "gift_total_items":
            parts.append(f"AI 追加赠品共 {value} 件")
        elif metric == "revoked_orders":
            parts.append(f"AI 追加撤销为 {value} 单")
        elif metric == "low_confidence_orders":
            parts.append(f"低置信度/存疑订单为 {value} 单")
        elif metric == "undelivered_reason_top":
            reason_text = (
                "、".join(
                    f"{item['name']}（{item['count']} 条）" for item in (value or [])
                )
                or "暂无"
            )
            parts.append(f"未发原因 Top：{reason_text}")
        elif metric == "misjudge_samples":
            parts.append(f"误判样本为 {value} 条")

    if not parts:
        return "查询完成。"
    prefix = "按当前筛选条件，" if plan.get("filters") else ""
    if plan.get("dimensions"):
        return prefix + "；".join(parts) + "（明细见表格）。"
    return prefix + "；".join(parts) + "。"


# =============================================================================
# 缓存与审计
# =============================================================================
def _normalize_question(question: str) -> str:
    return re.sub(r"\s+", " ", (question or "").strip()).lower()


def _cache_key(export_id: int, question: str) -> str:
    digest = hashlib.sha256(
        _normalize_question(question).encode("utf-8")
    ).hexdigest()
    prefix = settings.REDIS_KEY_PREFIX or ""
    return f"{prefix}insight:ask:{export_id}:{digest}"


def _cache_get(key: str) -> dict[str, Any] | None:
    try:
        raw = get_redis().get(key)
        if not raw:
            return None
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except Exception as exc:  # noqa: BLE001 - 缓存失败不影响主流程
        logger.warning("智能问数读取缓存失败：%s", exc)
        return None


def _cache_set(key: str, value: dict[str, Any]) -> None:
    try:
        get_redis().setex(
            key,
            INSIGHT_CACHE_TTL_SECONDS,
            json.dumps(value, ensure_ascii=False, default=str),
        )
    except Exception as exc:  # noqa: BLE001 - 缓存失败不影响主流程
        logger.warning("智能问数写入缓存失败：%s", exc)


def _write_audit(
    import_batch_id: int,
    export_id: int,
    question: str,
    plan: Any,
    cached: bool,
    elapsed_ms: float,
    *,
    answer: str | None = None,
    error: str | None = None,
) -> None:
    try:
        content = json.dumps(
            {
                "export_id": export_id,
                "question": question,
                "plan": plan,
                "cached": cached,
                "elapsed_ms": elapsed_ms,
                "answer": answer,
                "error": error,
            },
            ensure_ascii=False,
            default=str,
        )
        with SessionLocal() as db:
            db.add(
                OperationLog(
                    task_id=import_batch_id,
                    import_batch_id=import_batch_id,
                    stage="智能问数",
                    level=(
                        LogLevel.WARN.value if error else LogLevel.INFO.value
                    ),
                    content=content[:8000],
                )
            )
            db.commit()
    except Exception as exc:  # noqa: BLE001 - 审计失败不影响查询结果
        logger.warning("智能问数写入审计日志失败：%s", exc)


# =============================================================================
# POST /ask
# =============================================================================
def ask_insight(export_id: int, question: str) -> dict[str, Any]:
    q = (question or "").strip()
    if not q:
        raise BusinessError("问题不能为空")
    if len(q) > 500:
        raise BusinessError("问题过长（最多 500 字），请精简后重试")

    ctx = _load_context(export_id)
    started = time.perf_counter()
    audit_plan: Any = None
    cached_flag = False
    answer: str | None = None
    error_text: str | None = None

    try:
        cache_key = _cache_key(export_id, q)
        cached_payload = _cache_get(cache_key)
        if cached_payload is not None:
            cached_flag = True
            audit_plan = cached_payload.get("plan")
            answer = cached_payload.get("answer")
            cached_payload["cached"] = True
            cached_payload["question"] = q
            return cached_payload

        try:
            parsed = parse_insight_question(q)
        except LLMError as exc:
            logger.warning("智能问数 query_plan 解析失败：%s", exc)
            raise ServiceUnavailableError(
                f"智能问数解析失败，请稍后重试：{exc}"
            ) from exc
        except ValueError as exc:
            raise BusinessError(str(exc)) from exc

        audit_plan = parsed.get("plan") or {}
        if parsed["blocked"]:
            reason = parsed["block_reason"] or "不支持该统计口径"
            raise BusinessError(reason)

        plan = _validate_plan(parsed.get("plan"))
        audit_plan = plan

        metrics, table = _execute_plan(ctx, plan)
        answer = _build_answer(plan, metrics)
        result = {
            "export_id": export_id,
            "question": q,
            "answer": answer,
            "metrics": metrics,
            "table": table,
            "plan": plan,
            "cached": False,
        }
        _cache_set(cache_key, result)
        return result
    except BusinessError as exc:
        error_text = str(exc)
        raise
    except NotFoundError:
        raise
    except ServiceUnavailableError as exc:
        error_text = str(exc)
        raise
    except Exception as exc:  # noqa: BLE001 - 兜底并记录审计
        error_text = f"{type(exc).__name__}: {exc}"
        logger.exception("智能问数执行失败：export=%s", export_id)
        raise BusinessError(f"智能问数执行失败：{exc}") from exc
    finally:
        elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
        _write_audit(
            ctx.import_batch_id,
            export_id,
            q,
            audit_plan,
            cached_flag,
            elapsed_ms,
            answer=answer,
            error=error_text,
        )


__all__ = [
    "get_insight",
    "ask_insight",
    "INSIGHT_CACHE_TTL_SECONDS",
]
