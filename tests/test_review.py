"""阶段五联调脚本：复核纳入 + 同订单号合并 + Excel 导出 + 统计。

运行（在项目根目录）：
    python -m tests.test_review

脚本自带测试数据（无需跑 Worker / 调用大模型），会：
1. 清理上次遗留的 WD-REVIEW-* 数据；
2. 造 1 个已完成导出记录 + 2 单处理后数据 + 5 行未发货数据；
3. 通过 FastAPI TestClient 调用真实接口：
   - 纳入一单（同订单号合并）
   - 同订单号二次纳入（继续合并）
   - 重复纳入已纳入行（跳过）
   - 纳入另一单（新建）
   - 纳入标红地址（应 400）
   - 导出处理后 / 未发货 / 双 Sheet 三个 Excel
   - 查询统计
4. 打印每一步结果与最终数据，Excel 保存到 exports/ 目录。
"""

from __future__ import annotations

import io
import json
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote

from fastapi.testclient import TestClient
from openpyxl import load_workbook
from sqlalchemy import delete, select

from app.core.db import SessionLocal
from app.main import app
from app.models import (
    ExportRecord,
    MisjudgeSample,
    OperationLog,
    ProcessTask,
    ProcessedOrder,
    RawOrder,
    UndeliveredOrder,
)

TEST_ORDER_NOS = ["WD-REVIEW-001", "WD-REVIEW-002", "WD-REVIEW-003", "WD-REVIEW-004"]
EXPORT_DIR = Path("exports")
PASSED = 0


def check(condition: bool, message: str) -> None:
    global PASSED
    if not condition:
        raise AssertionError(message)
    PASSED += 1
    print(f"  ✅ {message}")


def cleanup_previous() -> None:
    with SessionLocal() as db:
        batch_ids = db.scalars(
            select(RawOrder.import_batch_id)
            .where(RawOrder.order_no.in_(TEST_ORDER_NOS))
            .distinct()
        ).all()
        undelivered_ids = db.scalars(
            select(UndeliveredOrder.undelivered_id).where(
                UndeliveredOrder.order_no.in_(TEST_ORDER_NOS)
            )
        ).all()
        if undelivered_ids:
            db.execute(
                delete(MisjudgeSample).where(
                    MisjudgeSample.undelivered_id.in_(undelivered_ids)
                )
            )
        db.execute(
            delete(UndeliveredOrder).where(UndeliveredOrder.order_no.in_(TEST_ORDER_NOS))
        )
        db.execute(
            delete(ProcessedOrder).where(ProcessedOrder.order_no.in_(TEST_ORDER_NOS))
        )
        # 先删除引用任务/批次的子表，最后删任务本身（外键 RESTRICT）
        db.execute(delete(RawOrder).where(RawOrder.order_no.in_(TEST_ORDER_NOS)))
        if batch_ids:
            db.execute(
                delete(ExportRecord).where(ExportRecord.import_batch_id.in_(batch_ids))
            )
            task_ids = db.scalars(
                select(ProcessTask.task_id).where(
                    ProcessTask.import_batch_id.in_(batch_ids)
                )
            ).all()
            db.execute(
                delete(OperationLog).where(OperationLog.task_id.in_(task_ids or [-1]))
            )
            db.execute(delete(ProcessTask).where(ProcessTask.task_id.in_(task_ids or [-1])))
        db.commit()


def _raw(export: ExportRecord, **kwargs) -> RawOrder:
    defaults = {
        "import_batch_id": export.import_batch_id,
        "imported_at": datetime.now(),
        "order_status": "待发货",
        "refund_status": "无退款",
        "paid_at": datetime.now(),
        "shipping_method": "中通",
        "quantity": 1,
        "recipient_name": "测试用户",
        "recipient_phone": "13800000001",
        "recipient_address": "浙江省杭州市西湖区文三路1号",
    }
    defaults.update(kwargs)
    return RawOrder(**defaults)


def _line(raw: RawOrder, flags: list[str] | None = None) -> dict:
    return {
        "raw_order_id": raw.raw_order_id,
        "product_name": raw.product_name,
        "product_model": raw.product_model,
        "quantity": raw.quantity,
        "product_id": raw.product_id,
        "sku_id": raw.sku_id,
        "flags": flags or [],
        "undelivered_ids": [],
    }


def seed_review_data() -> dict:
    """创建确定性的测试数据，返回各主键。"""
    with SessionLocal() as db:
        next_id = int(db.scalar(select(ProcessTask.task_id).order_by(ProcessTask.task_id.desc()).limit(1)) or 0) + 1
        task = ProcessTask(
            task_id=next_id,
            import_batch_id=next_id,
            status="完成",
            created_at=datetime.now(),
            updated_at=datetime.now(),
        )
        db.add(task)
        db.flush()  # 先落任务，满足 export_record 的外键
        export = ExportRecord(
            import_batch_id=next_id,
            exported_at=datetime.now(),
            exported_order_count=0,
            undelivered_order_count=0,
            operator="测试商户",
        )
        db.add(export)
        db.flush()

        r1 = _raw(export, order_no="WD-REVIEW-001", product_id="P-R1", sku_id="SKU-R1",
                  product_name="现货甲", product_model="默认", quantity=1)
        r2 = _raw(export, order_no="WD-REVIEW-001", product_id="P-R2", sku_id="SKU-R2",
                  product_name="预售乙", product_model="20cm", quantity=2)
        r3 = _raw(export, order_no="WD-REVIEW-001", product_id="P-R3", sku_id="SKU-R3",
                  product_name="预售丙", product_model="30cm", quantity=3)
        r4 = _raw(export, order_no="WD-REVIEW-002", product_id="P-R4", sku_id="SKU-R4",
                  product_name="预售丁", product_model="15cm", quantity=1,
                  recipient_name="李四", recipient_phone="13800000002",
                  recipient_address="上海市浦东新区世纪大道2号",
                  buyer_message="不能发中通")
        r5 = _raw(export, order_no="WD-REVIEW-003", product_id="P-R5", sku_id="SKU-R5",
                  product_name="地址待核商品", product_model="默认", quantity=1,
                  recipient_name="王五", recipient_phone="13800000003",
                  recipient_address="杭州市文三路3号")
        r6 = _raw(export, order_no="WD-REVIEW-004", product_id="P-R6", sku_id="SKU-R6",
                  product_name="地址错误商品", product_model="默认", quantity=1,
                  recipient_name="赵六", recipient_phone="13800000004",
                  recipient_address="某某路")
        db.add_all([r1, r2, r3, r4, r5, r6])
        db.flush()

        # 已存在的处理后订单（订单001，含一条现货行）
        processed = ProcessedOrder(
            export_id=export.export_id,
            order_no="WD-REVIEW-001",
            products="现货甲*1",
            recipient_name=r1.recipient_name,
            recipient_phone=r1.recipient_phone,
            recipient_address=r1.recipient_address,
            product_lines=[_line(r1)],
        )
        db.add(processed)

        undelivered = [
            UndeliveredOrder(
                export_id=export.export_id, raw_order_id=r2.raw_order_id,
                import_batch_id=next_id, order_no=r2.order_no, product_id=r2.product_id,
                sku_id=r2.sku_id, product_name=r2.product_name,
                product_model=r2.product_model, quantity=r2.quantity,
                recipient_name=r2.recipient_name, recipient_phone=r2.recipient_phone,
                recipient_address=r2.recipient_address,
                undelivered_type="拆单", undelivered_reason="预售行按默认策略拆单",
                confidence=0.9, decision_basis={"agent": "presale", "line_index": 1},
                undelivered_status="未处理",
            ),
            UndeliveredOrder(
                export_id=export.export_id, raw_order_id=r3.raw_order_id,
                import_batch_id=next_id, order_no=r3.order_no, product_id=r3.product_id,
                sku_id=r3.sku_id, product_name=r3.product_name,
                product_model=r3.product_model, quantity=r3.quantity,
                recipient_name=r3.recipient_name, recipient_phone=r3.recipient_phone,
                recipient_address=r3.recipient_address,
                undelivered_type="拆单", undelivered_reason="预售行按默认策略拆单",
                confidence=0.6, decision_basis={"agent": "presale", "line_index": 2},
                undelivered_status="未处理",
            ),
            UndeliveredOrder(
                export_id=export.export_id, raw_order_id=r4.raw_order_id,
                import_batch_id=next_id, order_no=r4.order_no, product_id=r4.product_id,
                sku_id=r4.sku_id, product_name=r4.product_name,
                product_model=r4.product_model, quantity=r4.quantity,
                recipient_name=r4.recipient_name, recipient_phone=r4.recipient_phone,
                recipient_address=r4.recipient_address,
                buyer_message=r4.buyer_message,
                undelivered_type="留言", undelivered_reason="留言指定不能发中通",
                confidence=0.8, decision_basis={"agent": "message"},
                undelivered_status="未处理",
            ),
            UndeliveredOrder(
                export_id=export.export_id, raw_order_id=r5.raw_order_id,
                import_batch_id=next_id, order_no=r5.order_no, product_id=r5.product_id,
                sku_id=r5.sku_id, product_name=r5.product_name,
                product_model=r5.product_model, quantity=r5.quantity,
                recipient_name=r5.recipient_name, recipient_phone=r5.recipient_phone,
                recipient_address=r5.recipient_address,
                undelivered_type="地址", undelivered_reason="地址缺少区县",
                confidence=0.95,
                decision_basis={"agent": "address", "severity": "warning"},
                undelivered_status="未处理",
            ),
            UndeliveredOrder(
                export_id=export.export_id, raw_order_id=r6.raw_order_id,
                import_batch_id=next_id, order_no=r6.order_no, product_id=r6.product_id,
                sku_id=r6.sku_id, product_name=r6.product_name,
                product_model=r6.product_model, quantity=r6.quantity,
                recipient_name=r6.recipient_name, recipient_phone=r6.recipient_phone,
                recipient_address=r6.recipient_address,
                undelivered_type="地址", undelivered_reason="地址明显错误",
                confidence=0.99,
                decision_basis={"agent": "address", "severity": "critical"},
                undelivered_status="未处理",
            ),
        ]
        db.add_all(undelivered)
        db.commit()

        return {
            "task_id": next_id,
            "export_id": export.export_id,
            "u1": undelivered[0].undelivered_id,
            "u2": undelivered[1].undelivered_id,
            "u3": undelivered[2].undelivered_id,
            "u4": undelivered[3].undelivered_id,
            "u5": undelivered[4].undelivered_id,
            "r1": r1.raw_order_id,
            "r2": r2.raw_order_id,
            "r3": r3.raw_order_id,
            "r4": r4.raw_order_id,
        }


def get_processed(export_id: int) -> list[ProcessedOrder]:
    with SessionLocal() as db:
        return list(
            db.scalars(
                select(ProcessedOrder)
                .where(ProcessedOrder.export_id == export_id)
                .order_by(ProcessedOrder.processed_id)
            ).all()
        )


def download_and_check(client: TestClient, export_id: int, scope: str,
                       expected_sheets: list[str], expected_rows: int) -> str:
    response = client.get(f"/api/exports/{export_id}/download", params={"scope": scope})
    check(response.status_code == 200, f"下载 {scope} 返回 200")
    check(response.content[:2] == b"PK", f"{scope} 文件是合法 xlsx（ZIP 头）")

    disposition = response.headers.get("content-disposition", "")
    filename = unquote(disposition.split("''", 1)[-1]) if "''" in disposition else f"{scope}.xlsx"
    path = EXPORT_DIR / filename
    path.write_bytes(response.content)

    workbook = load_workbook(io.BytesIO(response.content))
    check(workbook.sheetnames == expected_sheets,
          f"{scope} Sheet 名称 = {workbook.sheetnames}")
    for sheet_name in expected_sheets:
        rows = workbook[sheet_name].max_row - 1  # 去掉表头
        check(rows == expected_rows, f"{sheet_name} 数据行数 = {rows}")

    print(f"  📄 已保存：{path}（{len(response.content)} bytes）")
    return str(path)


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    EXPORT_DIR.mkdir(parents=True, exist_ok=True)

    print("=" * 78)
    print("准备测试数据（清理旧 WD-REVIEW-* 数据）")
    print("=" * 78)
    cleanup_previous()
    ids = seed_review_data()
    export_id = ids["export_id"]
    print(f"export_id={export_id} task_id={ids['task_id']} 未发货行={ids['u1']},{ids['u2']},{ids['u3']},{ids['u4']},{ids['u5']}")

    with TestClient(app) as client:
        print("\n" + "=" * 78)
        print("1) 纳入一单（与既有订单合并）")
        print("=" * 78)
        response = client.post(
            f"/api/exports/{export_id}/review/include",
            json={"undelivered_ids": [ids["u1"]]},
        )
        check(response.status_code == 200, "纳入接口返回 200")
        result = response.json()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        check(result["included"] == 1 and result["merged"] == 1 and result["created"] == 0,
              "included=1, merged=1, created=0")
        processed = get_processed(export_id)
        merged = next(p for p in processed if p.order_no == "WD-REVIEW-001")
        check(merged.products == "现货甲(默认)*1,预售乙(20cm)*2", f"商品字段重拼 = {merged.products}")
        check(len(merged.product_lines) == 2, "商品行明细同步为 2 行")

        print("\n" + "=" * 78)
        print("2) 同订单号二次纳入（继续合并）")
        print("=" * 78)
        response = client.post(
            f"/api/exports/{export_id}/review/include",
            json={"undelivered_ids": [ids["u2"]]},
        )
        result = response.json()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        check(result["included"] == 1 and result["merged"] == 1, "第二次纳入仍为合并")
        with SessionLocal() as db:
            merged = db.scalars(
                select(ProcessedOrder).where(
                    ProcessedOrder.export_id == export_id,
                    ProcessedOrder.order_no == "WD-REVIEW-001",
                )
            ).one()
            check(merged.products == "现货甲(默认)*1,预售乙(20cm)*2,预售丙(30cm)*3",
                  f"二次合并后商品 = {merged.products}")
            check(len(merged.product_lines) == 3, "商品行明细同步为 3 行")

        print("\n" + "=" * 78)
        print("3) 重复纳入已纳入行（跳过，不重复合并）")
        print("=" * 78)
        response = client.post(
            f"/api/exports/{export_id}/review/include",
            json={"undelivered_ids": [ids["u2"]]},
        )
        result = response.json()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        check(result["included"] == 0 and result["skipped"] == [ids["u2"]],
              "重复纳入被跳过")

        print("\n" + "=" * 78)
        print("4) 纳入另一订单（新建处理后行）")
        print("=" * 78)
        response = client.post(
            f"/api/exports/{export_id}/review/include",
            json={"undelivered_ids": [ids["u3"]]},
        )
        result = response.json()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        check(result["included"] == 1 and result["created"] == 1 and result["merged"] == 0,
              "新建处理后订单")

        print("\n" + "=" * 78)
        print("5) 尝试纳入标红地址（应拒绝）")
        print("=" * 78)
        response = client.post(
            f"/api/exports/{export_id}/review/include",
            json={"undelivered_ids": [ids["u5"]]},
        )
        print(f"HTTP {response.status_code}: {response.json()}")
        check(response.status_code == 400, "critical 地址被拒绝（400）")

        print("\n" + "=" * 78)
        print("6) 导出（处理后 / 未发货 / 双 Sheet）")
        print("=" * 78)
        download_and_check(client, export_id, "processed", ["处理后订单"], expected_rows=2)
        download_and_check(client, export_id, "undelivered", ["未发货订单"], expected_rows=2)
        download_and_check(client, export_id, "combined",
                           ["处理后订单", "未发货订单"], expected_rows=2)

        print("\n" + "=" * 78)
        print("7) 导出记录概要")
        print("=" * 78)
        response = client.get(f"/api/exports/{export_id}/summary")
        check(response.status_code == 200, "概要接口返回 200")
        summary = response.json()
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        check(summary["processed_orders"] == 2, "处理后 2 单")
        check(summary["undelivered_orders"] == 2, "未发货 2 单（警告地址 + 标红地址）")

        print("\n" + "=" * 78)
        print("8) 统计")
        print("=" * 78)
        response = client.get("/api/stats", params={"export_id": export_id, "days": 7})
        check(response.status_code == 200, "统计接口返回 200")
        stats = response.json()
        print(json.dumps(stats, ensure_ascii=False, indent=2))
        check(stats["intercepted_total"] == 5, "拦截总数 = 5")
        check(stats["included_total"] == 3, "纳入总数 = 3")
        check(stats["reversal_rate"] == 0.6, "人工撤销率 = 0.6")
        check(stats["low_confidence_total"] == 1, "低置信度 = 1")
        check(stats["low_confidence_rate"] == 0.2, "低置信度占比 = 0.2")
        check(stats["misjudge_trend"][-1]["count"] == 3, "今日误判样本 = 3")

    with SessionLocal() as db:
        sample_count = len(
            db.scalars(
                select(MisjudgeSample.sample_id).where(
                    MisjudgeSample.undelivered_id.in_(
                        [ids["u1"], ids["u2"], ids["u3"]]
                    )
                )
            ).all()
        )
    check(sample_count == 3, "误判样本写入 3 条")

    print("\n" + "-" * 78)
    print(f"结果：{PASSED} 项断言全部通过 ✅")
    print(f"测试数据保留在库中（订单号前缀 WD-REVIEW-），Excel 已输出到 {EXPORT_DIR.resolve()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
