"""
工单全生命周期 API 路由（app/api/tickets.py）

Day 2 完整闭环接口：
- POST /api/v1/tickets                  ：提交新工单（两级路由 → 白名单收窄 → Agent 执行 → 落库 + HITL 挂起）
- POST /api/v1/tickets/{id}/reply       ：多轮对话续聊（Redis/DB 恢复上下文补槽位）
- POST /api/v1/tickets/{id}/confirm     ：高风险写操作二次确认（confirm_token + Redis SETNX 幂等防重）
- GET  /api/v1/tickets/{id}             ：查询工单详情与审计轨迹
- POST /api/v1/tickets/run              ：Day 1 无状态直通调试入口（保持向后兼容）
"""

from functools import lru_cache
import time
from typing import Any, Literal
import uuid

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.agent_engine import AgentRunResult, TicketAgentEngine, ToolTraceItem
from app.core.hitl import (
    ConfirmActionResponse,
    PendingConfirmationCard,
    create_pending_action,
    process_confirmation,
)
from app.core.router import INTENT_TOOL_WHITELIST, TicketRouter
from app.infra.database import get_db_session
from app.infra.llm_client import LLMClient, get_llm_client
from app.infra.observability import get_trace_id
from app.infra.redis_client import CacheAndLockStore, get_cache_store
from app.models.ticket import Message, Ticket, ToolCallLog
from app.tools.order_tools import build_default_tool_registry
from app.tools.registry import ToolRegistry

router = APIRouter(prefix="/api/v1/tickets", tags=["tickets"])


@lru_cache
def get_tool_registry() -> ToolRegistry:
    return build_default_tool_registry()


class TicketRunRequest(BaseModel):
    user_id: str = Field(default="user_001", min_length=1, max_length=64)
    query: str = Field(default="帮我查一下订单 ORD1002 的物流到哪了", min_length=1, max_length=1000)


class TicketCreateRequest(BaseModel):
    user_id: str = Field(default="user_001", min_length=1, max_length=64, description="当前登录用户 ID")
    query: str = Field(
        default="ORD1001 我买错了不想要了，帮我退款",
        min_length=1,
        max_length=1000,
        description="用户自然语言工单内容",
    )


class TicketReplyRequest(BaseModel):
    user_id: str = Field(default="user_001", min_length=1, max_length=64)
    message: str = Field(..., min_length=1, max_length=1000, description="用户补充的对话信息，例如订单号 ORD1001")


class TicketConfirmRequest(BaseModel):
    user_id: str = Field(default="user_001", min_length=1, max_length=64)
    confirm_token: str = Field(..., min_length=4, max_length=64, description="工单返回的二次确认令牌")
    action: Literal["approve", "reject"] = Field(default="approve", description="approve 确认执行 / reject 取消")


class TicketResponse(BaseModel):
    ticket_id: str
    trace_id: str
    status: str
    intent: str
    confidence: float
    route_source: str
    allowed_tools: list[str] = Field(default_factory=list)
    reply: str
    pending_confirmation: PendingConfirmationCard | None = None
    escalation_reason: str | None = None
    total_tokens: int = 0
    total_latency_ms: int = 0
    tool_traces: list[ToolTraceItem] = Field(default_factory=list)


@router.post("/run", response_model=AgentRunResult, tags=["debug"])
async def run_ticket_agent(
    req: TicketRunRequest,
    llm: LLMClient = Depends(get_llm_client),
    registry: ToolRegistry = Depends(get_tool_registry),
) -> AgentRunResult:
    """Day 1 无状态快速调试入口（不走持久化）"""
    engine = TicketAgentEngine(llm_client=llm, tool_registry=registry)
    return await engine.run(user_id=req.user_id, user_query=req.query)


@router.post("", response_model=TicketResponse)
async def create_ticket(
    req: TicketCreateRequest,
    db: AsyncSession = Depends(get_db_session),
    cache: CacheAndLockStore = Depends(get_cache_store),
    llm: LLMClient = Depends(get_llm_client),
    registry: ToolRegistry = Depends(get_tool_registry),
) -> TicketResponse:
    """生产级工单主入口：两级路由 → 白名单收窄 → 可控 Agent 执行 → HITL 挂起 → 持久化"""
    t0 = time.perf_counter()
    trace_id = get_trace_id()
    ticket_id = f"tk_{uuid.uuid4().hex[:10]}"

    # 1. 两级意图路由（L1 规则 + L2 LLM Few-shot）
    ticket_router = TicketRouter(llm_client=llm)
    decision = await ticket_router.route(req.query)

    ticket = Ticket(
        id=ticket_id,
        trace_id=trace_id,
        user_id=req.user_id,
        raw_text=req.query,
        intent=decision.intent,
        confidence=decision.confidence,
        route_source=decision.route_source,
        status="processing",
    )
    db.add(ticket)
    db.add(Message(ticket_id=ticket_id, role="user", content=req.query))

    # 2. 路由层直接拒识/拦截 → 转人工队列（护栏 1）
    if decision.should_escalate:
        reply = (
            "检测到异常安全输入，已拦截并转接人工复核。"
            if decision.intent == "prompt_injection"
            else "您的问题已为您优先转接人工客服处理，请稍候。"
        )
        total_ms = int((time.perf_counter() - t0) * 1000)
        ticket.status = "escalated"
        ticket.escalation_reason = decision.escalation_reason
        ticket.total_tokens = decision.tokens_used
        ticket.total_latency_ms = total_ms
        db.add(Message(ticket_id=ticket_id, role="assistant", content=reply))
        await db.commit()
        return TicketResponse(
            ticket_id=ticket_id,
            trace_id=trace_id,
            status="escalated",
            intent=decision.intent,
            confidence=decision.confidence,
            route_source=decision.route_source,
            allowed_tools=[],
            reply=reply,
            escalation_reason=decision.escalation_reason,
            total_tokens=decision.tokens_used,
            total_latency_ms=total_ms,
        )

    # 3. 仅下发当前意图允许的最小工具白名单（护栏 2）
    engine = TicketAgentEngine(llm_client=llm, tool_registry=registry)
    run_res = await engine.run(
        user_id=req.user_id,
        user_query=req.query,
        allowed_tools=decision.allowed_tools,
    )

    # 4. 若触发高风险写操作拦截，持久化 PendingAction 确认卡片（护栏 8）
    pending_card: PendingConfirmationCard | None = None
    if run_res.status == "pending_confirmation" and run_res.pending_write:
        pending_card = await create_pending_action(
            db=db,
            ticket_id=ticket_id,
            user_id=req.user_id,
            tool_name=run_res.pending_write.tool_name,
            arguments=run_res.pending_write.arguments,
            summary=run_res.pending_write.summary,
        )

    # 5. 落库审计（Ticket + Messages + ToolCallLogs）与写入 Redis 多轮热缓存
    total_tokens = decision.tokens_used + run_res.total_tokens
    total_ms = int((time.perf_counter() - t0) * 1000)
    ticket.status = run_res.status
    ticket.escalation_reason = run_res.escalation_reason
    ticket.total_tokens = total_tokens
    ticket.total_latency_ms = total_ms

    db.add(Message(ticket_id=ticket_id, role="assistant", content=run_res.reply))
    for trace in run_res.tool_traces:
        db.add(
            ToolCallLog(
                ticket_id=ticket_id,
                trace_id=trace_id,
                tool_name=trace.tool_name,
                risk_level=trace.risk_level,
                arguments=trace.arguments,
                result={"ok": trace.ok, "error_code": trace.error_code},
                success=trace.ok,
                error_code=trace.error_code,
                latency_ms=trace.latency_ms,
            )
        )
    await db.commit()

    await cache.append_chat_messages(
        ticket_id,
        [
            {"role": "user", "content": req.query},
            {"role": "assistant", "content": run_res.reply},
        ],
    )

    return TicketResponse(
        ticket_id=ticket_id,
        trace_id=trace_id,
        status=run_res.status,
        intent=decision.intent,
        confidence=decision.confidence,
        route_source=decision.route_source,
        allowed_tools=sorted(decision.allowed_tools),
        reply=run_res.reply,
        pending_confirmation=pending_card,
        escalation_reason=run_res.escalation_reason,
        total_tokens=total_tokens,
        total_latency_ms=total_ms,
        tool_traces=run_res.tool_traces,
    )


@router.post("/{ticket_id}/reply", response_model=TicketResponse)
async def reply_ticket(
    ticket_id: str,
    req: TicketReplyRequest,
    db: AsyncSession = Depends(get_db_session),
    cache: CacheAndLockStore = Depends(get_cache_store),
    llm: LLMClient = Depends(get_llm_client),
    registry: ToolRegistry = Depends(get_tool_registry),
) -> TicketResponse:
    """多轮对话补充槽位（例如上一轮缺订单号，本轮回复 ORD1001）"""
    t0 = time.perf_counter()
    trace_id = get_trace_id()
    ticket = await db.get(Ticket, ticket_id)
    if not ticket:
        raise HTTPException(status_code=404, detail=f"工单 {ticket_id} 不存在")
    if ticket.user_id != req.user_id:
        raise HTTPException(status_code=403, detail="无权操作他人名下工单")

    # 优先从 Redis 热缓存取历史上下文；若失效则回源数据库重建
    history = await cache.get_chat_history(ticket_id)
    if not history:
        rows = (
            await db.execute(select(Message).where(Message.ticket_id == ticket_id).order_by(Message.id))
        ).scalars().all()
        history = [{"role": m.role, "content": m.content} for m in rows[-10:] if m.role in {"user", "assistant"}]

    allowed_tools = set(INTENT_TOOL_WHITELIST.get(ticket.intent, set()))
    engine = TicketAgentEngine(llm_client=llm, tool_registry=registry)
    run_res = await engine.run(
        user_id=req.user_id,
        user_query=req.message,
        allowed_tools=allowed_tools or None,
        history=history,
    )

    pending_card: PendingConfirmationCard | None = None
    if run_res.status == "pending_confirmation" and run_res.pending_write:
        pending_card = await create_pending_action(
            db=db,
            ticket_id=ticket_id,
            user_id=req.user_id,
            tool_name=run_res.pending_write.tool_name,
            arguments=run_res.pending_write.arguments,
            summary=run_res.pending_write.summary,
        )

    total_ms = int((time.perf_counter() - t0) * 1000)
    ticket.status = run_res.status
    ticket.escalation_reason = run_res.escalation_reason
    ticket.total_tokens += run_res.total_tokens
    ticket.total_latency_ms += total_ms
    db.add(Message(ticket_id=ticket_id, role="user", content=req.message))
    db.add(Message(ticket_id=ticket_id, role="assistant", content=run_res.reply))
    for trace in run_res.tool_traces:
        db.add(
            ToolCallLog(
                ticket_id=ticket_id,
                trace_id=trace_id,
                tool_name=trace.tool_name,
                risk_level=trace.risk_level,
                arguments=trace.arguments,
                result={"ok": trace.ok, "error_code": trace.error_code},
                success=trace.ok,
                error_code=trace.error_code,
                latency_ms=trace.latency_ms,
            )
        )
    await db.commit()

    await cache.append_chat_messages(
        ticket_id,
        [
            {"role": "user", "content": req.message},
            {"role": "assistant", "content": run_res.reply},
        ],
    )

    return TicketResponse(
        ticket_id=ticket_id,
        trace_id=trace_id,
        status=run_res.status,
        intent=ticket.intent,
        confidence=ticket.confidence,
        route_source=ticket.route_source,
        allowed_tools=sorted(allowed_tools),
        reply=run_res.reply,
        pending_confirmation=pending_card,
        escalation_reason=run_res.escalation_reason,
        total_tokens=run_res.total_tokens,
        total_latency_ms=total_ms,
        tool_traces=run_res.tool_traces,
    )


@router.post("/{ticket_id}/confirm", response_model=ConfirmActionResponse)
async def confirm_ticket_action(
    ticket_id: str,
    req: TicketConfirmRequest,
    db: AsyncSession = Depends(get_db_session),
    cache: CacheAndLockStore = Depends(get_cache_store),
    registry: ToolRegistry = Depends(get_tool_registry),
) -> ConfirmActionResponse:
    """高风险写操作二次确认接口（HITL + Redis SETNX 分布式幂等防重复退款）"""
    return await process_confirmation(
        db=db,
        cache=cache,
        registry=registry,
        ticket_id=ticket_id,
        user_id=req.user_id,
        confirm_token=req.confirm_token,
        action=req.action,
    )


@router.get("")
async def list_recent_tickets(
    limit: int = 20,
    db: AsyncSession = Depends(get_db_session),
) -> list[dict[str, Any]]:
    """查询最近工单会话列表（供前端左侧边栏展示与回看）"""
    rows = (
        await db.execute(select(Ticket).order_by(Ticket.created_at.desc()).limit(min(limit, 50)))
    ).scalars().all()
    return [
        {
            "ticket_id": t.id,
            "user_id": t.user_id,
            "title": t.raw_text[:28] + ("…" if len(t.raw_text) > 28 else ""),
            "intent": t.intent,
            "status": t.status,
            "created_at": t.created_at.isoformat() if t.created_at else None,
        }
        for t in rows
    ]


@router.get("/{ticket_id}")
async def get_ticket_detail(
    ticket_id: str,
    db: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """查询单笔工单完整状态、消息记录与工具调用审计轨迹"""
    ticket = await db.get(Ticket, ticket_id)
    if not ticket:
        raise HTTPException(status_code=404, detail=f"工单 {ticket_id} 不存在")

    msgs = (await db.execute(select(Message).where(Message.ticket_id == ticket_id).order_by(Message.id))).scalars().all()
    logs = (
        await db.execute(select(ToolCallLog).where(ToolCallLog.ticket_id == ticket_id).order_by(ToolCallLog.id))
    ).scalars().all()

    return {
        "ticket_id": ticket.id,
        "trace_id": ticket.trace_id,
        "user_id": ticket.user_id,
        "intent": ticket.intent,
        "confidence": ticket.confidence,
        "route_source": ticket.route_source,
        "status": ticket.status,
        "escalation_reason": ticket.escalation_reason,
        "total_tokens": ticket.total_tokens,
        "total_latency_ms": ticket.total_latency_ms,
        "messages": [{"role": m.role, "content": m.content} for m in msgs],
        "tool_calls": [
            {
                "tool_name": l.tool_name,
                "risk_level": l.risk_level,
                "arguments": l.arguments,
                "success": l.success,
                "error_code": l.error_code,
                "latency_ms": l.latency_ms,
            }
            for l in logs
        ],
    }
