"""服务层通用异常（由 API 层转换为 HTTP 状态码）。"""


class BusinessError(RuntimeError):
    """业务规则不满足，对应 HTTP 400。"""


class NotFoundError(RuntimeError):
    """资源不存在，对应 HTTP 404。"""


class ServiceUnavailableError(RuntimeError):
    """依赖服务不可用（如 Redis 队列），对应 HTTP 503。"""
