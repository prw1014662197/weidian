# =============================================================================
# 智能体 
# 一、四大业务智能体（订单处理流水线，graph.py 调用）
#   1. 分诊/导入纠错：triage_orders_batch / check_addresses_batch（_TRIAGE_SYSTEM / _ADDRESS_BATCH_SYSTEM）
#   2. 留言冲突拦截：check_messages_batch（_MESSAGE_BATCH_SYSTEM）
#   3. 预售拆单识别：detect_presale_batch（_PRESALE_BATCH_SYSTEM）
#   4. 话术生成：generate_reply_scripts_batch（_SCRIPT_BATCH_SYSTEM）
# 二、两个专用 LLM 解析器（旁路能力）
#   - 赠品追加：parse_append_instruction（_APPEND_INSTRUCTION_SYSTEM）
#   - 智能问数：parse_insight_question（_INSIGHT_SYSTEM）
# 三、单条版函数（correct_address_phone / detect_message_conflict /
#    detect_presale_split / generate_reply_script）仅 tests/test_agents.py 使用，
#    主流程不调用，答辩可跳过。
# =============================================================================

from __future__ import annotations

import json
import re
from datetime import date
from typing import Any

import jsonschema

from app.core.config import get_settings
from app.core.constants import UndeliveredType
from app.core.llm import chat_json

settings = get_settings()

# =============================================================================
# 第一步：地址 / 电话纠错
# =============================================================================
ADDRESS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "valid", "issue_types", "reason", "suggestion",
        "corrected_address", "corrected_phone", "severity", "confidence",
    ],
    "properties": {
        "valid": {
            "type": "boolean",
            "description": "地址与电话是否均足以直接用于发货",
        },
        "issue_types": {
            "type": "array",
            "uniqueItems": True,
            "items": {
                "type": "string",
                "enum": [
                    "missing_district",       # 缺区/县
                    "missing_house_number",   # 缺门牌号
                    "address_too_vague",      # 地址过于模糊
                    "pickup_point",           # 驿站/代收点代收
                    "phone_format",           # 手机号格式异常（含固话）
                    "phone_missing",          # 无电话
                    "name_missing",           # 缺收件人姓名
                    "other",
                ],
            },
            "description": "命中的问题类型，无问题时为空数组",
        },
        "reason": {
            "type": "string",
            "description": "具体原因，如“手机号只有10位”“地址缺少区县（疑似西湖区）”",
        },
        "suggestion": {
            "type": "string",
            "description": "给商户的纠正建议，如“补全区县后重新导入”",
        },
        "corrected_address": {
            "type": ["string", "null"],
            "description": "仅在能明确补全时给出，否则 null，禁止编造",
        },
        "corrected_phone": {
            "type": ["string", "null"],
            "description": "仅在能明确修正时给出，否则 null",
        },
        "severity": {
            "type": "string",
            "enum": ["none", "warning", "critical"],
            "description": "none=无问题；warning=建议核实但可尝试发货；critical=不可发货",
        },
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
    },
}

_ADDRESS_SYSTEM = """你是微店代发订单的收货信息质检专家。你的任务是判断“收件人姓名 / 手机号 / 详细地址”是否足以正常发货，并给出具体原因与纠正建议。
你只输出一个严格 JSON 对象，不要输出 markdown 代码块、解释或多余文字。JSON 中必须出现 "json" 结构并完全符合给定 Schema。

判定规则：
1. 电话：中国大陆手机号为 11 位且以 1 开头；固话、位数不足、明显错号、带多余符号导致无法拨打都要指出。隐私号/虚拟号只要能正常联系可视为可用。
2. 地址：应包含省、市、区县与详细门牌。重点识别软错误：
   - “杭州市文三路138号”这类缺少区县的；
   - 缺少门牌号或只写到小区/街道的；
   - 地址只写“菜鸟驿站/丰巢/驿站代收”且没有可派送详细地址的；
   - 省市区与街道明显不匹配的。
3. 姓名缺失或明显不是收件人（如“先生”“女士”单独出现）要提示。
4. corrected_address / corrected_phone 只允许基于已有信息做明确补全（如“浙江省杭州市”可补“市辖区”？不允许编造区县与门牌）；无法确定必须返回 null。
5. valid=true 仅当地址与电话都能直接用于发货；有软错误时 valid=false。
6. severity：无问题 none；可发货但建议核实 warning；地址/电话错误导致无法发货 critical。
7. confidence 表示你对自己判断的把握，不是问题严重程度。"""


def correct_address_phone(
    recipient_name: str | None,
    phone: str | None,
    address: str | None,
) -> dict[str, Any]:
    """第一步 Agent：地址/电话语义纠错。

    Args:
        recipient_name: 收货人/提货人姓名。
        phone: 收货人/提货人手机号。
        address: 收货/提货详细地址。

    Returns:
        符合 ADDRESS_SCHEMA 的 dict：
        valid / issue_types / reason / suggestion / corrected_address /
        corrected_phone / severity / confidence。

    Note:
        业务层约定：valid=False 的订单一律写入未发货数据表，未发类型=地址。
    """
    payload = {
        "收件人姓名": recipient_name or "",
        "手机号": phone or "",
        "详细地址": address or "",
    }
    user_prompt = (
        "请质检以下收货信息，并按 JSON Schema 输出：\n"
        + json.dumps(payload, ensure_ascii=False, indent=2)
    )
    return chat_json(
        _ADDRESS_SYSTEM + "\n\nJSON Schema：\n" + json.dumps(ADDRESS_SCHEMA, ensure_ascii=False),
        user_prompt,
        ADDRESS_SCHEMA,
        schema_name="address_check",
        temperature=0.0,
    )


# =============================================================================
# 第二步：买家留言冲突拦截
# =============================================================================
MESSAGE_VERDICT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["conflict", "reason", "suggestion", "confidence", "basis"],
    "properties": {
        "conflict": {
            "type": "boolean",
            "description": "留言是否与正常代发产生冲突（需要拦截确认）",
        },
        "reason": {
            "type": "string",
            "description": "冲突原因；无冲突时写“无冲突”及简要理由",
        },
        "suggestion": {
            "type": "string",
            "description": "给商户的处理建议（如何回复/如何处理）",
        },
        "confidence": {
            "type": "number",
            "minimum": 0,
            "maximum": 1,
            "description": "判断置信度，<0.7 会被业务层标为存疑",
        },
        "basis": {
            "type": "object",
            "additionalProperties": False,
            "required": ["matched_text", "rationale", "conflict_type"],
            "properties": {
                "matched_text": {
                    "type": ["string", "null"],
                    "description": "逐字引用的留言原文片段；无冲突时为 null",
                },
                "rationale": {
                    "type": "string",
                    "description": "模型判定理由",
                },
                "conflict_type": {
                    "type": "string",
                    "enum": [
                        "logistics_restriction",   # 指定/排除快递、物流
                        "delivery_time",           # 指定发货时间、延迟发货
                        "address_change",          # 改地址
                        "recipient_change",        # 改收件人/电话
                        "order_modification",      # 改商品、合并/拆分、赠品等
                        "risk_threat",             # 拒收、投诉、退款威胁
                        "none",
                        "other",
                    ],
                },
            },
        },
    },
}

MESSAGE_OUTPUT_SCHEMA: dict[str, Any] = {
    **MESSAGE_VERDICT_SCHEMA,
    "required": [
        *MESSAGE_VERDICT_SCHEMA["required"],
        "action", "undelivered_type", "low_confidence",
    ],
    "properties": {
        **MESSAGE_VERDICT_SCHEMA["properties"],
        "action": {
            "type": "string",
            "enum": ["pass", "doubt", "block"],
            "description": "pass=放行；doubt=存疑（放行并打标+写未发货表）；block=拦截",
        },
        "undelivered_type": {
            "type": ["string", "null"],
            "enum": [UndeliveredType.MESSAGE.value, UndeliveredType.DOUBT.value, None],
            "description": "拦截=留言；存疑=存疑；放行=null",
        },
        "low_confidence": {
            "type": "boolean",
            "description": "置信度是否低于 0.7",
        },
    },
}

_MESSAGE_SYSTEM = """你是微店代发订单的买家留言审核专家。你的任务是判断买家留言是否与“正常按订单发货”产生冲突，并给出判定依据。
你只输出一个严格 JSON 对象，不要输出 markdown 代码块、解释或多余文字，必须完全符合给定 Schema。

视为冲突的情况（示例）：
1. 指定物流： “不能发中通”“只收顺丰”“发EMS我叫快递”；
2. 指定/推迟发货时间：“我收不到，周一发”“等我通知再发”“月底再发”；
3. 要求改地址、改电话、改收件人；
4. 要求改商品规格、合并/拆分订单、加赠品等影响正常代发的诉求；
5. 拒收、投诉、退款威胁等风险表达。

不视为冲突（pass）：
- 单纯催促（“麻烦快点发货”）、感谢、包装要求（“包装结实点”）、
- 询问物流单号（未指定快递）、与发货无关的闲聊。

要求：
- basis.matched_text 必须逐字引用留言原文中的关键片段；无冲突时为 null；
- basis.rationale 写清判定理由；
- confidence 表示你对本判断的把握：信息清楚时给高分（>=0.9），
  留言含糊、可能有歧义时如实给低分（可低于0.7）；
- suggestion 给商户可执行的处理建议（如何回复、是否需联系买家）；
- conflict_type 只能取 Schema 枚举值，无冲突用 "none"。"""


def detect_message_conflict(
    buyer_message: str | None,
    *,
    seller_note: str | None = None,
    order_status: str | None = None,
    shipping_method: str | None = None,
    product_names: list[str] | None = None,
) -> dict[str, Any]:
    """第二步 Agent：买家留言语义解析与冲突拦截。

    业务规则（在 Python 侧强制执行，不依赖模型自觉）：
    - conflict=True 且 confidence>=0.7 → action="block"，undelivered_type="留言"；
    - confidence<0.7 → action="doubt"，undelivered_type="存疑"（放行但打标）；
    - 其余 → action="pass"，undelivered_type=None。

    Args:
        buyer_message: 买家留言/买家备注原文。
        seller_note: 卖家备注（可选，辅助判断）。
        order_status: 平台订单状态原文（可选）。
        shipping_method: 订单物流方式（可选，辅助判断“不能发中通”类冲突）。
        product_names: 本单商品名称列表（可选）。

    Returns:
        符合 MESSAGE_OUTPUT_SCHEMA 的 dict。
    """
    if not (buyer_message or "").strip():
        return {
            "conflict": False,
            "reason": "买家无留言，无冲突可判定",
            "suggestion": "",
            "confidence": 1.0,
            "basis": {
                "matched_text": None,
                "rationale": "留言为空",
                "conflict_type": "none",
            },
            "action": "pass",
            "undelivered_type": None,
            "low_confidence": False,
        }

    payload = {
        "买家留言": buyer_message,
        "卖家备注": seller_note or "",
        "订单状态": order_status or "",
        "物流方式": shipping_method or "",
        "商品名称": product_names or [],
    }
    verdict = chat_json(
        _MESSAGE_SYSTEM + "\n\nJSON Schema：\n" + json.dumps(MESSAGE_VERDICT_SCHEMA, ensure_ascii=False),
        "请审核以下买家留言，并按 JSON Schema 输出：\n"
        + json.dumps(payload, ensure_ascii=False, indent=2),
        MESSAGE_VERDICT_SCHEMA,
        schema_name="message_conflict",
        temperature=0.0,
    )

    confidence = float(verdict["confidence"])
    low_confidence = confidence < 0.7
    if verdict["conflict"] and not low_confidence:
        action, undelivered_type = "block", UndeliveredType.MESSAGE.value
    elif low_confidence:
        action, undelivered_type = "doubt", UndeliveredType.DOUBT.value
    else:
        action, undelivered_type = "pass", None

    result = {
        **verdict,
        "action": action,
        "undelivered_type": undelivered_type,
        "low_confidence": low_confidence,
    }
    jsonschema.validate(instance=result, schema=MESSAGE_OUTPUT_SCHEMA)
    return result


# =============================================================================
# 第三步：预售属性识别与拆单建议
# =============================================================================
PRESALE_VERDICT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "is_mixed", "line_verdicts", "suggested_strategy",
        "review_required", "summary",
    ],
    "properties": {
        "is_mixed": {
            "type": "boolean",
            "description": "同一订单号下是否同时存在预售行与现货行",
        },
        "line_verdicts": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["line_index", "is_presale", "confidence", "reason"],
                "properties": {
                    "line_index": {"type": "integer", "minimum": 0},
                    "is_presale": {"type": "boolean"},
                    "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                    "reason": {"type": "string"},
                },
            },
        },
        "suggested_strategy": {
            "type": "string",
            "enum": ["default_split", "no_split"],
        },
        "review_required": {"type": "boolean"},
        "summary": {"type": "string"},
    },
}

PRESALE_OUTPUT_SCHEMA: dict[str, Any] = {
    **PRESALE_VERDICT_SCHEMA,
    "required": [
        *PRESALE_VERDICT_SCHEMA["required"],
        "order_no", "stock_line_indexes", "presale_line_indexes",
    ],
    "properties": {
        **PRESALE_VERDICT_SCHEMA["properties"],
        "order_no": {"type": "string"},
        "stock_line_indexes": {"type": "array", "items": {"type": "integer", "minimum": 0}},
        "presale_line_indexes": {"type": "array", "items": {"type": "integer", "minimum": 0}},
    },
}

_PRESALE_SYSTEM = """你是微店代发订单的预售属性识别专家。请逐行判断商品是预售还是现货，并判断同一订单号下是否出现“预售+现货”混合，以便给出拆单建议。
你只输出一个严格 JSON 对象，不要输出 markdown 代码块、解释或多余文字，必须完全符合给定 Schema。

判定规则（按优先级）：
1. 商品类型明确为“预售”→ 预售；明确为“现货”→ 现货；
2. 预计完工月份为当前日期之后的月份 → 预售；
3. 商品名称、型号或卖家备注含预售关键词（预售、工期、尾款、大货中、工期N个月等）→ 预售；
4. 其余按现货处理。

硬性要求：
- 必须为输入的每一行输出且仅输出一条 line_verdicts，line_index 从 0 开始，不得遗漏、重复或新增；
- 同一订单号下同时存在预售行与现货行时：is_mixed=true，suggested_strategy="default_split"，review_required=true；
- 否则：is_mixed=false，suggested_strategy="no_split"，review_required=false；
- summary 用一句话说明拆单结论（含关键商品名），供商户复核。"""


def detect_presale_split(
    order_no: str,
    lines: list[dict[str, Any]],
    *,
    presale_keywords: list[str] | None = None,
) -> dict[str, Any]:
    """第三步 Agent：预售属性自动识别与物理拆单建议。

    Args:
        order_no: 订单编号。
        lines: 同一订单号下的商品行，每行建议字段：
            product_name, product_model, quantity,
            product_type（商品类型，可选）, expected_finish_month（YYYY-MM，可选）,
            seller_note（可选）。
        presale_keywords: 预售关键词；默认读取 .env 的 PRESALE_KEYWORDS。

    Returns:
        符合 PRESALE_OUTPUT_SCHEMA 的 dict，含 line_verdicts（逐行预售判定）、
        stock_line_indexes、presale_line_indexes、is_mixed、suggested_strategy、
        review_required、summary。

    Note:
        混合订单不阻塞主流程：业务层默认现货行继续、预售行写入未发货表，
        未发类型=拆单，并进入“待拆单确认”中间态。
    """
    if not lines:
        raise ValueError("lines 不能为空：拆单识别至少需要一行商品")

    keywords = presale_keywords if presale_keywords is not None else settings.presale_keyword_list
    normalized = [
        {
            "line_index": index,
            "product_name": line.get("product_name") or "",
            "product_model": line.get("product_model") or "",
            "quantity": line.get("quantity", 1),
            "product_type": line.get("product_type") or "",
            "expected_finish_month": line.get("expected_finish_month") or "",
            "seller_note": line.get("seller_note") or "",
        }
        for index, line in enumerate(lines)
    ]
    payload = {
        "订单编号": order_no,
        "当前日期": date.today().isoformat(),
        "预售关键词": keywords,
        "商品行": normalized,
    }

    def _validate(data: dict[str, Any]) -> None:
        indexes = sorted(item["line_index"] for item in data["line_verdicts"])
        if indexes != list(range(len(normalized))):
            raise ValueError(
                f"line_verdicts 必须恰好覆盖 0..{len(normalized) - 1}，实际为 {indexes}"
            )

    verdict = chat_json(
        _PRESALE_SYSTEM + "\n\nJSON Schema：\n" + json.dumps(PRESALE_VERDICT_SCHEMA, ensure_ascii=False),
        "请识别以下订单的预售属性，并按 JSON Schema 输出：\n"
        + json.dumps(payload, ensure_ascii=False, indent=2),
        PRESALE_VERDICT_SCHEMA,
        schema_name="presale_split",
        temperature=0.0,
        validator=_validate,
    )

    stock = sorted(v["line_index"] for v in verdict["line_verdicts"] if not v["is_presale"])
    presale = sorted(v["line_index"] for v in verdict["line_verdicts"] if v["is_presale"])
    is_mixed = bool(stock) and bool(presale)

    result = {
        **verdict,
        "order_no": order_no,
        "stock_line_indexes": stock,
        "presale_line_indexes": presale,
        "is_mixed": is_mixed,
        "suggested_strategy": "default_split" if is_mixed else "no_split",
        "review_required": is_mixed,
    }
    jsonschema.validate(instance=result, schema=PRESALE_OUTPUT_SCHEMA)
    return result


# =============================================================================
# 第四步：买家预期管理话术
# =============================================================================
SCRIPT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["reply_script", "mentioned_products", "confidence"],
    "properties": {
        "reply_script": {
            "type": "string",
            "minLength": 1,
            "maxLength": 500,
            "description": "单条发给买家的说明话术",
        },
        "mentioned_products": {
            "type": "array",
            "items": {"type": "string"},
            "description": "话术中提到的商品名称",
        },
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
    },
}

_SCRIPT_SYSTEM = """你是微店店铺的资深客服，负责为“未发货/部分未发货”的订单生成一条发给买家的说明消息。
你只输出一个严格 JSON 对象，不要输出 markdown 代码块、解释或多余文字，必须完全符合给定 Schema。

写作要求：
1. 单条话术，中文口语化，真诚、简短（约 60-160 字），不群发感、不要模板填空感；
2. 按“未发类型”区分语气与内容：
   - 地址：提醒买家地址或电话填写有误/需核实，请买家修改或确认；
   - 留言：已收到买家要求，但当前无法按留言执行（如指定快递、指定时间），说明原因并给可选方案；
   - 拆单：说明现货商品已单独发出、预售商品仍在工期中会另发单号，请买家放心不是漏发；
     若现货因与预售合并下单未能安排发货，也要如实说明；
   - 存疑：以“需要核实信息”为由温和提醒，绝不能暴露“AI/存疑/模型判断”等字样；
3. 必须自然结合具体商品名与数量；商品若提供 arrival_time，必须写入预计到货时间（如“预计2026年5月到货”）；若提供预计完工月份，必须写入（如“预计2027年3月完工”）；
4. 不得承诺未提供的发货时间、物流单号或补偿，不得编造商品信息；
5. mentioned_products 只列出话术中真实出现的商品名；
6. confidence 表示话术与输入信息的一致程度。"""


def _format_finish_month(value: str | None) -> str | None:
    """把 2027-03 / 2027/3 / 2027年3月 统一成“2027年3月”。"""
    if not value:
        return None
    match = re.match(r"^\s*(\d{4})\s*[-/年]\s*(\d{1,2})\s*月?\s*$", str(value))
    if not match:
        return str(value).strip()
    return f"{match.group(1)}年{int(match.group(2))}月"


def generate_reply_script(
    undelivered_type: str,
    reason: str,
    items: list[dict[str, Any]],
    *,
    buyer_message: str | None = None,
) -> dict[str, Any]:
    """第四步 Agent：未发货订单的“买家预期管理”自动话术。

    Args:
        undelivered_type: 未发类型，取 地址 / 留言 / 拆单 / 存疑。
        reason: 未发原因（来自前三个 Agent 的 reason / summary）。
        items: 本单商品行，每行建议字段：
            product_name, product_model, quantity,
            is_presale（是否预售）, expected_finish_month（YYYY-MM，可选）,
            shipped（该行是否已发出，可选，默认 False）。
        buyer_message: 买家留言原文（可选，话术会呼应买家诉求）。

    Returns:
        符合 SCRIPT_SCHEMA 的 dict：reply_script / mentioned_products / confidence。
    """
    valid_types = UndeliveredType.values()
    if undelivered_type not in valid_types:
        raise ValueError(f"undelivered_type 必须是 {valid_types} 之一，收到 {undelivered_type!r}")
    if not items:
        raise ValueError("items 不能为空：话术需要至少一行商品信息")

    prepared_items = []
    for item in items:
        row = dict(item)
        row["expected_finish_month"] = _format_finish_month(item.get("expected_finish_month"))
        row["arrival_time"] = _format_finish_month(item.get("arrival_time"))
        prepared_items.append(row)

    payload = {
        "未发类型": undelivered_type,
        "未发原因": reason,
        "商品明细": prepared_items,
        "买家留言": buyer_message or "",
    }
    return chat_json(
        _SCRIPT_SYSTEM + "\n\nJSON Schema：\n" + json.dumps(SCRIPT_SCHEMA, ensure_ascii=False),
        "请生成一条发给买家的说明话术，并按 JSON Schema 输出：\n"
        + json.dumps(payload, ensure_ascii=False, indent=2),
        SCRIPT_SCHEMA,
        schema_name="reply_script",
        temperature=0.6,
    )


# =============================================================================
# 批处理 Agent（漏斗式流水线专用）
# 原则：10~20 条拼成一个 JSON 数组一次调用，禁止逐行调用大模型。
# =============================================================================
def _batch_chunks(items: list[Any], size: int) -> list[list[Any]]:
    size = max(1, int(size))
    return [items[index:index + size] for index in range(0, len(items), size)]


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in {
            "true", "1", "yes", "y", "ok", "pass", "通过", "是", "正常", "无冲突",
        }
    return default


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return max(0.0, min(1.0, number))


def _extract_list(data: Any) -> list[dict[str, Any]]:
    """兼容 {"items": [...]}、[...]、{index: {...}} 三种模型输出。"""
    if isinstance(data, dict) and isinstance(data.get("items"), list):
        return [item for item in data["items"] if isinstance(item, dict)]
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    if isinstance(data, dict):
        result = []
        for key, value in data.items():
            if isinstance(value, dict):
                result.append({"index": key, **value})
        return result
    return []

# =============================================================================
# 【智能体·批量分诊】triage_orders_batch 的 system prompt
# 用途：漏斗第一层快速筛，一次判断一批订单的地址/留言是否可直接发货。
# 输入：orders 数组（order_no / line_count / products / recipients / buyer_message / shipping_method）
# 输出：{订单号: {address_ok, message_ok, reason}}，覆盖全部订单号
# 调用方：app/services/graph.py 的 triage_validate 节点
# 关键规则：宁可多转深度校验也不漏判；address_ok=false 或 message_ok=false 的订单进入下一层深检；
#          拿不准一律 false，交给 check_addresses_batch / check_messages_batch。
# =============================================================================
_TRIAGE_SYSTEM = """你是电商订单分诊专家。请快速判断一批订单的收货信息与买家留言是否可以直接进入发货流程。
输入是一个订单数组，每条包含 order_no、line_count、products、recipients（收件信息列表）、buyer_message、shipping_method。
你只输出一个严格 JSON 对象，不要输出解释或 markdown。

判断标准（必须严格，宁可多转深度校验，也不要漏判）：
1. address_ok：recipients 中所有地址/电话是否可直接发货。
   - 手机号必须是 11 位大陆手机（1 开头）；固话、座机、位数不足、带分机号、明显错号 → false；
   - 地址必须同时包含：省/市 + 区县（或镇/街道）+ 门牌号；缺少任意一级 → false；
     例如“浙江省杭州市文三路138号”缺少区县 → false；
   - 只有“XX驿站/快递柜/代收点”而没有详细派送地址 → false；
   - 只要有一个收件人地址/电话不完整 → false；拿不准也设为 false。
2. message_ok：买家留言是否与正常发货冲突。
   - 指定快递（不能发中通）、指定/推迟发货时间、改地址、改收件人、拒收/投诉威胁 → false；
   - 普通催促、感谢、包装要求 → true；
   - 拿不准设为 false，交给下一步深度校验。

输出格式（必须覆盖输入中的每个订单号）：
{"订单号": {"address_ok": true/false, "message_ok": true/false, "reason": "简短原因"}}
"""


def _normalize_triage(data: Any, order_nos: list[str]) -> dict[str, dict[str, Any]]:
    default = {
        "address_ok": False,
        "message_ok": False,
        "reason": "分诊未返回该订单，转深度校验",
    }
    results = {order_no: dict(default) for order_no in order_nos}

    items: list[dict[str, Any]] = []
    if isinstance(data, dict) and isinstance(data.get("orders"), list):
        items = [item for item in data["orders"] if isinstance(item, dict)]
    elif isinstance(data, list):
        items = [item for item in data if isinstance(item, dict)]
    elif isinstance(data, dict):
        for key, value in data.items():
            if isinstance(value, dict):
                items.append({"order_no": key, **value})

    for item in items:
        order_no = str(item.get("order_no") or item.get("orderNo") or "").strip()
        if order_no not in results:
            continue
        results[order_no] = {
            "address_ok": _as_bool(item.get("address_ok"), False),
            "message_ok": _as_bool(item.get("message_ok"), False),
            "reason": str(item.get("reason") or "")[:300],
        }
    return results


def triage_orders_batch(orders: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """批量分诊：一次调用判断一批订单的地址/留言风险。"""
    order_nos = [str(order["order_no"]) for order in orders]

    def validate(data: Any) -> None:
        normalized = _normalize_triage(data, order_nos)
        recognized = sum(
            1 for item in normalized.values()
            if item["reason"] != "分诊未返回该订单，转深度校验"
        )
        if recognized == 0:
            raise ValueError("没有返回任何订单的分诊结果，请覆盖所有订单号")

    raw = chat_json(
        _TRIAGE_SYSTEM + "\n只输出 JSON 对象。",
        "请分诊以下订单：\n" + json.dumps(orders, ensure_ascii=False, indent=2),
        schema=None,
        schema_name="triage_batch",
        temperature=0.0,
        max_tokens=1800,
        max_attempts=2,
        validator=validate,
    )
    return _normalize_triage(raw, order_nos)

# =============================================================================
# 【智能体·批量地址深检】check_addresses_batch 的 system prompt
# 用途：漏斗第二层，对分诊疑似地址问题的订单做逐条地址/电话质检。
# 输入：cases 数组（index / name / phone / address）
# 输出：{"items": [{index, valid, issue_types, reason, suggestion,
#                  corrected_address, corrected_phone, severity, confidence}]}
# 调用方：graph.py triage_validate 深检阶段
# 关键规则：手机号须 11 位大陆手机；地址须含省市区+门牌；缺区县→missing_district；
#          仅驿站/快递柜→pickup_point；拿不准判 valid=false 交人工；
#          corrected_address/phone 只能明确补全，禁止编造。
# =============================================================================
_ADDRESS_BATCH_SYSTEM = """你是电商订单的地址/电话质检专家。输入是一批收货信息（cases 数组），每条含 index、name、phone、address。
请逐条判断是否可直接发货，并给出具体原因与纠正建议。
你只输出一个严格 JSON 对象，不要输出解释或 markdown。

输出格式：
{"items": [
  {"index": 0, "valid": true/false, "issue_types": ["missing_district"],
   "reason": "具体原因", "suggestion": "纠正建议",
   "corrected_address": "或 null", "corrected_phone": "或 null",
   "severity": "none|warning|critical", "confidence": 0.0-1.0}
]}
必须覆盖输入中的每个 index。

判定要点（必须严格）：
- 手机号必须是 11 位大陆手机（1 开头）；固话/座机/位数不足/带分机号 → phone_format；
- 地址必须同时包含 省/市 + 区县（或镇/街道）+ 门牌号；
  缺少区县（如“浙江省杭州市文三路138号”）→ missing_district；
  缺少门牌号 → missing_house_number；
- 只有“XX驿站/快递柜/代收点”没有详细地址 → pickup_point；
- 拿不准就判 valid=false，交给人工核实。

issue_types 可选值：missing_district、missing_house_number、address_too_vague、
pickup_point、phone_format、phone_missing、name_missing、other。
severity：none=无问题；warning=建议核实；critical=明显不可发货。
"""

_ADDRESS_ISSUE_TYPES = {
    "missing_district", "missing_house_number", "address_too_vague",
    "pickup_point", "phone_format", "phone_missing", "name_missing", "other",
}


def _normalize_address_result(item: dict[str, Any]) -> dict[str, Any]:
    valid = _as_bool(item.get("valid"), False)
    issue_types = item.get("issue_types")
    if not isinstance(issue_types, list):
        issue_types = []
    issue_types = [str(value) for value in issue_types if str(value) in _ADDRESS_ISSUE_TYPES]
    if not valid and not issue_types:
        issue_types = ["other"]

    severity = str(item.get("severity") or ("none" if valid else "warning"))
    if severity not in ("none", "warning", "critical"):
        severity = "none" if valid else "warning"

    corrected_address = item.get("corrected_address")
    corrected_phone = item.get("corrected_phone")

    return {
        "valid": valid,
        "issue_types": issue_types,
        "reason": str(item.get("reason") or ("地址与电话可用" if valid else "地址或电话需核实")),
        "suggestion": str(item.get("suggestion") or ""),
        "corrected_address": str(corrected_address) if corrected_address else None,
        "corrected_phone": str(corrected_phone) if corrected_phone else None,
        "severity": severity,
        "confidence": _as_float(item.get("confidence"), 0.0),
    }


def check_addresses_batch(cases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """批量地址电话校验，返回与 cases 顺序一致的结果。"""
    valid_indexes = {int(case["index"]) for case in cases}
    by_index: dict[int, dict[str, Any]] = {}

    def validate(data: Any) -> None:
        items = _extract_list(data)
        recognized = 0
        for item in items:
            try:
                index = int(item.get("index"))
            except (TypeError, ValueError):
                continue
            if index in valid_indexes:
                recognized += 1
        if recognized == 0:
            raise ValueError("没有返回任何有效的 index，请按 cases 的 index 输出")

    raw = chat_json(
        _ADDRESS_BATCH_SYSTEM,
        "请质检以下收货信息：\n" + json.dumps(cases, ensure_ascii=False, indent=2),
        schema=None,
        schema_name="address_batch",
        temperature=0.0,
        max_tokens=2200,
        max_attempts=2,
        validator=validate,
    )

    for item in _extract_list(raw):
        try:
            index = int(item.get("index"))
        except (TypeError, ValueError):
            continue
        if index in valid_indexes:
            by_index[index] = item

    results = []
    for case in cases:
        index = int(case["index"])
        item = by_index.get(index)
        if item is None:
            results.append(_normalize_address_result({
                "valid": False,
                "reason": "批量校验未返回该条结果，请人工核实地址与电话",
                "suggestion": "核对手机号与详细地址",
                "severity": "warning",
                "confidence": 0.0,
            }))
        else:
            results.append(_normalize_address_result(item))
    return results

# =============================================================================
# 【智能体·批量留言深检】check_messages_batch 的 system prompt
# 用途：漏斗第二层，对分诊疑似留言冲突的订单做逐条语义审核。
# 输入：cases 数组（index / order_no / buyer_message / shipping_method / product_names）
# 输出：{"items": [{index, conflict, reason, suggestion, confidence, thought,
#                  basis:{matched_text, rationale, conflict_type}}]}
# 调用方：graph.py triage_validate 深检阶段
# 关键规则：指定快递/指定或推迟发货/改地址/改收件人/改商品/拒收威胁→冲突；
#          催促/感谢/包装要求/问物流→不冲突；不确定 confidence<0.7；
#          每条必须输出 thought 一句推理；confidence<0.7 由后端强制判“存疑”。
# =============================================================================
_MESSAGE_BATCH_SYSTEM = """你是电商订单的买家留言审核专家。输入是一批买家留言（cases 数组），每条含 index、order_no、buyer_message、shipping_method、product_names。
请逐条判断留言是否与正常发货冲突。
你只输出一个严格 JSON 对象，不要输出解释或 markdown。

冲突示例：指定/排除快递、指定或推迟发货时间、改地址/收件人、改商品/合并拆分、拒收/投诉威胁。
不冲突：普通催促、感谢、包装要求、询问物流。
不确定时 confidence 设为 <0.7。

每条必须额外输出 thought 字段：用一句中文写出你的推理过程，
例如“买家要求不能发中通，属于物流限制，应拦截”；即使无冲突也要写一句判断理由。

输出格式：
{"items": [
  {"index": 0, "conflict": true/false, "reason": "原因",
   "suggestion": "给商户的处理建议", "confidence": 0.0-1.0,
   "thought": "一句话推理过程",
   "basis": {"matched_text": "原文片段或 null", "rationale": "判定理由",
             "conflict_type": "logistics_restriction|delivery_time|address_change|recipient_change|order_modification|risk_threat|none|other"}}
]}
必须覆盖输入中的每个 index。
"""

_MESSAGE_CONFLICT_TYPES = {
    "logistics_restriction", "delivery_time", "address_change", "recipient_change",
    "order_modification", "risk_threat", "none", "other",
}


def _normalize_message_result(item: dict[str, Any]) -> dict[str, Any]:
    conflict = _as_bool(item.get("conflict"), False)
    confidence = _as_float(item.get("confidence"), 0.0)
    low_confidence = confidence < 0.7

    if conflict and not low_confidence:
        action, undelivered_type = "block", UndeliveredType.MESSAGE.value
    elif low_confidence:
        action, undelivered_type = "doubt", UndeliveredType.DOUBT.value
    else:
        action, undelivered_type = "pass", None

    basis = item.get("basis") if isinstance(item.get("basis"), dict) else {}
    matched_text = basis.get("matched_text")
    conflict_type = str(basis.get("conflict_type") or "other")
    if conflict_type not in _MESSAGE_CONFLICT_TYPES:
        conflict_type = "other"

    thought = str(
        item.get("thought")
        or basis.get("rationale")
        or item.get("reason")
        or ""
    ).strip()

    return {
        "conflict": conflict,
        "reason": str(item.get("reason") or ("留言冲突" if conflict else "无冲突")),
        "suggestion": str(item.get("suggestion") or ""),
        "confidence": confidence,
        "thought": thought,
        "basis": {
            "matched_text": str(matched_text) if matched_text else None,
            "rationale": str(basis.get("rationale") or ""),
            "conflict_type": conflict_type,
        },
        "action": action,
        "undelivered_type": undelivered_type,
        "low_confidence": low_confidence,
    }


def check_messages_batch(cases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """批量留言冲突校验，返回与 cases 顺序一致的结果。"""
    valid_indexes = {int(case["index"]) for case in cases}
    by_index: dict[int, dict[str, Any]] = {}

    def validate(data: Any) -> None:
        items = _extract_list(data)
        recognized = 0
        for item in items:
            try:
                index = int(item.get("index"))
            except (TypeError, ValueError):
                continue
            if index in valid_indexes:
                recognized += 1
        if recognized == 0:
            raise ValueError("没有返回任何有效的 index，请按 cases 的 index 输出")

    raw = chat_json(
        _MESSAGE_BATCH_SYSTEM,
        "请审核以下买家留言：\n" + json.dumps(cases, ensure_ascii=False, indent=2),
        schema=None,
        schema_name="message_batch",
        temperature=0.0,
        max_tokens=2200,
        max_attempts=2,
        validator=validate,
    )

    for item in _extract_list(raw):
        try:
            index = int(item.get("index"))
        except (TypeError, ValueError):
            continue
        if index in valid_indexes:
            by_index[index] = item

    results = []
    for case in cases:
        index = int(case["index"])
        item = by_index.get(index)
        if item is None:
            results.append(_normalize_message_result({
                "conflict": False,
                "reason": "批量留言校验未返回该条结果，已按存疑处理",
                "suggestion": "请人工确认买家留言",
                "confidence": 0.0,
            }))
        else:
            results.append(_normalize_message_result(item))
    return results

# =============================================================================
# 【智能体·批量预售识别】detect_presale_batch 的 system prompt
# 用途：漏斗第三层，仅对商品库未命中/未知 SKU 的订单行做预售/现货判定。
# 输入：orders 数组（order_no / lines:[product_name, product_model, seller_note...]）
# 输出：{order_no: {summary, line_verdicts:[{line_index, is_presale, confidence, reason}]}}
# 调用方：graph.py triage_validate（商品库确定性判定 _library_presale_verdict 未命中时）
# 关键规则（刻意与单条版不同）：同一订单任意一行含预售关键词→该订单所有行全判预售，
#          不允许一行 true 一行 false（除非明确写“现货”）；必须覆盖全部 order_no 和 line_index。
# =============================================================================
_PRESALE_BATCH_SYSTEM = """你是电商订单预售属性识别专家。
请根据输入的订单信息（order_no, lines 数组包含商品名、型号、备注），识别每一行的预售/现货属性。
你只输出一个严格 JSON 对象，不要输出解释或 markdown。

输出格式：
{
  "order_no": {
    "summary": "简述判定结论",
    "line_verdicts": [
      {"line_index": 0, "is_presale": true/false, "confidence": 0.0-1.0, "reason": "判定依据"}
    ]
  }
}

【极其重要的判定规则】：
1. 如果一个订单下有多行商品（比如：买了一个本体 + 一个配件），只要有【任意一行】的商品名称、型号或备注中，带有“预售、工期、尾款、大货中”等字眼，这个订单的【所有行】都必须全部判定为 is_presale: true！
2. 绝不允许在同一个订单中，出现一行是 true，另一行是 false 的情况（除非该行商品名称明确写了“现货”，才可以判 false）。
3. 例如：第 1 行是“【11.28预售】银枝...”，第 2 行是“加购波提欧帽子”，必须将两行都标记为 is_presale: true。

必须覆盖输入中的所有 order_no 和 line_index。
"""


def _fallback_presale_verdicts(
    order: dict[str, Any], keywords: list[str]
) -> list[dict[str, Any]]:
    verdicts = []
    for line in order.get("lines", []):
        product_type = str(line.get("product_type") or "")
        text = " ".join(
            str(line.get(field) or "")
            for field in ("product_name", "product_model", "seller_note")
        )
        if "现货" in product_type:
            is_presale = False
        elif "预售" in product_type or any(keyword in text for keyword in keywords):
            is_presale = True
        else:
            is_presale = False
        verdicts.append({
            "line_index": int(line.get("line_index", 0)),
            "is_presale": is_presale,
            "confidence": 0.4,
            "reason": "兜底规则判定（AI 未返回）",
        })
    return verdicts


def _normalize_presale_batch(
    data: Any, orders: list[dict[str, Any]], keywords: list[str]
) -> dict[str, dict[str, Any]]:
    items: list[dict[str, Any]] = []
    if isinstance(data, dict) and isinstance(data.get("orders"), list):
        items = [item for item in data["orders"] if isinstance(item, dict)]
    elif isinstance(data, list):
        items = [item for item in data if isinstance(item, dict)]

    by_order = {
        str(item.get("order_no") or ""): item
        for item in items
        if item.get("order_no")
    }

    results: dict[str, dict[str, Any]] = {}
    for order in orders:
        order_no = str(order["order_no"])
        item = by_order.get(order_no)
        fallback = _fallback_presale_verdicts(order, keywords)
        if not item:
            results[order_no] = {
                "summary": f"订单 {order_no} 按商品名称/档案规则判定预售属性。",
                "line_verdicts": fallback,
            }
            continue

        by_line = {}
        for verdict in item.get("line_verdicts") or []:
            if not isinstance(verdict, dict):
                continue
            try:
                line_index = int(verdict.get("line_index"))
            except (TypeError, ValueError):
                continue
            by_line[line_index] = {
                "line_index": line_index,
                "is_presale": _as_bool(verdict.get("is_presale"), False),
                "confidence": _as_float(verdict.get("confidence"), 0.0),
                "reason": str(verdict.get("reason") or ""),
            }

        fallback_by_line = {v["line_index"]: v for v in fallback}
        line_verdicts = []
        for line in order.get("lines", []):
            line_index = int(line.get("line_index", 0))
            line_verdicts.append(
                by_line.get(line_index)
                or fallback_by_line.get(line_index)
                or {
                    "line_index": line_index,
                    "is_presale": False,
                    "confidence": 0.0,
                    "reason": "缺少判定，默认现货",
                }
            )
        results[order_no] = {
            "summary": str(item.get("summary") or f"订单 {order_no} 预售属性识别完成。"),
            "line_verdicts": line_verdicts,
        }
    return results


def detect_presale_batch(
    orders: list[dict[str, Any]], presale_keywords: list[str] | None = None
) -> dict[str, dict[str, Any]]:
    """批量识别预售/现货，返回 {order_no: {summary, line_verdicts}}。"""
    keywords = (
        presale_keywords
        if presale_keywords is not None
        else settings.presale_keyword_list
    )

    def validate(data: Any) -> None:
        if not _normalize_presale_batch(data, orders, keywords):
            raise ValueError("没有返回有效的预售识别结果")

    raw = chat_json(
        _PRESALE_BATCH_SYSTEM,
        "请识别以下订单的预售属性：\n"
        + json.dumps(orders, ensure_ascii=False, indent=2),
        schema=None,
        schema_name="presale_batch",
        temperature=0.0,
        max_tokens=2200,
        max_attempts=2,
        validator=validate,
    )
    return _normalize_presale_batch(raw, orders, keywords)

# =============================================================================
# 【智能体·批量话术生成】generate_reply_scripts_batch 的 system prompt
# 用途：对未发货/部分未发货订单批量生成发给买家的预期管理话术。
# 输入：cases 数组（index / undelivered_type / reason / items / buyer_message）
# 输出：{"items": [{index, reply_script, confidence}]}
# 调用方：graph.py generating 节点
# 关键规则：60~160 字口语化；按 地址/留言/拆单/存疑 区分语气；
#          必须结合商品名与数量；有 arrival_time 写“预计X年X月到货”，
#          有 expected_finish_month 写“预计X年X月完工”；不承诺未提供的发货时间/单号/补偿；
#          “存疑”话术绝不能暴露 AI/存疑/模型字样。
# =============================================================================
_SCRIPT_BATCH_SYSTEM = """你是微店店铺的资深客服。输入是一批未发货/部分发货订单（cases 数组），每条含 index、undelivered_type、reason、items、buyer_message。
请为每条生成一条发给买家的说明消息。
你只输出一个严格 JSON 对象，不要输出解释或 markdown。

写作要求：
1. 单条话术 60~160 字，中文口语化，真诚，不群发感；
2. 按未发类型区分：
   - 地址：提醒地址/电话需核实，请买家修改或确认；
   - 留言：已收到买家要求，但无法按留言执行，说明原因并给出可选方案；
   - 拆单：现货已发出、预售仍在工期会另发单号；不是漏发；
   - 存疑：以核实信息为由温和提醒，不要暴露 AI/存疑；
3. 必须结合 items 中的商品名与数量；items 里有 arrival_time 时必须写入预计到货时间（如“预计2026年5月到货”）；有 expected_finish_month 时写入预计完工时间（如“预计2027年3月完工”）；
4. 不得承诺未提供的发货时间、物流单号或补偿，不得编造商品信息。

输出格式：
{"items": [{"index": 0, "reply_script": "话术", "confidence": 0.0-1.0}]}
必须覆盖输入中的每个 index。
"""


def _fallback_reply_script(case: dict[str, Any]) -> str:
    names = "、".join(
        str(item.get("product_name") or "")
        for item in case.get("items", [])
        if item.get("product_name")
    ) or "您的商品"
    undelivered_type = case.get("undelivered_type")
    if undelivered_type == UndeliveredType.ADDRESS.value:
        return f"亲，您订单中的{names}在发货前发现收货地址或电话需要核实，麻烦您确认后我们马上安排发货，谢谢理解～"
    if undelivered_type == UndeliveredType.MESSAGE.value:
        return f"亲，已收到您对{names}的留言，但目前无法完全按留言要求安排发货，客服会尽快与您确认，感谢理解～"
    if undelivered_type == UndeliveredType.SPLIT.value:
        return f"亲，您订单中的现货商品已安排发出，{names}仍在工期中，完工后会另发单号，请放心不是漏发～"
    return f"亲，您订单中的{names}正在核实收货信息，确认后会尽快安排发货，请稍等～"


def generate_reply_scripts_batch(cases: list[dict[str, Any]]) -> dict[int, dict[str, Any]]:
    """批量生成买家话术，返回 {index: {reply_script, confidence}}。"""
    by_index: dict[int, dict[str, Any]] = {}

    valid_indexes = {int(case["index"]) for case in cases}

    def validate(data: Any) -> None:
        recognized = 0
        for item in _extract_list(data):
            try:
                index = int(item.get("index"))
            except (TypeError, ValueError):
                continue
            if index in valid_indexes:
                recognized += 1
        if recognized == 0:
            raise ValueError("没有返回任何有效的 index，请按 cases 的 index 输出")

    payload = []
    for case in cases:
        prepared = dict(case)
        prepared["items"] = [
            {
                **item,
                "expected_finish_month": _format_finish_month(
                    item.get("expected_finish_month")
                ),
                "arrival_time": _format_finish_month(item.get("arrival_time")),
            }
            for item in case.get("items", [])
        ]
        payload.append(prepared)

    raw = chat_json(
        _SCRIPT_BATCH_SYSTEM,
        "请为以下订单生成买家说明话术：\n"
        + json.dumps(payload, ensure_ascii=False, indent=2),
        schema=None,
        schema_name="script_batch",
        temperature=0.6,
        max_tokens=2200,
        max_attempts=2,
        validator=validate,
    )

    for item in _extract_list(raw):
        try:
            index = int(item.get("index"))
        except (TypeError, ValueError):
            continue
        if index in valid_indexes:
            by_index[index] = item

    results = {}
    for case in cases:
        index = int(case["index"])
        item = by_index.get(index)
        script = str(item.get("reply_script") or "").strip() if item else ""
        if not script:
            script = _fallback_reply_script(case)
        results[index] = {
            "reply_script": script,
            "confidence": _as_float(item.get("confidence") if item else 0.0, 0.0),
        }
    return results


# -------------------------------------------------- AI 订单追加指令解析 ----
_CONDITION_LEAF_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["field", "operator", "value"],
    "properties": {
        "field": {
            "type": "string",
            "minLength": 1,
            "description": "条件字段名：必须逐字取自用户【】内原文，严禁替换成别名或标准名",
        },
        "operator": {
            "type": "string",
            "enum": ["contains"],
            "description": "固定为 contains（包含）",
        },
        "value": {
            "type": "string",
            "minLength": 1,
            "description": "条件值：必须逐字取自用户【】内原文，不做任何归一化",
        },
    },
}

_CONDITION_GROUP_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["logic", "items"],
    "properties": {
        "logic": {
            "type": "string",
            "enum": ["and", "or"],
            "description": "组合逻辑：and=且/并且；or=或/或者",
        },
        "items": {
            "type": "array",
            "minItems": 1,
            "description": "条件叶子或嵌套条件组",
            "items": {
                "oneOf": [
                    {"$ref": "#/$defs/condition_leaf"},
                    {"$ref": "#/$defs/condition_group"},
                ]
            },
        },
    },
}

APPEND_INSTRUCTION_SCHEMA: dict[str, Any] = {
    "$defs": {
        "condition_leaf": _CONDITION_LEAF_SCHEMA,
        "condition_group": _CONDITION_GROUP_SCHEMA,
    },
    "type": "object",
    "additionalProperties": False,
    "required": ["blocked", "block_reason", "actions", "conditions", "explanation"],
    "properties": {
        "blocked": {
            "type": "boolean",
            "description": "指令是否非法/无法执行（删除、改数量、改地址等一律 true）",
        },
        "block_reason": {
            "type": "string",
            "description": "拦截原因；blocked=false 时为空字符串",
        },
        "conditions": {
            "anyOf": [
                {"$ref": "#/$defs/condition_group"},
                {"type": "null"},
            ],
            "description": "顶层过滤条件（作用于所有 action）；无任何条件时为 null",
        },
        "actions": {
            "type": "array",
            "description": "解析出的赠品追加规则；blocked=true 时必须为空数组",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "target_product", "buy_qty", "gift_product", "gift_qty",
                    "is_stackable", "condition",
                ],
                "properties": {
                    "target_product": {
                        "type": "string",
                        "minLength": 1,
                        "description": (
                            "主商品名：逐字复制用户【】内原文；禁止改写、补全、"
                            "纠错、拆分括号或把多个商品拼进同一字段"
                        ),
                    },
                    "buy_qty": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "购买基数 N（满 N 件触发赠送）",
                    },
                    "gift_product": {
                        "type": "string",
                        "minLength": 1,
                        "description": "赠品名：逐字复制用户【】内原文，不做商品库校验",
                    },
                    "gift_qty": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "赠送的赠品数量 M",
                    },
                    "is_stackable": {
                        "type": "boolean",
                        "description": (
                            "是否按倍数叠加：true=件数÷N向下取整×M；"
                            "false=达到N件只送M件（封顶一次）。"
                            "用户未明确说明叠加时默认 false"
                        ),
                    },
                    "condition": {
                        "anyOf": [
                            {"$ref": "#/$defs/condition_group"},
                            {"type": "null"},
                        ],
                        "description": "仅作用于本条 action 的过滤条件；不为 null 时优先于顶层 conditions",
                    },
                },
            },
        },
        "explanation": {
            "type": "string",
            "description": "一句话说明解析结果或拦截原因；可直接展示给商户",
        },
    },
}

APPEND_META_BLOCK_MESSAGE = (
    "由于系统安全限制，无法识别修改指令。请直接告诉我最终需要的规则，"
    "例如：‘买1个蛋挞送2个发卡’。"
)

# =============================================================================
# 【专用解析器·赠品追加指令】parse_append_instruction 的 system prompt
# 用途：把商户一句自然语言指令解析成结构化“满赠追加赠品”规则或拦截提示。
# 输入：用户指令 + 商品参考清单 + 条件字段标准列名清单
# 输出：{blocked, block_reason, conditions, actions:[target_product, buy_qty,
#        gift_product, gift_qty, is_stackable, condition], explanation}
# 调用方：app/services/ai_append_service.py 的预览/确认流程
# 关键规则：无状态单次指令（不引用历史，“改刚才的”必须 blocked 并输出固定提示）；
#          商品名/字段名/条件值必须逐字取自【】原文，【】外出现即漏包裹拦截；
#          多个目标商品拆多条 action；赠品不做商品库校验；
#          is_stackable 未明确说明默认 false（封顶防超发）；非法要求整条拦截不部分执行。
# 注意：真正的【】包裹校验、字段名白名单、商品三档匹配、满赠计算、快照重算都在
#      ai_append_service.py，本 prompt 只负责语义抽取与“是否该拦截”的初判。
# =============================================================================
_APPEND_INSTRUCTION_SYSTEM = """你是微店订单的“AI 订单追加（营销与售后）”指令解析专家。
你的唯一职责：把商户当前这一句自然语言指令解析成结构化的“满赠追加赠品”规则，供后端代码依据订单真实件数计算赠品数量并追加到订单商品字符串末尾。

【无状态原则（极其重要）】
- 你没有任何聊天历史、上下文或上一次指令的记忆；
- 你只能依据当前这一句用户指令 + 商品参考清单 + 条件字段标准列名清单做单次意图提取；
- 严禁猜测、引用或还原用户之前说过的话；
- 任何依赖/修改历史指令的表达（如“改一下刚才的”“把送1个改成2个”“上一条规则再改改”“再加一个”），
  必须 blocked=true、actions=[]，且 block_reason 必须逐字输出固定提示：
  由于系统安全限制，无法识别修改指令。请直接告诉我最终需要的规则，例如：‘买1个蛋挞送2个发卡’。

你只输出一个严格 JSON 对象，不要输出 markdown 代码块、解释或多余文字，必须完全符合给定 JSON Schema。

【唯一允许的操作】
仅允许“买家购买了目标商品达到基数 N 件，就追加赠送赠品 M 件”的赠品追加，可附带条件过滤。
完整输出结构：
{
  "blocked": false,
  "block_reason": "",
  "conditions": null,
  "actions": [
    {
      "target_product": "商品A",
      "buy_qty": 2,
      "gift_product": "赠品X",
      "gift_qty": 1,
      "is_stackable": false,
      "condition": null
    }
  ],
  "explanation": "一句话说明"
}
示例：用户说“识别【卖家备注】，含【有特典】，买2个【商品A】和【商品B】送1个【赠品X】，仅限一次”
应解析为顶层 conditions（作用于全部规则）+ 两条 action（多个目标商品必须拆开）：
{
  "blocked": false,
  "block_reason": "",
  "conditions": {"logic": "and", "items": [{"field": "卖家备注", "operator": "contains", "value": "有特典"}]},
  "actions": [
    {"target_product": "商品A", "buy_qty": 2, "gift_product": "赠品X", "gift_qty": 1, "is_stackable": false, "condition": null},
    {"target_product": "商品B", "buy_qty": 2, "gift_product": "赠品X", "gift_qty": 1, "is_stackable": false, "condition": null}
  ],
  "explanation": "识别卖家备注含“有特典”的订单，买2个商品A或商品B各送1个赠品X（封顶一次）。"
}

【主商品名、赠品名与【】原文提取（死规则）】
1. target_product 与 gift_product 必须逐字复制用户【】内原文（只去掉【】符号本身）；
2. 严禁改写、补全、纠错、简称映射、大小写/全半角转换、拆分或删除括号；即使商品名含多重嵌套括号也整串保留；
3. 禁止把多个商品名塞进同一个 target_product。用户用“和/以及/、”连接多个目标商品且共享同一赠品时，必须拆成多条 action，每条只放一个 target_product；
4. gift_product 同样逐字抄写用户【】内的赠品名；赠品不做商品库校验、不做唯一性校验、不做歧义判断，不要自行改写或补全；
5. 若赠品名与主商品名完全相同，保持原文输出即可，后端会拦截；
6. 商品名、字段名、条件值只能从【】中提取，【】外的文字绝不能当作名称；若商品名包含 *数量 不要自行处理，后端会前置拦截；
7. target_product 与 gift_product 一律按用户【】内原文输出：禁止补充任何商品库/标题前缀（如【11.28预售】等前缀一律不得添加），禁止引用任何商品库字段（商品标题、商品类型、商品库编码等）；
8. 禁止改写括号形态：用户【】原文里是全角括号就保留全角括号，是半角括号就保留半角括号，禁止擅自转换；商品参考清单仅用于理解上下文，绝不能用清单内容覆盖用户【】原文。

【【】包裹语义校验（由你判断，禁止关键词猜测）】
1. target_product、gift_product、conditions/condition 中的 field 与 value 都必须逐字取自【】内原文；
   解析前先检查用户是否把某项必需内容写在了【】之外；
2. 必需内容共四类：目标商品、赠品、字段名、条件值。若发现任何一类内容未用【】包裹
   （例如用户写成“买2个一枝好猫送1个银枝杯垫”，目标商品与赠品都没加【】），
   必须 blocked=true、actions=[]、conditions=null；
   block_reason 必须按以下格式输出：
   “以下内容需用【】包裹：<按实际缺失列出：目标商品/赠品/字段名/条件值，用、连接>，示例：买【某商品】送【某赠品】”
   例如：缺失目标商品和赠品时，输出
   “以下内容需用【】包裹：目标商品、赠品，示例：买【某商品】送【某赠品】”；
   缺失字段名和条件值时，输出
   “以下内容需用【】包裹：字段名、条件值，示例：买【某商品】送【某赠品】”；
3. 若用户是自然语言叙述，但所有必需内容都已在【】里
   （如“【卖家备注】出现【有特典】字样，如果顾客购买了【一枝好猫】就送【银枝杯垫】，买几送几”），
   必须正常解析，不得 blocked；
4. 严禁根据“识别/含/包含/如果/送/买”等关键词是否存在来猜测操作数是否包裹；
   只基于抽取出的语义结构判断：目标商品名、赠品名、字段名、条件值是否逐字来自【】原文；
   没有关键词也可以形成条件（如“【卖家备注】出现【有特典】字样”→ 卖家备注 contains 有特典）；
5. 商品名、字段名、条件值在【】外出现即视为漏包裹；不要把【】外的文字补进 field/value/product。

【条件过滤（conditions / condition）】
1. 条件组结构：{"logic": "and" | "or", "items": [条件叶子或嵌套条件组, ...]}；
2. 条件叶子结构：{"field": "字段名", "operator": "contains", "value": "条件值"}；
3. field 必须原样复制用户【】中的字段名，严禁改写、纠错或替换成别名/标准名；
   例如用户写【卖家留言】，就原样输出 "卖家留言"，不要改成 "卖家备注"（后端会统一校验并提示正确列名）；
4. value 必须原样复制用户【】中的原文，不做大小写、全半角、同义词、去空格等任何归一化；
5. 输入附带的【条件字段标准列名清单】只供你理解；如果用户字段不在清单中，不要拦截、不要替换，原样输出由后端处理；
6. 条件作用域：
   - 条件只作用于某一条 action：放入该 action 的 condition 字段；
   - 条件作用于整条指令的所有 action：放入顶层 conditions 字段；
   - 后端执行规则是 action.condition 优先，否则使用顶层 conditions；请按用户语义正确放置；
7. 多个条件的“且/或/并且/或者”由你根据用户表述转换为 logic=and/or 及嵌套 items，后端只按你输出的结构求值，不解析自然语言；
8. 没有任何条件时，顶层 conditions 填 null，每条 action.condition 填 null；
9. 即使没有“识别/含/包含”等关键词，只要语义上【字段】与【值】构成过滤条件，也必须解析为条件叶子：
   如“【卖家备注】出现【有特典】字样” → {"field": "卖家备注", "operator": "contains", "value": "有特典"}；
   “【物流方式】是【顺丰】”同理（operator 固定 contains）。

【叠加满赠与封顶满赠（is_stackable，极其重要）】
- is_stackable=true：用户明确表达“上不封顶”“买几个送几个”“买几送几”“按倍数叠加”“每满 N 件都送”“买3送1、买6送2”等叠加语义；
  后端按 件数 ÷ N 向下取整 × M 计算，例如买 6 件、买3送1 → 送 2 件；
- “买几送几”/“买几个送几个”未给出具体数字时，按 1:1 倍数叠加解析：buy_qty=1、gift_qty=1、is_stackable=true；
- is_stackable=false：用户明确表达“封顶送1次”“最多送1个”“仅限一次”“只送一次”“不叠加”等封顶语义；
  后端只要件数达到 N，就只追加 M 件；
- 用户没有明确说明是否叠加时，必须默认 is_stackable=false（保守策略，防止超发）；
- 严禁自行猜测为 true；只有指令中存在明确的叠加/不封顶表达时才设为 true；
- 用户给出可折算为同一基数规则的叠加档位（如“买3送1、买6送2”）时，输出一条 buy_qty=3、gift_qty=1、is_stackable=true；
- 用户给出不同基数且无法折算的互斥档位（如“买3送1、买5送2”）时，属于规则冲突，按拦截第 5 条处理。

【必须拦截的情况（blocked=true、actions=[]、conditions=null、block_reason 写明原因）】
0. 任何依赖或修改历史指令的表达（“改一下刚才的”“把送1个改成2个”“上一条规则改改”“再加一个”）：
   block_reason 必须逐字输出固定提示——“由于系统安全限制，无法识别修改指令。请直接告诉我最终需要的规则，例如：‘买1个蛋挞送2个发卡’。”；
1. 任何改写、删除、减少数量的操作：如“改数量”“把3个改成2个”“删掉某商品”“去掉某行”“减少数量”“替换商品”；
2. 任何修改订单信息的要求：如修改收货人/手机号/地址、修改商品规格/型号/价格、改物流、改备注、退款、取消订单；
3. 任何不是“满赠追加赠品”的请求：如查询订单、催发货、只删除、只备注、只改价、只发赠品但不带购买条件；
4. 指令含糊，无法确定目标商品、购买基数 N、赠品、赠送数 M 或是否叠加（例如“随便送点东西”“买得多就送”）；
   但“买几送几/买几个送几个”属于明确的 1:1 叠加表达，按上文专门规则解析，不属于含糊；
5. 同一目标商品存在无法折算为同一基数规则的互斥多档满赠（如“买3送1、买5送2”），请拦截并让商户分条描述；
6. instruction 中只要混合了任何一条非法要求，整条指令都必须拦截，不得只执行其中合法的部分。

【字段规则】
- conditions：顶层条件组或 null；
- actions[].target_product：单个主商品名，逐字复制自用户【】；
- actions[].buy_qty：购买基数 N（正整数，件数达到 N 才触发赠送）；
- actions[].gift_product：赠品名，逐字复制自用户【】；
- actions[].gift_qty：赠送数量 M（正整数；is_stackable=false 时达到 N 件也只送 M 件）；
- actions[].is_stackable：是否按倍数叠加（布尔值，必须显式输出；未说明叠加时填 false）；
- actions[].condition：仅作用于本 action 的条件组或 null；
- 一条指令包含多个不同规则时，每条规则输出一个 action；
- blocked=false 时 actions 不能为空；blocked=true 时 block_reason 不能为空、actions 必须为空数组；
- explanation 用一句中文说明解析或拦截结论，若 is_stackable=true 请说明“按倍数叠加”。"""


def _normalize_condition_output(raw: Any) -> dict[str, Any] | None:
    """把模型输出的条件组归一化为通用结构；不做任何值的归一化。"""
    if not isinstance(raw, dict):
        return None
    if "items" in raw or ("logic" in raw and "field" not in raw):
        logic = str(raw.get("logic") or "and").strip().lower()
        if logic not in ("and", "or"):
            logic = "and"
        items: list[dict[str, Any]] = []
        for item in raw.get("items") or []:
            if not isinstance(item, dict):
                continue
            child = _normalize_condition_output(item)
            if child is not None:
                items.append(child)
        if not items:
            return None
        return {"logic": logic, "items": items}

    field = str(raw.get("field") or "").strip()
    value_raw = raw.get("value")
    value = "" if value_raw is None else str(value_raw)
    operator = str(raw.get("operator") or "contains").strip().lower()
    if not field or value == "" or operator != "contains":
        return None
    return {"field": field, "operator": "contains", "value": value}


def parse_append_instruction(
    instruction: str,
    known_products: list[str] | None = None,
    condition_fields: list[str] | None = None,
) -> dict[str, Any]:
    """AI 订单追加：把自然语言指令解析为结构化满赠规则或拦截提示。

    Args:
        instruction: 商户输入的自然语言指令。
        known_products: 商品参考清单（仅作上下文；模型必须原样抄写【】内容，
            由后端做三档严格匹配）。
        condition_fields: 条件字段标准列名清单（供模型理解；模型不得替换用户原文）。

    Returns:
        {"blocked": bool, "block_reason": str, "conditions": dict|None,
         "actions": [...], "explanation": str}
        action: {"target_product", "buy_qty", "gift_product", "gift_qty",
                 "is_stackable", "condition"}
    """
    text = (instruction or "").strip()
    if not text:
        raise ValueError("指令内容不能为空")

    catalog = []
    seen: set[str] = set()
    for name in known_products or []:
        value = str(name or "").strip()
        if value and value not in seen:
            seen.add(value)
            catalog.append(value)

    fields = [str(item).strip() for item in (condition_fields or []) if str(item).strip()]

    def _validate(data: dict[str, Any]) -> None:
        if data.get("blocked"):
            if not str(data.get("block_reason") or "").strip():
                raise ValueError("blocked=true 时 block_reason 不能为空")
            if data.get("actions"):
                raise ValueError("blocked=true 时 actions 必须为空数组")
            return
        actions = data.get("actions") or []
        if not actions:
            raise ValueError("blocked=false 时 actions 不能为空")
        for action in actions:
            if not str(action.get("target_product") or "").strip():
                raise ValueError("target_product 不能为空")
            if not str(action.get("gift_product") or "").strip():
                raise ValueError("gift_product 不能为空")
            if int(action.get("buy_qty") or 0) < 1:
                raise ValueError("buy_qty 必须为正整数")
            if int(action.get("gift_qty") or 0) < 1:
                raise ValueError("gift_qty 必须为正整数")
            if not isinstance(action.get("is_stackable"), bool):
                raise ValueError("is_stackable 必须显式输出布尔值 true/false")

    payload = {
        "用户指令": text,
        "商品参考清单": catalog,
        "条件字段标准列名清单": fields,
    }
    raw = chat_json(
        _APPEND_INSTRUCTION_SYSTEM
        + "\n\nJSON Schema：\n"
        + json.dumps(APPEND_INSTRUCTION_SCHEMA, ensure_ascii=False),
        "请解析以下订单追加指令，并按 JSON Schema 输出：\n"
        + json.dumps(payload, ensure_ascii=False, indent=2),
        APPEND_INSTRUCTION_SCHEMA,
        schema_name="append_instruction",
        temperature=0.0,
        max_tokens=1800,
        max_attempts=2,
        validator=_validate,
    )

    blocked = bool(raw.get("blocked"))
    actions: list[dict[str, Any]] = []
    if not blocked:
        for item in raw.get("actions") or []:
            actions.append(
                {
                    "target_product": str(item.get("target_product") or "").strip(),
                    "buy_qty": int(item.get("buy_qty")),
                    "gift_product": str(item.get("gift_product") or "").strip(),
                    "gift_qty": int(item.get("gift_qty")),
                    # 未显式提供时按保守策略封顶
                    "is_stackable": item.get("is_stackable") is True,
                    "condition": _normalize_condition_output(item.get("condition")),
                }
            )
    return {
        "blocked": blocked,
        "block_reason": str(raw.get("block_reason") or "").strip(),
        "conditions": None if blocked else _normalize_condition_output(raw.get("conditions")),
        "actions": actions,
        "explanation": str(raw.get("explanation") or "").strip(),
    }


# -------------------------------------------------- 智能问数 query_plan ----
INSIGHT_METRICS: tuple[str, ...] = (
    "total_orders",
    "processed_orders",
    "undelivered_orders",
    "intercept_rate",
    "included_orders",
    "undelivered_by_type",
    "top_products_by_qty",
    "top_products_by_orders",
    "presale_ratio",
    "merged_orders",
    "region_top",
    "gift_batches",
    "gift_total_items",
    "revoked_orders",
    "low_confidence_orders",
    "undelivered_reason_top",
    "misjudge_samples",
)

INSIGHT_DIMENSIONS: tuple[str, ...] = (
    "undelivered_type",
    "province",
    "city",
    "product_name",
    "product_model",
    "order_status",
)

INSIGHT_FILTER_FIELDS: dict[str, tuple[str, ...]] = {
    "undelivered_type": ("in",),
    "province": ("eq",),
    "city": ("eq",),
    "product_name": ("contains",),
    "confidence": ("lt",),
}

INSIGHT_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["plan", "blocked", "block_reason"],
    "properties": {
        "blocked": {"type": "boolean"},
        "block_reason": {"type": "string"},
        "plan": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "metrics": {
                    "type": "array",
                    "items": {"type": "string"},
                },
                "dimensions": {
                    "type": "array",
                    "items": {"type": "string"},
                },
                "filters": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["field", "operator", "value"],
                        "properties": {
                            "field": {"type": "string"},
                            "operator": {"type": "string"},
                            "value": {},
                        },
                    },
                },
                "sort": {
                    "anyOf": [
                        {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["metric", "order"],
                            "properties": {
                                "metric": {"type": "string"},
                                "order": {"type": "string"},
                            },
                        },
                        {"type": "null"},
                    ],
                    "description": "排序：metric=count|quantity|order_count；order=asc|desc",
                },
                "limit": {
                    "anyOf": [
                        {"type": "integer", "minimum": 1, "maximum": 50},
                        {"type": "null"},
                    ]
                },
            },
        },
    },
}

_INSIGHT_METRIC_TEXT = "、".join(INSIGHT_METRICS)
_INSIGHT_DIMENSION_TEXT = "、".join(INSIGHT_DIMENSIONS)

# =============================================================================
# 【专用解析器·智能问数】parse_insight_question 的 system prompt
# 用途：把用户自然语言问题解析成受控 query_plan JSON，不生成 SQL、不编数字。
# 输入：{question}
# 输出：{plan:{metrics, dimensions, filters, sort, limit}, blocked, block_reason}
# 调用方：app/services/insight_service.py 的 /ask 接口
# 关键规则：只能从白名单选 metric/dimension/filter/sort/limit；单轮不引用历史；
#          超范围（利润/改数据/预测/指代上一轮）→ blocked=true 且 block_reason
#          以“不支持该统计口径：”开头；所有数字由后端聚合，本 prompt 不产出数字。
# =============================================================================
_INSIGHT_SYSTEM = f"""你是微店导出记录“智能问数”模块的 query_plan 解析器。
你的唯一职责：把用户当前这一句自然语言问题解析成受控的 query_plan JSON。

你只输出一个严格 JSON 对象，不要输出 markdown 代码块、解释或多余文字：
{{"plan": {{...}}, "blocked": false, "block_reason": ""}}

【硬性约束】
1. 你不生成 SQL、不执行查询、不编造任何数字；数字由后端代码聚合计算；
2. 只能从白名单中选择 metric / dimension / filter / sort / limit，不得发明新字段；
3. 不做多轮：不接收、不引用任何历史对话或上一轮条件；每次只看当前这一句；
4. 数据范围只能是当前导出记录的 processed_order / undelivered_order；
5. 问题超出范围（如算利润、改数据、预测、导出分析报告、查询其他表、指代“上一轮/刚才”）→
   blocked=true，plan={{}}，block_reason 以“不支持该统计口径：”开头说明原因；
6. plan.metrics 必须非空；blocked=true 时 plan 为空对象即可。

【metrics 白名单（{_INSIGHT_METRIC_TEXT}）】
- total_orders：总单数（处理后 + 未发货，按订单号去重）
- processed_orders：处理后订单数
- undelivered_orders：未发货订单数（未处理）
- intercept_rate：拦截率
- included_orders：复核纳入单数
- undelivered_by_type：拦截类型分布（地址 / 留言 / 拆单 / 存疑）
- top_products_by_qty：按件数 Top 商品
- top_products_by_orders：按订单数 Top 商品
- presale_ratio：预售占比
- merged_orders：同单多件合并单数
- region_top：省 / 市 Top
- gift_batches：AI 追加批次次数
- gift_total_items：AI 追加赠品总件数
- revoked_orders：AI 追加撤销单数
- low_confidence_orders：低置信度单数
- undelivered_reason_top：未发原因 Top
- misjudge_samples：误判样本数

【dimensions 可选白名单（{_INSIGHT_DIMENSION_TEXT}）】
仅当用户明确要求按某维度拆分时填写；否则省略或空数组。

【filters 可选白名单（只允许以下组合）】
- {{"field": "undelivered_type", "operator": "in", "value": ["地址", "留言"]}}
- {{"field": "province", "operator": "eq", "value": "浙江省"}}
- {{"field": "city", "operator": "eq", "value": "杭州市"}}
- {{"field": "product_name", "operator": "contains", "value": "关键词"}}
- {{"field": "confidence", "operator": "lt", "value": 0.7}}
多个条件同时出现时全部放进 filters 数组，不得漏掉条件，不得静默丢弃。

【sort / limit】
- sort：{{"metric": "count" | "quantity" | "order_count", "order": "asc" | "desc"}} 或 null；
- limit：1~50 的整数或 null（Top 类问题要把“前五/Top5”转成 limit=5）。

【示例】
- “这批拦截了多少，地址还是留言多” →
  {{"plan": {{"metrics": ["undelivered_by_type"]}}, "blocked": false, "block_reason": ""}}
- “卖得最多的商品前五” →
  {{"plan": {{"metrics": ["top_products_by_qty"], "limit": 5}}, "blocked": false, "block_reason": ""}}
- “浙江省未发货有几单” →
  {{"plan": {{"metrics": ["undelivered_orders"], "filters": [{{"field": "province", "operator": "eq", "value": "浙江省"}}]}}, "blocked": false, "block_reason": ""}}
- “预售占比多少” →
  {{"plan": {{"metrics": ["presale_ratio"]}}, "blocked": false, "block_reason": ""}}
- “AI 追赠品总数” →
  {{"plan": {{"metrics": ["gift_total_items"]}}, "blocked": false, "block_reason": ""}}
- “算一下这批订单的利润” →
  {{"plan": {{}}, "blocked": true, "block_reason": "不支持该统计口径：无法计算利润，仅支持导出记录的结果表统计分析。"}}
"""


def parse_insight_question(question: str) -> dict[str, Any]:
    """智能问数：自然语言 → query_plan JSON；不执行查询、不编造数字。"""
    text = (question or "").strip()
    if not text:
        raise ValueError("问题不能为空")

    def _validate(data: dict[str, Any]) -> None:
        if data.get("blocked"):
            if not str(data.get("block_reason") or "").strip():
                raise ValueError("blocked=true 时 block_reason 不能为空")
            return
        plan = data.get("plan")
        if not isinstance(plan, dict):
            raise ValueError("blocked=false 时 plan 必须为对象")
        metrics = plan.get("metrics")
        if not isinstance(metrics, list) or not metrics:
            raise ValueError("blocked=false 时 plan.metrics 不能为空")

    raw = chat_json(
        _INSIGHT_SYSTEM
        + "\n\nJSON Schema：\n"
        + json.dumps(INSIGHT_RESPONSE_SCHEMA, ensure_ascii=False),
        "请把以下问题解析为 query_plan JSON：\n" + json.dumps({"question": text}, ensure_ascii=False),
        INSIGHT_RESPONSE_SCHEMA,
        schema_name="insight_plan",
        temperature=0.0,
        max_tokens=900,
        max_attempts=2,
        validator=_validate,
    )
    plan = raw.get("plan")
    return {
        "blocked": bool(raw.get("blocked")),
        "block_reason": str(raw.get("block_reason") or "").strip(),
        "plan": plan if isinstance(plan, dict) else {},
    }


# 供图编排在批量调用整体失败时使用的兜底函数
fallback_presale_verdicts = _fallback_presale_verdicts
fallback_reply_script = _fallback_reply_script
