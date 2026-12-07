"""按配置构造 worker 使用的 LLM 客户端。"""

from __future__ import annotations

from ..agent.llm import LLM
from ..agent.openai_llm import OpenAICompatibleLLM
from ..config import Settings
from .local_llm import LocalLLM


def build_worker_llm(settings: Settings) -> LLM:
    """根据 Settings.llm_provider 返回确定性桩或 OpenAI 兼容客户端。"""
    if settings.llm_provider == "local":
        return LocalLLM()
    if not settings.llm_api_key.strip():
        raise ValueError("LLM_API_KEY 不能为空（当 LLM_PROVIDER=openai 时必须显式配置）")
    return OpenAICompatibleLLM(
        base_url=settings.llm_base_url,
        api_key=settings.llm_api_key,
        model=settings.llm_model,
        request_budget=settings.llm_request_budget,
        max_retries=settings.llm_max_retries,
    )
