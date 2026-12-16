"""AI 订单追加（营销与售后）服务。

核心约束（最终口径）：
1. 只允许追加，禁止改写和删除；首次追加前写入 `原始商品快照`，每次确认只保留
   最新一次 `追加记录`(JSON)；
2. 主商品严格三档匹配（匹配基准只能是当前导出记录的 processed_order，
   绝不读取或对齐 shop_product）：
   - 第一档：完整商品名精确比对（仅做全/半角括号、空格归一化，绝不补前缀）；
   - 第二档：输入为商品名称或商品型号且唯一命中一个商品 → 替换为当前导出记录目录里的完整名；
   - 第三档：命中多个 → 拦截并返回完整商品名候选；命中 0 个 → 拦截并给出相近候选；
3. 赠品零校验：不做商品库存在性/唯一性/歧义校验，用户【】里写什么就拼
   `赠品名*数量`，唯一保留“赠品名不能与主商品名完全相同”；
4. 条件过滤：字段名严格匹配标准中文列名，条件值严格原文包含匹配（不做任何归一化）；
   支持顶层 conditions 与 action 级 condition（action 优先），AND/OR 由大模型结构化；
5. 满赠计算：
   - is_stackable=true：赠品数 = 件数 // N * M；
   - is_stackable=false：件数 >= N 时只送 M（封顶一次）；
   - 购买件数只统计原始商品行，忽略历史 AI 赠品行。

零容错机制（快照重算）：
- 只要有 `原始商品快照`，预览和确认都必须以快照为基准重新计算，绝不在当前
  `商品`（可能含上次赠品）上叠加；
- 每次确认覆盖上一次 AI 追加；新指令不再命中的旧赠品订单会恢复快照并清除赠品；
- revoke_append 通过代码恢复快照、清空追加记录与赠品行，不经过大模型。

无状态原则：
- 调用大模型时只传当前这一句指令 + 商品参考清单 + 条件字段标准清单，不传历史；
- 历史修改类指令、`【】` 格式异常在调用大模型前由确定性代码拦截。
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from difflib import SequenceMatcher
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agents import APPEND_META_BLOCK_MESSAGE, parse_append_instruction
from app.core.constants import LogLevel
from app.core.db import SessionLocal
from app.core.errors import BusinessError, NotFoundError, ServiceUnavailableError
from app.core.llm import LLMError
from app.models import (
    ExportRecord,
    OperationLog,
    ProcessedOrder,
    RawOrder,
)

logger = logging.getLogger(__name__)

# 赠品行标记：复核合并重拼商品字符串时会保留这些行
GIFT_FLAG = "AI追加赠品"
GIFT_SOURCE = "ai_append"
# 与 processed_order.商品 VARCHAR(4000) 对齐
MAX_PRODUCTS_LENGTH = 4000
# 与 processed_order.原始商品快照 TEXT 对齐（防御性上限）
MAX_INSTRUCTION_LENGTH = 1000

# =============================================================================
# 历史修改类指令：不交给大模型，后端直接确定性拦截
# =============================================================================
_META_INSTRUCTION_PATTERNS = (
    re.compile(r"(刚才|刚刚|上一次|上次|上一条|上一个|之前的|前面的|前面说的|上回)"),
    re.compile(r"改(一下|下)?(刚才|上次|上面|之前的)"),
    re.compile(r"把.{0,60}(改|换)(成|为)"),
    re.compile(r"(修改|调整|改)(成|为).{0,30}$"),
)


def _is_history_edit_instruction(text: str) -> bool:
    """判断是否为“修改刚才/上一条指令”这类依赖历史的表达。"""
    return any(pattern.search(text or "") for pattern in _META_INSTRUCTION_PATTERNS)


# =============================================================================
# 【】格式前置校验（确定性代码，只做硬伤拦截；语义是否漏包裹交给大模型）
# =============================================================================
BRACKET_MSG_PAIR = (
    "请使用【】标注商品名、字段名和条件值。例如：买【某商品】送【某赠品】。"
    "你输入的【】数量异常，请检查后重新输入。"
)
BRACKET_MSG_EMPTY = "【】内不能为空，请填写完整的商品名/字段名/条件值。"
BRACKET_MSG_STAR_QTY = (
    "【】内请只写商品名，不要带 *数量，件数由系统按订单实际件数计算。"
)

_STAR_QTY_RE = re.compile(r"[*＊]\s*[0-9０-９]+")


def _extract_bracket_tokens(text: str) -> list[str]:
    """提取【】内原文；括号不成对/嵌套异常时返回空列表。"""
    tokens: list[str] = []
    depth = 0
    start = -1
    for index, char in enumerate(text or ""):
        if char == "【":
            if depth:
                return []
            depth = 1
            start = index + 1
        elif char == "】":
            if depth != 1:
                return []
            tokens.append(text[start:index])
            depth = 0
            start = -1
    if depth:
        return []
    return tokens


def _precheck_bracket_format(text: str) -> str | None:
    """前置硬伤拦截：无【】/不成对、空内容、*数字；通过返回 None。

    说明：不再用关键词猜“操作数是否漏包裹”，语义级漏包裹由大模型判断。
    """
    if "【" not in text and "】" not in text:
        return BRACKET_MSG_PAIR

    tokens = _extract_bracket_tokens(text)
    if not tokens:
        return BRACKET_MSG_PAIR

    if any(not token.strip() for token in tokens):
        return BRACKET_MSG_EMPTY

    if any(_STAR_QTY_RE.search(token) for token in tokens):
        return BRACKET_MSG_STAR_QTY

    return None


# =============================================================================
# 标准条件字段清单与别名提示（仅用于拒绝别名时给出正确列名提示）
# =============================================================================
STANDARD_CONDITION_FIELDS: tuple[str, ...] = (
    "订单编号",
    "商品ID",
    "SKU ID",
    "订单状态",
    "退款状态",
    "支付时间",
    "商品名称",
    "商品型号",
    "商品件数",
    "买家留言",
    "卖家备注",
    "物流方式",
    "收货人/提货人姓名",
    "收货人/提货人手机号",
    "收货/提货详细地址",
    "下单模板信息",
    "导入时间",
    "商品",
)

# 常见别名 -> 标准列名（仅用于错误提示，不作为可用字段）
_CONDITION_FIELD_ALIAS_HINTS: dict[str, str] = {
    "卖家留言": "卖家备注",
    "买家备注": "买家留言",
    "备注": "卖家备注",
    "收货人": "收货人/提货人姓名",
    "收件人": "收货人/提货人姓名",
    "收货电话": "收货人/提货人手机号",
    "手机号": "收货人/提货人手机号",
    "收货地址": "收货/提货详细地址",
    "地址": "收货/提货详细地址",
    "物流": "物流方式",
    "快递": "物流方式",
}


def _suggest_condition_field(field: str) -> str | None:
    if field in _CONDITION_FIELD_ALIAS_HINTS:
        return _CONDITION_FIELD_ALIAS_HINTS[field]
    best: str | None = None
    best_score = 0.0
    for candidate in STANDARD_CONDITION_FIELDS:
        score = SequenceMatcher(None, field, candidate).ratio()
        if score > best_score:
            best_score = score
            best = candidate
    return best if best_score >= 0.45 else None


# =============================================================================
# 商品行读取与商品名清单
# =============================================================================
def _is_gift_line(line: dict[str, Any]) -> bool:
    if line.get("is_gift") or line.get("source") == GIFT_SOURCE:
        return True
    flags = line.get("flags")
    return isinstance(flags, list) and GIFT_FLAG in flags


_PAREN_OPEN = {"(": ")", "（": "）"}
_PAREN_CLOSE = {")": "(", "）": "（"}


def _split_full_product_name(text: str) -> tuple[str, str]:
    """把 `标题(型号)` / `标题（型号）` 拆成标题与型号；支持嵌套括号。"""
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
    """兼容旧数据：product_lines 为空时从 `商品` 字符串反推商品行。"""
    lines: list[dict[str, Any]] = []
    for part in (text or "").split(","):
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


def _extract_lines(processed: ProcessedOrder) -> list[dict[str, Any]]:
    """返回订单的商品行副本（优先 product_lines，缺失时解析 products 字符串）。"""
    if isinstance(processed.product_lines, list):
        return [
            dict(line)
            for line in processed.product_lines
            if isinstance(line, dict)
        ]
    return _parse_products_string(processed.products or "")


def _strip_gift_lines(processed: ProcessedOrder) -> list[dict[str, Any]]:
    """移除 AI 追加的赠品行，只保留原始/复核商品行。"""
    return [line for line in _extract_lines(processed) if not _is_gift_line(line)]


def _format_products(lines: list[dict[str, Any]]) -> str:
    """按 `商品名称*件数` 拼接（仅在缺少快照的兜底回滚时使用）。"""
    parts = []
    for line in lines:
        name = str(line.get("product_name") or "").strip()
        try:
            quantity = int(line.get("quantity") or 0)
        except (TypeError, ValueError):
            quantity = 0
        if name and quantity > 0:
            parts.append(f"{name}*{quantity}")
    return ",".join(parts)


def _resolve_base(processed: ProcessedOrder) -> tuple[str, list[dict[str, Any]]]:
    """返回计算的原始基准（改前）与基准商品行。

    零容错规则：只要存在 `原始商品快照`，就必须以快照为准，
    绝对不读取当前 `商品`（它可能已包含上一次 AI 追加的赠品）。
    """
    snapshot = processed.original_products_snapshot
    if snapshot is not None:
        base_products = snapshot
        # 优先使用结构化商品行（商品名与型号分开存储，嵌套括号免疫）
        base_lines = _strip_gift_lines(processed)
        if not base_lines and str(snapshot).strip():
            base_lines = _parse_products_string(snapshot)
        return base_products, base_lines

    return processed.products or "", _strip_gift_lines(processed)


def _has_gift_content(processed: ProcessedOrder) -> bool:
    """是否仍含 AI 追加结果（赠品行或追加记录）。"""
    if isinstance(processed.append_log, list) and processed.append_log:
        return True
    return any(_is_gift_line(line) for line in _extract_lines(processed))


def _stale_gift_orders(
    orders: list[ProcessedOrder], plans: list[dict[str, Any]]
) -> list[ProcessedOrder]:
    """找出有历史 AI 追加、但本次新指令不再命中的订单（确认时应恢复快照）。"""
    matched_ids = {plan["processed_id"] for plan in plans}
    return [
        order
        for order in orders
        if order.processed_id not in matched_ids and _has_gift_content(order)
    ]


# =============================================================================
# 主商品三档匹配（目录只来自当前导出记录的 processed_order）
# =============================================================================
@dataclass(frozen=True)
class ProductSku:
    title: str
    model: str
    full_name: str
    sku_key: tuple[str, str]


_WHITESPACE_RE = re.compile(r"\s+")


def _normalize_product_name(value: Any) -> str:
    """仅做全/半角括号与空格归一化；不增删文字、不补任何前缀。"""
    text = str(value or "")
    text = text.replace("（", "(").replace("）", ")")
    text = text.replace("　", " ")
    text = _WHITESPACE_RE.sub(" ", text).strip()
    text = re.sub(r"\s*\(\s*", "(", text)
    text = re.sub(r"\s*\)\s*", ")", text)
    return text


def _compose_full_name(title: Any, model: Any) -> str:
    """完整商品名 = 商品名称(型号)；只做首尾 trim，不改写内部括号。"""
    title_text = str(title or "").strip()
    model_text = str(model or "").strip()
    if title_text and model_text:
        return f"{title_text}({model_text})"
    return title_text or model_text


def _line_full_name(line: dict[str, Any]) -> str:
    return _compose_full_name(line.get("product_name"), line.get("product_model"))


def _load_raw_orders(db: Session, export: ExportRecord) -> list[RawOrder]:
    return list(
        db.scalars(
            select(RawOrder)
            .where(RawOrder.import_batch_id == export.import_batch_id)
            .order_by(RawOrder.raw_order_id)
        ).all()
    )


def _group_raw_by_order(raw_rows: list[RawOrder]) -> dict[str, list[RawOrder]]:
    grouped: dict[str, list[RawOrder]] = defaultdict(list)
    for row in raw_rows:
        grouped[row.order_no].append(row)
    return dict(grouped)


def _load_product_catalog(orders: list[ProcessedOrder]) -> list[ProductSku]:
    """只从当前导出记录的 processed_order 构建商品目录。

    来源一：processed_order.商品 字符串（按逗号拆行，解析名称/型号/件数）；
    来源二：processed_order.product_lines 明细（product_name/product_model/quantity）。
    去重后形成 (完整名=商品名称(型号), 名称, 型号) 集合；绝不读取 shop_product。
    """
    entries: dict[tuple[str, str], ProductSku] = {}

    def _add(title: Any, model: Any) -> None:
        title_text = str(title or "").strip()
        model_text = str(model or "").strip()
        if not title_text and not model_text:
            return
        key = (
            _normalize_product_name(title_text),
            _normalize_product_name(model_text),
        )
        if key in entries:
            return
        entries[key] = ProductSku(
            title=title_text,
            model=model_text,
            full_name=_compose_full_name(title_text, model_text),
            sku_key=key,
        )

    for order in orders:
        # 来源一：商品字符串（按逗号拆行，解析出 商品名称、型号、件数）
        for line in _parse_products_string(order.products or ""):
            _add(line.get("product_name"), line.get("product_model"))

        # 来源二：product_lines 明细（product_name / product_model / quantity）
        if isinstance(order.product_lines, list):
            for line in order.product_lines:
                if isinstance(line, dict):
                    _add(line.get("product_name"), line.get("product_model"))

    return list(entries.values())


def _closest_product_candidates(
    name: str, catalog: list[ProductSku]
) -> list[str]:
    norm_query = _normalize_product_name(name)
    full_names = sorted({sku.full_name for sku in catalog if sku.full_name})
    if not full_names or not norm_query:
        return []
    result: list[str] = []
    for full_name in full_names:
        norm_full = _normalize_product_name(full_name)
        if norm_query in norm_full or norm_full in norm_query:
            result.append(full_name)
    scored = sorted(
        (
            (
                SequenceMatcher(
                    None, norm_query, _normalize_product_name(full_name)
                ).ratio(),
                full_name,
            )
            for full_name in full_names
        ),
        key=lambda item: (-item[0], item[1]),
    )
    for ratio, full_name in scored:
        if ratio >= 0.3 and full_name not in result:
            result.append(full_name)
        if len(result) >= 5:
            break
    return result[:5]


def _resolve_target_product(
    raw_name: str, catalog: list[ProductSku]
) -> dict[str, Any]:
    """主商品三档匹配（只在当前导出记录目录内匹配，不补任何前缀）。

    第一档：完整商品名精确比对（全/半角括号、空格归一化）；
    第二档：输入为商品名称或商品型号且唯一命中一个商品 → 目录完整名；
    第三档：命中多个 → 返回完整商品名候选；命中 0 个 → 返回相近候选。
    """
    name = str(raw_name or "").strip()
    norm_name = _normalize_product_name(name)

    # 第一档：完整商品名精确比对（仅做括号/空格归一化）
    exact = [
        sku
        for sku in catalog
        if _normalize_product_name(sku.full_name) == norm_name
    ]
    if exact:
        return {"ok": True, "resolved": exact[0].full_name, "candidates": []}

    # 第二档：商品名称或商品型号命中
    hits: dict[tuple[str, str], ProductSku] = {}
    if norm_name:
        for sku in catalog:
            if _normalize_product_name(sku.title) == norm_name or (
                sku.model and _normalize_product_name(sku.model) == norm_name
            ):
                hits[sku.sku_key] = sku

    if len(hits) == 1:
        sku = next(iter(hits.values()))
        return {"ok": True, "resolved": sku.full_name, "candidates": []}

    if len(hits) > 1:
        candidates = sorted({sku.full_name for sku in hits.values()})
        return {
            "ok": False,
            "kind": "ambiguous",
            "candidates": candidates,
            "reason": f"商品名「{name}」在当前导出记录中命中多个商品，请复制完整商品名后重新发送",
        }

    candidates = _closest_product_candidates(name, catalog)
    reason = f"当前导出记录中不存在商品名「{name}」"
    if candidates:
        reason += "，相近候选：" + "、".join(f"「{item}」" for item in candidates)
    return {
        "ok": False,
        "kind": "not_found",
        "candidates": candidates,
        "reason": reason,
    }


# =============================================================================
# 条件归一化、校验与求值
# =============================================================================
def _normalize_condition(raw: Any) -> dict[str, Any] | None:
    """结构化条件归一化；不修改条件值，不做任何字符归一化。"""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("过滤条件格式不正确")

    if "items" in raw or "logic" in raw:
        logic = str(raw.get("logic") or "and").strip().lower()
        if logic not in ("and", "or"):
            raise ValueError("过滤条件 logic 只能是 and 或 or")
        items_raw = raw.get("items")
        if not isinstance(items_raw, list) or not items_raw:
            raise ValueError("过滤条件 items 不能为空")
        items: list[dict[str, Any]] = []
        for item in items_raw:
            child = _normalize_condition(item)
            if child is not None:
                items.append(child)
        if not items:
            raise ValueError("过滤条件 items 不能为空")
        return {"logic": logic, "items": items}

    field = str(raw.get("field") or "").strip()
    value_raw = raw.get("value")
    value = "" if value_raw is None else str(value_raw)
    operator = str(raw.get("operator") or "contains").strip().lower()
    if not field:
        raise ValueError("过滤条件字段名不能为空")
    if operator != "contains":
        raise ValueError(f"不支持的过滤条件操作符：{operator}")
    if value == "":
        raise ValueError("过滤条件值不能为空")
    return {"field": field, "operator": "contains", "value": value}


def _iter_condition_leaves(group: dict[str, Any] | None):
    if not group:
        return
    for item in group.get("items", []):
        if "items" in item:
            yield from _iter_condition_leaves(item)
        else:
            yield item


def _validate_condition_group(
    group: dict[str, Any] | None,
    token_set: set[str] | None = None,
    value_token_set: set[str] | None = None,
) -> list[str]:
    """校验条件字段名是否标准列名，以及字段名/值是否来自【】。"""
    errors: list[str] = []
    for leaf in _iter_condition_leaves(group):
        field = leaf["field"]
        value = leaf["value"]
        if field not in STANDARD_CONDITION_FIELDS:
            suggestion = _suggest_condition_field(field)
            if suggestion:
                message = (
                    f"条件字段「{field}」有误，正确列名应为【{suggestion}】"
                )
            else:
                message = f"条件字段「{field}」有误，不是系统标准列名"
            if message not in errors:
                errors.append(message)
        elif token_set is not None and field not in token_set:
            message = f"条件字段名必须写在【】内：「{field}」"
            if message not in errors:
                errors.append(message)

        expected_tokens = (
            value_token_set if value_token_set is not None else token_set
        )
        if expected_tokens is not None and value not in expected_tokens:
            message = f"条件值必须写在【】内：「{value}」"
            if message not in errors:
                errors.append(message)
    return errors


def _eval_condition(
    group: dict[str, Any] | None, values: dict[str, list[str]]
) -> bool:
    """按大模型输出的结构化 logic/items 求值；条件值严格原文包含，不做归一化。"""
    if not group:
        return True
    logic = group.get("logic", "and")
    results: list[bool] = []
    for item in group.get("items", []):
        if "items" in item:
            results.append(_eval_condition(item, values))
        else:
            haystacks = values.get(item["field"], [])
            needle = item["value"]
            results.append(any(needle in haystack for haystack in haystacks))
    if not results:
        return True
    return all(results) if logic == "and" else any(results)


def _order_condition_values(
    processed: ProcessedOrder, raw_rows: list[RawOrder]
) -> dict[str, list[str]]:
    """汇总订单可用于条件过滤的标准列值（保留原文，去重不归一化）。"""
    result: dict[str, list[str]] = {}
    seen: dict[str, set[str]] = defaultdict(set)

    def _add(field: str, value: Any) -> None:
        if value is None:
            return
        text = str(value)
        if text == "" or text in seen[field]:
            return
        seen[field].add(text)
        result.setdefault(field, []).append(text)

    _add("订单编号", processed.order_no)
    _add("商品", processed.products)
    _add("卖家备注", processed.seller_note)
    _add("收货人/提货人姓名", processed.recipient_name)
    _add("收货人/提货人手机号", processed.recipient_phone)
    _add("收货/提货详细地址", processed.recipient_address)

    for line in _strip_gift_lines(processed):
        _add("商品名称", line.get("product_name"))
        _add("商品型号", line.get("product_model"))
        _add("商品ID", line.get("product_id"))
        _add("SKU ID", line.get("sku_id"))

    for raw in raw_rows:
        _add("商品ID", raw.product_id)
        _add("SKU ID", raw.sku_id)
        _add("订单状态", raw.order_status)
        _add("退款状态", raw.refund_status)
        _add("支付时间", raw.paid_at)
        _add("商品名称", raw.product_name)
        _add("商品型号", raw.product_model)
        _add("商品件数", raw.quantity)
        _add("买家留言", raw.buyer_message)
        _add("卖家备注", raw.seller_note)
        _add("物流方式", raw.shipping_method)
        _add("收货人/提货人姓名", raw.recipient_name)
        _add("收货人/提货人手机号", raw.recipient_phone)
        _add("收货/提货详细地址", raw.recipient_address)
        _add("下单模板信息", raw.order_template_info)
        _add("导入时间", raw.imported_at)

    return result


# =============================================================================
# 规则校验与计算
# =============================================================================
def _normalize_actions(actions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """校验并归一化动作列表（后端不信任任何外部传入值）。"""
    if not isinstance(actions, list) or not actions:
        raise BusinessError("缺少可执行的追加规则（actions 不能为空）")

    normalized: list[dict[str, Any]] = []
    for index, action in enumerate(actions, start=1):
        if not isinstance(action, dict):
            raise BusinessError(f"第 {index} 条规则格式不正确")

        target = str(action.get("target_product") or "").strip()
        gift = str(action.get("gift_product") or "").strip()
        if not target or not gift:
            raise BusinessError(f"第 {index} 条规则缺少目标商品或赠品名称")

        raw_buy = action.get("buy_qty")
        raw_gift = action.get("gift_qty")
        if isinstance(raw_buy, bool) or isinstance(raw_gift, bool):
            raise BusinessError(f"第 {index} 条规则的数量必须为正整数")
        try:
            buy_qty = int(raw_buy)
            gift_qty = int(raw_gift)
        except (TypeError, ValueError) as exc:
            raise BusinessError(f"第 {index} 条规则的数量必须为正整数") from exc
        if buy_qty < 1 or gift_qty < 1:
            raise BusinessError(f"第 {index} 条规则的购买基数与赠送数必须 ≥ 1")

        raw_stackable = action.get("is_stackable", False)
        if isinstance(raw_stackable, bool):
            is_stackable = raw_stackable
        elif raw_stackable in (0, 1):
            is_stackable = bool(raw_stackable)
        else:
            raise BusinessError(
                f"第 {index} 条规则的 is_stackable 必须是布尔值 true/false"
            )

        condition = _normalize_condition(action.get("condition"))

        normalized.append(
            {
                "target_product": target,
                "buy_qty": buy_qty,
                "gift_product": gift,
                "gift_qty": gift_qty,
                "is_stackable": is_stackable,
                "condition": condition,
            }
        )
    return normalized


def _resolve_actions(
    actions: list[dict[str, Any]],
    catalog: list[ProductSku],
    token_set: set[str] | None = None,
) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    """对每条 action 的主商品做三档匹配，并校验赠品名≠主商品名。"""
    prepared: list[dict[str, Any]] = []
    errors: list[str] = []
    candidates: list[str] = []

    for action in actions:
        raw_target = action["target_product"]
        gift = action["gift_product"]

        if token_set is not None and raw_target not in token_set:
            message = f"主商品名必须原样写在【】内：「{raw_target}」"
            if message not in errors:
                errors.append(message)
        if token_set is not None and gift not in token_set:
            message = f"赠品名必须原样写在【】内：「{gift}」"
            if message not in errors:
                errors.append(message)

        resolution = _resolve_target_product(raw_target, catalog)
        if not resolution["ok"]:
            if resolution["reason"] not in errors:
                errors.append(resolution["reason"])
            for item in resolution.get("candidates", []):
                if item not in candidates:
                    candidates.append(item)
            continue

        resolved = resolution["resolved"]
        if gift == raw_target or gift == resolved:
            message = f"赠品名不能与主商品名相同：「{gift}」"
            if message not in errors:
                errors.append(message)

        new_action = dict(action)
        new_action["target_product"] = resolved
        prepared.append(new_action)

    return prepared, errors, candidates


def _effective_condition(
    action: dict[str, Any],
    top_conditions: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """action 自带条件优先，否则使用顶层条件。"""
    if action.get("condition") is not None:
        return action["condition"]
    return top_conditions


def _build_order_preview(
    processed: ProcessedOrder,
    actions: list[dict[str, Any]],
    top_conditions: dict[str, Any] | None,
    raw_rows: list[RawOrder],
) -> tuple[dict[str, Any] | None, bool]:
    """计算单个订单的赠品追加方案。

    Returns:
        (plan | None, skipped_by_condition)
    """
    before, lines = _resolve_base(processed)

    # 按归一化完整商品名汇总真实购买件数；忽略历史 AI 赠品行
    purchased: dict[str, int] = {}
    for line in lines:
        if _is_gift_line(line):
            continue
        key = _normalize_product_name(_line_full_name(line))
        if not key:
            continue
        try:
            quantity = int(line.get("quantity") or 0)
        except (TypeError, ValueError):
            quantity = 0
        if quantity > 0:
            purchased[key] = purchased.get(key, 0) + quantity

    need_condition = top_conditions is not None or any(
        action.get("condition") is not None for action in actions
    )
    values = _order_condition_values(processed, raw_rows) if need_condition else {}

    matched_rules: list[dict[str, Any]] = []
    added: dict[str, int] = {}
    skipped_by_condition = False

    for action in actions:
        target = action["target_product"]
        matched_qty = purchased.get(_normalize_product_name(target), 0)
        if matched_qty < action["buy_qty"]:
            continue

        effective_condition = _effective_condition(action, top_conditions)
        if effective_condition is not None and not _eval_condition(
            effective_condition, values
        ):
            skipped_by_condition = True
            continue

        is_stackable = bool(action.get("is_stackable"))
        if is_stackable:
            # 叠加满赠：每满 N 件送 M 件，上不封顶
            times = matched_qty // action["buy_qty"]
            gift_total = times * action["gift_qty"]
        else:
            # 封顶满赠：达到 N 件只送一次 M 件（默认保守策略）
            times = 1
            gift_total = action["gift_qty"]

        matched_rules.append(
            {
                "target_product": target,
                "buy_qty": action["buy_qty"],
                "gift_product": action["gift_product"],
                "gift_qty": action["gift_qty"],
                "is_stackable": is_stackable,
                "condition": effective_condition,
                "matched_qty": matched_qty,
                "times": times,
                "gift_total": gift_total,
            }
        )
        added[action["gift_product"]] = (
            added.get(action["gift_product"], 0) + gift_total
        )

    if not added:
        return None, skipped_by_condition

    gift_parts = [f"{name}*{quantity}" for name, quantity in added.items()]
    after = ",".join(
        part for part in [before.strip(), *gift_parts] if part
    )

    return (
        {
            "processed_id": processed.processed_id,
            "order_no": processed.order_no,
            "before_products": before,
            "after_products": after,
            "matched_rules": matched_rules,
            "added_items": [
                {"product_name": name, "quantity": quantity}
                for name, quantity in added.items()
            ],
        },
        False,
    )


def _compute_plans(
    orders: list[ProcessedOrder],
    actions: list[dict[str, Any]],
    top_conditions: dict[str, Any] | None,
    raw_by_order: dict[str, list[RawOrder]],
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    plans: list[dict[str, Any]] = []
    skipped_orders: list[dict[str, str]] = []
    for order in orders:
        plan, skipped = _build_order_preview(
            order,
            actions,
            top_conditions,
            raw_by_order.get(order.order_no, []),
        )
        if plan is not None:
            plans.append(plan)
        elif skipped:
            skipped_orders.append(
                {"order_no": order.order_no, "reason": "不满足条件过滤"}
            )
    return plans, skipped_orders


def _action_signature(action: dict[str, Any], *, is_rule: bool = False) -> tuple:
    return (
        action["target_product"],
        action["buy_qty"],
        action["gift_product"],
        action["gift_qty"],
        action["is_stackable"],
        json.dumps(action.get("condition"), ensure_ascii=False, sort_keys=True),
    )


def _total_gift_items(plans: list[dict[str, Any]]) -> int:
    return sum(
        int(item["quantity"])
        for plan in plans
        for item in plan["added_items"]
    )


def _assert_products_length(plans: list[dict[str, Any]]) -> None:
    for plan in plans:
        if len(plan["after_products"]) > MAX_PRODUCTS_LENGTH:
            raise BusinessError(
                f"订单 {plan['order_no']} 追加后商品字符串超过 "
                f"{MAX_PRODUCTS_LENGTH} 字符上限，请拆分指令后重试"
            )


def _normalize_instruction(instruction: str) -> str:
    text = (instruction or "").strip()
    if not text:
        raise BusinessError("指令内容不能为空")
    if len(text) > MAX_INSTRUCTION_LENGTH:
        raise BusinessError(
            f"指令内容过长（最多 {MAX_INSTRUCTION_LENGTH} 字符），请精简后重试"
        )
    return text


def _validate_all_conditions(
    top_conditions: dict[str, Any] | None,
    actions: list[dict[str, Any]],
    token_set: set[str] | None,
    value_token_set: set[str] | None = None,
) -> list[str]:
    errors: list[str] = []
    if top_conditions is not None:
        errors.extend(
            _validate_condition_group(top_conditions, token_set, value_token_set)
        )
    for action in actions:
        if action.get("condition") is not None:
            errors.extend(
                _validate_condition_group(
                    action["condition"], token_set, value_token_set
                )
            )
    return list(dict.fromkeys(errors))


# =============================================================================
# 预览
# =============================================================================
def _blocked_preview(
    export_id: int,
    instruction: str,
    reason: str,
    explanation: str = "",
    candidates: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "export_id": export_id,
        "instruction": instruction,
        "blocked": True,
        "block_reason": reason,
        "explanation": explanation or reason,
        "conditions": None,
        "actions": [],
        "items": [],
        "matched_orders": 0,
        "total_gift_items": 0,
        "unmatched_actions": [],
        "revoked_orders": 0,
        "revoked_order_nos": [],
        "candidates": list(candidates or []),
        "skipped_orders": [],
        "skipped_orders_count": 0,
        "message": reason,
    }


def preview_append(export_id: int, instruction: str) -> dict[str, Any]:
    """解析指令并生成预览（不写数据库）。"""
    text = _normalize_instruction(instruction)

    with SessionLocal() as db:
        export = db.get(ExportRecord, export_id)
        if export is None:
            raise NotFoundError(f"导出记录不存在：{export_id}")

        orders = list(
            db.scalars(
                select(ProcessedOrder)
                .where(ProcessedOrder.export_id == export_id)
                .order_by(ProcessedOrder.processed_id)
            ).all()
        )
        raw_rows = _load_raw_orders(db, export)
        raw_by_order = _group_raw_by_order(raw_rows)
        catalog = _load_product_catalog(orders)
        known_products = sorted({sku.full_name for sku in catalog if sku.full_name})

    # 1. 历史修改类指令：固定文案拦截
    if _is_history_edit_instruction(text):
        return _blocked_preview(export_id, text, APPEND_META_BLOCK_MESSAGE)

    # 2. 【】格式前置校验：不调用大模型
    bracket_error = _precheck_bracket_format(text)
    if bracket_error:
        return _blocked_preview(export_id, text, bracket_error)

    # 3. 无状态调用大模型
    try:
        parsed = parse_append_instruction(
            text,
            known_products,
            list(STANDARD_CONDITION_FIELDS),
        )
    except LLMError as exc:
        logger.warning("AI 追加指令解析失败：%s", exc)
        raise ServiceUnavailableError(f"AI 指令解析失败，请稍后重试：{exc}") from exc
    except ValueError as exc:
        raise BusinessError(str(exc)) from exc

    if parsed["blocked"]:
        reason = parsed["block_reason"] or "指令包含不允许的操作，已拦截"
        return _blocked_preview(
            export_id, text, reason, parsed.get("explanation", "")
        )

    # 4. 条件与动作结构归一化
    try:
        actions = _normalize_actions(parsed.get("actions") or [])
        top_conditions = _normalize_condition(parsed.get("conditions"))
    except (BusinessError, ValueError) as exc:
        return _blocked_preview(export_id, text, str(exc))

    tokens = _extract_bracket_tokens(text)
    token_set = {token.strip() for token in tokens if token.strip()}
    value_token_set = {token for token in tokens if token != ""}

    # 5. 条件字段严格校验 + 主商品三档匹配 + 赠品安全校验
    errors = _validate_all_conditions(
        top_conditions, actions, token_set, value_token_set
    )
    prepared_actions, action_errors, candidates = _resolve_actions(
        actions, catalog, token_set
    )
    for message in action_errors:
        if message not in errors:
            errors.append(message)

    if errors:
        return _blocked_preview(
            export_id,
            text,
            "；".join(errors),
            candidates=candidates,
        )

    # 6. 逐单计算（含条件过滤与跳过订单）
    plans, skipped_orders = _compute_plans(
        orders, prepared_actions, top_conditions, raw_by_order
    )
    _assert_products_length(plans)
    stale_orders = _stale_gift_orders(orders, plans)

    matched_keys = {
        _action_signature(rule, is_rule=True)
        for plan in plans
        for rule in plan["matched_rules"]
    }
    unmatched_actions = [
        action
        for action in prepared_actions
        if _action_signature(action) not in matched_keys
    ]

    total_gift_items = _total_gift_items(plans)
    message_parts: list[str] = []
    if plans:
        message_parts.append(
            f"共匹配 {len(plans)} 个订单，预计追加 {total_gift_items} 件赠品"
        )
    elif stale_orders:
        message_parts.append("新指令没有匹配到订单，确认后将仅撤销历史追加")
    else:
        message_parts.append("没有找到符合购买条件的订单，未生成任何变更")
    if skipped_orders:
        message_parts.append(
            f"另有 {len(skipped_orders)} 单因不满足条件被跳过"
        )
    if stale_orders:
        message_parts.append(
            f"将同时撤销 {len(stale_orders)} 个不再符合新规则的旧追加订单"
        )

    logger.info(
        "AI 追加预览：export=%s，匹配订单=%d，跳过订单=%d，赠品件数=%d，"
        "待撤销订单=%d，规则=%s",
        export_id,
        len(plans),
        len(skipped_orders),
        total_gift_items,
        len(stale_orders),
        prepared_actions,
    )
    return {
        "export_id": export_id,
        "instruction": text,
        "blocked": False,
        "block_reason": "",
        "explanation": parsed.get("explanation", ""),
        "conditions": top_conditions,
        "actions": prepared_actions,
        "items": plans,
        "matched_orders": len(plans),
        "total_gift_items": total_gift_items,
        "unmatched_actions": unmatched_actions,
        "revoked_orders": len(stale_orders),
        "revoked_order_nos": [order.order_no for order in stale_orders],
        "candidates": [],
        "skipped_orders": skipped_orders,
        "skipped_orders_count": len(skipped_orders),
        "message": "；".join(message_parts),
    }


# =============================================================================
# 确认执行
# =============================================================================
def _verify_expected(
    plans: list[dict[str, Any]], expected: list[dict[str, Any]] | None
) -> None:
    if expected is None:
        return
    current = {
        plan["processed_id"]: (
            plan["before_products"],
            plan["after_products"],
        )
        for plan in plans
    }
    expected_map: dict[int, tuple[str, str]] = {}
    for index, item in enumerate(expected, start=1):
        if not isinstance(item, dict):
            raise BusinessError(f"expected 第 {index} 项格式不正确")
        try:
            processed_id = int(item.get("processed_id"))
        except (TypeError, ValueError) as exc:
            raise BusinessError(f"expected 第 {index} 项 processed_id 非法") from exc
        if processed_id in expected_map:
            raise BusinessError(f"expected 中存在重复的 processed_id：{processed_id}")
        expected_map[processed_id] = (
            str(item.get("before_products") or ""),
            str(item.get("after_products") or ""),
        )
    if current != expected_map:
        raise BusinessError("预览后订单数据已发生变化，请重新预览后再确认")


def _restore_order_from_snapshot(order: ProcessedOrder) -> None:
    """把订单恢复为原始快照，并清除 AI 赠品行与追加记录（代码操作，不调模型）。"""
    lines = _strip_gift_lines(order)
    base = order.original_products_snapshot
    order.products = base if base is not None else _format_products(lines)
    order.product_lines = lines
    order.append_log = []


def confirm_append(
    export_id: int,
    instruction: str,
    actions: list[dict[str, Any]],
    expected: list[dict[str, Any]] | None = None,
    conditions: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """确认执行：以快照为基准重算，覆盖上一次 AI 追加（只追加，不改写删除）。"""
    text = _normalize_instruction(instruction)
    if _is_history_edit_instruction(text):
        raise BusinessError(APPEND_META_BLOCK_MESSAGE)
    try:
        normalized_actions = _normalize_actions(actions)
        top_conditions = _normalize_condition(conditions)
    except ValueError as exc:
        raise BusinessError(str(exc)) from exc

    with SessionLocal() as db:
        export = db.get(ExportRecord, export_id)
        if export is None:
            raise NotFoundError(f"导出记录不存在：{export_id}")

        # 锁住当前导出记录下全部处理后订单，防止并发覆盖
        orders = list(
            db.scalars(
                select(ProcessedOrder)
                .where(ProcessedOrder.export_id == export_id)
                .order_by(ProcessedOrder.processed_id)
                .with_for_update()
            ).all()
        )
        raw_rows = _load_raw_orders(db, export)
        raw_by_order = _group_raw_by_order(raw_rows)
        catalog = _load_product_catalog(orders)

        errors = _validate_all_conditions(
            top_conditions, normalized_actions, token_set=None
        )
        prepared_actions, action_errors, _ = _resolve_actions(
            normalized_actions, catalog, token_set=None
        )
        for message in action_errors:
            if message not in errors:
                errors.append(message)
        if errors:
            raise BusinessError("；".join(errors))

        plans, skipped_orders = _compute_plans(
            orders, prepared_actions, top_conditions, raw_by_order
        )
        stale_orders = _stale_gift_orders(orders, plans)
        if not plans and not stale_orders:
            suffix = (
                f"（{len(skipped_orders)} 单因不满足条件被跳过）"
                if skipped_orders
                else ""
            )
            raise BusinessError(
                f"当前没有符合条件的订单，也没有可撤销的历史追加{suffix}"
            )
        _assert_products_length(plans)
        _verify_expected(plans, expected)

        orders_by_id = {order.processed_id: order for order in orders}
        batch_id = uuid.uuid4().hex
        appended_at = datetime.now().isoformat(timespec="seconds")
        total_gift_items = _total_gift_items(plans)

        for plan in plans:
            order = orders_by_id[plan["processed_id"]]

            # 仅首次追加前保留原始快照；后续永远以该快照为基准，不叠加当前商品
            base_products, _ = _resolve_base(order)
            if order.original_products_snapshot is None:
                order.original_products_snapshot = base_products

            # 清除上一次的 AI 赠品行，保留原始/复核商品行
            lines = _strip_gift_lines(order)
            for item in plan["added_items"]:
                lines.append(
                    {
                        "raw_order_id": None,
                        "product_name": item["product_name"],
                        "product_model": "",
                        "quantity": item["quantity"],
                        "product_id": None,
                        "sku_id": None,
                        "flags": [GIFT_FLAG],
                        "undelivered_ids": [],
                        "is_gift": True,
                        "source": GIFT_SOURCE,
                        "append_batch_id": batch_id,
                    }
                )
            order.product_lines = lines
            order.products = plan["after_products"]

            # 每次确认只保留最新一次追加记录，覆盖上次规则
            order.append_log = [
                {
                    "batch_id": batch_id,
                    "instruction": text,
                    "appended_at": appended_at,
                    "conditions": top_conditions,
                    "actions": prepared_actions,
                    "changes": [
                        {
                            "before_products": plan["before_products"],
                            "after_products": plan["after_products"],
                            "matched_rules": plan["matched_rules"],
                            "added_items": plan["added_items"],
                        }
                    ],
                }
            ]

        # 新指令不再命中的历史赠品订单：恢复快照并清除旧赠品
        for order in stale_orders:
            _restore_order_from_snapshot(order)

        db.add(
            OperationLog(
                task_id=export.import_batch_id,
                import_batch_id=export.import_batch_id,
                stage="AI追加",
                level=LogLevel.INFO.value,
                content=(
                    f"AI 订单追加执行：导出记录 {export_id}，批次 {batch_id}，"
                    f"更新 {len(plans)} 单，跳过 {len(skipped_orders)} 单，"
                    f"撤销旧追加 {len(stale_orders)} 单，"
                    f"追加赠品 {total_gift_items} 件；指令：{text[:300]}"
                ),
            )
        )
        db.commit()

    logger.info(
        "AI 追加已执行：export=%s，batch=%s，更新订单=%d，跳过订单=%d，"
        "撤销旧追加=%d，赠品件数=%d",
        export_id,
        batch_id,
        len(plans),
        len(skipped_orders),
        len(stale_orders),
        total_gift_items,
    )
    return {
        "export_id": export_id,
        "batch_id": batch_id,
        "updated_orders": len(plans),
        "revoked_orders": len(stale_orders),
        "revoked_order_nos": [order.order_no for order in stale_orders],
        "total_gift_items": total_gift_items,
        "items": plans,
    }


def revoke_append(export_id: int) -> dict[str, Any]:
    """一键撤销：恢复原始快照、清空追加记录、移除赠品行（不调用大模型）。"""
    with SessionLocal() as db:
        export = db.get(ExportRecord, export_id)
        if export is None:
            raise NotFoundError(f"导出记录不存在：{export_id}")

        orders = list(
            db.scalars(
                select(ProcessedOrder)
                .where(ProcessedOrder.export_id == export_id)
                .order_by(ProcessedOrder.processed_id)
                .with_for_update()
            ).all()
        )

        revoked_order_nos: list[str] = []
        for order in orders:
            if not _has_gift_content(order):
                continue
            _restore_order_from_snapshot(order)
            revoked_order_nos.append(order.order_no)

        if revoked_order_nos:
            db.add(
                OperationLog(
                    task_id=export.import_batch_id,
                    import_batch_id=export.import_batch_id,
                    stage="AI追加",
                    level=LogLevel.INFO.value,
                    content=(
                        f"AI 订单追加撤销：导出记录 {export_id}，"
                        f"恢复 {len(revoked_order_nos)} 单原始商品快照，"
                        f"清空追加记录与赠品行"
                    ),
                )
            )
            db.commit()
        else:
            db.rollback()

    logger.info(
        "AI 追加已撤销：export=%s，恢复订单=%d",
        export_id,
        len(revoked_order_nos),
    )
    message = (
        f"已撤销 {len(revoked_order_nos)} 个订单的 AI 追加"
        if revoked_order_nos
        else "当前导出记录没有可撤销的 AI 追加"
    )
    return {
        "export_id": export_id,
        "revoked_orders": len(revoked_order_nos),
        "revoked_order_nos": revoked_order_nos,
        "message": message,
    }


__all__ = [
    "preview_append",
    "confirm_append",
    "revoke_append",
    "STANDARD_CONDITION_FIELDS",
    "GIFT_FLAG",
    "GIFT_SOURCE",
    "MAX_PRODUCTS_LENGTH",
]
