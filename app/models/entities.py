"""SQLAlchemy ORM 模型 —— 与 ①~⑨ 建表脚本逐字段对应。

命名约定：
- 表名使用英文（与 sql/weidian_schema.sql 一致）；
- 数据库列名严格使用文档中文原名（`mapped_column("中文列名", ...)`）；
- Python 属性名使用英文，便于在代码中引用（如 `order.order_no`），
  二者通过 mapped_column 的第一个参数绑定，保证列名不漂移。

修正版字段已落地：⑤⑥ 导出记录ID 可空（完成时回填）、⑥ 增加更新时间、
⑤ 商品 VARCHAR(4000)、⑧ 操作日志不建外键（逻辑关联）。
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.mysql import BIGINT, ENUM as MySQLEnum, INTEGER
from sqlalchemy.orm import Mapped, mapped_column

from app.core.constants import LogLevel, OrderStatus, TaskStatus, UndeliveredType
from app.core.db import Base

# 无符号大整数：与 DDL 的 BIGINT UNSIGNED 一致
UBigInt = BIGINT(unsigned=True)
UInt = INTEGER(unsigned=True)


class MerchantInfo(Base):
    """① 商户信息表（默认写入一条数据）。"""

    __tablename__ = "merchant_info"

    merchant_id: Mapped[int] = mapped_column(
        "商户ID", UBigInt, primary_key=True, autoincrement=True, comment="商户ID（主键）"
    )
    merchant_name: Mapped[str] = mapped_column(
        "商户名称", String(100), nullable=False, comment="商户名称，导出记录中的“操作人”取此值"
    )
    weidian_shop_auth: Mapped[str | None] = mapped_column(
        "微店店铺ID/授权信息", String(500), nullable=True, comment="微店店铺ID及授权信息"
    )
    created_at: Mapped[datetime] = mapped_column(
        "创建时间", DateTime, nullable=False, server_default=text("CURRENT_TIMESTAMP"), comment="创建时间"
    )


class RawOrder(Base):
    """② 原始订单数据表：每批次全量快照，不覆盖不追加。"""

    __tablename__ = "raw_order"
    __table_args__ = (
        Index("idx_raw_order_no", "订单编号"),
        Index("idx_raw_batch", "导入批次ID"),
    )

    raw_order_id: Mapped[int] = mapped_column(
        "原始订单ID", UBigInt, primary_key=True, autoincrement=True, comment="原始订单ID（主键）"
    )
    import_batch_id: Mapped[int] = mapped_column(
        "导入批次ID",
        UBigInt,
        ForeignKey("process_task.任务ID", ondelete="RESTRICT", onupdate="RESTRICT"),
        nullable=False,
        comment="导入批次ID（= 处理任务表任务ID）",
    )
    imported_at: Mapped[datetime] = mapped_column(
        "导入时间", DateTime, nullable=False, server_default=text("CURRENT_TIMESTAMP"), comment="本批次导入时间"
    )
    order_no: Mapped[str] = mapped_column(
        "订单编号", String(64), nullable=False, comment="平台订单编号（同一订单号可多行）"
    )
    product_id: Mapped[str | None] = mapped_column(
        "商品ID", String(64), nullable=True, comment="商品ID（等同本店商品ID）"
    )
    sku_id: Mapped[str | None] = mapped_column(
        "SKU ID", String(64), nullable=True, comment="SKU ID（等同本店商品SKU ID）"
    )
    order_status: Mapped[str | None] = mapped_column(
        "订单状态", String(32), nullable=True, comment="平台订单状态原文"
    )
    refund_status: Mapped[str | None] = mapped_column(
        "退款状态", String(32), nullable=True, comment="退款状态原文"
    )
    paid_at: Mapped[datetime | None] = mapped_column(
        "支付时间", DateTime, nullable=True, comment="买家支付时间"
    )
    product_name: Mapped[str | None] = mapped_column(
        "商品名称", String(255), nullable=True, comment="商品名称"
    )
    product_model: Mapped[str | None] = mapped_column(
        "商品型号", String(255), nullable=True, comment="商品型号（SKU 规格名）"
    )
    quantity: Mapped[int] = mapped_column(
        "商品件数", UInt, nullable=False, server_default=text("1"), comment="商品件数"
    )
    buyer_message: Mapped[str | None] = mapped_column(
        "买家留言", Text, nullable=True, comment="买家留言/买家备注原文"
    )
    seller_note: Mapped[str | None] = mapped_column(
        "卖家备注", Text, nullable=True, comment="卖家备注原文"
    )
    shipping_method: Mapped[str | None] = mapped_column(
        "物流方式", String(64), nullable=True, comment="物流方式"
    )
    recipient_name: Mapped[str | None] = mapped_column(
        "收货人/提货人姓名", String(64), nullable=True, comment="收货人/提货人姓名"
    )
    recipient_phone: Mapped[str | None] = mapped_column(
        "收货人/提货人手机号", String(32), nullable=True, comment="收货人/提货人手机号"
    )
    recipient_address: Mapped[str | None] = mapped_column(
        "收货/提货详细地址", String(500), nullable=True, comment="收货/提货详细地址"
    )
    order_template_info: Mapped[str | None] = mapped_column(
        "下单模板信息", String(500), nullable=True, comment="下单模板信息"
    )


class ShopProduct(Base):
    """③ 店铺商品数据表。"""

    __tablename__ = "shop_product"
    __table_args__ = (
        UniqueConstraint("商品ID", "型号ID", name="uk_product_model"),
    )

    id: Mapped[int] = mapped_column(
        "自增ID", UBigInt, primary_key=True, autoincrement=True, comment="自增ID（主键）"
    )
    product_id: Mapped[str] = mapped_column(
        "商品ID", String(64), nullable=False, comment="商品ID（等同原始订单表商品ID）"
    )
    product_title: Mapped[str | None] = mapped_column(
        "商品标题", String(500), nullable=True, comment="商品标题"
    )
    product_model: Mapped[str | None] = mapped_column(
        "商品型号", String(255), nullable=True, comment="商品型号"
    )
    model_id: Mapped[str] = mapped_column(
        "型号ID", String(64), nullable=False, comment="型号ID（等同原始订单表SKU ID）"
    )
    product_type: Mapped[str | None] = mapped_column(
        "商品类型", String(64), nullable=True, comment="商品类型（现货/预售等）"
    )
    expected_finish_month: Mapped[str | None] = mapped_column(
        "预计完工月份", String(20), nullable=True, comment="预计完工月份，约定格式 YYYY-MM"
    )
    shipped_at: Mapped[datetime | None] = mapped_column(
        "发货时间", DateTime, nullable=True, comment="发货时间"
    )
    seller_note: Mapped[str | None] = mapped_column(
        "卖家备注", Text, nullable=True, comment="卖家备注"
    )
    can_ship: Mapped[bool] = mapped_column(
        "can_ship",
        Boolean,
        nullable=False,
        server_default=text("1"),
        comment="是否可发货（0=不可发货，预售判定直接拦截）",
    )
    arrival_time: Mapped[str | None] = mapped_column(
        "arrival_time",
        String(20),
        nullable=True,
        comment="预计到货时间（YYYY-MM），替代/辅助预计完工月份",
    )


class ExportRecord(Base):
    """④ 导出记录表。

    修正后时机：进入“生成中”时先插入（快照数暂填 0）拿到导出记录ID；
    “完成”时回填两个快照数与处理后/未发货数据表ID。
    """

    __tablename__ = "export_record"
    __table_args__ = (
        Index("idx_export_batch", "导入批次ID"),
        Index("idx_export_time", "导出时间"),
    )

    export_id: Mapped[int] = mapped_column(
        "导出记录ID", UBigInt, primary_key=True, autoincrement=True, comment="导出记录ID（主键）"
    )
    import_batch_id: Mapped[int] = mapped_column(
        "导入批次ID",
        UBigInt,
        ForeignKey("process_task.任务ID", ondelete="RESTRICT", onupdate="RESTRICT"),
        nullable=False,
        comment="导入批次ID（= 处理任务表任务ID）",
    )
    exported_at: Mapped[datetime] = mapped_column(
        "导出时间", DateTime, nullable=False, server_default=text("CURRENT_TIMESTAMP"), comment="导出时间"
    )
    processed_table_id: Mapped[int | None] = mapped_column(
        "处理后订单数据表ID", UBigInt, nullable=True, comment="处理后订单数据表ID（逻辑引用，完成时回填）"
    )
    undelivered_table_id: Mapped[int | None] = mapped_column(
        "未发货数据表ID", UBigInt, nullable=True, comment="未发货数据表ID（逻辑引用，完成时回填）"
    )
    exported_order_count: Mapped[int] = mapped_column(
        "导出单数快照", UInt, nullable=False, server_default=text("0"), comment="导出单数快照（按订单编号去重）"
    )
    undelivered_order_count: Mapped[int] = mapped_column(
        "未发货单数快照", UInt, nullable=False, server_default=text("0"), comment="未发货单数快照"
    )
    operator: Mapped[str | None] = mapped_column(
        "操作人", String(100), nullable=True, comment="操作人（商户名称）"
    )


class ProcessedOrder(Base):
    """⑤ 处理后订单数据表：同一导出记录内同订单号只一行（跨批次隔离）。"""

    __tablename__ = "processed_order"
    __table_args__ = (
        UniqueConstraint("导出记录ID", "订单编号", name="uk_export_order_no"),
        Index("idx_processed_export", "导出记录ID"),
    )

    processed_id: Mapped[int] = mapped_column(
        "处理后订单数据表ID", UBigInt, primary_key=True, autoincrement=True,
        comment="处理后订单数据表ID（主键，全新自增）",
    )
    export_id: Mapped[int | None] = mapped_column(
        "导出记录ID",
        UBigInt,
        ForeignKey("export_record.导出记录ID", ondelete="CASCADE", onupdate="RESTRICT"),
        nullable=True,
        comment="导出记录ID（生成中可先为 NULL，完成时回填）",
    )
    order_no: Mapped[str] = mapped_column(
        "订单编号", String(64), nullable=False,
        comment="订单编号（同一导出记录内同订单号只一行）",
    )
    products: Mapped[str] = mapped_column(
        "商品", String(4000), nullable=False, server_default=text("''"),
        comment="商品字段（格式：商品名称*件数，多型号用逗号分隔）",
    )
    recipient_name: Mapped[str | None] = mapped_column(
        "收货人/提货人姓名", String(64), nullable=True, comment="收货人/提货人姓名"
    )
    recipient_phone: Mapped[str | None] = mapped_column(
        "收货人/提货人手机号", String(32), nullable=True, comment="收货人/提货人手机号"
    )
    recipient_address: Mapped[str | None] = mapped_column(
        "收货/提货详细地址", String(500), nullable=True, comment="收货/提货详细地址"
    )
    seller_note: Mapped[str | None] = mapped_column(
        "卖家备注", Text, nullable=True, comment="卖家备注"
    )
    product_lines: Mapped[list[dict[str, Any]] | None] = mapped_column(
        "商品行明细", JSON, nullable=True,
        comment="商品行明细（合并前的商品名称/型号/件数，供复核与重新拆分回溯）",
    )
    original_products_snapshot: Mapped[str | None] = mapped_column(
        "原始商品快照", Text, nullable=True,
        comment="AI 追加前的原始商品字段快照（用于回滚）",
    )
    append_log: Mapped[list[dict[str, Any]] | None] = mapped_column(
        "追加记录", JSON, nullable=True,
        comment="AI 追加记录（JSON 数组：指令、规则、改前改后与批次ID）",
    )


class UndeliveredOrder(Base):
    """⑥ 未发货数据表：继承原始订单全部字段 + 未发货判定字段。"""

    __tablename__ = "undelivered_order"
    __table_args__ = (
        Index("idx_undelivered_export", "导出记录ID"),
        Index("idx_undelivered_batch", "导入批次ID"),
        Index("idx_undelivered_raw", "原始订单ID"),
        Index("idx_undelivered_order_no", "订单编号"),
        Index("idx_undelivered_status", "未发订单状态", "未发类型"),
    )

    undelivered_id: Mapped[int] = mapped_column(
        "未发货数据表ID", UBigInt, primary_key=True, autoincrement=True, comment="未发货数据表ID（主键）"
    )
    export_id: Mapped[int | None] = mapped_column(
        "导出记录ID",
        UBigInt,
        ForeignKey("export_record.导出记录ID", ondelete="CASCADE", onupdate="RESTRICT"),
        nullable=True,
        comment="导出记录ID（处理中可先为 NULL，完成时回填）",
    )
    raw_order_id: Mapped[int] = mapped_column(
        "原始订单ID",
        UBigInt,
        ForeignKey("raw_order.原始订单ID", ondelete="RESTRICT", onupdate="RESTRICT"),
        nullable=False,
        comment="原始订单ID（溯源到导入批次）",
    )
    import_batch_id: Mapped[int] = mapped_column(
        "导入批次ID",
        UBigInt,
        ForeignKey("process_task.任务ID", ondelete="RESTRICT", onupdate="RESTRICT"),
        nullable=False,
        comment="导入批次ID（= 处理任务表任务ID）",
    )

    # ---- 继承自原始订单数据表的全部字段 ----
    order_no: Mapped[str] = mapped_column(
        "订单编号", String(64), nullable=False, comment="平台订单编号（同一订单号可多行）"
    )
    product_id: Mapped[str | None] = mapped_column(
        "商品ID", String(64), nullable=True, comment="商品ID（等同本店商品ID）"
    )
    sku_id: Mapped[str | None] = mapped_column(
        "SKU ID", String(64), nullable=True, comment="SKU ID（等同本店商品SKU ID）"
    )
    order_status: Mapped[str | None] = mapped_column(
        "订单状态", String(32), nullable=True, comment="平台订单状态原文"
    )
    refund_status: Mapped[str | None] = mapped_column(
        "退款状态", String(32), nullable=True, comment="退款状态原文"
    )
    paid_at: Mapped[datetime | None] = mapped_column(
        "支付时间", DateTime, nullable=True, comment="买家支付时间"
    )
    product_name: Mapped[str | None] = mapped_column(
        "商品名称", String(255), nullable=True, comment="商品名称"
    )
    product_model: Mapped[str | None] = mapped_column(
        "商品型号", String(255), nullable=True, comment="商品型号（SKU 规格名）"
    )
    quantity: Mapped[int] = mapped_column(
        "商品件数", UInt, nullable=False, server_default=text("1"), comment="商品件数"
    )
    buyer_message: Mapped[str | None] = mapped_column(
        "买家留言", Text, nullable=True, comment="买家留言/买家备注原文"
    )
    seller_note: Mapped[str | None] = mapped_column(
        "卖家备注", Text, nullable=True, comment="卖家备注原文"
    )
    shipping_method: Mapped[str | None] = mapped_column(
        "物流方式", String(64), nullable=True, comment="物流方式"
    )
    recipient_name: Mapped[str | None] = mapped_column(
        "收货人/提货人姓名", String(64), nullable=True, comment="收货人/提货人姓名"
    )
    recipient_phone: Mapped[str | None] = mapped_column(
        "收货人/提货人手机号", String(32), nullable=True, comment="收货人/提货人手机号"
    )
    recipient_address: Mapped[str | None] = mapped_column(
        "收货/提货详细地址", String(500), nullable=True, comment="收货/提货详细地址"
    )
    order_template_info: Mapped[str | None] = mapped_column(
        "下单模板信息", String(500), nullable=True, comment="下单模板信息"
    )

    # ---- 未发货数据表额外字段 ----
    undelivered_type: Mapped[str] = mapped_column(
        "未发类型",
        MySQLEnum(*UndeliveredType.values(), name="undelivered_type"),
        nullable=False,
        server_default=text(f"'{UndeliveredType.DOUBT.value}'"),
        comment="未发类型：地址/留言/拆单/存疑",
    )
    undelivered_reason: Mapped[str | None] = mapped_column(
        "未发原因", Text, nullable=True, comment="未发原因（具体到字段的错误说明）"
    )
    reply_script: Mapped[str | None] = mapped_column(
        "回复话术", Text, nullable=True, comment="发买家的预期管理话术（支持编辑回写）"
    )
    confidence: Mapped[Decimal | None] = mapped_column(
        "置信度", Numeric(4, 3), nullable=True, comment="模型判定置信度（0.000-1.000，<0.7 为存疑）"
    )
    decision_basis: Mapped[dict[str, Any] | None] = mapped_column(
        "判定依据", JSON, nullable=True, comment="判定依据（命中留言原文片段、模型判定理由、置信度等）"
    )
    undelivered_status: Mapped[str] = mapped_column(
        "未发订单状态",
        MySQLEnum(*OrderStatus.values(), name="undelivered_order_status"),
        nullable=False,
        server_default=text(f"'{OrderStatus.PENDING.value}'"),
        comment="订单状态：未处理/已纳入/已作废（软删，不物理删）",
    )
    updated_at: Mapped[datetime] = mapped_column(
        "更新时间",
        DateTime,
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP"),
        server_onupdate=text("CURRENT_TIMESTAMP"),
        comment="更新时间（纳入/作废时自动更新）",
    )


class MisjudgeSample(Base):
    """⑦ 误判样本表：复核把未发货行纳入处理后表时自动写入。"""

    __tablename__ = "misjudge_sample"
    __table_args__ = (
        Index("idx_misjudge_undelivered", "未发货数据表ID"),
        Index("idx_misjudge_time", "创建时间"),
    )

    sample_id: Mapped[int] = mapped_column(
        "样本ID", UBigInt, primary_key=True, autoincrement=True, comment="样本ID（主键）"
    )
    undelivered_id: Mapped[int] = mapped_column(
        "未发货数据表ID",
        UBigInt,
        ForeignKey("undelivered_order.未发货数据表ID", ondelete="CASCADE", onupdate="RESTRICT"),
        nullable=False,
        comment="未发货数据表ID（误判来源行）",
    )
    raw_message: Mapped[str | None] = mapped_column(
        "留言原文", Text, nullable=True, comment="留言原文（few-shot 示例素材）"
    )
    products: Mapped[str | None] = mapped_column(
        "商品", String(4000), nullable=True, comment="商品（名称*件数，多行逗号分隔）"
    )
    model_verdict: Mapped[str | None] = mapped_column(
        "模型判定", String(500), nullable=True, comment="模型原判定结果（如 拦截/存疑及类型）"
    )
    confidence: Mapped[Decimal | None] = mapped_column(
        "置信度", Numeric(4, 3), nullable=True, comment="模型原始置信度（0.000-1.000）"
    )
    human_correction: Mapped[str | None] = mapped_column(
        "人工修正结果", String(500), nullable=True, comment="人工修正结果（如 纳入处理/保持拦截）"
    )
    created_at: Mapped[datetime] = mapped_column(
        "创建时间", DateTime, nullable=False, server_default=text("CURRENT_TIMESTAMP"), comment="创建时间"
    )


class OperationLog(Base):
    """⑧ 操作日志表：任务ID/导入批次ID 为逻辑关联，不建外键。"""

    __tablename__ = "operation_log"
    __table_args__ = (
        Index("idx_log_task", "任务ID"),
        Index("idx_log_batch", "导入批次ID"),
        Index("idx_log_time", "时间"),
        Index("idx_log_level", "级别"),
    )

    log_id: Mapped[int] = mapped_column(
        "日志ID", UBigInt, primary_key=True, autoincrement=True, comment="日志ID（主键）"
    )
    task_id: Mapped[int | None] = mapped_column(
        "任务ID", UBigInt, nullable=True, comment="任务ID（= 导入批次ID，非任务级日志可空，逻辑关联不建外键）"
    )
    import_batch_id: Mapped[int | None] = mapped_column(
        "导入批次ID", UBigInt, nullable=True, comment="导入批次ID（= 处理任务表任务ID，逻辑关联不建外键）"
    )
    stage: Mapped[str | None] = mapped_column(
        "环节", String(64), nullable=True, comment="环节（导入/校验/拆单确认/生成/导出/监控等）"
    )
    level: Mapped[str] = mapped_column(
        "级别",
        MySQLEnum(*LogLevel.values(), name="log_level"),
        nullable=False,
        server_default=text(f"'{LogLevel.INFO.value}'"),
        comment="日志级别（含监控异常与失败重试）",
    )
    content: Mapped[str | None] = mapped_column(
        "内容", Text, nullable=True, comment="日志内容/异常原因推测与处理建议"
    )
    logged_at: Mapped[datetime] = mapped_column(
        "时间", DateTime, nullable=False, server_default=text("CURRENT_TIMESTAMP"), comment="时间"
    )


class ProcessTask(Base):
    """⑨ 处理任务表：任务ID 同时作为导入批次ID，状态机持久化。"""

    __tablename__ = "process_task"
    __table_args__ = (
        UniqueConstraint("导入批次ID", name="uk_task_batch"),
        Index("idx_task_status_time", "当前状态", "创建时间"),
    )

    task_id: Mapped[int] = mapped_column(
        "任务ID", UBigInt, primary_key=True, autoincrement=True, comment="任务ID（主键，同时作为导入批次ID）"
    )
    import_batch_id: Mapped[int] = mapped_column(
        "导入批次ID", UBigInt, nullable=False, comment="导入批次ID（= 任务ID，冗余存储便于前端选择批次）"
    )
    status: Mapped[str] = mapped_column(
        "当前状态",
        MySQLEnum(*TaskStatus.values(), name="task_status"),
        nullable=False,
        server_default=text(f"'{TaskStatus.IMPORTING.value}'"),
        comment="当前状态（导入中→校验中→待拆单确认→生成中→完成，异常为失败）",
    )
    fail_reason: Mapped[str | None] = mapped_column(
        "失败原因", Text, nullable=True, comment="失败原因（网络/模型异常等）"
    )
    retry_count: Mapped[int] = mapped_column(
        "重试次数", UInt, nullable=False, server_default=text("0"), comment="重试次数"
    )
    created_at: Mapped[datetime] = mapped_column(
        "创建时间", DateTime, nullable=False, server_default=text("CURRENT_TIMESTAMP"), comment="创建时间"
    )
    updated_at: Mapped[datetime] = mapped_column(
        "更新时间",
        DateTime,
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP"),
        server_onupdate=text("CURRENT_TIMESTAMP"),
        comment="更新时间",
    )
