"""处理任务服务：Excel 导入、字段映射、任务状态查询、拆单确认、失败重试。

接口层只做参数/响应转换，业务逻辑集中在这里。

"""

from __future__ import annotations

import io
import json
import logging
import re
import time
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, time as dt_time
from pathlib import Path
from typing import Any

from openpyxl import load_workbook
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError

from app.core.config import get_settings
from app.core.constants import LogLevel, TaskStatus
from app.core.db import SessionLocal
from app.core.errors import BusinessError, NotFoundError, ServiceUnavailableError
from app.core.llm import chat_json
from app.models import (
    ExportRecord,
    OperationLog,
    ProcessTask,
    RawOrder,
    ShopProduct,
)
from app.services.queue import enqueue_resume, enqueue_run

logger = logging.getLogger(__name__)
settings = get_settings()

MAX_ROWS = 5000

# 标准字段 -> 可接受的表头别名。
# 匹配规则：忽略大小写、前后空格、下划线/斜杠/连字符/括号等符号，
# 因此 "Order ID"、"order_id"、"订单ID" 会被归一化为同一个 key。
_HEADER_ALIASES: dict[str, list[str]] = {
    "order_no": [
        "订单编号", "订单号", "主订单号", "平台订单号", "主订单编号", "平台订单编号",
        "订单ID", "订单id", "订单号码", "订单编码", "订单序号",
        "order_no", "order_no.", "order_id", "orderid", "order number", "orderno",
    ],
    "product_id": [
        "商品ID", "商品id", "商品编号", "本店商品ID", "商品编码", "货号",
        "product_id", "productid", "item_id", "itemid", "goods_id", "goodsid",
    ],
    "sku_id": [
        "SKU ID", "SKU编号", "商品SKU ID", "SKU", "SKU_ID", "skuid", "sku",
        "型号ID", "规格ID", "商品SKUID",
    ],
    "order_status": [
        "订单状态", "订单状态(平台)", "平台订单状态", "订单状态（平台）",
        "order_status", "orderstatus",
    ],
    "refund_status": [
        "退款状态", "售后状态", "退款/售后状态", "退款状态(平台)",
        "refund_status", "refundstatus",
    ],
    "paid_at": [
        "支付时间", "付款时间", "支付日期", "付款日期", "成交时间",
        "paid_at", "paidat", "pay_time", "paytime", "payment_time",
    ],
    "product_name": [
        "商品名称", "商品名", "商品标题", "宝贝名称", "宝贝标题", "品名",
        "product_name", "productname", "item_name", "itemname", "goods_name",
    ],
    "product_model": [
        "商品型号", "型号", "规格", "商品规格", "规格名称", "款式",
        "SKU名称", "SKU规格", "product_model", "productmodel", "model", "spec",
    ],
    "quantity": [
        "商品件数", "件数", "数量", "购买数量", "商品数量", "购买件数", "下单数量",
        "qty", "quantity", "num",
    ],
    "buyer_message": [
        "买家留言", "买家备注", "留言", "买家留言/备注", "客户留言", "顾客留言",
        "买家留言备注", "buyer_message", "buyermessage", "buyer_remark",
        "customer_message", "customer_note",
    ],
    "seller_note": [
        "卖家备注", "商家备注", "卖家留言", "商家留言", "客服备注", "内部备注",
        "备注", "seller_note", "sellernote", "seller_remark",
        "merchant_note", "merchant_remark",
    ],
    "shipping_method": [
        "物流方式", "物流", "快递", "快递公司", "物流公司", "配送方式", "发货方式",
        "shipping_method", "shippingmethod", "logistics", "express",
    ],
    "recipient_name": [
        "收货人/提货人姓名", "收货人/提货人", "收货人", "收件人", "收件人姓名",
        "联系人", "提货人", "收货人姓名", "收货人名", "收件人名", "姓名", "联系人姓名",
        "receiver", "recipient_name", "recipientname", "consignee", "contact_name",
    ],
    "recipient_phone": [
        "收货人/提货人手机号", "手机号", "手机", "电话", "联系电话", "收件人电话",
        "收货人手机号", "手机号码", "电话号码", "联系方式", "收件人手机",
        "联系人电话", "联系手机", "收货手机", "收件手机", "收货人电话",
        "收货人联系方式", "提货人电话", "提货人手机", "提货人手机号", "收货电话",
        "phone", "mobile", "tel",
        "recipient_phone", "recipientphone", "receiver_phone", "contact_phone",
    ],
    "recipient_address": [
        "收货/提货详细地址", "收货/提货地址", "详细地址", "收货地址", "地址",
        "收件地址", "收货人地址", "收件人地址", "联系地址", "邮寄地址",
        "address", "recipient_address", "recipientaddress",
        "shipping_address", "receiver_address",
    ],
    "order_template_info": [
        "下单模板信息", "模板信息", "下单模板", "模板", "template", "order_template",
    ],
}

_FIELD_LABELS = {
    "order_no": "订单编号",
    "product_id": "商品ID",
    "sku_id": "SKU ID",
    "order_status": "订单状态",
    "refund_status": "退款状态",
    "paid_at": "支付时间",
    "product_name": "商品名称",
    "product_model": "商品型号",
    "quantity": "商品件数",
    "buyer_message": "买家留言",
    "seller_note": "卖家备注",
    "shipping_method": "物流方式",
    "recipient_name": "收货人/提货人姓名",
    "recipient_phone": "收货人/提货人手机号",
    "recipient_address": "收货/提货详细地址",
    "order_template_info": "下单模板信息",
}

_LABEL_TO_FIELD = {label: field for field, label in _FIELD_LABELS.items()}

# 导入必需字段：缺任一整列直接拒绝上传（在创建任务/写 raw_order/投递之前）
_REQUIRED_FIELDS: tuple[str, ...] = ("order_no", "product_name", "quantity")
_REQUIRED_FIELD_ALIASES: dict[str, str] = {
    "order_no": "订单号/主订单号/平台订单号",
    "product_name": "商品标题/品名/宝贝名称",
    "quantity": "件数/数量/购买数量",
}

# 告诉 DeepSeek 每个标准字段的含义（key 使用中文标准字段名）
_STANDARD_FIELD_DESCRIPTIONS = {
    "订单编号": "平台订单编号，常见叫法：订单号、主订单号、平台订单号、订单ID",
    "商品ID": "本店商品ID / 商品编号 / 货号",
    "SKU ID": "商品规格（SKU）编号，常见叫法：SKU ID、型号ID、规格ID",
    "订单状态": "平台订单状态，如待发货、已发货、已关闭",
    "退款状态": "退款/售后状态",
    "支付时间": "买家支付/付款时间",
    "商品名称": "商品名称 / 商品标题 / 品名",
    "商品型号": "商品型号 / 规格 / 款式",
    "商品件数": "购买数量 / 件数",
    "买家留言": "买家留给商家的话、买家备注",
    "卖家备注": "商家内部备注、客服备注",
    "物流方式": "快递公司 / 物流公司 / 配送方式",
    "收货人/提货人姓名": "收件人 / 联系人 / 提货人姓名",
    "收货人/提货人手机号": "手机号 / 电话 / 联系电话",
    "收货/提货详细地址": "详细收货地址 / 收件地址",
    "下单模板信息": "下单模板 / 模板信息",
}

@dataclass
class ParsedExcel:
    """Excel 解析结果（含 AI 字段映射报告）。"""

    rows: list[dict[str, Any]]
    fields: list[str]
    ignored_headers: list[str]
    field_mapping: dict[str, str | None]
    mapping_mode: str
    fallback_reason: str | None
    headers: list[str]
    mapping_report: dict[str, Any]


def _normalize(value: Any) -> str:
    """表头归一化：忽略大小写、空格、下划线/斜杠/连字符、括号及括号内注释。

    例："Order ID "、"order_id"、"订单ID（必填）" 都能归一化为可匹配的 key。
    """
    # NFKC：全角字母/数字/括号/冒号统一转半角
    text = unicodedata.normalize("NFKC", str(value or "")).strip().replace("\ufeff", "")
    # 去掉括号及其内部注释（如“订单编号（必填）”）
    text = re.sub(r"[（(][^）)]*[）)]", "", text)
    text = text.replace("（", "(").replace("）", ")").replace("：", ":")
    text = text.replace("　", "").replace("\n", "").replace("\r", "").replace("\t", "")
    for char in (" ", "_", "/", "\\", "-", "(", ")", ":", "#", "*", "·", ".", "、"):
        text = text.replace(char, "")
    return text.lower()


_ALIAS_INDEX: dict[str, str] = {}
for _field, _aliases in _HEADER_ALIASES.items():
    for _alias in _aliases:
        _ALIAS_INDEX[_normalize(_alias)] = _field


def _build_header_map(headers: list[str]) -> tuple[dict[str, int], list[str]]:
    """遍历首行，建立“标准字段 -> 列索引”映射，不依赖任何列顺序。

    同一字段出现多个别名列时取最左边一列；无法识别的列名记录到 ignored。
    """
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


def _normalize_ai_mapping(
    data: dict[str, Any], headers: list[str]
) -> dict[str, str | None]:
    """把模型输出统一成 {标准字段名: Excel 列名}。

    模型可能输出两种方向，这里都兼容：
    - 标准字段 -> Excel 列名（如 {"订单编号": "客户下单编号"}）
    - Excel 列名 -> 标准字段（如 {"客户下单编号": "订单编号"}）
    无法识别的 key/value 直接忽略，不报错。
    """
    label_set = set(_STANDARD_FIELD_DESCRIPTIONS)
    header_set = {header for header in headers if header}
    normalized: dict[str, str | None] = {}

    for raw_key, raw_value in data.items():
        key = str(raw_key).strip()
        value = str(raw_value).strip() if raw_value is not None else None

        if key in label_set and value in header_set:
            normalized[key] = value
        elif value in label_set and key in header_set:
            normalized.setdefault(value, key)

    return normalized


def _map_headers_with_ai(
    headers: list[str], sample_values: dict[str, str]
) -> dict[str, str | None]:
    """调用 DeepSeek 做表头语义映射；失败由调用方降级到别名匹配。

    这里故意不传严格 JSON Schema：DeepSeek 对复杂 Schema 支持不稳定，
    改为自然语言约束，解析后再自行归一化与校验，允许模型只输出部分字段。
    """
    if not headers:
        raise ValueError("没有可映射的表头")

    header_lines = "\n".join(f"- {header}" for header in headers)
    sample_lines = "\n".join(
        f"- {header}：{value}" for header, value in sample_values.items()
    ) or "（无示例数据）"
    field_lines = "\n".join(
        f"- {label}：{description}"
        for label, description in _STANDARD_FIELD_DESCRIPTIONS.items()
    )

    system_prompt = f"""你是电商订单 Excel 表头的语义映射专家。请逐列阅读 Excel 列名，把有意义的列映射到系统标准字段。

系统标准字段（JSON 的 key 只能使用这些名称，必须逐字一致）：
{field_lines}

输出要求：
1. 输出一个 JSON 对象：key 是上面的标准字段名，value 是 Excel 列名原文（逐字一致）或 null；
2. 请逐列分析，语义相近、包含关系都要映射。忽略列名中的括号与后缀（如“必填”“勿删”“选填”），提取核心词：
   “客户下单编号/主订单号/平台订单号” → 订单编号，
   “快递公司/物流公司” → 物流方式，
   “收件联系人/收货人姓名” → 收货人/提货人姓名，
   “手机联系方式/收件电话” → 收货人/提货人手机号，
   “收货位置/详细地址” → 收货/提货详细地址，
   “商品品名/商品标题” → 商品名称；
3. 只输出有把握的映射，没有对应列的字段可以省略，不必输出全部 16 个字段；
4. 一个标准字段最多对应一个 Excel 列名；一个 Excel 列名最多对应一个标准字段；
5. 无关列（物流单号、商品链接、图片、单价、优惠、运费等）不要映射；
6. 不要全部返回 null。请至少找出订单编号、商品名称、收件人、电话、地址等关键列；
7. 不要编造列名，不要输出解释、markdown 代码块或多余文字，只输出 JSON 对象。

示例：
{{"订单编号": "客户下单编号", "物流方式": "快递公司", "商品名称": "商品品名", "收货/提货详细地址": "收货位置"}}
"""

    user_prompt = (
        "用户上传的 Excel 包含以下列名：\n"
        + header_lines
        + "\n\n第一行示例数据（仅用于理解列含义，不要用值替代表头）：\n"
        + sample_lines
        + "\n\n请输出 JSON 映射：key 为标准字段名，value 为 Excel 列名或 null。"
    )

    logger.info("【排查】传给 AI 的表头(%d): %s", len(headers), headers)
    logger.info(
        "【排查】Prompt 长度: system=%d, user=%d",
        len(system_prompt),
        len(user_prompt),
    )

    def validate(data: dict[str, Any]) -> None:
        normalized = _normalize_ai_mapping(data, headers)
        if not normalized:
            raise ValueError(
                "没有识别出任何标准字段，请逐列重新映射，不要全部返回 null"
            )

    raw = chat_json(
        system_prompt,
        user_prompt,
        schema=None,  # 不做严格 Schema 校验，解析后自行归一化
        schema_name="field_mapping",
        temperature=0.0,
        max_tokens=600,
        max_attempts=2,
        validator=validate,
    )
    logger.info("【排查】AI 原始返回: %s", raw)
    normalized = _normalize_ai_mapping(raw, headers)
    logger.info("【排查】AI 归一化后映射: %s", normalized)
    return normalized


def _resolve_header_mapping(
    headers: list[str], ai_mapping: dict[str, str | None] | None
) -> tuple[dict[str, int], dict[str, str | None], list[str], list[str], list[str]]:
    """合并 AI 映射与别名兜底，返回字段索引、报告映射、字段列表、忽略列、别名补齐字段。"""
    header_to_index: dict[str, int] = {}
    for index, header in enumerate(headers):
        if header and header not in header_to_index:
            header_to_index[header] = index

    field_to_index: dict[str, int] = {}
    used_indexes: set[int] = set()

    if ai_mapping:
        for label, column in ai_mapping.items():
            field = _LABEL_TO_FIELD.get(label)
            if not field or not column:
                continue
            index = header_to_index.get(column)
            if index is None or index in used_indexes:
                continue
            field_to_index[field] = index
            used_indexes.add(index)

    # 别名兜底：只补 AI 没有映射上的字段，且不占用已被 AI 使用的列
    alias_map, _ = _build_header_map(headers)
    supplemented: list[str] = []
    for field, index in alias_map.items():
        if field in field_to_index or index in used_indexes:
            continue
        field_to_index[field] = index
        used_indexes.add(index)
        supplemented.append(_FIELD_LABELS[field])

    missing_required = [
        field for field in _REQUIRED_FIELDS if field not in field_to_index
    ]
    if missing_required:
        available = "、".join(header for header in headers if header) or "（空）"
        if len(missing_required) == 1:
            field = missing_required[0]
            raise BusinessError(
                f"上传失败：缺少必需表头【{_FIELD_LABELS[field]}】。"
                f"请确认 Excel 首行包含该列"
                f"（支持别名：{_REQUIRED_FIELD_ALIASES[field]}）后重新上传。"
                f"当前识别到的表头：{available}"
            )
        missing_desc = "；".join(
            f"【{_FIELD_LABELS[field]}】（支持别名：{_REQUIRED_FIELD_ALIASES[field]}）"
            for field in missing_required
        )
        raise BusinessError(
            f"上传失败：缺少必需表头：{missing_desc}。"
            "请确认 Excel 首行包含以上列后重新上传。"
            f"当前识别到的表头：{available}"
        )

    field_mapping: dict[str, str | None] = {}
    fields: list[str] = []
    for field, label in _FIELD_LABELS.items():
        index = field_to_index.get(field)
        field_mapping[label] = headers[index] if index is not None else None
        if index is not None:
            fields.append(label)

    ignored = [
        header
        for index, header in enumerate(headers)
        if header and index not in used_indexes
    ]
    return field_to_index, field_mapping, fields, ignored, supplemented


def _text(value: Any, default: str | None = None) -> str | None:
    if value is None:
        return default
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    text = str(value).strip()
    return text or default


def _parse_quantity(value: Any) -> int:
    try:
        text = _text(value)
        if text is None:
            return 1
        number = int(float(text))
        return number if number > 0 else 1
    except (TypeError, ValueError):
        return 1


def _parse_datetime(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime.combine(value, dt_time.min)
    text = str(value).strip()
    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y/%m/%d %H:%M:%S",
        "%Y/%m/%d %H:%M",
        "%Y-%m-%d",
        "%Y/%m/%d",
    ):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def _read_rows(content: bytes) -> ParsedExcel:
    """解析 Excel：定位表头 → AI 语义映射（失败降级别名）→ 读取数据行。"""
    try:
        # 必须使用普通模式：read_only 模式下部分第三方导出的 xlsx
        # dimensions 会被截断，导致只读到第一列。
        workbook = load_workbook(io.BytesIO(content), data_only=True)
    except Exception as exc:  # noqa: BLE001 - openpyxl 的异常类型较多
        raise BusinessError("无法解析 Excel，请确认文件是有效的 .xlsx") from exc

    try:
        sheet = workbook.active
        if sheet is None:
            raise BusinessError("Excel 中没有可读取的工作表")

        try:
            logger.info(
                "【排查】工作表列表: %s",
                [
                    (ws.title, ws.max_row, ws.max_column)
                    for ws in workbook.worksheets
                ],
            )
        except Exception as exc:  # noqa: BLE001 - 仅排查日志
            logger.warning("【排查】打印工作表列表失败：%s", exc)

        # 活动工作表列数过少时，自动切到列数最多的工作表（常见于首页是说明页）
        active_cols = sheet.max_column or 0
        if active_cols <= 1:
            try:
                best_sheet = max(
                    workbook.worksheets,
                    key=lambda ws: ((ws.max_column or 0), (ws.max_row or 0)),
                )
                if best_sheet is not sheet and (best_sheet.max_column or 0) > 1:
                    logger.warning(
                        "【排查】活动工作表“%s”只有 %s 列，自动切换到“%s”",
                        sheet.title,
                        active_cols,
                        best_sheet.title,
                    )
                    sheet = best_sheet
            except Exception as exc:  # noqa: BLE001
                logger.warning("【排查】自动选择工作表失败：%s", exc)

        logger.info("【排查】工作表名称: %s", sheet.title)
        logger.info(
            "【排查】Excel 探测到的 max_row=%s, max_col=%s, dimensions=%s",
            sheet.max_row,
            sheet.max_column,
            sheet.calculate_dimension(),
        )

        max_row = sheet.max_row or 1
        max_col = sheet.max_column or 1

        # 某些导出的 xlsx 的 dimension 不准确：用实际解析到的单元格修正范围
        try:
            cells = getattr(sheet, "_cells", {}) or {}
            if cells:
                real_max_row = max(cell.row for cell in cells.values())
                real_max_col = max(cell.column for cell in cells.values())
                if real_max_row > max_row or real_max_col > max_col:
                    logger.warning(
                        "【排查】dimension 不准确：修正 max_row %s -> %s, max_col %s -> %s",
                        max_row,
                        real_max_row,
                        max_col,
                        real_max_col,
                    )
                max_row = max(max_row, real_max_row)
                max_col = max(max_col, real_max_col)
        except Exception as exc:  # noqa: BLE001 - 仅用于排查/兜底
            logger.warning("【排查】读取实际单元格范围失败：%s", exc)

        max_row = min(max_row, MAX_ROWS + 20)
        max_col = min(max_col, 256)

        # 彻底放弃 iter_rows/islice，按 max_row × max_col 暴力逐格读取
        all_rows: list[tuple[Any, ...]] = []
        for row_index in range(1, max_row + 1):
            row_data = [
                sheet.cell(row=row_index, column=col_index).value
                for col_index in range(1, max_col + 1)
            ]
            all_rows.append(tuple(row_data))

        logger.info(
            "【排查】暴力读取完成：%d 行 x %d 列", len(all_rows), max_col
        )
        for idx, row in enumerate(all_rows[:3], start=1):
            logger.info("【排查】原始第 %d 行: %s", idx, row)

        # 在前 10 行中找表头：优先“非空单元格 >= 2”的行，跳过标题行
        header_index = None
        single_cell_index = None
        for index, row in enumerate(all_rows[:10]):
            non_empty = [
                cell for cell in row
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

        logger.info(
            "【排查】表头行索引=%s（原始第 %s 行）",
            header_index,
            header_index + 1,
        )

        header_row = all_rows[header_index]
        headers = [
            str(cell).strip() if cell is not None else ""
            for cell in header_row
        ]
        data_rows = all_rows[header_index + 1:]

        # 清理尾部空列名
        while headers and not headers[-1]:
            headers.pop()

        header_names = [header for header in headers if header]

        logger.info("【排查】读到表头列表: %s", headers)
        logger.info(
            "【排查】header_names(%d): %s", len(header_names), header_names
        )
        if len(header_names) <= 1:
            logger.warning(
                "【排查】只读到 %d 个表头！header_row=%s；"
                "请检查合并单元格、隐藏列或工作表 dimension 是否异常",
                len(header_names),
                header_row,
            )

        if not header_names:
            raise BusinessError("Excel 表头为空，无法识别字段")

        # 第一行有数据的行作为 AI 参考样本（只用于理解列含义）
        sample_values: dict[str, str] = {}
        for values in data_rows:
            if values is None or all(
                value is None or str(value).strip() == "" for value in values
            ):
                continue
            for index, header in enumerate(headers):
                if header and index < len(values) and values[index] is not None:
                    text = str(values[index]).strip()
                    if text:
                        sample_values[header] = text[:40]
                if len(sample_values) >= 12:
                    break
            break

        # ---- AI 语义映射：失败自动降级别名，不影响上传 ----
        ai_mapping: dict[str, str | None] | None = None
        fallback_reason: str | None = None
        mapping_mode = "alias"
        try:
            ai_mapping = _map_headers_with_ai(header_names, sample_values)
            mapping_mode = "ai"
            logger.info("AI 字段映射完成：%s", ai_mapping)
        except Exception as exc:  # noqa: BLE001 - AI 失败必须降级
            fallback_reason = f"{type(exc).__name__}: {exc}"[:400]
            logger.warning("AI 表头映射失败，自动降级到别名匹配：%s", exc)

        (
            field_to_index,
            field_mapping,
            fields,
            ignored_headers,
            supplemented,
        ) = _resolve_header_mapping(headers, ai_mapping)

        rows: list[dict[str, Any]] = []
        now = datetime.now()
        for values in data_rows:
            if values is None or all(
                value is None or str(value).strip() == "" for value in values
            ):
                continue

            order_index = field_to_index.get("order_no")
            order_no = _text(
                values[order_index]
                if order_index is not None and order_index < len(values)
                else None
            )
            if not order_no:
                continue

            def cell(field: str) -> Any:
                index = field_to_index.get(field)
                return (
                    values[index]
                    if index is not None and index < len(values)
                    else None
                )

            rows.append(
                {
                    "order_no": order_no,
                    "product_id": _text(cell("product_id")),
                    "sku_id": _text(cell("sku_id")),
                    "order_status": _text(cell("order_status")),
                    "refund_status": _text(cell("refund_status")),
                    "paid_at": _parse_datetime(cell("paid_at")),
                    "imported_at": now,
                    "product_name": _text(cell("product_name")),
                    "product_model": _text(cell("product_model")),
                    "quantity": _parse_quantity(cell("quantity")),
                    "buyer_message": _text(cell("buyer_message")),
                    "seller_note": _text(cell("seller_note")),
                    "shipping_method": _text(cell("shipping_method")),
                    "recipient_name": _text(cell("recipient_name")),
                    "recipient_phone": _text(cell("recipient_phone")),
                    "recipient_address": _text(cell("recipient_address")),
                    "order_template_info": _text(cell("order_template_info")),
                }
            )
            if len(rows) > MAX_ROWS:
                raise BusinessError(
                    f"单次最多导入 {MAX_ROWS} 行，请拆分文件后重试"
                )

        if not rows:
            raise BusinessError("Excel 中没有有效订单行（订单编号为空）")

        reverse_mapping = {
            header: label for label, header in field_mapping.items() if header
        }
        mapping_report = {
            "mode": mapping_mode,
            "fallback_reason": fallback_reason,
            "mapping": field_mapping,
            "reverse_mapping": reverse_mapping,
            "headers": header_names,
            "ignored_headers": ignored_headers,
            "alias_supplemented": supplemented,
        }
        if ai_mapping is not None:
            mapping_report["ai_mapping"] = ai_mapping

        return ParsedExcel(
            rows=rows,
            fields=fields,
            ignored_headers=ignored_headers,
            field_mapping=field_mapping,
            mapping_mode=mapping_mode,
            fallback_reason=fallback_reason,
            headers=headers,
            mapping_report=mapping_report,
        )
    finally:
        workbook.close()


def _create_task(rows: list[dict[str, Any]], mapping_report: dict[str, Any]) -> int:
    """创建处理任务并写入原始订单；同时把 AI 字段映射报告写入操作日志。"""
    last_error: Exception | None = None
    for _ in range(3):
        with SessionLocal() as db:
            next_id = int(db.scalar(select(func.max(ProcessTask.task_id))) or 0) + 1
            task = ProcessTask(
                task_id=next_id,
                import_batch_id=next_id,
                status=TaskStatus.IMPORTING.value,
            )
            try:
                db.add(task)
                db.flush()
                db.add_all(
                    [RawOrder(import_batch_id=next_id, **row) for row in rows]
                )
                db.add(
                    OperationLog(
                        task_id=next_id,
                        import_batch_id=next_id,
                        stage="字段映射",
                        level=(
                            LogLevel.WARN.value
                            if mapping_report.get("fallback_reason")
                            else LogLevel.INFO.value
                        ),
                        content=(
                            "字段映射报告："
                            + json.dumps(mapping_report, ensure_ascii=False)
                        ),
                    )
                )
                db.commit()
                return next_id
            except IntegrityError as exc:
                db.rollback()
                last_error = exc
                time.sleep(0.1)

    raise BusinessError("创建处理任务失败，请重试") from last_error


def _delete_task(task_id: int) -> None:
    """队列投递失败时回滚本次导入，避免留下永远不会被消费的任务。"""
    with SessionLocal() as db:
        db.execute(delete(OperationLog).where(OperationLog.task_id == task_id))
        db.execute(delete(RawOrder).where(RawOrder.import_batch_id == task_id))
        db.execute(delete(ProcessTask).where(ProcessTask.task_id == task_id))
        db.commit()


def import_excel(filename: str, content: bytes) -> dict[str, Any]:
    """解析 .xlsx → raw_order，创建任务并投递 run 消息。"""
    if not filename.lower().endswith(".xlsx"):
        raise BusinessError("仅支持 .xlsx 文件")
    if not content:
        raise BusinessError("上传文件为空")
    if len(content) > 30 * 1024 * 1024:
        raise BusinessError("文件超过 30MB，请拆分后再上传")

    parsed = _read_rows(content)
    task_id = _create_task(parsed.rows, parsed.mapping_report)

    try:
        enqueued = enqueue_run(task_id)
    except Exception as exc:  # noqa: BLE001 - Redis 不可用时回滚导入
        logger.exception("任务 %s 投递队列失败", task_id)
        _delete_task(task_id)
        raise ServiceUnavailableError(
            "Redis 队列不可用，导入已回滚，请确认 Redis 已启动后重试"
        ) from exc

    order_count = len({row["order_no"] for row in parsed.rows})
    logger.info(
        "导入任务 %s：%d 行 / %d 单，映射模式 %s，字段 %s，忽略表头 %s",
        task_id, len(parsed.rows), order_count,
        parsed.mapping_mode, parsed.fields, parsed.ignored_headers,
    )
    return {
        "task_id": task_id,
        "rows": len(parsed.rows),
        "orders": order_count,
        "fields": parsed.fields,
        "ignored_headers": parsed.ignored_headers,
        "enqueued": bool(enqueued),
        "mapping_mode": parsed.mapping_mode,
        "fallback_reason": parsed.fallback_reason,
        "field_mapping": parsed.field_mapping,
        "reverse_mapping": {
            header: label
            for label, header in parsed.field_mapping.items()
            if header
        },
    }


# =============================================================================
# 任务状态 / 拆单建议
# =============================================================================
def _format_split(split: dict[str, Any]) -> dict[str, Any]:
    orders = []
    for order_no, item in sorted(split.items()):
        if not item.get("is_mixed"):
            continue
        lines = []
        for verdict in sorted(
            item.get("line_verdicts", []), key=lambda row: row.get("line_index", 0)
        ):
            lines.append(
                {
                    "line_index": verdict.get("line_index", 0),
                    "product_name": verdict.get("product_name") or "",
                    "product_model": verdict.get("product_model") or "",
                    "quantity": verdict.get("quantity", 1),
                    "is_presale": bool(verdict.get("is_presale")),
                    "confidence": verdict.get("confidence", 0),
                    "reason": verdict.get("reason") or "",
                }
            )
        orders.append(
            {
                "order_no": order_no,
                "summary": item.get("summary") or "",
                "lines": lines,
            }
        )
    return {"orders": orders}


def _split_from_checkpoint(task_id: int) -> dict[str, Any] | None:
    """从 worker 写入的 LangGraph checkpoint 读取拆单结果。"""
    path = Path(settings.CHECKPOINT_DB_PATH)
    if not path.exists():
        return None
    try:
        from langgraph.checkpoint.sqlite import SqliteSaver

        from app.services.graph import build_graph

        with SqliteSaver.from_conn_string(str(path)) as saver:
            saver.setup()
            graph = build_graph(saver)
            snapshot = graph.get_state(
                {"configurable": {"thread_id": f"task:{task_id}"}}
            )
            split = (snapshot.values or {}).get("split") or {}
            return _format_split(split)
    except Exception as exc:  # noqa: BLE001 - checkpoint 读取失败时走数据库兜底
        logger.warning("读取 checkpoint 拆单数据失败（task=%s）：%s", task_id, exc)
        return None


def _split_from_db(batch_id: int) -> dict[str, Any]:
    """checkpoint 不可用时的兜底：按商品档案与预售关键词粗判混合订单。"""
    with SessionLocal() as db:
        rows = db.scalars(
            select(RawOrder)
            .where(RawOrder.import_batch_id == batch_id)
            .order_by(RawOrder.raw_order_id)
        ).all()
        products = db.scalars(select(ShopProduct)).all()
        product_map = {(p.product_id, p.model_id): p for p in products}

        grouped: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            product = product_map.get((row.product_id, row.sku_id))
            grouped.setdefault(row.order_no, []).append(
                {
                    "product_name": row.product_name or "",
                    "product_model": row.product_model or "",
                    "quantity": row.quantity,
                    "product_type": (product.product_type or "") if product else "",
                }
            )

    keywords = settings.presale_keyword_list
    orders = []
    for order_no, lines in grouped.items():
        if len(lines) < 2:
            continue
        verdicts = []
        for index, line in enumerate(lines):
            text = f"{line['product_name']} {line['product_model']}"
            product_type = line["product_type"]
            if "现货" in product_type:
                is_presale = False
            elif "预售" in product_type or any(keyword in text for keyword in keywords):
                is_presale = True
            else:
                is_presale = False
            verdicts.append(
                {
                    "line_index": index,
                    "product_name": line["product_name"],
                    "product_model": line["product_model"],
                    "quantity": line["quantity"],
                    "is_presale": is_presale,
                    "confidence": 0.5,
                    "reason": "按商品档案/关键词粗判（checkpoint 不可用）",
                }
            )
        if any(v["is_presale"] for v in verdicts) and any(
            not v["is_presale"] for v in verdicts
        ):
            orders.append(
                {
                    "order_no": order_no,
                    "summary": f"订单 {order_no} 同时包含预售与现货，建议拆单。",
                    "lines": verdicts,
                }
            )
    return {"orders": orders}


def get_task_status(task_id: int) -> dict[str, Any]:
    with SessionLocal() as db:
        task = db.get(ProcessTask, task_id)
        if task is None:
            raise NotFoundError(f"任务不存在：{task_id}")
        export = db.scalars(
            select(ExportRecord)
            .where(ExportRecord.import_batch_id == task.import_batch_id)
            .order_by(ExportRecord.export_id.desc())
            .limit(1)
        ).first()
        progress = db.scalars(
            select(OperationLog)
            .where(
                OperationLog.task_id == task_id,
                OperationLog.stage == "进度",
            )
            .order_by(OperationLog.log_id.desc())
            .limit(1)
        ).first()

        result = {
            "task_id": task.task_id,
            "import_batch_id": task.import_batch_id,
            "status": task.status,
            "fail_reason": task.fail_reason,
            "retry_count": task.retry_count,
            "created_at": task.created_at,
            "updated_at": task.updated_at,
            "split": None,
            "export_id": export.export_id if export else None,
            "progress_msg": progress.content if progress else None,
            "progress_updated_at": progress.logged_at if progress else None,
        }
        batch_id = task.import_batch_id

    if result["status"] == TaskStatus.AWAITING_SPLIT_CONFIRM.value:
        split = _split_from_checkpoint(task_id)
        if not split or not split.get("orders"):
            split = _split_from_db(batch_id)
        result["split"] = split

    return result


def confirm_split(task_id: int, decision: dict[str, Any] | None) -> dict[str, Any]:
    with SessionLocal() as db:
        task = db.get(ProcessTask, task_id)
        if task is None:
            raise NotFoundError(f"任务不存在：{task_id}")
        if task.status != TaskStatus.AWAITING_SPLIT_CONFIRM.value:
            raise BusinessError(
                f"任务当前状态为“{task.status}”，不在待拆单确认阶段"
            )

    decision = decision or {"mode": "default"}
    if decision.get("mode", "default") not in ("default", "confirm"):
        raise BusinessError("mode 只能是 default 或 confirm")
    if decision.get("mode") == "confirm" and not isinstance(
        decision.get("line_flags", {}), dict
    ):
        raise BusinessError("line_flags 必须是对象")

    try:
        queued = enqueue_resume(task_id, decision)
    except Exception as exc:  # noqa: BLE001
        logger.exception("任务 %s 投递 resume 失败", task_id)
        raise ServiceUnavailableError("Redis 队列不可用，请稍后重试") from exc

    return {"ok": True, "task_id": task_id, "queued": bool(queued)}


def retry_failed_task(task_id: int) -> dict[str, Any]:
    """重新投递失败任务：从最近 checkpoint/已成功步骤继续，不重复已完成步骤。"""
    with SessionLocal() as db:
        task = db.get(ProcessTask, task_id)
        if task is None:
            raise NotFoundError(f"任务不存在：{task_id}")
        if task.status != TaskStatus.FAILED.value:
            raise BusinessError(
                f"任务当前状态为“{task.status}”，仅失败任务支持重试"
            )
        import_batch_id = task.import_batch_id

    try:
        queued = enqueue_run(task_id)
    except Exception as exc:  # noqa: BLE001
        logger.exception("任务 %s 重试投递失败", task_id)
        raise ServiceUnavailableError("Redis 队列不可用，请稍后重试") from exc

    if queued:
        with SessionLocal() as db:
            task = db.get(ProcessTask, task_id)
            if task is not None and task.status == TaskStatus.FAILED.value:
                task.status = TaskStatus.IMPORTING.value
                task.fail_reason = None
                db.add(
                    OperationLog(
                        task_id=task_id,
                        import_batch_id=import_batch_id,
                        stage="重试",
                        level=LogLevel.INFO.value,
                        content=f"任务 #{task_id} 已重新投递，将从最近 checkpoint/已成功步骤继续",
                    )
                )
                db.commit()

    return {"ok": True, "task_id": task_id, "queued": bool(queued)}
