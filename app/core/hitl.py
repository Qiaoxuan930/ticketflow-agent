"""
跨请求 Human-in-the-Loop（HITL）二次确认与 Redis 分布式幂等执行器（app/core/hitl.py）

对应九大工程护栏：
- 护栏 8（高风险写操作人工确认 + Redis SETNX 分布式幂等锁防重复退款）
"""

from datetime import datetime, timedelta, timezone
import hashlib
import json
from typing import Any
import uuid

from loguru import logger
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.infra.config import get_settings
from app.infra.observability import get_trace_id
from app.infra.redis_client import CacheAndLockStore
from app.models.ticket import PendingAction, Ticket, ToolCallLog
from app.tools.registry import ToolRegistry


class PendingConfirmationCard(BaseModel):
    confirm_token: str
    tool_name: str
    arguments: dict[str, Any]
    summary: str
    expires_at: str


class ConfirmActionResponse(BaseModel):
    ticket_id: str
    status: str
    action: str
    idempotent_hit: bool = False
    message: str
    result: dict[str, Any] | None = None


def _build_idempotency_key(ticket_id: str, tool_name: str, arguments: dict[str, Any]) -> str:
    canonical = json.dumps(arguments, sort_keys=True, ensure_ascii=False)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]
    return f"idem:ticket:{ticket_id}:{tool_name}:{digest}"


async def create_pending_action(
    db: AsyncSession,
    ticket_id: str,
    user_id: str,
    tool_name: str,
    arguments: dict[str, Any],
    summary: str,
) -> PendingConfirmationCard:
    """持久化高风险写操作挂起单，返回确认卡片给用户"""
    ttl = get_settings().pending_action_ttl_seconds
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=ttl)
    token = f"cfm_{uuid.uuid4().hex[:16]}"

    record = PendingAction(
        ticket_id=ticket_id,
        user_id=user_id,
        confirm_token=token,
        tool_name=tool_name,
        arguments=arguments,
        summary=summary,
        status="pending",
        expires_at=expires_at,
    )
    db.add(record)
    await db.flush()

    return PendingConfirmationCard(
        confirm_token=token,
        tool_name=tool_name,
        arguments=arguments,
        summary=summary,
        expires_at=expires_at.isoformat(),
    )


async def process_confirmation(
    db: AsyncSession,
    cache: CacheAndLockStore,
    registry: ToolRegistry,
    ticket_id: str,
    user_id: str,
    confirm_token: str,
    action: str,  # approve | reject
) -> ConfirmActionResponse:
    """校验确认令牌 → 抢 Redis SETNX 幂等锁 → 原子执行写工具 → 更新工单状态"""
    stmt = select(PendingAction).where(
        PendingAction.ticket_id == ticket_id,
        PendingAction.confirm_token == confirm_token,
    )
    pending = (await db.execute(stmt)).scalar_one_or_none()
    if not pending:
        return ConfirmActionResponse(
            ticket_id=ticket_id,
            status="invalid",
            action=action,
            message="未找到对应的待确认操作或确认令牌无效",
        )

    # 防越权：必须是原工单归属用户本人确认
    if pending.user_id != user_id:
        return ConfirmActionResponse(
            ticket_id=ticket_id,
            status="forbidden",
            action=action,
            message="无权确认他人名下的高风险操作",
        )

    # 校验是否已过期（兼容 SQLite 取出的 naive datetime）
    expires_at = pending.expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if pending.status == "pending" and datetime.now(timezone.utc) > expires_at:
        pending.status = "expired"
        await db.commit()
        return ConfirmActionResponse(
            ticket_id=ticket_id,
            status="expired",
            action=action,
            message="确认令牌已超时失效，请重新发起申请",
        )

    # 用户主动取消
    if action == "reject":
        if pending.status == "pending":
            pending.status = "cancelled"
            ticket = await db.get(Ticket, ticket_id)
            if ticket:
                ticket.status = "resolved"
            await db.commit()
        return ConfirmActionResponse(
            ticket_id=ticket_id,
            status="cancelled",
            action=action,
            message="已按您的要求取消该高风险操作，订单状态未发生任何变更。",
        )

    # ---------- action == "approve"：先抢 Redis SETNX 分布式幂等锁 ----------
    idem_key = _build_idempotency_key(ticket_id, pending.tool_name, pending.arguments)
    acquired = await cache.acquire_idempotency_lock(idem_key, ttl_seconds=3600)

    if not acquired:
        # 命中幂等拦截！绝不重复调用下游退款/改地址接口
        cached_result = await cache.get_idempotency_result(idem_key)
        logger.warning("[trace={}] Idempotency hit! Blocked duplicate write on {}", get_trace_id(), idem_key)
        return ConfirmActionResponse(
            ticket_id=ticket_id,
            status="resolved",
            action=action,
            idempotent_hit=True,
            message="检测到重复确认请求，已通过幂等锁安全拦截，返回首次办理结果（未重复扣款/退款）。",
            result=cached_result,
        )

    # 数据库层二次防御：即使 Redis 重启，也绝不重复执行非 pending 状态记录
    if pending.status != "pending":
        return ConfirmActionResponse(
            ticket_id=ticket_id,
            status=pending.status,
            action=action,
            idempotent_hit=True,
            message=f"该操作状态已为 {pending.status}，未重复执行。",
        )

    # 真正执行写操作工具
    tool_result = await registry.execute(
        name=pending.tool_name,
        raw_args=pending.arguments,
        user_id=user_id,
    )

    db.add(
        ToolCallLog(
            ticket_id=ticket_id,
            trace_id=get_trace_id(),
            tool_name=pending.tool_name,
            risk_level="WRITE",
            arguments=pending.arguments,
            result=tool_result.model_dump(exclude_none=True),
            success=tool_result.ok,
            error_code=tool_result.error_code,
            latency_ms=0,
        )
    )

    if not tool_result.ok:
        # 业务执行失败时释放锁，允许修正后重试
        await cache.release_idempotency_lock(idem_key)
        return ConfirmActionResponse(
            ticket_id=ticket_id,
            status="failed",
            action=action,
            message=f"执行失败：{tool_result.error_msg}",
            result=tool_result.model_dump(exclude_none=True),
        )

    pending.status = "confirmed"
    ticket = await db.get(Ticket, ticket_id)
    if ticket:
        ticket.status = "resolved"
    await db.commit()

    await cache.save_idempotency_result(idem_key, tool_result.data or {}, ttl_seconds=3600)

    return ConfirmActionResponse(
        ticket_id=ticket_id,
        status="resolved",
        action=action,
        idempotent_hit=False,
        message="二次确认通过，业务操作已成功办理！",
        result=tool_result.data,
    )
