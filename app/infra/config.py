from functools import lru_cache
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """全局配置：自动从 .env 文件与环境变量加载并做强类型校验"""

    app_name: str = "TicketFlow Agent"
    app_env: str = "dev"
    app_debug: bool = True

    # LLM 配置（默认阿里云百炼 OpenAI 兼容协议）
    llm_api_key: str
    llm_base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    llm_model: str = "qwen-plus"
    router_llm_model: str | None = None  # 可选：轻量模型用于 L2 意图路由（模型分级降本）
    llm_timeout_seconds: float = 30.0

    # 意图置信度与风控阈值
    intent_confidence_threshold: float = 0.75
    refund_auto_max_amount: float = 1000.0  # 超过该金额强制转人工审核
    pending_action_ttl_seconds: int = 600   # 二次确认令牌 10 分钟过期

    # 持久化与缓存（支持 SQLite 零配置启动，也支持一键切 PostgreSQL + Redis）
    database_url: str = "sqlite+aiosqlite:///./ticketflow.db"
    redis_url: str = "redis://127.0.0.1:6379/0"

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )


@lru_cache
def get_settings() -> Settings:
    """单例缓存配置对象，避免每次请求重复读磁盘 .env"""
    return Settings()
