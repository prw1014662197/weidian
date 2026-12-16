"""业务枚举常量。

与数据库 ENUM 列、项目文档中的中文取值保持一一对应。
数据库列（如 process_task.当前状态）存的是中文值，Python 侧通过
`TaskStatus.IMPORTING.value` 获取，避免魔法字符串散落各处。
"""

import sys

if sys.version_info >= (3, 11):
    from enum import StrEnum
else:
    from enum import Enum

    class StrEnum(str, Enum):
        """Python < 3.11 的兼容实现，行为等同 3.11 的 StrEnum。"""
        def __str__(self) -> str:
            return str(self.value)


class TaskStatus(StrEnum):
    """处理任务状态机：导入中→校验中→待拆单确认→生成中→完成，异常为失败。"""

    IMPORTING = "导入中"
    VALIDATING = "校验中"
    AWAITING_SPLIT_CONFIRM = "待拆单确认"
    GENERATING = "生成中"
    COMPLETED = "完成"
    FAILED = "失败"

    @classmethod
    def values(cls) -> list[str]:
        """返回全部中文取值（用于建 ENUM 列 / 校验）。"""
        return [member.value for member in cls]


class UndeliveredType(StrEnum):
    """未发货数据表的“未发类型”。"""

    ADDRESS = "地址"
    MESSAGE = "留言"
    SPLIT = "拆单"
    DOUBT = "存疑"

    @classmethod
    def values(cls) -> list[str]:
        return [member.value for member in cls]


class OrderStatus(StrEnum):
    """未发货数据表行的处理状态，软删不物理删。

    对应数据库列 undelivered_order.未发订单状态
    （文档中称“订单状态”，因与继承自原始订单表的订单状态重名，模型层加前缀区分）。
    """

    PENDING = "未处理"
    INCLUDED = "已纳入"
    VOIDED = "已作废"

    @classmethod
    def values(cls) -> list[str]:
        return [member.value for member in cls]


class LogLevel(StrEnum):
    """操作日志级别。"""

    DEBUG = "DEBUG"
    INFO = "INFO"
    WARN = "WARN"
    ERROR = "ERROR"

    @classmethod
    def values(cls) -> list[str]:
        return [member.value for member in cls]


# 以下为便于引用的平铺常量（数据库/前端直接使用的取值）
TASK_STATUS_IMPORTING = TaskStatus.IMPORTING.value
TASK_STATUS_VALIDATING = TaskStatus.VALIDATING.value
TASK_STATUS_AWAITING_SPLIT_CONFIRM = TaskStatus.AWAITING_SPLIT_CONFIRM.value
TASK_STATUS_GENERATING = TaskStatus.GENERATING.value
TASK_STATUS_COMPLETED = TaskStatus.COMPLETED.value
TASK_STATUS_FAILED = TaskStatus.FAILED.value

UNDELIVERED_TYPE_ADDRESS = UndeliveredType.ADDRESS.value
UNDELIVERED_TYPE_MESSAGE = UndeliveredType.MESSAGE.value
UNDELIVERED_TYPE_SPLIT = UndeliveredType.SPLIT.value
UNDELIVERED_TYPE_DOUBT = UndeliveredType.DOUBT.value

ORDER_STATUS_PENDING = OrderStatus.PENDING.value
ORDER_STATUS_INCLUDED = OrderStatus.INCLUDED.value
ORDER_STATUS_VOIDED = OrderStatus.VOIDED.value
