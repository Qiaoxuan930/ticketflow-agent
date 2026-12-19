"""
人工坐席转接队列 API（app/api/operators.py）

用于人工客服查看所有被 Agent 兜底转人工（status == 'escalated'）的工单，并人工介入回复闭环。
"""

from typing import Any
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.infra.database import get_db_session
from app.models.ticket import Message, Ticket

router = APIRouter(prefix="/api/v1/operators", tags=["operators"])


class OperatorResolveRequest(BaseModel):
    operator_id: str = Field(default="op_001", min_length=1, max_length=64)
    reply: str = Field(..., min_length=1, max_length=1000, description="人工坐席处理回复")


@router.get("/queue")
async def list_escalated_queue(
    db: AsyncSession = Depends(get_db_session),
) -> list[dict[str, Any]]:
    """拉取当前待人工处理的工单队列"""
    rows = (
        await db.execute(select(Ticket).where(Ticket.status == "escalated").order_by(Ticket.created_at.desc()))
    ).scalars().all()
    return [
        {
            "ticket_id": t.id,
            "trace_id": t.trace_id,
            "user_id": t.user_id,
            "raw_text": t.raw_text,
            "intent": t.intent,
            "confidence": t.confidence,
            "escalation_reason": t.escalation_reason,
            "created_at": t.created_at.isoformat() if t.created_at else None,
        }
        for t in rows
    ]


@router.post("/tickets/{ticket_id}/resolve")
async def operator_resolve_ticket(
    ticket_id: str,
    req: OperatorResolveRequest,
    db: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """人工坐席介入处理并关闭工单"""
    ticket = await db.get(Ticket, ticket_id)
    if not ticket:
        raise HTTPException(status_code=404, detail=f"工单 {ticket_id} 不存在")
    ticket.status = "resolved"
    db.add(Message(ticket_id=ticket_id, role="operator", content=f"[{req.operator_id}] {req.reply}"))
    await db.commit()
    return {"ticket_id": ticket_id, "status": "resolved", "operator_id": req.operator_id}
