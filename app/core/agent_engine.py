"""
手写可控 Function Calling 执行环（app/core/agent_engine.py）

Day 2 升级：
- 支持传入多轮对话历史 history（Redis/DB 上下文记忆）。
- 高风险写操作拦截（护栏 8）：命中 WRITE 工具时绝不直接执行，
  先跑白名单+Pydantic校验+业务前置风控 precheck：
  - 超大额风控 → 直接转人工（escalated）
  - 业务不满足（已发货/越权/重复退款） → 结构化 Observation 回喂模型向用户解释
  - 预检通过 → 暂停循环，返回 pending_confirmation 交由 HITL 模块落库生成 confirm_token！
"""

import asyncio
import json
import time
from typing import Any, Literal

from loguru import logger
from pydantic import BaseModel, Field

from app.infra.llm_client import LLMClient
from app.infra.observability import get_trace_id, mask_pii_text
from app.schemas.common import ToolResult
from app.tools.registry import ToolRegistry

SYSTEM_PROMPT = """你是电商售后工单智能助手 TicketFlow。
规则：
1. 只能基于工具查询到的真实数据回复，严禁编造订单状态、物流单号或退款进度。
2. 如果用户没有提供订单号或必要信息（如新收货地址、退款原因），请礼貌追问，不要盲目编造参数调用工具。
3. 如果工具返回 PERMISSION_DENIED（无权查询/操作他人订单），请明确拒绝并提示核对账号。
4. 写操作（修改地址、发起退款）已内置订单状态校验、防越权、金额风控与二次确认拦截；当用户意图明确且参数齐全时，直接调用对应写工具即可，无需多余的前置只读查询。
5. 回复简洁、清晰、友好。"""


class ToolTraceItem(BaseModel):
    step: int
    tool_name: str
    risk_level: str = "READ"
    arguments: dict[str, Any]
    ok: bool
    error_code: str | None = None
    latency_ms: int


class PendingWriteProposal(BaseModel):
    tool_name: str
    arguments: dict[str, Any]
    summary: str


class AgentRunResult(BaseModel):
    trace_id: str
    status: Literal["resolved", "waiting_user_info", "pending_confirmation", "escalated"]
    reply: str
    steps: int
    total_tokens: int
    total_latency_ms: int
    tool_traces: list[ToolTraceItem] = Field(default_factory=list)
    pending_write: PendingWriteProposal | None = None
    escalation_reason: str | None = None


class TicketAgentEngine:
    MAX_STEPS = 4
    MAX_RUN_SECONDS = 30.0
    MAX_CONSECUTIVE_FAILURES = 2

    def __init__(self, llm_client: LLMClient, tool_registry: ToolRegistry) -> None:
        self.llm = llm_client
        self.registry = tool_registry

    async def run(
        self,
        user_id: str,
        user_query: str,
        allowed_tools: set[str] | None = None,
        history: list[dict[str, str]] | None = None,
    ) -> AgentRunResult:
        """外层包裹总时长熔断（护栏 5：MAX_RUN_SECONDS）"""
        start = time.perf_counter()
        trace_id = get_trace_id()
        logger.info(
            "[trace={}] Agent start | user_id={} allowed={} query={}",
            trace_id,
            user_id,
            sorted(allowed_tools) if allowed_tools is not None else "ALL",
            mask_pii_text(user_query),
        )
        try:
            return await asyncio.wait_for(
                self._run_loop(
                    user_id=user_id,
                    user_query=user_query,
                    allowed_tools=allowed_tools,
                    history=history or [],
                    start=start,
                ),
                timeout=self.MAX_RUN_SECONDS,
            )
        except asyncio.TimeoutError:
            total_ms = int((time.perf_counter() - start) * 1000)
            logger.warning("[trace={}] Agent timeout after {}ms, escalating", trace_id, total_ms)
            return AgentRunResult(
                trace_id=trace_id,
                status="escalated",
                reply="当前处理超时，已自动为您转接人工客服跟进，请稍候。",
                steps=0,
                total_tokens=0,
                total_latency_ms=total_ms,
                escalation_reason="MAX_RUN_SECONDS_EXCEEDED",
            )

    async def _run_loop(
        self,
        user_id: str,
        user_query: str,
        allowed_tools: set[str] | None,
        history: list[dict[str, str]],
        start: float,
    ) -> AgentRunResult:
        trace_id = get_trace_id()
        openai_tools = self.registry.get_openai_tools(allowed_names=allowed_tools)
        messages: list[dict[str, Any]] = [{"role": "system", "content": SYSTEM_PROMPT}]
        messages.extend(history)
        messages.append({"role": "user", "content": user_query})

        tool_traces: list[ToolTraceItem] = []
        total_tokens = 0
        consecutive_failures = 0

        for step in range(1, self.MAX_STEPS + 1):
            llm_resp = await self.llm.chat_completion(messages=messages, tools=openai_tools, temperature=0.1)
            total_tokens += llm_resp.total_tokens

            # 无工具调用 → 模型给出自然语言回复（若无工具调用且在追问订单号，标记 waiting_user_info）
            if not llm_resp.tool_calls:
                total_ms = int((time.perf_counter() - start) * 1000)
                reply = llm_resp.content
                status: Literal["resolved", "waiting_user_info"] = (
                    "waiting_user_info"
                    if (not tool_traces and any(k in reply for k in ("订单号", "请提供", "麻烦提供", "收货地址")))
                    else "resolved"
                )
                return AgentRunResult(
                    trace_id=trace_id,
                    status=status,
                    reply=reply,
                    steps=step,
                    total_tokens=total_tokens,
                    total_latency_ms=total_ms,
                    tool_traces=tool_traces,
                )

            messages.append(
                {
                    "role": "assistant",
                    "content": llm_resp.content or None,
                    "tool_calls": [
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {"name": tc.name, "arguments": tc.arguments_json},
                        }
                        for tc in llm_resp.tool_calls
                    ],
                }
            )

            for tc in llm_resp.tool_calls:
                t0 = time.perf_counter()
                try:
                    parsed_args = json.loads(tc.arguments_json)
                    if not isinstance(parsed_args, dict):
                        raise ValueError("参数必须是 JSON 对象")
                except Exception as exc:
                    result = ToolResult(
                        ok=False,
                        error_code="INVALID_JSON_ARGS",
                        error_msg=f"参数 JSON 解析失败: {exc}",
                    )
                    parsed_args = {}
                    risk_level = "UNKNOWN"
                else:
                    tool_obj, validated_args, err_res = self.registry.validate(
                        name=tc.name,
                        raw_args=parsed_args,
                        allowed_names=allowed_tools,
                    )
                    risk_level = tool_obj.risk_level if tool_obj else "UNKNOWN"

                    if err_res is not None:
                        result = err_res
                    elif tool_obj and tool_obj.risk_level == "WRITE":
                        # ---------- 护栏 8：拦截所有 WRITE 写操作，绝不直接执行 ----------
                        pre_err, pre_msg = (
                            tool_obj.precheck(validated_args, user_id)  # type: ignore[arg-type]
                            if tool_obj.precheck
                            else (None, f"请确认执行高风险操作：{tc.name}")
                        )
                        tool_ms = int((time.perf_counter() - t0) * 1000)

                        # 情况 A：超大额退款风控 → 直接强制转人工
                        if pre_err == "HIGH_AMOUNT_REQUIRES_OPERATOR":
                            tool_traces.append(
                                ToolTraceItem(
                                    step=step,
                                    tool_name=tc.name,
                                    risk_level="WRITE",
                                    arguments=parsed_args,
                                    ok=False,
                                    error_code=pre_err,
                                    latency_ms=tool_ms,
                                )
                            )
                            total_ms = int((time.perf_counter() - start) * 1000)
                            return AgentRunResult(
                                trace_id=trace_id,
                                status="escalated",
                                reply=f"{pre_msg}，已自动为您转接人工售后专员优先审核。",
                                steps=step,
                                total_tokens=total_tokens,
                                total_latency_ms=total_ms,
                                tool_traces=tool_traces,
                                escalation_reason=pre_err,
                            )

                        # 情况 B：预检通过 → 立即挂起，返回 pending_confirmation 卡片等待用户二次确认！
                        if pre_err is None:
                            tool_traces.append(
                                ToolTraceItem(
                                    step=step,
                                    tool_name=tc.name,
                                    risk_level="WRITE",
                                    arguments=validated_args.model_dump(),  # type: ignore[union-attr]
                                    ok=True,
                                    error_code="PENDING_USER_CONFIRMATION",
                                    latency_ms=tool_ms,
                                )
                            )
                            total_ms = int((time.perf_counter() - start) * 1000)
                            return AgentRunResult(
                                trace_id=trace_id,
                                status="pending_confirmation",
                                reply=f"【高风险操作二次确认】{pre_msg}",
                                steps=step,
                                total_tokens=total_tokens,
                                total_latency_ms=total_ms,
                                tool_traces=tool_traces,
                                pending_write=PendingWriteProposal(
                                    tool_name=tc.name,
                                    arguments=validated_args.model_dump(),  # type: ignore[union-attr]
                                    summary=pre_msg,
                                ),
                            )

                        # 情况 C：其他业务校验不通过（如订单已发货、越权、已有退款）→ 回喂给模型清晰解释
                        result = ToolResult(ok=False, error_code=pre_err, error_msg=pre_msg)
                    else:
                        # READ 只读工具 → 安全直接执行
                        result = await self.registry.execute(
                            name=tc.name,
                            raw_args=parsed_args,
                            user_id=user_id,
                            allowed_names=allowed_tools,
                        )

                tool_ms = int((time.perf_counter() - t0) * 1000)
                tool_traces.append(
                    ToolTraceItem(
                        step=step,
                        tool_name=tc.name,
                        risk_level=risk_level,
                        arguments=parsed_args,
                        ok=result.ok,
                        error_code=result.error_code,
                        latency_ms=tool_ms,
                    )
                )

                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": result.to_observation(),
                    }
                )

                if result.ok:
                    consecutive_failures = 0
                else:
                    consecutive_failures += 1
                    if consecutive_failures >= self.MAX_CONSECUTIVE_FAILURES:
                        total_ms = int((time.perf_counter() - start) * 1000)
                        return AgentRunResult(
                            trace_id=trace_id,
                            status="escalated",
                            reply="查询或办理过程中多次遇到异常，已自动为您转接人工客服处理。",
                            steps=step,
                            total_tokens=total_tokens,
                            total_latency_ms=total_ms,
                            tool_traces=tool_traces,
                            escalation_reason=f"CONSECUTIVE_TOOL_FAILURES:{result.error_code}",
                        )

        total_ms = int((time.perf_counter() - start) * 1000)
        return AgentRunResult(
            trace_id=trace_id,
            status="escalated",
            reply="该工单处理步骤较复杂，已为您转接人工客服继续跟进。",
            steps=self.MAX_STEPS,
            total_tokens=total_tokens,
            total_latency_ms=total_ms,
            tool_traces=tool_traces,
            escalation_reason="MAX_STEPS_EXCEEDED",
        )
