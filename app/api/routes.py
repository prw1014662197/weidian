"""阶段五 / 六接口。

路由前缀 /api，接口清单：
- POST /api/tasks/import                        上传 Excel、创建任务并投递 run
- GET  /api/tasks/{task_id}                     任务状态（含待拆单建议）
- POST /api/tasks/{task_id}/split/confirm       拆单确认并投递 resume
- GET  /api/exports                             导出记录列表
- GET  /api/exports/{export_id}/undelivered     未发货列表（复核抽屉）
- POST /api/exports/{export_id}/review/include  复核纳入
- GET  /api/exports/{export_id}/summary         导出前单数提示
- GET  /api/exports/{export_id}/download        导出 Excel
- GET  /api/stats                               拦截统计与误判趋势
"""

from __future__ import annotations

import io
from urllib.parse import quote

from fastapi import APIRouter, File, HTTPException, Query, UploadFile
from fastapi.responses import StreamingResponse

from app.core.errors import (
    BusinessError,
    NotFoundError,
    ServiceUnavailableError,
)
from app.schemas import (
    AiAppendConfirmOut,
    AiAppendConfirmRequest,
    AiAppendPreviewOut,
    AiAppendPreviewRequest,
    AiAppendRevokeOut,
    ExportListItem,
    ExportListOut,
    ExportSummary,
    InsightAskOut,
    InsightPresetOut,
    InsightQuestionRequest,
    ProcessedOrderQueryOut,
    ProductConfigUpdate,
    ProductImportResult,
    ProductItemOut,
    ProductListOut,
    ReviewIncludeRequest,
    ReviewIncludeResult,
    SplitConfirmRequest,
    SplitConfirmResult,
    StatsResponse,
    TaskImportResult,
    TaskRetryResult,
    TaskStatusOut,
    UndeliveredListOut,
)
from app.services.ai_append_service import (
    confirm_append,
    preview_append,
    revoke_append,
)
from app.services.product_service import (
    import_products,
    list_products,
    update_product_config,
)
from app.services.export_service import (
    _XLSX_MEDIA_TYPE,
    ExportScope,
    build_export,
    list_exports,
)
from app.services.review_service import (
    get_export_summary,
    include_undelivered,
    list_undelivered,
)
from app.services.insight_service import ask_insight, get_insight
from app.services.processed_order_service import list_processed_orders
from app.services.stats_service import get_stats
from app.services.task_service import (
    confirm_split,
    get_task_status,
    import_excel,
    retry_failed_task,
)

router = APIRouter(prefix="/api", tags=["任务 / 复核 / 导出 / 统计"])


def _http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, NotFoundError):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, ServiceUnavailableError):
        return HTTPException(status_code=503, detail=str(exc))
    return HTTPException(status_code=400, detail=str(exc))


@router.post(
    "/tasks/import",
    response_model=TaskImportResult,
    summary="上传 Excel，创建处理任务并投递队列",
)
def upload_task(file: UploadFile = File(...)) -> TaskImportResult:
    content = file.file.read()
    try:
        result = import_excel(file.filename or "upload.xlsx", content)
    except (BusinessError, NotFoundError, ServiceUnavailableError) as exc:
        raise _http_error(exc) from exc
    return TaskImportResult(**result)


@router.post(
    "/products/import",
    response_model=ProductImportResult,
    summary="导入/更新店铺商品库（按 商品ID + 型号ID Upsert）",
)
def upload_products(file: UploadFile = File(...)) -> ProductImportResult:
    content = file.file.read()
    try:
        result = import_products(file.filename or "products.xlsx", content)
    except (BusinessError, NotFoundError, ServiceUnavailableError) as exc:
        raise _http_error(exc) from exc
    return ProductImportResult(**result)


@router.get(
    "/products",
    response_model=ProductListOut,
    summary="商品配置中心：商品列表",
)
def get_products() -> ProductListOut:
    return ProductListOut(**list_products())


@router.put(
    "/products/{product_pk}/config",
    response_model=ProductItemOut,
    summary="更新商品的可发货状态与预计到货时间",
)
def set_product_config(
    product_pk: int, payload: ProductConfigUpdate
) -> ProductItemOut:
    try:
        result = update_product_config(
            product_pk, payload.can_ship, payload.arrival_time
        )
    except (BusinessError, NotFoundError) as exc:
        raise _http_error(exc) from exc
    return ProductItemOut(**result)


@router.get(
    "/tasks/{task_id}",
    response_model=TaskStatusOut,
    summary="任务状态（待拆单确认时附带拆单建议）",
)
def task_status(task_id: int) -> TaskStatusOut:
    try:
        result = get_task_status(task_id)
    except (BusinessError, NotFoundError) as exc:
        raise _http_error(exc) from exc
    return TaskStatusOut(**result)


@router.post(
    "/tasks/{task_id}/split/confirm",
    response_model=SplitConfirmResult,
    summary="确认拆单策略并投递 resume 消息",
)
def split_confirm(task_id: int, payload: SplitConfirmRequest) -> SplitConfirmResult:
    decision = {"mode": payload.mode}
    if payload.line_flags is not None:
        decision["line_flags"] = payload.line_flags
    try:
        result = confirm_split(task_id, decision)
    except (BusinessError, NotFoundError, ServiceUnavailableError) as exc:
        raise _http_error(exc) from exc
    return SplitConfirmResult(**result)


@router.post(
    "/tasks/{task_id}/retry",
    response_model=TaskRetryResult,
    summary="重新投递失败任务（从最近 checkpoint / 已成功步骤继续）",
)
def task_retry(task_id: int) -> TaskRetryResult:
    try:
        result = retry_failed_task(task_id)
    except (BusinessError, NotFoundError, ServiceUnavailableError) as exc:
        raise _http_error(exc) from exc
    return TaskRetryResult(**result)


@router.get(
    "/exports",
    response_model=ExportListOut,
    summary="导出记录列表",
)
def exports(limit: int = Query(default=50, ge=1, le=200)) -> ExportListOut:
    data = list_exports(limit)
    return ExportListOut(
        items=[ExportListItem(**item) for item in data["items"]]
    )


@router.get(
    "/exports/{export_id}/undelivered",
    response_model=UndeliveredListOut,
    summary="未发货列表（复核抽屉）",
)
def export_undelivered(
    export_id: int,
    status: str | None = Query(default=None, description="未处理 / 已纳入 / 已作废"),
) -> UndeliveredListOut:
    try:
        result = list_undelivered(export_id, status=status)
    except (BusinessError, NotFoundError) as exc:
        raise _http_error(exc) from exc
    return UndeliveredListOut(**result)


@router.post(
    "/exports/{export_id}/review/include",
    response_model=ReviewIncludeResult,
    summary="复核纳入：把未发货行纳入处理后订单",
)
def review_include(export_id: int, payload: ReviewIncludeRequest) -> ReviewIncludeResult:
    try:
        result = include_undelivered(export_id, payload.undelivered_ids)
    except (BusinessError, NotFoundError) as exc:
        raise _http_error(exc) from exc
    return ReviewIncludeResult(**result)


@router.get(
    "/exports/{export_id}/summary",
    response_model=ExportSummary,
    summary="导出记录概要（导出前提示单数）",
)
def export_summary(export_id: int) -> ExportSummary:
    try:
        result = get_export_summary(export_id)
    except NotFoundError as exc:
        raise _http_error(exc) from exc
    return ExportSummary(**result)


@router.post(
    "/exports/{export_id}/ai-preview",
    response_model=AiAppendPreviewOut,
    summary="AI 订单追加：解析自然语言指令并预览改前/改后",
)
def ai_append_preview(
    export_id: int, payload: AiAppendPreviewRequest
) -> AiAppendPreviewOut:
    try:
        result = preview_append(export_id, payload.instruction)
    except (BusinessError, NotFoundError, ServiceUnavailableError) as exc:
        raise _http_error(exc) from exc
    return AiAppendPreviewOut(**result)


@router.post(
    "/exports/{export_id}/ai-confirm",
    response_model=AiAppendConfirmOut,
    summary="AI 订单追加：确认预览结果并批量落库（只追加不修改）",
)
def ai_append_confirm(
    export_id: int, payload: AiAppendConfirmRequest
) -> AiAppendConfirmOut:
    try:
        expected = (
            [item.model_dump() for item in payload.expected]
            if payload.expected is not None
            else None
        )
        conditions = (
            payload.conditions.model_dump()
            if payload.conditions is not None
            else None
        )
        result = confirm_append(
            export_id,
            payload.instruction,
            [item.model_dump() for item in payload.actions],
            expected,
            conditions,
        )
    except (BusinessError, NotFoundError, ServiceUnavailableError) as exc:
        raise _http_error(exc) from exc
    return AiAppendConfirmOut(**result)


@router.post(
    "/exports/{export_id}/ai-revoke",
    response_model=AiAppendRevokeOut,
    summary="AI 订单追加：一键撤销，恢复原始商品快照与赠品行",
)
def ai_append_revoke(export_id: int) -> AiAppendRevokeOut:
    try:
        result = revoke_append(export_id)
    except (BusinessError, NotFoundError, ServiceUnavailableError) as exc:
        raise _http_error(exc) from exc
    return AiAppendRevokeOut(**result)


@router.get(
    "/exports/{export_id}/download",
    summary="导出 Excel：处理后 / 未发货 / 双 Sheet 合并",
)
def download_export(
    export_id: int,
    scope: ExportScope = Query(
        default="processed",
        description="processed=处理后订单；undelivered=未发货；combined=双 Sheet",
    ),
) -> StreamingResponse:
    try:
        data, filename = build_export(export_id, scope)
    except (BusinessError, NotFoundError) as exc:
        raise _http_error(exc) from exc

    return StreamingResponse(
        io.BytesIO(data),
        media_type=_XLSX_MEDIA_TYPE,
        headers={
            "Content-Disposition": (
                "attachment; "
                f"filename*=UTF-8''{quote(filename)}"
            )
        },
    )


@router.get(
    "/exports/{export_id}/insight",
    response_model=InsightPresetOut,
    summary="智能问数：预设分析卡片（只读，不调用模型）",
)
def export_insight(export_id: int) -> InsightPresetOut:
    try:
        result = get_insight(export_id)
    except (BusinessError, NotFoundError, ServiceUnavailableError) as exc:
        raise _http_error(exc) from exc
    return InsightPresetOut(**result)


@router.post(
    "/exports/{export_id}/ask",
    response_model=InsightAskOut,
    summary="智能问数：自然语言提问（白名单 query_plan + 只读聚合）",
)
def export_ask(
    export_id: int, payload: InsightQuestionRequest
) -> InsightAskOut:
    try:
        result = ask_insight(export_id, payload.question)
    except (BusinessError, NotFoundError, ServiceUnavailableError) as exc:
        raise _http_error(exc) from exc
    return InsightAskOut(**result)


@router.get(
    "/exports/{export_id}/processed-orders",
    response_model=ProcessedOrderQueryOut,
    summary="订单查询：处理后订单只读分页列表",
)
def export_processed_orders(
    export_id: int,
    page: int = Query(default=1, ge=1),
    size: int = Query(default=20, ge=1, le=100),
) -> ProcessedOrderQueryOut:
    try:
        result = list_processed_orders(export_id, page=page, size=size)
    except (BusinessError, NotFoundError, ServiceUnavailableError) as exc:
        raise _http_error(exc) from exc
    return ProcessedOrderQueryOut(**result)


@router.get(
    "/stats",
    response_model=StatsResponse,
    summary="拦截统计：拦截总数、人工撤销率、低置信度占比、误判趋势",
)
def stats(
    export_id: int | None = Query(default=None, ge=1, description="按导出记录过滤"),
    days: int = Query(default=30, ge=1, le=365, description="误判趋势天数"),
) -> StatsResponse:
    try:
        result = get_stats(export_id=export_id, days=days)
    except NotFoundError as exc:
        raise _http_error(exc) from exc
    return StatsResponse(**result)
