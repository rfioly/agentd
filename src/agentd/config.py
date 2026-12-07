"""配置：全部从环境变量读，带 .env 支持。

设计取舍：Settings 是 frozen 的。配置在进程启动后不该变，改了就该重启。
这样调试时看到的行为和线上一致，不会出现「运行时有人改了环境变量导致
两条请求走不同分支」这种查不出来的问题。
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        frozen=True,
    )

    # --- 基础设施 ---
    database_url: str = Field(
        default="postgresql+asyncpg://agentd:agentd@localhost:5432/agentd",
        description="SQLAlchemy async DSN",
    )
    redis_url: str = Field(default="redis://localhost:6379/0")

    # --- 运行 ---
    log_level: str = Field(default="INFO")
    api_key_salt: str = Field(
        default="dev-only-salt-change-me",
        description="API key 哈希用的盐，线上必须覆盖",
    )
    api_host: str = Field(default="127.0.0.1")
    api_port: int = Field(default=8000)

    # --- 工作区磁盘配额 ---
    workspace_quota_root: Path = Path("/var/lib/agentd/workspaces")
    workspace_disk_mb: int = Field(default=64, ge=1)
    workspace_inode_limit: int = Field(default=4096, ge=1)
    require_workspace_quota: bool = False

    # --- 可观测性 ---
    metrics_budget: float = Field(default=1.0, gt=0)
    worker_metrics_port: int = Field(default=9102, ge=0, le=65535)
    worker_metrics_host: str = Field(default="127.0.0.1", min_length=1)
    worker_max_jobs: int = Field(default=10, ge=1)
    slow_query_ms: int = Field(default=100, ge=1)

    # --- 前端（阶段 7）---
    cors_origins: tuple[str, ...] = Field(
        default=("http://localhost:5173", "http://127.0.0.1:5173"),
        description="Vite dev server 的默认来源。生产部署时换成实际域名。",
    )
    stream_keepalive_s: float = Field(default=15.0, gt=0)
    stream_budget_s: float = Field(default=900.0, gt=0)

    # --- LLM 客户端 ---
    llm_provider: Literal["local", "openai"] = Field(
        default="local",
        description="LLM 实现：local（确定性桩）或 openai（OpenAI 兼容接口）",
    )
    llm_base_url: str = Field(default="https://api.openai.com/v1", min_length=1)
    llm_api_key: str = Field(default="")
    llm_model: str = Field(default="gpt-4o-mini", min_length=1)
    llm_request_budget: float = Field(default=60.0, gt=0)
    llm_max_retries: int = Field(default=2, ge=0, le=5)
    llm_max_turns: int = Field(default=12, ge=1, le=50)
    llm_max_task_tokens: int | None = Field(default=None, ge=1)

    # --- 可选 contextd 知识检索集成 ---
    contextd_url: str | None = Field(default=None, description="可选 contextd 服务地址")
    contextd_api_key: str | None = Field(default=None, description="可选 contextd Bearer API Key")
    contextd_timeout_budget: float = Field(default=10.0, gt=0)

    # --- 超时（秒）---
    readyz_timeout: float = Field(default=2.0, description="/readyz 探测 DB/Redis 的超时")

    @property
    def is_dev_salt(self) -> bool:
        """默认盐没被覆盖时返回 True，供启动日志告警用。"""
        return self.api_key_salt == "dev-only-salt-change-me"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """进程内单例。测试里用 get_settings.cache_clear() 重置。"""
    return Settings()
