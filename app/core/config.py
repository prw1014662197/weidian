"""应用配置：统一从 .env 读取（pydantic-settings）。

敏感信息（MySQL 密码、Redis 密码、DeepSeek Key）只放 .env，
代码与 .env.example 中一律使用占位值，禁止把真实密钥写进仓库。
"""

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL

# 项目根目录：app/core/ 的上两级
BASE_DIR = Path(__file__).resolve().parent.parent.parent


class Settings(BaseSettings):
    """全部配置项。新增字段时同步更新 .env.example。"""

    model_config = SettingsConfigDict(
        env_file=str(BASE_DIR / ".env"),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # ---------------- 应用 ----------------
    APP_NAME: str = "微店智能助手"
    APP_ENV: str = "dev"
    APP_HOST: str = "127.0.0.1"
    APP_PORT: int = 8000
    DEBUG: bool = False

    # ---------------- MySQL ----------------
    MYSQL_HOST: str = "127.0.0.1"
    MYSQL_PORT: int = 3306
    MYSQL_USER: str = "root"
    MYSQL_PASSWORD: str = ""
    MYSQL_DB: str = "weidian"
    MYSQL_CHARSET: str = "utf8mb4"
    MYSQL_POOL_SIZE: int = 5
    MYSQL_POOL_RECYCLE: int = 3600
    SQL_ECHO: bool = False

    # ---------------- Redis ----------------
    REDIS_HOST: str = "127.0.0.1"
    REDIS_PORT: int = 6379
    REDIS_DB: int = 0
    REDIS_PASSWORD: str = ""
    REDIS_KEY_PREFIX: str = "weidian:"
    REDIS_SOCKET_TIMEOUT: float = 3.0

    # ---------------- DeepSeek / LLM ----------------
    DEEPSEEK_API_KEY: str = ""
    DEEPSEEK_BASE_URL: str = "https://api.deepseek.com/v1"
    DEEPSEEK_MODEL: str = "deepseek-chat"
    LLM_TIMEOUT_SECONDS: float = 30.0
    LLM_MAX_RETRIES: int = 3
    # 连续失败批次数达到该阈值（或同一阶段 >=2 批全部失败）时，任务判定为全局模型不可用
    LLM_CONSECUTIVE_FAILURE_THRESHOLD: int = 3

    # ---------------- 业务阈值 ----------------
    FUZZY_MATCH_THRESHOLD: float = 0.8
    LOW_CONFIDENCE_THRESHOLD: float = 0.7
    PRESALE_KEYWORDS: str = "预售,工期,尾款,大货中,工期四个月"
    RISK_ALERT_DAYS: int = 3
    RETRY_BACKOFF_BASE_SECONDS: int = 2

    # ---------------- Worker / Redis 队列（阶段四） ----------------
    TASK_QUEUE_KEY: str = "weidian:task:queue"
    TASK_PROCESSING_KEY: str = "weidian:task:processing"
    WORKER_BRPOP_TIMEOUT: int = 5
    TASK_STUCK_MINUTES: int = 10
    STUCK_SCAN_INTERVAL_SECONDS: int = 60
    CHECKPOINT_DB_PATH: str = str(BASE_DIR / "data" / "langgraph_checkpoints.sqlite")

    # ---------------- 漏斗式批处理 ----------------
    TRIAGE_BATCH_SIZE: int = 20          # 分诊：每批订单数
    VALIDATION_BATCH_SIZE: int = 20      # 地址/留言深检：每批条数
    PRESALE_BATCH_SIZE: int = 5          # 预售识别：每批订单数
    SCRIPT_BATCH_SIZE: int = 10          # 话术生成：每批条数
    # 预售发货截止：商品为预售时，距预计完工不足 N 个月则强制拦截；0=关闭
    PRESALE_SHIPPING_CUTOFF_MONTHS: int = 0
    AI_MAX_CONCURRENCY: int = 5          # 批量 AI 调用最大并发数

    @property
    def database_url(self) -> str:
        """SQLAlchemy 连接串（mysql+pymysql），密码等特殊字符由 URL.create 处理。"""
        return URL.create(
            drivername="mysql+pymysql",
            username=self.MYSQL_USER,
            password=self.MYSQL_PASSWORD or None,
            host=self.MYSQL_HOST,
            port=self.MYSQL_PORT,
            database=self.MYSQL_DB,
            query={"charset": self.MYSQL_CHARSET},
        ).render_as_string(hide_password=False)

    @property
    def presale_keyword_list(self) -> list[str]:
        """预售关键词列表（.env 中逗号分隔，自动去空格去空项）。"""
        return [kw.strip() for kw in self.PRESALE_KEYWORDS.split(",") if kw.strip()]


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """全局唯一配置实例（lru_cache 保证只解析一次 .env）。"""
    return Settings()
