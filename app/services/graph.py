"""LangGraph 图编排：导入 → 校验 → 待拆单确认 → 生成 → 完成。

状态机与幂等：
- 每个节点执行前先查 process_task.当前状态，已完成的步骤直接跳过；
- 状态推进只向前，节点内部失败由 worker 统一置为“失败”，重复投递从最近的
  LangGraph checkpoint 继续；
- 待拆单确认节点调用 interrupt()，worker 结束本次消费；商户确认后投递
  resume 消息，节点恢复执行且不会重复调用前面的 Agent。

数据原则：
- MySQL 是唯一事实来源（任务状态、原始订单、未发货、处理后、导出记录）；
- LangGraph checkpoint（SQLite）只保存流程中间结果（拆单结论、确认结果），
  用于进程重启后续跑。
"""

from __future__ import annotations

import logging
import re
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from decimal import Decimal
from typing import Any, Callable, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.agents import (
    check_addresses_batch,
    check_messages_batch,
    detect_presale_batch,
    fallback_presale_verdicts,
    fallback_reply_script,
    generate_reply_scripts_batch,
    triage_orders_batch,
)
from app.core.config import get_settings
from app.core.constants import LogLevel, OrderStatus, TaskStatus, UndeliveredType
from app.core.db import SessionLocal
from app.core.llm import LLMFatalError, LLMUnavailableError
from app.models import (
    ExportRecord,
    MerchantInfo,
    OperationLog,
    ProcessedOrder,
    ProcessTask,
    RawOrder,
    ShopProduct,
    UndeliveredOrder,
)
from app.services.product_format import build_line_dict, format_product_line, format_products

logger = logging.getLogger(__name__)
settings = get_settings()

# =============================================================================
# 【图编排核心定义】
# PipelineError：图内业务异常，worker 捕获后置任务失败并写失败原因。
# PipelineState：LangGraph 状态字典，仅保存流程中间态（split 拆单结论、decision 商户确认结果），
#                业务事实（任务状态/订单/导出记录）始终落 MySQL。
# RAW_INHERIT_FIELDS：原始订单继承到未发货表的字段清单（与 DDL 对齐）。
# _SKIP_IF_AT_OR_AFTER：状态→流程步序号映射，用于节点幂等跳过（已走过该步就直接 return）。
# =============================================================================
class PipelineError(RuntimeError):
    """图编排中的业务异常（会被 worker 置为失败并写失败原因）。"""


class PipelineState(TypedDict, total=False):
    task_id: int
    batch_id: int
    status: str
    # order_no -> {"is_mixed", "summary", "line_verdicts": [...]}
    split: dict[str, Any]
    # 商户确认结果：{"mode": "default"|"confirm", "line_flags": {order_no: {index: bool}}}
    decision: dict[str, Any]


# 原始订单表需要继承到未发货表的字段（与 DDL 一致）
RAW_INHERIT_FIELDS = (
    "order_no",
    "product_id",
    "sku_id",
    "order_status",
    "refund_status",
    "paid_at",
    "product_name",
    "product_model",
    "quantity",
    "buyer_message",
    "seller_note",
    "shipping_method",
    "recipient_name",
    "recipient_phone",
    "recipient_address",
    "order_template_info",
)

_SKIP_IF_AT_OR_AFTER = {
    TaskStatus.IMPORTING.value: 0,
    TaskStatus.VALIDATING.value: 1,
    TaskStatus.AWAITING_SPLIT_CONFIRM.value: 2,
    TaskStatus.GENERATING.value: 3,
    TaskStatus.COMPLETED.value: 4,
}


# =============================================================================
# 【通用工具函数】
# _log：写 operation_log（阶段/级别/内容），审计与排障。
# _get_task：按 task_id 取任务，不存在抛 PipelineError。
# _empty_product_name_ids：找出商品名称为空的原始订单行（导入告警用）。
# _load_batch：一次性加载本批次原始订单 + 全量商品库内存字典，防 N+1；
#              商品库只补“商品类型/预计完工月份/是否可发货/到货时间”，
#              product_name 只取原始订单真实值，不反向补商品名。
# _group_by_order：按订单号分组。
# _line_index_map：raw_order_id -> (订单号, 行号)。
# _new_undelivered：由原始行复制出未发货记录（继承字段 + 判定字段）。
# _set_status：任务状态推进（仅变化时记日志）。
# _get_or_create_export：生成阶段先创建/获取导出记录（快照暂 0，完成回填）。
# =============================================================================
def _log(
    db: Session,
    task_id: int | None,
    batch_id: int | None,
    stage: str,
    level: str,
    content: str,
) -> None:
    db.add(
        OperationLog(
            task_id=task_id,
            import_batch_id=batch_id,
            stage=stage,
            level=level,
            content=content,
        )
    )


def _get_task(db: Session, task_id: int) -> ProcessTask:
    task = db.get(ProcessTask, task_id)
    if task is None:
        raise PipelineError(f"任务不存在：task_id={task_id}")
    return task


def _empty_product_name_ids(items: list[Any]) -> list[Any]:
    """找出 product_name 为空的原始订单行（ORM 对象或 dict 均可）。"""
    empty_ids: list[Any] = []
    for item in items:
        if isinstance(item, dict):
            raw_id = item.get("raw_order_id")
            name = item.get("product_name")
        else:
            raw_id = getattr(item, "raw_order_id", None)
            name = getattr(item, "product_name", None)
        if not str(name or "").strip():
            empty_ids.append(raw_id)
    return empty_ids


def _load_batch(batch_id: int) -> list[dict[str, Any]]:
    """读取批次原始订单，并补齐店铺商品档案（商品类型 / 预计完工月份）。

    返回的 dict 仅用于节点内部计算，不写入 checkpoint。
    """
    with SessionLocal() as db:
        rows = db.scalars(
            select(RawOrder)
            .where(RawOrder.import_batch_id == batch_id)
            .order_by(RawOrder.raw_order_id)
        ).all()
        # 一次性 SELECT * FROM shop_product，构建内存字典；
        # 后续所有订单行只在内存里匹配，绝不在 for 循环中逐条查库。
        products = db.scalars(select(ShopProduct)).all()
        product_map = {
            (p.product_id, p.model_id): p for p in products
        }
        logger.info(
            "商品库一次性载入内存：%d 条，键=(商品ID, SKU_ID)", len(product_map)
        )

        result = []
        for row in rows:
            product = product_map.get((row.product_id, row.sku_id))

            # 统一通过 build_line_dict 构造核心行字段；product_name 只取原始订单
            # 真实值，绝不用商品库标题反向补写（商品名称为空由导入校验/生成防御处理）。
            item = build_line_dict(
                raw_order_id=row.raw_order_id,
                product_name=row.product_name,
                product_model=row.product_model,
                quantity=row.quantity,
                product_id=row.product_id,
                sku_id=row.sku_id,
            )
            for field in RAW_INHERIT_FIELDS:
                if field not in item:
                    item[field] = getattr(row, field)

            item["product_found"] = product is not None
            if product is not None:
                item["product_type"] = product.product_type or ""
                item["expected_finish_month"] = product.expected_finish_month or ""
                item["can_ship"] = bool(product.can_ship)
                item["arrival_time"] = product.arrival_time or ""
            else:
                item["product_type"] = ""
                item["expected_finish_month"] = ""
                item["can_ship"] = True
                item["arrival_time"] = ""
            result.append(item)
        return result


def _group_by_order(lines: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for line in lines:
        groups[line["order_no"]].append(line)
    return dict(groups)


def _line_index_map(
    groups: dict[str, list[dict[str, Any]]],
) -> dict[int, tuple[str, int]]:
    mapping: dict[int, tuple[str, int]] = {}
    for order_no, lines in groups.items():
        for index, line in enumerate(lines):
            mapping[line["raw_order_id"]] = (order_no, index)
    return mapping


def _new_undelivered(
    line: dict[str, Any],
    batch_id: int,
    undelivered_type: str,
    reason: str,
    confidence: float | None,
    basis: dict[str, Any] | None,
) -> UndeliveredOrder:
    """由原始订单行复制出一条未发货记录（继承字段 + 判定字段）。"""
    values = {field: line.get(field) for field in RAW_INHERIT_FIELDS}
    return UndeliveredOrder(
        export_id=None,
        raw_order_id=line["raw_order_id"],
        import_batch_id=batch_id,
        undelivered_type=undelivered_type,
        undelivered_reason=reason,
        reply_script=None,
        confidence=None if confidence is None else Decimal(str(round(confidence, 3))),
        decision_basis=basis or {},
        undelivered_status=OrderStatus.PENDING.value,
        **values,
    )


def _set_status(db: Session, task: ProcessTask, status: str) -> None:
    if task.status != status:
        logger.info("任务 %s 状态：%s -> %s", task.task_id, task.status, status)
        task.status = status


def _get_or_create_export(db: Session, task: ProcessTask) -> ExportRecord:
    """生成中先创建导出记录（快照暂填 0），完成时回填。"""
    record = db.scalars(
        select(ExportRecord)
        .where(ExportRecord.import_batch_id == task.import_batch_id)
        .order_by(ExportRecord.export_id.desc())
        .limit(1)
    ).first()
    if record is not None:
        return record
    merchant_name = db.scalars(select(MerchantInfo.merchant_name).limit(1)).first()
    record = ExportRecord(
        import_batch_id=task.import_batch_id,
        exported_at=datetime.now(),
        exported_order_count=0,
        undelivered_order_count=0,
        operator=merchant_name or "默认商户",
    )
    db.add(record)
    db.flush()
    return record


# =============================================================================
# 【图节点 1 · 导入中】node_importing
# 用途：确认批次有原始订单，统计行/单数，检查商品名称为空的行并记日志，推进状态到“校验中”。
# 输入：state.task_id；输出：{batch_id, status}。
# 幂等：当前状态序号 >=1（已过导入）直接跳过。
# 关键规则：没有原始订单抛 PipelineError；商品名称为空只记 ERROR 日志，不在此拦截
#          （生成阶段再逐行跳过，整单全空则跳过该订单并记 ERROR）。
# =============================================================================
def node_importing(state: PipelineState) -> dict[str, Any]:
    task_id = int(state["task_id"])
    with SessionLocal() as db:
        task = _get_task(db, task_id)
        batch_id = task.import_batch_id

        if _SKIP_IF_AT_OR_AFTER.get(task.status, -1) >= 1:
            logger.info("任务 %s 已完成导入，跳过", task_id)
            return {"batch_id": batch_id, "status": task.status}

        rows = db.scalars(
            select(RawOrder).where(RawOrder.import_batch_id == batch_id)
        ).all()
        if not rows:
            raise PipelineError(
                f"批次 {batch_id} 没有原始订单，无法处理（请先完成 Excel 导入）"
            )
        order_count = len({row.order_no for row in rows})
        _log(
            db, task_id, batch_id, "导入", LogLevel.INFO.value,
            f"导入完成：原始订单 {len(rows)} 行，订单 {order_count} 单",
        )
        empty_name_ids = _empty_product_name_ids(rows)
        if empty_name_ids:
            message = (
                f"存在商品名称为空的原始订单行，可能表头缺失："
                f"{len(empty_name_ids)}/{len(rows)} 行"
                f"（raw_order_id 示例：{empty_name_ids[:10]}）"
            )
            logger.error("任务 %s：%s", task_id, message)
            _log(
                db, task_id, batch_id, "导入", LogLevel.ERROR.value, message
            )
        _set_status(db, task, TaskStatus.VALIDATING.value)
        db.commit()
        logger.info("任务 %s 导入完成：%d 行 / %d 单", task_id, len(rows), order_count)
        _write_progress(
            task_id,
            batch_id,
            f"已读取原始订单 {len(rows)} 行（{order_count} 单），准备进行 AI 分诊…",
        )
        return {"batch_id": batch_id, "status": task.status}


# =============================================================================
# 【校验/预售/并发工具】
# _chunks：按批次大小切块。
# _months_until_finish：把 2027-03 / 2027年3月 换算成距当前月份还有几个月。
# _apply_presale_cutoff：预售行距完工 <= 配置阈值时打 force_block 强制拦截。
# _library_presale_verdict：用内存商品库做确定性预售判定（优先级最高）：
#    ① can_ship=False → 强制拦截；② product_type 含“预售/现货”；③ 有到货/完工月份→预售；
#    ④ 否则返回 None，交 AI 名称兜底。
# _write_progress：写 operation_log(stage="进度")，供前端轮询展示；写失败不影响主流程。
# _run_batches_parallel：线程池并发跑多个 AI 批次；
#    故障分级：LLMFatalError 立即抛出；单批瞬时失败返回 error 由调用方兜底；
#    连续失败达阈值或同阶段 >=2 批全失败 → 抛 LLMUnavailableError 置任务失败。
# =============================================================================
def _chunks(items: list[Any], size: int):
    size = max(1, int(size))
    for start in range(0, len(items), size):
        yield items[start:start + size]


def _months_until_finish(value: str | None) -> int | None:
    """把 2027-03 / 2027年3月 等格式换算成距当前月份还有几个月。"""
    if not value:
        return None
    match = re.search(r"(\d{4})\D{0,4}(\d{1,2})", str(value))
    if not match:
        return None
    year, month = int(match.group(1)), int(match.group(2))
    if not 1 <= month <= 12:
        return None
    now = datetime.now()
    return (year - now.year) * 12 + (month - now.month)


def _apply_presale_cutoff(
    verdict: dict[str, Any], expected_finish_month: str | None, cutoff: int
) -> dict[str, Any]:
    """预售商品距完工不足 N 个月时，打上强制拦截标记。"""
    months = _months_until_finish(expected_finish_month)
    if cutoff and months is not None and months <= cutoff:
        verdict = dict(verdict)
        verdict["force_block"] = True
        verdict["reason"] = (
            f"{verdict.get('reason', '')}；距预计到货/完工 {months} 个月"
            f" ≤ 配置阈值 {cutoff} 个月，强制拦截"
        )
    return verdict


def _library_presale_verdict(
    line: dict[str, Any], cutoff: int
) -> dict[str, Any] | None:
    """用内存中的商品库做确定性判定。

    返回 None 表示商品不在库中或类型为空，需要交给 AI 名称兜底。
    """
    if not line.get("product_found"):
        return None

    product_type = str(line.get("product_type") or "")
    arrival = line.get("arrival_time") or ""
    expected = arrival or line.get("expected_finish_month") or ""
    line_index = int(line.get("line_index", 0))

    # 商品配置中心的“不可发货”是最高优先级，直接拦截
    if not line.get("can_ship", True):
        reason = "商品库：已设为不可发货"
        if arrival:
            reason += f"，预计到货 {arrival}"
        return {
            "line_index": line_index,
            "is_presale": True,
            "confidence": 1.0,
            "reason": reason,
            "source": "product_library",
            "force_block": True,
            "arrival_time": arrival,
        }

    if "预售" in product_type:
        reason = "商品库：商品类型=预售"
        if arrival:
            reason += f"，预计到货 {arrival}"
        verdict = {
            "line_index": line_index,
            "is_presale": True,
            "confidence": 1.0,
            "reason": reason,
            "source": "product_library",
            "arrival_time": arrival,
        }
    elif "现货" in product_type:
        return {
            "line_index": line_index,
            "is_presale": False,
            "confidence": 1.0,
            "reason": "商品库：商品类型=现货",
            "source": "product_library",
            "arrival_time": arrival,
        }
    elif expected:
        verdict = {
            "line_index": line_index,
            "is_presale": True,
            "confidence": 1.0,
            "reason": f"商品库：有预计到货/完工月份 {expected}",
            "source": "product_library",
            "arrival_time": arrival,
        }
    else:
        return None

    return _apply_presale_cutoff(verdict, expected, cutoff)


def _write_progress(task_id: int, batch_id: int, message: str) -> None:
    """把当前阶段的进度写入操作日志（stage=进度），供前端轮询展示。"""
    try:
        with SessionLocal() as db:
            db.add(
                OperationLog(
                    task_id=task_id,
                    import_batch_id=batch_id,
                    stage="进度",
                    level=LogLevel.INFO.value,
                    content=message,
                )
            )
            db.commit()
    except Exception as exc:  # noqa: BLE001 - 进度写入失败不能影响主流程
        logger.warning("写入进度失败（%s）：%s", message, exc)


def _run_batches_parallel(
    chunks: list[list[Any]],
    worker: Callable[[list[Any]], Any],
    *,
    task_id: int,
    batch_id: int,
    label: str,
    total: int,
    unit: str = "条",
    failure_state: dict[str, Any] | None = None,
) -> list[tuple[list[Any], Any | None, Exception | None]]:
    """用线程池并发执行多个 AI 批次，并在每批完成时写进度。

    失败策略：
    - LLMFatalError（401/402/403/鉴权）立即向上抛出，不降级；
    - 单批瞬时/解析失败仍返回 error 由调用方兜底；
    - 连续失败批次数达到 LLM_CONSECUTIVE_FAILURE_THRESHOLD，或同一阶段
      >=2 批且全部失败时，抛出 LLMUnavailableError 让任务失败。
    """
    if not chunks:
        return []

    workers = max(1, min(settings.AI_MAX_CONCURRENCY, len(chunks)))
    completed = 0
    results: list[tuple[list[Any], Any | None, Exception | None]] = []
    tracker = (
        failure_state
        if failure_state is not None
        else {"consecutive_failures": 0, "last_error": None}
    )
    threshold = max(1, int(settings.LLM_CONSECUTIVE_FAILURE_THRESHOLD))
    failed_batches = 0
    fatal_error: LLMFatalError | None = None

    with ThreadPoolExecutor(
        max_workers=workers, thread_name_prefix="ai-batch"
    ) as executor:
        future_map = {executor.submit(worker, chunk): chunk for chunk in chunks}
        for future in as_completed(future_map):
            chunk = future_map[future]
            try:
                result = future.result()
                error = None
            except Exception as exc:  # noqa: BLE001 - 单批失败由调用方兜底或聚合判定
                result = None
                error = exc

            if isinstance(error, LLMFatalError):
                fatal_error = error
                for pending in future_map:
                    if not pending.done():
                        pending.cancel()
                break

            results.append((chunk, result, error))
            if error is not None:
                failed_batches += 1
                tracker["last_error"] = error
            completed += len(chunk)
            _write_progress(
                task_id,
                batch_id,
                f"{label} {completed}/{total} {unit}",
            )

    if fatal_error is not None:
        logger.error("%s 遇到全局模型错误，停止任务：%s", label, fatal_error)
        raise fatal_error

    total_batches = len(chunks)
    if failed_batches == 0:
        tracker["consecutive_failures"] = 0
    else:
        tracker["consecutive_failures"] = int(
            tracker.get("consecutive_failures") or 0
        ) + failed_batches

    if (
        int(tracker.get("consecutive_failures") or 0) >= threshold
        or (total_batches >= 2 and failed_batches == total_batches)
    ):
        last_error = tracker.get("last_error")
        message = (
            f"DeepSeek 模型服务不可用：{label} 批量调用全局失败："
            f"本次失败 {failed_batches}/{total_batches} 批，"
            f"连续失败 {tracker.get('consecutive_failures')} 批（阈值 {threshold}）；"
            f"最后错误：{last_error}"
        )
        logger.error(message)
        raise LLMUnavailableError(message)

    return results

# =============================================================================
# 【批次失败兜底结果】
# _default_address_result：地址批量校验失败 → valid=False、severity=warning（待人工核实）。
# _default_message_result：留言批量校验失败 → action=doubt、存疑（放行打标，不误拦截）。
# =============================================================================
def _default_address_result() -> dict[str, Any]:
    return {
        "valid": False,
        "issue_types": ["other"],
        "reason": "地址批量校验失败，请人工核实",
        "suggestion": "核对手机号与详细地址",
        "corrected_address": None,
        "corrected_phone": None,
        "severity": "warning",
        "confidence": 0.0,
    }


def _default_message_result() -> dict[str, Any]:
    return {
        "conflict": False,
        "reason": "留言批量校验失败，已按存疑处理",
        "suggestion": "请人工确认买家留言",
        "confidence": 0.0,
        "basis": {
            "matched_text": None,
            "rationale": "",
            "conflict_type": "other",
        },
        "action": "doubt",
        "undelivered_type": UndeliveredType.DOUBT.value,
        "low_confidence": True,
        "thought": "留言批量校验失败，已按存疑处理，请人工确认",
    }

# =============================================================================
# 【图节点 2 · 校验中】node_triage_validate —— 漏斗式批量 AI 分诊核心
# 用途：全表初筛 → 地址/留言只对疑似深检 → C 类预售先用商品库确定性判定、仅未知 SKU 调 AI →
#       合并生成 split（is_mixed / 逐行 is_presale / summary），写 B 类未发货记录。
# 输入：state.task_id；输出：{batch_id, split, status=待拆单确认}。
# 幂等：当前状态序号 >=2 直接跳过。
# 分段：① 全表初筛 ② 地址深检 ③ 留言深检 ④ 单行/未拦截筛选 ⑤ 商品库直判 ⑥ AI名称兜底 ⑦ 合并split ⑧ 统计写库
# =============================================================================
def node_triage_validate(state: PipelineState) -> dict[str, Any]:
    """漏斗式校验：全量分诊 → 只对 B 类批量深检 → C 类批量预售识别。"""
    task_id = int(state["task_id"])
    with SessionLocal() as db:
        task = _get_task(db, task_id)
        batch_id = task.import_batch_id
        if _SKIP_IF_AT_OR_AFTER.get(task.status, -1) >= 2:
            logger.info("任务 %s 已完成校验，跳过", task_id)
            return {
                "batch_id": batch_id,
                "status": task.status,
                "split": state.get("split", {}),
            }

    started = time.perf_counter()
    triage_failure_state: dict[str, Any] = {
        "consecutive_failures": 0,
        "last_error": None,
    }
    lines = _load_batch(batch_id)
    groups = _group_by_order(lines)
    order_nos = list(groups.keys())

    # =========================================================================
    # 【① 全表初筛】所有订单都走一遍，产出 address_ok / message_ok 两个布尔分诊结果
    # 输入：每个订单摘要（收件人去重最多5、商品名最多10、首条留言、物流方式）
    # 调用：triage_orders_batch（按 TRIAGE_BATCH_SIZE 切块，线程池并发）
    # 兜底：单批失败/模型漏返回 → address_ok=False、message_ok=False，全部转深检
    # =========================================================================
    triage_payload = []
    for order_no, order_lines in groups.items():
        recipients = []
        seen = set()
        for line in order_lines:
            key = (
                line["recipient_name"],
                line["recipient_phone"],
                line["recipient_address"],
            )
            if key in seen:
                continue
            seen.add(key)
            recipients.append(
                {
                    "name": line["recipient_name"],
                    "phone": line["recipient_phone"],
                    "address": line["recipient_address"],
                }
            )
        triage_payload.append(
            {
                "order_no": order_no,
                "line_count": len(order_lines),
                "products": [
                    f"{line['product_name'] or ''} x{line['quantity']}"
                    for line in order_lines
                ][:10],
                "recipients": recipients[:5],
                "buyer_message": next(
                    (
                        line["buyer_message"]
                        for line in order_lines
                        if (line["buyer_message"] or "").strip()
                    ),
                    "",
                ),
                "shipping_method": order_lines[0]["shipping_method"] or "",
            }
        )

    triage_chunks = list(_chunks(triage_payload, settings.TRIAGE_BATCH_SIZE))
    triage_calls = len(triage_chunks)
    _write_progress(
        task_id,
        batch_id,
        f"正在进行 AI 全表分诊（共 {len(triage_payload)} 单，{triage_calls} 批并发处理）",
    )

    triage: dict[str, dict[str, Any]] = {}
    for chunk, result, error in _run_batches_parallel(
        triage_chunks,
        triage_orders_batch,
        task_id=task_id,
        batch_id=batch_id,
        label="正在进行 AI 全表分诊",
        total=len(triage_payload),
        unit="单",
        failure_state=triage_failure_state,
    ):
        if error is not None or result is None:
            logger.warning("分诊批次失败（%d 单），转深度校验：%s", len(chunk), error)
            for item in chunk:
                triage[item["order_no"]] = {
                    "address_ok": False,
                    "message_ok": False,
                    "reason": "分诊失败，转深度校验",
                }
        else:
            triage.update(result)

    for order_no in order_nos:
        triage.setdefault(
            order_no,
            {
                "address_ok": False,
                "message_ok": False,
                "reason": "分诊缺失，转深度校验",
            },
        )

    # =========================================================================
    # 【② 地址深检】B 类地址批量深检   只对初筛 address_ok=False 的订单行做逐条质检
    # 输入：逐行 {index, name, phone, address}
    # 调用：check_addresses_batch（按 VALIDATION_BATCH_SIZE 切块并发）
    # 兜底：批次失败 → _default_address_result()（valid=False, warning）
    # 产出：invalid_address = {(订单号, 行号)}，valid=False 的写“地址”未发货
    # =========================================================================
    address_cases: list[dict[str, Any]] = []
    address_case_map: dict[int, tuple[str, int]] = {}
    for order_no, order_lines in groups.items():
        if triage[order_no]["address_ok"]:
            continue
        for line_index, line in enumerate(order_lines):
            case_index = len(address_cases)
            address_cases.append(
                {
                    "index": case_index,
                    "name": line["recipient_name"] or "",
                    "phone": line["recipient_phone"] or "",
                    "address": line["recipient_address"] or "",
                }
            )
            address_case_map[case_index] = (order_no, line_index)

    address_chunks = list(_chunks(address_cases, settings.VALIDATION_BATCH_SIZE))
    address_calls = len(address_chunks)
    if address_chunks:
        _write_progress(
            task_id,
            batch_id,
            f"分诊完成，正在批量校验地址电话（共 {len(address_cases)} 条）",
        )

    address_results: dict[tuple[str, int], dict[str, Any]] = {}
    for chunk, results, error in _run_batches_parallel(
        address_chunks,
        check_addresses_batch,
        task_id=task_id,
        batch_id=batch_id,
        label="正在批量校验地址电话",
        total=len(address_cases),
        unit="条",
        failure_state=triage_failure_state,
    ):
        if error is not None or results is None:
            logger.warning("地址批量校验失败（%d 条）：%s", len(chunk), error)
            results = [_default_address_result() for _ in chunk]
        for case, result in zip(chunk, results):
            address_results[address_case_map[case["index"]]] = result

    # =========================================================================
    # 【③ 留言深检】只对初筛 message_ok=False 且留言非空的订单做冲突审核
    # 输入：逐订单 {index, order_no, buyer_message, shipping_method, product_names}
    # 调用：check_messages_batch（按 VALIDATION_BATCH_SIZE 切块并发）
    # 兜底：批次失败 → _default_message_result()（action=doubt，存疑）
    # 产出：action=block → message_blocked_orders（不进 C 类预售）；doubt → 写存疑
    # =========================================================================
    message_cases: list[dict[str, Any]] = []
    message_case_map: dict[int, str] = {}
    for order_no, order_lines in groups.items():
        if triage[order_no]["message_ok"]:
            continue
        message = next(
            (
                line["buyer_message"]
                for line in order_lines
                if (line["buyer_message"] or "").strip()
            ),
            "",
        )
        if not message:
            continue
        case_index = len(message_cases)
        message_cases.append(
            {
                "index": case_index,
                "order_no": order_no,
                "buyer_message": message,
                "shipping_method": order_lines[0]["shipping_method"] or "",
                "product_names": [
                    line["product_name"]
                    for line in order_lines
                    if line["product_name"]
                ],
            }
        )
        message_case_map[case_index] = order_no

    message_chunks = list(_chunks(message_cases, settings.VALIDATION_BATCH_SIZE))
    message_calls = len(message_chunks)
    if message_chunks:
        _write_progress(
            task_id,
            batch_id,
            f"正在批量解析买家留言（共 {len(message_cases)} 条）",
        )

    message_results: dict[str, dict[str, Any]] = {}
    for chunk, results, error in _run_batches_parallel(
        message_chunks,
        check_messages_batch,
        task_id=task_id,
        batch_id=batch_id,
        label="正在批量解析买家留言",
        total=len(message_cases),
        unit="条",
        failure_state=triage_failure_state,
    ):
        if error is not None or results is None:
            logger.warning("留言批量校验失败（%d 条）：%s", len(chunk), error)
            results = [_default_message_result() for _ in chunk]
        for case, result in zip(chunk, results):
            message_results[message_case_map[case["index"]]] = result

    invalid_address = {
        key for key, result in address_results.items() if not result["valid"]
    }
    message_blocked_orders = {
        order_no
        for order_no, result in message_results.items()
        if result["action"] == "block"
    }

    # ---------------- 5. C 类：商品库确定性判定 + AI 名称兜底 ----------------
    cutoff = settings.PRESALE_SHIPPING_CUTOFF_MONTHS
    c_orders: list[dict[str, Any]] = []

    for order_no, order_lines in groups.items():
        if order_no in message_blocked_orders:
            continue
        remaining_indexes = {
            index
            for index in range(len(order_lines))
            if (order_no, index) not in invalid_address
        }
        if not remaining_indexes:
            continue

        # 单行订单：只有商品库明确判定为预售时才进入 C（确定性拦截）；
        # 单行未知商品不调 AI，直接按现货放行，避免无意义的 Token 消耗。
        if len(remaining_indexes) < 2:
            single_index = next(iter(remaining_indexes))
            single_line = order_lines[single_index]
            probe = {
                "line_index": single_index,
                "product_found": single_line.get("product_found", False),
                "product_type": single_line.get("product_type") or "",
                "expected_finish_month": single_line.get("expected_finish_month") or "",
                "can_ship": single_line.get("can_ship", True),
                "arrival_time": single_line.get("arrival_time") or "",
            }
            probe_verdict = _library_presale_verdict(probe, cutoff)
            if not probe_verdict or not probe_verdict.get("is_presale"):
                continue

        c_orders.append(
            {
                "order_no": order_no,
                "lines": [
                    {
                        "line_index": index,
                        "product_name": line["product_name"] or "",
                        "product_model": line["product_model"] or "",
                        "quantity": line["quantity"],
                        "product_type": line["product_type"] or "",
                        "expected_finish_month": line["expected_finish_month"] or "",
                        "seller_note": line["seller_note"] or "",
                        "product_found": line.get("product_found", False),
                        "can_ship": line.get("can_ship", True),
                        "arrival_time": line.get("arrival_time") or "",
                    }
                    for index, line in enumerate(order_lines)
                ],
                "remaining_indexes": remaining_indexes,
            }
        )

    # 5.1 先用内存商品库硬匹配：命中现货/预售的直接判定，
    #     只有未命中或类型为空的“未知商品行”才需要 AI 名称兜底。
    deterministic: dict[str, dict[int, dict[str, Any]]] = {}
    ai_orders: list[dict[str, Any]] = []
    deterministic_orders = 0
    deterministic_lines = 0
    ai_lines = 0

    for item in c_orders:
        order_no = item["order_no"]
        verdicts: dict[int, dict[str, Any]] = {}
        unknown_lines: list[dict[str, Any]] = []

        for line in item["lines"]:
            verdict = _library_presale_verdict(line, cutoff)
            if verdict is None:
                unknown_lines.append(line)
            else:
                verdicts[line["line_index"]] = verdict
                deterministic_lines += 1

        deterministic[order_no] = verdicts
        if unknown_lines:
            ai_orders.append({"order_no": order_no, "lines": unknown_lines})
            ai_lines += len(unknown_lines)
        else:
            deterministic_orders += 1

    logger.info(
        "直接从商品库判定：%d单（%d行）；进入 AI 名称兜底判定：%d单（%d行）",
        deterministic_orders,
        deterministic_lines,
        len(ai_orders),
        ai_lines,
    )
    _write_progress(
        task_id,
        batch_id,
        (
            f"商品库直判 {deterministic_orders} 单（{deterministic_lines} 行），"
            f"AI 名称兜底 {len(ai_orders)} 单（{ai_lines} 行）"
        ),
    )

    # 5.2 只把未知商品行组装成批次，一次性交给大模型做名称兜底
    presale_chunks = list(_chunks(ai_orders, settings.PRESALE_BATCH_SIZE))
    presale_calls = len(presale_chunks)
    if presale_chunks:
        _write_progress(
            task_id,
            batch_id,
            f"正在对未知商品做 AI 名称兜底（共 {len(ai_orders)} 单 / {ai_lines} 行）",
        )

    def _presale_worker(chunk: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        payload = [
            {"order_no": item["order_no"], "lines": item["lines"]}
            for item in chunk
        ]
        return detect_presale_batch(payload)

    presale_results: dict[str, dict[str, Any]] = {}
    for chunk, result, error in _run_batches_parallel(
        presale_chunks,
        _presale_worker,
        task_id=task_id,
        batch_id=batch_id,
        label="正在对未知商品做 AI 名称兜底",
        total=len(ai_orders),
        unit="单",
        failure_state=triage_failure_state,
    ):
        if error is not None or result is None:
            logger.warning(
                "AI 名称兜底失败（%d 单），使用规则兜底：%s", len(chunk), error
            )
            for item in chunk:
                presale_results[item["order_no"]] = {
                    "summary": f"订单 {item['order_no']} 未知商品按规则兜底识别。",
                    "line_verdicts": fallback_presale_verdicts(
                        {"lines": item["lines"]},
                        settings.presale_keyword_list,
                    ),
                }
        else:
            presale_results.update(result)

    # 5.3 合并「商品库直判」与「AI 兜底」，生成最终拆单视图
    split: dict[str, dict[str, Any]] = {}
    for item in c_orders:
        order_no = item["order_no"]
        result = presale_results.get(order_no) or {}

        ai_by_index: dict[int, dict[str, Any]] = {}
        for verdict in result.get("line_verdicts") or []:
            try:
                ai_by_index[int(verdict["line_index"])] = verdict
            except (KeyError, TypeError, ValueError):
                continue

        fallback_by_index = {
            verdict["line_index"]: verdict
            for verdict in fallback_presale_verdicts(
                {"lines": item["lines"]},
                settings.presale_keyword_list,
            )
        }
        line_by_index = {line["line_index"]: line for line in item["lines"]}
        library_verdicts = deterministic.get(order_no, {})

        display_verdicts = []
        for line_index in sorted(item["remaining_indexes"]):
            line = line_by_index[line_index]
            verdict = (
                library_verdicts.get(line_index)
                or ai_by_index.get(line_index)
                or fallback_by_index.get(line_index)
                or {
                    "line_index": line_index,
                    "is_presale": False,
                    "confidence": 0.0,
                    "reason": "缺少判定，默认现货",
                }
            )
            # 商品库判定已经处理过 cutoff；AI/规则兜底的预售行在这里补一次
            if verdict.get("is_presale") and verdict.get("source") != "product_library":
                verdict = _apply_presale_cutoff(
                    verdict,
                    line.get("arrival_time") or line["expected_finish_month"],
                    cutoff,
                )

            display_verdicts.append(
                {
                    "line_index": line_index,
                    "product_name": line["product_name"],
                    "product_model": line["product_model"],
                    "quantity": line["quantity"],
                    "expected_finish_month": line["expected_finish_month"],
                    "arrival_time": line.get("arrival_time") or "",
                    "is_presale": bool(verdict.get("is_presale")),
                    "confidence": verdict.get("confidence", 0),
                    "reason": verdict.get("reason", ""),
                    "source": verdict.get("source", "ai_fallback"),
                    "force_block": bool(verdict.get("force_block", False)),
                }
            )

        # ==========================================
        # 🌟 核心修改点：加入“强制同化”兜底逻辑 🌟
        # ==========================================
        # 1. 统计当前订单有几个预售、几个现货
        presale_count = sum(1 for v in display_verdicts if v["is_presale"])
        stock_count = len(display_verdicts) - presale_count

        # 2. 如果既有预售又有现货（也就是现在会发生误拆单的情况）
        if presale_count > 0 and stock_count > 0:
            # 检查商品名称，如果这些被误判为现货的商品名字里带了“预售”字眼，或者跟预售商品属于同类
            for v in display_verdicts:
                if not v["is_presale"]:
                    name = v.get("product_name", "")
                    # 如果名字里带了“预售”或者“工期”，强行改为预售
                    if "预售" in name or "工期" in name:
                        v["is_presale"] = True
                        v["reason"] = "代码兜底：名称含预售/工期关键字，强制同化为预售"

            # 3. 如果同化后，依然是混合（比如真的是一边现货一边预售），才允许拆单
            # 但为了防止同一单里的关联配件被拆出去，如果你的商品里带有"娃"、"体"、"配件"等，也可以在此处强制同化。
            # 目前先用关键字强转。

        # 重新计算是否真的是混合订单
        final_presale_count = sum(1 for v in display_verdicts if v["is_presale"])
        final_stock_count = len(display_verdicts) - final_presale_count
        is_mixed = final_presale_count > 0 and final_stock_count > 0

        if result.get("summary"):
            summary = result["summary"]
        elif is_mixed:
            summary = f"订单 {order_no} 同时包含预售与现货，建议拆单。"
        elif final_presale_count:
            summary = f"订单 {order_no} 全部为预售，按配置拦截。"
        else:
            summary = f"订单 {order_no} 全部为现货，可直接合并发货。"

        split[order_no] = {
            "is_mixed": is_mixed,
            "summary": summary,
            "line_verdicts": display_verdicts,
        }

    # ---------------- 6. 统计与状态推进 ----------------
    address_order_nos = {order_no for order_no, _ in invalid_address}
    message_nonpass_orders = {
        order_no
        for order_no, result in message_results.items()
        if result["action"] != "pass"
    }
    b_orders = address_order_nos | message_nonpass_orders
    c_order_nos = set(split.keys())
    mixed_count = sum(1 for item in split.values() if item["is_mixed"])
    a_count = len(order_nos) - len(b_orders | c_order_nos)
    elapsed = round(time.perf_counter() - started, 2)

    with SessionLocal() as db:
        task = _get_task(db, task_id)

        # 所有 AI 批次均成功完成后，才统一写入 B 类未发货记录（避免失败批次留下半成品）
        db.execute(
            delete(UndeliveredOrder).where(
                UndeliveredOrder.import_batch_id == batch_id
            )
        )

        address_hits = 0
        for (order_no, line_index), result in address_results.items():
            if result["valid"]:
                continue
            line = groups[order_no][line_index]
            reason = result["reason"]
            if result.get("suggestion"):
                reason = f"{reason}；建议：{result['suggestion']}"
            db.add(
                _new_undelivered(
                    line,
                    batch_id,
                    UndeliveredType.ADDRESS.value,
                    reason,
                    result.get("confidence"),
                    {
                        "agent": "address_batch",
                        "issue_types": result.get("issue_types", []),
                        "severity": result.get("severity"),
                        "suggestion": result.get("suggestion", ""),
                        "corrected_address": result.get("corrected_address"),
                        "corrected_phone": result.get("corrected_phone"),
                    },
                )
            )
            address_hits += 1

        message_hits = 0
        for order_no, result in message_results.items():
            if result["action"] == "pass":
                continue
            undelivered_type = (
                result.get("undelivered_type")
                or (
                    UndeliveredType.MESSAGE.value
                    if result["action"] == "block"
                    else UndeliveredType.DOUBT.value
                )
            )
            db.add(
                _new_undelivered(
                    groups[order_no][0],
                    batch_id,
                    undelivered_type,
                    result["reason"],
                    result.get("confidence"),
                    {
                        "agent": "message_batch",
                        "action": result["action"],
                        "suggestion": result.get("suggestion", ""),
                        "thought": result.get("thought", ""),
                        "basis": result.get("basis", {}),
                        "low_confidence": result.get("low_confidence", False),
                    },
                )
            )
            message_hits += 1

        _log(
            db,
            task_id,
            batch_id,
            "校验",
            LogLevel.INFO.value,
            (
                f"漏斗分诊完成：A类 {a_count} 单，B类 {len(b_orders)} 单，"
                f"C类 {len(c_order_nos)} 单（混合 {mixed_count} 单）；"
                f"地址命中 {address_hits} 行，留言命中 {message_hits} 单；"
                f"直接从商品库判定：{deterministic_orders}单；"
                f"进入 AI 名称兜底判定：{len(ai_orders)}单（未知行 {ai_lines}）；"
                f"批量调用 triage={triage_calls}, address={address_calls}, "
                f"message={message_calls}, presale={presale_calls}；耗时 {elapsed}s"
            ),
        )
        _set_status(db, task, TaskStatus.AWAITING_SPLIT_CONFIRM.value)
        db.commit()

    _write_progress(
        task_id,
        batch_id,
        (
            f"分诊完成：A类 {a_count} 单 / B类 {len(b_orders)} 单 / "
            f"C类 {len(c_order_nos)} 单（混合 {mixed_count} 单），耗时 {elapsed}s"
        ),
    )

    logger.info(
        "任务 %s 分诊完成：A=%d B=%d C=%d（混合 %d），批量调用 %d 次，耗时 %.2fs",
        task_id,
        a_count,
        len(b_orders),
        len(c_order_nos),
        mixed_count,
        triage_calls + address_calls + message_calls + presale_calls,
        elapsed,
    )
    return {
        "batch_id": batch_id,
        "split": split,
        "status": TaskStatus.AWAITING_SPLIT_CONFIRM.value,
    }


def _normalize_decision(
    decision: dict[str, Any] | None, split: dict[str, Any]
) -> dict[str, Any]:
    """校验并归一化商户确认结果。"""
    if not decision or decision.get("mode", "default") == "default":
        return {"mode": "default", "line_flags": {}}

    if decision.get("mode") != "confirm":
        raise PipelineError(f"未知的确认模式：{decision.get('mode')!r}")

    raw_flags = decision.get("line_flags") or {}
    if not isinstance(raw_flags, dict):
        raise PipelineError("line_flags 必须是对象：{订单号: {行号: 是否预售}}")

    # 行号统一用字符串键，保证 checkpoint 的 JSON 序列化稳定
    normalized: dict[str, dict[str, bool]] = {}
    for order_no, flags in raw_flags.items():
        if order_no not in split:
            raise PipelineError(f"确认结果中的订单 {order_no} 不属于本次拆单范围")
        allowed = {item["line_index"] for item in split[order_no]["line_verdicts"]}
        normalized[order_no] = {}
        for index_text, is_presale in flags.items():
            try:
                index = int(index_text)
            except (TypeError, ValueError) as exc:
                raise PipelineError(f"非法行号：{index_text!r}") from exc
            if index not in allowed:
                raise PipelineError(f"订单 {order_no} 没有行号 {index}")
            normalized[order_no][str(index)] = bool(is_presale)
    return {"mode": "confirm", "line_flags": normalized}

# =============================================================================
# 【图节点 3 · 待拆单确认】node_await_split_confirm
# 用途：若 split 里存在 is_mixed=True 的混合订单，则暂停流程等商户确认拆单策略；
#       没有混合订单则自动跳过，直接进“生成中”。
# 输入：state.split；输出：{status, decision}。
# 幂等：当前状态序号 >=3（已过确认）直接跳过。
# 关键规则：
# - 无混合：写日志“无预售+现货混合订单，自动跳过确认”，状态推进生成中，返回默认决策；
# - 有混合：写进度“已暂停…等待商户确认”，调用 interrupt(payload) 挂起（worker 结束本次消费），
#   商户确认后 resume，_normalize_decision 校验订单号/行号合法性，状态推进生成中。
# _normalize_decision：校验 mode 只能是 default/confirm；confirm 时校验订单号属于 split、
#   行号合法，统一转成字符串键便于 checkpoint 序列化。
# =============================================================================
def node_await_split_confirm(state: PipelineState) -> dict[str, Any]:
    task_id = int(state["task_id"])
    split = state.get("split") or {}
    mixed = {order_no: item for order_no, item in split.items() if item["is_mixed"]}

    with SessionLocal() as db:
        task = _get_task(db, task_id)
        if _SKIP_IF_AT_OR_AFTER.get(task.status, -1) >= 3:
            logger.info("任务 %s 已过待拆单确认，跳过", task_id)
            return {"status": task.status, "decision": state.get("decision", {"mode": "default"})}

        if not mixed:
            _log(db, task_id, task.import_batch_id, "待拆单确认", LogLevel.INFO.value,
                 "无预售+现货混合订单，自动跳过确认")
            _set_status(db, task, TaskStatus.GENERATING.value)
            db.commit()
            _write_progress(
                task_id,
                task.import_batch_id,
                "无预售+现货混合订单，已自动跳过确认，进入生成阶段",
            )
            return {"status": TaskStatus.GENERATING.value, "decision": {"mode": "default", "line_flags": {}}}

        _set_status(db, task, TaskStatus.AWAITING_SPLIT_CONFIRM.value)
        db.commit()

    _write_progress(
        task_id,
        task.import_batch_id,
        f"已暂停：{len(mixed)} 单预售+现货混合，等待商户确认拆单策略",
    )

    payload = {
        "type": "split_confirm",
        "task_id": task_id,
        "message": f"本次有 {len(mixed)} 单预售+现货混合，请确认拆单策略",
        "orders": [
            {
                "order_no": order_no,
                "summary": item["summary"],
                "lines": item["line_verdicts"],
            }
            for order_no, item in mixed.items()
        ],
    }
    logger.info("任务 %s 进入待拆单确认，等待 resume 消息", task_id)
    decision = interrupt(payload)  # 恢复后从此处返回商户确认结果

    normalized = _normalize_decision(decision, split)
    with SessionLocal() as db:
        task = _get_task(db, task_id)
        _set_status(db, task, TaskStatus.GENERATING.value)
        _log(db, task_id, task.import_batch_id, "待拆单确认", LogLevel.INFO.value,
             f"商户已确认拆单策略：{decision}")
        db.commit()

    _write_progress(
        task_id,
        task.import_batch_id,
        "已收到商户确认，正在计算拆单与合并结果…",
    )
    return {"status": TaskStatus.GENERATING.value, "decision": normalized}


# =============================================================================
# 【生成阶段辅助】
# _effective_presale：取某订单某行最终是否预售——优先用商户确认的 line_flags，
#   没有则回退 split 里模型/商品库判定结果。
# _build_script_items：拼话术生成所需商品行（含 is_presale / 预计完工月份 / 到货时间 / 是否已发出）。
# =============================================================================
def _effective_presale(
    decision: dict[str, Any] | None,
    split: dict[str, Any],
    order_no: str,
    line_index: int,
) -> bool:
    flags = ((decision or {}).get("line_flags") or {}).get(order_no, {})
    if str(line_index) in flags:
        return bool(flags[str(line_index)])
    if line_index in flags:  # 兼容未经归一化的调用
        return bool(flags[line_index])
    verdicts = split.get(order_no, {}).get("line_verdicts", [])
    return any(v["line_index"] == line_index and v["is_presale"] for v in verdicts)


def _build_script_items(
    order_lines: list[dict[str, Any]],
    processed_raw_ids: set[int],
    decision: dict[str, Any] | None,
    split: dict[str, Any],
    order_no: str,
) -> list[dict[str, Any]]:
    items = []
    for index, line in enumerate(order_lines):
        items.append(
            {
                "product_name": line["product_name"],
                "product_model": line["product_model"],
                "quantity": line["quantity"],
                "is_presale": _effective_presale(decision, split, order_no, index),
                "expected_finish_month": line["expected_finish_month"],
                "arrival_time": line.get("arrival_time") or "",
                "shipped": line["raw_order_id"] in processed_raw_ids,
            }
        )
    return items

# =============================================================================
# 【图节点 4 · 生成中】node_generating
# 用途：计算每行最终归属（处理后 / 未发货）→ 批量生成话术 → 事务内写导出记录、未发货记录、
#       处理后订单全量重建。
# 输入：state.split / state.decision；输出：{batch_id, status=生成中}。
# 幂等：任务已完成直接跳过；写库前先删旧拆单记录与旧处理后订单再重建。
# 关键规则：
# - 地址拦截行、留言拦截订单行跳过；
# - 预售行（含强制同化后的整单预售）进 excluded_presale，不写处理后订单；
# - 🌟 若订单 is_mixed=False 但有预售行（被同化成全预售），整单拦截；
# - 预售行补“拆单”未发货记录（区分真混合拆单 / 整单预售两种原因）；
# - 话术：已有话术跳过，其余 + 拆单行一起批量调 generate_reply_scripts_batch，失败用模板兜底；
# - 事务内：先创建/获取导出记录（AI 全成功后才创建），回填话术与 export_id；
#   处理后退货按订单分组，商品名称为空的行跳过，整单全空记 ERROR 并跳过；
#   存疑订单在 product_lines 打 flags=["存疑"]。
# =============================================================================
def node_generating(state: PipelineState) -> dict[str, Any]:
    task_id = int(state["task_id"])
    with SessionLocal() as db:
        task = _get_task(db, task_id)
        batch_id = task.import_batch_id
        if task.status == TaskStatus.COMPLETED.value:
            logger.info("任务 %s 已完成，跳过生成", task_id)
            return {"batch_id": batch_id, "status": task.status}
        _set_status(db, task, TaskStatus.GENERATING.value)
        db.commit()

    _write_progress(
        task_id,
        batch_id,
        "正在计算处理结果（拆单、合并、未发货归类）…",
    )

    lines = _load_batch(batch_id)
    groups = _group_by_order(lines)
    index_map = _line_index_map(groups)
    split = state.get("split") or {}
    decision = state.get("decision") or {"mode": "default", "line_flags": {}}

    with SessionLocal() as db:
        existing = db.scalars(
            select(UndeliveredOrder).where(UndeliveredOrder.import_batch_id == batch_id)
        ).all()
        address_blocked_raw = {
            row.raw_order_id
            for row in existing
            if row.undelivered_type == UndeliveredType.ADDRESS.value
        }
        message_blocked_orders = {
            row.order_no
            for row in existing
            if row.undelivered_type == UndeliveredType.MESSAGE.value
        }
        doubt_orders = {
            row.order_no
            for row in existing
            if row.undelivered_type == UndeliveredType.DOUBT.value
        }
        existing_split_raw = {
            row.raw_order_id
            for row in existing
            if row.undelivered_type == UndeliveredType.SPLIT.value
        }

    # ---- 计算每一行的最终归属：处理后 / 未发货 ----
    processed_raw_ids: set[int] = set()
    excluded_presale: dict[str, list[int]] = defaultdict(list)
    for line in lines:
        raw_id = line["raw_order_id"]
        order_no, line_index = line_map = index_map[raw_id]
        if raw_id in address_blocked_raw or order_no in message_blocked_orders:
            continue
        
        # ==========================================
        # 🌟 核心修改点：如果该订单被判定为整体预售（哪怕是因为同化），整单拦截！
        # ==========================================
        is_line_presale = _effective_presale(decision, split, order_no, line_index)
        
        # 检查当前订单是否在 split 里被标记成了“全预售”（is_mixed 为 False，且有预售行）
        order_split = split.get(order_no, {})
        is_order_pure_presale = False
        if order_split and not order_split.get("is_mixed"):
            # 如果订单不是混合，但里面有预售行，说明整单都被同化为预售了
            if any(v.get("is_presale") for v in order_split.get("line_verdicts", [])):
                is_order_pure_presale = True

        if is_line_presale or is_order_pure_presale:
            excluded_presale[order_no].append(line_index)
            continue
            
        processed_raw_ids.add(raw_id)

    # ---- 为预售行补充“拆单”未发货记录（已因地址/留言被拦截的行不重复添加） ----
    split_rows: list[dict[str, Any]] = []
    for order_no, presale_indexes in excluded_presale.items():
        for line_index in presale_indexes:
            line = groups[order_no][line_index]
            if line["raw_order_id"] in existing_split_raw:
                continue
            # 检查这个订单到底是不是真的“混合”拆单
            order_is_mixed = split.get(order_no, {}).get("is_mixed", True)
            
            if order_is_mixed:
                reason = (
                    f"同订单号 {order_no} 同时包含预售与现货，按默认策略拆单："
                    f"预售行【{line['product_name']}】待完工后单独发货"
                )
            else:
                # 如果整单都是预售（被同化或者真的全是预售）
                reason = (
                    f"订单 {order_no} 整单均为预售商品（或包含预售关联配件），待完工后统一发货："
                    f"商品【{line['product_name']}】"
                )
            split_rows.append(
                {
                    "line": line,
                    "reason": reason,
                    "confidence": None,
                    "basis": {
                        "agent": "presale",
                        "order_no": order_no,
                        "line_index": line_index,
                        "summary": split.get(order_no, {}).get("summary", ""),
                    },
                }
            )

    # ---- 第四步：批量生成话术（默认 10 条/次，禁止逐条调用） ----
    with SessionLocal() as db:
        rows_for_script = db.scalars(
            select(UndeliveredOrder).where(
                UndeliveredOrder.import_batch_id == batch_id
            )
        ).all()
        script_targets = [
            {
                "row_id": row.undelivered_id,
                "type": row.undelivered_type,
                "reason": row.undelivered_reason or "",
                "order_no": row.order_no,
                "buyer_message": row.buyer_message,
                "has_script": bool(row.reply_script),
            }
            for row in rows_for_script
        ]

    script_cases: list[dict[str, Any]] = []
    script_case_meta: list[tuple[str, int]] = []

    for target in script_targets:
        if target["has_script"]:
            continue
        order_lines = groups[target["order_no"]]
        items = _build_script_items(
            order_lines,
            processed_raw_ids,
            decision,
            split,
            target["order_no"],
        )
        case_index = len(script_cases)
        script_cases.append(
            {
                "index": case_index,
                "undelivered_type": target["type"],
                "reason": target["reason"],
                "items": items,
                "buyer_message": target["buyer_message"],
            }
        )
        script_case_meta.append(("row", target["row_id"]))

    for split_index, item in enumerate(split_rows):
        order_no = item["line"]["order_no"]
        items = _build_script_items(
            groups[order_no], processed_raw_ids, decision, split, order_no
        )
        case_index = len(script_cases)
        script_cases.append(
            {
                "index": case_index,
                "undelivered_type": UndeliveredType.SPLIT.value,
                "reason": item["reason"],
                "items": items,
                "buyer_message": item["line"]["buyer_message"],
            }
        )
        script_case_meta.append(("split", split_index))

    script_chunks = list(_chunks(script_cases, settings.SCRIPT_BATCH_SIZE))
    script_calls = len(script_chunks)
    if script_chunks:
        _write_progress(
            task_id,
            batch_id,
            f"正在生成买家说明话术（共 {len(script_cases)} 条，{script_calls} 批并发处理）",
        )

    generated_scripts: dict[int, str] = {}
    script_results: dict[int, dict[str, Any]] = {}
    for chunk, result, error in _run_batches_parallel(
        script_chunks,
        generate_reply_scripts_batch,
        task_id=task_id,
        batch_id=batch_id,
        label="正在生成买家说明话术",
        total=len(script_cases),
        unit="条",
    ):
        if error is not None or result is None:
            logger.warning(
                "话术批量生成失败（%d 条），使用兜底模板：%s", len(chunk), error
            )
        else:
            script_results.update(result)

    for case in script_cases:
        result = script_results.get(case["index"]) or {}
        script = str(result.get("reply_script") or "").strip()
        if not script:
            script = fallback_reply_script(case)
        kind, ref = script_case_meta[case["index"]]
        if kind == "row":
            generated_scripts[ref] = script
        else:
            split_rows[ref]["reply_script"] = script

    logger.info(
        "任务 %s 话术批量生成：%d 条，批量调用 %d 次",
        task_id,
        len(script_cases),
        script_calls,
    )

    _write_progress(
        task_id,
        batch_id,
        "AI 处理完成，正在写入处理后订单与未发货数据…",
    )

    # ---- 事务内写库：拆单行、话术回填、处理后表全量重建 ----
    with SessionLocal() as db:
        task = _get_task(db, task_id)
        # 所有 AI 处理成功后才创建/获取导出记录，失败批次不会留下空导出记录
        export = _get_or_create_export(db, task)
        export_id = export.export_id
        db.execute(
            delete(UndeliveredOrder).where(
                UndeliveredOrder.import_batch_id == batch_id,
                UndeliveredOrder.undelivered_type == UndeliveredType.SPLIT.value,
            )
        )
        for item in split_rows:
            record = _new_undelivered(
                item["line"],
                batch_id,
                UndeliveredType.SPLIT.value,
                item["reason"],
                item.get("confidence"),
                item.get("basis"),
            )
            record.reply_script = item.get("reply_script")
            record.export_id = export_id
            db.add(record)

        for row in db.scalars(
            select(UndeliveredOrder).where(UndeliveredOrder.import_batch_id == batch_id)
        ).all():
            if row.reply_script is None and row.undelivered_id in generated_scripts:
                row.reply_script = generated_scripts[row.undelivered_id]
            if row.export_id is None:
                row.export_id = export_id

        db.execute(delete(ProcessedOrder).where(ProcessedOrder.export_id == export_id))

        doubt_ids_by_order: dict[str, list[int]] = defaultdict(list)
        for row in db.scalars(
            select(UndeliveredOrder).where(
                UndeliveredOrder.import_batch_id == batch_id,
                UndeliveredOrder.undelivered_type == UndeliveredType.DOUBT.value,
            )
        ).all():
            doubt_ids_by_order[row.order_no].append(row.undelivered_id)

        processed_rows = []
        for order_no, order_lines in groups.items():
            included = [ln for ln in order_lines if ln["raw_order_id"] in processed_raw_ids]
            if not included:
                continue

            first_line = included[0]
            logger.info(
                "node_generating 拼装商品：order_no=%s included=%d first_keys=%s first_product_name=%r",
                order_no,
                len(included),
                list(first_line.keys()),
                first_line.get("product_name"),
            )

            # 逐行过滤：product_name 为空的行由 format_product_line 记 WARN 并跳过
            valid_lines = [
                ln for ln in included if format_product_line(ln)
            ]
            products = format_products(valid_lines)
            if not products:
                message = (
                    f"订单 {order_no} 的所有商品行 product_name 为空或无效，"
                    f"跳过写入处理后订单（raw_order_id="
                    f"{[ln.get('raw_order_id') for ln in included]}）"
                )
                logger.error("任务 %s：%s", task_id, message)
                _log(
                    db, task_id, batch_id, "生成",
                    LogLevel.ERROR.value, message,
                )
                continue

            flags = ["存疑"] if order_no in doubt_orders else []
            product_lines = [
                build_line_dict(
                    raw_order_id=ln["raw_order_id"],
                    product_name=ln["product_name"],
                    product_model=ln["product_model"],
                    quantity=ln["quantity"],
                    product_id=ln["product_id"],
                    sku_id=ln["sku_id"],
                    flags=flags,
                    undelivered_ids=doubt_ids_by_order.get(order_no, []),
                )
                for ln in valid_lines
            ]
            first = valid_lines[0]
            processed_rows.append(
                ProcessedOrder(
                    export_id=export_id,
                    order_no=order_no,
                    products=products,
                    recipient_name=first["recipient_name"],
                    recipient_phone=first["recipient_phone"],
                    recipient_address=first["recipient_address"],
                    seller_note=next(
                        (ln["seller_note"] for ln in included if ln["seller_note"]), None
                    ),
                    product_lines=product_lines,
                )
            )
        db.add_all(processed_rows)

        _log(
            db, task_id, batch_id, "生成", LogLevel.INFO.value,
            f"生成完成：处理后 {len(processed_rows)} 单，未发货 {len(split_rows)} 行拆单记录",
        )
        db.commit()

    _write_progress(
        task_id,
        batch_id,
        f"生成完成：处理后 {len(processed_rows)} 单，正在回填导出记录…",
    )
    logger.info("任务 %s 生成完成：处理后 %d 单", task_id, len(processed_rows))
    return {"batch_id": batch_id, "status": TaskStatus.GENERATING.value}


# =============================================================================
# 【图节点 5 · 完成】node_completing
# 用途：回填导出记录快照数（处理后单数、未发货单数按订单号去重且状态=未处理）、
#       回填处理后/未发货数据表逻辑引用 ID；状态置“完成”。
# 输入：state.task_id；输出：{status=完成}。
# 幂等：已完成直接跳过。
# 注意：未发货单数是 distinct order_no 且 undelivered_status=PENDING，不是行数。
# =============================================================================
def node_completing(state: PipelineState) -> dict[str, Any]:
    task_id = int(state["task_id"])
    with SessionLocal() as db:
        task = _get_task(db, task_id)
        if task.status == TaskStatus.COMPLETED.value:
            logger.info("任务 %s 已完成，跳过回填", task_id)
            return {"status": task.status}

        batch_id = task.import_batch_id
        export = db.scalars(
            select(ExportRecord)
            .where(ExportRecord.import_batch_id == batch_id)
            .order_by(ExportRecord.export_id.desc())
            .limit(1)
        ).first()
        if export is None:
            raise PipelineError("完成阶段找不到导出记录（生成中应先创建）")

        processed_count = int(
            db.scalar(
                select(func.count(ProcessedOrder.processed_id)).where(
                    ProcessedOrder.export_id == export.export_id
                )
            ) or 0
        )
        undelivered_count = int(
            db.scalar(
                select(func.count(func.distinct(UndeliveredOrder.order_no))).where(
                    UndeliveredOrder.import_batch_id == batch_id,
                    UndeliveredOrder.undelivered_status == OrderStatus.PENDING.value,
                )
            ) or 0
        )
        min_processed_id = db.scalar(
            select(func.min(ProcessedOrder.processed_id)).where(
                ProcessedOrder.export_id == export.export_id
            )
        )
        min_undelivered_id = db.scalar(
            select(func.min(UndeliveredOrder.undelivered_id)).where(
                UndeliveredOrder.import_batch_id == batch_id
            )
        )

        export.exported_order_count = processed_count
        export.undelivered_order_count = undelivered_count
        export.processed_table_id = min_processed_id
        export.undelivered_table_id = min_undelivered_id

        _log(
            db, task_id, batch_id, "完成", LogLevel.INFO.value,
            f"任务完成：导出记录 {export.export_id}，处理后 {processed_count} 单，"
            f"未发货 {undelivered_count} 单",
        )
        _set_status(db, task, TaskStatus.COMPLETED.value)
        db.commit()

    _write_progress(
        task_id,
        batch_id,
        f"处理完成：处理后 {processed_count} 单，未发货 {undelivered_count} 单",
    )
    logger.info("任务 %s 完成", task_id)
    return {"status": TaskStatus.COMPLETED.value}


# =============================================================================
# 【图构建】build_graph
# 固定线性流程：START → importing → triage_validate → await_split_confirm →
#               generating → completing → END
# checkpointer 由 worker 传入 SqliteSaver（断点续传），测试可传 MemorySaver/None。
# =============================================================================
def build_graph(checkpointer=None):
    """编译状态图；worker 传入 SqliteSaver，测试可传 MemorySaver/None。"""
    builder = StateGraph(PipelineState)
    builder.add_node("importing", node_importing)
    builder.add_node("triage_validate", node_triage_validate)
    builder.add_node("await_split_confirm", node_await_split_confirm)
    builder.add_node("generating", node_generating)
    builder.add_node("completing", node_completing)

    builder.add_edge(START, "importing")
    builder.add_edge("importing", "triage_validate")
    builder.add_edge("triage_validate", "await_split_confirm")
    builder.add_edge("await_split_confirm", "generating")
    builder.add_edge("generating", "completing")
    builder.add_edge("completing", END)

    return builder.compile(checkpointer=checkpointer)
