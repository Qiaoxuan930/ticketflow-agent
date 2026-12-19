"""
LLM 异步客户端封装层（app/infra/llm_client.py）

升级支持原生 Function Calling（tools 入参 + tool_calls 结构化提取），
同时保持 /api/v1/llm/ping 完全兼容，并接入 trace_id 日志追踪。
"""

from functools import lru_cache
import time
from typing import Any

from loguru import logger
from openai import AsyncOpenAI
from pydantic import BaseModel, Field

from app.infra.config import get_settings
from app.infra.observability import get_trace_id


class ToolCallItem(BaseModel):
    id: str
    name: str
    arguments_json: str  # 模型吐出的原始 JSON 字符串，后续由 registry 严格解析与校验


class LLMResponse(BaseModel):
    content: str
    model: str
    tool_calls: list[ToolCallItem] = Field(default_factory=list)
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    latency_ms: int


class LLMClient:
    def __init__(self) -> None:
        settings = get_settings()
        self.default_model = settings.llm_model
        self.client = AsyncOpenAI(
            api_key=settings.llm_api_key,
            base_url=settings.llm_base_url,
            timeout=settings.llm_timeout_seconds,
        )

    async def chat_completion(
        self,
        messages: list[dict[str, Any]],
        temperature: float = 0.2,
        model: str | None = None,
        tools: list[dict[str, Any]] | None = None,
    ) -> LLMResponse:
        target_model = model or self.default_model
        start = time.perf_counter()

        kwargs: dict[str, Any] = {
            "model": target_model,
            "messages": messages,
            "temperature": temperature,
        }
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = "auto"

        response = await self.client.chat.completions.create(**kwargs)
        latency_ms = int((time.perf_counter() - start) * 1000)

        msg = response.choices[0].message
        content = msg.content or ""

        extracted_calls: list[ToolCallItem] = []
        if msg.tool_calls:
            for tc in msg.tool_calls:
                extracted_calls.append(
                    ToolCallItem(
                        id=tc.id,
                        name=tc.function.name,
                        arguments_json=tc.function.arguments or "{}",
                    )
                )

        usage = response.usage
        prompt_tokens = usage.prompt_tokens if usage else 0
        completion_tokens = usage.completion_tokens if usage else 0
        total_tokens = usage.total_tokens if usage else 0

        logger.info(
            "[trace={}] LLM call | model={} latency={}ms tokens={} tool_calls={}",
            get_trace_id(),
            target_model,
            latency_ms,
            total_tokens,
            [c.name for c in extracted_calls],
        )

        return LLMResponse(
            content=content,
            model=target_model,
            tool_calls=extracted_calls,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            latency_ms=latency_ms,
        )


@lru_cache
def get_llm_client() -> LLMClient:
    return LLMClient()
