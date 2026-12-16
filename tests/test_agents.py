"""四个 Agent 的独立联调脚本（真实调用 DeepSeek，不依赖 LangGraph / 队列 / 数据库）。

运行（在项目根目录）：
    python -m tests.test_agents

内置 5 条样例：
1. 正常地址
2. 缺区县地址
3. 正常留言
4. 冲突留言（不能发中通）
5. 预售 + 现货混合订单
第 5 条之后会顺带用拆单结果调用第四步话术生成，验证“商品名 + 预计完工月份”落地。
"""

from __future__ import annotations

import json
import sys
import traceback
from typing import Any

from app.agents import (
    correct_address_phone,
    detect_message_conflict,
    detect_presale_split,
    generate_reply_script,
)

FAILURES: list[str] = []


def show(title: str, data: dict[str, Any]) -> None:
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)
    print(json.dumps(data, ensure_ascii=False, indent=2))


def run(title: str, func) -> dict[str, Any] | None:
    print(f"\n>>> 调用：{title}")
    try:
        result = func()
    except Exception as exc:  # noqa: BLE001 - 测试脚本需要打印失败并继续下一条
        FAILURES.append(title)
        print(f"!!! {title} 调用失败：{type(exc).__name__}: {exc}")
        traceback.print_exc()
        return None
    show(title, result)
    return result


def main() -> int:
    # ---------------- 样例 1：正常地址 ----------------
    run(
        "样例1 正常地址",
        lambda: correct_address_phone(
            recipient_name="王小明",
            phone="13812345678",
            address="浙江省杭州市西湖区文三路138号2幢301室",
        ),
    )

    # ---------------- 样例 2：缺区县地址 ----------------
    run(
        "样例2 缺区县地址（浙江省杭州市文三路138号，缺西湖区）",
        lambda: correct_address_phone(
            recipient_name="李女士",
            phone="13998765432",
            address="浙江省杭州市文三路138号2幢301室",
        ),
    )

    # ---------------- 样例 3：正常留言 ----------------
    run(
        "样例3 正常留言（包装要求，不应拦截）",
        lambda: detect_message_conflict(
            buyer_message="麻烦包装结实一点，谢谢老板！",
            shipping_method="中通",
            product_names=["齐贝果一只"],
        ),
    )

    # ---------------- 样例 4：冲突留言 ----------------
    run(
        "样例4 冲突留言（不能发中通 + 周一再发）",
        lambda: detect_message_conflict(
            buyer_message="我白天上班收不到快递，不能发中通，麻烦周一再发货，谢谢",
            shipping_method="中通",
            product_names=["齐贝果一只"],
        ),
    )

    # ---------------- 样例 5：预售 + 现货混合订单 ----------------
    mixed_order_no = "WD202612110001"
    mixed_lines = [
        {
            "product_name": "现货娃衣·齐贝果一只",
            "product_model": "粉色 M",
            "quantity": 1,
            "product_type": "现货",
        },
        {
            "product_name": "预售棉花娃娃·一波坏猫",
            "product_model": "20cm",
            "quantity": 2,
            "product_type": "预售",
            "expected_finish_month": "2027-03",
        },
    ]
    split_result = run(
        "样例5 预售+现货混合订单",
        lambda: detect_presale_split(mixed_order_no, mixed_lines),
    )

    # ---------------- 用拆单结果生成话术（第四步） ----------------
    if split_result:
        presale_indexes = set(split_result["presale_line_indexes"])
        items = [
            {
                "product_name": line["product_name"],
                "product_model": line["product_model"],
                "quantity": line["quantity"],
                "is_presale": index in presale_indexes,
                "expected_finish_month": line.get("expected_finish_month"),
                "shipped": index not in presale_indexes,
            }
            for index, line in enumerate(mixed_lines)
        ]
        run(
            "样例5 后续：拆单场景话术生成",
            lambda: generate_reply_script(
                undelivered_type="拆单",
                reason=split_result["summary"],
                items=items,
            ),
        )

    print("\n" + "-" * 78)
    if FAILURES:
        print(f"结果：失败 {len(FAILURES)} 项 -> {FAILURES}")
        return 1
    print("结果：全部样例调用成功")
    return 0


if __name__ == "__main__":
    sys.exit(main())
