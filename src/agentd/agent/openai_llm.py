"""OpenAI 兼容 Chat Completions 异步客户端。

复用已有 httpx 依赖，兼容 OpenAI / DeepSeek / 本地 Ollama 等 `/v1/chat/completions` 接口。
职责：
- 上游 429/5xx 与瞬态网络错误指数退避重试（尊重 Retry-After）
- 畸形 tool_calls JSON 参数不炸循环，转为 parse_error 交给 loop 回灌模型自修
- 提取 prompt/completion/total token 用量供事件落库与指标统计
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import structlog

from .llm import LLMResponse, Message, TokenUsage, ToolCall

log = structlog.get_logger(__name__)

_RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
_MAX_RETRY_AFTER_S = 30.0
_MAX_ERROR_SNIPPET = 300


class LLMError(RuntimeError):
    """LLM 客户端基类异常。"""


class LLMRequestError(LLMError):
    """上游请求失败（HTTP 错误或网络故障）。"""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class LLMResponseError(LLMError):
    """上游返回结构不符合 OpenAI Chat Completions 契约。"""


def _parse_retry_after(raw: str | None) -> float | None:
    if raw is None:
        return None
    try:
        seconds = float(raw.strip())
    except ValueError:
        return None
    if seconds <= 0:
        return None
    return min(seconds, _MAX_RETRY_AFTER_S)


def _as_nonneg_int(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return max(value, 0)


def _parse_usage(raw: Any) -> TokenUsage | None:
    if not isinstance(raw, dict):
        return None
    prompt = _as_nonneg_int(raw.get("prompt_tokens"))
    completion = _as_nonneg_int(raw.get("completion_tokens"))
    total = _as_nonneg_int(raw.get("total_tokens"))
    if total == 0 and (prompt > 0 or completion > 0):
        total = prompt + completion
    if prompt == 0 and completion == 0 and total == 0:
        return None
    return TokenUsage(prompt_tokens=prompt, completion_tokens=completion, total_tokens=total)


def _parse_tool_call(raw: Any, index: int) -> ToolCall:
    if not isinstance(raw, dict):
        raise LLMResponseError(f"tool_calls[{index}] 不是对象")
    call_id = raw.get("id")
    normalized_id = call_id if isinstance(call_id, str) and call_id else f"call-{index}"
    fn = raw.get("function")
    if not isinstance(fn, dict):
        raise LLMResponseError(f"tool_calls[{index}].function 缺失或不是对象")
    name = fn.get("name")
    if not isinstance(name, str) or not name:
        raise LLMResponseError(f"tool_calls[{index}].function.name 缺失")

    raw_args = fn.get("arguments")
    if raw_args is None:
        return ToolCall(id=normalized_id, name=name, arguments={})
    if isinstance(raw_args, dict):
        return ToolCall(id=normalized_id, name=name, arguments=raw_args)
    if not isinstance(raw_args, str):
        return ToolCall(
            id=normalized_id,
            name=name,
            arguments={},
            raw_arguments=str(raw_args),
            parse_error="arguments 必须是 JSON 字符串或对象",
        )

    stripped = raw_args.strip()
    if not stripped:
        return ToolCall(id=normalized_id, name=name, arguments={})
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError as exc:
        return ToolCall(
            id=normalized_id,
            name=name,
            arguments={},
            raw_arguments=raw_args,
            parse_error=f"{exc.msg} (pos {exc.pos})",
        )
    if not isinstance(parsed, dict):
        return ToolCall(
            id=normalized_id,
            name=name,
            arguments={},
            raw_arguments=raw_args,
            parse_error="arguments 必须是 JSON 对象",
        )
    return ToolCall(id=normalized_id, name=name, arguments=parsed)


def _parse_response(body: Any) -> LLMResponse:
    if not isinstance(body, dict):
        raise LLMResponseError("LLM 响应顶层不是 JSON 对象")
    choices = body.get("choices")
    if not isinstance(choices, list) or not choices:
        raise LLMResponseError("LLM 响应缺少 choices")
    first = choices[0]
    if not isinstance(first, dict):
        raise LLMResponseError("LLM 响应 choices[0] 不是对象")
    message = first.get("message")
    if not isinstance(message, dict):
        raise LLMResponseError("LLM 响应缺少 message")

    raw_content = message.get("content")
    content = raw_content if isinstance(raw_content, str) else None

    tool_calls: list[ToolCall] = []
    raw_calls = message.get("tool_calls")
    if raw_calls is not None:
        if not isinstance(raw_calls, list):
            raise LLMResponseError("LLM 响应 tool_calls 不是列表")
        for idx, item in enumerate(raw_calls):
            tool_calls.append(_parse_tool_call(item, idx))

    usage = _parse_usage(body.get("usage"))
    return LLMResponse(content=content, tool_calls=tool_calls, usage=usage)


class OpenAICompatibleLLM:
    """OpenAI 兼容接口客户端。实现 agentd.agent.llm.LLM 协议。"""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        request_budget: float = 60.0,
        max_retries: int = 2,
        retry_base_delay: float = 0.5,
        temperature: float | None = None,
        max_output_tokens: int | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        clean_base = base_url.rstrip("/")
        if clean_base.endswith("/chat/completions"):
            self._endpoint = clean_base
        else:
            self._endpoint = f"{clean_base}/chat/completions"
        self._api_key = api_key
        self._model = model
        self._max_retries = max_retries
        self._retry_base_delay = retry_base_delay
        self._temperature = temperature
        self._max_output_tokens = max_output_tokens
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(request_budget),
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def chat(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
    ) -> LLMResponse:
        payload: dict[str, Any] = {
            "model": self._model,
            "messages": [m.to_dict() for m in messages],
        }
        if tools:
            payload["tools"] = tools
        if self._temperature is not None:
            payload["temperature"] = self._temperature
        if self._max_output_tokens is not None:
            payload["max_tokens"] = self._max_output_tokens

        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"

        attempt = 0
        while True:
            try:
                response = await self._client.post(
                    self._endpoint,
                    json=payload,
                    headers=headers,
                )
            except (
                httpx.TimeoutException,
                httpx.ConnectError,
                httpx.RemoteProtocolError,
            ) as exc:
                if attempt < self._max_retries:
                    delay = self._retry_base_delay * (2**attempt)
                    log.warning(
                        "llm_request_retrying",
                        attempt=attempt + 1,
                        delay_s=delay,
                        error=type(exc).__name__,
                    )
                    await asyncio.sleep(delay)
                    attempt += 1
                    continue
                raise LLMRequestError(f"LLM 网络请求失败：{type(exc).__name__}: {exc}") from exc
            except httpx.HTTPError as exc:
                raise LLMRequestError(f"LLM 请求异常：{type(exc).__name__}: {exc}") from exc

            if response.status_code in _RETRYABLE_STATUS and attempt < self._max_retries:
                delay = _parse_retry_after(response.headers.get("retry-after"))
                if delay is None:
                    delay = self._retry_base_delay * (2**attempt)
                log.warning(
                    "llm_status_retrying",
                    status_code=response.status_code,
                    attempt=attempt + 1,
                    delay_s=delay,
                )
                await asyncio.sleep(delay)
                attempt += 1
                continue

            if response.status_code >= 400:
                snippet = response.text[:_MAX_ERROR_SNIPPET].strip().replace("\n", " ")
                raise LLMRequestError(
                    f"LLM 请求失败：HTTP {response.status_code} ({snippet})",
                    status_code=response.status_code,
                )

            try:
                data = response.json()
            except ValueError as exc:
                raise LLMResponseError(f"LLM 返回非 JSON 响应：{exc}") from exc
            return _parse_response(data)
