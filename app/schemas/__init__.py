"""Pydantic Schemas（Pydantic v2）。

阶段二只定义输出模型与健康检查响应，供后续接口复用：
`model_config = ConfigDict(from_attributes=True)` 支持直接由 ORM 对象序列化。
字段的 DB 中文列名见 app/models.py（属性名与本文件一致）。
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.core.constants import OrderStatus, TaskStatus, UndeliveredType


class ORMSchema(BaseModel):
    """所有出参模型的基类。"""

    model_config = ConfigDict(from_attributes=True)


# =============================================================================
# 健康检查
# =============================================================================
class DependencyHealth(BaseModel):
    """单个依赖（MySQL / Redis）的健康状态。"""

    ok: bool = Field(description="是否连接成功")
    latency_ms: float | None = Field(default=None, description="连接耗时（毫秒）")
    info: dict[str, Any] = Field(default_factory=dict, description="版本、库名等附加信息")
    error: str | None = Field(default=None, description="失败原因")


class HealthResponse(BaseModel):
    """GET /health 响应。"""

    status: Literal["ok", "degraded"] = Field(description="任一依赖不可用即为 degraded")
    app: str = Field(description="应用名称")
    env: str = Field(description="运行环境")
    version: str = Field(description="应用版本")
    time: datetime = Field(description="检查时间")
    mysql: DependencyHealth
    redis: DependencyHealth


# =============================================================================
# ① 商户
# =============================================================================
class MerchantOut(ORMSchema):
    merchant_id: int
    merchant_name: str
    weidian_shop_auth: str | None = None
    created_at: datetime


# =============================================================================
# ② 原始订单
# =============================================================================
class RawOrderOut(ORMSchema):
    raw_order_id: int
    import_batch_id: int
    imported_at: datetime
    order_no: str
    product_id: str | None = None
    sku_id: str | None = None
    order_status: str | None = None
    refund_status: str | None = None
    paid_at: datetime | None = None
    product_name: str | None = None
    product_model: str | None = None
    quantity: int
    buyer_message: str | None = None
    seller_note: str | None = None
    shipping_method: str | None = None
    recipient_name: str | None = None
    recipient_phone: str | None = None
    recipient_address: str | None = None
    order_template_info: str | None = None


# =============================================================================
# ③ 店铺商品
# =============================================================================
class ShopProductOut(ORMSchema):
    id: int
    product_id: str
    product_title: str | None = None
    product_model: str | None = None
    model_id: str
    product_type: str | None = None
    expected_finish_month: str | None = None
    shipped_at: datetime | None = None
    seller_note: str | None = None


# =============================================================================
# ④ 导出记录
# =============================================================================
class ExportRecordOut(ORMSchema):
    export_id: int
    import_batch_id: int
    exported_at: datetime
    processed_table_id: int | None = None
    undelivered_table_id: int | None = None
    exported_order_count: int
    undelivered_order_count: int
    operator: str | None = None


# =============================================================================
# ⑤ 处理后订单
# =============================================================================
class ProcessedOrderOut(ORMSchema):
    processed_id: int
    export_id: int | None = None
    order_no: str
    products: str
    recipient_name: str | None = None
    recipient_phone: str | None = None
    recipient_address: str | None = None
    seller_note: str | None = None
    product_lines: list[dict[str, Any]] | None = None
    original_products_snapshot: str | None = None
    append_log: list[dict[str, Any]] | None = None


# =============================================================================
# ⑥ 未发货
# =============================================================================
class UndeliveredOrderOut(ORMSchema):
    undelivered_id: int
    export_id: int | None = None
    raw_order_id: int
    import_batch_id: int
    order_no: str
    product_id: str | None = None
    sku_id: str | None = None
    order_status: str | None = None
    refund_status: str | None = None
    paid_at: datetime | None = None
    product_name: str | None = None
    product_model: str | None = None
    quantity: int
    buyer_message: str | None = None
    seller_note: str | None = None
    shipping_method: str | None = None
    recipient_name: str | None = None
    recipient_phone: str | None = None
    recipient_address: str | None = None
    order_template_info: str | None = None
    undelivered_type: UndeliveredType
    undelivered_reason: str | None = None
    reply_script: str | None = None
    confidence: Decimal | None = None
    decision_basis: dict[str, Any] | None = None
    undelivered_status: OrderStatus
    updated_at: datetime


# =============================================================================
# ⑦ 误判样本
# =============================================================================
class MisjudgeSampleOut(ORMSchema):
    sample_id: int
    undelivered_id: int
    raw_message: str | None = None
    products: str | None = None
    model_verdict: str | None = None
    confidence: Decimal | None = None
    human_correction: str | None = None
    created_at: datetime


# =============================================================================
# ⑧ 操作日志
# =============================================================================
class OperationLogOut(ORMSchema):
    log_id: int
    task_id: int | None = None
    import_batch_id: int | None = None
    stage: str | None = None
    level: str
    content: str | None = None
    logged_at: datetime


# =============================================================================
# ⑨ 处理任务
# =============================================================================
class ProcessTaskOut(ORMSchema):
    task_id: int
    import_batch_id: int
    status: TaskStatus
    fail_reason: str | None = None
    retry_count: int
    created_at: datetime
    updated_at: datetime


# =============================================================================
# 阶段五：复核 / 导出 / 统计
# =============================================================================
class ReviewIncludeRequest(BaseModel):
    """复核纳入请求：勾选的未发货记录ID。"""

    undelivered_ids: list[int] = Field(min_length=1, max_length=500)


class ReviewIncludeResult(BaseModel):
    """复核纳入结果。"""

    export_id: int
    included: int = Field(description="本次实际纳入的记录数（行）")
    merged: int = Field(description="其中与既有处理后订单合并的行数")
    created: int = Field(description="其中新建处理后订单的行数")
    skipped: list[int] = Field(default_factory=list, description="已纳入/已作废而跳过的记录ID")


class ExportSummary(BaseModel):
    """导出记录概要：快照值 + 当前实际单数。"""

    export_id: int
    import_batch_id: int
    task_status: str
    exported_at: datetime
    operator: str | None = None
    processed_orders: int = Field(description="当前处理后订单数（按订单编号去重）")
    undelivered_orders: int = Field(description="当前未发货订单数（按订单编号去重）")
    undelivered_rows: int = Field(description="当前未发货记录数（行）")
    snapshot_exported_orders: int
    snapshot_undelivered_orders: int
    processed_table_id: int | None = None
    undelivered_table_id: int | None = None


class TrendPoint(BaseModel):
    date: date
    count: int


class StatsResponse(BaseModel):
    """拦截准确率统计。"""

    export_id: int | None = None
    days: int
    intercepted_total: int = Field(description="拦截总数（未发货记录数）")
    included_total: int = Field(description="复核纳入数（人工撤销拦截）")
    reversal_rate: float = Field(description="人工撤销率 = 纳入数 / 拦截总数")
    judged_total: int = Field(description="有置信度判定的记录数")
    low_confidence_total: int = Field(description="置信度低于阈值的记录数")
    low_confidence_rate: float = Field(description="低置信度占比")
    misjudge_trend: list[TrendPoint] = Field(default_factory=list)


# =============================================================================
# 阶段六：任务导入 / 状态 / 拆单确认 / 导出列表 / 未发货列表
# =============================================================================
class SplitLineOut(BaseModel):
    line_index: int
    product_name: str = ""
    product_model: str = ""
    quantity: int = 1
    is_presale: bool
    confidence: float = 0
    reason: str = ""


class SplitOrderOut(BaseModel):
    order_no: str
    summary: str = ""
    lines: list[SplitLineOut] = Field(default_factory=list)


class SplitPayloadOut(BaseModel):
    orders: list[SplitOrderOut] = Field(default_factory=list)


class TaskImportResult(BaseModel):
    task_id: int
    rows: int
    orders: int
    enqueued: bool = True
    fields: list[str] = Field(default_factory=list)
    ignored_headers: list[str] = Field(default_factory=list)
    mapping_mode: str = Field(default="alias", description="ai=AI 语义映射；alias=别名兜底")
    fallback_reason: str | None = None
    field_mapping: dict[str, str | None] = Field(default_factory=dict)
    reverse_mapping: dict[str, str] = Field(default_factory=dict)


class TaskStatusOut(BaseModel):
    task_id: int
    import_batch_id: int
    status: TaskStatus
    fail_reason: str | None = None
    retry_count: int
    created_at: datetime
    updated_at: datetime
    split: SplitPayloadOut | None = None
    export_id: int | None = None
    progress_msg: str | None = None
    progress_updated_at: datetime | None = None


class SplitConfirmRequest(BaseModel):
    mode: Literal["default", "confirm"] = "default"
    line_flags: dict[str, dict[str, bool]] | None = None


class SplitConfirmResult(BaseModel):
    ok: bool
    task_id: int
    queued: bool


class TaskRetryResult(BaseModel):
    ok: bool
    task_id: int
    queued: bool


class ExportListItem(BaseModel):
    export_id: int
    import_batch_id: int
    exported_at: datetime
    operator: str | None = None
    task_status: str
    processed_orders: int
    undelivered_orders: int


class ExportListOut(BaseModel):
    items: list[ExportListItem] = Field(default_factory=list)


class UndeliveredItemOut(BaseModel):
    undelivered_id: int
    order_no: str
    product_name: str | None = None
    product_model: str | None = None
    quantity: int
    undelivered_type: str
    undelivered_reason: str | None = None
    reply_script: str | None = None
    confidence: float | None = None
    undelivered_status: str
    severity: str | None = None
    buyer_message: str | None = None
    thought: str | None = None


class UndeliveredListOut(BaseModel):
    export_id: int
    items: list[UndeliveredItemOut] = Field(default_factory=list)


class ProductImportResult(BaseModel):
    """店铺商品库导入结果。"""

    rows: int = Field(description="去重后实际处理的商品行数")
    affected: int = Field(description="MySQL 影响行数（插入+更新）")
    fields: list[str] = Field(default_factory=list)
    ignored_headers: list[str] = Field(default_factory=list)


class ProductItemOut(BaseModel):
    """商品配置中心单条商品。"""

    id: int
    product_id: str
    product_title: str | None = None
    product_model: str | None = None
    model_id: str
    product_type: str | None = None
    can_ship: bool
    arrival_time: str | None = None
    expected_finish_month: str | None = None


class ProductListOut(BaseModel):
    items: list[ProductItemOut] = Field(default_factory=list)


class ProductConfigUpdate(BaseModel):
    """商品配置更新（自动保存时前端会同时提交两个字段）。"""

    can_ship: bool
    arrival_time: str | None = None


# =============================================================================
# 阶段七：AI 订单追加（营销与售后）
# =============================================================================
class AiAppendPreviewRequest(BaseModel):
    """AI 订单追加：解析指令并生成预览。"""

    instruction: str = Field(
        min_length=1, max_length=1000, description="自然语言追加指令"
    )


class AiConditionLeaf(BaseModel):
    """单个条件：某标准列的值严格包含指定原文。"""

    field: str = Field(min_length=1)
    operator: Literal["contains"] = "contains"
    value: str = Field(min_length=1)


class AiConditionGroup(BaseModel):
    """条件组：and/or 组合，items 可嵌套条件组。"""

    logic: Literal["and", "or"] = "and"
    items: list["AiConditionNode"] = Field(min_length=1)


AiConditionNode = AiConditionLeaf | AiConditionGroup
AiConditionGroup.model_rebuild()


class AiAppendAction(BaseModel):
    """一条满赠规则：买满 buy_qty 件 target_product，追加 gift_qty 件 gift_product。"""

    target_product: str
    buy_qty: int = Field(ge=1)
    gift_product: str
    gift_qty: int = Field(ge=1)
    is_stackable: bool = Field(
        default=False,
        description="true=按倍数叠加（件数÷N×M）；false=达到 N 件只送 M 件（默认封顶）",
    )
    condition: AiConditionGroup | None = Field(
        default=None,
        description="仅作用于本条规则的过滤条件；不为 null 时优先于顶层 conditions",
    )


class AiAppendRuleMatch(BaseModel):
    """某订单命中某条规则的明细。"""

    target_product: str
    buy_qty: int
    gift_product: str
    gift_qty: int
    is_stackable: bool = Field(
        description="true=按倍数叠加；false=封顶一次（times 固定为 1）"
    )
    condition: AiConditionGroup | None = None
    matched_qty: int = Field(description="该订单中目标商品的实际购买总件数")
    times: int = Field(
        description="触发次数：叠加=matched_qty//buy_qty；封顶=1"
    )
    gift_total: int = Field(description="本规则追加赠品数 = times * gift_qty")


class AiAppendAddedItem(BaseModel):
    product_name: str
    quantity: int


class AiAppendOrderPreview(BaseModel):
    """单个订单的改前 / 改后对比。"""

    processed_id: int
    order_no: str
    before_products: str
    after_products: str
    matched_rules: list[AiAppendRuleMatch] = Field(default_factory=list)
    added_items: list[AiAppendAddedItem] = Field(default_factory=list)


class AiSkippedOrder(BaseModel):
    order_no: str
    reason: str = ""


class AiAppendPreviewOut(BaseModel):
    """POST /api/exports/{export_id}/ai-preview 响应。"""

    export_id: int
    instruction: str
    blocked: bool = Field(default=False, description="指令是否被拦截")
    block_reason: str = ""
    explanation: str = ""
    conditions: AiConditionGroup | None = None
    actions: list[AiAppendAction] = Field(default_factory=list)
    items: list[AiAppendOrderPreview] = Field(default_factory=list)
    matched_orders: int = 0
    total_gift_items: int = 0
    unmatched_actions: list[AiAppendAction] = Field(default_factory=list)
    revoked_orders: int = Field(
        default=0,
        description="新指令不再命中、确认时将恢复原始快照的旧追加订单数",
    )
    revoked_order_nos: list[str] = Field(default_factory=list)
    candidates: list[str] = Field(
        default_factory=list,
        description="主商品匹配失败（歧义/不存在）时返回的完整商品名候选",
    )
    skipped_orders: list[AiSkippedOrder] = Field(
        default_factory=list,
        description="命中目标商品件数但因不满足条件过滤被跳过的订单",
    )
    skipped_orders_count: int = 0
    message: str = ""


class AiAppendExpectedOrder(BaseModel):
    """预览快照：确认时用于校验数据未发生变化。"""

    processed_id: int
    before_products: str
    after_products: str


class AiAppendConfirmRequest(BaseModel):
    """确认执行请求：携带预览返回的 actions / conditions / expected 快照。"""

    instruction: str = Field(min_length=1, max_length=1000)
    actions: list[AiAppendAction] = Field(min_length=1)
    conditions: AiConditionGroup | None = None
    expected: list[AiAppendExpectedOrder] | None = Field(
        default=None,
        description="预览时的改前/改后快照；传入后若当前数据与预览不一致将拒绝执行",
    )


class AiAppendConfirmOut(BaseModel):
    """POST /api/exports/{export_id}/ai-confirm 响应。"""

    export_id: int
    batch_id: str
    updated_orders: int
    revoked_orders: int = Field(
        default=0, description="本次确认时被恢复快照的旧追加订单数"
    )
    revoked_order_nos: list[str] = Field(default_factory=list)
    total_gift_items: int
    items: list[AiAppendOrderPreview] = Field(default_factory=list)


class AiAppendRevokeOut(BaseModel):
    """POST /api/exports/{export_id}/ai-revoke 响应。"""

    export_id: int
    revoked_orders: int
    revoked_order_nos: list[str] = Field(default_factory=list)
    message: str = ""


# =============================================================================
# 阶段八：智能问数（只读 + 预设分析看板）
# =============================================================================
class InsightOverview(BaseModel):
    total_orders: int = 0
    processed_orders: int = 0
    undelivered_orders: int = 0
    intercept_rate: float = 0.0
    included_orders: int = 0


class InsightCountItem(BaseModel):
    name: str
    count: int


class InsightProductItem(BaseModel):
    full_name: str
    product_name: str
    product_model: str = ""
    quantity: int = 0
    order_count: int = 0


class InsightRegionStats(BaseModel):
    provinces: list[InsightCountItem] = Field(default_factory=list)
    cities: list[InsightCountItem] = Field(default_factory=list)


class InsightGiftStats(BaseModel):
    batches: int = 0
    total_items: int = 0
    revoked_orders: int = 0


class InsightExceptionStats(BaseModel):
    low_confidence_orders: int = 0
    doubt_orders: int = 0
    reason_top: list[InsightCountItem] = Field(default_factory=list)
    misjudge_samples: int = 0


class InsightPresetOut(BaseModel):
    """GET /api/exports/{export_id}/insight 响应（不调模型）。"""

    export_id: int
    overview: InsightOverview
    undelivered_by_type: dict[str, int] = Field(default_factory=dict)
    top_products_by_qty: list[InsightProductItem] = Field(default_factory=list)
    top_products_by_orders: list[InsightProductItem] = Field(default_factory=list)
    presale_ratio: float = 0.0
    merged_orders: int = 0
    regions: InsightRegionStats
    gift: InsightGiftStats
    exceptions: InsightExceptionStats
    generated_at: datetime


class InsightQuestionRequest(BaseModel):
    question: str = Field(min_length=1, max_length=500)


class InsightAskOut(BaseModel):
    """POST /api/exports/{export_id}/ask 响应。"""

    export_id: int
    question: str
    answer: str
    metrics: dict[str, Any] = Field(default_factory=dict)
    table: list[dict[str, Any]] | None = None
    plan: dict[str, Any] = Field(default_factory=dict)
    cached: bool = False


class ProcessedOrderQueryItem(BaseModel):
    """订单查询：单条处理后订单（只读）。"""

    processed_id: int
    order_no: str
    products: str = ""
    recipient_name: str | None = None
    recipient_phone: str | None = None
    recipient_address: str | None = None
    seller_note: str | None = None
    product_lines: list[dict[str, Any]] | None = None
    has_gift: bool = False


class ProcessedOrderQueryOut(BaseModel):
    """GET /api/exports/{export_id}/processed-orders 响应。"""

    export_id: int
    total: int = 0
    page: int = 1
    size: int = 20
    items: list[ProcessedOrderQueryItem] = Field(default_factory=list)
